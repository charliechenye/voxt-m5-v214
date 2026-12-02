import AVFoundation
import CoreAudio

struct AudioDevice {
    let id: AudioDeviceID
    let uid: String
    let name: String
    let inputChannels: Int
    let outputChannels: Int
    let nominalSampleRate: Double
}

struct AudioConfiguration {
    let playback: AudioDevice
    let expectedInput: AudioDevice
    let inputAggregateSubdeviceUIDs: [String]?
}

/// Read-only queries of the Core Audio device list. Nothing here changes a device
/// or the system's default devices.
enum AudioDevices {
    private static func address(_ selector: AudioObjectPropertySelector,
                                _ scope: AudioObjectPropertyScope = kAudioObjectPropertyScopeGlobal) -> AudioObjectPropertyAddress {
        AudioObjectPropertyAddress(mSelector: selector, mScope: scope, mElement: kAudioObjectPropertyElementMain)
    }

    static func all() throws -> [AudioDevice] {
        var addr = address(kAudioHardwarePropertyDevices)
        var size: UInt32 = 0
        var status = AudioObjectGetPropertyDataSize(AudioObjectID(kAudioObjectSystemObject), &addr, 0, nil, &size)
        guard status == noErr else { throw E1Error("cannot list audio devices (\(status))") }
        var ids = [AudioDeviceID](repeating: 0, count: Int(size) / MemoryLayout<AudioDeviceID>.size)
        status = AudioObjectGetPropertyData(AudioObjectID(kAudioObjectSystemObject), &addr, 0, nil, &size, &ids)
        guard status == noErr else { throw E1Error("cannot list audio devices (\(status))") }
        return ids.map { id in
            AudioDevice(id: id,
                        uid: string(id, kAudioDevicePropertyDeviceUID),
                        name: string(id, kAudioObjectPropertyName),
                        inputChannels: channels(id, kAudioObjectPropertyScopeInput),
                        outputChannels: channels(id, kAudioObjectPropertyScopeOutput),
                        nominalSampleRate: sampleRate(id))
        }
    }

    static func defaultDevice(input: Bool) -> AudioDeviceID {
        var addr = address(input ? kAudioHardwarePropertyDefaultInputDevice : kAudioHardwarePropertyDefaultOutputDevice)
        var id = AudioDeviceID(0)
        var size = UInt32(MemoryLayout<AudioDeviceID>.size)
        AudioObjectGetPropertyData(AudioObjectID(kAudioObjectSystemObject), &addr, 0, nil, &size, &id)
        return id
    }

    /// The output device whose name is exactly `name`.
    static func output(named name: String) throws -> AudioDevice {
        let matches = try all().filter { $0.name == name && $0.outputChannels > 0 }
        guard let device = matches.first else { throw E1Error("no output device named \"\(name)\" (see e1-driver list-devices)") }
        guard matches.count == 1 else { throw E1Error("\(matches.count) output devices are named \"\(name)\"") }
        return device
    }

    /// Validate the configured playback output and expected system input independently.
    /// Inputs must be BlackHole itself or an aggregate containing only BlackHole; this
    /// prevents a physical microphone from entering the documented loopback path.
    static func requireConfiguration(playbackName: String, expectedInputName: String) throws -> AudioConfiguration {
        guard playbackName == "BlackHole 2ch" else {
            throw E1Error("Typeless benchmark playback is fixed to BlackHole 2ch")
        }
        let devices = try all()
        func unique(_ name: String, role: String) throws -> AudioDevice {
            let matches = devices.filter { $0.name == name }
            guard matches.count == 1, let device = matches.first else {
                throw E1Error("\(role) device \"\(name)\" must be present exactly once (see e1-driver list-devices)")
            }
            return device
        }

        let playback = try unique(playbackName, role: "playback")
        guard playback.outputChannels > 0 else {
            throw E1Error("playback device \"\(playbackName)\" has no output channels")
        }
        let input = try unique(expectedInputName, role: "expected input")
        guard input.inputChannels > 0 else {
            throw E1Error("expected input device \"\(expectedInputName)\" has no input channels")
        }
        guard defaultDevice(input: true) == input.id else {
            throw E1Error("the system default input is not \"\(expectedInputName)\"")
        }

        let blackHole = try unique("BlackHole 2ch", role: "loopback")
        guard !blackHole.uid.isEmpty else { throw E1Error("BlackHole 2ch has no device UID") }
        let inputSubdevices = try aggregateSubdeviceUIDs(input.id)
        if input.uid == blackHole.uid {
            guard inputSubdevices == nil else {
                throw E1Error("BlackHole 2ch unexpectedly exposes aggregate subdevices")
            }
        } else {
            guard let subdevices = inputSubdevices else {
                throw E1Error("expected input must be BlackHole 2ch or an Aggregate Device containing only BlackHole 2ch")
            }
            guard subdevices == [blackHole.uid] else {
                throw E1Error("Aggregate Device \"\(expectedInputName)\" must contain only BlackHole 2ch; remove physical microphones and other subdevices")
            }
        }
        return AudioConfiguration(playback: playback, expectedInput: input,
                                  inputAggregateSubdeviceUIDs: inputSubdevices)
    }

