"""winproctap: Windows counterpart of proctap.swift (Windows 10 2004+ / build 19041+).

Usage: python -m voice_bridge_mcp.winproctap <root_pid>
Captures all audio rendered by <root_pid> and every process it started (the browser, its audio service and
renderers) with WASAPI process loopback (PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE), and mutes the
audio sessions of those processes in the Windows mixer. Other apps are untouched.

Same wire protocol as proctap.swift, so the server's ProcTap reader is shared:
stdout: one line "RATE <hz>\\n", then raw little-endian float32 mono samples. stderr: diagnostics.
Exits (unmuting) when stdin closes or the root process dies.
"""

from __future__ import annotations

import ctypes
import os
import sys
import threading
import time
from ctypes import HRESULT, POINTER, Structure, byref, c_int, c_uint16, c_uint32, c_uint64, c_void_p, c_wchar_p, wintypes

import comtypes
from comtypes import COMMETHOD, GUID, IUnknown

RATE, CHANNELS = 48000, 2


def log(s: str) -> None:
    sys.stderr.write(f"winproctap: {s}\n"); sys.stderr.flush()


class WAVEFORMATEX(Structure):
    _fields_ = [("wFormatTag", wintypes.WORD), ("nChannels", wintypes.WORD), ("nSamplesPerSec", wintypes.DWORD),
                ("nAvgBytesPerSec", wintypes.DWORD), ("nBlockAlign", wintypes.WORD), ("wBitsPerSample", wintypes.WORD),
                ("cbSize", wintypes.WORD)]


class AUDIOCLIENT_ACTIVATION_PARAMS(Structure):
    _fields_ = [("ActivationType", c_int), ("TargetProcessId", wintypes.DWORD), ("ProcessLoopbackMode", c_int)]


class BLOB(Structure):
    _fields_ = [("cbSize", wintypes.ULONG), ("pBlobData", c_void_p)]


class PROPVARIANT_BLOB(Structure):
    _fields_ = [("vt", c_uint16), ("r1", c_uint16), ("r2", c_uint16), ("r3", c_uint16), ("blob", BLOB)]


class IAudioCaptureClient(IUnknown):
    _iid_ = GUID("{C8ADBD64-E71E-48a0-A4DE-185C395CD317}")
    _methods_ = [
        COMMETHOD([], HRESULT, "GetBuffer", (["out"], POINTER(c_void_p), "data"), (["out"], POINTER(c_uint32), "frames"),
                  (["out"], POINTER(wintypes.DWORD), "flags"), (["out"], POINTER(c_uint64), "devpos"),
                  (["out"], POINTER(c_uint64), "qpcpos")),
        COMMETHOD([], HRESULT, "ReleaseBuffer", (["in"], c_uint32, "frames")),
        COMMETHOD([], HRESULT, "GetNextPacketSize", (["out"], POINTER(c_uint32), "frames")),
    ]


class IAudioClient(IUnknown):
    _iid_ = GUID("{1CB9AD4C-DBFA-4c32-B178-C2F568A703B2}")
    _methods_ = [
        COMMETHOD([], HRESULT, "Initialize", (["in"], c_int, "mode"), (["in"], wintypes.DWORD, "flags"),
                  (["in"], ctypes.c_longlong, "duration"), (["in"], ctypes.c_longlong, "period"),
                  (["in"], POINTER(WAVEFORMATEX), "fmt"), (["in"], POINTER(GUID), "session")),
        COMMETHOD([], HRESULT, "GetBufferSize", (["out"], POINTER(c_uint32), "n")),
        COMMETHOD([], HRESULT, "GetStreamLatency", (["out"], POINTER(ctypes.c_longlong), "t")),
        COMMETHOD([], HRESULT, "GetCurrentPadding", (["out"], POINTER(c_uint32), "n")),
        COMMETHOD([], HRESULT, "IsFormatSupported", (["in"], c_int), (["in"], c_void_p), (["in"], c_void_p)),
        COMMETHOD([], HRESULT, "GetMixFormat", (["in"], c_void_p)),
        COMMETHOD([], HRESULT, "GetDevicePeriod", (["in"], c_void_p), (["in"], c_void_p)),
        COMMETHOD([], HRESULT, "Start"),
        COMMETHOD([], HRESULT, "Stop"),
        COMMETHOD([], HRESULT, "Reset"),
        COMMETHOD([], HRESULT, "SetEventHandle", (["in"], wintypes.HANDLE)),
        COMMETHOD([], HRESULT, "GetService", (["in"], POINTER(GUID), "iid"), (["out"], POINTER(POINTER(IUnknown)), "svc")),
    ]


class IActivateAudioInterfaceAsyncOperation(IUnknown):
    _iid_ = GUID("{72A22D78-CDE4-431D-B8CC-843A71199B6D}")
    _methods_ = [
        COMMETHOD([], HRESULT, "GetActivateResult", (["out"], POINTER(HRESULT), "hr"),
                  (["out"], POINTER(POINTER(IUnknown)), "iface")),
    ]


class IActivateAudioInterfaceCompletionHandler(IUnknown):
    _iid_ = GUID("{41D949AB-9862-444A-80F6-C261334DA5EB}")
    _methods_ = [
        COMMETHOD([], HRESULT, "ActivateCompleted", (["in"], POINTER(IActivateAudioInterfaceAsyncOperation), "op")),
    ]


