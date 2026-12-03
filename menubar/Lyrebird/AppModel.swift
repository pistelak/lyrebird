import AppKit
import Foundation
import Observation

@MainActor
@Observable
final class AppModel {
    /// What the menu is looking at.
    enum Status: Equatable {
        case intercepting
        case pacDisabled
        /// Our proxy is up and could not read whether the PAC points at it — `networksetup` failed
        /// or timed out, or the default route moved.
        case pacUnobserved(String)
        case down
        /// A proxy holds the port, and it is running the profile named here — not ours.
        case foreignProfile(running: String)
        /// Something answered and could not be understood. Says nothing about what it is.
        case unreadable(String)
        /// The app does not know which profile it is configured for, so it can say nothing about
        /// any proxy without risking an unscoped request.
        case profileUnknown(String)
    }

    var healthRead: MockClient.HealthRead?
    var scenariosRead: MockClient.ScenariosRead?
    var scenarios: ScenarioList? {
        if case .ok(let list) = scenariosRead { return list }
        return nil
    }
    var recentRead: MockClient.RecentRead?
    var busy = false
    /// Last action failure, shown until a later action succeeds.
    var lastError: String?
    /// Booted iOS simulators discovered on demand for the Start / Attach submenus.
    var bootedSimulators: [BootedSimulator] = []
    /// The attached simulator currently inspected and controlled by the menu.
    private(set) var selectedDeviceUDID: String?
    /// When true while a simulator is attached, recent traffic fetches unscoped and includes
    /// unattributed rows alongside the selected simulator's rows. Clear remains device-scoped.
    private(set) var includeUnattributedTraffic = false
    /// The fingerprint of the profile in Settings, as the engine reports it. Never derived here.
    private(set) var expectedFingerprint: String?
    /// The resolved profile directory reported by `lyrebird status --json`, if discovered.
    private(set) var resolvedProfilePath: String?
    private var profileProblem: String?

    var health: Health? {
        if case .up(let health) = healthRead { return health }
        return nil
    }

    /// Hide foreign profile contents; `health` is retained only to explain the connection status.
    var ownHealth: Health? {
        guard let expected = expectedFingerprint, let health, Self.isOurs(health, expected: expected) else {
            return nil
        }
        return health
    }

    /// How device scoping applies to the current proxy reading.
    enum DeviceScope: Equatable {
        case legacyUnscoped
        case noDevices
        case selected(DeviceSummary)
    }

    /// Simulators currently attached to our running proxy, in stable display order.
    var attachedDevices: [DeviceSummary] {
        ownHealth?.sortedDevices ?? []
    }

    /// True when two or more simulators are attached to our running proxy.
    var hasMultipleDevices: Bool {
        attachedDevices.count > 1
    }

    /// True when the answering proxy (even a foreign profile) reports two or more attached simulators.
    var healthHasMultipleDevices: Bool {
        (health?.devices?.count ?? 0) > 1
    }

    var deviceScope: DeviceScope {
        guard let devicesMap = ownHealth?.devices else { return .legacyUnscoped }
        guard !devicesMap.isEmpty, let device = selectedDevice else { return .noDevices }
        return .selected(device)
    }

    /// False when a multi-device engine explicitly reports zero attached simulators.
    var canMutateDeviceState: Bool {
        deviceScope != .noDevices
    }

    /// The simulator this menu is currently scoped to, or nil when no devices are reported.
    var selectedDevice: DeviceSummary? {
        let devices = attachedDevices
        guard !devices.isEmpty else { return nil }
        if let selectedDeviceUDID, let match = devices.first(where: { $0.udid == selectedDeviceUDID }) {
            return match
        }
        return devices.first
    }

    /// Active scenario for the selected simulator, or the proxy's top-level reading on older engines.
    var activeScenario: String? {
        selectedDevice?.activeScenario ?? ownHealth?.activeScenario
    }

    /// Override count for the selected simulator, or the proxy's top-level reading on older engines.
    var activeOverrideCount: Int? {
        selectedDevice?.overrideCount ?? ownHealth?.overrideCount
    }

    private static func resolveDevice(preferred: String?, in health: Health) -> String? {
        let devices = health.sortedDevices
        guard !devices.isEmpty else { return nil }
        if let preferred, devices.contains(where: { $0.udid == preferred }) {
            return preferred
        }
        return devices.first?.udid
    }

    /// A proxy that reports no fingerprint predates the guard and is treated as foreign.
    private static func isOurs(_ health: Health, expected: String) -> Bool {
        guard health.proxyUp == true else { return false }
        return health.profileFingerprint == expected
    }

    private static func isStopped(_ read: MockClient.HealthRead?) -> Bool {
        switch read {
        case .down, nil: return true
        case .up(let health): return health.proxyUp != true
        case .unreadable: return false
        }
    }

