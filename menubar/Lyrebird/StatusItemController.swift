import AppKit

@MainActor
final class StatusItemController: NSObject {
    /// Wrapped so simulator selection items never collide with scenario items (`representedObject is String`).
    private final class DeviceToken: NSObject {
        let udid: String
        init(_ udid: String) { self.udid = udid }
    }

    struct Content {
        var status: AppModel.Status
        var statusLine: String
        var stopsRatherThanStarts: Bool
        var busy: Bool
        var simBundleId: String?
        var lastError: String?
        var scenarios: ScenarioList?
        var scenariosPlaceholder: String
        var recent: [RecentEntry]
        var recentPlaceholder: String
        var devices: [DeviceSummary] = []
        var selectedDeviceUDID: String? = nil
        var canMutateDeviceState: Bool = true
        var stopAllSessions: Bool = false
        var hasAttachedDevice: Bool = false
        var includeUnattributedTraffic: Bool = false
    }

    private var content: Content
    private let item: NSStatusItem
    // Expose the menu to catch stale folder scoping; see menuOpeningScopesScenariosToTheActiveFolder.
    let menu = NSMenu()
    let observation = ModelObservation()
    var menuContent: (() -> Content)?
    private let dotView = StatusDotView()
    var onBrowse: () -> Void = {}
    var onSettings: () -> Void = {}

    var onToggle: () -> Void = {}
    var onDetachDevice: (String) -> Void = { _ in }
    var onSelectDevice: (String) -> Void = { _ in }
    var onRelaunch: () -> Void = {}
    var onActivate: (String) -> Void = { _ in }
    var onClear: () -> Void = {}
    var onToggleUnattributed: () -> Void = {}

    init(content: Content) {
        self.content = content
        item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        super.init()
        menu.delegate = self
        menu.autoenablesItems = false
        item.menu = menu
        if let button = item.button {
            dotView.translatesAutoresizingMaskIntoConstraints = false
            button.addSubview(dotView)
            NSLayoutConstraint.activate([
                dotView.widthAnchor.constraint(equalToConstant: 6),
                dotView.heightAnchor.constraint(equalToConstant: 6),
                dotView.centerXAnchor.constraint(equalTo: button.centerXAnchor, constant: 8),
                dotView.centerYAnchor.constraint(equalTo: button.centerYAnchor, constant: 5),
            ])
        }
        update(content)
    }

    func update(_ content: Content) {
        self.content = content
        let status = content.status
        #if DEBUG
            let line = content.statusLine + " · debug build"
        #else
            let line = content.statusLine
        #endif
        item.button?.image = Self.templateImage(for: status, description: line)
        dotView.color = status.dotColor
        dotView.isHidden = status.dotColor == nil
        item.button?.toolTip = line
        item.button?.setAccessibilityLabel("Lyrebird: " + line)
        rebuildMenu()
    }

    static func templateImage(for status: AppModel.Status, description: String) -> NSImage? {
        let symbol = NSImage(systemSymbolName: status.symbolName, accessibilityDescription: description)
        guard status.dotColor != nil else { return symbol }
        // A separate indicator keeps the bird tintable by AppKit; see menuBarBirdRemainsATemplateInEveryStatus.
        let image = NSImage(size: NSSize(width: 24, height: 18), flipped: false) { _ in
            symbol?.draw(in: NSRect(x: 0, y: 1, width: 18, height: 16))
            return true
        }
        image.isTemplate = true
        image.accessibilityDescription = description
        return image
    }

