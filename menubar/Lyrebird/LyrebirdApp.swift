import AppKit

@main
enum LyrebirdApp {
    @MainActor
    static func main() {
        let application = NSApplication.shared
        let delegate = AppDelegate()
        application.delegate = delegate
        withExtendedLifetime(delegate) { application.run() }
    }

    static func isHostingTests(xctestCase: AnyClass? = NSClassFromString("XCTestCase")) -> Bool {
        xctestCase != nil
    }
}

@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate {
    private var model: AppModel?
    private var settings: SettingsWindowController?
    private var status: StatusItemController?

    func applicationDidFinishLaunching(_ notification: Notification) {
        // Hosted tests must never poll a real profile or launch the CLI; see LaunchEnvironmentTests.
        guard !LyrebirdApp.isHostingTests() else { return }
        let model = AppModel()
        self.model = model
        // Even an LSUIElement app needs an application menu so Settings text fields support
        // standard Copy/Paste/Select All/Undo, Close (⌘W) and Quit (⌘Q).
        NSApp.mainMenu = makeMainMenu()
        status = StatusItemController(model: model)
        status?.onSettings = { [weak self] in self?.showSettings(nil) }
    }

    @objc func showSettings(_ sender: Any?) {
        guard let model else { return }
        if settings == nil { settings = SettingsWindowController(model: model) }
        settings?.showWindow(sender)
        NSApp.activate(ignoringOtherApps: true)
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        false
    }

    func makeMainMenu() -> NSMenu {
        let main = NSMenu()

        func submenu(_ title: String) -> NSMenu {
            let item = NSMenuItem(title: title, action: nil, keyEquivalent: "")
            let menu = NSMenu(title: title)
            item.submenu = menu
            main.addItem(item)
            return menu
        }

        func add(_ menu: NSMenu, _ title: String, _ action: Selector, _ key: String = "", target: AnyObject? = nil) {
            let item = NSMenuItem(title: title, action: action, keyEquivalent: key)
            item.target = target
            menu.addItem(item)
        }

        let app = submenu("Lyrebird")
        add(app, "About Lyrebird", #selector(NSApplication.orderFrontStandardAboutPanel(_:)))
        add(app, "Settings…", #selector(showSettings), ",", target: self)
        app.addItem(.separator())
        add(app, "Quit Lyrebird", #selector(NSApplication.terminate(_:)), "q")

        let file = submenu("File")
        add(file, "Close", #selector(NSWindow.performClose(_:)), "w")

        let edit = submenu("Edit")
        add(edit, "Undo", Selector(("undo:")), "z")
        add(edit, "Redo", Selector(("redo:")), "Z")
        edit.addItem(.separator())
        add(edit, "Cut", #selector(NSText.cut(_:)), "x")
        add(edit, "Copy", #selector(NSText.copy(_:)), "c")
        add(edit, "Paste", #selector(NSText.paste(_:)), "v")
        add(edit, "Select All", #selector(NSText.selectAll(_:)), "a")

        return main
    }
}
