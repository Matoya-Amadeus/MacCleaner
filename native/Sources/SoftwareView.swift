import AppKit
import SwiftUI
import UniformTypeIdentifiers

/// 软件页：卸载 / 更新 / 残留（原来是三个侧栏入口，2026-10-22 合并）。
struct SoftwareView: View {
    enum Tab: String, CaseIterable, Identifiable {
        case uninstall, updates, orphans
        var id: String { rawValue }
        var titleKey: String {
            switch self {
            case .uninstall: return "tab.uninstall"
            case .updates: return "tab.updates"
            case .orphans: return "tab.orphans"
            }
        }

        var title: String {
            switch self {
            case .uninstall: return L10n.t("tab.uninstall", UserDefaults.standard.string(forKey: "appLanguage") ?? "zh")
            case .updates: return L10n.t("tab.updates", UserDefaults.standard.string(forKey: "appLanguage") ?? "zh")
            case .orphans: return L10n.t("tab.orphans", UserDefaults.standard.string(forKey: "appLanguage") ?? "zh")
            }
        }
    }

    @Environment(\.appLanguage) private var language

    @State private var tab: Tab = .uninstall
    /// 页头右侧的「读取于」：三个 tab 各自扫描完成后回填。
    @State private var headerStamp: Date?

    private static let clock: DateFormatter = {
        let formatter = DateFormatter()
        formatter.dateFormat = "HH:mm"
        return formatter
    }()

    var body: some View {
        VStack(spacing: 0) {
            PageHeader(title: L10n.t("software.title", language), subtitle: L10n.t("software.subtitle", language)) {
                // 读取时间跟标题同行右侧（用户 2026-10-24 要求），不再挤在筛选行末。
                if let headerStamp {
                    Text("\(L10n.t("common.updated", language)) \(Self.clock.string(from: headerStamp))")
                        .font(.caption2).foregroundStyle(.tertiary)
                }
            }

            ChipPicker(options: Tab.allCases.map { ($0, L10n.t($0.titleKey, language)) }, selection: $tab)
                .padding(.bottom, 10)

            switch tab {
            case .uninstall:
                UninstallListView(onStamp: { headerStamp = $0 })
            case .updates:
                UpdatesListView(onStamp: { headerStamp = $0 })
            case .orphans:
                OrphansListView(onStamp: { headerStamp = $0 })
            }
        }
        .onAppear {
            // 开发钩子：MACCLEANER_DEV_TAB=updates|orphans 直接落到对应分段（截图/验收用）。
            if let raw = ProcessInfo.processInfo.environment["MACCLEANER_DEV_TAB"],
               let target = Tab(rawValue: raw) {
                tab = target
            }
        }
    }
}
