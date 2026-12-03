import Foundation
import Testing

@testable import Lyrebird

/// One proxy holds the control port, so with two profiles around the menu used to report on
/// whichever proxy answered: it sent no scoping header, dropped the fingerprint the engine offers,
/// and turned every failed read into "Stopped". A profile-A proxy therefore appeared in a menu
/// configured for profile B as "Intercepting · <A's scenario>", and clicking a scenario switched A's.
/// These pin the three readings apart — ours, someone else's, and one that could not be read at all.
extension AppTests {
    @MainActor
    struct ProfileScopingTests {
        private func headers(ofRequestsTo path: String) -> [String?] {
            StubURLProtocol.requests
                .filter { $0.url?.path == path }
                .map { $0.value(forHTTPHeaderField: MockClient.profileHeader) }
        }

        // MARK: - The header

        @Test
        func everyControlCallNamesTheProfileSoAForeignProxyRefusesInsteadOfAnswering() async throws {
            try await withAppTestEnvironment {
                // Not only the write: an unscoped GET is answered by whichever profile holds the port, and
                // that answer is what the menu renders.
                StubURLProtocol.install { request in
                    request.httpMethod == "PUT"
                        ? (Stub.response(request, 200), Data(#"{"active":"baseline"}"#.utf8))
                        : Stub.read(request)
                }
                let client = Stub.makeClient(profile: Fixture.ours)

                _ = await client.health()
                _ = await client.scenarios()
                _ = await client.recent()
                try await client.activate("baseline")

                let sent = StubURLProtocol.requests
                #expect(sent.count == 4, "one request per call")
                for request in sent {
                    #expect(
                        request.value(forHTTPHeaderField: MockClient.profileHeader) == Fixture.ours,
                        "\(request.httpMethod ?? "") \(request.url?.path ?? "") went unscoped")
                }
            }
        }

        @Test
        func aClientWithNoProfileSendsNoHeaderRatherThanAnEmptyOne() async throws {
            try await withAppTestEnvironment {
                // `control._guard` reads `X-Lyrebird-Profile:` — present and empty — as a caller that named
                // nobody and refuses it. Absent is the older-CLI case it deliberately lets through.
                StubURLProtocol.install { request in Stub.read(request) }

                _ = await Stub.makeClient(profile: nil).health()

                #expect(headers(ofRequestsTo: "/__mock__/health") == [nil])
            }
        }

        @Test
        func theModelPutsItsOwnFingerprintOnTheInjectedClientsRequests() async throws {
            try await withAppTestEnvironment {
                StubURLProtocol.install { request in Stub.read(request) }

                await makeModel(expecting: Fixture.ours).refresh()

                #expect(!StubURLProtocol.requests.isEmpty, "the refresh sent nothing at all")
                for request in StubURLProtocol.requests {
                    #expect(request.value(forHTTPHeaderField: MockClient.profileHeader) == Fixture.ours)
                }
            }
        }

        // MARK: - Reading health

        @Test
        func healthCarriesTheRunningProfilesFingerprintThroughToTheModel() async throws {
            try await withAppTestEnvironment {
                StubURLProtocol.install { request in
                    (Stub.response(request, 200), Fixture.health(fingerprint: Fixture.ours))
                }

                guard case .up(let health) = await Stub.makeClient(profile: Fixture.ours).health() else {
                    Issue.record("a well-formed health read as something other than up")
                    return
                }

                #expect(health.profileFingerprint == Fixture.ours)
                #expect(health.proxyUp == true)
            }
        }

        @Test func nothingListeningOnThePortReadsAsDown() async throws {
            try await withAppTestEnvironment {
                StubURLProtocol.install { _ in throw URLError(.cannotConnectToHost) }

                guard case .down = await Stub.makeClient(profile: Fixture.ours).health() else {
                    Issue.record("a refused connection is the one case that really is 'stopped'")
                    return
                }
            }
        }

        @Test
        func aTimeoutIsUnreadableRatherThanStoppedBecauseAProxyMayWellBeRunning() async throws {
            try await withAppTestEnvironment {
                StubURLProtocol.install { _ in throw URLError(.timedOut) }

                guard case .unreadable(let reason) = await Stub.makeClient(profile: Fixture.ours).health() else {
                    Issue.record("a timeout says nothing about whether a proxy is there")
                    return
                }
                #expect(!reason.isEmpty, "an unreadable health with no reason explains nothing")
            }
        }

        @Test
        func anErrorStatusIsUnreadableAndRepeatsWhatTheServerSaid() async throws {
            try await withAppTestEnvironment {
                StubURLProtocol.install { request in
                    (Stub.response(request, 500), Data("<html>gateway barfed</html>".utf8))
                }

                guard case .unreadable(let reason) = await Stub.makeClient(profile: Fixture.ours).health() else {
                    Issue.record("HTTP 500 is something answering, not nothing listening")
                    return
                }
                #expect(reason.contains("500"), "\(reason)")
            }
        }

        @Test
        func aBodyThatIsNotAHealthReadingIsUnreadableRatherThanAnIdleProxy() async throws {
            try await withAppTestEnvironment {
                // Every field of `Health` is optional, so `{}` decodes cleanly into an all-nil reading —
                // which would render as a proxy that is up and simply not intercepting.
                for body in ["{}", #"{"intercepting":true}"#, "not json at all", "[]"] {
                    StubURLProtocol.install { request in (Stub.response(request, 200), Data(body.utf8)) }

                    guard case .unreadable = await Stub.makeClient(profile: Fixture.ours).health() else {
                        Issue.record("'\(body)' was accepted as a health reading")
                        return
                    }
                }
            }
        }

        // MARK: - The 409 the header now provokes

        @Test
        func theScopingRefusalNamesBothProfilesInsteadOfTheBareSlug() async throws {
            try await withAppTestEnvironment {
                // `control._guard` sends no `detail` for this one — the two fingerprints are the whole
                // explanation, and "profile_mismatch" alone leaves the operator with no way to tell which
                // proxy answered.
                StubURLProtocol.install { request in
                    (
                        Stub.response(request, 409),
                        Data(
                            (#"{"error":"profile_mismatch","running":"\#(Fixture.theirs)","#
                                + #""requested":"\#(Fixture.ours)"}"#).utf8)
                    )
                }

                let error = try #require(
                    await #expect(throws: (any Error).self) {
                        try await Stub.makeClient(profile: Fixture.ours).activate("baseline")
                    })
                let message = error.localizedDescription
                #expect(message.contains(Fixture.theirs), "which proxy answered: \(message)")
                #expect(message.contains(Fixture.ours), "and which profile asked: \(message)")
            }
        }

        // MARK: - What the menu then shows

        @Test
        func aProxyRunningAnotherProfileIsNamedAsSuchAndItsDataIsNotShown() async throws {
            try await withAppTestEnvironment {
                StubURLProtocol.install { request in
                    (Stub.response(request, 200), Fixture.health(fingerprint: Fixture.theirs))
                }
                let model = makeModel(expecting: Fixture.ours)

                await model.refresh()

                #expect(model.status == .foreignProfile(running: Fixture.theirs))
                #expect(
                    model.statusLine.contains(Fixture.theirs),
                    "the line must name the proxy that answered: \(model.statusLine)")
                #expect(model.scenarios == nil, "another profile's scenarios are not this profile's to show")
                #expect(model.recent.isEmpty, "nor its traffic")
                #expect(model.simBundleId == nil, "relaunching another profile's app is not a thing to offer")
                #expect(model.stopsRatherThanStarts, "the remedy is to stop the proxy holding the port")
                #expect(
                    StubURLProtocol.requests.map { $0.url?.path } == ["/__mock__/health"],
                    "the secondary reads were made against a proxy that is not ours")
            }
        }

