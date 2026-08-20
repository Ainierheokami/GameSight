from pathlib import Path


WEBUI_SOURCE = Path(__file__).parents[1] / "webui" / "src"


def test_capture_buttons_use_the_spaced_action_group() -> None:
    app = (WEBUI_SOURCE / "App.tsx").read_text(encoding="utf-8")
    styles = (WEBUI_SOURCE / "App.css").read_text(encoding="utf-8")

    assert '<div className="capture-actions">' in app
    assert ".capture-actions" in styles