    /// Runtime check that the system default input remains the configured device.
    static func defaultInputIs(_ deviceID: AudioDeviceID) -> Bool {
        defaultDevice(input: true) == deviceID
    }

    static func aggregateSubdeviceUIDs(_ id: AudioDeviceID) throws -> [String]? {
        var addr = address(kAudioAggregateDevicePropertyFullSubDeviceList)
        guard AudioObjectHasProperty(id, &addr) else { return nil }
        var value: Unmanaged<CFArray>?
        var size = UInt32(MemoryLayout<Unmanaged<CFArray>?>.size)
        let status = AudioObjectGetPropertyData(id, &addr, 0, nil, &size, &value)
        guard status == noErr, let value else {
            throw E1Error("cannot read Aggregate Device subdevices (\(status))")
        }
        let array = value.takeRetainedValue() as NSArray
        let uids = array.compactMap { $0 as? String }
        guard uids.count == array.count else { throw E1Error("Aggregate Device has malformed subdevice metadata") }
        return uids
    }

    private static func string(_ id: AudioDeviceID, _ selector: AudioObjectPropertySelector) -> String {
        var addr = address(selector)
        var value: Unmanaged<CFString>?
        var size = UInt32(MemoryLayout<Unmanaged<CFString>?>.size)
        let status = AudioObjectGetPropertyData(id, &addr, 0, nil, &size, &value)
        guard status == noErr, let value else { return "" }
        return value.takeRetainedValue() as String
    }

    private static func channels(_ id: AudioDeviceID, _ scope: AudioObjectPropertyScope) -> Int {
        var addr = address(kAudioDevicePropertyStreamConfiguration, scope)
        var size: UInt32 = 0
        guard AudioObjectGetPropertyDataSize(id, &addr, 0, nil, &size) == noErr, size > 0 else { return 0 }
        let raw = UnsafeMutableRawPointer.allocate(byteCount: Int(size), alignment: MemoryLayout<AudioBufferList>.alignment)
        defer { raw.deallocate() }
        guard AudioObjectGetPropertyData(id, &addr, 0, nil, &size, raw) == noErr else { return 0 }
        let list = UnsafeMutableAudioBufferListPointer(raw.assumingMemoryBound(to: AudioBufferList.self))
        return list.reduce(0) { $0 + Int($1.mNumberChannels) }
    }

    private static func sampleRate(_ id: AudioDeviceID) -> Double {
        var addr = address(kAudioDevicePropertyNominalSampleRate)
        var rate = Float64(0)
        var size = UInt32(MemoryLayout<Float64>.size)
        AudioObjectGetPropertyData(id, &addr, 0, nil, &size, &rate)
        return rate
    }
}

/// A segment's audio: `preSilence` seconds of silence, the wav, then `postSilence`
/// seconds of silence, as two identical channels at the wav's sample rate.
struct PaddedAudio {
    let buffer: AVAudioPCMBuffer
    let wavDuration: Double
    let paddedDuration: Double

    init(wav: URL, preSilence: Double, postSilence: Double) throws {
        let file = try AVAudioFile(forReading: wav)
        let format = file.processingFormat
        guard format.channelCount == 1 || format.channelCount == 2 else {
            throw E1Error("\(wav.path): \(format.channelCount) channels; expected mono or stereo")
        }
        let frames = AVAudioFrameCount(file.length)
        guard let source = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: max(frames, 1)) else {
            throw E1Error("\(wav.path): cannot allocate \(frames) frames")
        }
        try file.read(into: source, frameCount: frames)

        let rate = format.sampleRate
        let pre = Int((preSilence * rate).rounded()), post = Int((postSilence * rate).rounded())
        let count = Int(source.frameLength)
        let total = pre + count + post
        let stereo = AVAudioFormat(standardFormatWithSampleRate: rate, channels: 2)!
        let padded = AVAudioPCMBuffer(pcmFormat: stereo, frameCapacity: AVAudioFrameCount(total))!
        padded.frameLength = AVAudioFrameCount(total)
        for channel in 0..<2 {
            let out = padded.floatChannelData![channel]
            out.initialize(repeating: 0, count: total)
            let input = source.floatChannelData![min(channel, Int(format.channelCount) - 1)]
            (out + pre).update(from: input, count: count)
        }
        buffer = padded
        wavDuration = Double(count) / rate
        paddedDuration = Double(total) / rate
    }

    /// Writes the padded audio as 16-bit PCM WAV.
    func write(to url: URL) throws {
        let settings: [String: Any] = [
            AVFormatIDKey: kAudioFormatLinearPCM,
            AVSampleRateKey: buffer.format.sampleRate,
            AVNumberOfChannelsKey: 2,
            AVLinearPCMBitDepthKey: 16,
            AVLinearPCMIsFloatKey: false,
            AVLinearPCMIsBigEndianKey: false,
            AVLinearPCMIsNonInterleaved: false,
        ]
        let file = try AVAudioFile(forWriting: url, settings: settings, commonFormat: .pcmFormatFloat32, interleaved: false)
        try file.write(from: buffer)
    }
}

