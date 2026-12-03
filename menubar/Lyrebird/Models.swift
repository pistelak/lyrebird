import Foundation

/// One booted iOS simulator discovered via `xcrun simctl list devices booted -j`.
struct BootedSimulator: Sendable, Equatable, Identifiable {
    var udid: String
    var name: String
    var id: String { udid }

    /// Appends a short UDID prefix when two booted simulators share the same display name.
    func displayLabel(among devices: [BootedSimulator]) -> String {
        let duplicate = devices.contains { $0.udid != udid && $0.name == name }
        return duplicate ? "\(name) (\(String(udid.prefix(8))))" : name
    }
}

/// One simulator attached to the running proxy, as reported under `Health.devices`.
struct DeviceSummary: Codable, Sendable, Equatable, Identifiable {
    var udid: String
    var name: String
    var activeScenario: String
    var overrideCount: Int
    var inline: Bool? = nil
    var id: String { udid }

    /// Appends a short UDID prefix when two attached simulators share the same display name.
    func displayLabel(among devices: [DeviceSummary]) -> String {
        let duplicate = devices.contains { $0.udid != udid && $0.name == name }
        return duplicate ? "\(name) (\(String(udid.prefix(8))))" : name
    }
}

/// Only the fields the menu bar actually renders. Unknown JSON keys are ignored by the decoder.
struct Health: Codable, Sendable, Equatable {
    var activeScenario: String?
    var overrideCount: Int?
    var proxyUp: Bool?
    var intercepting: Bool?
    /// Why `intercepting` is false without the PAC having been seen disabled: `networksetup` failed
    /// or timed out, or the default route moved. Present, it makes `intercepting` an unknown, not a
    /// fact — see `ProfileScopingTests`.
    var pacError: String?
    /// Comes from the active profile, so the app never carries a default app identifier of its own.
    var simBundleId: String?
    /// Which profile the answering proxy is running (`sha256(profile dir)[:12]` in the engine).
    var profileFingerprint: String?
    /// Attached simulators keyed by UDID. Absent on older engines that serve a single global run.
    var devices: [String: DeviceSummary]?

    /// Attached simulators in a stable display order so menu items do not jump across polls.
    var sortedDevices: [DeviceSummary] {
        (devices?.values ?? [:].values).sorted { lhs, rhs in
            let order = lhs.name.localizedCaseInsensitiveCompare(rhs.name)
            return order == .orderedSame ? lhs.udid < rhs.udid : order == .orderedAscending
        }
    }
}

struct ScenarioSummary: Codable, Sendable, Equatable, Identifiable {
    var name: String
    var overrideCount: Int
    var verified: Bool
    var notes: String?
    var id: String { name }

    /// The folder this scenario lives in, or `""` at the root of `scenarios/`.
    var group: String { name.contains("/") ? String(name.prefix(while: { $0 != "/" })) : "" }

    /// What a row shows: the name without its folder. Scenarios nest one level.
    var leaf: String { name.contains("/") ? String(name.drop(while: { $0 != "/" }).dropFirst()) : name }
}

struct ScenarioList: Codable, Sendable, Equatable {
    /// Active scenario for the scoped simulator, or nil when no single simulator is scoped.
    var active: String?
    var scenarios: [ScenarioSummary]

    /// The scenarios split into the root's and one entry per folder, folders sorted by name.
    func folders() -> (root: [ScenarioSummary], groups: [(name: String, scenarios: [ScenarioSummary])]) {
        var root: [ScenarioSummary] = []
        var groups: [String: [ScenarioSummary]] = [:]
        for scenario in scenarios {
            if scenario.group.isEmpty {
                root.append(scenario)
            } else {
                groups[scenario.group, default: []].append(scenario)
            }
        }
        return (root, groups.keys.sorted().map { (name: $0, scenarios: groups[$0] ?? []) })
    }
}

/// One request the proxy saw, as `store.record_recent` filed it.
struct RecentEntry: Codable, Sendable, Equatable {
    var id: String? = nil
    var time: String? = nil
    var method: String
    var host: String? = nil
    var path: String
    var status: Int
    var matched: String? = nil
    var patchSkipped: String? = nil
    var overrun: Bool? = nil
    var advanced: [String]? = nil
    var selectedStep: Int? = nil
    var runId: String? = nil
    var simulator: String? = nil
    var unattributed: String? = nil

    var isUnattributed: Bool {
        unattributed?.isEmpty == false
    }

    /// CONNECT entries carry the SNI in `host` with an empty `path`.
    var displayPath: String {
        path.isEmpty ? (host ?? "") : path
    }
}
