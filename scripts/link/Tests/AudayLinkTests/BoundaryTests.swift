import XCTest
import Network
@testable import AudayLink

final class BoundaryTests: XCTestCase {
    func testDiscoveryPermissionTimeoutAndHandshakeAreSeparate() {
        XCTAssertEqual(networkFailure(.dns(-65570), discovering: true), "local_network_permission_denied")
        XCTAssertEqual(networkFailure(.dns(-65537), discovering: true), "local_network_discovery_failed")
        XCTAssertEqual(networkFailure(.posix(.ETIMEDOUT)), "phone_connection_timed_out")
        XCTAssertEqual(networkFailure(.posix(.ECONNREFUSED)), "phone_unreachable")
        XCTAssertEqual(networkFailure(.tls(-9800)), "phone_authentication_failed")
        XCTAssertEqual(networkFailure(.posix(.ECONNRESET)), "authentication_or_connection_failed")
    }

    func testPasswordRoundTripAndWeakRejection() throws {
        let one = try CommunicationPassword.generate(), two = try CommunicationPassword.generate()
        XCTAssertEqual(one.count, 16); XCTAssertEqual(CommunicationPassword.alphabet.count, 32)
        XCTAssertNotEqual(one, two); XCTAssertEqual(try CommunicationPassword.key(one).count, 32)
        XCTAssertEqual(try CommunicationPassword.key(one), try CommunicationPassword.key(CommunicationPassword.formatted(one).lowercased()))
        XCTAssertThrowsError(try CommunicationPassword.key("password123"))
        XCTAssertThrowsError(try CommunicationPassword.key(String(repeating: "A", count: 16)))
    }
}
