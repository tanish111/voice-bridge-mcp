# voice-bridge-mcp (macOS only, internal)

MCP server that lets an agent use a real web page by voice in Playwright WebKit (the Safari engine):

- **Virtual mic/camera.** `say` speaks text into the page's microphone. No permission prompts.
- **Virtual speaker.** A Core Audio process tap records everything the browser plays (any site) and mutes
  only that browser. `listen` returns a WAV and a transcript (faster-whisper, local).
- **speechSynthesis into the mic.** Browsers send `speechSynthesis` straight to the OS speaker with no stream,
  so the page's `speechSynthesis.speak()` is redirected: macOS TTS renders it into the virtual mic. `speak` uses it.
- Tools: `open_interview` (any URL), `say`, `speak`, `listen`, `status`, `click`, `screenshot`, `eval_js`, `close`.

Requirements: macOS 14.2+, Xcode command line tools (`swiftc`), `uv`.
First use: macOS asks once to allow audio recording for the terminal/agent app.

## Install and register (one step)

No separate install. The agent launches the server through `uv`, which creates the environment and installs
dependencies on first start (cached afterwards). The WebKit browser downloads on first `open_interview`.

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

## Cleanup

The audio tap (and the macOS purple recording indicator) is stopped when `close` is called, when the session is
idle for `VOICE_BRIDGE_IDLE_SECONDS` (default 600, `0` disables), when the server gets SIGTERM/SIGINT/SIGHUP, and
orphaned taps from a crashed server are killed on the next start.
