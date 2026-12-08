import AppKit
import SwiftUI

// MARK: - 数据模型（与本地 http://127.0.0.1:4660/api/state 对齐）

struct OrbitCounts: Decodable {
    let wait: Int
    let err: Int
    let swarm: Int
    let run: Int
    let done: Int
    let idle: Int
}

struct OrbitDeviceInfo: Decodable {
    let connected: Bool
    let port: String
    let build: String
    let batt: Int?
    let chg: Bool?
}

struct OrbitSession: Decodable, Identifiable {
    let i: Int
    let key: String
    let id: String
    let st: Int
    let stName: String
    let stLabel: String
    let title: String
    let fullTitle: String
    let sub: String
    let term: String
    let tty: String
    let pid: Int
    let elapsed: Int
    let elapsedText: String
    let agents: Int
    let fg: Bool
}

struct OrbitSnapshot: Decodable {
    let v: Int
    let ts: Int
    let mode: String
    let demo: Bool
    let demoPreset: String
    let total: Int
    let busy: Int
    let attention: Int
    let counts: OrbitCounts
    let allSessions: [OrbitSession]
    let autoTabTitles: Bool
    let device: OrbitDeviceInfo
}

// MARK: - 深灰绿 + 暖白精密色板

enum OrbitTheme {
    static let bg = Color(red: 8/255, green: 16/255, blue: 11/255)
    static let surface = Color(red: 20/255, green: 35/255, blue: 24/255)
    static let raised = Color(red: 32/255, green: 53/255, blue: 34/255)
    static let border = Color(red: 43/255, green: 65/255, blue: 43/255)
    static let text = Color(red: 232/255, green: 237/255, blue: 217/255)
    static let secondary = Color(red: 160/255, green: 182/255, blue: 145/255)
    static let muted = Color(red: 108/255, green: 129/255, blue: 104/255)
    static let accent = Color(red: 188/255, green: 212/255, blue: 155/255)

    static func statusColor(_ st: Int) -> Color {
        switch st {
        case 1: return Color(red: 248/255, green: 197/255, blue: 107/255) // 待答 琥珀金
        case 2: return Color(red: 244/255, green: 124/255, blue: 124/255) // 异常 柔珊瑚
        case 3: return Color(red: 189/255, green: 150/255, blue: 255/255) // 并行 丁香紫
        case 4: return Color(red: 112/255, green: 183/255, blue: 255/255) // 运行 晴空蓝
        case 5: return Color(red: 122/255, green: 218/255, blue: 162/255) // 完成 玉石绿
        default: return Color(red: 122/255, green: 144/255, blue: 128/255) // 待命 静灰绿
        }
    }

    static func statusNSColor(_ st: Int) -> NSColor {
        switch st {
        case 1: return NSColor(red: 248/255, green: 197/255, blue: 107/255, alpha: 1)
        case 2: return NSColor(red: 244/255, green: 124/255, blue: 124/255, alpha: 1)
        case 3: return NSColor(red: 189/255, green: 150/255, blue: 255/255, alpha: 1)
        case 4: return NSColor(red: 112/255, green: 183/255, blue: 255/255, alpha: 1)
        case 5: return NSColor(red: 122/255, green: 218/255, blue: 162/255, alpha: 1)
        default: return NSColor(red: 122/255, green: 144/255, blue: 128/255, alpha: 1)
        }
    }
}

// MARK: - 状态存储与本地守护进程通信

@MainActor
final class OrbitStore: ObservableObject {
    @Published var snapshot: OrbitSnapshot?
    @Published var online: Bool = false
    @Published var showFloatingPill: Bool = UserDefaults.standard.bool(forKey: "OrbitShowFloatingPill")
    @Published var hoveredKey: String? = nil

    private let baseURL = URL(string: "http://127.0.0.1:4660")!
    private var timer: Timer?
    private var pollInterval: TimeInterval = 1.5
    var onSnapshotUpdate: ((OrbitSnapshot?, Bool) -> Void)?
    var onPillToggle: ((Bool) -> Void)?

    func start() {
        fetch()
        scheduleTimer(interval: 1.5)
    }

    private func scheduleTimer(interval: TimeInterval) {
        if timer != nil && abs(pollInterval - interval) < 0.05 {
            return
        }
        pollInterval = interval
        timer?.invalidate()
        timer = Timer.scheduledTimer(withTimeInterval: interval, repeats: true) { [weak self] _ in
            Task { @MainActor in
                self?.fetch()
            }
        }
    }

