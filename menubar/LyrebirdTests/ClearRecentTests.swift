import Foundation
import Testing

@testable import Lyrebird

extension AppTests {
    @MainActor
    struct ClearRecentTests {
        @Test
        func scenarioReadRejectsAnErrorEvenWhenTheBodyLooksLikeAList() async throws {
            try await withAppTestEnvironment {
                StubURLProtocol.install { request in
                    let (_, body) = Stub.read(request)
                    return (Stub.response(request, 500), body)
                }
                let client = Stub.makeClient()
                guard case .unavailable(let reason) = await client.scenarios() else {
                    Issue.record("an HTTP 500 with a list-shaped body read as a scenario list")
                    return
                }
                #expect(reason.contains("500"), Comment(rawValue: reason))
            }
        }

        @Test
        func clearUsesScopedDeleteAndRefreshesTraffic() async throws {
            try await withAppTestEnvironment {
                // The refresh after a clear reads the traffic only from a proxy that says it is ours,
                // so the health it sees carries this profile's fingerprint.
                StubURLProtocol.install { request in
                    request.url?.path == "/__mock__/health"
                        ? (
                            Stub.response(request, 200),
                            Data(
                                #"{"activeScenario":"baseline","proxyUp":true,"intercepting":true,"#
                                    .appending(#""profileFingerprint":"abc123"}"#).utf8)
                        )
                        : Stub.read(request)
                }
                let model = makeModel(expecting: "abc123")
                await model.clearRecent()
                let request = StubURLProtocol.requests.first
                #expect(request?.httpMethod == "DELETE")
                #expect(request?.url?.path == "/__mock__/recent")
                #expect(request?.value(forHTTPHeaderField: MockClient.profileHeader) == "abc123")
                #expect(model.lastError == nil)
                #expect(!model.busy)
                #expect(
                    StubURLProtocol.requests.contains {
                        $0.httpMethod == "GET" && $0.url?.path == "/__mock__/recent"
                    })
            }
        }

        @Test
        func refusedClearShowsError() async throws {
            try await withAppTestEnvironment {
                StubURLProtocol.install { request in
                    if request.httpMethod == "DELETE" {
                        return (Stub.response(request, 409), Data(#"{"error":"profile_mismatch"}"#.utf8))
                    }
                    return Stub.read(request)
                }
                let model = makeModel(expecting: "abc123")
                await model.clearRecent()
                #expect(model.lastError?.contains("clear recent traffic") == true)
                #expect(model.lastError?.contains("profile_mismatch") == true)
                #expect(!model.busy)
            }
        }

        @Test
        func clearWithoutProfileDoesNotSendRequest() async throws {
            try await withAppTestEnvironment {
                let model = AppModel(
                    client: Stub.makeClient(), autoStart: false)
                await model.clearRecent()
                #expect(model.lastError != nil)
                #expect(StubURLProtocol.requests.isEmpty)
            }
        }
    }
}
