import Cocoa
import WebKit

final class AppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate, WKUIDelegate, WKNavigationDelegate, WKDownloadDelegate {
    private var window: NSWindow?
    private var webView: WKWebView?
    private var serverProcess: Process?
    private var stdoutPipe: Pipe?
    private var stderrPipe: Pipe?
    private var shuttingDown = false
    private let pipeLock = NSLock()
    private var stdoutBuffer = Data()
    private var stderrTail = Data()
    private var didOpenWindow = false
    private let maxBufferedBytes = 65536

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

    /// PATH from the user's login shell. An app opened from Finder gets only
    /// /usr/bin:/bin:/usr/sbin:/sbin, which misses jj, Homebrew, cargo and the like.
    private func loginShellPath() -> String? {
        let shell = ProcessInfo.processInfo.environment["SHELL"] ?? "/bin/zsh"
        let marker = "__SP_INTEROP_PATH__"
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: shell)
        proc.arguments = ["-ilc", "printf '\(marker)%s\(marker)' \"$PATH\""]
        let pipe = Pipe()
        proc.standardOutput = pipe
        proc.standardError = FileHandle.nullDevice
        proc.standardInput = FileHandle.nullDevice
        do {
            try proc.run()
        } catch {
            return nil
        }
        // Read until the closing marker instead of to EOF: a process the rc files leave
        // running can hold the pipe open long after the shell exits.
        var output = Data()
        let done = DispatchSemaphore(value: 0)
        DispatchQueue.global().async {
            while String(decoding: output, as: UTF8.self).components(separatedBy: marker).count < 3 {
                let chunk = pipe.fileHandleForReading.availableData
                if chunk.isEmpty { break }
                output.append(chunk)
            }
            done.signal()
        }
        if done.wait(timeout: .now() + 5) == .timedOut {
            // An interactive shell ignores SIGTERM
            kill(proc.processIdentifier, SIGKILL)
            return nil
        }
        let parts = String(decoding: output, as: UTF8.self).components(separatedBy: marker)
        guard parts.count >= 3, !parts[1].isEmpty else { return nil }
        return parts[1]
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
        if let shellPath = loginShellPath() {
            env["PATH"] = shellPath
        }
        proc.environment = env

        let outPipe = Pipe()
        let errPipe = Pipe()
        proc.standardOutput = outPipe
        proc.standardError = errPipe
        stdoutPipe = outPipe
        stderrPipe = errPipe

        // Continuously drain stderr so the child process can never block on a full pipe buffer.
        errPipe.fileHandleForReading.readabilityHandler = { [weak self] handle in
            let chunk = handle.availableData
            if chunk.isEmpty {
                handle.readabilityHandler = nil
                return
            }
            guard let self = self else { return }
            self.pipeLock.lock()
            self.stderrTail.append(chunk)
            if self.stderrTail.count > self.maxBufferedBytes {
                self.stderrTail.removeFirst(self.stderrTail.count - self.maxBufferedBytes)
            }
            self.pipeLock.unlock()
        }

        // Continuously drain stdout: extract the startup URL, then keep discarding subsequent output.
        outPipe.fileHandleForReading.readabilityHandler = { [weak self] handle in
            let chunk = handle.availableData
            if chunk.isEmpty {
                handle.readabilityHandler = nil
                return
            }
            guard let self = self else { return }
            var foundURL: URL?
            self.pipeLock.lock()
            if !self.didOpenWindow {
                self.stdoutBuffer.append(chunk)
                if self.stdoutBuffer.count > self.maxBufferedBytes {
                    self.stdoutBuffer.removeFirst(self.stdoutBuffer.count - self.maxBufferedBytes)
                }
                if let text = String(data: self.stdoutBuffer, encoding: .utf8) {
                    for rawLine in text.split(separator: "\n") {
                        let line = rawLine.trimmingCharacters(in: .whitespacesAndNewlines)
                        if line.hasPrefix("http://127.0.0.1:"), let parsed = URL(string: line) {
                            self.didOpenWindow = true
                            self.stdoutBuffer.removeAll(keepingCapacity: false)
                            foundURL = parsed
                            break
                        }
                    }
                }
            }
            self.pipeLock.unlock()

            if let url = foundURL {
                DispatchQueue.main.async {
                    self.openWindow(url: url)
                }
            }
        }