    private var pollTask: Task<Void, Never>?
    private var refreshGeneration = 0
    private var configGeneration = 0
    private let injectedClient: MockClient?

    private struct Settings: Equatable {
        var profilePath: String
        var lyrebirdPath: String
        var controlURL: Result<URL, Config.ControlURLProblem>
    }

    private static var currentSettings: Settings {
        Settings(
            profilePath: Config.profilePath,
            lyrebirdPath: Config.lyrebirdPath,
            controlURL: Config.controlURL)
    }

    private var fingerprintSettings: Settings?
    private let discoverInfo: @Sendable () async throws -> Control.ProfileInfo
    private let listBooted: @Sendable () async -> [BootedSimulator]

    private var client: MockClient {
        get throws {
            let url = try Config.controlURL.get()
            var client = injectedClient ?? MockClient(base: url)
            client.profile = expectedFingerprint
            // Fall back to the last validated UDID across transient health failures so a racing
            // Clear cannot turn into an unscoped global clear across every simulator.
            client.device = selectedDevice?.udid ?? selectedDeviceUDID
            return client
        }
    }

    init(
        client: MockClient? = nil,
        autoStart: Bool = true,
        expectedFingerprint: String? = nil,
        resolvedProfilePath: String? = nil,
        discover: (@Sendable () async throws -> String)? = nil,
        discoverProfileInfo: (@Sendable () async throws -> Control.ProfileInfo)? = nil,
        listBootedSimulators: (@Sendable () async -> [BootedSimulator])? = nil
    ) {
        self.injectedClient = client
        self.expectedFingerprint = expectedFingerprint
        self.resolvedProfilePath = resolvedProfilePath
        if let discoverProfileInfo {
            self.discoverInfo = discoverProfileInfo
        } else if let discover {
            self.discoverInfo = { Control.ProfileInfo(fingerprint: try await discover(), directory: nil) }
        } else {
            self.discoverInfo = { try await Control.profileInfo() }
        }
        self.listBooted = listBootedSimulators ?? { await Control.bootedSimulators() }
        self.fingerprintSettings = expectedFingerprint == nil ? nil : Self.currentSettings
        if autoStart { start() }
    }

    func start() {
        guard pollTask == nil else { return }
        pollTask = Task { [weak self] in
            await self?.discoverProfile()
            while Task.isCancelled == false {
                await self?.refresh()
                try? await Task.sleep(for: .seconds(Config.pollSeconds))
            }
        }
    }

    /// Asks the CLI which profile the app is configured for. On failure the fingerprint stays nil
    /// so no unscoped control request can land on another profile's proxy.
    func discoverProfile() async {
        configGeneration &+= 1
        let generation = configGeneration
        let settings = Self.currentSettings
        do {
            _ = try settings.controlURL.get()
            let info = try await discoverInfo()
            guard generation == configGeneration, settings == Self.currentSettings else { return }
            expectedFingerprint = info.fingerprint
            resolvedProfilePath = info.directory
            fingerprintSettings = settings
            profileProblem = nil
        } catch {
            guard generation == configGeneration, settings == Self.currentSettings else { return }
            expectedFingerprint = nil
            resolvedProfilePath = nil
            fingerprintSettings = nil
            profileProblem = error.localizedDescription
            lastError = "could not determine the profile: \(error.localizedDescription)"
            clearReadings()
        }
    }

    /// Invalidates old readings and discovers the profile after Settings saves its values.
    func settingsChanged() async {
        configGeneration &+= 1
        clearReadings()
        expectedFingerprint = nil
        resolvedProfilePath = nil
        fingerprintSettings = nil
        profileProblem = nil
        await discoverProfile()
        await refresh()
    }

    /// Commits Settings, stopping the old control port's session first when the control URL changes.
    func commitSettings(controlURL: String, launcher: String, profile: String) async -> String? {
        guard !busy else { return "another save is still running — try again in a moment" }
        busy = true
        defer { busy = false }
        let previous = Config.defaults.string(forKey: Config.controlURLKey) ?? Config.defaultControlURL
        if controlURL != previous {
            if let failure = await Control.down(all: healthHasMultipleDevices).failure {
                return "the session on \(previous) could not be stopped, so the control URL was not changed: \(failure)"
            }
        }
        Config.defaults.set(controlURL, forKey: Config.controlURLKey)
        Config.defaults.set(launcher, forKey: Config.lyrebirdPathKey)
        Config.defaults.set(profile, forKey: Config.profilePathKey)
        await settingsChanged()
        return nil
    }

    private func clearReadings() {
        healthRead = nil
        selectedDeviceUDID = nil
        scenariosRead = nil
        recentRead = nil
    }

    func refreshBootedSimulators() async {
        bootedSimulators = await listBooted()
    }

