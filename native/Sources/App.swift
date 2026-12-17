import AppKit
import SwiftUI

extension Notification.Name {
    /// ⌘R：当前页重新读取（由各页自己监听，RootView 只负责发）。
    static let mcReload = Notification.Name("mc.reload")
    /// ⌘1–4：切换侧栏入口（菜单项发，RootView 收）。
    static let mcSelectSection = Notification.Name("mc.selectSection")
    /// 慢诊断命令的 `started` 事件：CoreClient 在后台线程收到后发通知，
    /// 界面用 `.onReceive` 更新进度，避免在 `@Sendable` 闭包里捕获 View。
    static let mcDiagnosticProgress = Notification.Name("mc.diagnosticProgress")
}

/// 侧边栏 4 个入口（2026-10-22 合并，原 8 个）：
/// 清理 / 软件 / 磁盘 / 系统。技能列表移到右上角按钮——它不属于"日常清理"这件事。
enum SidebarItem: String, CaseIterable, Identifiable {
    case clean, software, disk, system, ai

    var id: String { rawValue }

    /// 本地化 key（文案在 `L10n.strings`）。
    var titleKey: String {
        switch self {
        case .clean: return "nav.clean"
        case .software: return "nav.software"
        case .disk: return "nav.disk"
        case .system: return "nav.system"
        case .ai: return "nav.ai"
        }
    }

    /// 菜单栏等处没有 View 环境，从 UserDefaults 直接读当前语言。
    var title: String {
        let language = UserDefaults.standard.string(forKey: "appLanguage") ?? AppLanguage.zh.rawValue
        return L10n.t(titleKey, language)
    }

    var symbol: String {
        switch self {
        case .clean: return "sparkles"
        case .software: return "shippingbox"
        case .disk: return "internaldrive"
        case .system: return "gauge.with.dots.needle.50percent"
        case .ai: return "wand.and.stars"
        }
    }
}

enum MainWindow {
    /// 把窗口内所有 `NSScrollView` 的滚动条改成 overlay 悬浮样式。
    ///
    /// 为什么要这么做：系统设置成"始终显示滚动条"时，SwiftUI `List` 会画一条贯穿全高的
    /// **浅灰粗条**，在深色界面上非常扎眼（用户 2026-10-24 截图）。
    /// SwiftUI 没有暴露这个开关，`NSScroller.preferredScrollerStyle` 又是只读的，
    /// 只能找到底层的 `NSScrollView` 逐个设置（仅影响本进程）。
    static func makeScrollersOverlay() {
        // 扫**所有**窗口（List 可能在子窗口/弹出层里），不只主窗口。
        for window in NSApp.windows {
            guard let root = window.contentView else { continue }
            walkScrollers(root)
        }
    }

    private static func walkScrollers(_ root: NSView) {
        func walk(_ view: NSView) {
            if let scroll = view as? NSScrollView {
                scroll.scrollerStyle = .overlay
                scroll.hasVerticalScroller = true
                scroll.verticalScroller?.knobStyle = .dark
            }
            view.subviews.forEach(walk)
        }
        walk(root)
    }

    static func show() {
        NSApp.activate(ignoringOtherApps: true)
        for window in NSApp.windows where window.canBecomeMain {
            window.makeKeyAndOrderFront(nil)
            return
        }
    }
}

private func post(_ item: SidebarItem) {
    NotificationCenter.default.post(name: .mcSelectSection, object: item.rawValue)
}

