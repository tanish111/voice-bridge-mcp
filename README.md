# voice-bridge-mcp (macOS, Windows and Linux, internal)

MCP server that lets an agent use a real web page by voice in Playwright WebKit (the Safari engine):

- **Virtual mic/camera.** `say` speaks text into the page's microphone. No permission prompts.
- **Virtual speaker.** A Core Audio process tap records everything the browser plays (any site) and mutes
  only that browser. `listen` returns a WAV and a transcript (faster-whisper, local).
- **speechSynthesis into the mic.** Browsers send `speechSynthesis` straight to the OS speaker with no stream,
  so the page's `speechSynthesis.speak()` is redirected: macOS TTS renders it into the virtual mic. `speak` uses it.
- Tools: `open_interview` (any URL, `browser`: `webkit`, `chromium` or `chrome`), `say`, `speak`, `listen`, `status`, `click`, `fill`,
  `screenshot`, `eval_js`, `close`.

Requirements: macOS 14.2+, Xcode command line tools (`swiftc`), `uv`.
Or Windows 10 2004+ (build 19041) / Windows 11, `uv`, PowerShell (built in).
Or Linux with PulseAudio or PipeWire (`pipewire-pulse`), `pactl`/`parec` (`pulseaudio-utils`), `espeak-ng`, `uv`.
On Linux the browser plays into a private null sink (`PULSE_SINK`), so it is silent on your speakers and is recorded
from the sink monitor. Linux defaults to Playwright's bundled Chromium (amd64 and arm64), because Playwright's Linux
WebKit has no WebRTC and LiveKit pages can't connect in it. Install it with its system libraries once:
`uv run python -m playwright install --with-deps chromium` (sudo).
`say` voices on Linux are espeak-ng names (`espeak-ng --voices`). The default is the system default voice.
First use: macOS asks once to allow audio recording for the terminal/agent app.

## Install and register (one step)

No separate install. The agent launches the server through `uv`, which creates the environment and installs
dependencies on first start (cached afterwards). The browser (WebKit, or Chromium on Linux) downloads on first `open_interview`.

Claude Code, from a checkout of this (private) repo:

```sh
claude mcp add voice-bridge -- uv run --directory /absolute/path/to/qa/voice_bridge_mcp voice-bridge-mcp
```

Any MCP client (JSON config):

```json
{ "mcpServers": { "voice-bridge": {
  "command": "uv",
  "args": ["run", "--directory", "/absolute/path/to/qa/voice_bridge_mcp", "voice-bridge-mcp"]
} } }
```

Without a checkout, straight from the private repo (needs SSH access to it):

```sh
claude mcp add voice-bridge -- uvx --from \
  "git+ssh://git@github.com/tanish111/voice-bridge-mcp.git@v0.2.0" voice-bridge-mcp
```

Use `uvx --refresh ...` or pin a tag (`...voice-bridge-mcp.git@v0.2.0`) to control updates.

The first start downloads faster-whisper and Playwright and can exceed some clients' startup timeout.
To avoid that, warm the cache once by running the same command by hand, then stop it with Ctrl-C:

```sh
uv run --directory /absolute/path/to/qa/voice_bridge_mcp voice-bridge-mcp --install-browser
```

## Example: Google Meet

Meet blocks Playwright WebKit and anonymous automated guests, so use `browser: "chrome"` (your installed Google
Chrome, persistent profile at `~/.cache/voice_bridge/chrome_profile`, override with `VOICE_BRIDGE_CHROME_PROFILE`).

1. `open_interview {url: "https://meet.google.com/xxx-xxxx-xxx", browser: "chrome", headless: false}`
2. First time only: sign in to a (test) Google account in that window. The profile keeps the sign-in.
3. `click {text: "Ask to join"}` (or "Join now"), and admit the bot from the host side.
4. `speak {text: "Hello"}` or `say {text: "Hello"}`, then `listen {seconds: 15}` for a transcript.

Join as the host from a different account than the bot's.

## Cleanup

The audio tap (and the macOS purple recording indicator) is stopped when `close` is called, when the session is
idle for `VOICE_BRIDGE_IDLE_SECONDS` (default 600, `0` disables), when the server gets SIGTERM/SIGINT/SIGHUP, and
orphaned taps from a crashed server are killed on the next start.

## Windows

Everything except the OS layer is shared (MCP server, in-page mic/camera/speechSynthesis script, Whisper, tools).
Only these parts differ:

| Piece | macOS | Windows |
|---|---|---|
| Speaker capture | `proctap.swift` (Core Audio process tap) | `winproctap.py` (WASAPI process loopback of the server's process tree) |
| Muting the browser | tap `muteBehavior = .muted` | mixer session mute of those processes (`VOICE_BRIDGE_WIN_MUTE=0` to disable) |
| TTS for `say`/`speak` | `say` + `afconvert` | SAPI via PowerShell `System.Speech` (voices like `Microsoft Zira Desktop`) |

Register the same way, with a Windows path: `uv run --directory C:\path\to\voice_bridge_mcp voice-bridge-mcp`.
If the tap can't start, `listen` falls back to in-page capture automatically.
Diagnostics go to `%TEMP%\voice_bridge\proctap.log`.