    func refresh() async {
        refreshGeneration &+= 1
        let generation = refreshGeneration
        let configuration = configGeneration
        let previousDevice = selectedDeviceUDID
        let showUnattributed = includeUnattributedTraffic
        let settings = Self.currentSettings
        let client: MockClient
        do {
            client = try self.client
        } catch {
            expectedFingerprint = nil
            resolvedProfilePath = nil
            fingerprintSettings = nil
            profileProblem = error.localizedDescription
            lastError = error.localizedDescription
            clearReadings()
            return
        }
        guard let expected = expectedFingerprint, fingerprintSettings == settings else { return }

        let read = await client.health()
        var resolvedDevice: String?
        var shouldUpdateDevice = false
        var scenariosRead: MockClient.ScenariosRead?
        var recentRead: MockClient.RecentRead?

        if case .up(let health) = read, Self.isOurs(health, expected: expected) {
            shouldUpdateDevice = true
            resolvedDevice = Self.resolveDevice(preferred: previousDevice, in: health)
            var scoped = client
            scoped.device = resolvedDevice
            scenariosRead = await scoped.scenarios()
            if showUnattributed, let resolvedDevice {
                var unscoped = client
                unscoped.device = nil
                switch await unscoped.recent() {
                case .ok(let entries):
                    recentRead = .ok(entries.filter { $0.simulator == resolvedDevice || $0.isUnattributed })
                case .unavailable(let reason):
                    recentRead = .unavailable(reason)
                }
            } else {
                recentRead = await scoped.recent()
            }
        } else if Self.isStopped(read) {
            shouldUpdateDevice = true
            resolvedDevice = nil
        } else if case .up = read {
            shouldUpdateDevice = true
            resolvedDevice = nil
        }

        guard generation == refreshGeneration, configuration == configGeneration,
            settings == Self.currentSettings
        else { return }
        self.healthRead = read
        if shouldUpdateDevice {
            self.selectedDeviceUDID = resolvedDevice
        }
        self.scenariosRead = scenariosRead
        self.recentRead = recentRead
    }

    var status: Status {
        if case .failure(let problem) = Config.controlURL {
            return .profileUnknown(problem.localizedDescription)
        }
        guard let expected = expectedFingerprint else {
            return .profileUnknown(profileProblem ?? "asking the CLI which profile this is")
        }
        if Self.isStopped(healthRead) { return .down }
        switch healthRead {
        case .up(let health):
            guard let running = health.profileFingerprint else {
                return .foreignProfile(running: "none reported")
            }
            if running != expected {
                return .foreignProfile(running: running)
            }
            if let reason = health.pacError { return .pacUnobserved(reason) }
            return health.intercepting == true ? .intercepting : .pacDisabled
        case .unreadable(let reason):
            return .unreadable(reason)
        case .down, nil:
            return .down
        }
    }

    var statusLine: String {
        switch status {
        case .intercepting:
            if deviceScope == .noDevices {
                return "Intercepting · no simulator attached"
            }
            if hasMultipleDevices, let device = selectedDevice {
                let label = device.displayLabel(among: attachedDevices)
                return "Intercepting · \(attachedDevices.count) simulators · \(label): \(device.activeScenario)"
            }
            return "Intercepting · \(activeScenario ?? "?") · \(activeOverrideCount ?? 0) override(s)"
        case .pacDisabled:
            return "Proxy up, not intercepting — press Start"
        case .pacUnobserved(let reason):
            return "Proxy up, PAC could not be read: \(reason)"
        case .down:
            return "Stopped"
        case .foreignProfile(let running):
            return "Proxy up for another profile (\(running)) — Stop it, or change the profile in Settings"
        case .unreadable(let reason):
            return "Could not read the proxy's health: \(reason)"
        case .profileUnknown(let reason):
            return "Profile unknown: \(reason) — check Settings"
        }
    }

    var recent: [RecentEntry] {
        if case .ok(let entries) = recentRead { return entries }
        return []
    }

    var recentPlaceholder: String {
        if case .unavailable(let reason) = recentRead { return "could not be read: \(reason)" }
        return recentRead == nil ? "not read yet" : "no traffic yet"
    }

    var scenariosPlaceholder: String {
        switch status {
        case .foreignProfile: return "another profile's proxy"
        case .unreadable: return "the proxy could not be read"
        case .profileUnknown: return "profile unknown"
        case .down: return "proxy not running"
        case .intercepting, .pacDisabled, .pacUnobserved:
            if case .unavailable(let reason) = scenariosRead { return "scenarios could not be read: \(reason)" }
            return "scenarios not read yet"
        }
    }

    var stopsRatherThanStarts: Bool {
        switch status {
        case .intercepting, .foreignProfile, .unreadable: return true
        case .pacDisabled, .pacUnobserved, .down, .profileUnknown: return false
        }
    }

