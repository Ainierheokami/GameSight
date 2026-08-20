from gamesight.input.macro import Macro, MacroEvent, MacroReplayer
class Fake:
    def __init__(self): self.calls=[]
    def key_down(self,x): self.calls.append(("down",x))
    def key_up(self,x): self.calls.append(("up",x))
    def move_to(self,x,y): self.calls.append(("move",x,y))
    def mouse_down(self,x): self.calls.append(("md",x))
    def mouse_up(self,x): self.calls.append(("mu",x))
def test_replay_releases_pressed_inputs_after_completion():
    fake=Fake(); assert MacroReplayer().play(Macro((MacroEvent(0,"key_down",30),MacroEvent(0,"mouse_down","left"))),fake)
    assert ("up",30) in fake.calls and ("mu","left") in fake.calls
