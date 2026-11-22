// LimitsBar: menu bar view of Claude and Codex limits.
// Runs limits_reader.py (bundled in Resources) every 5 minutes; reads stay on this Mac.
import AppKit

struct Window: Decodable { let pct: Double; let reset: String? }
struct Provider: Decodable {
    let five_h: Window?
    let weekly: Window?
    let third: ThirdWindow?
    let plan: String?
    let error: String?
    let login_hint: String?
}
struct ThirdWindow: Decodable { let pct: Double; let reset: String?; let label: String }
struct Snapshot: Decodable { let claude: Provider?; let codex: Provider?; let updated: String }

final class AppDelegate: NSObject, NSApplicationDelegate {
    let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
    var snapshot: Snapshot?
    var lastError: String?
    var refreshing = false
    let interval: TimeInterval = 300
    let iso = ISO8601DateFormatter()
    let launchAgent = FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent("Library/LaunchAgents/com.local.limitsbar.plist")

    func applicationDidFinishLaunching(_ n: Notification) {
        item.button?.title = "⋯"
        buildMenu()
        refresh()
        Timer.scheduledTimer(withTimeInterval: interval, repeats: true) { [weak self] _ in self?.refresh() }
        // Redraw countdowns every minute without re-reading.
        Timer.scheduledTimer(withTimeInterval: 60, repeats: true) { [weak self] _ in self?.render() }
        NSWorkspace.shared.notificationCenter.addObserver(
            forName: NSWorkspace.didWakeNotification, object: nil, queue: .main) { [weak self] _ in self?.refresh() }
    }

    @objc func refresh() {
        guard !refreshing, let script = Bundle.main.path(forResource: "limits_reader", ofType: "py") else { return }
        refreshing = true
        render()
        DispatchQueue.global().async {
            let p = Process()
            p.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
            p.arguments = ["-s", "-E", script]  // ignore user site & PYTHON* env; script dir stays importable
            p.currentDirectoryURL = URL(fileURLWithPath: script).deletingLastPathComponent()
            let out = Pipe(); p.standardOutput = out; p.standardError = Pipe()
            var snap: Snapshot?; var err: String?
            do {
                try p.run()
                let data = out.fileHandleForReading.readDataToEndOfFile()
                p.waitUntilExit()
                snap = try JSONDecoder().decode(Snapshot.self, from: data)
            } catch { err = "reader failed: \(error.localizedDescription)" }
            DispatchQueue.main.async {
                self.refreshing = false
                if let snap { self.snapshot = snap; self.lastError = nil } else { self.lastError = err }
                self.render()
            }
        }
    }

    // MARK: rendering

    func color(_ pct: Double) -> NSColor {
        pct >= 90 ? .systemRed : pct >= 75 ? .systemOrange : .labelColor
    }

    func countdown(_ iso8601: String?) -> String {
        guard let s = iso8601, let d = iso.date(from: s) else { return "" }
        let mins = Int(d.timeIntervalSinceNow / 60)
        if mins <= 0 { return "resetting" }
        if mins < 60 { return "resets in \(mins)m" }
        if mins < 48 * 60 { return "resets in \(mins / 60)h \(mins % 60)m" }
        let f = DateFormatter(); f.dateFormat = "EEE HH:mm"
        return "resets \(f.string(from: d))"
    }

    /// The headline number for a provider: the 5h window, or weekly if there is no 5h window.
    func headline(_ p: Provider?) -> Double? { p?.five_h?.pct ?? p?.weekly?.pct }

    func render() {
        let title = NSMutableAttributedString()
        let font = NSFont.monospacedDigitSystemFont(ofSize: 13, weight: .regular)
        func add(_ s: String, _ c: NSColor = .labelColor) {
            title.append(NSAttributedString(string: s, attributes: [.font: font, .foregroundColor: c]))
        }
        if let snap = snapshot {
            add("✳ ")
            if let v = headline(snap.claude) { add("\(Int(v))%", color(v)) } else { add("–", .secondaryLabelColor) }
            add("  ◎ ")
            if let v = headline(snap.codex) { add("\(Int(v))%", color(v)) } else { add("–", .secondaryLabelColor) }
        } else {
            add(lastError == nil ? "✳ ⋯" : "✳ !")
        }
        item.button?.attributedTitle = title
        buildMenu()
    }

