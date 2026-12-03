import AppKit
import Testing

@testable import Lyrebird

/// These suites share preferences and URL protocol handlers.
@Suite(.serialized)
struct AppTests {}

@MainActor
func withAppTestEnvironment(_ body: @MainActor () async throws -> Void) async throws {
    try TestDefaults.install()
    StubURLProtocol.reset()
    defer {
        StubURLProtocol.reset()
        TestDefaults.restore()
    }
    try await body()
}

/// Models start without polling or shell discovery; tests supply the fingerprint they mean.
@MainActor
func makeModel(
    expecting fingerprint: String?,
    resolvedProfilePath: String? = nil,
    discover: (@Sendable () async throws -> String)? = nil,
    listBootedSimulators: (@Sendable () async -> [BootedSimulator])? = nil
) -> AppModel {
    AppModel(
        client: Stub.makeClient(), autoStart: false, expectedFingerprint: fingerprint,
        resolvedProfilePath: resolvedProfilePath, discover: discover,
        listBootedSimulators: listBootedSimulators ?? { [] })
}
