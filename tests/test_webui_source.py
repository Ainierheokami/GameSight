from pathlib import Path


WEBUI_SOURCE = Path(__file__).parents[1] / "webui" / "src"


def test_capture_buttons_use_the_spaced_action_group() -> None:
    app = (WEBUI_SOURCE / "App.tsx").read_text(encoding="utf-8")
    styles = (WEBUI_SOURCE / "App.css").read_text(encoding="utf-8")

    assert app.count('<div className="capture-actions">') == 1
    action_start = app.index('<div className="capture-actions">')
    action_group = app[action_start : app.index("</div>", action_start)]
    assert all(label in action_group for label in ("刷新帧", "附着 HUD", "关闭捕获", "关闭 HUD"))
    assert ".capture-actions" in styles
