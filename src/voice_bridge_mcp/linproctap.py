"""linproctap: Linux counterpart of proctap.swift (PulseAudio, or PipeWire with pipewire-pulse).

Usage: python -m voice_bridge_mcp.linproctap <sink_name> <root_pid>
Creates a private null sink <sink_name>. The server launches the browser with PULSE_SINK=<sink_name>, so all
audio the browser (and every helper process inheriting its environment) plays goes into that sink instead of
the speakers. That is the Linux stand-in for "mute only the browser". The sink's monitor is recorded with
`parec`. Other apps are untouched.

Same wire protocol as proctap.swift: stdout: one line "RATE <hz>\\n", then raw little-endian float32 mono
samples. stderr: diagnostics. Exits (removing the sink) when stdin closes or the root process dies.
Needs `pactl` and `parec` (packages pulseaudio-utils / pulseaudio-utils on PipeWire systems).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import time

RATE = 48000


def log(s: str) -> None:
    sys.stderr.write(f"linproctap: {s}\n"); sys.stderr.flush()


def load_sink(name: str) -> str:
    out = subprocess.run(["pactl", "load-module", "module-null-sink", f"sink_name={name}",
                          f"sink_properties=device.description={name}", f"rate={RATE}", "channels=2"],
                         check=True, capture_output=True, text=True).stdout.strip()
    return out


def unload(module_id: str) -> None:
    subprocess.run(["pactl", "unload-module", module_id], capture_output=True)


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def main() -> None:
    if len(sys.argv) < 3:
        log("usage: linproctap <sink_name> <root_pid>"); sys.exit(2)
    name, root = sys.argv[1], int(sys.argv[2])
    for tool in ("pactl", "parec"):
        if not shutil.which(tool):
            log(f"{tool} not found (install pulseaudio-utils)"); sys.exit(3)
    module = load_sink(name)
    log(f"null sink {name} (module {module})")
    rec = subprocess.Popen(["parec", "-d", f"{name}.monitor", "--format=float32le", "--channels=1",
                            f"--rate={RATE}", "--latency-msec=50", "--raw"], stdout=subprocess.PIPE)
    out = sys.stdout.buffer
    stop = threading.Event()

    def watch_stdin() -> None:
        while sys.stdin.buffer.read(64):
            pass
        stop.set()
        rec.terminate()

    def watch_root() -> None:
        while not stop.is_set():
            if not pid_alive(root):
                stop.set(); rec.terminate(); return
            time.sleep(0.5)
    threading.Thread(target=watch_stdin, daemon=True).start()
    threading.Thread(target=watch_root, daemon=True).start()
    try:
        out.write(f"RATE {RATE}\n".encode()); out.flush()
        assert rec.stdout
        while not stop.is_set() and (chunk := rec.stdout.read1(65536)):
            try:
                out.write(chunk); out.flush()
            except (BrokenPipeError, OSError):
                break
    finally:
        rec.terminate()
        try:
            rec.wait(timeout=2)
        except Exception:
            rec.kill()
        unload(module)
        log("sink removed")


if __name__ == "__main__":
    main()
