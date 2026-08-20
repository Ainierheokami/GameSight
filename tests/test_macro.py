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
