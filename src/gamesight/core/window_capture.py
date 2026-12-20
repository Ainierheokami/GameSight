"""Window capture for one HWND, producing BGR NumPy frames from a worker process."""

from __future__ import annotations

import ctypes
import json
from multiprocessing.shared_memory import SharedMemory
from pathlib import Path
import subprocess
import sys
from threading import Event, Lock, Thread
import time

import numpy as np

from gamesight.core.capture_worker import HEADER_BYTES, HEADER_ITEMS, SLOTS
from gamesight.core.logging_service import log_service

_MAX_CRASHES = 3
_CRASH_WINDOW_SECONDS = 60.0


def _worker_command(hwnd: int, fps: int) -> list[str]:
    # -P: do not put this folder on sys.path, its module names shadow the standard library
    return [sys.executable, "-P", str(Path(__file__).with_name("capture_worker.py")), str(hwnd), str(fps)]


def _window_exists(hwnd: int) -> bool:
    return bool(ctypes.windll.user32.IsWindow(hwnd))


class WindowGraphicsCapture:
    """Read the latest frame of a window; the native session lives in a child process.

    The native library occasionally dies with an access violation when the window
    moves between displays. The worker is then restarted, and callers only see a
    short gap. ``closed`` turns true when the window is gone, capture is denied,
    or the worker keeps crashing.
    """

    def __init__(self, hwnd: int, fps: int = 30) -> None:
        if sys.platform != "win32":
            raise RuntimeError("Window Graphics Capture is only available on Windows")
        self.hwnd = hwnd
        self._fps = fps
        self._closed = Event()
        self._stopping = Event()
        self._lock = Lock()
        self._memory: SharedMemory | None = None
        self._capacity = 0
        self._cached: tuple[int, np.ndarray] | None = None
        self._process = self._spawn()
        Thread(target=self._supervise, name=f"capture-{hwnd}", daemon=True).start()

    def _spawn(self) -> subprocess.Popen:
        return subprocess.Popen(
            _worker_command(self.hwnd, self._fps),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    @property
    def closed(self) -> bool:
        """Whether the session has ended (target window gone or stop requested)."""
        return self._closed.is_set()

    def _supervise(self) -> None:
        crashes: list[float] = []
        while True:
            process = self._process
            finished = self._read_messages(process)
            code = process.wait()
            self._use_memory(None)
            if finished or self._stopping.is_set() or not _window_exists(self.hwnd):
                break
            now = time.monotonic()
            crashes = [at for at in crashes if now - at < _CRASH_WINDOW_SECONDS] + [now]
            if len(crashes) > _MAX_CRASHES:
                log_service.error("CAPTURE", f"窗口 [{self.hwnd}] 的抓图进程反复崩溃，已停止抓取。")
                break
            log_service.warn("CAPTURE", f"窗口 [{self.hwnd}] 的抓图进程意外退出 (0x{code & 0xFFFFFFFF:08X})，正在重新开始。")
            with self._lock:
                if self._stopping.is_set():
                    break
                self._process = self._spawn()
        self._closed.set()

    def _read_messages(self, process: subprocess.Popen) -> bool:
        """Follow one worker until it exits; True when it ended on purpose."""
        for line in process.stdout:
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if "memory" in message:
                try:
                    self._use_memory(SharedMemory(name=message["memory"]), int(message["capacity"]))
                except OSError:
                    continue  # the worker died right after announcing it
            elif message.get("closed"):
                return True
            elif "error" in message:
                log_service.warn("CAPTURE", f"窗口 [{self.hwnd}] 不允许抓取画面: {message['error']}")
                return True
        return False

    def _use_memory(self, memory: SharedMemory | None, capacity: int = 0) -> None:
        with self._lock:
            old, self._memory, self._capacity, self._cached = self._memory, memory, capacity, None
            if old is not None:
                old.close()

    def _latest(self) -> np.ndarray | None:
        with self._lock:
            if self._memory is None:
                return None
            header = np.ndarray((HEADER_ITEMS,), np.int64, self._memory.buf)
            for _ in range(SLOTS):
                sequence = int(header[0])
                if sequence == 0:
                    return None
                if self._cached is not None and self._cached[0] == sequence:
                    return self._cached[1]
                slot = sequence % SLOTS
                entry = 1 + slot * 3
                height, width = int(header[entry + 1]), int(header[entry + 2])
                if header[entry] != sequence:
                    continue
                offset = HEADER_BYTES + slot * self._capacity
                frame = np.ndarray((height, width, 3), np.uint8, self._memory.buf, offset).copy()
                if header[entry] != sequence:
                    continue  # overwritten while copying
                # Shared between readers, so it must not be modified
                frame.setflags(write=False)
                self._cached = (sequence, frame)
                return frame
            return self._cached[1] if self._cached is not None else None

    def grab(self, timeout: float = 1.0) -> np.ndarray:
        deadline = time.monotonic() + timeout
        while True:
            if self._closed.is_set():
                raise RuntimeError("Target window capture closed")
            frame = self._latest()
            if frame is not None:
                return frame
            if time.monotonic() >= deadline:
                raise TimeoutError("Timed out waiting for a window capture frame")
            time.sleep(0.005)

    def close(self) -> None:
        with self._lock:
            self._stopping.set()
            process = self._process
        self._closed.set()
        try:
            process.stdin.close()
            process.wait(timeout=1.0)
        except (OSError, subprocess.TimeoutExpired):
            process.kill()
