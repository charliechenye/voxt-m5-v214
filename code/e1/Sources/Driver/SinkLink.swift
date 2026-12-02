import Foundation

/// One line of the sink's log.
struct SinkEvent {
    enum Kind: String { case start, text, clear, mark, focus }

    let kind: Kind
    let t: UInt64
    let text: String?
    let label: String?
    let key: Bool?

    init?(_ object: [String: Any]) {
        guard let name = object["event"] as? String, let kind = Kind(rawValue: name),
              let t = (object["t_mach_continuous_ns"] as? NSNumber)?.uint64Value else { return nil }
        self.kind = kind
        self.t = t
        text = object["text"] as? String
        label = object["label"] as? String
        key = object["key"] as? Bool
    }
}

/// The driver's connection to e1-sink: commands over its socket, events from its log.
final class SinkLink {
    private let fd: Int32
    private let reader: LineReader
    private let tail: LineTail
    private let strict: Bool
    private let expectedPID: Int32?
    /// Log events read but not yet consumed by a segment.
    private(set) var events: [SinkEvent] = []

    init(socketPath: String, logPath: String, strict: Bool = false, expectedPID: Int32? = nil) throws {
        var address = try unixAddress(socketPath)
        let fd = socket(AF_UNIX, SOCK_STREAM, 0)
        guard fd >= 0 else { throw E1Error("socket: \(String(cString: strerror(errno)))") }
        if strict { setSocketTimeouts(fd) }
        let connected = withUnsafePointer(to: &address) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { connect(fd, $0, socklen_t(MemoryLayout<sockaddr_un>.size)) }
        }
        guard connected == 0 else {
            close(fd)
            throw E1Error("cannot connect to e1-sink at \(socketPath): \(String(cString: strerror(errno)))")
        }
        self.fd = fd
        self.strict = strict
        self.expectedPID = expectedPID
        reader = LineReader(fd: fd, maxLineBytes: strict ? 4096 : Int.max)
        tail = try LineTail(path: logPath, strict: strict,
                            maxLineBytes: strict ? 2 * 1024 * 1024 : Int.max)
    }

    deinit { close(fd) }

    /// Sends one command and returns the reply without its "ok " prefix.
    @discardableResult
    func send(_ command: String) throws -> String {
        if strict && (command.contains("\n") || command.contains("\r") || command.utf8.count > 4096) {
            throw E1Error("invalid strict E1 Sink command")
        }
        guard writeAll(fd: fd, command + "\n") else { throw E1Error("e1-sink closed the connection") }
        guard let reply = reader.next() else { throw E1Error("e1-sink closed the connection") }
        if reply == "ok" { return "" }
        guard reply.hasPrefix("ok ") else { throw E1Error("e1-sink: \(reply) (command: \(command))") }
        let body = String(reply.dropFirst(3))
        if strict && command == "ping", let expectedPID,
           body != String(expectedPID) {
            throw E1Error("E1 Sink handshake PID did not match the child started for this session")
        }
        return body
    }

    /// Reads every event the sink has logged since the last call.
    func poll() throws {
        events.append(contentsOf: tail.readNew().compactMap(SinkEvent.init))
        if tail.overflowed { throw E1Error("E1 Sink event line exceeded the strict 2 MiB limit") }
    }

    /// Drops the consumed events: those at or before `index`.
    func consume(through index: Int) {
        events.removeFirst(min(index + 1, events.count))
    }

    func consume(upToTime t: UInt64) {
        events.removeAll { $0.t <= t }
    }
}