    func fetch() {
        let url = baseURL.appendingPathComponent("api/state")
        var req = URLRequest(url: url)
        req.timeoutInterval = 1.5
        URLSession.shared.dataTask(with: req) { [weak self] data, _, err in
            guard let self else { return }
            if let data, err == nil, let decoded = try? JSONDecoder().decode(OrbitSnapshot.self, from: data) {
                Task { @MainActor in
                    self.snapshot = decoded
                    self.online = true
                    self.scheduleTimer(interval: 1.5)
                    self.onSnapshotUpdate?(decoded, true)
                }
            } else {
                Task { @MainActor in
                    self.online = false
                    // 守护进程离线时自动退避到 5 秒轮询，减少无谓唤醒与 CPU 占用
                    self.scheduleTimer(interval: 5.0)
                    self.onSnapshotUpdate?(self.snapshot, false)
                }
            }
        }.resume()
    }

    func sendAction(_ payload: [String: Any], completion: (() -> Void)? = nil) {
        let url = baseURL.appendingPathComponent("api/action")
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.timeoutInterval = 2.0
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = try? JSONSerialization.data(withJSONObject: payload)
        URLSession.shared.dataTask(with: req) { [weak self] _, _, _ in
            Task { @MainActor in
                self?.fetch()
                completion?()
            }
        }.resume()
    }

    func setFloatingPill(_ enabled: Bool) {
        showFloatingPill = enabled
        UserDefaults.standard.set(enabled, forKey: "OrbitShowFloatingPill")
        onPillToggle?(enabled)
    }

    func openSimulator() {
        NSWorkspace.shared.open(baseURL)
    }
}

// MARK: - 菜单栏弹层视图

struct PopoverView: View {
    @ObservedObject var store: OrbitStore
    var dismissPopover: () -> Void

