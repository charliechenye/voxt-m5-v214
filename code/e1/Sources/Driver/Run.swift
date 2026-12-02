import CoreGraphics
import CoreAudio
import Darwin
import Foundation

/// Silence played before and after each wav.
let preSilenceSeconds = 1.5
let postSilenceSeconds = 0.5
/// A row whose last change falls within this many seconds before observation ended was
/// still being written when observation ended, and is marked "timeout". Character-by-
/// character writers change the field every few tens of milliseconds, so a 2 s gap
/// separates a finished write from one in progress.
let stillWritingSeconds = 2.0

enum Trigger {
    /// Key down before the audio, key up after it.
    case hold
    /// `presses` taps to start and `presses` taps to stop.
    case toggle(presses: Int, holdMs: Int, gapMs: Int)

    var name: String {
        switch self {
        case .hold: return "hold"
        case let .toggle(presses, holdMs, gapMs): return "toggle(presses=\(presses),hold_ms=\(holdMs),gap_ms=\(gapMs))"
        }
    }
}

struct RunOptions {
    var manifestPath: String
    var outPath: String
    var sinkSocket: String
    var sinkLog: String
    var playbackDeviceName: String
    var expectedInputDeviceName: String
    var hotkey: Hotkey
    var trigger: Trigger
    var deadlineBaseSeconds: Double
    /// Observation ends this many seconds after the last text change once the field
    /// holds text and the stop key is this long past; 0 observes to the deadline.
    var settleSeconds: Double
    var dryRun: Bool
    var writeAudioDir: String?
    var memApp: String?
    var memOut: String?
    var memHz: Double
    var strict: Bool
    var sinkPID: Int
    var sessionID: String
    var runID: String
    var attempt: Int
    var warmupCount: Int
    var workspaceRoot: String
}

struct Segment {
    let id: String
    let wav: URL
    let lang: String
    let phase: String
    let sourceRecordID: String
    let reference: String
}

func strictPath(_ path: String, workspaceRoot: String, expectFile: Bool = true) throws -> URL {
    let root = URL(fileURLWithPath: workspaceRoot).standardizedFileURL
    let target = URL(fileURLWithPath: path).standardizedFileURL
    guard target.path.hasPrefix(root.path + "/") else {
        throw E1Error("strict path leaves the selected work directory")
    }
    var current = root
    let components = target.path.dropFirst(root.path.count + 1).split(separator: "/")
    for (index, component) in components.enumerated() {
        current.appendPathComponent(String(component))
        var info = stat()
        let final = index == components.count - 1
        let result = lstat(current.path, &info)
        if result != 0 && final && !expectFile && errno == ENOENT { return target }
        guard result == 0, (info.st_mode & S_IFMT) != S_IFLNK else {
            throw E1Error("strict path is missing or contains a symlink")
        }
        if final && expectFile && (info.st_mode & S_IFMT) != S_IFREG {
            throw E1Error("strict path is not a regular file")
        }
        if !final && (info.st_mode & S_IFMT) != S_IFDIR {
            throw E1Error("strict path has a non-directory component")
        }
    }
    return target
}