        @Test
        func aMatchingFingerprintIsTheOrdinaryInterceptingReading() async throws {
            try await withAppTestEnvironment {
                StubURLProtocol.install { request in
                    request.url?.path == "/__mock__/health"
                        ? (Stub.response(request, 200), Fixture.health(fingerprint: Fixture.ours))
                        : Stub.read(request)
                }
                let model = makeModel(expecting: Fixture.ours)

                await model.refresh()

                #expect(model.status == .intercepting)
                #expect(model.simBundleId == "com.example.Store")
                #expect(model.scenarios != nil)
            }
        }

        @Test
        func anEngineTooOldToReportItsProfileIsAnotherProfileUntilItSaysOtherwise() async throws {
            try await withAppTestEnvironment {
                // A missing fingerprint is a proxy nothing can vouch for. Accepted as ours it let the
                // app activate and reset a stranger's profile behind a daemon that enforces no guard;
                // the CLI refuses it the same way now.
                StubURLProtocol.install { request in
                    request.url?.path == "/__mock__/health"
                        ? (Stub.response(request, 200), Fixture.health(fingerprint: nil))
                        : Stub.read(request)
                }
                let model = makeModel(expecting: Fixture.ours)

                await model.refresh()

                #expect(model.status == .foreignProfile(running: "none reported"))
                #expect(model.ownHealth == nil, "and nothing of it is shown under this profile's name")
            }
        }