        proc.terminationHandler = { [weak self] _ in
            guard let self = self else { return }
            self.pipeLock.lock()
            let opened = self.didOpenWindow
            let errData = self.stderrTail
            self.pipeLock.unlock()

            if !opened {
                let errText = String(data: errData, encoding: .utf8)?
                    .trimmingCharacters(in: .whitespacesAndNewlines)
                DispatchQueue.main.async {
                    if !self.shuttingDown {
                        let detail = (errText?.isEmpty == false)
                            ? errText!
                            : "Server exited before printing a URL."
                        self.showFatalError("Failed to start BIP-375 Interop backend:\n\n\(detail)")
                    }
                }
            }
        }

        do {
            try proc.run()
        } catch {
            outPipe.fileHandleForReading.readabilityHandler = nil
            errPipe.fileHandleForReading.readabilityHandler = nil
            showFatalError("Unable to start local server: \(error.localizedDescription)")
            return
        }
        serverProcess = proc
    }

    private func openWindow(url: URL) {
        let config = WKWebViewConfiguration()
        let wv = WKWebView(frame: .zero, configuration: config)
        wv.uiDelegate = self
        wv.navigationDelegate = self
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
        stdoutPipe?.fileHandleForReading.readabilityHandler = nil
        stderrPipe?.fileHandleForReading.readabilityHandler = nil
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

    // MARK: - WKNavigationDelegate & WKDownloadDelegate

    func webView(
        _ webView: WKWebView,
        decidePolicyFor navigationAction: WKNavigationAction,
        decisionHandler: @escaping (WKNavigationActionPolicy) -> Void
    ) {
        if navigationAction.shouldPerformDownload {
            decisionHandler(.download)
            return
        }
        decisionHandler(.allow)
    }

    func webView(
        _ webView: WKWebView,
        decidePolicyFor navigationResponse: WKNavigationResponse,
        decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void
    ) {
        if !navigationResponse.canShowMIMEType {
            decisionHandler(.download)
            return
        }
        decisionHandler(.allow)
    }

    func webView(_ webView: WKWebView, navigationAction: WKNavigationAction, didBecome download: WKDownload) {
        download.delegate = self
    }

    func webView(_ webView: WKWebView, navigationResponse: WKNavigationResponse, didBecome download: WKDownload) {
        download.delegate = self
    }

    func download(
        _ download: WKDownload,
        decideDestinationUsing response: URLResponse,
        suggestedFilename: String,
        completionHandler: @escaping (URL?) -> Void
    ) {
        DispatchQueue.main.async {
            let panel = NSSavePanel()
            panel.canCreateDirectories = true
            panel.nameFieldStringValue = suggestedFilename.isEmpty ? "export.txt" : suggestedFilename
            if let downloads = FileManager.default.urls(for: .downloadsDirectory, in: .userDomainMask).first {
                panel.directoryURL = downloads
            }
            if let win = self.window {
                panel.beginSheetModal(for: win) { result in
                    completionHandler(result == .OK ? panel.url : nil)
                }
            } else {
                let result = panel.runModal()
                completionHandler(result == .OK ? panel.url : nil)
            }
        }
    }

    // MARK: - WKUIDelegate

    // Links with target="_blank" (such as a PR link) open in the default browser.
    func webView(
        _ webView: WKWebView,
        createWebViewWith configuration: WKWebViewConfiguration,
        for navigationAction: WKNavigationAction,
        windowFeatures: WKWindowFeatures
    ) -> WKWebView? {
        if let url = navigationAction.request.url {
            NSWorkspace.shared.open(url)
        }
        return nil
    }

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
