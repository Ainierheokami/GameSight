"""Child process that owns the native window-capture session.

The native capture library can crash the whole process it runs in. Keeping it
here means a crash costs one short-lived worker instead of the WebUI. Started by
file path (see ``window_capture``), so it must not import the gamesight package.

Protocol: frames go through shared memory (``FrameWriter``); JSON lines on
stdout announce a new memory block, the end of the target window, or an error.
The worker exits as soon as its stdin closes, so it never outlives the parent.
"""

from __future__ import annotations

import ctypes
import json
from multiprocessing.shared_memory import SharedMemory
import os
import sys
from threading import Thread
import time

import numpy as np

SLOTS = 3
# int64 header: latest sequence number, then (sequence, height, width) per slot
HEADER_ITEMS = 1 + SLOTS * 3
HEADER_BYTES = HEADER_ITEMS * 8


def send(**message: object) -> None:
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


class FrameWriter:
    """Publish BGR frames to a ring of shared-memory slots."""

    def __init__(self) -> None:
        self._memory: SharedMemory | None = None
        self._retired: list[SharedMemory] = []
        self._capacity = 0
        self._sequence = 0

    def publish(self, frame: np.ndarray) -> None:
        height, width = frame.shape[:2]
        size = height * width * 3
        if self._memory is None or size > self._capacity:
            if self._memory is not None:
                # Windows frees a block with its last handle; the parent may not have switched yet
                self._retired.append(self._memory)
            self._memory = SharedMemory(create=True, size=HEADER_BYTES + SLOTS * size)
            self._capacity = size
            self._sequence = 0
            np.ndarray((HEADER_ITEMS,), np.int64, self._memory.buf)[:] = 0
            send(memory=self._memory.name, capacity=size)
        header = np.ndarray((HEADER_ITEMS,), np.int64, self._memory.buf)
        sequence = self._sequence + 1
        slot = sequence % SLOTS
        entry = 1 + slot * 3
        header[entry] = 0  # being written
        target = np.ndarray((height, width, 3), np.uint8, self._memory.buf, HEADER_BYTES + slot * self._capacity)
        target[:] = frame[:, :, :3]
        header[entry + 1], header[entry + 2] = height, width
        header[entry] = sequence
        header[0] = sequence
        self._sequence = sequence


def _exit_when_window_is_gone(hwnd: int) -> None:
    """The Closed event does not always fire (e.g. hard-killed processes)."""
    while ctypes.windll.user32.IsWindow(hwnd):
        time.sleep(1.0)
    send(closed=True)
    os._exit(0)


def main() -> None:
    hwnd, fps = int(sys.argv[1]), int(sys.argv[2])
    from windows_capture import WindowsCapture

    writer = FrameWriter()
    capture = WindowsCapture(
        window_hwnd=hwnd,
        cursor_capture=False,
        draw_border=False,
        minimum_update_interval=max(1, round(1000 / max(1, min(120, fps)))),
    )

    @capture.event
    def on_frame_arrived(frame, _control) -> None:
        writer.publish(frame.frame_buffer)

    @capture.event
    def on_closed() -> None:
        send(closed=True)
        os._exit(0)

    try:
        capture.start_free_threaded()
    except Exception as error:
        # Some protected or minimized apps deny capture; retrying will not help
        send(error=str(error))
        os._exit(0)
    Thread(target=_exit_when_window_is_gone, args=(hwnd,), daemon=True).start()
    sys.stdin.buffer.read()
    # Skip the native stop path on purpose: the OS reclaims the session
    os._exit(0)


if __name__ == "__main__":
    main()