    var body: some View {
        VStack(spacing: 0) {
            // 顶部精密标题栏
            HStack(spacing: 8) {
                Circle()
                    .fill(store.online ? OrbitTheme.statusColor(topStatus) : OrbitTheme.statusColor(2))
                    .frame(width: 8, height: 8)
                Text("OSCAR ORBIT")
                    .font(.system(size: 12, weight: .semibold, design: .rounded))
                    .tracking(1.1)
                    .foregroundColor(OrbitTheme.text)
                Spacer()
                Button(action: {
                    store.setFloatingPill(!store.showFloatingPill)
                }) {
                    Text(store.showFloatingPill ? "隐藏浮窗" : "小浮窗")
                        .font(.system(size: 11, weight: .medium))
                        .padding(.horizontal, 8)
                        .padding(.vertical, 3)
                        .background(store.showFloatingPill ? OrbitTheme.raised : OrbitTheme.surface)
                        .foregroundColor(store.showFloatingPill ? OrbitTheme.accent : OrbitTheme.secondary)
                        .overlay(RoundedRectangle(cornerRadius: 6).stroke(OrbitTheme.border, lineWidth: 1))
                        .cornerRadius(6)
                }
                .buttonStyle(.plain)

                Button(action: {
                    store.openSimulator()
                    dismissPopover()
                }) {
                    Text("圆屏")
                        .font(.system(size: 11, weight: .medium))
                        .padding(.horizontal, 8)
                        .padding(.vertical, 3)
                        .background(OrbitTheme.surface)
                        .foregroundColor(OrbitTheme.text)
                        .overlay(RoundedRectangle(cornerRadius: 6).stroke(OrbitTheme.border, lineWidth: 1))
                        .cornerRadius(6)
                }
                .buttonStyle(.plain)
            }
            .padding(.horizontal, 14)
            .padding(.vertical, 11)
            .background(OrbitTheme.bg)

            Divider().background(OrbitTheme.border)

            if let snap = store.snapshot, store.online {
                // 快捷操作条：直达最急任务
                HStack(spacing: 8) {
                    Text("忙 \(snap.busy) · 关注 \(snap.attention) · 共 \(snap.total)")
                        .font(.system(size: 11.5))
                        .foregroundColor(snap.attention > 0 ? OrbitTheme.statusColor(1) : OrbitTheme.secondary)
                    Spacer()
                    Button(action: {
                        store.sendAction(["op": "jump_urgent"]) {
                            dismissPopover()
                        }
                    }) {
                        Text("⚡ 直达最急")
                            .font(.system(size: 11, weight: .semibold))
                            .padding(.horizontal, 9)
                            .padding(.vertical, 4)
                            .background(OrbitTheme.statusColor(1).opacity(0.16))
                            .foregroundColor(OrbitTheme.statusColor(1))
                            .overlay(RoundedRectangle(cornerRadius: 7).stroke(OrbitTheme.statusColor(1).opacity(0.45), lineWidth: 1))
                            .cornerRadius(7)
                    }
                    .buttonStyle(.plain)
                }
                .padding(.horizontal, 14)
                .padding(.vertical, 8)
                .background(OrbitTheme.surface.opacity(0.6))

                // 全部在线会话列表（点击秒切 iTerm2 / Ghostty）
                ScrollView {
                    LazyVStack(spacing: 5) {
                        if snap.allSessions.isEmpty {
                            Text("当前没有运行中的会话")
                                .font(.system(size: 12))
                                .foregroundColor(OrbitTheme.muted)
                                .padding(.vertical, 28)
                        } else {
                            ForEach(snap.allSessions) { item in
                                SessionRowView(session: item, store: store) {
                                    store.sendAction(["op": "focus", "key": item.key]) {
                                        dismissPopover()
                                    }
                                }
                            }
                        }
                    }
                    .padding(10)
                }
                .frame(maxHeight: 330)
                .background(OrbitTheme.bg)

                Divider().background(OrbitTheme.border)

                // 底栏：硬件状态 + iTerm2 标签开关 + 退出
                HStack(spacing: 10) {
                    Text(snap.device.connected ? "● C152 已连" : "○ C152 未插")
                        .font(.system(size: 11))
                        .foregroundColor(snap.device.connected ? OrbitTheme.statusColor(5) : OrbitTheme.muted)
                    Spacer()
                    Button(action: {
                        store.sendAction(["op": "toggle_tab_titles"])
                    }) {
                        Text(snap.autoTabTitles ? "标签同步: 开" : "标签同步: 关")
                            .font(.system(size: 11))
                            .foregroundColor(snap.autoTabTitles ? OrbitTheme.accent : OrbitTheme.muted)
                    }
                    .buttonStyle(.plain)

                    Button("退出") {
                        NSApplication.shared.terminate(nil)
                    }
                    .font(.system(size: 11))
                    .foregroundColor(OrbitTheme.muted)
                    .buttonStyle(.plain)
                }
                .padding(.horizontal, 14)
                .padding(.vertical, 9)
                .background(OrbitTheme.surface.opacity(0.75))
            } else {
                VStack(spacing: 10) {
                    Text("本地 Orbit 守护进程未启动")
                        .font(.system(size: 13, weight: .medium))
                        .foregroundColor(OrbitTheme.text)
                    Text("请运行 ~/Projects/oscar-orbit/scripts/start_orbit.sh")
                        .font(.system(size: 11, design: .monospaced))
                        .foregroundColor(OrbitTheme.secondary)
                    Button("退出菜单栏") {
                        NSApplication.shared.terminate(nil)
                    }
                    .font(.system(size: 11.5))
                    .foregroundColor(OrbitTheme.muted)
                    .buttonStyle(.plain)
                }
                .padding(24)
                .frame(maxWidth: .infinity)
                .background(OrbitTheme.bg)
            }
        }
        .frame(width: 344)
        .background(OrbitTheme.bg)
    }

    private var topStatus: Int {
        store.snapshot?.allSessions.first?.st ?? 6
    }
}

struct SessionRowView: View {
    let session: OrbitSession
    @ObservedObject var store: OrbitStore
    let onTap: () -> Void

    private var hovering: Bool { store.hoveredKey == session.key }

