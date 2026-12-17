import SwiftUI

/// 清理页：推荐清理 / 大文件（原侧栏两个入口，2026-10-22 合并）。
struct CleanView: View {
    enum Tab: String, CaseIterable, Identifiable {
        case recommended, large
        var id: String { rawValue }
        var titleKey: String {
            switch self {
            case .recommended: return "tab.recommended"
            case .large: return "tab.large"
            }
        }

        var title: String {
            switch self {
            case .recommended: return L10n.t("tab.recommended", UserDefaults.standard.string(forKey: "appLanguage") ?? "zh")
            case .large: return L10n.t("tab.large", UserDefaults.standard.string(forKey: "appLanguage") ?? "zh")
            }
        }
    }

    @Environment(\.appLanguage) private var language

    @State private var tab: Tab = .recommended
    /// 扫描时间：页头右侧显示，由 RecommendedView 扫描后回填。
    @State private var scannedAt: Date?

    private static let clock: DateFormatter = {
        let formatter = DateFormatter()
        formatter.dateFormat = "HH:mm"
        return formatter
    }()

    var body: some View {
        VStack(spacing: 0) {
            PageHeader(title: L10n.t("clean.title", language), subtitle: L10n.t("clean.subtitle", language)) {
                if let scannedAt {
                    Text("\(L10n.t("common.updated", language)) \(Self.clock.string(from: scannedAt))")
                        .font(.caption2).foregroundStyle(.tertiary)
                }
            }

            ChipPicker(options: Tab.allCases.map { ($0, L10n.t($0.titleKey, language)) }, selection: $tab)
                .padding(.bottom, 10)

            switch tab {
            case .recommended: RecommendedView(scannedAt: $scannedAt)
            case .large: LargeFilesView()
            }
        }
    }
}

// MARK: - 推荐清理

struct RecommendedView: View {
    @Environment(\.appLanguage) private var language
    /// 当前悬停的行 id（行用函数渲染，不能各自持有 @State）。
    @State private var hoveringId: String?
    /// 与软件页/AI 页一致：搜索框放在筛选行最右（三页头部因此等高）。
    @State private var search = ""
    @State private var groups: [Group] = []
    @State private var checked: Set<String> = []
    @State private var loading = false
    @State private var scanning = false
    @Binding var scannedAt: Date?
    @State private var filter: SelectionFilter = .all
    @State private var category: String?
    @State private var error: String?
    @State private var notice: String?
    @State private var confirming = false
    @StateObject private var timer = ElapsedTimer()
    @State private var busy = false
    @State private var completion: CleanCompletion?
    /// 授权状态用 @ObservedObject 订阅：用户在系统设置里勾上之后，这一页要立刻不再提示。
    @ObservedObject private var permissions = PermissionStore.shared

    struct Item: Identifiable {
        let id: String          // target_id
        let name: String
        let path: String
        let bytes: Int64
        let risk: String
        let recoverable: Bool
        /// 落在 macOS 的 TCC 保护位置（Safari 等 Apple 应用数据）：没授权就只能跳过。
        var needsFullDiskAccess: Bool = false
    }

    struct Group: Identifiable {
        var id: String { key }
        let key: String
        let label: String
        let hint: String
        let items: [Item]
    }

    private var checkedBytes: Int64 {
        groups.flatMap(\.items).filter { checked.contains($0.id) }.reduce(0) { $0 + $1.bytes }
    }

    private var riskyChecked: Bool {
        groups.flatMap(\.items).contains { checked.contains($0.id) && $0.risk != "low" }
    }

    /// 勾选里有多少项**因为没授权就清不掉**。确认面板据此当场给授权入口，
    /// 而不是等清理跑完再报一条看不懂的错误。
    private var checkedNeedingPermission: Int {
        guard !permissions.hasFullDiskAccess else { return 0 }
        return groups.flatMap(\.items).filter { checked.contains($0.id) && $0.needsFullDiskAccess }.count
    }

