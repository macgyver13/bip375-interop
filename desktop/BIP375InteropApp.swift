import Cocoa
import WebKit

final class AppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate, WKUIDelegate {
    private var window: NSWindow?
    private var webView: WKWebView?
    private var serverProcess: Process?
    private var shuttingDown = false

    func applicationDidFinishLaunching(_ notification: Notification) {
        setupMenus()
        launchServerAndWindow()
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        return true
    }

    func applicationWillTerminate(_ notification: Notification) {
        stopServer()
    }

    private func resolveRepoRoot() -> URL {
        if let envPath = ProcessInfo.processInfo.environment["SP_INTEROP_REPO"], !envPath.isEmpty {
            return URL(fileURLWithPath: envPath)
        }
        if let plistPath = Bundle.main.object(forInfoDictionaryKey: "SPInteropRepoRoot") as? String,
           !plistPath.isEmpty {
            return URL(fileURLWithPath: plistPath)
        }
        // Fallback: <repo>/desktop/BIP375 Interop.app -> <repo>
        return Bundle.main.bundleURL.deletingLastPathComponent().deletingLastPathComponent()
    }

    private func setupMenus() {
        let mainMenu = NSMenu()

        let appMenuItem = NSMenuItem()
        let appMenu = NSMenu()
        appMenu.addItem(
            withTitle: "Quit BIP-375 Interop",
            action: #selector(NSApplication.terminate(_:)),
            keyEquivalent: "q"
        )
        appMenuItem.submenu = appMenu
        mainMenu.addItem(appMenuItem)

        let editMenuItem = NSMenuItem()
        let editMenu = NSMenu(title: "Edit")
        editMenu.addItem(withTitle: "Undo", action: Selector(("undo:")), keyEquivalent: "z")
        let redoItem = NSMenuItem(title: "Redo", action: Selector(("redo:")), keyEquivalent: "z")
        redoItem.keyEquivalentModifierMask = [.command, .shift]
        editMenu.addItem(redoItem)
        editMenu.addItem(NSMenuItem.separator())
        editMenu.addItem(withTitle: "Cut", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        editMenu.addItem(withTitle: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "Paste", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(withTitle: "Select All", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editMenuItem.submenu = editMenu
        mainMenu.addItem(editMenuItem)

        let viewMenuItem = NSMenuItem()
        let viewMenu = NSMenu(title: "View")
        viewMenu.addItem(withTitle: "Reload", action: #selector(reloadPage), keyEquivalent: "r")
        viewMenuItem.submenu = viewMenu
        mainMenu.addItem(viewMenuItem)

        NSApp.mainMenu = mainMenu
    }

    @objc private func reloadPage() {
        webView?.reload()
    }

    private func launchServerAndWindow() {
        let repoURL = resolveRepoRoot()
        let venvPython = repoURL.appendingPathComponent(".venv/bin/python").path
        let fm = FileManager.default

        let proc = Process()
        var args = ["-m", "sp_interop.cli", "ui", "--serve-only", "--port", "0", "--print-url"]
        if fm.isExecutableFile(atPath: venvPython) {
            proc.executableURL = URL(fileURLWithPath: venvPython)
        } else {
            proc.executableURL = URL(fileURLWithPath: "/usr/bin/env")
            args.insert("python3", at: 0)
        }
        proc.arguments = args
        proc.currentDirectoryURL = repoURL

        var env = ProcessInfo.processInfo.environment
        let srcPath = repoURL.appendingPathComponent("src").path
        if let existing = env["PYTHONPATH"], !existing.isEmpty {
            env["PYTHONPATH"] = "\(srcPath):\(existing)"
        } else {
            env["PYTHONPATH"] = srcPath
        }
        env["PYTHONUNBUFFERED"] = "1"
        proc.environment = env

        let stdoutPipe = Pipe()
        let stderrPipe = Pipe()
        proc.standardOutput = stdoutPipe
        proc.standardError = stderrPipe

        do {
            try proc.run()
        } catch {
            showFatalError("Unable to start local server: \(error.localizedDescription)")
            return
        }
        serverProcess = proc

        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            guard let self = self else { return }
            let handle = stdoutPipe.fileHandleForReading
            var buffer = Data()
            var discoveredURL: URL?

            while discoveredURL == nil {
                let chunk = handle.availableData
                if chunk.isEmpty { break }
                buffer.append(chunk)
                if let text = String(data: buffer, encoding: .utf8) {
                    for rawLine in text.split(separator: "\n") {
                        let line = rawLine.trimmingCharacters(in: .whitespacesAndNewlines)
                        if line.hasPrefix("http://127.0.0.1:"), let parsed = URL(string: line) {
                            discoveredURL = parsed
                            break
                        }
                    }
                }
            }

            if let url = discoveredURL {
                DispatchQueue.main.async {
                    self.openWindow(url: url)
                }
            } else {
                let errData = stderrPipe.fileHandleForReading.readDataToEndOfFile()
                let errText = String(data: errData, encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines)
                DispatchQueue.main.async {
                    if !self.shuttingDown {
                        let detail = (errText?.isEmpty == false) ? errText! : "Server exited before printing a URL."
                        self.showFatalError("Failed to start BIP-375 Interop backend:\n\n\(detail)")
                    }
                }
            }
        }
    }

    private func openWindow(url: URL) {
        let config = WKWebViewConfiguration()
        let wv = WKWebView(frame: .zero, configuration: config)
        wv.uiDelegate = self
        wv.setValue(false, forKey: "drawsBackground")

        let win = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 1360, height: 900),
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered,
            defer: false
        )
        win.title = "BIP-375 Interop"
        win.minSize = NSSize(width: 960, height: 640)
        win.backgroundColor = NSColor(calibratedRed: 0.043, green: 0.055, blue: 0.078, alpha: 1.0)
        win.contentView = wv
        win.delegate = self
        win.center()
        win.makeKeyAndOrderFront(nil)

        webView = wv
        window = win

        wv.load(URLRequest(url: url))
        NSApp.activate(ignoringOtherApps: true)
    }

    private func stopServer() {
        shuttingDown = true
        guard let proc = serverProcess, proc.isRunning else { return }
        let pid = proc.processIdentifier
        proc.terminate()
        let deadline = Date().addingTimeInterval(1.5)
        while proc.isRunning && Date() < deadline {
            Thread.sleep(forTimeInterval: 0.05)
        }
        if proc.isRunning {
            kill(pid, SIGKILL)
        }
    }

    private func showFatalError(_ message: String) {
        let alert = NSAlert()
        alert.alertStyle = .critical
        alert.messageText = "BIP-375 Interop"
        alert.informativeText = message
        alert.addButton(withTitle: "Quit")
        alert.runModal()
        NSApp.terminate(nil)
    }

    // MARK: - WKUIDelegate

    func webView(
        _ webView: WKWebView,
        runJavaScriptAlertPanelWithMessage message: String,
        initiatedByFrame frame: WKFrameInfo,
        completionHandler: @escaping () -> Void
    ) {
        let alert = NSAlert()
        alert.messageText = "BIP-375 Interop"
        alert.informativeText = message
        alert.addButton(withTitle: "OK")
        alert.runModal()
        completionHandler()
    }

    func webView(
        _ webView: WKWebView,
        runJavaScriptConfirmPanelWithMessage message: String,
        initiatedByFrame frame: WKFrameInfo,
        completionHandler: @escaping (Bool) -> Void
    ) {
        let alert = NSAlert()
        alert.messageText = "BIP-375 Interop"
        alert.informativeText = message
        alert.addButton(withTitle: "OK")
        alert.addButton(withTitle: "Cancel")
        completionHandler(alert.runModal() == .alertFirstButtonReturn)
    }
}

let app = NSApplication.shared
app.setActivationPolicy(.regular)
let delegate = AppDelegate()
app.delegate = delegate
app.run()