    var body: some View {
        Button(action: onTap) {
            HStack(spacing: 10) {
                Circle()
                    .fill(OrbitTheme.statusColor(session.st))
                    .frame(width: 8, height: 8)
                VStack(alignment: .leading, spacing: 2) {
                    Text(session.fullTitle)
                        .font(.system(size: 12.5, weight: .medium))
                        .foregroundColor(OrbitTheme.text)
                        .lineLimit(1)
                    Text("\(session.stLabel) · \(session.sub)")
                        .font(.system(size: 11))
                        .foregroundColor(OrbitTheme.secondary)
                        .lineLimit(1)
                }
                Spacer(minLength: 6)
                VStack(alignment: .trailing, spacing: 2) {
                    Text(session.term == "orca" ? "Orca" : session.term == "iterm" ? "iTerm2" : session.term == "ghostty" ? "Ghostty" : "终端")
                        .font(.system(size: 10, weight: .medium))
                        .padding(.horizontal, 5)
                        .padding(.vertical, 1)
                        .background(OrbitTheme.surface)
                        .foregroundColor(session.term == "orca" ? OrbitTheme.statusColor(4) : session.term == "iterm" ? OrbitTheme.statusColor(5) : OrbitTheme.secondary)
                        .cornerRadius(4)
                    Text(session.elapsedText)
                        .font(.system(size: 10.5, design: .monospaced))
                        .foregroundColor(OrbitTheme.muted)
                }
            }
            .padding(.horizontal, 10)
            .padding(.vertical, 8)
            .background(hovering ? OrbitTheme.raised : OrbitTheme.surface.opacity(0.55))
            .overlay(
                RoundedRectangle(cornerRadius: 9)
                    .stroke(session.fg ? OrbitTheme.accent.opacity(0.45) : OrbitTheme.border.opacity(hovering ? 0.9 : 0.35), lineWidth: 1)
            )
            .cornerRadius(9)
        }
        .buttonStyle(.plain)
        .onHover { isInside in
            store.hoveredKey = isInside ? session.key : (store.hoveredKey == session.key ? nil : store.hoveredKey)
        }
    }
}

// MARK: - 可拖拽极简桌面置顶浮窗（不抢键盘焦点）

struct FloatingPillView: View {
    @ObservedObject var store: OrbitStore
    var onOpenPopover: () -> Void

    var body: some View {
        let top = store.snapshot?.allSessions.first
        let st = top?.st ?? 6
        let dotColor = store.online ? OrbitTheme.statusColor(st) : OrbitTheme.statusColor(2)

        HStack(spacing: 8) {
            Circle()
                .fill(dotColor)
                .frame(width: 8, height: 8)
                .shadow(color: dotColor.opacity(0.7), radius: 4)

            if let snap = store.snapshot, store.online {
                if let top, top.st != 6 {
                    Text(top.title)
                        .font(.system(size: 12, weight: .medium))
                        .foregroundColor(OrbitTheme.text)
                        .lineLimit(1)
                        .frame(maxWidth: 132, alignment: .leading)
                    Text("\(top.stLabel)")
                        .font(.system(size: 10.5, weight: .semibold))
                        .foregroundColor(dotColor)
                } else {
                    Text("Orbit · \(snap.total) 待命")
                        .font(.system(size: 12, weight: .medium))
                        .foregroundColor(OrbitTheme.secondary)
                }

                if snap.attention > 0 || snap.busy > 0 {
                    Text("忙\(snap.busy)/等\(snap.attention)")
                        .font(.system(size: 10.5, design: .monospaced))
                        .foregroundColor(OrbitTheme.accent)
                }
            } else {
                Text("Orbit 离线")
                    .font(.system(size: 11.5))
                    .foregroundColor(OrbitTheme.muted)
            }

            Button(action: {
                store.sendAction(["op": "jump_urgent"])
            }) {
                Text("跳")
                    .font(.system(size: 10.5, weight: .semibold))
                    .padding(.horizontal, 6)
                    .padding(.vertical, 2)
                    .background(OrbitTheme.raised)
                    .foregroundColor(OrbitTheme.text)
                    .cornerRadius(5)
            }
            .buttonStyle(.plain)
            .help("一键跳到最需要处理的窗口")
        }
        .padding(.horizontal, 12)
        .padding(.vertical, 7)
        .background(OrbitTheme.bg.opacity(0.92))
        .overlay(
            Capsule().stroke(OrbitTheme.border, lineWidth: 1.1)
        )
        .clipShape(Capsule())
        .shadow(color: Color.black.opacity(0.45), radius: 10, x: 0, y: 4)
        .onTapGesture(count: 2) {
            onOpenPopover()
        }
    }
}

