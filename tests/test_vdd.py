"""Parsec VDD 一键安装与原生 IOCTL 虚拟显示器生命周期测试。"""

from __future__ import annotations

from pathlib import Path

from gamesight import vdd
from gamesight.windowing import MonitorInfo


MAIN_ONLY = [MonitorInfo(0, 0, 0, 2512, 1232, True, r"\\.\DISPLAY15", "Zako Display Adapter")]


def test_vdd_manager_install_and_lifecycle(monkeypatch, tmp_path: Path) -> None:
    manager = vdd.ParsecVddManager()
    installer = tmp_path / "parsec-vdd-0.45.0.0.exe"
    installer.write_bytes(b"MZ" + b"\x00" * 120_000)

    device_states = iter([
        [],
        [],
        [r"\\?\root#parsec#vda#0000#{00b41627-04c4-429e-a26e-0265cf50c8fa}"],
        [r"\\?\root#parsec#vda#0000#{00b41627-04c4-429e-a26e-0265cf50c8fa}"],
    ])
    monkeypatch.setattr(vdd, "find_parsec_vdd_device_paths", lambda: next(device_states, [r"\\?\fake-vdd"]))
    monkeypatch.setattr(vdd, "download_parsec_vdd_installer", lambda **_k: installer)

    installed_calls = []
    monkeypatch.setattr(vdd, "_run_elevated_installer", lambda path, timeout_seconds=60: installed_calls.append(path))
    monkeypatch.setattr(vdd, "_open_vdd_handle", lambda _path: 999)
    monkeypatch.setattr(vdd, "_close_vdd_handle", lambda _handle: None)

    ioctl_calls = []

    def fake_ioctl(handle: int, code: int, data: bytes = b"") -> int:
        ioctl_calls.append((handle, code, data))
        if code == vdd._VDD_IOCTL_VERSION:
            return 45
        if code == vdd._VDD_IOCTL_ADD:
            return 0
        return 0

    monkeypatch.setattr(vdd, "_vdd_ioctl", fake_ioctl)
    monkeypatch.setattr(manager, "_ensure_heartbeat", lambda: None)

    install_res = manager.install(cache_dir=tmp_path)
    assert install_res["installed"] is True
    assert install_res["already_installed"] is False
    assert install_res["driver_version"] == 45
    assert installed_calls == [installer]

    monitor_states = iter([
        [MonitorInfo(0, 0, 0, 2512, 1232, True, r"\\.\DISPLAY15", "Zako Display Adapter")],
        [
            MonitorInfo(0, 0, 0, 2512, 1232, True, r"\\.\DISPLAY15", "Zako Display Adapter"),
            MonitorInfo(1, 2512, 0, 1920, 1080, False, r"\\.\DISPLAY16", "Parsec Virtual Display Adapter"),
        ],
        [
            MonitorInfo(0, 0, 0, 2512, 1232, True, r"\\.\DISPLAY15", "Zako Display Adapter"),
            MonitorInfo(1, 2512, 0, 1920, 1080, False, r"\\.\DISPLAY16", "Parsec Virtual Display Adapter"),
        ],
        [MonitorInfo(0, 0, 0, 2512, 1232, True, r"\\.\DISPLAY15", "Zako Display Adapter")],
    ])
    monkeypatch.setattr(vdd, "list_monitors", lambda: next(monitor_states, MAIN_ONLY))
    mode_calls = []
    monkeypatch.setattr(vdd, "set_display_mode", lambda dev, w, h, hz: mode_calls.append((dev, w, h, hz)) or True)

    added = manager.add_display("1920x1080", refresh_rate=60, settle_seconds=0.0, auto_install=False)
    assert added["added"] is True
    assert added["vdd_index"] == 0
    assert mode_calls == [(r"\\.\DISPLAY16", 1920, 1080, 60)]

    removed = manager.remove_display("all")
    assert removed["removed"] is True
    assert removed["removed_indices"] == [0]
    assert any(code == vdd._VDD_IOCTL_REMOVE and data == b"\x00\x00" for _, code, data in ioctl_calls)


