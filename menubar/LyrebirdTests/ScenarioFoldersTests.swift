import AppKit
import Foundation
import Testing

@testable import Lyrebird

/// Scenarios may live one folder down, and the folder is part of the name. The menu bar lists root
/// scenarios directly, exposes each folder as a submenu so every scenario is reachable without a
/// separate window, offers "Open Scenarios Folder…", and reloads scenarios from disk.
extension AppTests {
    @MainActor
    struct ScenarioFoldersTests {
        private func summary(_ name: String, overrides: Int = 0, verified: Bool = false) -> ScenarioSummary {
            ScenarioSummary(name: name, overrideCount: overrides, verified: verified, notes: nil)
        }

        private func list(active: String?, _ names: [String]) -> ScenarioList {
            ScenarioList(active: active, scenarios: names.map { summary($0) })
        }

        // MARK: - Splitting a name

        @Test
        func aNameWithNoFolderIsAtTheRootAndKeepsItsWholeName() {
            let scenario = summary("orders-outage")
            #expect(scenario.group.isEmpty)
            #expect(scenario.leaf == "orders-outage")
        }

        @Test
        func exactlyOneFolderIsStrippedFromALeaf() {
            let scenario = summary("checkout/orders-outage")
            #expect(scenario.group == "checkout")
            #expect(scenario.leaf == "orders-outage")
        }

        @Test
        func aPayloadWithoutAGroupFieldStillFolders() throws {
            let payload =
                #"{"active":"checkout/x","scenarios":[{"name":"checkout/x","overrideCount":1,"verified":false}]}"#
            let decoded = try JSONDecoder().decode(ScenarioList.self, from: Data(payload.utf8))

            #expect(decoded.scenarios.first?.group == "checkout")
        }

        @Test
        func foldersPutsRootScenariosFirstAndSortsTheFolders() {
            let subject = list(active: "default", ["default", "checkout/a", "archive/b", "scratch", "checkout/c"])

            let folders = subject.folders()

            #expect(folders.root.map(\.name) == ["default", "scratch"])
            #expect(folders.groups.map(\.name) == ["archive", "checkout"], "folders are sorted by name")
            #expect(folders.groups.last?.scenarios.map(\.name) == ["checkout/a", "checkout/c"])
        }

        // MARK: - Menu folder submenus and inline active caption

        @Test
        func menuListsRootScenariosAndFolderSubmenusWithActiveState() throws {
            let scenarios = list(active: "checkout/a", ["default", "checkout/a", "checkout/c", "archive/b"])
            let controller = StatusItemController(
                content: .init(
                    status: .intercepting, statusLine: "Intercepting", stopsRatherThanStarts: true, busy: false,
                    simBundleId: nil, lastError: nil, scenarios: scenarios, scenariosPlaceholder: "",
                    recent: [], recentPlaceholder: "no traffic yet", canReloadScenarios: true))

            let titles = controller.menu.items.map(\.title)
            #expect(titles.contains("Open Scenarios Folder…"))
            #expect(titles.contains("Reload Scenarios from Disk"))
            #expect(titles.contains("default  (0)"))

            let checkoutItem = try #require(controller.menu.items.first { $0.title == "checkout/" })
            #expect(checkoutItem.state == .mixed)
            let checkoutSub = try #require(checkoutItem.submenu)
            #expect(checkoutSub.items.map(\.title) == ["a  (0)", "c  (0)"])
            #expect(checkoutSub.items[0].state == .on)
            #expect(checkoutSub.items[1].state == .off)

            let archiveItem = try #require(controller.menu.items.first { $0.title == "archive/" })
            #expect(archiveItem.state == .off)
        }

        @Test
        func menuDisplaysInlineActiveScenarioCaptionAlongsideProfileScenarios() {
            let scenarios = list(active: "inline:quick-test", ["default", "orders-outage"])
            let controller = StatusItemController(
                content: .init(
                    status: .intercepting, statusLine: "Intercepting", stopsRatherThanStarts: true, busy: false,
                    simBundleId: nil, lastError: nil, scenarios: scenarios, scenariosPlaceholder: "",
                    recent: [], recentPlaceholder: "no traffic yet"))

            #expect(controller.menu.items.contains { $0.title == "Active: inline:quick-test" })
        }

        // MARK: - Open Scenarios Folder

        @Test
        func openScenariosFolderOpensScenariosDirFallsBackToProfileAndReportsMissing() async throws {
            try await withAppTestEnvironment {
                let temp = FileManager.default.temporaryDirectory
                    .appendingPathComponent("lyrebird-folder-test-\(UUID().uuidString)", isDirectory: true)
                let scenariosDir = temp.appendingPathComponent("scenarios", isDirectory: true)
                try FileManager.default.createDirectory(at: scenariosDir, withIntermediateDirectories: true)
                defer { try? FileManager.default.removeItem(at: temp) }

                let model = makeModel(expecting: "a1b2c3", resolvedProfilePath: temp.path)
                var opened: [URL] = []
                model.openScenariosFolder(opener: { url in
                    opened.append(url)
                    return true
                })
                #expect(opened == [scenariosDir])
                #expect(model.lastError == nil)

                // Removing `scenarios/` falls back to opening the profile directory itself.
                try FileManager.default.removeItem(at: scenariosDir)
                model.openScenariosFolder(opener: { url in
                    opened.append(url)
                    return true
                })
                #expect(opened.last == temp)
                #expect(model.lastError == nil)

                // Missing profile reports a clear error rather than failing silently.
                try FileManager.default.removeItem(at: temp)
                model.openScenariosFolder(opener: { _ in
                    Issue.record("must not call opener when neither scenarios/ nor profile exists")
                    return true
                })
                #expect(model.lastError?.contains("Scenarios folder not found") == true)
            }
        }

