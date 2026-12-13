import AudayLink
import Darwin
import Foundation
import Network
import Security

/// One authenticated batch. Stream bytes are opaque to the bridge: the parent
/// owns framing, offsets, the destination files and all integrity checks.
final class AudioStream {
    private let connection: NWConnection
    private let timeout: TimeInterval
    private let timer = DispatchSource.makeTimerSource(queue: .main)
    private var sent = false
    private var hasOutput = false

    private init(input: [String: Any]) throws {
        let value = input["timeout"] ?? 10
        guard let interval = value as? NSNumber, CFGetTypeID(interval) != CFBooleanGetTypeID(),
              interval.doubleValue.isFinite, interval.doubleValue > 0, interval.doubleValue <= 300 else {
            throw LinkError.message("invalid_timeout")
        }
        timeout = interval.doubleValue
        let target = try endpoint(input)
        let password = try input["password"] as? String ?? readSecret(input["profile"] as? String ?? "default")
        connection = NWConnection(to: target, using: try linkParameters(
            password: password, peerToPeer: input["peerToPeer"] as? Bool ?? false))
    }

    static func run() -> Never {
        do {
            let input = try object(readLine())
            guard let request = input["request"] as? [String: Any],
                  request["op"] as? String == "audioStream" else {
                throw LinkError.message("invalid_request")
            }
            let stream = try AudioStream(input: input)
            stream.start(request)
            dispatchMain()
        } catch let error as LinkError {
            fail(error.description)
        } catch {
            fail("invalid_stdin")
        }
    }

    private static func fail(_ code: String) -> Never {
        if let body = try? JSONSerialization.data(withJSONObject: ["ok": false, "error": code]) {
            var length = UInt32(body.count).bigEndian
            var frame = withUnsafeBytes(of: &length) { Data($0) }
            frame.append(body)
            try? FileHandle.standardOutput.write(contentsOf: frame)
        }
        exit(1)
    }

    private func stop(_ code: String) -> Never {
        connection.cancel()
        // Never splice an error frame into a partial asset.
        if hasOutput { exit(1) }
        Self.fail(code)
    }

    private func start(_ request: [String: Any]) {
        // All state is confined to the serial dispatch queue of this process.
        timer.setEventHandler { self.stop("phone_connection_timed_out") }
        timer.schedule(deadline: .now() + timeout)
        timer.activate()
        connection.stateUpdateHandler = { state in
            switch state {
            case .ready:
                guard !self.sent else { return }
                guard let tls = self.connection.metadata(definition: NWProtocolTLS.definition) as? NWProtocolTLS.Metadata,
                      sec_protocol_metadata_get_negotiated_tls_protocol_version(tls.securityProtocolMetadata).rawValue == 0x0303,
                      sec_protocol_metadata_get_negotiated_tls_ciphersuite(tls.securityProtocolMetadata).rawValue == 0xccac else {
                    self.stop("unexpected_tls_parameters")
                }
                self.sent = true
                FrameConnection(self.connection).send(request) { error in
                    guard error == nil else { self.stop("connection_closed") }
                    self.receive()
                }
            case .waiting(let error):
                if self.connection.currentPath?.unsatisfiedReason == .localNetworkDenied {
                    self.stop("local_network_permission_denied")
                }
                let code = networkFailure(error)
                if self.sent || ["phone_unreachable", "phone_authentication_failed", "local_network_permission_denied"].contains(code) {
                    self.stop(code)
                }
            case .failed(let error): self.stop(networkFailure(error))
            case .cancelled: self.stop("connection_closed")
            default: break
            }
        }
        connection.start(queue: .main)
    }

    private func receive() {
        // No connection-wide deadline: a batch can legitimately last minutes.
        // Only request the next chunk once stdout has consumed the current one.
        timer.schedule(deadline: .now() + timeout)
        connection.receive(minimumIncompleteLength: 1, maximumLength: 256 * 1024) { data, _, complete, error in
            if let data, !data.isEmpty {
                self.hasOutput = true
                do { try FileHandle.standardOutput.write(contentsOf: data) }
                catch { self.stop("connection_closed") }
            }
            if let error { self.stop(networkFailure(error)) }
            if complete {
                guard self.hasOutput else { self.stop("connection_closed") }
                self.connection.cancel()
                exit(0)
            }
            guard data?.isEmpty == false else { self.stop("connection_closed") }
            self.receive()
        }
    }
}
