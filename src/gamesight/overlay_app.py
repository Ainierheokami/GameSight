"""Standalone, window-attached GameSight HUD launcher."""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from threading import Thread

from gamesight.core.overlay import LogOverlay
from gamesight.storage import app_paths


def _format_audit_event(event: dict[str, object]) -> str | None:
    """Render both the current and early audit-record formats."""

    action = event.get("action") or event.get("tool")
    if not isinstance(action, str):
        return None
    arguments = event.get("arguments")
    if arguments is None:
        arguments = {key: value for key, value in event.items() if key not in {"at", "action", "tool"}}
    return f"MCP {action}: {arguments}"


def _follow_input_audit(overlay: LogOverlay, audit_path: Path) -> None:
    """Show MCP input activity in the HUD without coupling the processes."""

    position = 0
    while True:
        try:
            with audit_path.open("r", encoding="utf-8") as audit_file:
                audit_file.seek(position)
                for line in audit_file:
                    event = json.loads(line)
                    message = _format_audit_event(event)
                    if message:
                        overlay.write(message)
                position = audit_file.tell()
        except FileNotFoundError:
            pass
        except (OSError, json.JSONDecodeError) as error:
            overlay.write(f"Overlay audit read error: {error}")
        time.sleep(0.25)


def main() -> None:
    parser = argparse.ArgumentParser(description="Attach the GameSight HUD to a game window.")
    parser.add_argument("--hwnd", required=True, type=int, help="Target game window handle (decimal)")
    parser.add_argument("--audit-log", type=Path, default=app_paths.var_dir / "logs" / "mcp-input.jsonl")
    arguments = parser.parse_args()

    overlay = LogOverlay(lines=4, close_when_target_lost=True)
    overlay.attach_to_window(arguments.hwnd)
    overlay.write("GameSight HUD attached")
    overlay.write("Capture: DXcam preferred | Input: SendInput")
    Thread(target=_follow_input_audit, args=(overlay, arguments.audit_log), daemon=True).start()
    try:
        while not overlay.target_lost.wait(1):
            pass
    except KeyboardInterrupt:
        return


if __name__ == "__main__":
    main()