    var body: some View {
        VStack(spacing: 0) {
            if let error {
                StatusBanner(level: .error, text: error)
            } else if let notice {
                StatusBanner(level: .info, text: notice)
            }

            if groups.isEmpty {
                scanningView
            } else {
                HStack(spacing: 12) {
                    SelectAllToggle(
                        isOn: !filteredGroups.isEmpty
                            && filteredGroups.flatMap { $0.items.map(\.id) }.allSatisfy(checked.contains),
                        count: (
                            selected: filteredGroups.flatMap { $0.items.map(\.id) }.filter(checked.contains).count,
                            total: filteredGroups.flatMap { $0.items.map(\.id) }.count
                        )
                    ) { on in
                        let ids = filteredGroups.flatMap { $0.items.map(\.id) }
                        if on { checked.formUnion(ids) } else { checked.subtract(ids) }
                    }
                    FilterBar(status: $filter, category: $category, categories: categories)
                    Spacer(minLength: 12)
                    InlineSearchField(text: $search, placeholder: L10n.t("search.rows", language))
                }
                .padding(.horizontal, 20)
                .padding(.top, 6)

                List {
                    ForEach(filteredGroups) { group in
                        // 表头当普通行，不用 Section：Section 的表头会**吸顶**，
                        // 多行表头（标题+占比条+提示）会把首行盖住（2026-10-23 用户截图）。
                        sectionHeader(group)
                            .listSectionHeaderRow()
                        ForEach(group.items) { item in row(item) }
                    }
                }
                .listStyle(.inset)
                // 让 PageBackground 的绿色渐变透出来（否则 List 自带的不透明背景
                // 会在筛选栏下方"切断"绿底，软件页因为别的原因没断，看着不一致）。
                .scrollContentBackground(.hidden)
                // 行高默认 28+，组内显得松；压到 24 让"同组更紧"成立。
                .environment(\.defaultMinListRowHeight, 24)
                // 系统粗滚动条在深色底上是一条扎眼的浅灰长条（用户 2026-10-24 反馈）。
                // 隐藏指示器，滚轮/触控板照常滚动。
                .scrollIndicators(.never)
                // 顶部留一点，表头不至于顶着筛选栏；底部留一点，最后一行不被底栏压住。
                .contentMargins(.top, 6, for: .scrollContent)
                .contentMargins(.bottom, 14, for: .scrollContent)
            }

            Divider()
            HStack {
                Text(language == "en"
                     ? "Selected \(checked.count) · \(ByteText.format(checkedBytes))"
                     : "已选 \(checked.count) 项 · \(ByteText.format(checkedBytes))")
                    .font(.callout.weight(.medium)).monospacedDigit()
                Spacer()
                Button(language == "en" ? "Clean \(checked.count)" : "清理 \(checked.count) 项") {
                    confirming = true
                }
                .buttonStyle(PrimaryButtonStyle())
                .keyboardShortcut(.defaultAction)
                .disabled(checked.isEmpty)
            }
            .padding(.horizontal, 16)
            .frame(height: 48)
        }
        .task {
            if groups.isEmpty { await scan() }
            // 开发钩子：MACCLEANER_DEV_COMPLETION=1 时直接弹一张样例完成页，便于截图/验收。
            if ProcessInfo.processInfo.environment["MACCLEANER_DEV_COMPLETION"] != nil, completion == nil {
                completion = CleanCompletion(
                    recoverableBytes: 2_570_000_000,
                    freedBytes: 0,
                    skipped: [(path: "/Users/x/Library/Caches/com.demo/locked.db", reason: "permission denied")],
                    receiptPath: "/Users/x/.maccleaner/receipts/cleanup-2026-10-22.json"
                )
            }
        }
        .onReceive(NotificationCenter.default.publisher(for: .mcReload)) { _ in
            Task { await scan() }
        }
        .progressOverlay(busy, title: "正在清理…", detail: "移入废纸篓，可在废纸篓里恢复",
                         onCancel: { Task { await CoreClient.shared.cancelCurrent() } }, timer: timer)
        .sheet(item: $completion) { sheet in
            CompletionSheet(completion: sheet) { completion = nil }
        }
        .sheet(isPresented: $confirming) {
            ConfirmCleanSheet(
                count: checked.count,
                bytes: checkedBytes,
                hasRisk: riskyChecked,
                needsPermissionCount: checkedNeedingPermission,
                onConfirm: { Task { await performClean() } },
                onOpenSettings: {
                    // 面板挡着系统设置，先收起来；授权后回来自动重启（didBecomeActive）。
                    confirming = false
                    permissions.openFullDiskAccessSettings()
                },
                onCancel: { confirming = false }
            )
        }
    }

