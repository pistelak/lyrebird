import AppKit
import Foundation
import Testing

@testable import Lyrebird

private enum MultiSimFixture {
    static let fingerprint = "abcd12345678"
    static let foreignFingerprint = "ffff00001111"

    static let twoDevicesHealth = """
        {
          "ok": true,
          "proxyUp": true,
          "intercepting": true,
          "activeScenario": null,
          "overrideCount": null,
          "profileFingerprint": "\(fingerprint)",
          "simBundleId": "com.example.Store",
          "devices": {
            "SIM-B": {
              "udid": "SIM-B",
              "name": "iPhone Beta",
              "activeScenario": "checkout",
              "overrideCount": 2
            },
            "SIM-A": {
              "udid": "SIM-A",
              "name": "iPhone Alpha",
              "activeScenario": "default",
              "overrideCount": 1
            }
          }
        }
        """

    static let duplicateNamesHealth = """
        {
          "ok": true,
          "proxyUp": true,
          "intercepting": true,
          "activeScenario": null,
          "overrideCount": null,
          "profileFingerprint": "\(fingerprint)",
          "simBundleId": "com.example.Store",
          "devices": {
            "22222222-BBBB": {
              "udid": "22222222-BBBB",
              "name": "iPhone 17",
              "activeScenario": "checkout",
              "overrideCount": 2
            },
            "11111111-AAAA": {
              "udid": "11111111-AAAA",
              "name": "iPhone 17",
              "activeScenario": "default",
              "overrideCount": 1
            }
          }
        }
        """

    static let foreignTwoDevicesHealth = """
        {
          "ok": true,
          "proxyUp": true,
          "intercepting": true,
          "activeScenario": null,
          "overrideCount": null,
          "profileFingerprint": "\(foreignFingerprint)",
          "devices": {
            "SIM-A": {
              "udid": "SIM-A",
              "name": "iPhone Alpha",
              "activeScenario": "default",
              "overrideCount": 1
            },
            "SIM-B": {
              "udid": "SIM-B",
              "name": "iPhone Beta",
              "activeScenario": "checkout",
              "overrideCount": 2
            }
          }
        }
        """

    static let emptyDevicesHealth = """
        {
          "ok": true,
          "proxyUp": true,
          "intercepting": true,
          "activeScenario": null,
          "overrideCount": null,
          "profileFingerprint": "\(fingerprint)",
          "simBundleId": "com.example.Store",
          "devices": {}
        }
        """

    static let onlyAHealth = """
        {
          "ok": true,
          "proxyUp": true,
          "intercepting": true,
          "activeScenario": "alpha-only",
          "overrideCount": 1,
          "profileFingerprint": "\(fingerprint)",
          "simBundleId": "com.example.Store",
          "devices": {
            "SIM-A": {
              "udid": "SIM-A",
              "name": "iPhone Alpha",
              "activeScenario": "alpha-only",
              "overrideCount": 1
            }
          }
        }
        """

    static let onlyBHealth = """
        {
          "ok": true,
          "proxyUp": true,
          "intercepting": true,
          "activeScenario": "checkout",
          "overrideCount": 2,
          "profileFingerprint": "\(fingerprint)",
          "simBundleId": "com.example.Store",
          "devices": {
            "SIM-B": {
              "udid": "SIM-B",
              "name": "iPhone Beta",
              "activeScenario": "checkout",
              "overrideCount": 2
            }
          }
        }
        """

    /// Mirrors the exact JSON emitted by `engine/addon.py` (`tls_clienthello` + `_record`),
    /// containing entries for SIM-A, SIM-B, and an unattributed host CONNECT.
    static func allEngineRecentEntries() -> [[String: Any]] {
        [
            [
                "id": "1",
                "time": "2026-01-01T12:00:00+00:00",
                "method": "GET",
                "host": "api.example.com",
                "path": "/api/home",
                "status": 200,
                "matched": "ovr_a",
                "simulator": "SIM-A",
            ],
            [
                "id": "2",
                "time": "2026-01-01T12:00:01+00:00",
                "method": "POST",
                "host": "api.example.com",
                "path": "/api/checkout",
                "status": 503,
                "matched": "ovr_b",
                "simulator": "SIM-B",
            ],
            [
                "id": "u1",
                "time": "2026-01-01T12:00:02+00:00",
                "method": "CONNECT",
                "host": "api.example.com",
                "path": "",
                "status": 0,
                "matched": NSNull(),
                "simulator": NSNull(),
                "unattributed": "not_attached_simulator",
            ],
        ]
    }

