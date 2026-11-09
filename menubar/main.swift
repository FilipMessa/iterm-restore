// Menu bar view for iterm-restore. State and copy come from `iterm-restore --status-json`.
// This file adds text only for the case where that command cannot answer.
import AppKit

let statusTimeout: TimeInterval = 20
let restoreTimeout: TimeInterval = 600  // opening many tabs is slow on purpose
let exitPermissionDenied: Int32 = 6     // EXIT_PERMISSION in restore.py

enum State: String, Decodable {
    case on, off, attention
}

struct RestoreInfo: Decodable {
    let title: String
    let enabled: Bool
    let busyTitle: String?
    let message: String?
    let informative: String?
    let source: String?
    let key: String?
}

struct Fix: Decodable {
    let title: String
    let url: String
}

struct Status: Decodable {
    let state: State
    let headline: String
    let detail: String
    let toggleTitle: String
    let toggleBusyTitle: String
    let toggleCommand: String
    let restore: RestoreInfo
    let fix: Fix?
    let automationFix: Fix
    let logPath: String
}

struct CLIResult {
    let code: Int32
    let out: Data
    let err: String
}

func runCLI(_ args: [String], timeout: TimeInterval, done: @escaping (CLIResult) -> Void) {
    DispatchQueue.global(qos: .userInitiated).async {
        let cli = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".local/bin/iterm-restore").path
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
        process.arguments = [cli] + args
        let outPipe = Pipe()
        let errPipe = Pipe()
        process.standardOutput = outPipe
        process.standardError = errPipe
        var result = CLIResult(code: 127, out: Data(), err: "Could not start iterm-restore.")
        if (try? process.run()) != nil {
            let limit = DispatchWorkItem { if process.isRunning { process.terminate() } }
            DispatchQueue.global().asyncAfter(deadline: .now() + timeout, execute: limit)
            let out = outPipe.fileHandleForReading.readDataToEndOfFile()
            let err = errPipe.fileHandleForReading.readDataToEndOfFile()
            process.waitUntilExit()
            limit.cancel()
            let message = process.terminationReason == .uncaughtSignal
                ? "iterm-restore did not finish in time." : String(decoding: err, as: UTF8.self)
            result = CLIResult(code: process.terminationStatus, out: out, err: message)
        }
        DispatchQueue.main.async { done(result) }
    }
}

