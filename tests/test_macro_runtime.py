from types import SimpleNamespace

from gamesight.input.macro_runtime import MacroRuntime


class FakeController:
    def __init__(self) -> None:
        self.calls: list[tuple[object, ...]] = []

    def key_down(self, value): self.calls.append(("down", value))
    def key_up(self, value): self.calls.append(("up", value))
    def move_to(self, x, y): self.calls.append(("move", x, y))
    def mouse_down(self, value): self.calls.append(("mouse_down", value))
    def mouse_up(self, value): self.calls.append(("mouse_up", value))
    def scroll(self, x, y): self.calls.append(("scroll", x, y))


def test_runtime_records_and_plays_latest_timeline() -> None:
    controller = FakeController()
    runtime = MacroRuntime(controller_factory=lambda: controller, install_input_hooks=False)

    runtime.start_recording()
    runtime.record_event("key_down", 30)
    runtime.record_event("key_up", 30)
    macro = runtime.stop_recording()

    assert len(macro.events) == 2
    assert runtime.status().event_count == 2
    assert runtime.play()
    assert runtime.wait_for_playback(1.0)
    assert controller.calls[:2] == [("down", 30), ("up", 30)]


def test_runtime_rejects_playback_without_a_recording() -> None:
    runtime = MacroRuntime(controller_factory=FakeController, install_input_hooks=False)

    assert not runtime.play()
    assert runtime.status().state == "idle"


def test_web_stop_discards_its_trailing_mouse_click() -> None:
    runtime = MacroRuntime(controller_factory=FakeController, install_input_hooks=False)
    runtime.start_recording()
    runtime.record_event("key_down", 30)
    runtime.record_event("key_up", 30)
    runtime.record_event("move", (800, 600), force=True)
    runtime.record_event("mouse_down", "left")
    runtime.record_event("move", (800, 600), force=True)
    runtime.record_event("mouse_up", "left")

    macro = runtime.stop_recording(control_clicks=((800, 600),))

    assert [event.kind for event in macro.events] == ["key_down", "key_up"]


def test_web_stop_keeps_a_real_final_click_when_it_does_not_match_the_control() -> None:
    runtime = MacroRuntime(controller_factory=FakeController, install_input_hooks=False)
    runtime.start_recording()
    runtime.record_event("move", (300, 400), force=True)
    runtime.record_event("mouse_down", "left")
    runtime.record_event("move", (300, 400), force=True)
    runtime.record_event("mouse_up", "left")

    macro = runtime.stop_recording(control_clicks=((800, 600),))

    assert [event.kind for event in macro.events] == ["move", "mouse_down", "move", "mouse_up"]


def test_mouse_click_and_wheel_callbacks_are_exported_as_steps() -> None:
    runtime = MacroRuntime(controller_factory=FakeController, install_input_hooks=False)
    runtime.start_recording()
    button = SimpleNamespace(name="left")
    runtime._capture_click(100, 200, button, True)
    runtime._capture_click(100, 200, button, False)
    runtime._capture_scroll(100, 200, 0, -2)
    runtime.stop_recording()

    steps = runtime.task_steps()

    assert any(step.startswith("input_mouse_down(button=\"left\")") for step in steps)
    assert any(step.startswith("input_mouse_up(button=\"left\")") for step in steps)
    assert any(step.startswith("input_scroll(dx=0, dy=-2)") for step in steps)


def test_polled_mouse_buttons_fill_in_when_the_click_hook_misses_an_event() -> None:
    runtime = MacroRuntime(controller_factory=FakeController, install_input_hooks=False)
    runtime.start_recording()
    runtime._capture_polled_mouse_button("left", True, 100, 200)
    runtime._capture_polled_mouse_button("left", True, 100, 200)
    runtime._capture_polled_mouse_button("left", False, 100, 200)

    macro = runtime.stop_recording()

    assert [event.kind for event in macro.events] == ["move", "mouse_down", "move", "mouse_up"]


def test_status_exposes_a_live_input_event_breakdown() -> None:
    runtime = MacroRuntime(controller_factory=FakeController, install_input_hooks=False)
    runtime.start_recording()
    runtime.record_event("move", (1, 2), force=True)
    runtime.record_event("mouse_down", "left")
    runtime.record_event("scroll", (0, -1))
    runtime.record_event("key_down", 30)

    assert runtime.status().event_counts == {"move": 1, "click": 1, "scroll": 1, "key": 1}


def test_recording_revision_changes_only_after_a_completed_recording() -> None:
    runtime = MacroRuntime(controller_factory=FakeController, install_input_hooks=False)

    assert runtime.status().revision == 0
    runtime.start_recording()
    assert runtime.status().revision == 0
    runtime.record_event("move", (50, 60), force=True)
    runtime.stop_recording()

    assert runtime.status().revision == 1
    assert runtime.task_steps()[0].startswith("input_move(")


def test_runtime_captures_click_snapshots_and_discards_trailing_control_click() -> None:
    import numpy as np

    frame = np.zeros((200, 300, 3), dtype=np.uint8)
    runtime = MacroRuntime(
        controller_factory=FakeController,
        install_input_hooks=False,
        snapshot_provider=lambda sx, sy: (frame, (sx - 10, sy - 20)),
    )
    runtime.start_recording()
    button = SimpleNamespace(name="left")
    runtime._capture_click(110, 120, button, True)
    runtime._capture_click(110, 120, button, False)
    runtime._capture_click(800, 600, button, True)
    runtime._capture_click(800, 600, button, False)
    runtime.stop_recording(control_clicks=((800, 600),))

    steps, snapshot_count = runtime.semantic_steps(ocr_reader=SimpleNamespace(read=lambda *a, **k: []))
    assert snapshot_count == 1
    assert steps == ['click(x=100, y=100, button="left")']
