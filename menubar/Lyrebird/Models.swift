import Foundation

/// One simulator attached to the running proxy, as reported under `Health.devices`.
struct DeviceSummary: Codable, Sendable, Equatable, Identifiable {
    var udid: String
    var name: String
    var activeScenario: String
    var overrideCount: Int
    var id: String { udid }

    /// Appends a short UDID prefix when two attached simulators share the same display name.
    func displayLabel(among devices: [DeviceSummary]) -> String {
        let duplicate = devices.contains { $0.udid != udid && $0.name == name }
        return duplicate ? "\(name) (\(String(udid.prefix(8))))" : name
    }
}

/// Only the fields the app actually renders. Unknown JSON keys are ignored by the decoder.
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
    /// Which profile the answering proxy is running. The app never computes this — it is
    /// `sha256(profile dir)[:12]` in the engine's `config`, and re-deriving it here would be a
    /// second implementation of a rule only the engine owns. Optional because an older engine
    /// does not send it, which the CLI accepts too.
    var profileFingerprint: String?
    /// The load problems keyed by the scenario each belongs to. Read from here rather than from the
    /// flat `loadProblems`, for the reason the engine keeps both: a file named
    /// `orders-outage.json: backup.json` leaves a line that begins exactly like a problem with
    /// `orders-outage`, and the sidebar would mark a scenario that loaded whole.
    var scenariosNotWhole: [String: [String]]?
    /// Attached simulators keyed by UDID. Absent on older engines that serve a single global run.
    var devices: [String: DeviceSummary]?

    /// Attached simulators in a stable display order so menu and toolbar items do not jump across polls.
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
    ///
    /// Derived from the name, and deliberately not decoded: the engine sends a `group` field for
    /// other clients, but here it would be a second source for something the name already says, and
    /// one an older engine simply omits. Deriving it means both engines render the same tree.
    var group: String { name.contains("/") ? String(name.prefix(while: { $0 != "/" })) : "" }

    /// What a row shows: the name without its folder. Scenarios nest one level, so exactly one
    /// separator is ever stripped.
    var leaf: String { name.contains("/") ? String(name.drop(while: { $0 != "/" }).dropFirst()) : name }
}

struct ScenarioList: Codable, Sendable, Equatable {
    /// Active scenario for the scoped simulator, or nil when no single simulator is scoped.
    var active: String?
    var scenarios: [ScenarioSummary]

    /// The scenarios split into the root's and one entry per folder, folders sorted by name.
    ///
    /// Order within a folder is the engine's, which is the order the files were read — the app does
    /// not re-sort what the engine already decided.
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

    /// What the menu shows: the active scenario's folder, and the caption naming it.
    ///
    /// Folder and caption are resolved together, in one place, because they are one answer. Derived
    /// separately, a caption could name `checkout/` above rows taken from the root — a menu that
    /// says it is showing one thing while showing another. When the active name is not in the list
    /// at all (it was deleted between polls) the caption says so rather than implying a folder.
    func shownFolder() -> (caption: String?, scenarios: [ScenarioSummary]) {
        guard let active, !active.isEmpty else {
            return (nil, scenarios.filter { $0.group.isEmpty })
        }
        guard let current = scenarios.first(where: { $0.name == active }) else {
            let root = scenarios.filter { $0.group.isEmpty }
            return ("\(active) is not in this profile", root)
        }
        if current.group.isEmpty {
            return (nil, scenarios.filter { $0.group.isEmpty })
        }
        return (current.group + "/", scenarios.filter { $0.group == current.group })
    }
}

/// One request the proxy saw, as `store.record_recent` filed it. Only `method`, `path` and
/// `status` are always there; the rest say what Lyrebird did about it, and each is absent rather
/// than false when it did not — see `addon._record`.
struct RecentEntry: Codable, Sendable, Equatable {
    struct Key: Hashable {
        var id: String
        var time: String?
    }

    var selectionKey: Key? { id.map { Key(id: $0, time: time) } }

