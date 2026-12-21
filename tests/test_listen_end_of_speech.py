"""listen should hand the interviewer's turn back as soon as it ends, not after a fixed wait."""
import asyncio

import numpy as np
import pytest

from voice_bridge_mcp import server

RATE = 16000


def tone(seconds: float, amplitude: float = 0.2) -> np.ndarray:
    sample_times = np.arange(int(seconds * RATE)) / RATE
    return (amplitude * np.sin(2 * np.pi * 220 * sample_times)).astype(np.float32)


def quiet(seconds: float) -> np.ndarray:
    return np.zeros(int(seconds * RATE), np.float32)


def test_no_speech_yet_has_no_end():
    assert server.seconds_quiet_after_speech(quiet(3), RATE) is None


def test_empty_buffer_has_no_end():
    assert server.seconds_quiet_after_speech(np.zeros(0, np.float32), RATE) is None


def test_measures_quiet_after_the_last_speech():
    playback = np.concatenate([quiet(1), tone(2), quiet(1.5)])
    assert server.seconds_quiet_after_speech(playback, RATE) == pytest.approx(1.5, abs=0.05)


def test_still_talking_means_no_quiet():
    playback = np.concatenate([quiet(1), tone(2)])
    assert server.seconds_quiet_after_speech(playback, RATE) == pytest.approx(0, abs=0.05)


def test_pause_between_sentences_is_measured_from_the_later_sentence():
    playback = np.concatenate([tone(1), quiet(0.8), tone(1), quiet(0.3)])
    assert server.seconds_quiet_after_speech(playback, RATE) == pytest.approx(0.3, abs=0.05)


class FakeTap:
    """Plays a scripted interviewer turn in real time, like the OS tap does."""

    def __init__(self, playback: np.ndarray) -> None:
        self.playback = playback
        self.started_at = None
        self.handed_out = 0

    def alive(self) -> bool:
        return True

    def pull(self) -> tuple[np.ndarray, int]:
        loop_time = asyncio.get_running_loop().time()
        self.started_at = self.started_at if self.started_at is not None else loop_time
        played_until = min(len(self.playback), int((loop_time - self.started_at) * RATE))
        fresh_samples = self.playback[self.handed_out:played_until]
        self.handed_out = played_until
        return fresh_samples, RATE


class FakePage:
    async def evaluate(self, expression: str, *arguments):
        return None

    class mouse:
        @staticmethod
        async def click(*arguments):
            return None


def bridge_playing(playback: np.ndarray) -> server.Bridge:
    bridge = server.Bridge()
    bridge.page = FakePage()
    bridge.tap = FakeTap(np.concatenate([playback, quiet(30)]))
    return bridge


def run_listen(bridge: server.Bridge, **listen_arguments) -> tuple[dict, float]:
    async def timed_listen() -> tuple[dict, float]:
        started_at = asyncio.get_running_loop().time()
        listen_result = await bridge.listen(transcribe=False, **listen_arguments)
        return listen_result, asyncio.get_running_loop().time() - started_at
    return asyncio.run(timed_listen())


def test_listen_returns_soon_after_the_interviewer_stops():
    bridge = bridge_playing(np.concatenate([quiet(0.5), tone(1.5)]))
    listen_result, waited_seconds = run_listen(bridge, seconds=20, end_silence_seconds=0.6)
    assert listen_result["ended_by"] == "end_of_speech"
    assert listen_result["heard"] is True
    assert 2.4 <= waited_seconds <= 3.4


def test_listen_waits_the_full_time_when_nobody_speaks():
    bridge = bridge_playing(quiet(0))
    listen_result, waited_seconds = run_listen(bridge, seconds=1.5, end_silence_seconds=0.6)
    assert listen_result["ended_by"] == "timeout"
    assert waited_seconds == pytest.approx(1.5, abs=0.3)


def test_end_silence_zero_keeps_the_fixed_wait():
    bridge = bridge_playing(tone(0.5))
    listen_result, waited_seconds = run_listen(bridge, seconds=2, end_silence_seconds=0)
    assert listen_result["ended_by"] == "timeout"
    assert waited_seconds == pytest.approx(2, abs=0.3)
