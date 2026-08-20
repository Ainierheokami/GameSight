from pathlib import Path


ROOT = Path(__file__).parents[1]


def test_webui_launcher_elevates_before_touching_the_service_port() -> None:
    launcher_path = ROOT / "start_webui.bat"
    raw_launcher = launcher_path.read_bytes()
    launcher = raw_launcher.decode("utf-8")

    assert "WindowsPrincipal" in launcher
    assert "-Verb RunAs" in launcher
    assert launcher.index("WindowsPrincipal") < launcher.index("LocalPort 8787")
    assert b"\n" not in raw_launcher.replace(b"\r\n", b"")