    /// 三态：没扫过 / 正在扫 / **扫完了但没东西**。
    /// 之前后两种共用"还没有扫描"，用户会以为没执行（2026-10-23 截图里就是）。
    private var scanningView: some View {
        VStack(spacing: 10) {
            if scanning {
                ProgressView()
                Text("正在扫描可清理项…").font(.callout).foregroundStyle(.secondary)
                Text("只读扫描：读取大小与修改时间，不会改动任何文件。")
                    .font(.caption).foregroundStyle(.tertiary)
            } else if let scannedAt {
                Image(systemName: "checkmark.circle")
                    .font(.title2).foregroundStyle(.secondary)
                Text("没有可清理项").font(.callout).foregroundStyle(.secondary)
                Text("扫描于 \(Self.clock.string(from: scannedAt)) · 只读，未改动任何文件")
                    .font(.caption).foregroundStyle(.tertiary)
                Button("再扫一次") { Task { await scan() } }
            } else {
                Image(systemName: "sparkles").font(.title2).foregroundStyle(.secondary)
                Text("还没有扫描").font(.callout).foregroundStyle(.secondary)
                Text("只读扫描：读取大小与修改时间，不会改动任何文件。")
                    .font(.caption).foregroundStyle(.tertiary)
                Button("开始扫描") { Task { await scan() } }
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }

    private static let clock: DateFormatter = {
        let formatter = DateFormatter()
        formatter.dateFormat = "HH:mm"
        return formatter
    }()

    private func row(_ item: Item) -> some View {
        Toggle(isOn: Binding(
            get: { checked.contains(item.id) },
            set: { isOn in
                if isOn { checked.insert(item.id) } else { checked.remove(item.id) }
            }
        )) {
            HStack(spacing: 10) {
                Image(systemName: symbol(for: item))
                    .frame(width: 20).foregroundStyle(.secondary)
                VStack(alignment: .leading, spacing: 1) {
                    HStack(spacing: 6) {
                        Text(item.name).lineLimit(1)
                        if item.risk != "low" {
                            Text("需确认").font(.caption2)
                                .padding(.horizontal, 5).padding(.vertical, 1)
                                .background(Color.orange.opacity(0.16), in: Capsule())
                                .foregroundStyle(.orange)
                        }
                        // 没授权就清不掉的项，先在行上标出来：用户不会在点了清理之后
                        // 才发现"Safari 缓存怎么没动"（2026-11-03 用户反馈）。
                        if item.needsFullDiskAccess && !permissions.hasFullDiskAccess {
                            Text("需要权限").font(.caption2)
                                .padding(.horizontal, 5).padding(.vertical, 1)
                                .background(Color.secondary.opacity(0.14), in: Capsule())
                                .foregroundStyle(.secondary)
                        }
                    }
                    Text(displayPath(item.path)).font(.caption2).foregroundStyle(.tertiary).lineLimit(1)
                }
                Spacer(minLength: 8)
                Text(ByteText.format(item.bytes)).monospacedDigit().foregroundStyle(.secondary)
            }
        }
        .toggleStyle(.checkbox)
        // 格式塔·接近性：组**内**要明显紧于组间，所以行内竖向留白收到 1。
        .padding(.vertical, 1)
        // 组内不再画分隔线：同组是一整块，线会把"紧凑"切成一条条。
        // 代价是行边界变弱 → 用悬停高亮补回来（也让"整行可点"更明显）。
        .listRowSeparator(.hidden)
        .listRowBackground(
            RoundedRectangle(cornerRadius: 6)
                .fill(hoveringId == item.id ? Color.white.opacity(0.045) : Color.clear)
                .padding(.horizontal, 6)
        )
        .onHover { inside in hoveringId = inside ? item.id : nil }
        // 与卸载行同一套右键：目标是一条目录时，"看一眼再决定"比盲勾更常见。
        .contextMenu {
            Button("在 Finder 中显示") { Task { await reveal(item.path) } }
            Button("拷贝路径") { copy(item.path) }
        }
    }

    private func reveal(_ path: String) async {
        do {
            _ = try await CoreClient.shared.request("files.reveal", args: ["path": .string(path)])
        } catch {
            self.error = error.localizedDescription
        }
    }

    private func copy(_ path: String) {
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(path, forType: .string)
    }

    private func symbol(for item: Item) -> String {
        switch item.id {
        case "browser-caches": return "safari"
        case "trash": return "trash"
        case "user-downloads", "user-files": return "arrow.down.circle"
        case "docker": return "shippingbox"
        default: return "internaldrive"
        }
    }

    private func displayPath(_ path: String) -> String {
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        return path.hasPrefix(home) ? "~" + path.dropFirst(home.count) : path
    }

    /// 分组标题：名称 · 项数 / 本组合计 / 占可清理总量的比例 + 一条相对条。
    /// 目的是回答"清哪组最划算"——只看单项大小时，用户要在几屏之间心算。
    private func sectionHeader(_ group: Group) -> some View {
        let groupBytes = group.items.reduce(Int64(0)) { $0 + $1.bytes }
        let totalBytes = groups.reduce(Int64(0)) { sum, item in
            sum + item.items.reduce(Int64(0)) { $0 + $1.bytes }
        }
        let ratio = totalBytes > 0 ? Double(groupBytes) / Double(totalBytes) : 0
        // 排版：左侧组名，右侧把「条 + 金额 + 百分比」收成**一个视觉单元**。
        // 之前条单独占一行、数字在另一行右端，眼睛要在两行之间来回找对应关系；
        // 现在条紧贴数字左侧，垂直居中，读作「▬▬ 2.33 GB · 58%」一句话。
        // 排版：把「组名 + 说明」和「条 + 金额 + 百分比」当成**两个块**，
        // 左右并排、垂直居中对齐。之前数据块只跟标题那一行对齐，
        // 说明文字孤零零挂在下面，看着像两块错位的东西（用户 2026-10-24 截图）。
        return HStack(alignment: .center, spacing: 12) {
            VStack(alignment: .leading, spacing: 2) {
                Text("\(group.label) · \(group.items.count)")
                    .font(.caption.weight(.medium))
                    .foregroundStyle(.primary)
                if !group.hint.isEmpty {
                    Text(group.hint)
                        .font(.caption2)
                        .foregroundStyle(.tertiary)
                        .lineLimit(1)
                        .truncationMode(.tail)
                }
            }
            // 固定列宽：标题块宽度一致，右边数据块的起点才会对齐；
            // 同时**不再用 Spacer 把它推到最右**——中间留 500pt 空白会让
            // 「组名」和「它的大小」看起来像两件无关的事（用户 2026-10-24 截图）。
            .frame(width: 260, alignment: .leading)
            HStack(spacing: 6) {
                MiniBar(ratio: ratio, width: 54, height: 4)
                    .frame(width: 54, height: 4)
                Text(ByteText.format(groupBytes))
                    .font(.caption2).monospacedDigit()
                    .foregroundStyle(.secondary)
                Text("\(Int((ratio * 100).rounded()))%")
                    .font(.caption2).monospacedDigit()
                    .foregroundStyle(.tertiary)
            }
            .fixedSize()
            Spacer(minLength: 0)
        }
        .padding(.top, 2)
    }

    private var filteredGroups: [Group] {
        groups.compactMap { group -> Group? in
            if let category, group.key != category { return nil }
            let needle = search.trimmingCharacters(in: .whitespaces).lowercased()
            let items = group.items.filter { item in
                let matchesSearch = needle.isEmpty
                    || item.name.lowercased().contains(needle)
                    || item.path.lowercased().contains(needle)
                guard matchesSearch else { return false }
                switch filter {
                case .all: return true
                case .selected: return checked.contains(item.id)
                case .unselected: return !checked.contains(item.id)
                }
            }
            return items.isEmpty ? nil : Group(key: group.key, label: group.label, hint: group.hint, items: items)
        }
    }

    private var categories: [(label: String, count: Int)] {
        groups.map { (label: $0.label, count: $0.items.count) }
    }

    private func scan() async {
        scanning = true
        defer { scanning = false }
        do {
            // 没授权就**不碰**受保护目录（否则 macOS 会为每个文件夹各弹一次框）。
            let skipProtected = !PermissionStore.shared.canScanProtected
            let data = try await CoreClient.shared.request(
                "review.payload",
                args: skipProtected
                    ? ["skip_protected": .bool(true), "lang": .string(language)]
                    : ["lang": .string(language)]
            )
            groups = (data["groups"]?.arrayValue ?? []).compactMap { group in
                guard let key = group["key"]?.stringValue, let label = group["label"]?.stringValue else { return nil }
                let items = (group["items"]?.arrayValue ?? []).compactMap { raw -> Item? in
                    guard let id = raw["target_id"]?.stringValue, let name = raw["name"]?.stringValue else { return nil }
                    return Item(
                        id: id,
                        name: name,
                        path: raw["path"]?.stringValue ?? "",
                        bytes: raw["allocated_bytes"]?.intValue ?? 0,
                        risk: raw["risk"]?.stringValue ?? "low",
                        recoverable: raw["recoverable"]?.boolValue ?? true,
                        needsFullDiskAccess: raw["needs_full_disk_access"]?.boolValue ?? false
                    )
                }
                return items.isEmpty ? nil : Group(key: key, label: label, hint: group["hint"]?.stringValue ?? "", items: items)
            }
            // 低风险默认勾上（与旧界面同一规则）；"你的文件"这类要用户自己点。
            checked = Set(groups.filter { $0.key != "user" && $0.key != "trash" && $0.key != "system" }
                .flatMap(\.items).filter { $0.risk == "low" }.map(\.id))
            scannedAt = Date()
            error = nil
        } catch {
            self.error = error.localizedDescription
        }
    }

    private func performClean() async {
        confirming = false
        let approved = checked.sorted()
        // 指纹确认（没有 Touch ID 的机器直接放行，见 BiometricGate 的注释）。
        guard await BiometricGate.confirm(reason: "确认清理 \(approved.count) 项") else { return }

        busy = true
        timer.start()
        defer {
            busy = false
            timer.stop()
        }
        do {
            let result = try await CoreClient.shared.request(
                "clean",
                args: ["approved_ids": .array(approved.map { .string($0) }),
                       "selected_ids": .array(approved.map { .string($0) }),
                       // 让**内核**也守一遍：没授权就不碰 Downloads/Desktop/Documents，
                       // 否则执行阶段一碰就弹系统授权框（界面过滤挡不住执行）。
                       "skip_protected": .bool(!PermissionStore.shared.canScanProtected)],
                timeout: 1800  // 清理可能搬大量文件；默认 120s 会误判超时
            )
            // 完成页数据由内核给（口径统一）：可恢复 / 实际释放 / 跳过原因。
            if let payload = result["completion"], let object = payload.objectValue {
                let skipped = (object["skipped_items"]?.arrayValue ?? []).compactMap { item -> (String, String)? in
                    guard let path = item["path"]?.stringValue else { return nil }
                    return (path, item["reason"]?.stringValue ?? "")
                }
                completion = CleanCompletion(
                    recoverableBytes: object["recoverable_bytes"]?.intValue ?? 0,
                    freedBytes: object["actual_freed_bytes"]?.intValue ?? 0,
                    skipped: skipped.map { (path: $0.0, reason: $0.1) },
                    receiptPath: object["receipt_path"]?.stringValue ?? "",
                    cancelled: result["cancelled"]?.boolValue ?? false
                )
            } else {
                let moved = result["moved_count"]?.intValue ?? 0
                notice = "已把 \(moved) 项移入废纸篓；可在废纸篓里恢复"
            }
            let movedCount = result["moved_count"]?.intValue ?? 0
            RecentActivity.record("清理 \(movedCount) 项")
            await Notifier.post(title: "清理完成", body: "已把 \(movedCount) 项移入废纸篓，可在废纸篓里恢复")
            checked = []
            await scan()
        } catch {
            self.error = error.localizedDescription
        }
    }
}

// MARK: - 确认（安全规则：高风险再确认一次）

struct ConfirmCleanSheet: View {
    let count: Int
    let bytes: Int64
    let hasRisk: Bool
    /// 勾选里因为缺「完全磁盘访问权限」而清不掉的数量（在确认这一步就说清楚）。
    var needsPermissionCount: Int = 0
    let onConfirm: () -> Void
    var onOpenSettings: () -> Void = {}
    let onCancel: () -> Void

    @State private var riskAcknowledged = false

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("确认清理").font(.headline)
            Text("将把 \(count) 项（\(ByteText.format(bytes))）移入废纸篓。")
                .font(.callout)
            Text("移入废纸篓后可以恢复；清空废纸篓才会真正释放空间。")
                .font(.caption).foregroundStyle(.secondary)

            if needsPermissionCount > 0 {
                HStack(alignment: .top, spacing: 8) {
                    Image(systemName: "lock.shield").foregroundStyle(.orange)
                    VStack(alignment: .leading, spacing: 3) {
                        Text("其中 \(needsPermissionCount) 项需要「完全磁盘访问权限」")
                            .font(.callout.weight(.medium))
                        Text("没有授权时它们会被跳过（Safari / 邮件 / 信息这类 Apple 应用数据）。授权后 App 会自动重启，再清一次即可。")
                            .font(.caption).foregroundStyle(.secondary)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                    Spacer(minLength: 6)
                    Button("去授权", action: onOpenSettings).controlSize(.small)
                }
                .padding(10)
                .background(Color.orange.opacity(0.10), in: RoundedRectangle(cornerRadius: 8))
            }

            if hasRisk {
                Toggle("包含需要你确认的项目（Downloads / 安装包 / 容器等）", isOn: $riskAcknowledged)
                    .toggleStyle(.checkbox)
                    .font(.callout)
            }

            HStack {
                Spacer()
                Button("取消", action: onCancel).keyboardShortcut(.cancelAction)
                Button("移入废纸篓", action: onConfirm)
                    .keyboardShortcut(.defaultAction)
                    .disabled(hasRisk && !riskAcknowledged)
            }
        }
        .padding(20)
        .frame(width: 440)
    }
}

// MARK: - 大文件

struct LargeFilesView: View {
    @State private var items: [Item] = []
    @State private var checked: Set<String> = []
    @State private var loading = false
    @State private var busy = false
    @State private var error: String?
    @State private var notice: String?
    @State private var result: OperationResult?
    @StateObject private var applyTimer = ElapsedTimer()
    @StateObject private var timer = ElapsedTimer()

