from pathlib import Path


ROOT = Path(__file__).parents[1]


def test_webui_launcher_elevates_before_touching_the_service_port() -> None:
    launcher = (ROOT / "start_webui.bat").read_text(encoding="utf-8")

    assert "WindowsPrincipal" in launcher
    assert "-Verb RunAs" in launcher
    assert launcher.index("WindowsPrincipal") < launcher.index("LocalPort 8787")