    static func scenariosJSON(active: String?) -> String {
        let activeLiteral = active.map { "\"\($0)\"" } ?? "null"
        return """
            {
              "active": \(activeLiteral),
              "scenarios": [
                {"name": "default", "overrideCount": 1, "verified": true},
                {"name": "checkout", "overrideCount": 2, "verified": false}
              ]
            }
            """
    }

    static func serve(
        _ request: URLRequest, healthBody: String = twoDevicesHealth
    ) -> (HTTPURLResponse, Data) {
        let path = request.url?.path ?? ""
        let device = request.value(forHTTPHeaderField: MockClient.deviceHeader)
        switch path {
        case "/__mock__/health":
            return (Stub.response(request, 200), Data(healthBody.utf8))
        case "/__mock__/scenarios":
            let active = device == "SIM-B" ? "checkout" : (device == "SIM-A" ? "default" : nil)
            return (Stub.response(request, 200), Data(scenariosJSON(active: active).utf8))
        case "/__mock__/recent":
            if request.httpMethod == "DELETE" {
                return (Stub.response(request, 200), Data(#"{"ok":true}"#.utf8))
            }
            // Match `engine/store.py` `recent_list(device)`: scoped requests return ONLY rows
            // whose `simulator` equals the header (filtering out unattributed rows); unscoped
            // requests return all rows including unattributed ones.
            let entries = allEngineRecentEntries()
            let filtered: [[String: Any]]
            if let device {
                filtered = entries.filter { ($0["simulator"] as? String) == device }
            } else {
                filtered = entries
            }
            let data = (try? JSONSerialization.data(withJSONObject: filtered)) ?? Data("[]".utf8)
            return (Stub.response(request, 200), data)
        case "/__mock__/rules":
            let scenario =
                URLComponents(url: request.url!, resolvingAgainstBaseURL: false)?
                .queryItems?.first(where: { $0.name == "scenario" })?.value
                ?? (device == "SIM-B" ? "checkout" : "default")
            let body = """
                {"scenario":"\(scenario)","notWhole":[],"rules":[]}
                """
            return (Stub.response(request, 200), Data(body.utf8))
        case "/__mock__/scenarios/active":
            return (Stub.response(request, 200), Data(#"{"active":"checkout"}"#.utf8))
        default:
            return (Stub.response(request, 200), Data("{}".utf8))
        }
    }
}

extension AppTests {
    @MainActor
    struct MultiSimulatorTests {

        // MARK: - Decoding and header scoping

        @Test
        func nullActiveInScenarioListDecodesAndShowsRootScenarios() throws {
            let decoded = try JSONDecoder().decode(
                ScenarioList.self, from: Data(MultiSimFixture.scenariosJSON(active: nil).utf8))

            #expect(decoded.active == nil)
            let shown = decoded.shownFolder()
            #expect(shown.caption == nil)
            #expect(shown.scenarios.map(\.name) == ["default", "checkout"])
        }

        @Test
        func clientSendsDeviceHeaderOnlyWhenScoped() async throws {
            try await withAppTestEnvironment {
                StubURLProtocol.install { request in MultiSimFixture.serve(request) }

                var scoped = Stub.makeClient(profile: MultiSimFixture.fingerprint)
                scoped.device = "SIM-B"
                _ = await scoped.scenarios()
                try await scoped.activate("checkout")

                let unscoped = Stub.makeClient(profile: MultiSimFixture.fingerprint)
                _ = await unscoped.health()

                let requests = StubURLProtocol.requests
                #expect(requests.count == 3)
                #expect(requests[0].value(forHTTPHeaderField: MockClient.deviceHeader) == "SIM-B")
                #expect(requests[1].value(forHTTPHeaderField: MockClient.deviceHeader) == "SIM-B")
                #expect(requests[2].value(forHTTPHeaderField: MockClient.deviceHeader) == nil)
            }
        }

        // MARK: - AppModel multi-simulator refresh, switching, and detach healing

        @Test
        func refreshAutoSelectsFirstSortedDeviceAndScopesReadsToIt() async throws {
            try await withAppTestEnvironment {
                StubURLProtocol.install { request in MultiSimFixture.serve(request) }
                let model = makeModel(expecting: MultiSimFixture.fingerprint)
                model.windowOpened()

                await model.refresh()

                #expect(model.attachedDevices.map(\.udid) == ["SIM-A", "SIM-B"])
                #expect(model.selectedDevice?.udid == "SIM-A")
                #expect(model.activeScenario == "default")
                #expect(model.activeOverrideCount == 1)
                #expect(model.statusLine.contains("2 simulators"))
                #expect(model.statusLine.contains("iPhone Alpha"))
                #expect(model.scenarios?.active == "default")
                #expect(model.recent.first?.path == "/api/home")

                let scopedPaths = Set(["/__mock__/scenarios", "/__mock__/recent", "/__mock__/rules"])
                let scopedRequests = StubURLProtocol.requests.filter { scopedPaths.contains($0.url?.path ?? "") }
                #expect(scopedRequests.count == 3)
                #expect(scopedRequests.allSatisfy { $0.value(forHTTPHeaderField: MockClient.deviceHeader) == "SIM-A" })
            }
        }

        @Test
        func selectDeviceSwitchesScopeForReadsAndWritesAndHealsWhenDetached() async throws {
            try await withAppTestEnvironment {
                StubURLProtocol.install { request in MultiSimFixture.serve(request) }
                let model = makeModel(expecting: MultiSimFixture.fingerprint)
                await model.refresh()
                #expect(model.selectedDevice?.udid == "SIM-A")

                await model.selectDevice("SIM-B")

                #expect(model.selectedDevice?.udid == "SIM-B")
                #expect(model.activeScenario == "checkout")
                #expect(model.scenarios?.active == "checkout")
                #expect(model.recent.first?.path == "/api/checkout")

                StubURLProtocol.install { request in MultiSimFixture.serve(request) }
                await model.activate("default")
                let activateRequest = try #require(
                    StubURLProtocol.requests.first { $0.url?.path == "/__mock__/scenarios/active" })
                #expect(activateRequest.value(forHTTPHeaderField: MockClient.deviceHeader) == "SIM-B")

                // Switch back to SIM-A, then simulate SIM-A detaching before the next poll.
                await model.selectDevice("SIM-A")
                #expect(model.selectedDevice?.udid == "SIM-A")

                StubURLProtocol.install { request in
                    MultiSimFixture.serve(request, healthBody: MultiSimFixture.onlyBHealth)
                }
                await model.refresh()

                #expect(model.attachedDevices.map(\.udid) == ["SIM-B"])
                #expect(model.selectedDevice?.udid == "SIM-B")
                #expect(model.scenarios?.active == "checkout")
                #expect(model.recent.first?.path == "/api/checkout")
            }
        }

        @Test
        func transientHealthTimeoutRetainsSelectedDeviceAndScopesClear() async throws {
            try await withAppTestEnvironment {
                StubURLProtocol.install { request in MultiSimFixture.serve(request) }
                let model = makeModel(expecting: MultiSimFixture.fingerprint)
                await model.refresh()
                await model.selectDevice("SIM-B")
                #expect(model.selectedDeviceUDID == "SIM-B")

                // Transient timeout must not lose SIM-B, clear browser selection, or turn Clear global.
                let browser = RulesWindowController(model: model, restore: false)
                browser.state.select(.recent)
                browser.state.recentSelection = RecentEntry.Key(id: "2", time: "2026-01-01T12:00:01+00:00")
                browser.render()

                StubURLProtocol.install { request in
                    if request.url?.path == "/__mock__/health" { throw URLError(.timedOut) }
                    return (Stub.response(request, 200), Data(#"{"ok":true}"#.utf8))
                }
                await model.refresh()
                browser.render()
                #expect(model.selectedDeviceUDID == "SIM-B")
                #expect(browser.state.recentSelection?.id == "2")

                await model.clearRecent()
                let deleteRequest = try #require(
                    StubURLProtocol.requests.first {
                        $0.url?.path == "/__mock__/recent" && $0.httpMethod == "DELETE"
                    })
                #expect(deleteRequest.value(forHTTPHeaderField: MockClient.deviceHeader) == "SIM-B")

                // Recovery keeps SIM-B selected rather than resetting to first sorted SIM-A.
                StubURLProtocol.install { request in MultiSimFixture.serve(request) }
                await model.refresh()
                browser.render()
                #expect(model.selectedDevice?.udid == "SIM-B")
                #expect(browser.state.recentSelection?.id == "2")
            }
        }

        @Test
        func zeroAttachedDevicesDisablesMutationsButAllowsReload() async throws {
            try await withAppTestEnvironment {
                StubURLProtocol.install { request in
                    MultiSimFixture.serve(request, healthBody: MultiSimFixture.emptyDevicesHealth)
                }
                let launcher = try spyLauncher(exiting: 0)
                let model = makeModel(expecting: MultiSimFixture.fingerprint)
                await model.refresh()

                #expect(model.deviceScope == .noDevices)
                #expect(!model.canMutateDeviceState)
                #expect(model.statusLine == "Intercepting · no simulator attached")

                StubURLProtocol.install { request in
                    MultiSimFixture.serve(request, healthBody: MultiSimFixture.emptyDevicesHealth)
                }
                await model.activate("checkout")
                #expect(model.lastError?.contains("no simulator is attached") == true)
                #expect(!StubURLProtocol.requests.contains { $0.url?.path == "/__mock__/scenarios/active" })

                await model.relaunchApp()
                #expect(model.lastError?.contains("No simulator is attached") == true)
                #expect(recordedCalls(launcher.calls).isEmpty)

                // Reload remains allowed even with zero attached devices.
                await model.reloadScenarios()
                #expect(StubURLProtocol.requests.contains { $0.url?.path == "/__mock__/scenarios/reload" })

                let menuController = StatusItemController(model: model)
                let delegate = try #require(menuController.menu.delegate)
                menuController.menu.removeAllItems()
                delegate.menuWillOpen?(menuController.menu)
                let relaunchItem = try #require(menuController.menu.items.first { $0.title == "Relaunch app" })
                #expect(!relaunchItem.isEnabled)
                let scenarioItems = menuController.menu.items.filter { $0.representedObject is String }
                #expect(!scenarioItems.isEmpty)
                #expect(scenarioItems.allSatisfy { !$0.isEnabled })

                let browser = RulesWindowController(model: model, restore: false)
                browser.state.select(.scenario("checkout"))
                browser.render()
                #expect(!browser.canActivateSelection)
            }
        }

        @Test
        func transitionThroughZeroDevicesResetsBrowsedScenarioToNewDevice() async throws {
            try await withAppTestEnvironment {
                StubURLProtocol.install { request in
                    MultiSimFixture.serve(request, healthBody: MultiSimFixture.onlyAHealth)
                }
                let model = makeModel(expecting: MultiSimFixture.fingerprint)
                let controller = RulesWindowController(model: model, restore: false)
                model.windowOpened()
                await model.refresh()
                await model.browse("alpha-only")
                controller.state.select(.scenario("alpha-only"))
                controller.render()
                #expect(controller.state.scenario == "alpha-only")

                // SIM-A detaches -> devices: {}
                StubURLProtocol.install { request in
                    MultiSimFixture.serve(request, healthBody: MultiSimFixture.emptyDevicesHealth)
                }
                await model.refresh()
                controller.render()
                #expect(model.selectedDevice == nil)
                #expect(model.browsedScenario == nil)

                // SIM-B attaches -> browser and model switch to SIM-B's active scenario.
                StubURLProtocol.install { request in
                    MultiSimFixture.serve(request, healthBody: MultiSimFixture.onlyBHealth)
                }
                await model.refresh()
                controller.render()
                #expect(model.selectedDevice?.udid == "SIM-B")
                #expect(model.browsedScenario == "checkout")
                #expect(controller.state.scenario == "checkout")
                let rulesRequest = try #require(
                    StubURLProtocol.requests.last { $0.url?.path == "/__mock__/rules" })
                #expect(rulesRequest.url?.query == "scenario=checkout")
                #expect(rulesRequest.value(forHTTPHeaderField: MockClient.deviceHeader) == "SIM-B")
            }
        }

        // MARK: - CLI wiring with multiple devices

        @Test
        func multiDeviceActionsRunDownAllDetachAndScopedRelaunch() async throws {
            try await withAppTestEnvironment {
                StubURLProtocol.install { request in MultiSimFixture.serve(request) }
                let launcher = try spyLauncher(exiting: 0)
                let model = makeModel(expecting: MultiSimFixture.fingerprint)
                await model.refresh()
                await model.selectDevice("SIM-B")

                await model.relaunchApp()
                await model.detachDevice("SIM-B")
                await model.toggle()

                #expect(
                    recordedCalls(launcher.calls)
                        == "relaunch --simulator SIM-B com.example.Store port=8088\n"
                        + "down --simulator SIM-B port=8088\n"
                        + "down --all port=8088\n")
            }
        }

        @Test
        func detachAndRelaunchFailuresSurfaceInLastError() async throws {
            try await withAppTestEnvironment {
                StubURLProtocol.install { request in MultiSimFixture.serve(request) }
                _ = try spyLauncher(exiting: 1, printing: "detach refused by proxy")
                let model = makeModel(expecting: MultiSimFixture.fingerprint)
                await model.refresh()

                await model.detachDevice("SIM-A")
                #expect(model.lastError?.contains("detach refused by proxy") == true)

                await model.relaunchApp()
                #expect(model.lastError?.contains("detach refused by proxy") == true)
            }
        }

        @Test
        func foreignMultiDeviceStopAndSettingsURLChangeUseDownAll() async throws {
            try await withAppTestEnvironment {
                StubURLProtocol.install { request in
                    MultiSimFixture.serve(request, healthBody: MultiSimFixture.foreignTwoDevicesHealth)
                }
                let launcher = try spyLauncher(exiting: 0)
                let model = makeModel(expecting: MultiSimFixture.fingerprint, discover: { MultiSimFixture.fingerprint })
                await model.refresh()

                #expect(model.status == .foreignProfile(running: MultiSimFixture.foreignFingerprint))
                #expect(model.healthHasMultipleDevices)

                let menuController = StatusItemController(model: model)
                let delegate = try #require(menuController.menu.delegate)
                menuController.menu.removeAllItems()
                delegate.menuWillOpen?(menuController.menu)
                #expect(menuController.menu.items.contains { $0.title == "Stop all sessions" })

                await model.toggle()

                let settingsError = await model.commitSettings(
                    controlURL: "http://127.0.0.1:9099", launcher: launcher.path,
                    profile: "", dockOnlyWhileWindowOpen: false)
                #expect(settingsError == nil)

                #expect(
                    recordedCalls(launcher.calls)
                        == "down --all port=8088\n"
                        + "down --all port=8088\n")
            }
        }

        @Test
        func singleDeviceStopStillRunsBareDown() async throws {
            try await withAppTestEnvironment {
                StubURLProtocol.install { request in
                    MultiSimFixture.serve(request, healthBody: MultiSimFixture.onlyBHealth)
                }
                let launcher = try spyLauncher(exiting: 0)
                let model = makeModel(expecting: MultiSimFixture.fingerprint)
                await model.refresh()

                await model.toggle()

                #expect(recordedCalls(launcher.calls) == "down port=8088\n")
            }
        }

        // MARK: - Menu and browser toolbar UI

        @Test
        func statusMenuShowsSimulatorSwitcherAndBoundDetachOnlyWhenSeveralAttached() async throws {
            try await withAppTestEnvironment {
                StubURLProtocol.install { request in MultiSimFixture.serve(request) }
                let model = makeModel(expecting: MultiSimFixture.fingerprint)
                await model.refresh()

                let controller = StatusItemController(model: model)
                let delegate = try #require(controller.menu.delegate)
                controller.menu.removeAllItems()
                delegate.menuWillOpen?(controller.menu)

                let titles = controller.menu.items.map(\.title)
                #expect(titles.contains("Stop all sessions"))
                #expect(titles.contains("Detach iPhone Alpha"))
                #expect(titles.contains("Relaunch app on iPhone Alpha"))
                #expect(titles.contains("Simulators"))
                #expect(titles.contains("iPhone Alpha  ·  default"))
                #expect(titles.contains("iPhone Beta  ·  checkout"))

                // Scenario items remain the only items carrying a bare String representedObject.
                let scenarioTokens = controller.menu.items.compactMap { $0.representedObject as? String }
                #expect(Set(scenarioTokens) == Set(["default", "checkout"]))

                // Detach menu item is bound to SIM-A even if selection shifts before the click fires.
                let detachItem = try #require(controller.menu.items.first { $0.title == "Detach iPhone Alpha" })
                var detachedUDID: String?
                controller.onDetachDevice = { detachedUDID = $0 }
                await model.selectDevice("SIM-B")
                #expect(NSApp.sendAction(try #require(detachItem.action), to: detachItem.target, from: detachItem))
                #expect(detachedUDID == "SIM-A")

                // Clicking SIM-B updates selection.
                let betaItem = try #require(controller.menu.items.first { $0.title == "iPhone Beta  ·  checkout" })
                var picked: String?
                controller.onSelectDevice = { picked = $0 }
                #expect(NSApp.sendAction(try #require(betaItem.action), to: betaItem.target, from: betaItem))
                #expect(picked == "SIM-B")

                // Drop back to one simulator: menu returns to single-device wording.
                StubURLProtocol.install { request in
                    MultiSimFixture.serve(request, healthBody: MultiSimFixture.onlyBHealth)
                }
                await model.refresh()
                controller.menu.removeAllItems()
                delegate.menuWillOpen?(controller.menu)
                let singleTitles = controller.menu.items.map(\.title)
                #expect(singleTitles.contains("Stop"))
                #expect(!singleTitles.contains("Stop all sessions"))
                #expect(!singleTitles.contains("Simulators"))
            }
        }

        @Test
        func duplicateSimulatorNamesAreDisambiguatedInMenuAndToolbar() async throws {
            try await withAppTestEnvironment {
                StubURLProtocol.install { request in
                    MultiSimFixture.serve(request, healthBody: MultiSimFixture.duplicateNamesHealth)
                }
                let model = makeModel(expecting: MultiSimFixture.fingerprint)
                await model.refresh()

                #expect(model.statusLine.contains("iPhone 17 (11111111)"))

                let menuController = StatusItemController(model: model)
                let delegate = try #require(menuController.menu.delegate)
                menuController.menu.removeAllItems()
                delegate.menuWillOpen?(menuController.menu)
                let titles = menuController.menu.items.map(\.title)
                #expect(titles.contains("iPhone 17 (11111111)  ·  default"))
                #expect(titles.contains("iPhone 17 (22222222)  ·  checkout"))

                let browser = RulesWindowController(model: model, restore: false)
                browser.render()
                let toolbar = try #require(browser.window?.toolbar)
                let deviceItem = try #require(toolbar.items.first { $0.itemIdentifier.rawValue == "device" })
                let picker = try #require(deviceItem.view as? NSPopUpButton)
                #expect(picker.itemTitles == ["iPhone 17 (11111111)", "iPhone 17 (22222222)"])
            }
        }

        @Test
        func browserToolbarShowsDevicePickerOnlyWithMultipleSimulators() async throws {
            try await withAppTestEnvironment {
                StubURLProtocol.install { request in MultiSimFixture.serve(request) }
                let model = makeModel(expecting: MultiSimFixture.fingerprint)
                await model.refresh()

                let controller = RulesWindowController(model: model, restore: false)
                controller.render()
                let toolbar = try #require(controller.window?.toolbar)
                let deviceItem = try #require(toolbar.items.first { $0.itemIdentifier.rawValue == "device" })
                let picker = try #require(deviceItem.view as? NSPopUpButton)
                let interception = try #require(toolbar.items.first { $0.itemIdentifier.rawValue == "interception" })
                #expect(picker.itemTitles == ["iPhone Alpha", "iPhone Beta"])
                #expect(picker.indexOfSelectedItem == 0)
                #expect(interception.label == "Stop all interception")

                // Switching devices updates the browser destination to the new simulator's active scenario.
                await model.selectDevice("SIM-B")
                controller.render()
                #expect(picker.indexOfSelectedItem == 1)
                #expect(controller.state.scenario == "checkout")

                // Dropping to one simulator removes the picker and restores the standard Stop label.
                StubURLProtocol.install { request in
                    MultiSimFixture.serve(request, healthBody: MultiSimFixture.onlyBHealth)
                }
                await model.refresh()
                controller.render()
                #expect(!toolbar.items.contains { $0.itemIdentifier.rawValue == "device" })
                #expect(interception.label == "Stop interception")
            }
        }

        @Test
        func engineShapedUnattributedRecentTrafficCanBeViewedWhileAttachedAndKeepsClearDeviceScoped() async throws {
            try await withAppTestEnvironment {
                StubURLProtocol.install { request in MultiSimFixture.serve(request) }
                let model = makeModel(expecting: MultiSimFixture.fingerprint)
                await model.refresh()

                // Default scoped view honors the real engine filter: SIM-A sees only SIM-A's row.
                #expect(model.selectedDevice?.udid == "SIM-A")
                #expect(model.recent.map(\.id) == ["1"])

                // Toggling unattributed traffic on fetches unscoped `/__mock__/recent` and surfaces
                // the unattributed CONNECT alongside SIM-A without leaking SIM-B's traffic.
                StubURLProtocol.install { request in MultiSimFixture.serve(request) }
                await model.setIncludeUnattributedTraffic(true)
                let recentGet = try #require(
                    StubURLProtocol.requests.first {
                        $0.url?.path == "/__mock__/recent" && $0.httpMethod == "GET"
                    })
                #expect(recentGet.value(forHTTPHeaderField: MockClient.deviceHeader) == nil)
                #expect(model.recent.map(\.id) == ["1", "u1"])

                let connectEntry = try #require(model.recent.first { $0.id == "u1" })
                #expect(connectEntry.unattributed == "not_attached_simulator")
                #expect(connectEntry.displayPath == "api.example.com")

                let cell = RecentRequestCell(connectEntry)
                #expect(fields(cell).contains { $0.stringValue == "Unattributed" })
                #expect(fields(cell).contains { $0.stringValue == "api.example.com" })

                let state = BrowserState()
                state.select(.recent)
                state.recentSelection = connectEntry.selectionKey
                let detail = RuleDetailController()
                detail.update(BrowserContent(model: model), state: state)
                #expect(
                    detail.textView.string.contains(
                        "Unattributed client (not_attached_simulator) — passed through unmodified."))

                let menuController = StatusItemController(model: model)
                let delegate = try #require(menuController.menu.delegate)
                menuController.menu.removeAllItems()
                delegate.menuWillOpen?(menuController.menu)
                let toggleItem = try #require(
                    menuController.menu.items.first { $0.title == "Include unattributed traffic" })
                #expect(toggleItem.state == .on)
                let connectRow = try #require(
                    menuController.menu.items.first { $0.title.contains("api.example.com") })
                #expect(connectRow.title.contains("unattributed"))
                #expect(connectRow.toolTip?.contains("not_attached_simulator") == true)

                // Clear while viewing unattributed traffic MUST remain scoped to SIM-A.
                StubURLProtocol.install { request in MultiSimFixture.serve(request) }
                await model.clearRecent()
                let deleteRequest = try #require(
                    StubURLProtocol.requests.first {
                        $0.url?.path == "/__mock__/recent" && $0.httpMethod == "DELETE"
                    })
                #expect(deleteRequest.value(forHTTPHeaderField: MockClient.deviceHeader) == "SIM-A")
            }
        }
    }
}