    var simBundleId: String? {
        switch status {
        case .intercepting, .pacDisabled, .pacUnobserved: return health?.simBundleId
        case .down, .foreignProfile, .unreadable, .profileUnknown: return nil
        }
    }

    var canReloadScenarios: Bool {
        ownHealth != nil
    }

    func setIncludeUnattributedTraffic(_ enabled: Bool) async {
        guard enabled != includeUnattributedTraffic else { return }
        includeUnattributedTraffic = enabled
        await refresh()
    }

    func selectDevice(_ udid: String) async {
        guard !busy, udid != selectedDevice?.udid,
            attachedDevices.contains(where: { $0.udid == udid })
        else { return }
        selectedDeviceUDID = udid
        scenariosRead = nil
        recentRead = nil
        await refresh()
    }

    func toggle() async {
        guard !busy else { return }
        busy = true
        defer { busy = false }
        let result =
            stopsRatherThanStarts ? await Control.down(all: healthHasMultipleDevices) : await Control.up()
        lastError = result.failure
        await refresh()
    }

    func startOnSimulator(_ udid: String) async {
        guard !busy, !udid.isEmpty else { return }
        busy = true
        defer { busy = false }
        let result = await Control.up(simulator: udid)
        lastError = result.failure
        if result.succeeded { selectedDeviceUDID = udid }
        await refresh()
    }

    func detachDevice(_ udid: String) async {
        guard !busy, !udid.isEmpty else { return }
        busy = true
        defer { busy = false }
        let result = await Control.down(simulator: udid)
        lastError = result.failure
        await refresh()
    }

    /// Opens the configured profile's `scenarios/` directory (or profile root) in Finder.
    func openScenariosFolder(
        fileManager: FileManager = .default,
        opener: (URL) -> Bool = { NSWorkspace.shared.open($0) }
    ) {
        let resolved = Config.scenariosFolder(resolvedProfile: resolvedProfilePath, fileManager: fileManager)
        guard let url = resolved.url else {
            lastError =
                "Scenarios folder not found at \(resolved.expectedPath) — "
                + "create a profile with `lyrebird init` or set the profile directory in Settings."
            return
        }
        if opener(url) {
            lastError = nil
        } else {
            lastError = "Could not open scenarios folder at \(url.path)."
        }
    }

    /// Refuse writes between a settings save and profile rediscovery.
    private var writeRefusal: String? {
        if case .failure(let problem) = Config.controlURL {
            return problem.localizedDescription
        }
        guard expectedFingerprint != nil else {
            return "the app does not know which profile it is configured for — check the launcher path in Settings"
        }
        guard fingerprintSettings == Self.currentSettings else {
            return "the profile in Settings has changed — close Settings so the app can re-read it"
        }
        return nil
    }

    func clearRecent() async {
        guard !busy else { return }
        busy = true
        defer { busy = false }
        if let refusal = writeRefusal {
            lastError = "clear recent traffic: \(refusal)"
            return
        }
        do {
            try await client.clearRecent()
            lastError = nil
        } catch {
            lastError = "clear recent traffic: \(error.localizedDescription)"
        }
        await refresh()
    }

    func activate(_ name: String) async {
        guard !busy else { return }
        busy = true
        defer { busy = false }
        if let refusal = writeRefusal {
            lastError = "activate '\(name)': \(refusal)"
            return
        }
        guard canMutateDeviceState else {
            lastError = "activate '\(name)': no simulator is attached"
            return
        }
        do {
            try await client.activate(name)
            lastError = nil
        } catch {
            lastError = "activate '\(name)': \(error.localizedDescription)"
        }
        await refresh()
    }

    func reloadScenarios() async {
        guard !busy else { return }
        busy = true
        defer { busy = false }
        if let refusal = writeRefusal {
            lastError = "reload scenarios: \(refusal)"
            return
        }
        do {
            try await client.reloadScenarios()
            lastError = nil
        } catch {
            lastError = "reload scenarios: \(error.localizedDescription)"
        }
        await refresh()
    }

    func relaunchApp() async {
        guard !busy else { return }
        busy = true
        defer { busy = false }
        guard canMutateDeviceState else {
            lastError = "No simulator is attached — attach one with `lyrebird up`."
            return
        }
        guard let bundleId = simBundleId, !bundleId.isEmpty else {
            switch status {
            case .intercepting, .pacDisabled, .pacUnobserved, .down:
                lastError = "No simBundleId in the active profile — set it in profile.json."
            case .foreignProfile, .unreadable, .profileUnknown:
                lastError = "Relaunch needs this profile's own proxy: \(statusLine)"
            }
            return
        }
        let result = await Control.relaunch(
            bundleId: bundleId, simulator: selectedDevice?.udid ?? selectedDeviceUDID)
        lastError = result.failure
    }
}