@main
struct MacCleanerApp: App {
    var body: some Scene {
        WindowGroup("Mac Cleaner") {
            RootView()
                .frame(minWidth: 760, minHeight: 520)
                .tint(Theme.accent)
                // 只做深色：这套视觉（青绿辉光、半透明卡片）是按深色底设计的，
                // 亮色下即使调过对比度也不如深色成立，索性固定（用户 2026-10-23 决定）。
                .preferredColorScheme(.dark)   // 1080×729 这类小屏上 920 宽会顶出屏幕
        }
        .windowToolbarStyle(.unified)
        .defaultSize(width: 980, height: 700)


        .commands {
            // 原生菜单：这是 WebView 版永远给不了的那一层的一部分。
            CommandGroup(replacing: .newItem) {}
            CommandMenu("前往") {
                Button("清理") { post(.clean) }.keyboardShortcut("1", modifiers: .command)
                Button("软件") { post(.software) }.keyboardShortcut("2", modifiers: .command)
                Button("磁盘") { post(.disk) }.keyboardShortcut("3", modifiers: .command)
                Button("系统") { post(.system) }.keyboardShortcut("4", modifiers: .command)
                Button("AI 可调用") { post(.ai) }.keyboardShortcut("5", modifiers: .command)
                Divider()
                Button("重新读取本页") {
                    NotificationCenter.default.post(name: .mcReload, object: nil)
                }
                .keyboardShortcut("r", modifiers: .command)
            }
        }
    }
}

struct RootView: View {
    // 记住上次停在哪个入口：原生 App 的默认期待（重开还在这儿）。
    @AppStorage("selectedSection") private var storedSection: String = SidebarItem.disk.rawValue
    @State private var selection: SidebarItem? = .disk
    @StateObject private var permissions = PermissionStore.shared
    @State private var showPermissions = false
    @Environment(\.colorScheme) private var scheme
    @AppStorage("appLanguage") private var language = AppLanguage.zh.rawValue
    /// 语言菜单：浮层由本视图渲染在最顶层（`popover` 在侧栏 inset 里不渲染，见 LanguagePicker 注释）。
    @State private var showLanguageMenu = false
    /// 侧栏悬停项：给导航加 hover 反馈，选中项另加左侧强调竖条（精致化 2026-12-17）。
    @State private var hoveredSidebar: SidebarItem? = nil