    /// Engine event ID. Older engines omit it, so their rows remain readable but not selectable.
    var id: String? = nil
    /// Engine timestamp; together with the counter, distinguishes events after a proxy restart.
    var time: String? = nil
    var method: String
    var host: String? = nil
    var path: String
    var status: Int
    /// The rule that answered. Nil for a request no override answered.
    var matched: String? = nil
    /// Why a patch could not be applied. A dropped patch and "no rule matched" look identical on
    /// the wire, which is why the engine records this at all.
    var patchSkipped: String? = nil
    var overrun: Bool? = nil
    /// The sequences this request moved on — ids, and possibly none of them the rule that answered.
    var advanced: [String]? = nil
    /// Which step served this request at the time. The detail
    /// pane shows the recorded numbers rather than today's cursor: the point of the row is what
    /// happened, and the cursor has moved since.
    var selectedStep: Int? = nil
    var runId: String? = nil
    /// Attached simulator UDID that originated this request, if attributed.
    var simulator: String? = nil
    /// Engine reason string when the connection belonged to no attached simulator (for example,
    /// `"not_attached_simulator"` or `"detached"`).
    var unattributed: String? = nil

    var isUnattributed: Bool {
        unattributed?.isEmpty == false
    }

    /// CONNECT entries carry the SNI in `host` with an empty `path`.
    var displayPath: String {
        path.isEmpty ? (host ?? "") : path
    }
}

// MARK: - Rules snapshot

// Render the engine-derived rewrite. Ignore runtime counters and unknown fields so traffic
// updates do not invalidate an unchanged configured flow.

/// Preserves stored bodies and patches for display without interpreting response behavior.
enum JSONValue: Codable, Sendable, Equatable {
    case null
    case bool(Bool)
    /// Avoid Double rounding integers above 2^53.
    /// See `RulesDecodingTests`.
    case int(Int)
    case number(Double)
    case string(String)
    case array([JSONValue])
    case object([String: JSONValue])

    init(from decoder: any Decoder) throws {
        let container = try decoder.singleValueContainer()
        // Bool first: `NSNumber(true).intValue` is 1, so a `true` offered to `Int` decodes as one
        // on Darwin and would print as a number the file does not contain. `Int` then `Double`,
        // because `Int` refuses a fractional number but `Double` accepts a large integer lossily.
        if container.decodeNil() {
            self = .null
        } else if let value = try? container.decode(Bool.self) {
            self = .bool(value)
        } else if let value = try? container.decode(Int.self) {
            self = .int(value)
        } else if let value = try? container.decode(Double.self) {
            self = .number(value)
        } else if let value = try? container.decode(String.self) {
            self = .string(value)
        } else if let value = try? container.decode([JSONValue].self) {
            self = .array(value)
        } else if let value = try? container.decode([String: JSONValue].self) {
            self = .object(value)
        } else {
            throw DecodingError.dataCorruptedError(
                in: container, debugDescription: "not a JSON value this app can carry")
        }
    }

    func encode(to encoder: any Encoder) throws {
        var container = encoder.singleValueContainer()
        switch self {
        case .null: try container.encodeNil()
        case .bool(let value): try container.encode(value)
        case .int(let value): try container.encode(value)
        case .number(let value): try container.encode(value)
        case .string(let value): try container.encode(value)
        case .array(let value): try container.encode(value)
        case .object(let value): try container.encode(value)
        }
    }
}

/// Which requests a rule answers. Every field is optional because every constraint is: a rule with
/// no matcher at all answers every intercepted request, and `validate_override` allows it.
struct RuleMatch: Codable, Sendable, Equatable {
    var method: String? = nil
    var path: String? = nil
    /// Values may be numbers as well as strings — the engine compares `str(value)` — so they are
    /// carried as raw JSON rather than forced into `String`.
    var query: [String: JSONValue]? = nil
    var bodyContains: String? = nil
}