        @Test
        func aPACThatCouldNotBeReadIsNotShownAsNotIntercepting() async throws {
            try await withAppTestEnvironment {
                // The engine reports `intercepting: false` *with* a `pacError`: it could not observe the
                // PAC, which is not the same as observing it disabled. The menu used to say "not
                // intercepting — press Start" for both, presenting an unknown as a fact.
                StubURLProtocol.install { request in
                    request.url?.path == "/__mock__/health"
                        ? (
                            Stub.response(request, 200),
                            Fixture.health(
                                fingerprint: Fixture.ours, intercepting: false,
                                extra: #","pacError":"networksetup failed""#)
                        )
                        : Stub.read(request)
                }
                let model = makeModel(expecting: Fixture.ours)

                await model.refresh()

                #expect(model.status == .pacUnobserved("networksetup failed"))
                #expect(model.statusLine == "Proxy up, PAC could not be read: networksetup failed")
                #expect(!model.stopsRatherThanStarts, "Start still runs `up`, which re-observes and says what it found")
                #expect(model.ownHealth != nil, "the proxy is ours; its scenarios and traffic still show")
            }
        }

        @Test
        func aProxyThatCouldNotBeReadIsNeverRenderedAsStopped() async throws {
            try await withAppTestEnvironment {
                StubURLProtocol.install { request in (Stub.response(request, 500), Data("nope".utf8)) }
                let model = makeModel(expecting: Fixture.ours)

                await model.refresh()

                guard case .unreadable = model.status else {
                    Issue.record("'Stopped' is a claim about the port that nothing here supports")
                    return
                }
                #expect(model.statusLine.hasPrefix("Could not read the proxy's health"), "\(model.statusLine)")
                #expect(model.stopsRatherThanStarts, "something holds the port; Stop is what deals with it")
                #expect(model.simBundleId == nil)
            }
        }

        // MARK: - Not knowing the profile

        @Test
        func aProfileTheCLICouldNotNameLeavesTheMenuSilentRatherThanUnscoped() async throws {
            try await withAppTestEnvironment {
                StubURLProtocol.install { request in Stub.read(request) }
                let model = makeModel(
                    expecting: nil,
                    discover: { throw Control.ProfileUnknown(reason: "lyrebird not found") })

                await model.discoverProfile()
                await model.refresh()

                guard case .profileUnknown(let reason) = model.status else {
                    Issue.record("without a fingerprint every reading is somebody's, not necessarily ours")
                    return
                }
                #expect(reason == "lyrebird not found")
                #expect(model.lastError?.contains("lyrebird not found") == true, "\(model.lastError ?? "nil")")
                #expect(
                    StubURLProtocol.requests.isEmpty,
                    "an unscoped request is answered by whatever profile holds the port")
                #expect(model.simBundleId == nil)
                #expect(!model.stopsRatherThanStarts)
            }
        }

