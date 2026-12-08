"""Headless WebKit (Safari engine) end-to-end check of the LiveKit WebRTC telemetry hook.

Joins an AI interview link with mock camera/mic, optionally adds HTTP latency to every request,
captures the `livekit_webrtc_stats` / `livekit_visibility_changed` payloads the frontend posts to
/vslog, and reports which of the new fields arrived plus payload sizes and main-thread cost.

Note: Playwright's request routing only delays HTTP(S). WebRTC media runs over UDP/TCP and is not
shaped by this script; use OS-level shaping (dnctl/pfctl) for media latency.

Usage: python sim.py --url '<interview link>' [--latency-ms 150] [--minutes 3] [--out out_dir]
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import re
import time
from pathlib import Path

from playwright.async_api import Page, Request, Route, async_playwright

NEW_TRACK_FIELDS = [
    "silentConcealedSamples", "packetsDiscarded", "jitterBufferTargetDelay", "jitterBufferMinimumDelay",
    "insertedSamplesForDeceleration", "removedSamplesForAcceleration", "fecPacketsReceived",
    "fecPacketsDiscarded", "lastPacketReceivedTimestamp", "nackReported", "codec", "codecFmtp",
    "playout_totalSamplesDuration", "playout_synthesizedSamplesDuration", "keyFramesEncoded",
    "framesEncoded", "totalEncodeTime", "totalPacketSendDelay", "qualityLimitedCpuS",
    "qualityLimitedBandwidthS", "stunRequestsSent", "stunResponsesReceived", "consentRequestsSent", "turnUrl",
]
NEW_ROW_FIELDS = [
    "serverEdition", "serverRegion", "serverNodeId", "serverVersion", "netEffectiveType", "netDownlinkMbps",
    "netRttMs", "cpuPressure", "longTaskCount", "longTaskMs",
]

# Buttons the landing / health-check flow may show, tried in order on every pass.
ADVANCE_BUTTONS = re.compile(
    r"^(start|begin|continue|next|join|i agree|agree|accept|allow|get started|proceed|start interview|"
    r"join interview|i'm ready|ready|ok|got it|skip|rejoin)",
    re.I,
)


def fake_media_script(wav: Path) -> str:
    """Replace getUserMedia so the mic plays a looped speech clip and the camera is a moving canvas.

    WebKit's built-in mock mic is near-silent, so the agent never hears the candidate. Looping real speech
    makes the agent respond, which exercises inbound audio stats and the full turn-taking path.
    """
    b64 = base64.b64encode(wav.read_bytes()).decode()
    return """
