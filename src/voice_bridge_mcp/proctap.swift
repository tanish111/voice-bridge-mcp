// proctap: capture and mute the audio of tagged processes using Core Audio process taps (macOS 14.2+).
//
// Usage: proctap <tag>   (matches processes started with VOICE_BRIDGE_TAG=<tag> in their environment)
// Every process in the tree that plays audio is tapped with muteBehavior = .muted, so nothing reaches the
// speakers while the tap exists. Other apps are untouched.
// stdout: one line "RATE <hz>\n", then raw little-endian float32 mono samples, forever.
// stderr: diagnostics. The tap is rebuilt whenever the set of audio-playing processes changes.
import CoreAudio
import AudioToolbox
import Foundation

setvbuf(stdout, nil, _IOFBF, 1 << 16)
func log(_ s: String) { FileHandle.standardError.write(("proctap: " + s + "\n").data(using: .utf8)!) }

// Processes are matched by an environment marker (VOICE_BRIDGE_TAG=<tag>) set when the browser is launched.
// WebKit's GPU/WebContent XPC services are reparented to launchd but inherit that environment.
let tag: String = CommandLine.arguments.count > 1 ? CommandLine.arguments[1] : ""
// Optional: also match descendants of these pids (e.g. a Chrome browser whose helpers lack the env marker).
let rootPids: Set<pid_t> = Set(CommandLine.arguments.dropFirst(2).compactMap { pid_t($0) })
if tag.isEmpty { log("usage: proctap <tag>"); exit(2) }
let marker = "VOICE_BRIDGE_TAG=" + tag

func environmentHasMarker(_ pid: pid_t) -> Bool {
  var mib: [Int32] = [CTL_KERN, KERN_PROCARGS2, pid]
  var size = 0
  guard sysctl(&mib, 3, nil, &size, nil, 0) == 0, size > 0 else { return false }
  var buf = [UInt8](repeating: 0, count: size)
  guard sysctl(&mib, 3, &buf, &size, nil, 0) == 0 else { return false }
  // Layout: argc, exec path, NUL padding, argv..., envp... (all NUL-separated). Scanning all strings is enough.
  let needle = Array(marker.utf8)
  var i = 4
  while i < size {
    var j = i; while j < size && buf[j] != 0 { j += 1 }
    if j - i == needle.count && Array(buf[i..<j]) == needle { return true }
    i = j + 1
  }
  return false
}

// XPC services (GPU, WebContent) do NOT inherit the env. They are matched as siblings of the tagged browser:
// executable in the same Playwright webkit directory, started within a few seconds after it.
func exePath(_ pid: pid_t) -> String {
  var buf = [CChar](repeating: 0, count: 4096)
  return proc_pidpath(pid, &buf, 4096) > 0 ? String(cString: buf) : ""
}
func startTime(_ pid: pid_t) -> Double {
  var info = proc_bsdinfo()
  guard proc_pidinfo(pid, PROC_PIDTBSDINFO, 0, &info, Int32(MemoryLayout<proc_bsdinfo>.size)) > 0 else { return 0 }
  return Double(info.pbi_start_tvsec) + Double(info.pbi_start_tvusec) / 1e6
}
func webkitDir(_ path: String) -> String? {
  guard let r = path.range(of: "/ms-playwright/") else { return nil }
  let rest = path[r.upperBound...]
  guard let slash = rest.firstIndex(of: "/") else { return nil }
  return String(path[..<slash])
}
var roots: [(dir: String, start: Double)] = []
func refreshRoots() {
  var n = proc_listallpids(nil, 0); var pids = [pid_t](repeating: 0, count: Int(n) + 64)
  n = proc_listallpids(&pids, Int32(pids.count * MemoryLayout<pid_t>.size))
  roots = []
  for p in pids.prefix(Int(max(0, n))) where p > 0 {
    let path = exePath(p)
    guard path.contains("/ms-playwright/"), let d = webkitDir(path), environmentHasMarker(p) else { continue }
    roots.append((d, startTime(p)))
  }
}
var matchCache: [pid_t: Bool] = [:]
func parentPid(_ pid: pid_t) -> pid_t {
  var info = proc_bsdinfo()
  guard proc_pidinfo(pid, PROC_PIDTBSDINFO, 0, &info, Int32(MemoryLayout<proc_bsdinfo>.size)) > 0 else { return 0 }
  return pid_t(info.pbi_ppid)
}
func inTree(_ pid: pid_t) -> Bool {
  if pid <= 0 { return false }
  if let m = matchCache[pid] { return m }
  if roots.isEmpty { refreshRoots() }
  let path = exePath(pid); let st = startTime(pid)
  // Any process carrying the marker counts, or whose ancestor does (Chrome's audio helper is a child of
  // the tagged browser but may not inherit its environment).
  var m = environmentHasMarker(pid)
  var anc = parentPid(pid)
  if rootPids.contains(pid) { m = true }
  for _ in 0..<4 where !m && anc > 1 { m = rootPids.contains(anc) || environmentHasMarker(anc); anc = parentPid(anc) }
  if !m, let d = webkitDir(path) {
    m = environmentHasMarker(pid) || roots.contains { $0.dir == d && st >= $0.start - 1 && st <= $0.start + 15 }
  }
  matchCache[pid] = m; return m
}