/// Plays buffers in real time to one output device. The device is set on this
/// engine's own output unit; the system's default devices are left alone. The
/// engine's input node is never touched, so no microphone access is involved.
final class AudioPlayer {
    private let engine = AVAudioEngine()
    private let node = AVAudioPlayerNode()
    private var connectedFormat: AVAudioFormat?
    let device: AudioDevice

    init(device: AudioDevice) throws {
        self.device = device
        guard let unit = engine.outputNode.audioUnit else { throw E1Error("the engine has no output unit") }
        var id = device.id
        let status = AudioUnitSetProperty(unit, kAudioOutputUnitProperty_CurrentDevice, kAudioUnitScope_Global, 0,
                                          &id, UInt32(MemoryLayout<AudioDeviceID>.size))
        guard status == noErr else { throw E1Error("cannot route the engine to \(device.name) (\(status))") }
        engine.attach(node)
    }

    /// The device the engine's output unit is bound to.
    func boundDevice() -> AudioDeviceID {
        var id = AudioDeviceID(0)
        var size = UInt32(MemoryLayout<AudioDeviceID>.size)
        if let unit = engine.outputNode.audioUnit {
            AudioUnitGetProperty(unit, kAudioOutputUnitProperty_CurrentDevice, kAudioUnitScope_Global, 0, &id, &size)
        }
        return id
    }

    /// Plays `buffer` starting 50 ms from now and returns once the device has played
    /// it back. `start` is the host time scheduled for the first frame and `end` the
    /// moment the played-back callback arrived, both in continuous nanoseconds.
    func play(_ buffer: AVAudioPCMBuffer, check: (() throws -> Void)? = nil) throws -> (start: UInt64, end: UInt64) {
        if connectedFormat != buffer.format {
            engine.stop()
            engine.connect(node, to: engine.mainMixerNode, format: buffer.format)
            connectedFormat = buffer.format
            try engine.start()
            guard boundDevice() == device.id else {
                engine.stop()
                throw E1Error("audio engine output is no longer bound to \(device.name)")
            }
            node.play()
        }
        let startHost = mach_absolute_time() + MachClock.ticks(nanoseconds: 50_000_000)
        let done = DispatchSemaphore(value: 0)
        node.scheduleBuffer(buffer, at: AVAudioTime(hostTime: startHost), options: [],
                            completionCallbackType: .dataPlayedBack) { _ in done.signal() }
        let seconds = Double(buffer.frameLength) / buffer.format.sampleRate
        let giveUp = DispatchTime.now() + seconds + 5
        while true {
            if done.wait(timeout: .now() + 0.05) == .success { break }
            if let check {
                do { try check() }
                catch {
                    node.stop()
                    engine.stop()
                    throw error
                }
            }
            if DispatchTime.now() >= giveUp {
                node.stop()
                engine.stop()
                throw E1Error("playback did not finish within \(seconds + 5) s")
            }
        }
        return (MachClock.continuousNanoseconds(hostTime: startHost), MachClock.now())
    }

    func stop() {
        node.stop()
        engine.stop()
    }
}

/// Build a short, low-level tone for an audio-only route diagnostic. This uses the
/// existing AVAudioPlayerNode playback path and never posts a keyboard event.
func audioDiagnosticBuffer(device: AudioDevice) throws -> AVAudioPCMBuffer {
    let channelCount = AVAudioChannelCount(min(max(device.outputChannels, 1), 2))
    let sampleRate = device.nominalSampleRate
    guard sampleRate.isFinite, (8_000...384_000).contains(sampleRate) else {
        throw E1Error("playback device has no supported nominal sample rate for the audio check")
    }
    guard let format = AVAudioFormat(standardFormatWithSampleRate: sampleRate, channels: channelCount) else {
        throw E1Error("cannot create the audio diagnostic format")
    }
    let frameCount = AVAudioFrameCount(sampleRate / 2)
    guard let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: frameCount) else {
        throw E1Error("cannot allocate the audio diagnostic tone")
    }
    buffer.frameLength = frameCount
    let frames = Int(frameCount)
    for channel in 0..<Int(channelCount) {
        let samples = buffer.floatChannelData![channel]
        for frame in 0..<frames {
            let fade = min(1.0, min(Double(frame) / 1200.0, Double(frames - frame - 1) / 1200.0))
            samples[frame] = Float(0.08 * max(fade, 0) * sin(2 * .pi * 440 * Double(frame) / sampleRate))
        }
    }
    return buffer
}
