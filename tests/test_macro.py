from gamesight.input.macro import Macro, MacroEvent, MacroRecorder, MacroReplayer, macro_to_task_steps
class Fake:
    def __init__(self): self.calls=[]
    def key_down(self,x): self.calls.append(("down",x))
    def key_up(self,x): self.calls.append(("up",x))
    def move_to(self,x,y): self.calls.append(("move",x,y))
    def mouse_down(self,x): self.calls.append(("md",x))
    def mouse_up(self,x): self.calls.append(("mu",x))
    def scroll(self,x,y): self.calls.append(("scroll",x,y))
def test_replay_releases_pressed_inputs_after_completion():
    fake=Fake(); assert MacroReplayer().play(Macro((MacroEvent(0,"key_down",30),MacroEvent(0,"mouse_down","left"))),fake)
    assert ("up",30) in fake.calls and ("mu","left") in fake.calls


def test_recorder_preserves_time_between_events(monkeypatch):
    ticks = iter((10.0, 10.125, 10.475))
    monkeypatch.setattr("gamesight.input.macro.time.monotonic", lambda: next(ticks))
    recorder = MacroRecorder()

    recorder.record("key_down", 30)
    recorder.record("key_up", 30)

    assert [event.t_ms for event in recorder.finish().events] == [125, 475]


def test_replay_supports_recorded_mouse_wheel():
    fake = Fake()

    assert MacroReplayer().play(Macro((MacroEvent(0, "scroll", (0, -2)),)), fake)
    assert fake.calls == [("scroll", 0, -2)]


def test_macro_exports_mouse_keyboard_and_relative_delays_as_editable_steps():
    macro = Macro((
        MacroEvent(40, "move", (120, 240)),
        MacroEvent(90, "mouse_down", "left"),
        MacroEvent(150, "mouse_up", "left"),
        MacroEvent(220, "scroll", (0, -2)),
        MacroEvent(300, "key_down", 30),
        MacroEvent(380, "key_up", 30),
    ))

    assert macro_to_task_steps(macro) == [
        "sleep(seconds=0.04)",
        "input_move(x=120, y=240)",
        "sleep(seconds=0.05)",
        'input_mouse_down(button="left")',
        "sleep(seconds=0.06)",
        'input_mouse_up(button="left")',
        "sleep(seconds=0.07)",
        "input_scroll(dx=0, dy=-2)",
        "sleep(seconds=0.08)",
        "input_key_down(scan_code=30)",
        "sleep(seconds=0.08)",
        "input_key_up(scan_code=30)",
    ]


def test_semantic_steps_merge_keys_and_extract_ocr_and_template_clicks() -> None:
    import numpy as np
    from gamesight.core.contracts import Rect
    from gamesight.input.macro import ClickSnapshot, macro_to_semantic_steps
    from gamesight.vision.ocr import TextLine

    macro = Macro((
        MacroEvent(50, "key_down", 1),
        MacroEvent(90, "key_up", 1),
        MacroEvent(800, "move", (500, 300)),
        MacroEvent(820, "mouse_down", "left"),
        MacroEvent(860, "mouse_up", "left"),
        MacroEvent(1500, "move", (100, 120)),
        MacroEvent(1520, "mouse_down", "left"),
        MacroEvent(1560, "mouse_up", "left"),
    ))
    frame = np.zeros((1080, 1920, 3), dtype=np.uint8)

    class FakeOcr:
        def __init__(self):
            self.calls = 0

        def read(self, _image, *, region=None, lang=""):
            self.calls += 1
            if self.calls == 1:
                return [TextLine("领取", 0.99, Rect(480, 285, 60, 32))]
            return []

    snapshots = [
        ClickSnapshot(820, (500, 300), (500, 300), frame=frame, button="left"),
        ClickSnapshot(1520, (100, 120), (100, 120), frame=frame, button="left"),
    ]

    steps = macro_to_semantic_steps(
        macro,
        snapshots=snapshots,
        ocr_reader=FakeOcr(),
        asset_registrar=lambda _frame, _pos, idx: f"asset://rec_icon_{idx}",
    )

    assert steps[0] == 'press_scan_codes(scan_code="Esc")'
    assert steps[1] == "sleep(seconds=0.73)"
    assert steps[2].startswith('find_text(text="领取", region="')
    assert 'timeout_seconds=10' in steps[2]
    assert steps[3] == "sleep(seconds=0.66)"
    assert steps[4] == 'find_template(path="asset://rec_icon_2", confidence=0.85, action="click", timeout_seconds=10)'
