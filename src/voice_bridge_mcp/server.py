"""Voice bridge MCP server: drive an AI interview in Playwright WebKit (Safari engine) as a virtual candidate.

The page never touches real devices:
  * Microphone: a WebAudio graph that is silent until `say` plays TTS speech into it
    (macOS `say`, SAPI on Windows, espeak-ng on Linux).
  * Camera: a moving canvas.
  * Speakers: an OS process tap (proctap.swift: Core Audio, macOS 14.2+; winproctap.py: WASAPI process
    loopback, Windows 10 2004+; linproctap.py: a private PulseAudio/PipeWire null sink on Linux) captures ALL audio the browser plays
    (any site, any API) and mutes that browser at the OS level. Other apps keep their sound. `listen`
    reads from that stream. If the tap can't start, an in-page fallback captures WebRTC/element audio.

Tools: open_interview, say, speak, listen, status, click, fill, screenshot, eval_js, close.

Run (stdio MCP):  voice-bridge-mcp
The protocol layer is a minimal JSON-RPC 2.0 over newline-delimited stdio, per the MCP stdio transport.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import platform
import signal
import subprocess
import threading
import uuid
from collections import deque
import sys
import tempfile
import time
import wave
from pathlib import Path
from typing import Any

import numpy as np
from playwright.async_api import Browser, BrowserContext, Page, async_playwright

OUT_DIR = Path(tempfile.gettempdir()) / "voice_bridge"
OUT_DIR.mkdir(exist_ok=True)
HERE = Path(__file__).resolve().parent
TAP_SRC = HERE / "proctap.swift"
TAP_BIN = Path.home() / ".cache" / "voice_bridge" / "proctap"
IS_WIN = sys.platform == "win32"
IS_LINUX = sys.platform.startswith("linux")
DEFAULT_VOICE = "" if (IS_WIN or IS_LINUX) else "Samantha"
# Playwright's Linux WebKit has no WebRTC, so LiveKit can't connect there; its bundled Chromium works on amd64 and arm64.
DEFAULT_BROWSER = "chromium" if IS_LINUX else "webkit"
CHROMIUM_ARGS = ["--autoplay-policy=no-user-gesture-required", "--use-fake-ui-for-media-stream"]
CHROME_PROFILE = Path(os.environ.get("VOICE_BRIDGE_CHROME_PROFILE", Path.home() / ".cache" / "voice_bridge" / "chrome_profile"))
# listen: a 30 ms frame louder than VOICE_RMS_THRESHOLD counts as speech. Once speech has been heard, listen returns
# after DEFAULT_END_SILENCE_SECONDS of quiet instead of sleeping out its whole window (which kept a simulated candidate
# silent for ~10 s after short questions, long enough for an interviewer's "are you still there?" timeout).
VOICE_RMS_THRESHOLD = 0.01
VOICE_FRAME_SECONDS = 0.03
DEFAULT_END_SILENCE_SECONDS = 1.5
LISTEN_POLL_SECONDS = 0.2


def seconds_quiet_after_speech(samples: np.ndarray, rate: int) -> float | None:
    """Seconds of quiet after the last voiced frame of `samples`, or None if nothing in it was speech."""
    frame_length = int(rate * VOICE_FRAME_SECONDS)
    frame_count = len(samples) // frame_length if frame_length else 0
    if frame_count == 0:
        return None
    frames = samples[: frame_count * frame_length].reshape(frame_count, frame_length)
    voiced_frames = np.flatnonzero(np.sqrt(np.mean(frames ** 2, axis=1)) > VOICE_RMS_THRESHOLD)
    if len(voiced_frames) == 0:
        return None
    return (len(samples) - (voiced_frames[-1] + 1) * frame_length) / rate


class ProcTap:
    """Runs proctap for browser processes carrying our env tag; keeps a rolling buffer of mono float32."""

    MAX_SECONDS = 300

    def __init__(self, tag: str, root_pids: list[int] | None = None) -> None:
        if IS_WIN:
            # WASAPI process loopback of this server's process tree (every browser we launch is in it).
            cmd = [sys.executable, "-m", "voice_bridge_mcp.winproctap", str(os.getpid())]
        elif IS_LINUX:
            # Private null sink; the browser is launched with PULSE_SINK=sink_name(tag) so it plays only there.
            cmd = [sys.executable, "-m", "voice_bridge_mcp.linproctap", sink_name(tag), str(os.getpid())]
        else:
            if not TAP_BIN.exists() or TAP_BIN.stat().st_mtime < TAP_SRC.stat().st_mtime:
                TAP_BIN.parent.mkdir(parents=True, exist_ok=True)
                subprocess.run(["swiftc", "-O", str(TAP_SRC), "-o", str(TAP_BIN)], check=True, capture_output=True)
            cmd = [str(TAP_BIN), tag, *map(str, root_pids or [])]
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=open(OUT_DIR / "proctap.log", "ab"))
        self.rate = 0
        self.chunks: deque[np.ndarray] = deque()
        self.buffered = 0
        self.lock = threading.Lock()
        self.ready = threading.Event()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        out = self.proc.stdout
        assert out
        header = out.readline().decode().strip()  # "RATE <hz>", sent when the first tap is built
        if not header.startswith("RATE "):
            self.ready.set()
            return
        self.rate = int(header.split()[1])
        self.ready.set()
        rest = b""
        while chunk := out.read1(65536):
            rest += chunk
            n = len(rest) // 4 * 4
            a = np.frombuffer(rest[:n], dtype="<f4").copy()
            rest = rest[n:]
            with self.lock:
                self.chunks.append(a); self.buffered += len(a)
                while self.buffered > self.MAX_SECONDS * self.rate and len(self.chunks) > 1:
                    self.buffered -= len(self.chunks.popleft())

    def pull(self) -> tuple[np.ndarray, int]:
        with self.lock:
            a = np.concatenate(list(self.chunks)) if self.chunks else np.zeros(0, np.float32)
            self.chunks.clear(); self.buffered = 0
        return a, self.rate

    def alive(self) -> bool:
        return self.proc.poll() is None

    def stop(self) -> None:
        try:
            self.proc.stdin.close()  # helper drops the tap (unmuting) and exits
            self.proc.wait(timeout=3)
        except Exception:
            self.proc.kill()

def sink_name(tag: str) -> str:
    return f"voice_bridge_{tag[:12]}"


def _linux_tts(text: str, voice: str, rate_wpm: int) -> Path:
    """Linux stand-in for macOS `say`: espeak-ng (or espeak) writes a WAV. The page decodes any sample rate."""
    import shutil
    exe = shutil.which("espeak-ng") or shutil.which("espeak")
    if not exe:
        raise RuntimeError("Linux TTS needs espeak-ng (e.g. `sudo apt install espeak-ng`)")
    wav = OUT_DIR / f"say_{time.time_ns()}.wav"
    cmd = [exe, "-s", str(rate_wpm), "-w", str(wav), text]
    if not voice or subprocess.run(cmd[:1] + ["-v", voice] + cmd[1:], capture_output=True).returncode != 0:
        subprocess.run(cmd, check=True, capture_output=True)  # unknown voice name: default voice
    return wav


WIN_TTS_PS = r"""
Add-Type -AssemblyName System.Speech
$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
if ($env:VB_VOICE) { try { $s.SelectVoice($env:VB_VOICE) } catch { } }
$s.Rate = [int]$env:VB_RATE
$fmt = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(24000, [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen, [System.Speech.AudioFormat.AudioChannel]::Mono)
$s.SetOutputToWaveFile($env:VB_OUT, $fmt)
$s.Speak($env:VB_TEXT)
$s.Dispose()
"""


def _win_tts(text: str, voice: str, rate_wpm: int) -> Path:
    """Windows stand-in for macOS `say` + `afconvert`: SAPI (System.Speech) renders a 24 kHz mono WAV.
    Text and options travel in env vars so no quoting is needed. SAPI rate is -10..10, 0 ~ 175 wpm."""
    wav = OUT_DIR / f"say_{time.time_ns()}.wav"
    env = {**os.environ, "VB_TEXT": text, "VB_VOICE": voice or "", "VB_OUT": str(wav),
           "VB_RATE": str(max(-10, min(10, round((rate_wpm - 175) / 25))))}
    subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", WIN_TTS_PS], env=env, check=True,
                   capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return wav


INIT_JS = r"""
(() => {
  if (window.__sim) return;
  const sim = window.__sim = { gum: [], remoteTracks: 0, chunks: [], rate: 0, ours: new Set(), errors: [] };
  const AC = window.AudioContext || window.webkitAudioContext;

  // ---- Virtual speaker: ALL page audio is routed into one capture graph, never to the real output. ----
  // Sources: <audio>/<video> elements (YouTube, LiveKit's agent <audio>), page Web Audio, and remote WebRTC
  // tracks. The capture graph ends in a zero-gain sink, so it is silent; a rolling buffer keeps the samples
  // so the bridge can pull them any time.
  const MAX_BUFFER_S = 300;
  const origConnect = AudioNode.prototype.connect;
  let cap = null;
  function getCap() {
    if (cap) return cap;
    const ctx = new AC(); sim.ours.add(ctx); sim.rate = ctx.sampleRate;
    const mix = ctx.createGain();
    const proc = ctx.createScriptProcessor(4096, 1, 1);
    const sink = ctx.createGain(); sink.gain.value = 0;
    origConnect.call(mix, proc); origConnect.call(proc, sink); origConnect.call(sink, ctx.destination);
    proc.onaudioprocess = (e) => {
      sim.chunks.push(new Float32Array(e.inputBuffer.getChannelData(0)));
      const max = Math.ceil(MAX_BUFFER_S * ctx.sampleRate / 4096);
      if (sim.chunks.length > max) sim.chunks.splice(0, sim.chunks.length - max);
    };
    cap = { ctx, mix };
    return cap;
  }
  sim.sources = { elements: 0, webaudio: 0, webrtc: 0 };

  // Media elements: createMediaElementSource takes over the element's output, so it stops reaching the
  // speakers and plays only into the capture graph. Fallback when that fails: hard-mute the element.
  const mutedDesc = Object.getOwnPropertyDescriptor(HTMLMediaElement.prototype, 'muted');
  const volDesc = Object.getOwnPropertyDescriptor(HTMLMediaElement.prototype, 'volume');
  function tapElement(el) {
    if (window.__simOsTap || el.__simTapped) return;
    el.__simTapped = true;
    if (el.srcObject) {  // live streams (LiveKit agent audio) are already captured from the peer connection
      el.__simHardMute = true; mutedDesc.set.call(el, true); volDesc.set.call(el, 0); return;
    }
    try {
      const c = getCap();
      const src = c.ctx.createMediaElementSource(el);
      origConnect.call(src, c.mix);
      sim.sources.elements += 1;
      if (c.ctx.state !== 'running') c.ctx.resume().catch(() => {});
    } catch (e) {
      el.__simHardMute = true; mutedDesc.set.call(el, true); volDesc.set.call(el, 0);
      sim.errors.push('element tap failed, muted instead: ' + e);
    }
  }
  Object.defineProperty(HTMLMediaElement.prototype, 'muted', { configurable: true,
    get() { return mutedDesc.get.call(this); },
    set(v) { mutedDesc.set.call(this, this.__simHardMute ? true : v); } });
  const origPlay = HTMLMediaElement.prototype.play;
  HTMLMediaElement.prototype.play = function (...a) { tapElement(this); return origPlay.apply(this, a); };
  ['play', 'playing', 'loadedmetadata'].forEach(ev =>
    document.addEventListener(ev, e => { if (e.target instanceof HTMLMediaElement) tapElement(e.target); }, true));

  // Page Web Audio: anything aimed at a page AudioContext's speakers goes to a stream instead, which feeds
  // the capture graph. Nothing reaches the real destination.
  AudioNode.prototype.connect = function (target, ...rest) {
    if (!window.__simOsTap && target instanceof AudioDestinationNode && !sim.ours.has(target.context)) {
      const ctx = target.context;
      if (!ctx.__simTap) {
        ctx.__simTap = ctx.createMediaStreamDestination();
        try {
          const c = getCap();
          origConnect.call(c.ctx.createMediaStreamSource(ctx.__simTap.stream), c.mix);
          sim.sources.webaudio += 1;
        } catch (e) { sim.errors.push('webaudio tap: ' + e); }
      }
      return origConnect.call(this, ctx.__simTap, ...rest);
    }
    return origConnect.call(this, target, ...rest);
  };

  // ---- Microphone: comfort noise (~-60 dBFS) plus whatever __simSpeak plays into it. ----
  // A real mic never sends digital zero; pure silence lets Opus DTX starve the publisher and
  // LiveKit then reports 'connection quality lost' and forces a full reconnect.
  const COMFORT_NOISE_AMPLITUDE = 0.001;  // ~-60 dBFS: quiet room; above ~-45 dBFS may trip the agent's VAD
  const COMFORT_NOISE_SECONDS = 2;
  let mic = null;
  function micGraph() {
    if (mic) return mic;
    const ctx = new AC(); sim.ours.add(ctx);
    const gain = ctx.createGain(); const dest = ctx.createMediaStreamDestination();
    origConnect.call(gain, dest);
    const noiseBuffer = ctx.createBuffer(1, ctx.sampleRate * COMFORT_NOISE_SECONDS, ctx.sampleRate);
    const noiseSamples = noiseBuffer.getChannelData(0);
    for (let sampleIndex = 0; sampleIndex < noiseSamples.length; sampleIndex++) {
      noiseSamples[sampleIndex] = (Math.random() * 2 - 1) * COMFORT_NOISE_AMPLITUDE;
    }
    const noiseSource = ctx.createBufferSource();
    noiseSource.buffer = noiseBuffer; noiseSource.loop = true;
    origConnect.call(noiseSource, gain); noiseSource.start();
    const canvas = document.createElement('canvas'); canvas.width = 640; canvas.height = 480;
    const g = canvas.getContext('2d'); let t = 0;
    setInterval(() => { t++; g.fillStyle = `hsl(${t % 360},50%,40%)`; g.fillRect(0, 0, 640, 480);
      g.fillStyle = '#fff'; g.font = '36px sans-serif'; g.fillText('virtual candidate ' + t, 40, 240); }, 66);
    mic = { ctx, gain, dest, video: canvas.captureStream(15).getVideoTracks()[0] };
    return mic;
  }
  window.__simSpeak = async (b64) => {
    const m = micGraph();
    if (m.ctx.state !== 'running') { try { await m.ctx.resume(); } catch (e) { sim.errors.push('mic resume: ' + e); } }
    const bytes = Uint8Array.from(atob(b64), c => c.charCodeAt(0));
    const buf = await m.ctx.decodeAudioData(bytes.buffer);
    const src = m.ctx.createBufferSource(); src.buffer = buf; origConnect.call(src, m.gain); src.start();
    return { seconds: buf.duration, ctx: m.ctx.state };
  };
  const md = navigator.mediaDevices;
  // Plain assignment is silently ignored in WebKit, so define the overrides on the prototype.
  const def = (name, fn) => {
    try { Object.defineProperty(MediaDevices.prototype, name, { value: fn, writable: true, configurable: true }); } catch (e) { sim.errors.push('define ' + name + ': ' + e); }
  };
  def('getUserMedia', async (c) => {
    sim.gum.push(JSON.stringify(c || {}));
    const m = micGraph();
    // Resume now, not only on first speak: a suspended context emits no frames at all.
    if (m.ctx.state !== 'running') m.ctx.resume().catch(error => sim.errors.push('mic resume: ' + error));
    const tracks = [];
    if (!c || c.audio) tracks.push(m.dest.stream.getAudioTracks()[0].clone());
    if (c && c.video) tracks.push(m.video.clone());
    return new MediaStream(tracks);
  });
  def('enumerateDevices', async () => [
    { deviceId: 'virtual-mic', kind: 'audioinput', label: 'Virtual Mic', groupId: 'virtual' },
    { deviceId: 'virtual-cam', kind: 'videoinput', label: 'Virtual Cam', groupId: 'virtual' },
    { deviceId: 'default', kind: 'audiooutput', label: 'Virtual Speaker', groupId: 'virtual-out' },
  ].map(d => ({ ...d, toJSON() { return d; } })));
  if (window.Permissions && navigator.permissions) {
    const q = Permissions.prototype.query;
    Object.defineProperty(Permissions.prototype, 'query', { configurable: true, writable: true, value: function (d) {
      return (d && (d.name === 'microphone' || d.name === 'camera'))
        ? Promise.resolve({ state: 'granted', name: d.name, onchange: null,
            addEventListener() {}, removeEventListener() {}, dispatchEvent() { return false; } })
        : q.call(this, d);
    } });
  }

  // ---- Remote WebRTC tracks (agent audio) also feed the capture graph. ----
  // Elements playing these via srcObject are muted instead of tapped, so nothing is captured twice.
  function capture(track) {
    const c = getCap();
    const src = c.ctx.createMediaStreamSource(new MediaStream([track]));
    origConnect.call(src, c.mix);
    // Chrome only feeds a remote WebRTC track into WebAudio while a media element is consuming it.
    try { const a = new Audio(); a.__simTapped = true; a.srcObject = new MediaStream([track]);
          mutedDesc.set.call(a, true); origPlay.call(a).catch(() => {}); (sim.sinks = sim.sinks || []).push(a); } catch (e) {}
    sim.remoteTracks += 1; sim.sources.webrtc += 1;
    if (c.ctx.state !== 'running') c.ctx.resume().catch(e => sim.errors.push('cap resume: ' + e));
  }
  const PC = window.RTCPeerConnection;
  window.RTCPeerConnection = function (...args) {
    const pc = new PC(...args);
    (sim.pcs = sim.pcs || []).push(pc);
    pc.addEventListener('track', (e) => { if (e.track.kind === 'audio') { try { capture(e.track); } catch (err) { sim.errors.push('capture: ' + err); } } });
    return pc;
  };
  window.RTCPeerConnection.prototype = PC.prototype;
  Object.setPrototypeOf(window.RTCPeerConnection, PC);

  // ---- speechSynthesis: the real API plays straight to the OS speaker and exposes no stream, so it can't
  // feed a mic. Instead, speak() is redirected: the bridge renders the utterance with OS TTS (the same
  // system voices WebKit uses) and plays it into the virtual mic. Utterance start/end events still fire.
  // __simTTS (a Playwright binding) may be attached after this script runs, so it is looked up at call time.
  if (window.speechSynthesis) {
    const ss = window.speechSynthesis;
    const queue = []; let current = null;
    const fire = (u, type, extra) => {
      let ev; try { ev = new SpeechSynthesisEvent(type, { utterance: u, ...(extra || {}) }); } catch (e) { ev = new Event(type); }
      try { u.dispatchEvent(ev); } catch (e) {}
    };
    async function next() {
      if (current || !queue.length) return;
      const u = current = queue.shift();
      try {
        const b64 = await window.__simTTS(String(u.text || ''), u.voice ? u.voice.name : '', u.lang || '',
                                           Number(u.rate) || 1);
        const r = await window.__simSpeak(b64);
        fire(u, 'start');
        await new Promise(res => { u.__simTimer = setTimeout(res, r.seconds * 1000); u.__simDone = res; });
        fire(u, 'end', { elapsedTime: r.seconds * 1000 });
      } catch (e) { sim.errors.push('speechSynthesis: ' + e); fire(u, 'error', { error: 'synthesis-failed' }); }
      current = null; next();
    }
    // Like MediaDevices, WebKit ignores overrides on the instance, so patch the prototype.
    const proto = Object.getPrototypeOf(ss);
    const defSS = (name, desc) => {
      try { Object.defineProperty(proto, name, { configurable: true, ...desc }); } catch (e) { sim.errors.push('define speechSynthesis.' + name + ': ' + e); }
    };
    defSS('speak', { writable: true, value: (u) => { queue.push(u); next(); } });
    defSS('cancel', { writable: true, value: () => { queue.length = 0; if (current && current.__simDone) { clearTimeout(current.__simTimer); current.__simDone(); } } });
    defSS('speaking', { get: () => !!current });
    defSS('pending', { get: () => queue.length > 0 });
  }

  window.__simResume = async () => {
    for (const c of sim.ours) { if (c.state !== 'running') { try { await c.resume(); } catch (e) {} } }
    return [...sim.ours].map(c => c.state);
  };
  window.__simPull = () => {
    const n = sim.chunks.reduce((a, c) => a + c.length, 0);
    const out = new Int16Array(n); let o = 0;
    for (const c of sim.chunks) { for (let i = 0; i < c.length; i++) { const v = Math.max(-1, Math.min(1, c[i])); out[o++] = v * 32767; } }
    sim.chunks = [];
    let s = ''; const b = new Uint8Array(out.buffer);
    for (let i = 0; i < b.length; i += 0x8000) s += String.fromCharCode.apply(null, b.subarray(i, i + 0x8000));
    return { b64: btoa(s), rate: sim.rate };
  };
})();
"""


class Bridge:
    def __init__(self) -> None:
        self.pw = None
        self.browser: Browser | None = None
        self.context: BrowserContext | None = None
        self.page: Page | None = None
        self.whisper = None
        self.whisper_warmup: asyncio.Future | None = None
        self.whisper_lock = threading.Lock()
        self.log_lines: list[str] = []
        self.tap: ProcTap | None = None

    async def _gesture(self) -> None:
        # WebKit only lets AudioContexts run after a user gesture; click an empty corner.
        assert self.page
        await self.page.mouse.click(2, 2)
        await self.page.evaluate("window.__simResume && window.__simResume()")

    async def _launch_bundled(self, engine_name: str, **launch_options: object) -> None:
        """Launch one of Playwright's bundled browsers, downloading it on first use."""
        engine = getattr(self.pw, engine_name)
        try:
            self.browser = await engine.launch(**launch_options)
        except Exception as error:
            if "Executable doesn't exist" not in str(error):
                raise
            await asyncio.to_thread(subprocess.run, [sys.executable, "-m", "playwright", "install", engine_name],
                                    check=True, capture_output=True)
            self.browser = await engine.launch(**launch_options)

    async def open_interview(self, url: str, headless: bool = True, browser: str | None = None) -> dict:
        """browser="webkit" (Playwright WebKit, default on macOS/Windows), "chromium" (Playwright's bundled Chromium,
        default on Linux, where WebKit has no WebRTC) or "chrome" (installed Google Chrome with a persistent profile
        at CHROME_PROFILE, so a Google sign-in survives restarts; needed for Google Meet)."""
        browser = browser or DEFAULT_BROWSER
        await self.close()
        self.pw = await async_playwright().start()
        tag = uuid.uuid4().hex
        env = {**os.environ, "VOICE_BRIDGE_TAG": tag}
        self.tap = None
        if IS_LINUX:
            # The sink must exist before the browser opens audio streams, so start the tap first.
            env["PULSE_SINK"] = sink_name(tag)
            try:
                self.tap = ProcTap(tag)
                await asyncio.to_thread(self.tap.ready.wait, 5)
                if not self.tap.rate:
                    raise RuntimeError("linproctap failed (needs pactl/parec, see proctap.log)")
            except Exception as e:
                self.log_lines.append(f"proctap unavailable, using in-page capture: {e!r}")
                if self.tap:
                    self.tap.stop()
                self.tap = None
                env.pop("PULSE_SINK")
        if browser == "chrome":
            CHROME_PROFILE.mkdir(parents=True, exist_ok=True)
            self.context = await self.pw.chromium.launch_persistent_context(
                str(CHROME_PROFILE), channel="chrome", headless=headless, env=env,
                ignore_default_args=["--enable-automation"], args=["--disable-blink-features=AutomationControlled"],
                viewport={"width": 1440, "height": 900})
            # Chrome's audio helper doesn't keep the env tag, so the tap also matches the browser's process tree.
            out = "" if (IS_WIN or IS_LINUX) else subprocess.run(["pgrep", "-f", f"MacOS/Google Chrome .*{CHROME_PROFILE}"], capture_output=True, text=True).stdout
            roots = [int(x) for x in out.split()]
        elif browser == "chromium":
            await self._launch_bundled("chromium", headless=headless, env=env, args=CHROMIUM_ARGS)
            self.context = await self.browser.new_context(viewport={"width": 1440, "height": 900},
                                                          permissions=["microphone", "camera"])
            roots = []
        elif browser == "webkit":
            await self._launch_bundled("webkit", headless=headless, env=env)
            self.context = await self.browser.new_context(viewport={"width": 1440, "height": 900})
            roots = []
        else:
            raise ValueError(f"unknown browser {browser!r}: use webkit, chromium or chrome")
        if not IS_LINUX:
            try:
                self.tap = ProcTap(tag, roots)
            except Exception as e:
                self.log_lines.append(f"proctap unavailable, using in-page capture: {e!r}")
                self.tap = None
        await self.context.expose_binding("__simTTS", self._tts_binding)
        # With the OS tap running, pages play normally (the tap mutes and records them).
        await self.context.add_init_script(("window.__simOsTap = true;\n" if self.tap else "") + INIT_JS)
        self.page = self.context.pages[0] if self.context.pages else await self.context.new_page()
        self.page.on("console", lambda m: self.log_lines.append(f"{m.type}: {m.text[:300]}") if m.type in ("error", "warning") else None)
        # Load the speech model now, while the page joins, so the first listen doesn't spend ~5-11 s on it.
        self.whisper_warmup = asyncio.get_running_loop().run_in_executor(None, self._load_model)
        await self.page.goto(url, wait_until="domcontentloaded", timeout=120000)
        await asyncio.sleep(3)
        return await self.status()

    async def fill(self, text: str, label: str = "") -> dict:
        """Type into a text field (by label/placeholder, else the first visible textbox)."""
        assert self.page, "call open_interview first"
        loc = self.page.get_by_label(label).first if label else self.page.get_by_role("textbox").first
        if label and await loc.count() == 0:
            loc = self.page.get_by_placeholder(label).first
        await loc.fill(text, timeout=5000)
        return {"filled": text}

    @staticmethod
    def _tts_b64(text: str, voice: str = DEFAULT_VOICE, rate_wpm: int = 175) -> str:
        if IS_LINUX:
            return base64.b64encode(_linux_tts(text, voice, rate_wpm).read_bytes()).decode()
        if IS_WIN:
            return base64.b64encode(_win_tts(text, voice, rate_wpm).read_bytes()).decode()
        voice = voice or "Samantha"
        aiff = OUT_DIR / f"say_{time.time_ns()}.aiff"
        wav = aiff.with_suffix(".wav")
        cmd = ["say", "-r", str(rate_wpm), "-o", str(aiff), text]
        if subprocess.run(cmd[:1] + ["-v", voice] + cmd[1:], capture_output=True).returncode != 0:
            subprocess.run(cmd, check=True, capture_output=True)  # unknown voice name: system default voice
        subprocess.run(["afconvert", "-f", "WAVE", "-d", "LEI16@24000", "-c", "1", str(aiff), str(wav)], check=True)
        return base64.b64encode(wav.read_bytes()).decode()

    async def _tts_binding(self, _source: Any, text: str, voice: str, lang: str, rate: float) -> str:
        # Called by the page's patched speechSynthesis.speak(). Utterance rate 1.0 ~ 175 wpm.
        wpm = int(max(80, min(500, 175 * (rate or 1))))
        return await asyncio.to_thread(self._tts_b64, text, voice or DEFAULT_VOICE, wpm)

    async def say(self, text: str, voice: str = DEFAULT_VOICE, rate_wpm: int = 175) -> dict:
        assert self.page, "call open_interview first"
        b64 = await asyncio.to_thread(self._tts_b64, text, voice, rate_wpm)
        await self._gesture()
        res = await self.page.evaluate("b => window.__simSpeak(b)", b64)
        return {"spoken": text, **res}

    async def speak(self, text: str, voice: str = "", rate: float = 1.0, wait: bool = True) -> dict:
        """Speak via the page's own window.speechSynthesis API; audio lands in the virtual mic."""
        assert self.page, "call open_interview first"
        await self._gesture()
        return await self.page.evaluate("""async ([text, voice, rate, wait]) => {
            const u = new SpeechSynthesisUtterance(text);
            u.rate = rate;
            if (voice) { const v = speechSynthesis.getVoices().find(v => v.name === voice); if (v) u.voice = v; }
            const t0 = performance.now();
            const done = new Promise(res => { u.onend = () => res('end'); u.onerror = (e) => res('error: ' + (e.error || e)); });
            speechSynthesis.speak(u);
            const result = wait ? await done : 'queued';
            return { spoken: text, via: 'speechSynthesis -> virtual mic', result, seconds: (performance.now() - t0) / 1000 };
        }""", [text, voice, rate, wait])

    def _load_model(self) -> None:
        # open_interview's warm-up and listen can both get here at once; load the model only once.
        with self.whisper_lock:
            if self.whisper is None:
                from faster_whisper import WhisperModel
                self.whisper = WhisperModel("tiny.en", device="cpu", compute_type="int8")

    def _transcribe(self, path: Path) -> str:
        self._load_model()
        # Feed 16 kHz float samples directly; the bundled PyAV can't open WAV paths in this environment.
        with wave.open(str(path)) as w:
            rate = w.getframerate()
            a = np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32) / 32768
        a = np.interp(np.arange(0, len(a), rate / 16000), np.arange(len(a)), a).astype(np.float32)
        segments, _ = self.whisper.transcribe(a, vad_filter=True)
        return " ".join(s.text.strip() for s in segments)

    async def _pull_playback(self) -> tuple[np.ndarray, int, str]:
        """Everything the page played since the last pull, as mono float32 samples."""
        if self.tap and self.tap.alive():
            samples, rate = self.tap.pull()
            return samples.astype(np.float32, copy=False), rate or 48000, "os_process_tap"
        pulled = await self.page.evaluate("window.__simPull()")
        pcm = np.frombuffer(base64.b64decode(pulled["b64"]), dtype=np.int16)
        return pcm.astype(np.float32) / 32768, int(pulled["rate"] or 48000), "in_page"

    async def listen(self, seconds: float = 8, transcribe: bool = True,
                     end_silence_seconds: float = DEFAULT_END_SILENCE_SECONDS) -> dict:
        """Wait up to `seconds`; return early once the page has spoken and then been quiet for `end_silence_seconds`
        (0 = always wait the full time)."""
        assert self.page, "call open_interview first"
        # Load the speech model in parallel with capture so the first call stays under the client timeout.
        warm = asyncio.get_running_loop().run_in_executor(None, self._load_model) if transcribe else None
        await self._gesture()
        loop = asyncio.get_running_loop()
        started_at = loop.time()
        deadline = started_at + seconds
        pieces: list[np.ndarray] = []
        rate, source, ended_by = 48000, "in_page", "timeout"
        while True:
            await asyncio.sleep(max(0.0, min(LISTEN_POLL_SECONDS, deadline - loop.time())))
            samples, rate, source = await self._pull_playback()
            pieces.append(samples)
            if end_silence_seconds > 0:
                quiet_seconds = seconds_quiet_after_speech(np.concatenate(pieces), rate)
                if quiet_seconds is not None and quiet_seconds >= end_silence_seconds:
                    ended_by = "end_of_speech"
                    break
            if loop.time() >= deadline:
                break
        playback = np.concatenate(pieces)
        pcm = (np.clip(playback, -1, 1) * 32767).astype(np.int16)
        out: dict[str, Any] = {"source": source, "captured_seconds": round(len(pcm) / rate, 2) if rate else 0,
                               "ended_by": ended_by, "waited_seconds": round(loop.time() - started_at, 2)}
        if len(pcm) == 0:
            out["heard"] = False
            out["note"] = "no audio captured yet (page hasn't played anything)"
            return out
        f = pcm.astype(np.float32) / 32768
        frame = int(rate * VOICE_FRAME_SECONDS)
        rms = np.sqrt(np.mean(f[: len(f) // frame * frame].reshape(-1, frame) ** 2, axis=1)) if len(f) >= frame else np.array([0.0])
        voiced = float(np.mean(rms > VOICE_RMS_THRESHOLD))
        wav = OUT_DIR / f"agent_{int(time.time() * 1000)}.wav"
        with wave.open(str(wav), "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate); w.writeframes(pcm.tobytes())
        # Judge by voiced seconds, not ratio: a short reply in a long buffer is still speech.
        voiced_s = voiced * len(f) / rate
        out.update({"heard": voiced > 0.02 or voiced_s > 0.5, "voiced_seconds": round(voiced_s, 2), "voiced_ratio": round(voiced, 3), "peak": round(float(np.max(np.abs(f))), 3), "wav": str(wav)})
        if transcribe and out["heard"]:
            await warm
            out["transcript"] = await asyncio.get_running_loop().run_in_executor(None, self._transcribe, wav)
        return out

    async def status(self) -> dict:
        assert self.page, "call open_interview first"
        sim = await self.page.evaluate("""() => ({
            gumCalls: window.__sim ? window.__sim.gum : null,
            remoteAudioTracks: window.__sim ? window.__sim.remoteTracks : null,
            audioContexts: window.__sim ? [...window.__sim.ours].map(c => c.state) : null,
            bufferedChunks: window.__sim ? window.__sim.chunks.length : null,
            errors: window.__sim ? window.__sim.errors.slice(-5) : null,
        })""")
        buttons = []
        for b in await self.page.get_by_role("button").all():
            try:
                if await b.is_visible():
                    t = (await b.inner_text(timeout=300)).strip()
                    if t:
                        buttons.append(t[:40])
            except Exception:
                pass
        body = (await self.page.inner_text("body"))[:600]
        return {"url": self.page.url, **sim, "visible_buttons": buttons[:25], "page_text": body, "console": self.log_lines[-8:]}

    async def click(self, text: str) -> dict:
        assert self.page, "call open_interview first"
        loc = self.page.get_by_role("button", name=text).first
        if await loc.count() == 0:
            loc = self.page.get_by_text(text, exact=False).first
        await loc.click(timeout=5000)
        await asyncio.sleep(1.5)
        return await self.status()

    async def screenshot(self) -> dict:
        assert self.page, "call open_interview first"
        p = OUT_DIR / f"shot_{int(time.time() * 1000)}.png"
        await self.page.screenshot(path=str(p))
        return {"path": str(p)}

    async def eval_js(self, expression: str) -> dict:
        assert self.page, "call open_interview first"
        return {"result": await self.page.evaluate(expression)}

    async def close(self) -> dict:
        if self.browser:
            await self.browser.close()
        elif self.context:
            await self.context.close()
        if self.pw:
            await self.pw.stop()
        if self.tap:
            self.tap.stop()
        self.pw = self.browser = self.context = self.page = self.tap = None
        return {"closed": True}


TOOLS = [
    {"name": "open_interview", "description": "Open any URL in a Playwright browser with a virtual mic/camera; the browser's audio is muted at the OS level and recorded for listen.",
     "inputSchema": {"type": "object", "properties": {"url": {"type": "string"}, "headless": {"type": "boolean", "default": True},
         "browser": {"type": "string", "enum": ["webkit", "chromium", "chrome"], "description": "Default: webkit on macOS/Windows, chromium on Linux (Linux WebKit has no WebRTC). chromium = Playwright's bundled Chromium. chrome = installed Google Chrome with a persistent profile (sign in once); use for Google Meet"}}, "required": ["url"]}},
    {"name": "say", "description": "Speak text into the virtual microphone (macOS `say` / Windows SAPI).",
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}, "voice": {"type": "string"}, "rate_wpm": {"type": "integer"}}, "required": ["text"]}},
    {"name": "speak", "description": "Speak text with the page's window.speechSynthesis API, redirected into the virtual microphone (the page itself calling speechSynthesis.speak is redirected the same way).",
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}, "voice": {"type": "string", "description": "speechSynthesis voice name, e.g. Samantha"}, "rate": {"type": "number", "default": 1.0}, "wait": {"type": "boolean", "default": True}}, "required": ["text"]}},
    {"name": "listen", "description": "Return all audio the browser played since the last listen (any site): whether speech was heard, a WAV path, and a transcript. Waits up to `seconds`, but returns as soon as the page has spoken and then gone quiet for `end_silence_seconds` (ended_by says which); call it again if the speaker was only pausing.",
     "inputSchema": {"type": "object", "properties": {"seconds": {"type": "number", "default": 8, "description": "Longest wait"}, "transcribe": {"type": "boolean", "default": True},
         "end_silence_seconds": {"type": "number", "default": DEFAULT_END_SILENCE_SECONDS, "description": "Quiet after speech that ends the wait; 0 = always wait the full `seconds`"}}}},
    {"name": "status", "description": "Mic/capture state, visible buttons and page text.", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "click", "description": "Click a button or text on the page.",
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}},
    {"name": "fill", "description": "Type text into a field, by label or placeholder (default: first textbox).",
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}, "label": {"type": "string"}}, "required": ["text"]}},
    {"name": "screenshot", "description": "Save a screenshot and return its path.", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "eval_js", "description": "Evaluate a JS expression in the page (debugging).",
     "inputSchema": {"type": "object", "properties": {"expression": {"type": "string"}}, "required": ["expression"]}},
    {"name": "close", "description": "Close the browser.", "inputSchema": {"type": "object", "properties": {}}},
]