def test_vdd_auto_teardown_when_managed_windows_exit(monkeypatch) -> None:
    import time

    manager = vdd.ParsecVddManager(watch_interval_seconds=0.05)
    monkeypatch.setattr(vdd, "find_parsec_vdd_device_paths", lambda: [r"\\?\fake-vdd"])
    monkeypatch.setattr(vdd, "_open_vdd_handle", lambda _path: 999)
    monkeypatch.setattr(vdd, "_close_vdd_handle", lambda _handle: None)

    ioctl_calls = []

    def fake_ioctl(handle: int, code: int, data: bytes = b"") -> int:
        ioctl_calls.append((handle, code, data))
        if code == vdd._VDD_IOCTL_ADD:
            return 0
        return 0

    monkeypatch.setattr(vdd, "_vdd_ioctl", fake_ioctl)
    monkeypatch.setattr(manager, "_ensure_heartbeat", lambda: None)

    monitor_states = iter([
        [MonitorInfo(0, 0, 0, 1920, 1080, True, r"\\.\DISPLAY1", "Primary")],
        [
            MonitorInfo(0, 0, 0, 1920, 1080, True, r"\\.\DISPLAY1", "Primary"),
            MonitorInfo(1, 1920, 0, 1920, 1080, False, r"\\.\DISPLAY16", "Parsec Virtual Display Adapter"),
        ],
        [MonitorInfo(0, 0, 0, 1920, 1080, True, r"\\.\DISPLAY1", "Primary")],
    ])
    monkeypatch.setattr(vdd, "list_monitors", lambda: next(monitor_states, []))
    monkeypatch.setattr(vdd, "set_display_mode", lambda *_a: True)

    alive_windows = {101: True, 202: True}
    alive_pids = {1001: True, 2002: True}
    monkeypatch.setattr(vdd, "_get_window_pid", lambda hwnd: {101: 1001, 202: 2002}.get(hwnd))
    monkeypatch.setattr(vdd, "_is_window_alive", lambda hwnd: alive_windows.get(hwnd, False))
    monkeypatch.setattr(vdd, "_is_process_alive", lambda pid: alive_pids.get(pid, False))

    released = []
    monkeypatch.setattr(vdd, "_release_cursor_on_teardown", lambda: released.append(True))
    teardown_events = []
    manager.add_teardown_listener(lambda expired: teardown_events.append([item.hwnd for item in expired]))

    manager.add_display("1920x1080", settle_seconds=0.0, auto_install=False)
    # 尚未注册任何托管窗口时（手动创建的空屏），巡检不会误拆
    assert manager.reconcile_managed_windows()["auto_removed"] is False

    # 物理副屏窗口不纳入 Parsec VDD 托管
    assert (
        manager.register_managed_window(
            999,
            process_name="notepad.exe",
            device_name=r"\\.\DISPLAY2",
            adapter_name="NVIDIA GeForce",
        )
        is False
    )

    assert (
        manager.register_managed_window(
            101,
            process_name="chrome.exe",
            device_name=r"\\.\DISPLAY16",
            adapter_name="Parsec Virtual Display Adapter",
        )
        is True
    )
    assert (
        manager.register_managed_window(
            202,
            process_name="chrome.exe",
            device_name=r"\\.\DISPLAY16",
            adapter_name="Parsec Virtual Display Adapter",
        )
        is True
    )

    # 窗口 202 先关闭，窗口 101 仍在运行 -> 保留虚拟屏
    alive_windows[202] = False
    mid = manager.reconcile_managed_windows()
    assert mid["auto_removed"] is False
    assert mid["remaining"] == 1
    assert manager.status()["active_indices"] == [0]

    # 最后一个托管进程 1001 意外退出 -> 后台巡检自动拔除虚拟屏并解除锁鼠
    alive_pids[1001] = False
    deadline = time.monotonic() + 2.0
    while (manager.status()["active_indices"] or not teardown_events) and time.monotonic() < deadline:
        time.sleep(0.03)

    assert manager.status()["active_indices"] == []
    assert manager.status()["managed_windows"] == []
    assert released == [True]
    assert teardown_events == [[101]]
    assert any(code == vdd._VDD_IOCTL_REMOVE and data == b"\x00\x00" for _, code, data in ioctl_calls)
    manager.close()


def test_vdd_add_display_attaches_disconnected_parsec_monitor(monkeypatch) -> None:
    manager = vdd.ParsecVddManager()
    monkeypatch.setattr(vdd, "find_parsec_vdd_device_paths", lambda: [r"\\?\fake-vdd"])
    monkeypatch.setattr(vdd, "_open_vdd_handle", lambda _path: 999)
    monkeypatch.setattr(vdd, "_close_vdd_handle", lambda _handle: None)
    monkeypatch.setattr(vdd, "_vdd_ioctl", lambda _h, code, _d=b"": 0 if code == vdd._VDD_IOCTL_ADD else 0)
    monkeypatch.setattr(manager, "_ensure_heartbeat", lambda: None)

    primary = MonitorInfo(0, 0, 0, 2296, 1080, True, r"\\.\DISPLAY42", "Zako Display Adapter")
    extended = MonitorInfo(1, 2296, 0, 1920, 1080, False, r"\\.\DISPLAY16", "Parsec Virtual Display Adapter")
    attached = {"done": False}

    def fake_monitors():
        return [primary, extended] if attached["done"] else [primary]

    attach_calls = []

    def fake_attach(w, h, hz=60, *, active_devices=None):
        attach_calls.append((w, h, hz, set(active_devices or set())))
        attached["done"] = True
        return r"\\.\DISPLAY16"

    monkeypatch.setattr(vdd, "list_monitors", fake_monitors)
    monkeypatch.setattr(vdd, "_attach_unattached_parsec_display", fake_attach)
    monkeypatch.setattr(vdd, "set_display_mode", lambda *_a: True)

    res = manager.add_display("1920x1080", refresh_rate=60, settle_seconds=1.5, auto_install=False)
    assert len(attach_calls) == 1
    assert attach_calls[0][:3] == (1920, 1080, 60)
    assert res["new_monitors"] and res["new_monitors"][0]["device_name"] == r"\\.\DISPLAY16"
    manager.close()


def test_user_screen_keeps_its_resolution_when_the_layout_changes(monkeypatch) -> None:
    from gamesight.windowing import MonitorInfo

    modes = {"streamed": (1872, 872, 60), "game": (1920, 1080, 60)}
    calls: list[tuple] = []
    monkeypatch.setattr(vdd, "list_monitors", lambda: [
        MonitorInfo(index=0, x=0, y=0, width=1872, height=872, is_primary=True, device_name="streamed", adapter_name="Zako Display Adapter"),
        MonitorInfo(index=1, x=1872, y=0, width=1920, height=1080, is_primary=False, device_name="game", adapter_name="Parsec Virtual Display Adapter"),
    ])
    monkeypatch.setattr(vdd, "current_display_mode", modes.get)
    monkeypatch.setattr(vdd, "set_display_mode", lambda *args: calls.append(args) or True)

    vdd._keep_user_screens({"streamed": (2512, 1232, 60), "unplugged": (800, 600, 60)})
    assert calls == [("streamed", 2512, 1232, 60)]  # 虚拟屏和已经拔掉的屏不动

    calls.clear()
    vdd._keep_user_screens({"streamed": (1872, 872, 60)})
    assert calls == []