    var body: some View {
        // 不用 NavigationSplitView：它把两个子视图的 frame 持久化到 UserDefaults
        // （键名带视图类型签名），界面一改签名就留下旧记录，分栏按旧高度排版 →
        // 内容整体上移、顶部被标题栏裁掉（2026-10-23 反复出现，自愈也压不住）。
        // 固定两栏没有这个状态，代价只是自己管宽度与分隔线。
        HStack(spacing: 0) {
            // 宽度约束放在**容器**这一层：`List` 自带最小宽度，直接给它 `.frame(width:)`
            // 会被忽略（实测仍是 ~490pt）。这里从外面卡死 + 裁剪。
            sidebar
                .frame(width: 158)
                .clipped()
            Divider()
            detail
        }
        .environment(\.appLanguage, language)
        // 语言菜单浮层：画在**窗口顶层**，因此不会被侧栏裁掉，也能盖住右侧列表。
        // 底层那层近乎透明的 Color 用来接"点外部关闭"。
        .overlay(alignment: .bottomLeading) {
            if showLanguageMenu {
                ZStack(alignment: .bottomLeading) {
                    Color.black.opacity(0.001)
                        .contentShape(Rectangle())
                        .onTapGesture { showLanguageMenu = false }

                    LanguageMenu { showLanguageMenu = false }
                        // 视觉上与语言栏左边缘对齐：语言栏本身有 10pt 外距 + 9pt 内距，
                        // 菜单若也用 10pt 会显得偏右（2026-10-24 用户截图指正）。
                        .padding(.leading, 6)
                        .padding(.bottom, 46)
                }
            }
        }
        .onAppear {
            // SwiftUI 的 `.preferredColorScheme(.dark)` 只管 SwiftUI 自己绘制的部分；
            // **NSScroller / 原生控件仍跟随系统外观**——系统是浅色时，深色界面上会出现
            // 一条浅灰粗滚动条（2026-10-24 用户截图）。设 NSApp 外观后原生部件一起变深。
            NSApp.appearance = NSAppearance(named: .darkAqua)
            // 系统设为"始终显示滚动条"时，深色界面上会出现一条贯穿全高的浅灰粗条。
            // `NSScroller.preferredScrollerStyle` 是**只读**，只能逐个 NSScrollView 设置，
            // 所以要等视图树建好再走一遍（见 hideLegacyScrollers）。
            // List 是懒加载，滚动视图可能晚于 onAppear 创建，所以分几次扫。
            for delay in [0.4, 1.2, 3.0] {
                DispatchQueue.main.asyncAfter(deadline: .now() + delay) {
                    MainWindow.makeScrollersOverlay()
                }
            }
            StatusItemController.shared.sync()
            permissions.refresh()
            // 授权统一收到启动时的一次弹窗里（用户要求）：不授权也照常能用，
            // 只是跳过受保护目录，清理过程中不再反复弹系统框。
            // 只首次弹一次，之后点工具栏盾牌。
            if !permissions.canScanProtected,
               !UserDefaults.standard.bool(forKey: "permissionAsked") {
                UserDefaults.standard.set(true, forKey: "permissionAsked")
                showPermissions = true
            }
            if ProcessInfo.processInfo.environment["MACCLEANER_DEV_PERM"] != nil {
                showPermissions = true
            }
            if let path = ProcessInfo.processInfo.environment["MACCLEANER_DEV_PLAN"], !path.isEmpty {
                selection = .software
                return
            }
            if let restored = SidebarItem(rawValue: storedSection) { selection = restored }
        }
        .onChange(of: selection) { _, newValue in
            if let newValue { storedSection = newValue.rawValue }
            // 切页后新 List 才创建，需要重新把滚动条设成 overlay，
            // 否则又回到系统那条浅灰粗条（2026-10-24 用户截图：软件页/AI 页仍在）。
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) {
                MainWindow.makeScrollersOverlay()
            }
        }
        .sheet(isPresented: $showPermissions) {
            PermissionSheet(store: permissions) { showPermissions = false }
        }
        // 回到前台只做一件事：**对比授权前后值**。
        //
        // 踩过的坑（2026-11-03 用户反馈"我没关 App，只是切出去，切回来又重新扫描了"）：
        // 以前是"点过【去授权】就标记重启"，于是切出去看一眼、什么都没勾再切回来，
        // 整个 App 也会重启一次——勾选状态和扫描结果全丢。
        // 现在只有 `false → true` 真的拿到权限才动作，而且只重启 core 子进程：
        // TCC 判定跟着进程走，界面不需要重启，也就不会闪一下再重扫。
        .onReceive(NotificationCenter.default.publisher(for: NSApplication.didBecomeActiveNotification)) { _ in
            let hadFullDiskAccess = permissions.hasFullDiskAccess
            permissions.refresh()
            if !hadFullDiskAccess, permissions.hasFullDiskAccess {
                Task {
                    await CoreClient.shared.restart()
                    // 权限变了，之前读不到的目录现在能读了：刷新当前页才算准。
                    NotificationCenter.default.post(name: .mcReload, object: nil)
                }
                return
            }
            // 其它授权（如卸载需要的「App 管理」）没有探针，只能沿用"授权后重启"的老办法。
            if UserDefaults.standard.bool(forKey: "needsRestartAfterPermission") {
                UserDefaults.standard.set(false, forKey: "needsRestartAfterPermission")
                AppRelaunch.once()
            }
        }
        .onReceive(NotificationCenter.default.publisher(for: .mcSelectSection)) { note in
            if let raw = note.object as? String, let item = SidebarItem(rawValue: raw) {
                selection = item
            }
        }
    }

    /// 侧栏：List 自带正确的行高与滚动；选中底色由我们画（系统蓝不跟品牌色）。
    private var sidebar: some View {
        List {
            ForEach(SidebarItem.allCases, id: \.self) { item in
                Button {
                    withAnimation(.easeOut(duration: 0.15)) { selection = item }
                } label: {
                    HStack(spacing: 10) {
                        // 左侧强调竖条：只在选中时出现，一眼看清当前页（精致化 2026-12-17）。
                        RoundedRectangle(cornerRadius: 1.5)
                            .fill(Theme.accent)
                            .frame(width: 3, height: 18)
                            .opacity(selection == item ? 1 : 0)
                        Image(systemName: item.symbol)
                            .frame(width: 17)
                            .foregroundStyle(selection == item ? Theme.accentText(scheme) : .secondary)
                        L(item.titleKey)
                            .font(.system(size: 13, weight: selection == item ? .semibold : .regular))
                            .foregroundStyle(selection == item ? Theme.accentText(scheme) : .primary)
                        Spacer(minLength: 0)
                    }
                    .padding(.vertical, 6)
                    .padding(.horizontal, 8)
                    .contentShape(RoundedRectangle(cornerRadius: 8))
                }
                .buttonStyle(.plain)
                .listRowInsets(EdgeInsets(top: 1, leading: 2, bottom: 1, trailing: 6))
                .listRowBackground(
                    RoundedRectangle(cornerRadius: 8)
                        .fill(selection == item ? Theme.accentFill(scheme)
                              : (hoveredSidebar == item ? Theme.cardFill(scheme) : Color.clear))
                        .padding(.horizontal, 4)
                )
                .onHover { inside in
                    hoveredSidebar = inside ? item : nil
                }
                .listRowSeparator(.hidden)
                .accessibilityAddTraits(selection == item ? [.isSelected] : [])
                .accessibilityLabel(item.title)
            }
        }
        .listStyle(.sidebar)
        .scrollContentBackground(.hidden)
        // 侧栏的滚动条同样是深色底上的浅灰粗条，一并隐藏。
        .scrollIndicators(.never)
        // 宽度按**最长可见内容**定：`Language  English` 那行约 130pt，加两侧内边距取 158。
        // 原来 186 是为中文标签留的，切到英文后右侧空出 130pt，选中块被拉得很长。
        .safeAreaInset(edge: .bottom, spacing: 0) {
            VStack(spacing: 0) {
                Divider().opacity(0.4)
                HStack(spacing: 0) {
                    LanguagePicker(isOpen: $showLanguageMenu)
                    Spacer(minLength: 0)
                }
                .padding(.horizontal, 10)
                // **与右侧完全同构**：内容固定 48pt + Divider 1pt = 49pt。
                // 之前写在外层的 `.frame(height: 49)` 没生效（实测左 27pt / 右 49pt，
                // 差 22pt，2026-10-24 用像素测量才确认），必须把高度压在内层内容上。
                .frame(height: 48)
            }
            .background(.regularMaterial)
        }
    }

    /// 详情：不套额外容器（历史上套 VStack 会压垮布局）。
    @ViewBuilder
    private var detail: some View {
        Group {
            switch selection ?? .disk {
            case .clean: CleanView()
            case .software: SoftwareView()
            case .disk: DiskView()
            case .system: SystemView()
            case .ai: ToolsView()
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(PageBackground())
        .toolbar {
            if !permissions.canScanProtected {
                ToolbarItem(placement: .primaryAction) {
                    Button {
                        showPermissions = true
                    } label: {
                        Label("权限", systemImage: "lock.shield")
                    }
                    .help("有几个受保护目录读不到；点这里可以一次勾选授权")
                }
            }
            ToolbarItem(placement: .primaryAction) {
                Button {
                    StatusItemController.shared.toggle()
                } label: {
                    Label("菜单栏图标", systemImage: "menubar.rectangle")
                }
                .help("在菜单栏显示 Mac Cleaner 图标（菜单栏挤的话可以关掉）")
            }
        }
    }
}

struct PlaceholderView: View {
    let title: String
    let detail: String

    var body: some View {
        VStack(spacing: 8) {
            Image(systemName: "hammer.fill").font(.system(size: 28)).foregroundStyle(.tertiary)
            Text(title).font(.title3.weight(.semibold))
            Text(detail).font(.callout).foregroundStyle(.secondary)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }
}

/// 自动重启：授权后 TCC 只在**新进程**里生效。
enum AppRelaunch {
    static func once() {
        let opener = Process()
        opener.executableURL = URL(fileURLWithPath: "/usr/bin/open")
        opener.arguments = ["-n", Bundle.main.bundleURL.path]
        try? opener.run()
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.4) {
            NSApp.terminate(nil)
        }
    }
}
