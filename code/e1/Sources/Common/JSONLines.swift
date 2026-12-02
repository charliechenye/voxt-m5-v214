import Foundation

struct E1Error: Error, CustomStringConvertible {
    let description: String
    init(_ description: String) { self.description = description }
}

enum JSONLine {
    static func encode(_ object: [String: Any]) -> Data {
        // Every value written is a string, number, bool, NSNull, array or dictionary.
        var data = try! JSONSerialization.data(withJSONObject: object, options: [.sortedKeys, .withoutEscapingSlashes])
        data.append(0x0A)
        return data
    }

    static func decode(_ line: Data) -> [String: Any]? {
        (try? JSONSerialization.jsonObject(with: line)) as? [String: Any]
    }

    /// The JSON string literal for `text` (used in single-line socket replies).
    static func quote(_ text: String) -> String {
        let data = try! JSONSerialization.data(withJSONObject: [text], options: [.withoutEscapingSlashes])
        let array = String(decoding: data, as: UTF8.self)
        return String(array.dropFirst().dropLast())
    }
}

/// Appends one JSON object per line. Each line goes out in a single write(2) on an
/// O_APPEND descriptor, so a concurrent reader sees lines in order and at most one
/// incomplete trailing line.
final class LineAppender {
    private let fd: Int32
    private let lock = NSLock()

    init(path: String, strict: Bool = false) throws {
        if strict {
            var info = stat()
            if lstat(path, &info) == 0 && (info.st_mode & S_IFMT) != S_IFREG {
                throw E1Error("strict log path is not a regular file: \(path)")
            }
        }
        let flags = O_WRONLY | O_CREAT | O_APPEND | (strict ? O_NOFOLLOW : 0)
        fd = open(path, flags, strict ? 0o600 : 0o644)
        guard fd >= 0 else { throw E1Error("cannot open \(path): \(String(cString: strerror(errno)))") }
        if strict {
            var info = stat()
            guard fstat(fd, &info) == 0, (info.st_mode & S_IFMT) == S_IFREG else {
                close(fd)
                throw E1Error("strict log path is not a regular file: \(path)")
            }
            _ = fchmod(fd, 0o600)
        }
    }

    deinit { close(fd) }

    func append(_ object: [String: Any]) {
        let data = JSONLine.encode(object)
        lock.lock()
        defer { lock.unlock() }
        data.withUnsafeBytes { buffer in
            var offset = 0
            while offset < buffer.count {
                let n = write(fd, buffer.baseAddress! + offset, buffer.count - offset)
                if n < 0 {
                    if errno == EINTR { continue }
                    fatalError("write failed: \(String(cString: strerror(errno)))")
                }
                offset += n
            }
        }
    }
}

/// Reads the JSON lines appended to a file since the last call, keeping an
/// incomplete trailing line for the next call.
final class LineTail {
    private let handle: FileHandle
    private var pending = Data()
    private let maxLineBytes: Int
    private(set) var overflowed = false

    /// Strict sessions inspect the complete startup baseline; legacy runs tail
    /// from EOF so historical log events remain ignored.
    init(path: String, strict: Bool = false, maxLineBytes: Int = Int.max) throws {
        if strict {
            var info = stat()
            guard lstat(path, &info) == 0, (info.st_mode & S_IFMT) == S_IFREG else {
                throw E1Error("strict event log is not a regular file: \(path)")
            }
        }
        let fd = open(path, O_RDONLY | (strict ? O_NOFOLLOW : 0))
        guard fd >= 0 else { throw E1Error("cannot read \(path): \(String(cString: strerror(errno)))") }
        let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        self.handle = handle
        self.maxLineBytes = maxLineBytes
        if strict { handle.seek(toFileOffset: 0) } else { handle.seekToEndOfFile() }
    }

    func readNew() -> [[String: Any]] {
        var objects: [[String: Any]] = []
        while true {
            let chunk = handle.readData(ofLength: 64 * 1024)
            if chunk.isEmpty { break }
            pending.append(chunk)
            while let newline = pending.firstIndex(of: 0x0A) {
                let line = pending[pending.startIndex..<newline]
                pending.removeSubrange(pending.startIndex...newline)
                if line.count > maxLineBytes {
                    overflowed = true
                } else if let object = JSONLine.decode(Data(line)) {
                    objects.append(object)
                }
            }
            if pending.count > maxLineBytes {
                overflowed = true
                pending.removeAll(keepingCapacity: false)
                break
            }
        }
        return objects
    }
}

func readJSONLines(path: String) throws -> [[String: Any]] {
    let text = try String(contentsOfFile: path, encoding: .utf8)
    var rows: [[String: Any]] = []
    for (index, line) in text.split(separator: "\n", omittingEmptySubsequences: false).enumerated() {
        let trimmed = line.trimmingCharacters(in: .whitespaces)
        if trimmed.isEmpty { continue }
        guard let row = JSONLine.decode(Data(trimmed.utf8)) else {
            throw E1Error("\(path):\(index + 1): not a JSON object")
        }
        rows.append(row)
    }
    return rows
}