func addr(_ sel: AudioObjectPropertySelector) -> AudioObjectPropertyAddress {
  AudioObjectPropertyAddress(mSelector: sel, mScope: kAudioObjectPropertyScopeGlobal, mElement: kAudioObjectPropertyElementMain)
}

func objectList(_ obj: AudioObjectID, _ sel: AudioObjectPropertySelector) -> [AudioObjectID] {
  var a = addr(sel); var size: UInt32 = 0
  guard AudioObjectGetPropertyDataSize(obj, &a, 0, nil, &size) == noErr, size > 0 else { return [] }
  var ids = [AudioObjectID](repeating: 0, count: Int(size) / MemoryLayout<AudioObjectID>.size)
  guard AudioObjectGetPropertyData(obj, &a, 0, nil, &size, &ids) == noErr else { return [] }
  return ids
}

func processPid(_ obj: AudioObjectID) -> pid_t {
  var a = addr(kAudioProcessPropertyPID); var pid: pid_t = -1; var size = UInt32(MemoryLayout<pid_t>.size)
  AudioObjectGetPropertyData(obj, &a, 0, nil, &size, &pid)
  return pid
}

func defaultOutputUID() -> String? {
  var a = addr(kAudioHardwarePropertyDefaultSystemOutputDevice)
  var dev = AudioObjectID(0); var size = UInt32(MemoryLayout<AudioObjectID>.size)
  guard AudioObjectGetPropertyData(AudioObjectID(kAudioObjectSystemObject), &a, 0, nil, &size, &dev) == noErr else { return nil }
  var ua = addr(kAudioDevicePropertyDeviceUID); var uid: CFString = "" as CFString
  var us = UInt32(MemoryLayout<CFString>.size)
  guard AudioObjectGetPropertyData(dev, &ua, 0, nil, &us, &uid) == noErr else { return nil }
  return uid as String
}

