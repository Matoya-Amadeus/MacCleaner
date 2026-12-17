import AppKit
import SwiftUI
import UniformTypeIdentifiers

// MARK: - 残留

struct OrphansListView: View {
    var onStamp: (Date) -> Void = { _ in }
    @Environment(\.appLanguage) private var language
    @State private var hoveringID: String?
    @State private var groups: [Group] = []
    @State private var checked: Set<String> = []
    @State private var loading = false
    @State private var applying = false
    @State private var error: String?
    @State private var notice: String?
    @State private var result: OperationResult?
    @State private var scannedAt: Date?
    @State private var filter: SelectionFilter = .all
    @State private var category: String?
    @StateObject private var timer = ElapsedTimer()

    struct Item: Identifiable {
        var id: String { path }
        let path: String
        let name: String
        let bytes: Int64
    }

    struct Group: Identifiable {
        var id: String { label }
        let label: String
        let items: [Item]
    }

    private var allItems: [Item] { groups.flatMap(\.items) }
    private var checkedBytes: Int64 {
        allItems.filter { checked.contains($0.id) }.reduce(0) { $0 + $1.bytes }
    }

    var body: some View {
        VStack(spacing: 0) {
            if let error {
                StatusBanner(level: .error, text: error)
            } else if let notice {
                StatusBanner(level: .info, text: notice)
            }

            if loading {
                ProgressView("扫描残留…（会读 LaunchServices，可能要几秒）")
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
            } else if groups.isEmpty {
                Text("没有发现残留").foregroundStyle(.secondary)
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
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
                    Spacer()
                }
                .padding(.horizontal, 20)
                .padding(.top, 6)

                List {
                    ForEach(filteredGroups) { group in
                                                Text("\(group.label) · \(group.items.count)").font(.caption.weight(.medium)).foregroundStyle(.secondary)
                            .listSectionHeaderRow()
                                                ForEach(group.items) { item in
                                                    Toggle(isOn: Binding(
                                                        get: { checked.contains(item.id) },
                                                        set: { isOn in
                                                            if isOn { checked.insert(item.id) } else { checked.remove(item.id) }
                                                        }
                                                    )) {
                                                        HStack(spacing: 10) {
                                                            Image(systemName: "questionmark.folder").frame(width: 20).foregroundStyle(.secondary)
                                                            VStack(alignment: .leading, spacing: 1) {
                                                                Text(item.name).lineLimit(1)
                                                                Text(displayPath(item.path))
                                                                    .font(.caption2).foregroundStyle(.tertiary)
                                                                    .lineLimit(1).truncationMode(.middle)
                                                            }
                                                            Spacer(minLength: 8)
                                                            Text(ByteText.format(item.bytes)).monospacedDigit().foregroundStyle(.secondary)
                                                        }
                                                    }
                                                    .toggleStyle(.checkbox)
                                                    .rowHover(item.id, hoveringID: $hoveringID)
                                                }
                                            

                    }
                }
                .listStyle(.inset)
                .scrollIndicators(.never)
                .contentMargins(.top, 6, for: .scrollContent)
                .contentMargins(.bottom, 14, for: .scrollContent)
            }

            Divider()
            HStack {
                Text(language == "en"
                     ? "Selected \(checked.count) · \(ByteText.format(checkedBytes))"
                     : "已选 \(checked.count) 项 · \(ByteText.format(checkedBytes))"
                     + (scannedAt.map { " · 读取于 \(Self.clock.string(from: $0))" } ?? ""))
                    .font(.callout.weight(.medium)).monospacedDigit()
                Spacer()
                Button {
                    Task { await apply() }
                } label: {
                    if applying { ProgressView().controlSize(.small) }
                    else {
                        Text(checked.isEmpty
                             ? L10n.t("action.trash", language)
                             : (language == "en" ? "Move \(checked.count) to Trash" : "移入废纸篓 \(checked.count) 项"))
                    }
                }
                .keyboardShortcut(.defaultAction)
                .disabled(checked.isEmpty || applying)
            }
            .padding(.horizontal, 16)
            .frame(height: 48)
        }
        .task {
            if groups.isEmpty { await load() }
            // 开发钩子：MACCLEANER_DEV_RESULT=1 弹一张样例结果页（截图/验收用）。
            if ProcessInfo.processInfo.environment["MACCLEANER_DEV_RESULT"] != nil, result == nil {
                result = OperationResult(
                    title: "残留清理完成", count: 18, bytes: 42_000_000,
                    failures: [(path: "/Users/x/Library/Caches/com.demo/locked.db", reason: "permission denied")],
                    cancelled: false, canOpenTrash: true
                )
            }
        }
        .progressOverlay(applying, title: "正在移入废纸篓…", detail: "每项开始前会检查一次取消",
                         onCancel: { Task { await CoreClient.shared.cancelCurrent() } }, timer: timer)
        .sheet(item: $result) { sheet in
            ResultSheet(result: sheet) { result = nil }
        }
    }

    private static let clock: DateFormatter = {
        let formatter = DateFormatter()
        formatter.dateFormat = "HH:mm"
        return formatter
    }()

    private func displayPath(_ path: String) -> String {
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        return path.hasPrefix(home) ? "~" + path.dropFirst(home.count) : path
    }

    private var filteredGroups: [Group] {
        groups.compactMap { group -> Group? in
            if let category, group.label != category { return nil }
            let items = group.items.filter { item in
                switch filter {
                case .all: return true
                case .selected: return checked.contains(item.path)
                case .unselected: return !checked.contains(item.path)
                }
            }
            return items.isEmpty ? nil : Group(label: group.label, items: items)
        }
    }

    private var categories: [(label: String, count: Int)] {
        groups.map { (label: $0.label, count: $0.items.count) }
    }

    private func load() async {
        loading = true
        defer { loading = false }
        do {
            let data = try await CoreClient.shared.request("orphans.list")
            groups = (data["groups"]?.arrayValue ?? []).compactMap { group in
                guard let label = group["label"]?.stringValue else { return nil }
                let items = (group["items"]?.arrayValue ?? []).compactMap { raw -> Item? in
                    guard let path = raw["path"]?.stringValue else { return nil }
                    return Item(path: path,
                                name: raw["name"]?.stringValue ?? URL(fileURLWithPath: path).lastPathComponent,
                                bytes: raw["bytes"]?.intValue ?? 0)
                }
                return items.isEmpty ? nil : Group(label: label, items: items)
            }
            checked = Set(groups.first(where: { $0.label == "Caches" })?.items.map(\.path) ?? [])
            scannedAt = Date()
            onStamp(Date())
            error = nil
        } catch {
            self.error = error.localizedDescription
        }
    }

    private func apply() async {
        guard await BiometricGate.confirm(reason: "确认移走 \(checked.count) 项残留") else { return }
        applying = true
        timer.start()
        defer {
            applying = false
            timer.stop()
        }
        do {
            let result = try await CoreClient.shared.request(
                "orphans.apply", args: ["paths": .array(checked.sorted().map { .string($0) })],
                timeout: 1800
            )
            if let outcome = OperationResult.from(result["result"], canOpenTrash: true) {
                self.result = outcome
            } else {
                let moved = (result["moved"]?.arrayValue ?? []).count
                notice = "已把 \(moved) 项移入废纸篓"
            }
            RecentActivity.record("清理残留 \(checked.count) 项")
            await Notifier.post(title: "残留清理完成", body: "已移走 \(checked.count) 项到废纸篓")
            checked = []
            await load()
        } catch {
            self.error = error.localizedDescription
        }
    }
}
