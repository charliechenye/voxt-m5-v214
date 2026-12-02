import CoreGraphics
import AVFoundation
import Foundation

#if TYPELESS_ONLY
let usage = """
usage:
  e1-driver run --strict --manifest M.jsonl --out results.jsonl --sink-socket PATH --sink-log PATH --key KEY
                [--trigger hold|toggle] [--presses 1] [--press-ms 40]
                [--playback-device "BlackHole 2ch"] [--expected-input-device "Benchmark Input"]
                [--deadline-base-s 60] [--settle-s 3]
  e1-driver list-devices
  e1-driver preflight [--playback-device "BlackHole 2ch"] [--expected-input-device NAME]
  e1-driver audio-check [--expected-input-device NAME]
"""
#else
let usage = """
usage:
  e1-driver run --manifest M.jsonl --out results.jsonl --sink-socket PATH --sink-log PATH --key KEY
                [--modifiers M1,M2] [--trigger hold|toggle] [--presses N] [--press-ms MS] [--press-gap-ms MS]
                [--playback-device "BlackHole 2ch"] [--expected-input-device "Benchmark Input"]
                [--deadline-base-s 60] [--settle-s 0]
                [--mem-app NAME --mem-out PATH [--mem-hz 10]]
                [--dry-run [--write-audio-dir DIR]]
  e1-driver mem --app NAME --out PATH [--hz 10] [--seconds S]
  e1-driver list-devices
  e1-driver preflight [--playback-device NAME] [--expected-input-device NAME]
  e1-driver audio-check [--playback-device NAME] [--expected-input-device NAME]
"""
#endif

func fail(_ message: String, status: Int32 = 64) -> Never {
    FileHandle.standardError.write(Data("e1-driver: \(message)\n".utf8))
    exit(status)
}

