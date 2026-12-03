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
        var bootedSimulators: [BootedSimulator] = []
        var selectedDeviceUDID: String? = nil
        var canMutateDeviceState: Bool = true
        var canReloadScenarios: Bool = false
        var stopAllSessions: Bool = false
        var hasAttachedDevice: Bool = false
        var includeUnattributedTraffic: Bool = false
    }

    private var content: Content
    private let item: NSStatusItem
    let menu = NSMenu()
    let observation = ModelObservation()
    var menuContent: (() -> Content)?
    private let dotView = StatusDotView()

    var onOpenScenariosFolder: () -> Void = {}
    var onReloadScenarios: () -> Void = {}
    var onSettings: () -> Void = {}
    var onToggle: () -> Void = {}
    var onStartSimulator: (String) -> Void = { _ in }
    var onDetachDevice: (String) -> Void = { _ in }
    var onSelectDevice: (String) -> Void = { _ in }
    var onRelaunch: () -> Void = {}
    var onActivate: (String) -> Void = { _ in }
    var onClear: () -> Void = {}
    var onToggleUnattributed: () -> Void = {}
    var onMenuWillOpen: () -> Void = {}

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

    convenience init(model: AppModel) {
        self.init(content: Content(model: model))
        onOpenScenariosFolder = { model.openScenariosFolder() }
        onReloadScenarios = { Task { await model.reloadScenarios() } }
        onToggle = { Task { await model.toggle() } }
        onStartSimulator = { udid in Task { await model.startOnSimulator(udid) } }
        onDetachDevice = { udid in Task { await model.detachDevice(udid) } }
        onSelectDevice = { udid in Task { await model.selectDevice(udid) } }
        onToggleUnattributed = { Task { await model.setIncludeUnattributedTraffic(!model.includeUnattributedTraffic) } }
        onRelaunch = { Task { await model.relaunchApp() } }
        onActivate = { name in Task { await model.activate(name) } }
        onClear = { Task { await model.clearRecent() } }
        onMenuWillOpen = { Task { await model.refreshBootedSimulators() } }
        menuContent = { Content(model: model) }
        observation.start { [weak self] in self?.update(Content(model: model)) }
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
        // A separate indicator keeps the bird tintable by AppKit.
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

        func command(
            in targetMenu: NSMenu = menu, _ title: String, _ action: Selector?, enabled: Bool = true,
            object: Any? = nil
        ) -> NSMenuItem {
            let entry = NSMenuItem(title: title, action: action, keyEquivalent: "")
            entry.target = self
            entry.isEnabled = enabled && action != nil
            entry.representedObject = object
            targetMenu.addItem(entry)
            return entry
        }

        let multiDevice = content.devices.count > 1
        let selectedDevice =
            content.devices.first { $0.udid == content.selectedDeviceUDID } ?? content.devices.first
        let selectedLabel = selectedDevice?.displayLabel(among: content.devices)

        _ = command(content.statusLine, nil)

        if content.stopsRatherThanStarts {
            let stopTitle = (multiDevice || content.stopAllSessions) ? "Stop all sessions" : "Stop"
            _ = command(stopTitle, #selector(toggle), enabled: !content.busy)
        } else if content.bootedSimulators.count > 1 {
            let startItem = NSMenuItem(title: "Start on", action: nil, keyEquivalent: "")
            startItem.isEnabled = !content.busy
            let sub = NSMenu(title: "Start on")
            sub.autoenablesItems = false
            for sim in content.bootedSimulators {
                let label = sim.displayLabel(among: content.bootedSimulators)
                let entry = command(
                    in: sub, label, #selector(startOnSimulator(_:)), enabled: !content.busy,
                    object: DeviceToken(sim.udid))
                entry.toolTip = "\(sim.name) (\(sim.udid))"
            }
            startItem.submenu = sub
            menu.addItem(startItem)
        } else {
            _ = command("Start", #selector(toggle), enabled: !content.busy)
        }

        if content.status == .intercepting {
            let attachedUDIDs = Set(content.devices.map(\.udid))
            let unattached = content.bootedSimulators.filter { !attachedUDIDs.contains($0.udid) }
            if !unattached.isEmpty {
                let attachItem = NSMenuItem(title: "Attach Simulator", action: nil, keyEquivalent: "")
                attachItem.isEnabled = !content.busy
                let sub = NSMenu(title: "Attach Simulator")
                sub.autoenablesItems = false
                for sim in unattached {
                    let label = sim.displayLabel(among: content.bootedSimulators)
                    let entry = command(
                        in: sub, label, #selector(startOnSimulator(_:)), enabled: !content.busy,
                        object: DeviceToken(sim.udid))
                    entry.toolTip = "\(sim.name) (\(sim.udid))"
                }
                attachItem.submenu = sub
                menu.addItem(attachItem)
            }
        }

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
        _ = command("Open Scenarios Folder…", #selector(openScenariosFolder))
        _ = command(
            "Reload Scenarios from Disk", #selector(reloadScenarios),
            enabled: !content.busy && content.canReloadScenarios)

        if let list = content.scenarios {
            let active = list.active
            if let active, !active.isEmpty, !list.scenarios.contains(where: { $0.name == active }) {
                _ = command("Active: \(active)", nil)
            }
            let folders = list.folders()
            for scenario in folders.root {
                let entry = command(
                    scenarioTitle(scenario), #selector(activate(_:)),
                    enabled: !content.busy && content.canMutateDeviceState, object: scenario.name)
                entry.state = scenario.name == active ? .on : .off
            }
            for group in folders.groups {
                let folderItem = NSMenuItem(title: group.name + "/", action: nil, keyEquivalent: "")
                let sub = NSMenu(title: group.name)
                sub.autoenablesItems = false
                var containsActive = false
                for scenario in group.scenarios {
                    let isActive = scenario.name == active
                    if isActive { containsActive = true }
                    let entry = command(
                        in: sub, scenarioTitle(scenario), #selector(activate(_:)),
                        enabled: !content.busy && content.canMutateDeviceState, object: scenario.name)
                    entry.state = isActive ? .on : .off
                }
                folderItem.state = containsActive ? .mixed : .off
                folderItem.submenu = sub
                menu.addItem(folderItem)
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
                let statusText = entry.status == 0 ? "ERR" : String(entry.status)
                let suffix = entry.isUnattributed ? "  ·  unattributed" : ""
                let row = command(entry.method + "  " + statusText + "  " + entry.displayPath + suffix, nil)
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

    private func scenarioTitle(_ scenario: ScenarioSummary) -> String {
        scenario.leaf + "  (\(scenario.overrideCount))" + (scenario.verified ? "  ✓" : "")
    }

    @objc private func toggle() {
        onToggle()
    }

    @objc private func startOnSimulator(_ sender: NSMenuItem) {
        guard let token = sender.representedObject as? DeviceToken else { return }
        onStartSimulator(token.udid)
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

    @objc private func openScenariosFolder() {
        onOpenScenariosFolder()
    }

    @objc private func reloadScenarios() {
        onReloadScenarios()
    }

    @objc private func clear() {
        onClear()
    }

    @objc private func toggleUnattributed() {
        onToggleUnattributed()
    }

    @objc private func settings() {
        onSettings()
    }

    @objc private func terminate() {
        NSApp.terminate(nil)
    }
}

extension StatusItemController.Content {
    @MainActor
    init(model: AppModel) {
        self.init(
            status: model.status, statusLine: model.statusLine, stopsRatherThanStarts: model.stopsRatherThanStarts,
            busy: model.busy, simBundleId: model.simBundleId, lastError: model.lastError,
            scenarios: model.scenarios, scenariosPlaceholder: model.scenariosPlaceholder,
            recent: model.recent, recentPlaceholder: model.recentPlaceholder,
            devices: model.attachedDevices, bootedSimulators: model.bootedSimulators,
            selectedDeviceUDID: model.selectedDevice?.udid,
            canMutateDeviceState: model.canMutateDeviceState,
            canReloadScenarios: model.canReloadScenarios,
            stopAllSessions: model.healthHasMultipleDevices,
            hasAttachedDevice: model.selectedDevice != nil,
            includeUnattributedTraffic: model.includeUnattributedTraffic)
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
        onMenuWillOpen()
    }
}