    private func rebuildMenu() {
        menu.removeAllItems()

        func command(_ title: String, _ action: Selector?, enabled: Bool = true, object: Any? = nil) -> NSMenuItem {
            let entry = NSMenuItem(title: title, action: action, keyEquivalent: "")
            entry.target = self
            entry.isEnabled = enabled && action != nil
            entry.representedObject = object
            menu.addItem(entry)
            return entry
        }
        let multiDevice = content.devices.count > 1
        let selectedDevice =
            content.devices.first { $0.udid == content.selectedDeviceUDID } ?? content.devices.first
        let selectedLabel = selectedDevice?.displayLabel(among: content.devices)
        _ = command(content.statusLine, nil)
        let stopTitle = (multiDevice || content.stopAllSessions) ? "Stop all sessions" : "Stop"
        _ = command(content.stopsRatherThanStarts ? stopTitle : "Start", #selector(toggle), enabled: !content.busy)
        if multiDevice, let selectedDevice, let selectedLabel {
            _ = command(
                "Detach \(selectedLabel)", #selector(detachDevice(_:)), enabled: !content.busy,
                object: DeviceToken(selectedDevice.udid))
        }
        let relaunchTitle =
            multiDevice && selectedLabel != nil ? "Relaunch app on \(selectedLabel!)" : "Relaunch app"
        _ = command(
            relaunchTitle, #selector(relaunch),
            enabled: !content.busy && content.canMutateDeviceState && !(content.simBundleId ?? "").isEmpty)
        if let error = content.lastError, !error.isEmpty {
            let entry = command("Error: " + error, nil)
            entry.toolTip = error
        }
        if multiDevice {
            menu.addItem(.separator())
            _ = command("Simulators", nil)
            for device in content.devices {
                let label = device.displayLabel(among: content.devices)
                let entry = command(
                    "\(label)  ·  \(device.activeScenario)",
                    #selector(selectDevice(_:)), enabled: !content.busy, object: DeviceToken(device.udid))
                entry.state = device.udid == selectedDevice?.udid ? .on : .off
                entry.toolTip =
                    "\(device.name) (\(device.udid)) · \(device.activeScenario) · \(device.overrideCount) override(s)"
            }
        }
        menu.addItem(.separator())
        _ = command("Scenarios…", #selector(browse))
        if let list = content.scenarios {
            let folder = list.shownFolder()
            if let caption = folder.caption { _ = command(caption, nil) }
            for scenario in folder.scenarios {
                let entry = command(
                    scenario.leaf + "  (\(scenario.overrideCount))" + (scenario.verified ? "  ✓" : ""),
                    #selector(activate(_:)), enabled: !content.busy && content.canMutateDeviceState,
                    object: scenario.name)
                entry.state = scenario.name == list.active ? .on : .off
            }
        } else {
            _ = command(content.scenariosPlaceholder, nil)
        }
        menu.addItem(.separator())
        _ = command("Recent traffic", nil)
        if content.recent.isEmpty {
            _ = command(content.recentPlaceholder, nil)
        } else {
            for entry in content.recent.prefix(8) {
                // Rows, not commands: each used to be an enabled item that opened the browser wherever
                // it already was, with the request it named not selected — see
                // statusMenuUsesInjectedActionsAndFreshContentWithoutAModel.
                let suffix = entry.isUnattributed ? "  ·  unattributed" : ""
                let row = command(
                    entry.method + "  " + RuleFormatting.statusText(entry.status) + "  " + entry.displayPath + suffix,
                    nil)
                if let reason = entry.unattributed, !reason.isEmpty {
                    row.toolTip = row.title + " (\(reason))"
                } else {
                    row.toolTip = row.title
                }
            }
        }
        if content.hasAttachedDevice {
            let toggle = command(
                "Include unattributed traffic", #selector(toggleUnattributed), enabled: !content.busy)
            toggle.state = content.includeUnattributedTraffic ? .on : .off
        }
        _ = command("Clear recent traffic", #selector(clear), enabled: !content.busy && !content.recent.isEmpty)
        menu.addItem(.separator())
        _ = command("Settings…", #selector(settings))
        let quit = command("Quit Lyrebird", #selector(terminate))
        quit.keyEquivalent = "q"
    }

    @objc private func toggle() {
        onToggle()
    }

    @objc private func detachDevice(_ sender: NSMenuItem) {
        guard let token = sender.representedObject as? DeviceToken else { return }
        onDetachDevice(token.udid)
    }

    @objc private func selectDevice(_ sender: NSMenuItem) {
        guard let token = sender.representedObject as? DeviceToken else { return }
        onSelectDevice(token.udid)
    }

    @objc private func relaunch() {
        onRelaunch()
    }

    @objc private func activate(_ sender: NSMenuItem) {
        guard let name = sender.representedObject as? String else { return }
        onActivate(name)
    }

    @objc private func clear() {
        onClear()
    }

    @objc private func toggleUnattributed() {
        onToggleUnattributed()
    }

    @objc private func browse() {
        onBrowse()
    }

    @objc private func settings() {
        onSettings()
    }

    @objc private func terminate() {
        NSApp.terminate(nil)
    }
}

@MainActor
private final class StatusDotView: NSView {
    var color: NSColor? { didSet { needsDisplay = true } }

    override func hitTest(_ point: NSPoint) -> NSView? {
        nil
    }

    override func draw(_ dirtyRect: NSRect) {
        color?.setFill()
        NSBezierPath(ovalIn: bounds).fill()
    }
}

extension StatusItemController: NSMenuDelegate {
    func menuWillOpen(_ menu: NSMenu) {
        if let menuContent { content = menuContent() }
        rebuildMenu()
    }
}