        @Test
        func openScenariosFolderHandlesWhitespaceSymlinkNonDirectoryAndOpenerFailure() async throws {
            try await withAppTestEnvironment {
                let temp = FileManager.default.temporaryDirectory
                    .appendingPathComponent("lyrebird-folder-edge-\(UUID().uuidString)", isDirectory: true)
                let realScenarios = temp.appendingPathComponent("real-scenarios", isDirectory: true)
                let linkedProfile = temp.appendingPathComponent("linked-profile", isDirectory: true)
                try FileManager.default.createDirectory(at: realScenarios, withIntermediateDirectories: true)
                try FileManager.default.createDirectory(at: linkedProfile, withIntermediateDirectories: true)
                let symlink = linkedProfile.appendingPathComponent("scenarios")
                try FileManager.default.createSymbolicLink(at: symlink, withDestinationURL: realScenarios)
                defer { try? FileManager.default.removeItem(at: temp) }

                // Trailing whitespace and symlinked `scenarios/` still resolve and open cleanly.
                let model = makeModel(expecting: "a1b2c3", resolvedProfilePath: "  \(linkedProfile.path)  \n")
                var opened: URL?
                model.openScenariosFolder(opener: { url in
                    opened = url
                    return true
                })
                #expect(opened?.path == symlink.path)
                #expect(model.lastError == nil)

                // Opener failure sets a clear error rather than swallowing it.
                model.openScenariosFolder(opener: { _ in false })
                #expect(model.lastError?.contains("Could not open scenarios folder") == true)

                // A regular file where `scenarios/` belongs falls back to the profile directory.
                try FileManager.default.removeItem(at: symlink)
                try Data("not a dir".utf8).write(to: symlink)
                var fallback: URL?
                model.openScenariosFolder(opener: { url in
                    fallback = url
                    return true
                })
                #expect(fallback?.path == linkedProfile.path)
            }
        }

        @Test
        func malformedRecentAndScenarioPayloadsReportUnavailableWithFieldDetail() async throws {
            try await withAppTestEnvironment {
                StubURLProtocol.install { request in
                    if request.url?.path == "/__mock__/scenarios" {
                        return (
                            Stub.response(request, 200), Data(#"{"active":"default","scenarios":[{"name":"x"}]}"#.utf8)
                        )
                    }
                    return (Stub.response(request, 200), Data(#"[{"method":"GET"}]"#.utf8))
                }
                let client = Stub.makeClient(profile: "a1b2c3")
                guard case .unavailable(let scenReason) = await client.scenarios() else {
                    Issue.record("malformed scenarios payload decoded as ok")
                    return
                }
                #expect(scenReason.contains("overrideCount"))

                guard case .unavailable(let recentReason) = await client.recent() else {
                    Issue.record("malformed recent payload decoded as ok")
                    return
                }
                #expect(recentReason.contains("path"))
            }
        }

        // MARK: - Reload

        @Test
        func reloadPostsToTheReloadRouteWithAJsonBody() async throws {
            try await withAppTestEnvironment {
                StubURLProtocol.install { request in
                    guard request.httpMethod == "POST" else { return Stub.read(request) }
                    return (Stub.response(request, 200), Data(#"{"active":"default","reloaded":2}"#.utf8))
                }

                try await Stub.makeClient().reloadScenarios()

                let request = try #require(StubURLProtocol.requests.first)
                #expect(request.httpMethod == "POST")
                #expect(request.url?.path == "/__mock__/scenarios/reload")
                #expect(request.value(forHTTPHeaderField: "Content-Type") == "application/json")
            }
        }

        @Test
        func aRefusedReloadCarriesTheEnginesDetailReleasesBusyAndStillRefreshes() async throws {
            try await withAppTestEnvironment {
                StubURLProtocol.install { request in
                    guard request.httpMethod == "POST" else { return Stub.read(request) }
                    return (
                        Stub.response(request, 409),
                        Data(
                            #"{"error":"reload_refused","detail":"skipped broken.json: Expecting value"}"#.utf8)
                    )
                }
                let model = makeModel(expecting: "a1b2c3")

                await model.reloadScenarios()

                let lastError = model.lastError ?? ""
                #expect(lastError.contains("broken.json"), "\(lastError)")
                #expect(model.busy == false, "a refusal must not leave every other action disabled")
                #expect(
                    StubURLProtocol.requests.contains { $0.httpMethod == "GET" },
                    "the reload is followed by a refresh")
            }
        }

        @Test
        func aReloadThisAppCannotScopeToAProfileSendsNothing() async throws {
            try await withAppTestEnvironment {
                StubURLProtocol.install { request in Stub.read(request) }
                let model = makeModel(expecting: nil)

                await model.reloadScenarios()

                #expect(model.lastError?.isEmpty == false)
                #expect(
                    !StubURLProtocol.requests.contains { $0.httpMethod == "POST" },
                    "an unscoped write must not reach the network at all")
            }
        }
    }
}