/// Effective response after the engine applies step inheritance and wire encoding.
struct StepSummary: Codable, Sendable, Equatable {
    var status: Int? = nil
    var headers: [String: String]? = nil
    /// Nil either because the answer carries no body or because it was too large to repeat once per
    /// step; `bodyOmitted` is what tells the two apart, and the pane must not show the second as
    /// the first — see `StepResponseTests`.
    var body: JSONValue? = nil
    var bodyOmitted: Bool? = nil
    /// Always sent, for the reason `Rewrite.bodyKind` is.
    var bodyKind: String
    var bodyBytes: Int? = nil
    /// Which of `status`, `headers` and `body` this step took from the rule rather than writing
    /// itself. Shown beside the block, so an edit aimed at the step is not aimed at nothing.
    var inherited: [String]? = nil
}

/// The sequence half of `rewrite`: how the cursor moves, what happens when it runs out, and what
/// each step answers with.
struct RewriteSequence: Codable, Sendable, Equatable {
    /// Nil advances on this rule's own answers; otherwise only this matcher advances it.
    var advanceOn: RuleMatch? = nil
    /// The policy that will actually apply, defaulted by the engine — never the raw omitted field.
    var onExhausted: String? = nil
    var steps: [StepSummary]
}

/// Engine-derived response behavior, including defaults, inheritance and wire encoding.
struct Rewrite: Codable, Sendable, Equatable {
    /// Required engine interpretation of activeness; a missing field must not default to active.
    var active: Bool
    var mode: String? = nil
    /// Nil for a sequenced rule (its steps carry their own) and for a patch forcing none (the real
    /// response's status is kept, and this engine has not seen it).
    var status: Int? = nil
    /// `"none"`, `"text"` or `"json"` — always sent, never absent, so it is not optional: a summary
    /// with no body kind is one this app cannot read, and `nil` treated as "no body" would describe
    /// a response that carries one.
    var bodyKind: String
    var bodyBytes: Int? = nil
    /// Missing counts remain unknown, not zero. See `RulesDecodingTests`.
    var patchKeys: Int? = nil
    var patchStrategy: String? = nil
    /// How long the proxy will actually hold a matched response — the engine caps it at 60 s and
    /// reports the capped value, so this is what the wire waits and not what the rule asked for.
    var delayMs: Int? = nil
    /// Set when the rule asked for longer than the ceiling. Absent rather than false when the two
    /// agree, so the ordinary rule keeps the ordinary shape.
    var delayCapped: Bool? = nil
    var sequence: RewriteSequence? = nil
}

/// Fields used to display a configured rule. Runtime counters are intentionally not decoded.
struct RuleRow: Codable, Sendable, Equatable, Identifiable {
    var id: String
    // No stored `active` here on purpose. `rewrite.active` is the engine's own reading of it, sent
    // on every row of every scenario, and decoding the raw field beside it would invite a client to
    // read the one whose encoding it has to know — see `isActive` below.
    var match: RuleMatch? = nil
    var headers: [String: String]? = nil
    var body: JSONValue? = nil
    var patch: JSONValue? = nil
    var notes: String? = nil
    // Display the effective steps in rewrite.sequence, not a second copy of stored step fields.
    var rewrite: Rewrite
    /// Whether the engine will consider this rule at all — its own reading, never the stored field
    /// beside it. See `RulesDecodingTests`.
    var isActive: Bool { rewrite.active }
}

struct RulesSnapshot: Codable, Sendable, Equatable {
    var scenario: String
    /// The problems recorded against this scenario at load time. Shown beside the rules, because a
    /// rule that was dropped otherwise looks exactly like a scenario that is one rule shorter.
    var notWhole: [String]
    var rules: [RuleRow]
}

/// What `lyrebird scenario show` prints: the profile's scenarios read from their files, with no
/// run behind them. Shown while the proxy is down, so a reader can review what an agent prepared
/// without starting anything — see `RulesReadTests`.
struct ProfilePreview: Codable, Sendable, Equatable {
    /// What could not be shown: a file that loaded nothing, a directory that could not be read, a
    /// profile with no scenario files. A rule dropped from a scenario that did load is under that
    /// scenario's snapshot in `rules`, as it is live.
    var problems: [String]
    var scenarios: [ScenarioSummary]
    var rules: [String: RulesSnapshot]
}