final class Tap {
  var tapID = AudioObjectID(0), aggID = AudioObjectID(0), procID: AudioDeviceIOProcID?
  init?(processes: [AudioObjectID], announceRate: Bool) {
    let desc = CATapDescription(stereoMixdownOfProcesses: processes)
    desc.uuid = UUID(); desc.muteBehavior = .muted; desc.isPrivate = true; desc.name = "proctap"
    var st = AudioHardwareCreateProcessTap(desc, &tapID)
    guard st == noErr else { log("create tap failed \(st)"); return nil }

    var fa = addr(kAudioTapPropertyFormat); var asbd = AudioStreamBasicDescription()
    var fs = UInt32(MemoryLayout<AudioStreamBasicDescription>.size)
    AudioObjectGetPropertyData(tapID, &fa, 0, nil, &fs, &asbd)
    let channels = max(1, Int(asbd.mChannelsPerFrame))
    if announceRate { print("RATE \(Int(asbd.mSampleRate))"); fflush(stdout) }

    var dict: [String: Any] = [
      kAudioAggregateDeviceNameKey: "proctap",
      kAudioAggregateDeviceUIDKey: UUID().uuidString,
      kAudioAggregateDeviceIsPrivateKey: true,
      kAudioAggregateDeviceIsStackedKey: false,
      kAudioAggregateDeviceTapAutoStartKey: true,
      kAudioAggregateDeviceTapListKey: [[kAudioSubTapDriftCompensationKey: true, kAudioSubTapUIDKey: desc.uuid.uuidString]],
    ]
    if let out = defaultOutputUID() {
      dict[kAudioAggregateDeviceMainSubDeviceKey] = out
      dict[kAudioAggregateDeviceSubDeviceListKey] = [[kAudioSubDeviceUIDKey: out]]
    }
    st = AudioHardwareCreateAggregateDevice(dict as CFDictionary, &aggID)
    guard st == noErr else { log("create aggregate failed \(st)"); AudioHardwareDestroyProcessTap(tapID); return nil }

    var mono = [Float](repeating: 0, count: 8192)
    st = AudioDeviceCreateIOProcIDWithBlock(&procID, aggID, nil) { _, inData, _, _, _ in
      let abl = UnsafeMutableAudioBufferListPointer(UnsafeMutablePointer(mutating: inData))
      guard abl.count > 0, let first = abl[0].mData else { return }
      if abl.count == 1 {  // interleaved
        let n = Int(abl[0].mDataByteSize) / 4 / channels
        let src = first.assumingMemoryBound(to: Float.self)
        if mono.count < n { mono = [Float](repeating: 0, count: n) }
        for i in 0..<n { var s: Float = 0; for c in 0..<channels { s += src[i * channels + c] }; mono[i] = s / Float(channels) }
        mono.withUnsafeBufferPointer { _ = fwrite($0.baseAddress, 4, n, stdout) }
      } else {  // one buffer per channel
        let n = Int(abl[0].mDataByteSize) / 4
        if mono.count < n { mono = [Float](repeating: 0, count: n) }
        for i in 0..<n { mono[i] = 0 }
        for b in abl { guard let d = b.mData else { continue }; let p = d.assumingMemoryBound(to: Float.self); for i in 0..<n { mono[i] += p[i] } }
        for i in 0..<n { mono[i] /= Float(abl.count) }
        mono.withUnsafeBufferPointer { _ = fwrite($0.baseAddress, 4, n, stdout) }
      }
      fflush(stdout)
    }
    guard st == noErr, AudioDeviceStart(aggID, procID) == noErr else { log("io start failed \(st)"); stop(); return nil }
    log("tapping \(processes.count) process(es) at \(Int(asbd.mSampleRate)) Hz, \(channels) ch, muted")
  }
  func stop() {
    if let p = procID { AudioDeviceStop(aggID, p); AudioDeviceDestroyIOProcID(aggID, p) }
    if aggID != 0 { AudioHardwareDestroyAggregateDevice(aggID) }
    if tapID != 0 { AudioHardwareDestroyProcessTap(tapID) }
  }
}

signal(SIGPIPE, SIG_IGN)
var current: Tap? = nil
var currentSet: Set<AudioObjectID> = []
var announced = false
let sys = AudioObjectID(kAudioObjectSystemObject)
let timer = DispatchSource.makeTimerSource(queue: .main)
timer.schedule(deadline: .now(), repeating: 0.5)
timer.setEventHandler {
  let all = objectList(sys, kAudioHardwarePropertyProcessObjectList)
  if ProcessInfo.processInfo.environment["PROCTAP_DEBUG"] != nil {
    log("all: " + all.map { let p = processPid($0); return "\(p):\(inTree(p))" }.joined(separator: " "))
  }
  let procs = Set(all.filter { inTree(processPid($0)) })
  if procs == currentSet { return }
  current?.stop(); current = nil; currentSet = procs
  if procs.isEmpty { return }
  log("audio processes: " + procs.map { "\(processPid($0))" }.joined(separator: ","))
  current = Tap(processes: Array(procs), announceRate: !announced)
  if current != nil { announced = true }
}
timer.resume()
// Exit (and drop the tap, which unmutes) when the parent closes our stdin.
Thread { var b = [UInt8](repeating: 0, count: 64); while read(0, &b, 64) > 0 {}; current?.stop(); exit(0) }.start()
dispatchMain()