func runCommand(_ arguments: [String]) throws -> Int32 {
    var runOptions = ["--manifest", "--out", "--sink-socket", "--sink-log", "--key", "--modifiers",
                      "--trigger", "--presses", "--press-ms", "--press-gap-ms", "--device",
                      "--playback-device", "--expected-input-device", "--deadline-base-s", "--settle-s",
                      "--write-audio-dir", "--sink-pid", "--session-id", "--run-id", "--attempt",
                      "--warmup-count", "--workspace-root"]
#if !TYPELESS_ONLY
    runOptions += ["--mem-app", "--mem-out", "--mem-hz"]
#endif
    let args = try Args(arguments,
                        options: Set(runOptions),
                        flags: ["--dry-run", "--strict"])
    let strict = args.flag("--strict")
#if TYPELESS_ONLY
    guard strict else { throw E1Error("this build accepts only strict Typeless runs") }
#endif
    let trigger: Trigger
    switch args.string("--trigger") ?? (strict ? "toggle" : "hold") {
    case "hold":
        trigger = .hold
    case "toggle":
        let presses = try args.int("--presses", default: 1)
        let holdMs = try args.int("--press-ms", default: 40)
        let gapMs = try args.int("--press-gap-ms", default: 80)
        // tap() sleeps these as useconds_t between key-down and key-up, so they are checked
        // here, before any key is posted.
        guard (1...10).contains(presses), (1...2000).contains(holdMs), (1...2000).contains(gapMs) else {
            throw E1Error("--presses must be 1 to 10, and --press-ms and --press-gap-ms 1 to 2000")
        }
        trigger = .toggle(presses: presses, holdMs: holdMs, gapMs: gapMs)
    case let other:
        throw E1Error("--trigger must be hold or toggle, not \(other)")
    }
    let dryRun = args.flag("--dry-run")
    if args.string("--write-audio-dir") != nil && !dryRun {
        throw E1Error("--write-audio-dir replaces playback and is only allowed with --dry-run")
    }
#if !TYPELESS_ONLY
    if (args.string("--mem-app") == nil) != (args.string("--mem-out") == nil) {
        throw E1Error("--mem-app and --mem-out go together")
    }
#endif
    if strict {
        guard !dryRun, args.string("--write-audio-dir") == nil, args.string("--mem-app") == nil,
              args.string("--mem-out") == nil, args.string("--modifiers") == nil else {
            throw E1Error("strict Typeless runs do not accept dry-run, memory, audio export, or modifier options")
        }
        guard ["fn", "right_option", "right_command", "right_control"].contains(args.string("--key") ?? "") else {
            throw E1Error("strict key must be fn, right_option, right_command, or right_control")
        }
        guard args.string("--sink-pid") != nil, args.string("--session-id") != nil,
              args.string("--run-id") != nil, args.string("--attempt") != nil,
              args.string("--workspace-root") != nil else {
            throw E1Error("strict run needs sink PID, session ID, run ID, attempt, and workspace root")
        }
        if case .toggle(let presses, let holdMs, _) = trigger, (presses != 1 || holdMs != 40) {
            throw E1Error("strict toggle is fixed to one 40 ms press")
        }
        if let alias = args.string("--device"), let configured = args.string("--playback-device"), alias != configured {
            throw E1Error("--device and --playback-device disagree")
        }
    }
    let settleSeconds = try args.double("--settle-s", default: 0)
    // A row whose last change came within stillWritingSeconds of its end is a timeout,
    // so a shorter settle would make every settled row one.
    if settleSeconds < 0 || (settleSeconds > 0 && settleSeconds <= stillWritingSeconds) {
        throw E1Error("--settle-s must be 0 or more than \(stillWritingSeconds) s")
    }
    let selectedKey = args.string("--key") ?? (strict ? "fn" : nil)
    guard let selectedKey else { throw E1Error("--key is required") }
    let options = RunOptions(
        manifestPath: try args.required("--manifest"),
        outPath: try args.required("--out"),
        sinkSocket: try args.required("--sink-socket"),
        sinkLog: try args.required("--sink-log"),
        playbackDeviceName: args.string("--playback-device") ?? args.string("--device") ?? "BlackHole 2ch",
        expectedInputDeviceName: args.string("--expected-input-device") ?? "Benchmark Input",
        hotkey: try Hotkey(key: selectedKey, modifiers: args.string("--modifiers")),
        trigger: trigger,
        deadlineBaseSeconds: try args.double("--deadline-base-s", default: 60),
        settleSeconds: settleSeconds,
        dryRun: dryRun,
        writeAudioDir: args.string("--write-audio-dir"),
        memApp: args.string("--mem-app"),
        memOut: args.string("--mem-out"),
        memHz: try args.double("--mem-hz", default: 10),
        strict: strict,
        sinkPID: try args.int("--sink-pid", default: 0),
        sessionID: args.string("--session-id") ?? "",
        runID: args.string("--run-id") ?? "",
        attempt: try args.int("--attempt", default: 1),
        warmupCount: try args.int("--warmup-count", default: 0),
        workspaceRoot: args.string("--workspace-root") ?? "")
    return try Runner(options: options).run()
}

func preflightCommand(_ arguments: [String]) throws -> Int32 {
    let args = try Args(arguments, options: ["--device", "--playback-device", "--expected-input-device"], flags: [])
    if let alias = args.string("--device"), let configured = args.string("--playback-device"), alias != configured {
        throw E1Error("--device and --playback-device disagree")
    }
    let playbackName = args.string("--playback-device") ?? args.string("--device") ?? "BlackHole 2ch"
    let inputName = args.string("--expected-input-device") ?? "Benchmark Input"
    let configuration = try AudioDevices.requireConfiguration(playbackName: playbackName,
                                                               expectedInputName: inputName)
    guard CGPreflightPostEventAccess() else {
        throw E1Error("keyboard event permission is missing; enable the native Terminal app under System Settings > Privacy & Security > Accessibility")
    }
    let aggregate = configuration.inputAggregateSubdeviceUIDs == nil
        ? "direct BlackHole input" : "Aggregate Device contains only BlackHole 2ch"
    let message = "preflight OK: playback \"\(configuration.playback.name)\" has output channels; "
        + "input \"\(configuration.expectedInput.name)\" has input channels and is system default (\(aggregate)); post-event access\n"
    FileHandle.standardOutput.write(Data(message.utf8))
    return 0
}