class IAgileObject(IUnknown):  # the handler must be agile, or activation fails with E_ILLEGAL_METHOD_CALL
    _iid_ = GUID("{94EA2B94-E9CC-49E0-C0FF-EE64CA8F5B90}")
    _methods_ = []


class Handler(comtypes.COMObject):
    _com_interfaces_ = [IActivateAudioInterfaceCompletionHandler, IAgileObject]

    def __init__(self) -> None:
        super().__init__()
        self.done = threading.Event()

    def ActivateCompleted(self, op):  # noqa: N802 (COM name)
        self.done.set()
        return 0


def activate_process_loopback(pid: int) -> IAudioClient:
    params = AUDIOCLIENT_ACTIVATION_PARAMS(1, pid, 0)  # PROCESS_LOOPBACK, INCLUDE_TARGET_PROCESS_TREE
    pv = PROPVARIANT_BLOB(vt=65, blob=BLOB(ctypes.sizeof(params), ctypes.cast(byref(params), c_void_p)))  # VT_BLOB
    fn = ctypes.windll.Mmdevapi.ActivateAudioInterfaceAsync
    fn.restype = HRESULT
    fn.argtypes = [c_wchar_p, POINTER(GUID), c_void_p, c_void_p, POINTER(POINTER(IActivateAudioInterfaceAsyncOperation))]
    handler = Handler()
    op = POINTER(IActivateAudioInterfaceAsyncOperation)()
    hptr = handler.QueryInterface(IActivateAudioInterfaceCompletionHandler)
    fn("VAD\\Process_Loopback", byref(IAudioClient._iid_), byref(pv), hptr, byref(op))
    if not handler.done.wait(10):
        raise TimeoutError("process loopback activation timed out")
    hr, unk = op.GetActivateResult()
    if hr < 0:
        raise OSError(f"process loopback activation failed: 0x{hr & 0xFFFFFFFF:08X}")
    return unk.QueryInterface(IAudioClient)


def tree_pids(root: int) -> set[int]:
    import psutil
    try:
        p = psutil.Process(root)
        return {root, *(c.pid for c in p.children(recursive=True))}
    except psutil.Error:
        return {root}


class Muter:
    """Mutes mixer sessions owned by the root's process tree (the Windows stand-in for muteBehavior=.muted)."""

    def __init__(self, root: int) -> None:
        self.root, self.muted = root, {}
        self.enabled = os.environ.get("VOICE_BRIDGE_WIN_MUTE", "1") != "0"

    def refresh(self) -> None:
        if not self.enabled:
            return
        try:
            from pycaw.pycaw import AudioUtilities
            pids = tree_pids(self.root)
            for s in AudioUtilities.GetAllSessions():
                if s.ProcessId in pids and s.ProcessId not in self.muted:
                    vol = s.SimpleAudioVolume
                    self.muted[s.ProcessId] = (vol, vol.GetMute())
                    vol.SetMute(1, None)
                    log(f"muted session of pid {s.ProcessId}")
        except Exception as e:
            log(f"mute refresh failed: {e!r}")

    def restore(self) -> None:
        for vol, was in self.muted.values():
            try:
                vol.SetMute(was, None)
            except Exception:
                pass
        self.muted.clear()


def main() -> None:
    if len(sys.argv) < 2:
        log("usage: winproctap <root_pid>"); sys.exit(2)
    root = int(sys.argv[1])
    comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
    client = activate_process_loopback(root)
    fmt = WAVEFORMATEX(3, CHANNELS, RATE, RATE * 4 * CHANNELS, 4 * CHANNELS, 32, 0)  # IEEE float
    flags = 0x00020000 | 0x80000000 | 0x08000000  # LOOPBACK | AUTOCONVERTPCM | SRC_DEFAULT_QUALITY
    client.Initialize(0, flags, 2_000_000, 0, byref(fmt), None)  # shared mode, 200 ms buffer
    cap = client.GetService(byref(IAudioCaptureClient._iid_)).QueryInterface(IAudioCaptureClient)
    client.Start()
    out = sys.stdout.buffer
    out.write(f"RATE {RATE}\n".encode()); out.flush()
    log(f"capturing process tree of {root} at {RATE} Hz")

    stop = threading.Event()

    def watch_stdin() -> None:
        while sys.stdin.buffer.read(64):
            pass
        stop.set()
    threading.Thread(target=watch_stdin, daemon=True).start()

    import numpy as np
    import psutil
    muter = Muter(root)
    last_mute = 0.0
    try:
        while not stop.is_set():
            now = time.monotonic()
            if now - last_mute > 0.5:
                last_mute = now
                muter.refresh()
                if not psutil.pid_exists(root):
                    break
            n = cap.GetNextPacketSize()
            if n == 0:
                time.sleep(0.01); continue
            while n:
                data, frames, bflags, _, _ = cap.GetBuffer()
                if bflags & 0x2 or not data:  # AUDCLNT_BUFFERFLAGS_SILENT
                    mono = np.zeros(frames, np.float32)
                else:
                    a = np.ctypeslib.as_array(ctypes.cast(data, POINTER(ctypes.c_float)), (frames * CHANNELS,))
                    mono = a.reshape(-1, CHANNELS).mean(axis=1).astype("<f4")
                cap.ReleaseBuffer(frames)
                try:
                    out.write(mono.tobytes()); out.flush()
                except (BrokenPipeError, OSError):
                    stop.set(); break
                n = cap.GetNextPacketSize()
    finally:
        try:
            client.Stop()
        except Exception:
            pass
        muter.restore()


if __name__ == "__main__":
    main()