(() => {
  const b64 = '%s';
  let shared = null;
  async function build() {
    if (shared) return shared;
    const ctx = new (window.AudioContext || window.webkitAudioContext)();
    const bytes = Uint8Array.from(atob(b64), c => c.charCodeAt(0));
    const buf = await ctx.decodeAudioData(bytes.buffer);
    const src = ctx.createBufferSource();
    src.buffer = buf; src.loop = true;
    const dest = ctx.createMediaStreamDestination();
    src.connect(dest); src.start();
    if (ctx.state !== 'running') { try { await ctx.resume(); } catch (e) {} }
    // getUserMedia often runs on page load, before any user gesture, so the context starts suspended and
    // the mic would stay silent. Resume on every interaction and keep retrying until it runs.
    const kick = () => { if (ctx.state !== 'running') ctx.resume().catch(() => {}); };
    ['click', 'pointerdown', 'keydown', 'touchstart'].forEach(e => document.addEventListener(e, kick, true));
    setInterval(kick, 1000);
    const an = ctx.createAnalyser(); src.connect(an);
    const probe = new Float32Array(an.fftSize);
    setInterval(() => { an.getFloatTimeDomainData(probe); let p = 0; for (const v of probe) p = Math.max(p, Math.abs(v));
      console.log('[sim-mic] ctx=' + ctx.state + ' peak=' + p.toFixed(3)); }, 10000);
    const canvas = document.createElement('canvas');
    canvas.width = 640; canvas.height = 480;
    const g = canvas.getContext('2d');
    let t = 0;
    setInterval(() => { t++; g.fillStyle = `hsl(${t %% 360},60%%,50%%)`; g.fillRect(0,0,640,480);
      g.fillStyle = '#fff'; g.font = '40px sans-serif'; g.fillText('sim ' + t, 40 + (t %% 400), 240); }, 66);
    const video = canvas.captureStream(15).getVideoTracks()[0];
    shared = { audio: dest.stream.getAudioTracks()[0], video };
    return shared;
  }
  const md = navigator.mediaDevices;
  // The app asks permissions.query first and shows its own "Allow" step on 'prompt'; report granted.
  if (navigator.permissions && navigator.permissions.query) {
    const q = navigator.permissions.query.bind(navigator.permissions);
    navigator.permissions.query = (d) => (d && (d.name === 'microphone' || d.name === 'camera'))
      ? Promise.resolve({ state: 'granted', name: d.name, onchange: null,
          addEventListener() {}, removeEventListener() {}, dispatchEvent() { return false; } })
      : q(d);
  }
  md.getUserMedia = async (c) => {
    console.log('[sim-mic] getUserMedia ' + JSON.stringify(c));
    const s = await build();
    const tracks = [];
    if (!c || c.audio) tracks.push(s.audio.clone());
    if (c && c.video) tracks.push(s.video.clone());
    return new MediaStream(tracks);
  };
  md.enumerateDevices = async () => [
    { deviceId: 'sim-mic', kind: 'audioinput', label: 'Sim Mic', groupId: 'sim' },
    { deviceId: 'sim-cam', kind: 'videoinput', label: 'Sim Cam', groupId: 'sim' },
    { deviceId: 'default', kind: 'audiooutput', label: 'Sim Speaker', groupId: 'sim-out' },
  ].map(d => ({ ...d, toJSON() { return d; } }));
})();
""" % b64


def parse_event(req: Request) -> tuple[str, dict] | None:
    if req.method != "POST" or "log" not in req.url:
        return None
    try:
        body = req.post_data_json
    except Exception:
        return None
    if not isinstance(body, dict):
        return None
    event = body.get("event")
    data = body.get("data_json")
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except Exception:
            data = {}
    return (event, data or {}) if event else None


async def click_through(page: Page, seconds: int, log: list[str]) -> None:
    """Best-effort walk through landing, consent and system-check screens until the call starts."""
    deadline = time.time() + seconds
    while time.time() < deadline:
        for cb in await page.locator("input[type=checkbox]:visible").all():
            try:
                if not await cb.is_checked():
                    await cb.check(timeout=1000)
                    log.append("checked a checkbox")
            except Exception:
                pass
        clicked = False
        for btn in await page.get_by_role("button").all():
            try:
                if not await btn.is_visible() or not await btn.is_enabled():
                    continue
                name = (await btn.inner_text(timeout=500)).strip()
                if ADVANCE_BUTTONS.match(name):
                    await btn.click(timeout=2000)
                    log.append(f"clicked: {name}")
                    clicked = True
                    break
            except Exception:
                continue
        if not clicked:
            await asyncio.sleep(2)
        else:
            await asyncio.sleep(1.5)


async def run(url: str, latency_ms: int, minutes: float, out: Path, wav: Path) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    events: list[tuple[float, str, dict, int]] = []
    actions: list[str] = []
    console_errors: list[str] = []

    async with async_playwright() as pw:
        browser = await pw.webkit.launch(headless=True)
        context = await browser.new_context(viewport={"width": 1440, "height": 900})
        await context.add_init_script(fake_media_script(wav))
        page = await context.new_page()

        async def delay(route: Route) -> None:
            if latency_ms:
                await asyncio.sleep(latency_ms / 1000)
            await route.continue_()

        await context.route("**/*", delay)

        def on_request(req: Request) -> None:
            parsed = parse_event(req)
            if parsed:
                events.append((time.time(), parsed[0], parsed[1], len(req.post_data or "")))

        page.on("request", on_request)
        page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
        page.on("console", lambda m: actions.append(f"{m.type}: {m.text[:300]}") if (m.text.startswith("[sim-mic]") or m.type == "warning" or "livekit" in m.text.lower()) else None)

        t0 = time.time()
        await page.goto(url, wait_until="domcontentloaded", timeout=120000)
        await page.screenshot(path=str(out / "01_landing.png"))
        await click_through(page, 120, actions)
        await page.screenshot(path=str(out / "02_after_flow.png"))

        # Let the call run, toggle visibility once to exercise the new event.
        remaining = max(0.0, minutes * 60 - (time.time() - t0))
        half = time.time() + remaining / 2
        while time.time() < half:
            # A user gesture in an empty corner lets WebKit resume the fake mic's AudioContext.
            await page.mouse.click(2, 2)
            await asyncio.sleep(15)
        await page.evaluate("""() => {
            Object.defineProperty(document, 'visibilityState', {value: 'hidden', configurable: true});
            document.dispatchEvent(new Event('visibilitychange'));
            Object.defineProperty(document, 'visibilityState', {value: 'visible', configurable: true});
            document.dispatchEvent(new Event('visibilitychange'));
        }""")
        await asyncio.sleep(remaining / 2)
        await page.screenshot(path=str(out / "03_in_call.png"))
        await browser.close()

    stats = [(t, d, n) for t, e, d, n in events if e == "livekit_webrtc_stats"]
    vis = [d for _, e, d, _ in events if e == "livekit_visibility_changed"]
    seen_track = {f: False for f in NEW_TRACK_FIELDS}
    seen_row = {f: False for f in NEW_ROW_FIELDS}
    for _, d, _ in stats:
        for f in NEW_ROW_FIELDS:
            if d.get(f) is not None:
                seen_row[f] = True
        for s in d.get("stats") or []:
            for f in NEW_TRACK_FIELDS:
                if s.get(f) is not None:
                    seen_track[f] = True
    sizes = sorted(n for _, _, n in stats)
    report = {
        "url_uce": re.search(r"uce_id=(\d+)", url).group(1) if "uce_id=" in url else None,
        "latency_ms_http": latency_ms,
        "events_total": len(events),
        "event_names": sorted({e for _, e, _, _ in events}),
        "webrtc_stats_rows": len(stats),
        "visibility_events": len(vis),
        "payload_bytes": {"min": sizes[0], "median": sizes[len(sizes) // 2], "max": sizes[-1]} if sizes else None,
        "new_row_fields_seen": seen_row,
        "new_track_fields_seen": seen_track,
        "long_tasks_total": sum((d.get("longTaskCount") or 0) for _, d, _ in stats),
        "long_task_ms_total": sum((d.get("longTaskMs") or 0) for _, d, _ in stats),
        "timer_lag_ms": [d.get("timerLagMs") for _, d, _ in stats],
        "actions": actions,
        "console_errors": console_errors[:20],
    }
    (out / "report.json").write_text(json.dumps(report, indent=2))
    (out / "stats_rows.json").write_text(json.dumps([d for _, d, _ in stats], indent=1))
    return report


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--latency-ms", type=int, default=0)
    ap.add_argument("--minutes", type=float, default=3)
    ap.add_argument("--out", default="sim_out")
    ap.add_argument("--wav", default="speech.wav", help="16 kHz mono WAV played as the candidate's mic")
    a = ap.parse_args()
    print(json.dumps(asyncio.run(run(a.url, a.latency_ms, a.minutes, Path(a.out), Path(a.wav))), indent=2))


if __name__ == "__main__":
    main()