    func buildMenu() {
        let m = NSMenu()
        func header(_ s: String) {
            let i = NSMenuItem(title: s, action: nil, keyEquivalent: "")
            i.attributedTitle = NSAttributedString(string: s, attributes: [.font: NSFont.boldSystemFont(ofSize: 13)])
            m.addItem(i)
        }
        func line(_ s: String, _ c: NSColor = .labelColor) {
            let i = NSMenuItem(title: s, action: nil, keyEquivalent: "")
            i.attributedTitle = NSAttributedString(string: s, attributes: [
                .font: NSFont.monospacedDigitSystemFont(ofSize: 13, weight: .regular), .foregroundColor: c])
            m.addItem(i)
        }
        func bar(_ pct: Double) -> String {
            let n = max(0, min(10, Int((pct / 10).rounded())))
            return String(repeating: "▰", count: n) + String(repeating: "▱", count: 10 - n)
        }
        func window(_ name: String, _ w: Window?) {
            guard let w else { return }
            line("  \(name.padding(toLength: 7, withPad: " ", startingAt: 0)) \(bar(w.pct)) \(String(format: "%3d", Int(w.pct)))%   \(countdown(w.reset))", color(w.pct))
        }
        func provider(_ name: String, _ p: Provider?) {
            header(name + (p?.plan.map { " (\($0))" } ?? ""))
            guard let p else { line("  no data", .secondaryLabelColor); return }
            if let e = p.error {
                line("  \(e == "signed out" ? "CLI is signed out" : e)", .systemOrange)
                if p.login_hint != nil {
                    let i = NSMenuItem(title: "  Sign in to Claude Code CLI…", action: #selector(signIn), keyEquivalent: "")
                    i.target = self; m.addItem(i)
                }
                return
            }
            window("5 hours", p.five_h)
            window("Week", p.weekly)
            if let t = p.third { window(String(t.label.prefix(7)), Window(pct: t.pct, reset: t.reset)) }
        }

        provider("Claude", snapshot?.claude)
        m.addItem(.separator())
        provider("Codex", snapshot?.codex)
        m.addItem(.separator())
        if let e = lastError { line(e, .systemRed) }
        if refreshing { line("Refreshing…", .secondaryLabelColor) }
        else if let u = snapshot?.updated, let d = iso.date(from: u) {
            let f = DateFormatter(); f.timeStyle = .short
            line("Updated \(f.string(from: d))", .secondaryLabelColor)
        }
        let r = NSMenuItem(title: "Refresh now", action: #selector(refresh), keyEquivalent: "r"); r.target = self; m.addItem(r)
        let l = NSMenuItem(title: "Open at login", action: #selector(toggleLogin), keyEquivalent: "")
        l.target = self; l.state = FileManager.default.fileExists(atPath: launchAgent.path) ? .on : .off; m.addItem(l)
        m.addItem(.separator())
        m.addItem(NSMenuItem(title: "Quit LimitsBar", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q"))
        item.menu = m
    }

    // MARK: actions

    /// Opens Terminal with the official `claude auth login`; the user signs in in their browser.
    @objc func signIn() {
        guard let hint = snapshot?.claude?.login_hint else { return }
        let escaped = hint.replacingOccurrences(of: "\\", with: "\\\\").replacingOccurrences(of: "\"", with: "\\\"")
        let src = "tell application \"Terminal\" to do script \"\(escaped)\"\ntell application \"Terminal\" to activate"
        NSAppleScript(source: src)?.executeAndReturnError(nil)
    }

    @objc func toggleLogin() {
        let fm = FileManager.default
        if fm.fileExists(atPath: launchAgent.path) {
            try? fm.removeItem(at: launchAgent)
        } else {
            let plist: [String: Any] = [
                "Label": "com.local.limitsbar",
                "ProgramArguments": ["/usr/bin/open", "-a", Bundle.main.bundlePath],
                "RunAtLoad": true,
            ]
            try? fm.createDirectory(at: launchAgent.deletingLastPathComponent(), withIntermediateDirectories: true)
            (plist as NSDictionary).write(to: launchAgent, atomically: true)
        }
        buildMenu()
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.accessory)
app.run()