    struct Item: Identifiable {
        var id: String { path }
        let name: String
        let path: String
        let bytes: Int64
    }

    private var checkedBytes: Int64 {
        items.filter { checked.contains($0.id) }.reduce(0) { $0 + $1.bytes }
    }

    var body: some View {
        VStack(spacing: 0) {
            if let error {
                Label(error, systemImage: "exclamationmark.triangle.fill").foregroundStyle(.red).padding(12)
            }
            if let notice {
                Text(notice).font(.callout).foregroundStyle(.secondary).padding(.top, 8)
            }

            if loading {
                ProgressView("正在扫描大文件…").frame(maxWidth: .infinity, maxHeight: .infinity)
            } else if items.isEmpty {
                Text("没有超过阈值的文件").foregroundStyle(.secondary)
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
            } else {
                List {
                    ForEach(items) { item in
                        Toggle(isOn: Binding(
                            get: { checked.contains(item.id) },
                            set: { isOn in
                                if isOn { checked.insert(item.id) } else { checked.remove(item.id) }
                            }
                        )) {
                            HStack(spacing: 10) {
                                Image(systemName: "doc").frame(width: 20).foregroundStyle(.secondary)
                                VStack(alignment: .leading, spacing: 1) {
                                    Text(item.name).lineLimit(1)
                                    Text(item.path).font(.caption2).foregroundStyle(.tertiary).lineLimit(1).truncationMode(.middle)
                                }
                                Spacer(minLength: 8)
                                Text(ByteText.format(item.bytes)).monospacedDigit().foregroundStyle(.secondary)
                            }
                        }
                        .toggleStyle(.checkbox)
                        .contextMenu {
                            Button("在 Finder 中显示") { Task { await revealFile(item.path) } }
                            Button("拷贝路径") { copyFile(item.path) }
                        }
                    }
                }
                .listStyle(.inset)
            }

            Divider()
            HStack {
                Text("已选 \(checked.count) 个 · \(ByteText.format(checkedBytes))")
                    .font(.callout.weight(.medium)).monospacedDigit()
                Spacer()
                Button("移入废纸篓 \(checked.count) 个") { Task { await trash() } }
                    .keyboardShortcut(.defaultAction)
                    .disabled(checked.isEmpty)
            }
            .padding(.horizontal, 16)
            .frame(height: 48)
        }
        .task { if items.isEmpty { await load() } }
        .onReceive(NotificationCenter.default.publisher(for: .mcReload)) { _ in
            Task { await load() }
        }
        .progressOverlay(loading, title: "正在扫描大文件…", detail: "只读，不会改动任何文件", timer: timer)
        .progressOverlay(busy, title: "正在移入废纸篓…", detail: "每项开始前会检查一次取消",
                         onCancel: { Task { await CoreClient.shared.cancelCurrent() } }, timer: applyTimer)
        .sheet(item: $result) { sheet in
            ResultSheet(result: sheet) { result = nil }
        }
    }