        @Test
        func activateRefusesRatherThanSwitchingWhicheverProfileHoldsThePort() async throws {
            try await withAppTestEnvironment {
                StubURLProtocol.install { request in Stub.read(request) }
                let model = makeModel(expecting: nil)

                await model.activate("orders-outage")

                #expect(StubURLProtocol.requests.isEmpty, "the PUT went out unscoped")
                #expect(model.lastError?.contains("orders-outage") == true, "\(model.lastError ?? "nil")")
                #expect(!model.busy)
            }
        }

        @Test
        func changingTheProfileInSettingsDropsWhatTheOldOneRead() async throws {
            try await withAppTestEnvironment {
                StubURLProtocol.install { request in
                    request.url?.path == "/__mock__/health"
                        ? (Stub.response(request, 200), Fixture.health(fingerprint: Fixture.ours))
                        : Stub.read(request)
                }
                let fingerprint = MutableFingerprint(Fixture.ours)
                let model = makeModel(
                    expecting: Fixture.ours,
                    discover: { fingerprint.value })
                await model.refresh()
                #expect(model.status == .intercepting)
                #expect(model.scenarios != nil)

                fingerprint.value = Fixture.theirs  // Settings now points at another profile
                await model.settingsChanged()

                #expect(
                    model.status == .foreignProfile(running: Fixture.ours),
                    "the proxy did not move; the profile the menu means did")
                #expect(model.scenarios == nil, "the old profile's scenario list outlived the profile")
                #expect(model.recent.isEmpty)
            }
        }

        @Test
        func aReadThatBeganUnderTheOldProfileIsNotCommittedUnderTheNewOne() async throws {
            try await withAppTestEnvironment {
                // `@AppStorage` writes on every keystroke, so the profile changes long before the sheet is
                // dismissed and nothing has bumped a generation counter yet. A read already in flight is
                // still describing the profile it started under.
                let gate = DispatchSemaphore(value: 0)
                defer { gate.signal() }
                StubURLProtocol.install { request in
                    if request.url?.path == "/__mock__/health" { gate.wait() }
                    return Stub.read(request)
                }
                let model = makeModel(expecting: Fixture.ours)

                let refresh = Task { await model.refresh() }
                try await StubURLProtocol.waitForRequest("/__mock__/health", releasing: gate, task: refresh)
                #expect(!StubURLProtocol.requests.isEmpty, "the refresh never sent its health request")
                Config.defaults.set("/tmp/another-profile", forKey: Config.profilePathKey)
                gate.signal()
                await refresh.value

                #expect(model.healthRead == nil, "a reading taken under the previous profile was kept")
                #expect(model.scenarios == nil)
                #expect(model.recent.isEmpty)
            }
        }

        @Test
        func aFingerprintDiscoveredUnderTheOldProfileScopesNothingAfterTheEdit() async throws {
            try await withAppTestEnvironment {
                // The sheet has not been dismissed yet, so nothing has re-discovered — but the fingerprint
                // on hand answers a question about the profile that was configured a keystroke ago, and a
                // header built from it would name that one on a call meant for this one.
                StubURLProtocol.install { request in Stub.read(request) }
                let model = makeModel(expecting: nil, discover: { Fixture.ours })
                await model.discoverProfile()
                #expect(model.expectedFingerprint == Fixture.ours)

                Config.defaults.set("/tmp/another-profile", forKey: Config.profilePathKey)
                await model.refresh()

                #expect(
                    StubURLProtocol.requests.isEmpty,
                    "the call went out scoped to the profile that is no longer configured")
                #expect(model.healthRead == nil)
                #expect(model.scenarios == nil)
                #expect(model.recent.isEmpty)
            }
        }

        // MARK: - Start and Stop

        @Test
        func aStartThatCouldNotRunTheLauncherSaysSoInsteadOfLookingLikeNothingHappened()
            async throws
        {
            try await withAppTestEnvironment {
                // Pointed at a path that is not there, so the test cannot start a proxy on the machine
                // running it — the failure it pins is the one an operator sees with the wrong path
                // in Settings.
                Config.defaults.set("/does-not-exist/lyrebird", forKey: Config.lyrebirdPathKey)
                StubURLProtocol.install { _ in throw URLError(.cannotConnectToHost) }
                let model = makeModel(expecting: Fixture.ours)

                await model.toggle()

                #expect(model.status == .down)
                #expect(model.lastError?.contains("/does-not-exist/lyrebird") == true, "\(model.lastError ?? "nil")")
                #expect(!model.busy)
            }
        }

        // MARK: - Bounding the shell-out the lookup rides on

        @Test
        func aCancelledShellOutStopsWaitingForAChildThatDeclinesSIGTERM() async throws {
            try await withAppTestEnvironment {
                // The discovery timeout cancels the task running the CLI, and cancellation sends SIGTERM
                // and then goes on awaiting the exit and the output drain — so a child that ignores it
                // makes the "15 second" bound as long as the child feels like. The escalation is what
                // makes the bound real, and it belongs to every CLI call, not only this one.
                let reader = ReaderHandle()
                let started = Date()
                let task = Task {
                    await Control.shell(
                        "/bin/sh", ["-c", #"trap "" TERM; sleep 30"#],
                        readerStarted: { reader.buffer = $0 })
                }
                // Wait for the reader to exist, not for a fixed 300 ms: on a slow runner the
                // cancellation could land before the child or its reader did, and the escalation
                // path this test exists for would never run.
                for _ in 0..<500 where reader.buffer == nil {
                    try await Task.sleep(for: .milliseconds(10))
                }
                #expect(reader.buffer != nil, "the reader never started, so there was nothing to cancel")

                task.cancel()
                _ = await task.value

                #expect(
                    Date().timeIntervalSince(started) < 6,
                    "the call waited for a child that had been asked politely and refused")
                // And returning is not enough: the `sleep` still holds the write end for another half
                // minute, so a reader merely stopped being waited for would sit on the pipe and go on
                // filling a buffer nobody will read.
                let buffer = try #require(reader.buffer, "the call never started a reader")
                for _ in 0..<100 where !buffer.isFinished {
                    try await Task.sleep(for: .milliseconds(10))
                }
                #expect(buffer.isFinished, "the reader was abandoned rather than shut down")
            }
        }

        // MARK: - Where the fingerprint comes from

        @Test
        func theFingerprintIsReadFromStatusJSONRatherThanDerivedFromAPath() async throws {
            try await withAppTestEnvironment {
                // `sha256(resolved profile dir)[:12]` is the engine's rule, and the app cannot even see
                // the directory when the profile is unset. Parsing the field is the whole of the app's
                // side of it.
                let payload = #"{"proxyUp":false,"intercepting":false,"profileFingerprint":"\#(Fixture.ours)"}"#

                #expect(Control.fingerprint(fromStatusJSON: Data(payload.utf8)) == Fixture.ours)
            }
        }

        @Test
        func aStatusThatExitedNonZeroStillNamesTheProfile() async throws {
            try await withAppTestEnvironment {
                // `status` exits 1 whenever this profile is not intercepting — including when another
                // profile holds the port — and prints the JSON regardless. Run through the function
                // discovery itself calls, so a later "require exit 0" would fail here rather than in the
                // one situation the menu most needs to explain.
                let payload = #"""
                    {"proxyUp":true,"intercepting":false,"profileMismatch":true,
                     "profileFingerprint":"\#(Fixture.ours)","runningProfileFingerprint":"\#(Fixture.theirs)"}
                    """#

                let fingerprint = try Control.fingerprint(from: Control.Result(output: payload, status: 1))

                #expect(fingerprint == Fixture.ours)
            }
        }

        @Test
        func anOutputWithNoJSONAtAllIsReportedWithWhatTheCLIPrinted() async throws {
            try await withAppTestEnvironment {
                let result = Control.Result(output: "lyrebird: no such profile directory\n", status: 2)

                let error = try #require(
                    #expect(throws: (any Error).self) {
                        try Control.fingerprint(from: result)
                    })
                #expect(
                    error.localizedDescription.contains("no such profile directory"),
                    "the reason lives in the CLI's own output: \(error.localizedDescription)")
            }
        }

        @Test
        func textAroundTheJSONIsToleratedBecauseTheLauncherMergesStderrIntoStdout() async throws {
            try await withAppTestEnvironment {
                let output =
                    "warning: something on stderr\n"
                    + #"{"profileFingerprint":"\#(Fixture.ours)"}"# + "\ntrailing noise\n"

                #expect(Control.fingerprint(fromStatusJSON: Data(output.utf8)) == Fixture.ours)
            }
        }

        @Test
        func anOutputWithNoFingerprintYieldsNilRatherThanAGuess() async throws {
            try await withAppTestEnvironment {
                for output in [
                    "", "Usage: lyrebird [OPTIONS]", #"{"proxyUp":true}"#,
                    #"{"profileFingerprint":""}"#,
                ] {
                    #expect(
                        Control.fingerprint(fromStatusJSON: Data(output.utf8)) == nil,
                        "'\(output)' produced a fingerprint out of nothing")
                }
            }
        }
    }

}

/// Fixtures shared by the tests above. They live outside the main-actor suite because the stub's
/// handler runs on `URLSession`'s own queue and has to build a body there.
private enum Fixture {
    /// Short and readable rather than realistic: the engine's are `sha256(profile dir)[:12]`, and
    /// nothing here is helped by twelve hex digits.
    static let ours = "a1b2c3"
    static let theirs = "d4e5f6"

    /// A health body with whatever the test needs said about it.
    static func health(fingerprint: String?, intercepting: Bool = true, extra: String = "") -> Data {
        let profile = fingerprint.map { #""profileFingerprint":"\#($0)","# } ?? ""
        return Data(
            (#"{"activeScenario":"baseline","overrideCount":2,"proxyUp":true,"#
                + #""intercepting":\#(intercepting),\#(profile)"# + #""simBundleId":"com.example.Store"\#(extra)}"#)
                .utf8)
    }
}

/// Holds the buffer `Control.shell` hands over, so the test can look at it after the call it was
/// handed to has returned.
private final class ReaderHandle: @unchecked Sendable {
    private let lock = NSLock()
    private var stored: Control.OutputBuffer?

    var buffer: Control.OutputBuffer? {
        get {
            lock.lock()
            defer { lock.unlock() }
            return stored
        }
        set {
            lock.lock()
            stored = newValue
            lock.unlock()
        }
    }
}

/// A fingerprint a test can change between calls. The discovery closure is `@Sendable`, so it
/// cannot capture a plain `var`.
private final class MutableFingerprint: @unchecked Sendable {
    private let lock = NSLock()
    private var stored: String

    init(_ value: String) {
        stored = value
    }

    var value: String {
        get {
            lock.lock()
            defer { lock.unlock() }
            return stored
        }
        set {
            lock.lock()
            stored = newValue
            lock.unlock()
        }
    }
}

/// Changing the control port in Settings wrote the new URL and reconnected, and the proxy on the
/// old port kept intercepting with the PAC installed while the menu said Stopped and offered Start.
/// `down` needs no port since the session journal, so the fix is an order: stop the session the
/// old URL addresses, then write the new one — and refuse the edit when that stop fails.
extension AppTests {
    @MainActor
    struct SettingsCommitTests {
        private static let newURL = "http://127.0.0.1:9000"

        private func recorded(_ calls: URL) -> String { recordedCalls(calls) }

        private func commit(_ model: AppModel, to url: String, launcher: String) async -> String? {
            await model.commitSettings(controlURL: url, launcher: launcher, profile: "")
        }

        @Test
        func aChangedControlURLStopsTheOldSessionBeforeItIsWritten() async throws {
            try await withAppTestEnvironment {
                let launcher = try spyLauncher(exiting: 0)
                let model = makeModel(expecting: Fixture.ours)

                let refusal = await commit(model, to: Self.newURL, launcher: launcher.path)

                #expect(refusal == nil)
                // `down`, and against the old URL's port: the settings were unwritten when it ran.
                #expect(recorded(launcher.calls).contains("down port=8088"))
                #expect(Config.defaults.string(forKey: Config.controlURLKey) == Self.newURL)
            }
        }

        @Test
        func aDownThatFailsRefusesTheEditAndWritesNothing() async throws {
            try await withAppTestEnvironment {
                let launcher = try spyLauncher(exiting: 1)
                Config.defaults.set("/before/profile", forKey: Config.profilePathKey)
                let model = makeModel(expecting: Fixture.ours)

                // Every setting differs from what is stored, so a partial write would show.
                let refusal = await model.commitSettings(
                    controlURL: Self.newURL, launcher: "/after/launcher", profile: "/after/profile")

                #expect(refusal?.contains("could not be stopped") == true)
                #expect(recorded(launcher.calls).contains("down"), "the refusal came from a `down` that ran")
                #expect(Config.defaults.string(forKey: Config.controlURLKey) != Self.newURL)
                #expect(Config.defaults.string(forKey: Config.lyrebirdPathKey) == launcher.path)
                #expect(Config.defaults.string(forKey: Config.profilePathKey) == "/before/profile")
            }
        }

        @Test
        func anUnchangedControlURLRunsNoDown() async throws {
            try await withAppTestEnvironment {
                let launcher = try spyLauncher(exiting: 1)  // a `down` here would refuse, and be recorded
                let model = makeModel(expecting: Fixture.ours)
                let current = Config.defaults.string(forKey: Config.controlURLKey) ?? Config.defaultControlURL

                let refusal = await commit(model, to: current, launcher: launcher.path)

                #expect(refusal == nil)
                // Profile discovery runs the launcher after any save; `down` must not be among the calls.
                #expect(!recorded(launcher.calls).contains("down"))
            }
        }

        @Test
        func aSecondSaveWhileTheFirstIsStoppingTheOldSessionIsRefused() async throws {
            try await withAppTestEnvironment {
                let launcher = try spyLauncher(exiting: 0)
                let model = makeModel(expecting: Fixture.ours)
                model.busy = true  // the first save's `down` is still running

                let refusal = await commit(model, to: Self.newURL, launcher: launcher.path)

                #expect(refusal?.contains("another save") == true)
                #expect(recorded(launcher.calls) == "")
                #expect(Config.defaults.string(forKey: Config.controlURLKey) != Self.newURL)
            }
        }

        @Test
        func mainMenuProvidesStandardEditingCloseAndQuitShortcuts() throws {
            let delegate = AppDelegate()
            let main = delegate.makeMainMenu()
            let edit = try #require(main.items.first { $0.title == "Edit" }?.submenu)
            let editKeys = Set(edit.items.map(\.keyEquivalent))
            #expect(editKeys.isSuperset(of: ["z", "Z", "x", "c", "v", "a"]))
            let file = try #require(main.items.first { $0.title == "File" }?.submenu)
            #expect(file.items.contains { $0.keyEquivalent == "w" })
            let app = try #require(main.items.first { $0.title == "Lyrebird" }?.submenu)
            #expect(app.items.contains { $0.keyEquivalent == "q" })
        }

        @Test
        func settingsRejectsRelativeProfileTrimsWhitespaceAndPreservesUnsavedEditsWhenReopened() async throws {
            try await withAppTestEnvironment {
                let launcher = try spyLauncher(exiting: 0)
                let model = makeModel(expecting: Fixture.ours, discover: { Fixture.ours })
                let settings = SettingsWindowController(model: model)
                settings.showWindow(nil)
                defer { settings.close() }

                // Reopening while visible must not overwrite unsaved text edits.
                settings.profile.stringValue = "relative/profile"
                settings.showWindow(nil)
                #expect(settings.profile.stringValue == "relative/profile")

                // Saving a relative profile path refuses without writing preferences.
                settings.save()
                #expect(Config.profilePath.isEmpty)

                // Saving with surrounding whitespace trims both profile and launcher before persisting.
                settings.launcher.stringValue = "  \(launcher.path)  "
                settings.profile.stringValue = "  /tmp/trimmed-profile  "
                settings.save()
                for _ in 0..<100 where Config.profilePath.isEmpty {
                    try await Task.sleep(for: .milliseconds(10))
                }
                #expect(Config.profilePath == "/tmp/trimmed-profile")
                #expect(Config.lyrebirdPath == launcher.path)
            }
        }
    }
}
