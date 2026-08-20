"""Browser acceptance task specification: Ctrl+L → type URL → Enter → verify capture."""
TASK_NAME = "test"
STEPS = ("foreground_window", "press_chord(Ctrl+L)", "type_text(https://www.baidu.com)", "press_scan_codes(Enter)", "capture_and_verify")