    private func load() async {
        loading = true
        defer { loading = false }
        do {
            let data = try await CoreClient.shared.request("large.list")
            items = (data["items"]?.arrayValue ?? []).compactMap { raw in
                guard let path = raw["path"]?.stringValue else { return nil }
                return Item(
                    name: raw["name"]?.stringValue ?? URL(fileURLWithPath: path).lastPathComponent,
                    path: path,
                    bytes: raw["bytes"]?.intValue ?? 0
                )
            }
            error = nil
        } catch {
            self.error = error.localizedDescription
        }
    }

    private func revealFile(_ path: String) async {
        do {
            _ = try await CoreClient.shared.request("files.reveal", args: ["path": .string(path)])
        } catch {
            self.error = error.localizedDescription
        }
    }

    private func copyFile(_ path: String) {
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(path, forType: .string)
    }

    private func trash() async {
        let paths = checked.sorted()
        guard await BiometricGate.confirm(reason: "确认移走 \(paths.count) 个大文件") else { return }
        busy = true
        applyTimer.start()
        defer {
            busy = false
            applyTimer.stop()
        }
        do {
            let result = try await CoreClient.shared.request(
                "files.trash", args: ["paths": .array(paths.map { .string($0) })]
            )
            if let outcome = OperationResult.from(result["result"], canOpenTrash: true) {
                self.result = outcome
            } else {
                let moved = (result["moved"]?.arrayValue ?? []).count
                notice = "已把 \(moved) 个文件移入废纸篓"
            }
            RecentActivity.record("移走 \(paths.count) 个大文件")
            await Notifier.post(title: "大文件已移入废纸篓", body: "移走 \(paths.count) 个，可在废纸篓里恢复")
            checked = []
            await load()
        } catch {
            self.error = error.localizedDescription
        }
    }
}
