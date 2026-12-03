import Foundation

enum Config {
    static let controlURLKey = "controlURL"

    static let lyrebirdPathKey = "lyrebirdPath"

    static let profilePathKey = "profilePath"

    static let defaultControlURL = "http://127.0.0.1:8088"

    /// The store every setting is read from, and the one `SettingsWindowController` writes to.
    ///
    /// A `var` only so the tests can point it somewhere else without touching the user's real
    /// `UserDefaults.standard` domain. Unsafe to the compiler only: written once on the main actor
    /// before a test reads it, and `UserDefaults` is itself thread-safe.
    nonisolated(unsafe) static var defaults: UserDefaults = .standard

    private static func string(_ key: String, default fallback: String) -> String {
        let value = defaults.string(forKey: key)
        return (value?.isEmpty == false) ? value! : fallback
    }

    struct ControlURLProblem {}

    static func validateControlURL(_ text: String) throws -> URL {
        guard let url = URL(string: text, encodingInvalidCharacters: false),
            let parts = URLComponents(url: url, resolvingAgainstBaseURL: false),
            parts.scheme?.lowercased() == "http",
            ["127.0.0.1", "localhost"].contains(parts.host?.lowercased() ?? ""),
            let port = parts.port, (1...65_535).contains(port),
            parts.user == nil, parts.password == nil,
            parts.path.isEmpty || parts.path == "/", parts.query == nil, parts.fragment == nil
        else {
            throw ControlURLProblem()
        }
        // Resolved to 127.0.0.1 so reads address the same loopback endpoint the CLI stops.
        guard var resolved = URLComponents(url: url, resolvingAgainstBaseURL: false) else {
            throw ControlURLProblem()
        }
        resolved.host = "127.0.0.1"
        guard let address = resolved.url else { throw ControlURLProblem() }
        return address
    }

    // Invalid preferences must not select another endpoint; see invalidPersistedControlURLIsReportedWithoutIO.
    static var controlURL: Result<URL, ControlURLProblem> {
        guard defaults.object(forKey: controlURLKey) != nil else {
            return .success(URL(string: defaultControlURL)!)
        }
        guard let text = defaults.string(forKey: controlURLKey) else {
            return .failure(ControlURLProblem())
        }
        do {
            return .success(try validateControlURL(text))
        } catch {
            return .failure(ControlURLProblem())
        }
    }

    /// Resolved by searching PATH and standard install directories when unset.
    static var lyrebirdPath: String {
        let configured = string(lyrebirdPathKey, default: "")
        if !configured.isEmpty { return configured }

        let fromPath = (ProcessInfo.processInfo.environment["PATH"] ?? "").split(separator: ":").map(String.init)
        let fallbacks = [
            "/usr/local/bin",
            "/opt/homebrew/bin",
            "\(NSHomeDirectory())/.local/bin",
            "\(NSHomeDirectory())/bin",
        ]
        for directory in fromPath + fallbacks {
            let candidate = (directory as NSString).appendingPathComponent("lyrebird")
            if FileManager.default.isExecutableFile(atPath: candidate) { return candidate }
        }
        return ""  // empty → Control.shell reports a clear "not found" instead of failing opaquely
    }

    /// The profile directory. Empty means "let the engine use its own default".
    static var profilePath: String {
        string(profilePathKey, default: "")
    }

    /// The directory to open when the user chooses "Open Scenarios Folder…".
    ///
    /// Prefers the resolved profile path reported by `lyrebird status --json`, then the configured
    /// setting, then the engine's default (`~/.config/lyrebird`). Returns `scenarios/` inside that
    /// profile when it exists as a directory, otherwise the profile root when it exists as a
    /// directory, or nil with the expected path for reporting an honest error.
    static func scenariosFolder(
        resolvedProfile: String? = nil,
        fileManager: FileManager = .default
    ) -> (url: URL?, expectedPath: String) {
        let base: String
        let trimmedResolved = resolvedProfile?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        let trimmedConfigured = profilePath.trimmingCharacters(in: .whitespacesAndNewlines)
        if !trimmedResolved.isEmpty {
            base = (trimmedResolved as NSString).expandingTildeInPath
        } else if !trimmedConfigured.isEmpty {
            base = (trimmedConfigured as NSString).expandingTildeInPath
        } else {
            base = (NSHomeDirectory() as NSString).appendingPathComponent(".config/lyrebird")
        }
        let scenarios = (base as NSString).appendingPathComponent("scenarios")
        var isDir: ObjCBool = false
        if fileManager.fileExists(atPath: scenarios, isDirectory: &isDir), isDir.boolValue {
            return (URL(fileURLWithPath: scenarios, isDirectory: true), scenarios)
        }
        isDir = false
        if fileManager.fileExists(atPath: base, isDirectory: &isDir), isDir.boolValue {
            return (URL(fileURLWithPath: base, isDirectory: true), scenarios)
        }
        return (nil, scenarios)
    }

    /// The menu re-reads health, scenarios and recent traffic at this interval.
    static let pollSeconds = 2.0
}

extension Config.ControlURLProblem: LocalizedError {
    var errorDescription: String? {
        "Invalid control URL: use http://127.0.0.1:PORT or http://localhost:PORT (1–65535) in Settings."
    }
}

extension Config.ControlURLProblem: Equatable {}
