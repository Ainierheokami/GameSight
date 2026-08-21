import time
from pathlib import Path
from gamesight.core.logging_service import LogService


def test_logging_persistence_and_hydration(tmp_path: Path):
    logs_dir = tmp_path / "logs"
    service = LogService(logs_dir=logs_dir, max_entries=50, retention_days=7)

    service.info("SYSTEM", "测试启动事件 1", {"k1": "v1"})
    service.warn("SCRIPT", "测试警告事件 2")
    service.error("TASK", "测试错误事件 3", {"err": "fake_error"})

    # 等待异步落盘
    time.sleep(0.8)
    service.close()

    # 验证磁盘文件已生成
    txt_files = list(logs_dir.glob("gamesight-*.log"))
    jsonl_files = list(logs_dir.glob("gamesight-events-*.jsonl"))
    assert len(txt_files) >= 1
    assert len(jsonl_files) >= 1

    content = txt_files[0].read_text(encoding="utf-8")
    assert "测试启动事件 1" in content
    assert "测试警告事件 2" in content
    assert "测试错误事件 3" in content

    # 验证归档列表查询
    archives = service.list_archives()
    assert len(archives) >= 1
    today_str = archives[0]["date"]

    # 验证历史查询
    entries = service.get_archive_entries(today_str, category="SCRIPT")
    assert any("测试警告事件 2" in e.get("message", "") for e in entries)

    # 验证导出文件
    export_file = service.get_export_file(today_str)
    assert export_file is not None and export_file.is_file()

    # 验证温启动回填 (Hydration on restart)
    new_service = LogService(logs_dir=logs_dir, max_entries=50, retention_days=7)
    cached_logs = new_service.list(limit=10)
    assert len(cached_logs) >= 3
    assert any("测试启动事件 1" in e.message for e in cached_logs)
    new_service.close()
