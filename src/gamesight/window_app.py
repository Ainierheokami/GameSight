"""Global shortcut launcher for generic desktop-window sizing."""

from __future__ import annotations

import argparse

from gamesight.input.hotkeys import HotkeyService
from gamesight.windowing import WindowController, parse_aspect, parse_size


def _parse_binding(value: str) -> tuple[str, str, tuple[int, int]]:
    """Parse ``<ctrl>+<alt>+1=1920x1080`` or ``...=16:9``."""

    try:
        combo, target = value.split("=", maxsplit=1)
    except ValueError as error:
        raise ValueError("Binding must look like <ctrl>+<alt>+1=1920x1080") from error
    if "x" in target.lower():
        return combo, "size", parse_size(target)
    return combo, "aspect", parse_aspect(target)


def main() -> None:
    parser = argparse.ArgumentParser(description="Resize the focused window or run global window-size shortcuts.")
    parser.add_argument("--resize", metavar="WIDTHxHEIGHT", help="Resize the foreground window client area once")
    parser.add_argument("--aspect", metavar="WIDTH:HEIGHT", help="Keep foreground width and apply an aspect ratio once")
    parser.add_argument(
        "--bind",
        action="append",
        default=[],
        metavar="COMBO=TARGET",
        help="Global shortcut, e.g. '<ctrl>+<alt>+1=1920x1080' or '<ctrl>+<alt>+2=16:9'; repeatable",
    )
    arguments = parser.parse_args()
    controller = WindowController()

    if arguments.resize:
        print(controller.resize_foreground_client(*parse_size(arguments.resize)).json())
    if arguments.aspect:
        print(controller.resize_foreground_aspect(*parse_aspect(arguments.aspect)).json())
    if not arguments.bind:
        return

    commands: dict[str, tuple[str, tuple[int, int]]] = {}
    bindings: dict[str, str] = {}
    for index, binding in enumerate(arguments.bind):
        combo, operation, target = _parse_binding(binding)
        command_name = f"window-{index}"
        bindings[combo] = command_name
        commands[command_name] = operation, target
    hotkeys = HotkeyService(bindings)
    hotkeys.start()
    print("GameSight window shortcuts active. Press Ctrl+C to stop.")
    try:
        while True:
            command_name = hotkeys.events.get()
            operation, target = commands[command_name]
            result = (
                controller.resize_foreground_client(*target)
                if operation == "size"
                else controller.resize_foreground_aspect(*target)
            )
            print(result.json())
    except KeyboardInterrupt:
        hotkeys.stop()


if __name__ == "__main__":
    main()