final class FloatingPillPanel: NSPanel {
    init(contentView: NSView) {
        super.init(
            contentRect: NSRect(x: 0, y: 0, width: 256, height: 34),
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        self.isFloatingPanel = true
        self.level = .floating
        self.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
        self.backgroundColor = .clear
        self.isOpaque = false
        self.hasShadow = false
        self.isMovableByWindowBackground = true
        self.contentView = contentView
        positionDefault()
    }

    private func positionDefault() {
        guard let screen = NSScreen.main else { return }
        let frame = screen.visibleFrame
        let x = frame.maxX - 278
        let y = frame.maxY - 52
        self.setFrameOrigin(NSPoint(x: x, y: y))
    }
}

// MARK: - AppDelegate

@MainActor
final class OrbitAppDelegate: NSObject, NSApplicationDelegate {
    private var statusItem: NSStatusItem!
    private var popover: NSPopover!
    private var pillPanel: FloatingPillPanel?
    private let store = OrbitStore()
    private var dotImageCache: [Int: NSImage] = [:]
    private var lastStatusDisplayKey: String = ""

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.accessory)

        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        if let button = statusItem.button {
            button.action = #selector(togglePopover(_:))
            button.target = self
            button.title = " Orbit"
            button.image = dotImage(forStatus: 6)
            button.imagePosition = .imageLeading
        }

        popover = NSPopover()
        popover.behavior = .transient
        popover.animates = true
        popover.contentViewController = NSHostingController(
            rootView: PopoverView(store: store) { [weak self] in
                self?.popover.performClose(nil)
            }
        )

        store.onSnapshotUpdate = { [weak self] snap, online in
            self?.updateStatusItem(snap: snap, online: online)
        }
        store.onPillToggle = { [weak self] show in
            self?.updatePillVisibility(show)
        }

        store.start()
        updatePillVisibility(store.showFloatingPill)
    }

    private func dotImage(forStatus st: Int) -> NSImage {
        if let cached = dotImageCache[st] {
            return cached
        }
        let color = OrbitTheme.statusNSColor(st)
        let size = NSSize(width: 10, height: 10)
        let img = NSImage(size: size, flipped: false) { _ in
            color.setFill()
            NSBezierPath(ovalIn: NSRect(x: 1, y: 1, width: 8, height: 8)).fill()
            return true
        }
        img.isTemplate = false
        dotImageCache[st] = img
        return img
    }

    private func updateStatusItem(snap: OrbitSnapshot?, online: Bool) {
        guard let button = statusItem.button else { return }
        let topSt: Int
        let nextTitle: String
        if !online || snap == nil {
            topSt = 2
            nextTitle = " Orbit"
        } else if let snap {
            topSt = snap.allSessions.first?.st ?? 6
            if snap.attention > 0 && snap.busy > 0 {
                nextTitle = " 忙\(snap.busy)·等\(snap.attention)"
            } else if snap.attention > 0 {
                nextTitle = " 等\(snap.attention)"
            } else if snap.busy > 0 {
                nextTitle = " 忙\(snap.busy)"
            } else {
                nextTitle = " \(snap.total)"
            }
        } else {
            topSt = 6
            nextTitle = " Orbit"
        }
        let displayKey = "\(topSt)|\(nextTitle)"
        if displayKey == lastStatusDisplayKey {
            return
        }
        lastStatusDisplayKey = displayKey
        button.image = dotImage(forStatus: topSt)
        button.title = nextTitle
    }

    private func updatePillVisibility(_ show: Bool) {
        if show {
            if pillPanel == nil {
                let host = NSHostingView(
                    rootView: FloatingPillView(store: store) { [weak self] in
                        self?.openPopoverFromPill()
                    }
                )
                host.frame = NSRect(x: 0, y: 0, width: 256, height: 34)
                pillPanel = FloatingPillPanel(contentView: host)
            }
            pillPanel?.orderFrontRegardless()
        } else {
            pillPanel?.orderOut(nil)
        }
    }

    private func openPopoverFromPill() {
        guard let button = statusItem.button else { return }
        if !popover.isShown {
            popover.show(relativeTo: button.bounds, of: button, preferredEdge: .minY)
        }
    }

    @objc private func togglePopover(_ sender: Any?) {
        guard let button = statusItem.button else { return }
        if popover.isShown {
            popover.performClose(sender)
        } else {
            store.fetch()
            popover.show(relativeTo: button.bounds, of: button, preferredEdge: .minY)
            NSApp.activate(ignoringOtherApps: true)
        }
    }
}

@main
struct OscarOrbitBarMain {
    static func main() {
        let app = NSApplication.shared
        let delegate = OrbitAppDelegate()
        app.delegate = delegate
        app.run()
    }
}
