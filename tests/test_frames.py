import numpy as np

from gamesight.core.frames import FrameHub


def test_frame_hub_returns_latest_shared_frame() -> None:
    hub = FrameHub()
    first = hub.publish(np.zeros((2, 2, 3), dtype=np.uint8))
    second = hub.publish(np.ones((2, 2, 3), dtype=np.uint8))

    assert first.sequence == 1
    assert hub.latest() == second