func audioCheckCommand(_ arguments: [String]) throws -> Int32 {
    let args = try Args(arguments, options: ["--playback-device", "--expected-input-device", "--device"], flags: [])
    if let alias = args.string("--device"), let configured = args.string("--playback-device"), alias != configured {
        throw E1Error("--device and --playback-device disagree")
    }
    let playbackName = args.string("--playback-device") ?? args.string("--device") ?? "BlackHole 2ch"
    let inputName = args.string("--expected-input-device") ?? "Benchmark Input"
    let configuration = try AudioDevices.requireConfiguration(playbackName: playbackName,
                                                               expectedInputName: inputName)
    let player = try AudioPlayer(device: configuration.playback)
    defer { player.stop() }
    let tone = try audioDiagnosticBuffer(device: configuration.playback)
    _ = try player.play(tone)
    guard player.boundDevice() == configuration.playback.id else {
        throw E1Error("audio diagnostic output is no longer bound to \(configuration.playback.name)")
    }
    let message = "audio check OK: played a short tone to \(configuration.playback.name); "
        + "validated system input \(configuration.expectedInput.name); no Typeless keys sent\n"
    FileHandle.standardOutput.write(Data(message.utf8))
    return 0
}

#if !TYPELESS_ONLY
func memCommand(_ arguments: [String]) throws -> Int32 {
    let args = try Args(arguments, options: ["--app", "--out", "--hz", "--seconds"], flags: [])
    let sampler = try MemorySampler(appName: try args.required("--app"), hz: try args.double("--hz", default: 10),
                                    outPath: try args.required("--out"))
    let seconds = try args.double("--seconds", default: 0)
    let stopped = DispatchSemaphore(value: 0)
    var sources: [DispatchSourceSignal] = []
    for number in [SIGINT, SIGTERM] {
        signal(number, SIG_IGN)
        let source = DispatchSource.makeSignalSource(signal: number, queue: .global())
        source.setEventHandler { stopped.signal() }
        source.resume()
        sources.append(source)
    }
    sampler.start()
    try sampler.requireTarget()
    if seconds > 0 {
        _ = stopped.wait(timeout: .now() + seconds)
    } else {
        stopped.wait()
    }
    sampler.stop()
    return 0
}
#endif

func listDevicesCommand() throws -> Int32 {
    let defaultOutput = AudioDevices.defaultDevice(input: false)
    let defaultInput = AudioDevices.defaultDevice(input: true)
    for device in try AudioDevices.all() {
        let line = JSONLine.encode([
            "id": Int(device.id), "uid": device.uid, "name": device.name,
            "input_channels": device.inputChannels, "output_channels": device.outputChannels,
            "nominal_sample_rate": device.nominalSampleRate,
            "aggregate_subdevice_uids": (try? AudioDevices.aggregateSubdeviceUIDs(device.id)) as Any? ?? NSNull(),
            "default_output": device.id == defaultOutput, "default_input": device.id == defaultInput,
        ])
        FileHandle.standardOutput.write(line)
    }
    return 0
}

let arguments = Array(CommandLine.arguments.dropFirst())
guard let command = arguments.first else { fail(usage) }
do {
    let rest = Array(arguments.dropFirst())
    switch command {
    case "run": exit(try runCommand(rest))
    case "preflight": exit(try preflightCommand(rest))
    case "audio-check": exit(try audioCheckCommand(rest))
#if !TYPELESS_ONLY
    case "mem": exit(try memCommand(rest))
#endif
    case "list-devices": exit(try listDevicesCommand())
    default: fail(usage)
    }
} catch {
    fail("\(error)", status: 1)
}