IDLE_SECONDS = float(os.environ.get("VOICE_BRIDGE_IDLE_SECONDS", "600"))


def kill_orphan_taps() -> None:
    """proctap helpers whose server died (reparented to launchd) keep the macOS recording indicator on.
    On Windows and Linux the helper exits by itself when the server (its root pid) goes away."""
    if IS_WIN or IS_LINUX:
        return
    out = subprocess.run(["ps", "-Ao", "pid=,ppid=,comm="], capture_output=True, text=True).stdout
    for row in out.splitlines():
        parts = row.split(None, 2)
        if len(parts) == 3 and parts[1] == "1" and parts[2].endswith(str(TAP_BIN)):
            try:
                os.kill(int(parts[0]), signal.SIGTERM)
            except OSError:
                pass


async def serve() -> None:
    kill_orphan_taps()
    bridge = Bridge()
    loop = asyncio.get_running_loop()
    last_call = loop.time()
    busy = 0

    # Stop the tap and browser on SIGTERM/SIGINT/SIGHUP too, not only on clean stdin EOF.
    def on_signal() -> None:
        if bridge.tap:
            bridge.tap.stop()
        os._exit(0)
    for sig in (signal.SIGTERM, signal.SIGINT, getattr(signal, "SIGHUP", None)):
        if sig is None:
            continue
        try:
            loop.add_signal_handler(sig, on_signal)
        except NotImplementedError:  # Windows event loops: plain handlers instead
            signal.signal(sig, lambda *_: on_signal())

    # Close an abandoned session so the audio tap (and the recording indicator) does not linger.
    async def idle_watch() -> None:
        while True:
            await asyncio.sleep(15)
            if bridge.page and not busy and IDLE_SECONDS > 0 and loop.time() - last_call > IDLE_SECONDS:
                bridge.log_lines.append(f"auto-closed after {IDLE_SECONDS:.0f}s idle")
                await bridge.close()
    asyncio.create_task(idle_watch())

    def send(msg: dict) -> None:
        sys.stdout.write(json.dumps(msg) + "\n")
        sys.stdout.flush()

    while True:
        line = await loop.run_in_executor(None, sys.stdin.readline)
        if not line:
            break
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        mid, method, params = req.get("id"), req.get("method"), req.get("params") or {}
        if mid is None:
            continue  # notifications (e.g. notifications/initialized)
        try:
            if method == "initialize":
                result = {"protocolVersion": params.get("protocolVersion", "2024-11-05"), "capabilities": {"tools": {}},
                          "serverInfo": {"name": "voice-bridge", "version": "0.1.0"}}
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                if params.get("name") not in {t["name"] for t in TOOLS}:
                    raise ValueError(f"unknown tool {params.get('name')}")
                fn = getattr(bridge, params["name"])
                busy += 1
                try:
                    data = await fn(**(params.get("arguments") or {}))
                finally:
                    busy -= 1
                    last_call = loop.time()
                result = {"content": [{"type": "text", "text": json.dumps(data, indent=1)}]}
            elif method == "ping":
                result = {}
            else:
                send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"unknown method {method}"}})
                continue
            send({"jsonrpc": "2.0", "id": mid, "result": result})
        except Exception as e:  # tool errors are returned to the caller, not raised
            send({"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": f"error: {e!r}"}], "isError": True}})
    await bridge.close()


def main() -> None:
    if IS_WIN:
        if sys.getwindowsversion().build < 19041:
            sys.exit("voice-bridge-mcp needs Windows 10 2004+ (build 19041) for WASAPI process loopback.")
    elif IS_LINUX:
        pass  # needs PulseAudio or PipeWire (pipewire-pulse) for the tap, espeak-ng for TTS; both degrade gracefully
    elif sys.platform != "darwin":
        sys.exit("voice-bridge-mcp runs on macOS 14.2+, Windows 10 2004+, or Linux.")
    else:
        main_mac_check()
    if "--install-browser" in sys.argv:
        subprocess.run([sys.executable, "-m", "playwright", "install", DEFAULT_BROWSER], check=True)
        return
    asyncio.run(serve())


def main_mac_check() -> None:
    major, minor = (int(x) for x in (platform.mac_ver()[0].split(".") + ["0"])[:2])
    if (major, minor) < (14, 2):
        sys.exit(f"voice-bridge-mcp needs macOS 14.2+ (found {platform.mac_ver()[0]}).")


if __name__ == "__main__":
    main()
