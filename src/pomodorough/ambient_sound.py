"""Opt-in rain, locally synthesized once and played with the native audio backend."""

import logging
import random
import sys
import tempfile
import wave
from array import array
from pathlib import Path
from typing import Callable

from .sound import CompletionSound


def write_rain(path: Path) -> None:
    rate = 16_000
    length = 8 * rate
    noise = random.Random(1)
    samples = array("h")
    slow = fast = 0.0
    for index in range(length):
        sample = noise.uniform(-1, 1)
        fast += 0.45 * (sample - fast)
        slow += 0.025 * (sample - slow)
        # Native players may reopen the file on each repeat. Taper the edges.
        fade = min(1, min(index, length - index - 1) / (rate / 15))
        samples.append(round(3300 * (fast - slow) * fade))
    if sys.byteorder == "big":
        samples.byteswap()
    with wave.open(str(path), "wb") as output:
        output.setparams((1, samples.itemsize, rate, length, "NONE", ""))
        output.writeframes(samples.tobytes())


class AmbientSound:
    def __init__(self, failed: Callable[[], None]) -> None:
        self._failed = failed
        self._folder: tempfile.TemporaryDirectory | None = None
        self._player: CompletionSound | None = None
        self._requested = False

    def set_running(self, running: bool) -> None:
        if self._requested == running:
            return
        self._requested = running
        if not running:
            if self._player is not None:
                self._player.stop()
            return
        try:
            if self._player is None:
                self._folder = tempfile.TemporaryDirectory(prefix="pomodorough-")
                path = Path(self._folder.name) / "rain.wav"
                write_rain(path)
                self._player = CompletionSound(loop_path=str(path), failed=self._failed)
            self._player.play()
        except (OSError, RuntimeError, wave.Error):
            logging.exception("Rain playback unavailable")
            self._failed()

    def close(self) -> None:
        self.set_running(False)
        if self._folder is not None:
            self._folder.cleanup()
            self._folder = None
            self._player = None