final class AppDelegate: NSObject, NSApplicationDelegate, NSMenuDelegate {
    private let statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
    private let menu = NSMenu()
    private let headlineItem = NSMenuItem()
    private let detailItem = NSMenuItem()
    private let fixItem = NSMenuItem(title: "", action: #selector(openFix), keyEquivalent: "")
    private let fixSeparator = NSMenuItem.separator()
    private let toggleItem = NSMenuItem(title: "", action: #selector(toggle), keyEquivalent: "")
    private let toggleSeparator = NSMenuItem.separator()
    private let restoreItem = NSMenuItem(title: "", action: #selector(restoreSessions), keyEquivalent: "")
    private let logItem = NSMenuItem(title: "Open Log", action: #selector(openLog), keyEquivalent: "")
    private var status: Status?
    private var busy: (item: NSMenuItem, title: String)?
    private var refreshing = false
    private var refreshAgain = false
    private var timer: Timer?

    func applicationDidFinishLaunching(_ notification: Notification) {
        headlineItem.isEnabled = false
        detailItem.isEnabled = false
        menu.autoenablesItems = false
        menu.delegate = self
        for entry in [headlineItem, detailItem, .separator(), fixItem, fixSeparator, toggleItem, toggleSeparator, restoreItem,
                      .separator(), logItem] {
            menu.addItem(entry)
        }
        menu.addItem(NSMenuItem(title: "Quit Menu Bar App", action: #selector(quit), keyEquivalent: ""))
        for entry in menu.items where entry.action != nil { entry.target = self }
        statusItem.menu = menu
        render()
        refresh()
        let timer = Timer(timeInterval: 30, repeats: true) { [weak self] _ in self?.refresh() }
        RunLoop.main.add(timer, forMode: .common)
        self.timer = timer
    }

    func menuWillOpen(_ menu: NSMenu) { refresh() }

    // One request at a time, so a slow answer cannot overwrite a newer one.
    private func refresh() {
        if refreshing {
            refreshAgain = true
            return
        }
        refreshing = true
        runCLI(["--status-json"], timeout: statusTimeout) { [weak self] result in
            guard let self = self else { return }
            let decoder = JSONDecoder()
            decoder.keyDecodingStrategy = .convertFromSnakeCase
            self.status = result.code == 0 ? try? decoder.decode(Status.self, from: result.out) : nil
            self.render()
            self.refreshing = false
            if self.refreshAgain {
                self.refreshAgain = false
                self.refresh()
            }
        }
    }

    private func renderIcon(state: State, headline: String, detail: String) {
        let name: String
        switch state {
        case .on: name = "rectangle.stack"
        case .off: name = "rectangle.stack.slash"
        case .attention: name = "exclamationmark.triangle"
        }
        // The slash symbol is new in macOS 26. Older systems dim the normal icon instead.
        let symbol = NSImage(systemSymbolName: name, accessibilityDescription: headline)
        let config = NSImage.SymbolConfiguration(pointSize: 15, weight: .regular)
        let image = (symbol ?? NSImage(systemSymbolName: "rectangle.stack", accessibilityDescription: headline))?
            .withSymbolConfiguration(config)
        image?.isTemplate = true
        statusItem.button?.image = image
        statusItem.button?.appearsDisabled = symbol == nil
        statusItem.button?.toolTip = "\(headline)\n\(detail)"
        statusItem.button?.setAccessibilityLabel(headline)
    }

    private func title(of item: NSMenuItem, otherwise normal: String) -> String {
        if let busy = busy, busy.item === item { return busy.title }
        return normal
    }

    private func render() {
        let headline = status?.headline ?? "Status Unavailable"
        let detail = status?.detail ?? "Run install.sh again to repair it"
        renderIcon(state: status?.state ?? .attention, headline: headline, detail: detail)

        headlineItem.attributedTitle = NSAttributedString(string: headline, attributes: [
            .font: NSFont.systemFont(ofSize: NSFont.systemFontSize, weight: .semibold), .foregroundColor: NSColor.labelColor])
        detailItem.attributedTitle = NSAttributedString(string: detail, attributes: [
            .font: NSFont.systemFont(ofSize: NSFont.smallSystemFontSize), .foregroundColor: NSColor.secondaryLabelColor])

        fixItem.title = status?.fix?.title ?? ""
        fixItem.isHidden = status?.fix == nil
        fixSeparator.isHidden = status?.fix == nil

        toggleItem.title = title(of: toggleItem, otherwise: status?.toggleTitle ?? "")
        toggleItem.isEnabled = status != nil && busy == nil
        toggleItem.isHidden = status == nil
        toggleSeparator.isHidden = status == nil

        restoreItem.title = title(of: restoreItem, otherwise: status?.restore.title ?? "Restore Sessions")
        restoreItem.isEnabled = busy == nil && status?.restore.enabled == true
        logItem.isEnabled = status != nil
    }

    private func showError(_ message: String, _ informative: String, fix: Fix? = nil) {
        NSApp.activate(ignoringOtherApps: true)
        let alert = NSAlert()
        alert.alertStyle = .warning
        alert.messageText = message
        let text = informative.trimmingCharacters(in: .whitespacesAndNewlines)
        alert.informativeText = text.isEmpty ? "See the log for details." : text
        if let fix = fix {
            alert.addButton(withTitle: fix.title)
            alert.addButton(withTitle: "Cancel")
        }
        if alert.runModal() == .alertFirstButtonReturn, let value = fix?.url, let url = URL(string: value) {
            NSWorkspace.shared.open(url)
        }
    }

    private func perform(_ args: [String], timeout: TimeInterval, on item: NSMenuItem, busyTitle: String, errorTitle: String) {
        busy = (item, busyTitle)
        render()
        runCLI(args, timeout: timeout) { [weak self] result in
            guard let self = self else { return }
            self.busy = nil
            self.render()
            self.refresh()
            if result.code != 0 {
                self.showError(errorTitle, result.err,
                               fix: result.code == exitPermissionDenied ? self.status?.automationFix : nil)
            }
        }
    }

    // One click and no dialog: nothing is lost and the same place turns it back on.
    @objc private func toggle() {
        guard let status = status else { return }
        perform([status.toggleCommand], timeout: statusTimeout, on: toggleItem, busyTitle: status.toggleBusyTitle,
                errorTitle: "Could Not Change iTerm Restore")
    }

    @objc private func restoreSessions() {
        guard let info = status?.restore, info.enabled, let source = info.source, let key = info.key else { return }
        NSApp.activate(ignoringOtherApps: true)
        let alert = NSAlert()
        alert.messageText = info.message ?? ""
        alert.informativeText = info.informative ?? ""
        alert.addButton(withTitle: "Restore")
        alert.addButton(withTitle: "Cancel")
        guard alert.runModal() == .alertFirstButtonReturn else { return }
        perform(["--yes", "--from", source, "--expect-key", key], timeout: restoreTimeout, on: restoreItem,
                busyTitle: info.busyTitle ?? "", errorTitle: "Could Not Restore Sessions")
    }

    @objc private func openFix() {
        if let value = status?.fix?.url, let url = URL(string: value) { NSWorkspace.shared.open(url) }
    }

    @objc private func openLog() {
        if let path = status?.logPath { NSWorkspace.shared.open(URL(fileURLWithPath: path)) }
    }

    @objc private func quit() { NSApp.terminate(nil) }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.accessory)
app.run()