func loadManifest(_ path: String, strict: Bool = false, workspaceRoot: String = "") throws -> [Segment] {
    if strict { _ = try strictPath(path, workspaceRoot: workspaceRoot) }
    let base = URL(fileURLWithPath: path).deletingLastPathComponent()
    var seen: Set<String> = []
    return try readJSONLines(path: path).enumerated().map { index, row in
        guard let id = row["id"] as? String, let wav = row["wav"] as? String, let lang = row["lang"] as? String else {
            throw E1Error("\(path):\(index + 1): needs string fields id, wav and lang")
        }
        if strict {
            let phase = row["phase"] as? String ?? ""
            let sourceRecordID = row["source_record_id"] as? String ?? ""
            guard id.range(of: #"^[A-Za-z0-9_.:-]{1,128}$"#, options: .regularExpression) != nil,
                  !wav.hasPrefix("/"), !wav.contains("\\"), !wav.contains("%"),
                  ["warmup", "scored"].contains(phase),
                  sourceRecordID.range(of: #"^[A-Za-z0-9_.:-]{1,256}$"#, options: .regularExpression) != nil,
                  row["reference"] as? String != nil, ["en", "zh"].contains(lang) else {
                throw E1Error("strict manifest row has unsafe or missing fields")
            }
        }
        guard seen.insert(id).inserted else { throw E1Error("\(path): duplicate id \(id)") }
        let url = wav.hasPrefix("/") ? URL(fileURLWithPath: wav) : base.appendingPathComponent(wav)
        if strict {
            let safeURL = try strictPath(url.standardizedFileURL.path, workspaceRoot: workspaceRoot)
            let rootPath = URL(fileURLWithPath: workspaceRoot).standardizedFileURL.path
            let relative = safeURL.path.dropFirst(rootPath.count + 1).split(separator: "/")
            guard relative.count >= 4,
                  (0..<(relative.count - 2)).contains(where: {
                      relative[$0] == "audio" && relative[$0 + 1] == "data" && relative[$0 + 2] == "audio"
                  }),
                  safeURL.pathExtension.lowercased() == "wav", safeURL.deletingPathExtension().lastPathComponent == id,
                  let bytes = (try? FileManager.default.attributesOfItem(atPath: safeURL.path)[.size]) as? NSNumber,
                  bytes.intValue >= 44, bytes.intValue <= 128 * 1024 * 1024 else {
                throw E1Error("strict manifest WAV must be a bounded file in the fixed audio cache")
            }
            return Segment(id: id, wav: safeURL, lang: lang, phase: row["phase"] as! String,
                           sourceRecordID: row["source_record_id"] as! String, reference: row["reference"] as! String)
        }
        guard FileManager.default.fileExists(atPath: url.path) else { throw E1Error("\(path): \(id): no file \(url.path)") }
        return Segment(id: id, wav: url, lang: lang, phase: "scored", sourceRecordID: "", reference: "")
    }
}

struct RunAbort: Error {
    let status: Int32
    let reason: String
    let kind: String
    let focusLost: Bool
    let routeLost: Bool
}

/// Strict attempts use an exclusive results file for one language session.
final class StrictResultWriter {
    private let fd: Int32

    init(path: String) throws {
        fd = open(path, O_CREAT | O_EXCL | O_APPEND | O_WRONLY | O_NOFOLLOW, 0o600)
        guard fd >= 0 else { throw E1Error("cannot create strict results file: \(String(cString: strerror(errno)))") }
        var info = stat()
        guard fstat(fd, &info) == 0, (info.st_mode & S_IFMT) == S_IFREG,
              fchmod(fd, 0o600) == 0 else {
            close(fd)
            throw E1Error("strict results path is not a private regular file")
        }
    }

    deinit { close(fd) }

    func append(_ row: [String: Any]) throws {
        let data = JSONLine.encode(row)
        try data.withUnsafeBytes { raw in
            var offset = 0
            while offset < raw.count {
                let written = write(fd, raw.baseAddress! + offset, raw.count - offset)
                if written < 0 && errno == EINTR { continue }
                guard written > 0 else { throw E1Error("cannot append strict result row") }
                offset += written
            }
        }
    }
}

final class Runner {
    private let options: RunOptions
    private let runID: String
    private var sink: SinkLink!
    private var player: AudioPlayer?
    private var poster: HotkeyPoster?
#if !TYPELESS_ONLY
    private var sampler: MemorySampler?
#endif
    private var out: LineAppender!
    private var meta: LineAppender!
    private var strictOut: StrictResultWriter?
    private var previousID: String?
    private var dictationOpen = false
    private var selectedPlaybackDeviceID: AudioDeviceID?
    private var expectedInputDeviceID: AudioDeviceID?
    private var lastAbortStatus: Int32 = 0

    init(options: RunOptions) {
        self.options = options
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.timeZone = TimeZone(identifier: "UTC")
        formatter.dateFormat = "yyyyMMdd'T'HHmmss'Z'"
        runID = options.strict ? options.runID : formatter.string(from: Date())
    }

    /// Strict mode processes one private session only; legacy mode retains its old resume semantics.
    func run() throws -> Int32 {
        let segments = try loadManifest(options.manifestPath, strict: options.strict,
                                        workspaceRoot: options.workspaceRoot)
        if options.strict {
            guard options.attempt > 0, options.warmupCount == 0 || options.warmupCount == 3,
                  options.warmupCount <= segments.count,
                  options.runID.range(of: #"^[A-Za-z0-9_.:-]{1,128}$"#, options: .regularExpression) != nil,
                  UUID(uuidString: options.sessionID) != nil,
                  options.settleSeconds == 3 || options.settleSeconds == 15,
                  options.deadlineBaseSeconds == 15 || options.deadlineBaseSeconds == 60 else {
                throw E1Error("strict session protocol fields are invalid")
            }
            for (index, segment) in segments.enumerated() {
                let shouldWarm = index < options.warmupCount
                guard segment.phase == (shouldWarm ? "warmup" : "scored") else {
                    throw E1Error("strict manifest must put the configured warm-ups first")
                }
            }
        }
        let finished = options.strict ? Set<String>() : try finishedIDs()
        let todo = segments.filter { !finished.contains($0.id) }

        if options.strict {
            _ = try strictPath(options.sinkLog, workspaceRoot: options.workspaceRoot)
            let socket = URL(fileURLWithPath: options.sinkSocket).standardizedFileURL
            let parent = socket.deletingLastPathComponent()
            guard parent.path.hasPrefix("/tmp/e1-"), socket.lastPathComponent == "s" else {
                throw E1Error("strict E1 Sink socket must be inside this runner's private /tmp/e1-* directory")
            }
            var parentInfo = stat(), socketInfo = stat()
            guard lstat(parent.path, &parentInfo) == 0, (parentInfo.st_mode & S_IFMT) == S_IFDIR,
                  parentInfo.st_uid == getuid(), (parentInfo.st_mode & 0o077) == 0,
                  lstat(socket.path, &socketInfo) == 0, (socketInfo.st_mode & S_IFMT) == S_IFSOCK,
                  socketInfo.st_uid == getuid(), (socketInfo.st_mode & 0o077) == 0 else {
                throw E1Error("strict E1 Sink socket or its private directory has unsafe permissions")
            }
        }

        sink = try SinkLink(socketPath: options.sinkSocket, logPath: options.sinkLog,
                            strict: options.strict, expectedPID: options.strict ? Int32(options.sinkPID) : nil)
        try sink.send("ping")
        if options.strict {
            if !(try sink.send("status")).hasSuffix("key=1") {
                _ = try sink.send("focus")
            }
            let focusDeadline = MachClock.now() + MachClock.seconds(2)
            var focused = false
            while MachClock.now() <= focusDeadline {
                if try sink.send("status").hasSuffix("key=1") {
                    focused = true
                    break
                }
                usleep(50_000)
            }
            guard focused else {
                throw E1Error("the new E1 Sink window did not receive initial focus")
            }
            try sink.poll()
            if sink.events.contains(where: { $0.kind == .text }) {
                throw E1Error("E1 Sink contained startup text before this session; refusing to clear unowned output")
            }
            sink.consume(through: sink.events.count - 1)
        }

        var device: AudioDevice?
        if options.writeAudioDir == nil {
            let found: AudioDevice
            if options.strict {
                let configured = try AudioDevices.requireConfiguration(
                    playbackName: options.playbackDeviceName,
                    expectedInputName: options.expectedInputDeviceName)
                found = configured.playback
                expectedInputDeviceID = configured.expectedInput.id
            } else {
                found = try AudioDevices.output(named: options.playbackDeviceName)
            }
            if options.dryRun && !found.name.hasPrefix("BlackHole") {
                throw E1Error("--dry-run plays only to a BlackHole device; use --write-audio-dir to write the audio to files")
            }
            player = try AudioPlayer(device: found)
            device = found
            selectedPlaybackDeviceID = found.id
        }
        if !options.dryRun {
            guard CGPreflightPostEventAccess() else {
                throw E1Error("this process may not post keyboard events: allow the app that runs e1-driver under "
                              + "System Settings > Privacy & Security > Accessibility")
            }
            let poster = try HotkeyPoster(hotkey: options.hotkey)
            installInterruptHandler(poster, player: player, strict: options.strict)
            self.poster = poster
        }
#if !TYPELESS_ONLY
        if !options.strict, let app = options.memApp, let memOut = options.memOut {
            sampler = try MemorySampler(appName: app, hz: options.memHz, outPath: memOut)
        }
#endif

        if options.strict {
            _ = try strictPath(options.outPath, workspaceRoot: options.workspaceRoot, expectFile: false)
            strictOut = try StrictResultWriter(path: options.outPath)
        } else {
            out = try LineAppender(path: options.outPath)
            meta = try LineAppender(path: options.outPath + ".meta.jsonl")
            meta.append(runMetadata(device: device, total: segments.count, todo: todo.count))
        }

#if !TYPELESS_ONLY
        if let sampler {
            sampler.start()
            try sampler.requireTarget()
        }
#endif
        var status: Int32 = 0
        var done = 0
        for (index, segment) in todo.enumerated() {
            let row = runSegment(segment)
            if options.strict {
                try strictOut?.append(row)
            } else {
                out.append(row)
            }
            done += 1
            report(index: index, count: todo.count, row: row)
            if lastAbortStatus != 0 {
                status = lastAbortStatus
                break
            }
            if row["driver_fault"] as? Bool == true {
                status = row["operator_abort"] as? Bool == true
                    ? ((row["interference_type"] as? String) == "user_interrupt" ? 130 : 3)
                    : 2
                break
            }
            if options.strict && ["empty", "timeout"].contains(row["status"] as? String ?? "") {
                status = 4
                break
            }
        }
#if !TYPELESS_ONLY
        sampler?.stop()
#endif
        player?.stop()
        if !options.strict {
            meta.append(["run_id": runID, "event": "end", "finished_utc": ISO8601DateFormatter().string(from: Date()),
                         "segments_run": done, "exit_status": Int(status)])
        }
        return status
    }

    private func finishedIDs() throws -> Set<String> {
        guard FileManager.default.fileExists(atPath: options.outPath) else { return [] }
        let rows = try readJSONLines(path: options.outPath)
        return Set(rows.filter { $0["driver_fault"] as? Bool == false }.compactMap { $0["id"] as? String })
    }

    private func runSegment(_ segment: Segment) -> [String: Any] {
        lastAbortStatus = 0
        var row: [String: Any] = ["run_id": runID, "id": segment.id, "lang": segment.lang,
                                  "dry_run": options.dryRun, "thermal_state": thermalState()]
        if options.strict {
            row["session_id"] = options.sessionID
            row["attempt"] = options.attempt
            row["phase"] = segment.phase
            row["source_record_id"] = segment.sourceRecordID
            row["low_power_mode"] = ProcessInfo.processInfo.isLowPowerModeEnabled
        } else {
            row["prev_id"] = previousID ?? NSNull()
            row["wav"] = segment.wav.path
        }
        do {
            try measure(segment, into: &row)
            row["driver_fault"] = false
            row["driver_fault_reason"] = NSNull()
        } catch let abort as RunAbort {
            lastAbortStatus = abort.status
            player?.stop()
            poster?.releaseAll()
            if options.strict && dictationOpen, case .toggle = options.trigger {
                row["toggle_may_remain_open"] = true
                FileHandle.standardError.write(Data("e1-driver: toggle recording may still be open; manually stop or restart Typeless\n".utf8))
            }
            dictationOpen = false
            row["driver_fault"] = false
            row["status"] = row["status"] ?? "interrupted"
            row["focus_lost"] = (row["focus_lost"] as? Bool == true) || abort.focusLost
            row["route_lost"] = (row["route_lost"] as? Bool == true) || abort.routeLost
            row["late_write"] = (row["late_write"] as? Bool == true) || abort.kind == "late_write"
            row["operator_abort"] = abort.kind == "user_interrupt"
            row["interference_type"] = abort.kind
            FileHandle.standardError.write(Data("e1-driver: \(abort.reason)\n".utf8))
        } catch {
            poster?.releaseAll()
            player?.stop()
            row["driver_fault"] = true
            row["driver_fault_reason"] = "\(error)"
            if dictationOpen && !options.strict {
                row["fault_stopped_dictation"] = stopOpenDictation()
            } else if dictationOpen {
                row["toggle_may_remain_open"] = true
            }
            dictationOpen = false
        }
        previousID = segment.id
        return row
    }

    /// A fault between the start and the stop gesture leaves the app recording: with a
    /// toggle trigger the next segment's first tap would stop this recording instead of starting its own.
    /// This sends the stop gesture (a hold trigger already stopped with releaseAll), then waits until the
    /// sink's log has been still for max(settle, 3) s, at most the deadline base, so the app's text for
    /// the broken recording lands before the next segment clears the field.
    private func stopOpenDictation() -> Bool {
        dictationOpen = false
        if case .toggle = options.trigger {
            guard (try? stopDictation()) != nil else { return false }
        }
        let quiet = MachClock.seconds(max(options.settleSeconds, 3))
        let giveUp = MachClock.now() + MachClock.seconds(options.deadlineBaseSeconds)
        var seen = sink.events.count
        var lastChange = MachClock.now()
        while MachClock.now() < giveUp && MachClock.now() < lastChange + quiet {
            usleep(50_000)
            try? sink.poll()
            if sink.events.count != seen {
                seen = sink.events.count
                lastChange = MachClock.now()
            }
        }
        return true
    }

    private func measure(_ segment: Segment, into row: inout [String: Any]) throws {
        let audio = try PaddedAudio(wav: segment.wav, preSilence: preSilenceSeconds, postSilence: postSilenceSeconds)
        row["audio_duration_s"] = audio.wavDuration
        row["padded_duration_s"] = audio.paddedDuration
        if let dir = options.writeAudioDir {
            let url = URL(fileURLWithPath: dir).appendingPathComponent("\(segment.id).wav")
            try audio.write(to: url)
            row["audio_file"] = url.path
        }

        if options.strict { try checkStrictState(forceDeviceCheck: true) }
        var focused = try sink.send("clear \(segment.id)").hasSuffix("key=1")
        if !focused && !options.dryRun && !options.strict { focused = try focusSink() }
        if options.strict && !focused {
            row["focus_lost"] = true
            throw RunAbort(status: 3, reason: "E1 Sink lost focus before recording began", kind: "focus_lost",
                           focusLost: true, routeLost: false)
        }
        row["sink_key"] = focused
        if !focused && !options.dryRun {
            throw E1Error("e1-sink's text field is not focused; bring its window to the front")
        }
        let clearIndex = try waitForClear(label: segment.id)
        let clearT = sink.events[clearIndex].t
        row["t_clear"] = clearT
        let lateBeforeClear = sink.events[..<clearIndex].filter { $0.kind == .text }.count
        row["late_changes_prev"] = lateBeforeClear
        sink.consume(through: clearIndex)
        if options.strict && lateBeforeClear > 0 {
            row["late_write"] = true
            let context = previousID == nil ? "before this session's first segment" : "between segments"
            throw RunAbort(status: 3, reason: "late Typeless text arrived \(context); current segment was not started",
                           kind: "late_write", focusLost: false, routeLost: false)
        }

        if options.strict {
            try checkStrictState()
            let afterClear = sink.events.filter { $0.kind == .text && $0.t > clearT }.count
            if afterClear > 0 {
                row["late_changes_prev"] = lateBeforeClear + afterClear
                row["changes_before_keydown"] = true
                row["n_changes_before_keydown"] = afterClear
                row["late_write"] = true
                row["late_mutation"] = true
                throw RunAbort(status: 3, reason: "text changed after clear and before key-down; segment attribution is unsafe",
                               kind: "late_write", focusLost: false, routeLost: false)
            }
        }

        let tKeydown = try startDictation()
        dictationOpen = true
        row["t_keydown"] = tKeydown
        if options.strict { try checkStrictState() }
        if options.strict {
            let afterClearBeforeKeydown = sink.events.filter {
                $0.kind == .text && $0.t > clearT && $0.t < tKeydown
            }
            if !afterClearBeforeKeydown.isEmpty {
                row["late_changes_prev"] = lateBeforeClear + afterClearBeforeKeydown.count
                row["changes_before_keydown"] = true
                row["n_changes_before_keydown"] = afterClearBeforeKeydown.count
                row["late_write"] = true
                row["late_mutation"] = true
                throw RunAbort(status: 3,
                               reason: "text changed after clear and before key-down; session attribution is unsafe",
                               kind: "late_write", focusLost: false, routeLost: false)
            }
        }
        let (tAudioStart, tAudioEnd) = try play(audio)
        row["t_audio_start"] = tAudioStart
        row["t_audio_end"] = tAudioEnd
        let contentEnd = tAudioStart + MachClock.seconds(preSilenceSeconds + audio.wavDuration)
        row["t_content_end_est"] = contentEnd
        if options.strict { try checkStrictState() }
        let (tStop, tEndKeydown) = try stopDictation()
        dictationOpen = false
        row["t_stop"] = tStop
        row["t_end_keydown"] = tEndKeydown.map { $0 as Any } ?? NSNull()
        try sink.send("mark \(segment.id) keyup")

        let deadline = tStop + MachClock.seconds(options.deadlineBaseSeconds + audio.wavDuration)
        row["deadline"] = deadline
        let result: SettleResult
        if options.strict {
            result = try waitForSettle(after: tKeydown, stop: tStop, deadline: deadline)
        } else if options.settleSeconds > 0 {
            let (legacyEnd, completed) = try waitForLegacySettle(after: tKeydown, stop: tStop, deadline: deadline)
            result = SettleResult(state: completed ? .settled : .deadlineTimeout,
                                  observeEnd: legacyEnd, text: "", lastMutation: nil)
        } else {
            result = SettleResult(state: .deadlineTimeout, observeEnd: deadline, text: "", lastMutation: nil)
        }
        let end = result.observeEnd
        MachClock.sleep(until: end)
        row["observe_end"] = end
        row["settled"] = result.state == .settled
        // The reply comes after the sink's main thread logged the mark, so every
        // change made before the end of observation is in the log by then.
        try sink.send("mark \(segment.id) end")
        try sink.poll()
        let window = sink.events.filter { $0.t <= end }
        let lateChanges = sink.events.filter { $0.t > end && $0.kind == .text }
        let eventTrail = sink.events.filter { $0.t >= clearT }
        sink.consume(upToTime: end)

        let observed = window.filter { $0.t >= tKeydown }
        let changes = observed.filter { $0.kind == .text }
        let finalText = window.last { $0.kind == .text }?.text ?? ""
        let tFirst = changes.first { !isBlank($0.text ?? "") }?.t
        let tLast = changes.last?.t
        row["t_first"] = tFirst.map { $0 as Any } ?? NSNull()
        row["t_last"] = tLast.map { $0 as Any } ?? NSNull()
        row["final_text"] = finalText
        row["n_changes"] = changes.count
        row["n_changes_before_stop"] = changes.filter { $0.t < tStop }.count
        let beforeKeydown = window.filter {
            $0.kind == .text && $0.t > clearT && $0.t < tKeydown
        }
        row["n_changes_before_keydown"] = beforeKeydown.count
        if !beforeKeydown.isEmpty {
            row["late_changes_prev"] = lateBeforeClear + beforeKeydown.count
            row["changes_before_keydown"] = true
            row["late_write"] = true
            row["late_mutation"] = true
        }
        row["focus_lost"] = observed.contains { $0.kind == .focus && $0.key == false }
        row["late_changes_after_observe"] = lateChanges.count
        if !lateChanges.isEmpty { row["late_write"] = true; row["late_mutation"] = true }
        if let tLast {
            row["early_output"] = tLast < tStop
            row["pre_content_end_output"] = tLast < contentEnd
        } else {
            row["early_output"] = false
            row["pre_content_end_output"] = false
        }
        row["event_timing"] = eventTrail.enumerated().map { index, event in
            ["event": event.kind.rawValue, "t": event.t, "seq": index,
             "text_length": event.text.map { $0.utf8.count as Any } ?? NSNull(),
             "focus": event.key.map { $0 as Any } ?? NSNull()] as [String: Any]
        }

        if isBlank(finalText) {
            row["status"] = "empty"
        } else if options.strict {
            row["status"] = result.state == .settled ? "complete" : "timeout"
        } else if let tLast, tLast + MachClock.seconds(stillWritingSeconds) > end {
            row["status"] = "timeout"
        } else {
            row["status"] = "complete"
        }

        if options.strict && options.settleSeconds == 15, let tLast {
            var calibration: [String: Any] = [:]
            for shortSettle in [3, 5, 10] {
                let short = settleDecision(
                    events: changes.compactMap { event in
                        guard let text = event.text else { return nil }
                        return TextChange(t: event.t, text: text)
                    }, tStop: tStop, deadline: deadline,
                    settleNs: MachClock.seconds(Double(shortSettle)), observedThrough: deadline)
                let later = changes.filter { $0.t > short.observeEnd }
                calibration[String(shortSettle)] = [
                    "same_as_15s": short.state == .settled && short.text == finalText && later.isEmpty,
                    "short_text_length": short.text.utf8.count,
                    "short_observe_end": short.observeEnd,
                    "last_mutation_after_short_ms": later.last.map { (Double($0.t) - Double(tStop)) / 1e6 } as Any? ?? NSNull(),
                    "final_last_mutation_ms": (Double(tLast) - Double(tStop)) / 1e6,
                ]
            }
            row["calibration"] = calibration
        }

        if options.strict && ((row["focus_lost"] as? Bool == true || !lateChanges.isEmpty
                              || (row["n_changes_before_keydown"] as? Int ?? 0) > 0)) {
            let lost = row["focus_lost"] as? Bool == true
            throw RunAbort(status: 3, reason: lost ? "E1 Sink focus was lost during observation"
                               : (lateChanges.isEmpty ? "text changed before key-down; session attribution is unsafe"
                                  : "late Typeless text arrived after the observation boundary"),
                           kind: lost ? "focus_lost" : "late_write", focusLost: lost, routeLost: false)
        }

#if !TYPELESS_ONLY
        if let sampler {
            let memory = sampler.window(from: tKeydown, to: end)
            row["mem_peak_phys_footprint"] = memory.peak.map { $0 as Any } ?? NSNull()
            row["mem_samples"] = memory.samples
            row["mem_read_failures"] = memory.failures
        }
#endif
    }

    /// Poll to the stable boundary or the fixed protocol deadline.
    private func waitForSettle(after tKeydown: UInt64, stop tStop: UInt64,
                               deadline: UInt64) throws -> SettleResult {
        let settle = MachClock.seconds(options.settleSeconds)
        while true {
            if options.strict { try checkStrictState() }
            try sink.poll()
            let now = MachClock.now()
            let events = sink.events.compactMap { event -> TextChange? in
                guard event.kind == .text, event.t >= tKeydown, let text = event.text else { return nil }
                return TextChange(t: event.t, text: text)
            }
            let result = settleDecision(events: events, tStop: tStop, deadline: deadline,
                                        settleNs: settle, observedThrough: now)
            if result.state != .pending { return result }
            usleep(50_000)
        }
    }

    /// Preserve the existing non-Typeless settle behavior.
    private func waitForLegacySettle(after tKeydown: UInt64, stop tStop: UInt64,
                                     deadline: UInt64) throws -> (UInt64, Bool) {
        let settle = MachClock.seconds(options.settleSeconds)
        while true {
            try sink.poll()
            let now = MachClock.now()
            if now >= deadline { return (deadline, false) }
            if let last = sink.events.last(where: { $0.kind == .text && $0.t >= tKeydown }),
               !isBlank(last.text ?? ""), now >= max(last.t, tStop) + settle {
                let target = max(last.t, tStop) + settle
                return (now, target < deadline)
            }
            usleep(50_000)
        }
    }

    private func checkStrictState(forceDeviceCheck: Bool = false) throws {
        guard options.strict else { return }
        if interruptionRequested() {
            throw RunAbort(status: 130, reason: "interrupted by Ctrl-C or SIGTERM; held key released",
                           kind: "user_interrupt", focusLost: false, routeLost: false)
        }
        try sink.poll()
        if sink.events.contains(where: { $0.kind == .focus && $0.key == false }) {
            throw RunAbort(status: 3, reason: "E1 Sink focus was lost; stopping without another key-down",
                           kind: "focus_lost", focusLost: true, routeLost: false)
        }
        let focusStatus = try sink.send("status")
        if !focusStatus.hasSuffix("key=1") {
            throw RunAbort(status: 3, reason: "E1 Sink text field lost focus; stopping without a recovery tap",
                           kind: "focus_lost", focusLost: true, routeLost: false)
        }
        let inputID: AudioDeviceID
        let playbackID: AudioDeviceID
        if forceDeviceCheck {
            let configuration = try AudioDevices.requireConfiguration(
                playbackName: options.playbackDeviceName,
                expectedInputName: options.expectedInputDeviceName)
            inputID = configuration.expectedInput.id
            playbackID = configuration.playback.id
            guard inputID == expectedInputDeviceID, playbackID == selectedPlaybackDeviceID else {
                throw RunAbort(status: 3, reason: "configured audio device identity changed",
                               kind: "audio_route_lost", focusLost: false, routeLost: true)
            }
        } else {
            inputID = expectedInputDeviceID ?? 0
            playbackID = selectedPlaybackDeviceID ?? 0
        }
        guard inputID != 0, playbackID != 0,
              AudioDevices.defaultInputIs(inputID),
              player?.boundDevice() == playbackID else {
            throw RunAbort(status: 3, reason: "expected input or engine output route changed",
                           kind: "audio_route_lost", focusLost: false, routeLost: true)
        }
    }

    /// Activation is asynchronous: the sink's window becomes key a little after the
    /// focus command returns, so its state is polled for up to 2 s.
    private func focusSink() throws -> Bool {
        let giveUp = MachClock.now() + MachClock.seconds(2)
        repeat {
            if try sink.send("focus").hasSuffix("key=1") { return true }
            usleep(100_000)
        } while MachClock.now() < giveUp
        return false
    }

    private func waitForClear(label: String) throws -> Int {
        let giveUp = MachClock.now() + MachClock.seconds(2)
        while MachClock.now() < giveUp {
            if options.strict { try checkStrictState() }
            try sink.poll()
            if let index = sink.events.firstIndex(where: { $0.kind == .clear && $0.label == label }) { return index }
            usleep(5000)
        }
        throw E1Error("the sink log has no clear marker for \(label); is --sink-log the file e1-sink writes?")
    }

    private func startDictation() throws -> UInt64 {
        guard let poster else { return MachClock.now() }
        switch options.trigger {
        case .hold: return try poster.down()
        case let .toggle(presses, holdMs, gapMs): return try poster.tap(presses: presses, holdMs: holdMs, gapMs: gapMs).firstDown
        }
    }

    /// Returns t_stop and, for toggle triggers, the post time of the last down event.
    private func stopDictation() throws -> (UInt64, UInt64?) {
        guard let poster else { return (MachClock.now(), nil) }
        switch options.trigger {
        case .hold:
            return (try poster.up(), nil)
        case let .toggle(presses, holdMs, gapMs):
            let taps = try poster.tap(presses: presses, holdMs: holdMs, gapMs: gapMs)
            return (taps.lastUp, taps.lastDown)
        }
    }

    private func play(_ audio: PaddedAudio) throws -> (UInt64, UInt64) {
        if let player {
            if options.strict { return try player.play(audio.buffer, check: { try self.checkStrictState() }) }
            return try player.play(audio.buffer)
        }
        // Audio written to a file: keep the real-time pacing without playing it.
        let start = MachClock.now()
        MachClock.sleep(until: start + MachClock.seconds(audio.paddedDuration))
        return (start, MachClock.now())
    }

    private func report(index: Int, count: Int, row: [String: Any]) {
        var line = "[\(index + 1)/\(count)] \(row["id"] ?? "")"
        if let reason = row["driver_fault_reason"] as? String {
            line += " DRIVER FAULT: \(reason)"
        } else {
            line += " \(row["status"] ?? "")"
            let stop = (row["t_stop"] as? UInt64) ?? 0
            for name in ["t_first", "t_last"] {
                if let t = row[name] as? UInt64 {
                    line += String(format: " %@-t_stop=%.0fms", name, (Double(t) - Double(stop)) / 1e6)
                }
            }
        }
        FileHandle.standardError.write(Data((line + "\n").utf8))
    }

    private func runMetadata(device: AudioDevice?, total: Int, todo: Int) -> [String: Any] {
        let devices = (try? AudioDevices.all()) ?? []
        let uid = { (id: UInt32) in devices.first { $0.id == id }?.uid ?? "" }
        var info: [String: Any] = [
            "run_id": runID, "event": "start", "started_utc": ISO8601DateFormatter().string(from: Date()),
            "argv": CommandLine.arguments,
            "os": ProcessInfo.processInfo.operatingSystemVersionString,
            "hw_model": sysctlString("hw.model"), "hw_memsize": sysctlInt("hw.memsize"),
            "mach_timebase": [Int(MachClock.timebase.numer), Int(MachClock.timebase.denom)],
            "default_output_uid": uid(AudioDevices.defaultDevice(input: false)),
            "default_input_uid": uid(AudioDevices.defaultDevice(input: true)),
            "thermal_state": thermalState(),
            "low_power_mode": ProcessInfo.processInfo.isLowPowerModeEnabled,
            "memory_pressure_level": sysctlInt("kern.memorystatus_vm_pressure_level"),
            "swap": swapUsage(),
            "dry_run": options.dryRun, "hotkey": options.hotkey.description, "trigger": options.trigger.name,
            "pre_silence_s": preSilenceSeconds, "post_silence_s": postSilenceSeconds,
            "deadline_base_s": options.deadlineBaseSeconds, "settle_s": options.settleSeconds,
            "still_writing_s": stillWritingSeconds,
            "mem_app": options.memApp ?? NSNull(), "mem_hz": options.memHz,
            "segments_in_manifest": total, "segments_to_run": todo,
        ]
        if let device {
            info["device"] = ["name": device.name, "uid": device.uid, "nominal_sample_rate": device.nominalSampleRate]
            info["engine_bound_device_uid"] = uid(player?.boundDevice() ?? 0)
        } else {
            info["device"] = NSNull()
        }
        return info
    }
}

func isBlank(_ text: String) -> Bool {
    text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
}

func thermalState() -> String {
    switch ProcessInfo.processInfo.thermalState {
    case .nominal: return "nominal"
    case .fair: return "fair"
    case .serious: return "serious"
    case .critical: return "critical"
    @unknown default: return "unknown"
    }
}

func sysctlString(_ name: String) -> String {
    var size = 0
    guard sysctlbyname(name, nil, &size, nil, 0) == 0 else { return "" }
    var buffer = [CChar](repeating: 0, count: size)
    guard sysctlbyname(name, &buffer, &size, nil, 0) == 0 else { return "" }
    return String(cString: buffer)
}

func sysctlInt(_ name: String) -> Int {
    var value: Int64 = 0
    var size = MemoryLayout<Int64>.size
    guard sysctlbyname(name, &value, &size, nil, 0) == 0 else { return -1 }
    // Some values (the pressure level) are 32-bit.
    return size == 4 ? Int(Int32(truncatingIfNeeded: value)) : Int(value)
}

func swapUsage() -> [String: Any] {
    var usage = xsw_usage()
    var size = MemoryLayout<xsw_usage>.size
    guard sysctlbyname("vm.swapusage", &usage, &size, nil, 0) == 0 else { return [:] }
    return ["total_bytes": usage.xsu_total, "used_bytes": usage.xsu_used]
}

private var signalSources: [DispatchSourceSignal] = []
private let interruptionLock = NSLock()
private var interrupted = false

func interruptionRequested() -> Bool {
    interruptionLock.lock()
    defer { interruptionLock.unlock() }
    return interrupted
}

/// Request safe cleanup in the runner loop. The poster tracks only keys it posted.
func installInterruptHandler(_ poster: HotkeyPoster, player: AudioPlayer?, strict: Bool) {
    for number in [SIGINT, SIGTERM] {
        signal(number, SIG_IGN)
        let source = DispatchSource.makeSignalSource(signal: number, queue: .global())
        source.setEventHandler {
            interruptionLock.lock()
            interrupted = true
            interruptionLock.unlock()
            if !strict {
                poster.releaseAll()
                player?.stop()
            }
        }
        source.resume()
        signalSources.append(source)
    }
}
