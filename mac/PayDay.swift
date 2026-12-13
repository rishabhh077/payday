// PayDay for the Mac: the live website in its own window, so the app and the browser show the same account.
// Nothing is stored here but the sign-in cookie, and no keys ship in the download. Build with deploy/build-mac.sh.
import Cocoa
import WebKit

let home = URL(string: "https://getpayday.vercel.app/")!

final class AppDelegate: NSObject, NSApplicationDelegate, WKNavigationDelegate, WKUIDelegate {
    var window: NSWindow!
    var extras: [NSWindow] = []  // an attached invoice opens in a window of its own

    func applicationDidFinishLaunching(_ note: Notification) {
        let config = WKWebViewConfiguration()
        config.applicationNameForUserAgent = "PayDayApp"  // app.py keeps this client signed in after quitting
        window = makeWindow(config)
        window.setFrameAutosaveName("PayDay")
        (window.contentView as! WKWebView).load(URLRequest(url: home))
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    func makeWindow(_ config: WKWebViewConfiguration) -> NSWindow {
        let web = WKWebView(frame: .zero, configuration: config)
        web.navigationDelegate = self
        web.uiDelegate = self
        web.allowsBackForwardNavigationGestures = true
        let w = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1100, height: 760),
                         styleMask: [.titled, .closable, .miniaturizable, .resizable], backing: .buffered, defer: false)
        w.title = "PayDay"
        w.minSize = NSSize(width: 380, height: 500)
        w.isReleasedWhenClosed = false
        w.contentView = web
        w.center()
        return w
    }

    // Like other Mac apps: closing the window keeps PayDay in the Dock, and clicking it brings the window back.
    func applicationShouldHandleReopen(_ app: NSApplication, hasVisibleWindows: Bool) -> Bool {
        if !hasVisibleWindows { window.makeKeyAndOrderFront(nil) }
        return true
    }

    // Anything that is not PayDay belongs in the user's browser.
    func webView(_ web: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        let url = action.request.url
        let mainFrame = action.targetFrame?.isMainFrame ?? true
        if mainFrame, let url, url.scheme != "about", url.host != home.host {
            NSWorkspace.shared.open(url)
            return decisionHandler(.cancel)
        }
        decisionHandler(.allow)
    }

    func webView(_ web: WKWebView, createWebViewWith config: WKWebViewConfiguration,
                 for action: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        let w = makeWindow(config)
        extras = extras.filter { $0.isVisible } + [w]
        w.makeKeyAndOrderFront(nil)
        return w.contentView as? WKWebView
    }

    // Choosing the invoice file on the form.
    func webView(_ web: WKWebView, runOpenPanelWith parameters: WKOpenPanelParameters,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping ([URL]?) -> Void) {
        let panel = NSOpenPanel()
        panel.allowsMultipleSelection = parameters.allowsMultipleSelection
        panel.begin { completionHandler($0 == .OK ? panel.urls : nil) }
    }

    func webView(_ web: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        if (error as NSError).code == NSURLErrorCancelled || (error as NSError).domain != NSURLErrorDomain { return }
        web.loadHTMLString("""
            <meta name="viewport" content="width=device-width">
            <body style="font: 17px -apple-system; background: #F5F1E4; color: #2C2E2A; padding: 48px">
            <h1>No connection</h1><p>PayDay needs the internet to show your invoices.</p>
            <p>Your reminders still go out on time: the PayDay server sends them.</p>
            <p><a href="\(home.absoluteString)">Try again</a></p>
            """, baseURL: nil)
    }

    @objc func goBack() { (NSApp.keyWindow?.contentView as? WKWebView)?.goBack() }
    @objc func reload() {
        guard let web = NSApp.keyWindow?.contentView as? WKWebView else { return }
        if web.url?.host == home.host { web.reload() } else { web.load(URLRequest(url: home)) }
    }
}

// Without an Edit menu, Cmd+V would not paste the emailed code.
func menuBar() -> NSMenu {
    let bar = NSMenu()
    func menu(_ title: String, _ items: [(String, Selector?, String)]) {
        let m = NSMenu(title: title)
        for (name, action, key) in items {
            if name == "-" { m.addItem(.separator()) } else { m.addItem(withTitle: name, action: action, keyEquivalent: key) }
        }
        let item = NSMenuItem()
        item.submenu = m
        bar.addItem(item)
    }
    menu("PayDay", [("About PayDay", #selector(NSApplication.orderFrontStandardAboutPanel(_:)), ""), ("-", nil, ""),
                    ("Hide PayDay", #selector(NSApplication.hide(_:)), "h"),
                    ("Quit PayDay", #selector(NSApplication.terminate(_:)), "q")])
    menu("Edit", [("Undo", Selector(("undo:")), "z"), ("Redo", Selector(("redo:")), "Z"), ("-", nil, ""),
                  ("Cut", #selector(NSText.cut(_:)), "x"), ("Copy", #selector(NSText.copy(_:)), "c"),
                  ("Paste", #selector(NSText.paste(_:)), "v"), ("Select All", #selector(NSText.selectAll(_:)), "a")])
    menu("View", [("Back", #selector(AppDelegate.goBack), "["), ("Reload", #selector(AppDelegate.reload), "r")])
    menu("Window", [("Minimize", #selector(NSWindow.performMiniaturize(_:)), "m"),
                    ("Close", #selector(NSWindow.performClose(_:)), "w")])
    return bar
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.mainMenu = menuBar()
app.setActivationPolicy(.regular)
app.run()
