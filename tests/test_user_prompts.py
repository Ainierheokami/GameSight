import json
import threading
import time
import pytest
from fastapi.testclient import TestClient

from gamesight import mcp_server
from gamesight.core.user_prompts import UserPromptBroker
from gamesight.web import app as web_app
from gamesight.web.app import app

client = TestClient(app, base_url="http://127.0.0.1:8787")


@pytest.fixture(autouse=True)
def _isolated_broker(monkeypatch: pytest.MonkeyPatch):
    broker = UserPromptBroker()
    monkeypatch.setattr(web_app, "user_prompt_broker", broker)
    return broker


def test_broker_create_wake_and_respond() -> None:
    broker = UserPromptBroker()
    created = broker.create_prompt(
        question="今天想刷什么材料？",
        options=["干员经验", "钱币收集", "技能提升"],
        game_id="game_02",
        default_option="干员经验",
    )
    prompt_id = str(created["prompt_id"])
    assert created["state"] == "pending"
    assert created["terminal"] is False

    def _delayed_reply() -> None:
        time.sleep(0.08)
        broker.respond(prompt_id, selected_options=["钱币收集"], answer_text="顺便留 80 理智")

    t = threading.Thread(target=_delayed_reply)
    t.start()
    started = time.monotonic()
    result = broker.get_prompt(prompt_id, wait_seconds=3.0)
    elapsed = time.monotonic() - started
    t.join()

    assert elapsed < 1.5
    assert result["state"] == "answered"
    assert result["terminal"] is True
    assert result["selected_options"] == ["钱币收集"]
    assert result["answer_text"] == "顺便留 80 理智"


def test_broker_validation_cancel_and_expiry() -> None:
    broker = UserPromptBroker()
    with pytest.raises(ValueError):
        broker.create_prompt(question="  ")
    with pytest.raises(ValueError):
        broker.create_prompt(question="测试", options=[], allow_custom=False)

    created = broker.create_prompt(
        question="选择要刷的本",
        options=["干员经验", "干员进阶"],
        multi_select=False,
        allow_custom=False,
    )
    pid = str(created["prompt_id"])

    with pytest.raises(ValueError):
        broker.respond(pid, selected_options=["不存在的选项"])
    with pytest.raises(ValueError):
        broker.respond(pid, selected_options=["干员经验", "干员进阶"])
    with pytest.raises(ValueError):
        broker.respond(pid, answer_text="自定义")

    cancelled = broker.cancel(pid, reason="手动跳过")
    assert cancelled["state"] == "cancelled"
    assert cancelled["cancel_reason"] == "手动跳过"
    with pytest.raises(RuntimeError):
        broker.respond(pid, selected_options=["干员经验"])

    exp = broker.create_prompt(question="将过期", timeout_seconds=10.0)
    rec = broker._prompts[str(exp["prompt_id"])]
    rec.expires_at_mono = time.monotonic() - 1.0
    expired = broker.get_prompt(str(exp["prompt_id"]))
    assert expired["state"] == "expired"
    assert expired["terminal"] is True


def test_web_agent_prompt_endpoints_and_execution_status(_isolated_broker: UserPromptBroker) -> None:
    resp = client.post(
        "/api/agent/prompts",
        json={
            "title": "选择清体力材料",
            "question": "请选择今日协议空间目标",
            "options": ["干员经验", "钱币收集"],
            "multi_select": True,
            "game_id": "game_02",
        },
    )
    assert resp.status_code == 200
    prompt_id = resp.json()["prompt"]["prompt_id"]

    status_resp = client.get("/api/execution/status")
    assert status_resp.status_code == 200
    pending = status_resp.json()["pending_prompts"]
    assert len(pending) == 1
    assert pending[0]["prompt_id"] == prompt_id

    bad_resp = client.post(f"/api/agent/prompts/{prompt_id}/respond", json={"selected_options": []})
    assert bad_resp.status_code == 422

    ok_resp = client.post(
        f"/api/agent/prompts/{prompt_id}/respond",
        json={"selected_options": ["干员经验", "钱币收集"], "answer_text": "平均刷"},
    )
    assert ok_resp.status_code == 200
    assert ok_resp.json()["prompt"]["state"] == "answered"

    dup_resp = client.post(
        f"/api/agent/prompts/{prompt_id}/respond",
        json={"selected_options": ["干员经验"]},
    )
    assert dup_resp.status_code == 409

    status_after = client.get("/api/execution/status")
    assert status_after.json()["pending_prompts"] == []


def test_mcp_ask_user_poll_and_cancel_roundtrip(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mcp_server, "_capture_backend", lambda: "local")
    with pytest.raises(RuntimeError, match="WebUI"):
        mcp_server.ask_user("需要确认")

    monkeypatch.setattr(mcp_server, "_capture_backend", lambda: "web")

    def fake_web_json(method: str, path: str, payload: dict[str, object] | None = None, *, timeout: float = 10.0):
        if method == "POST":
            res = client.post(path, json=payload)
        else:
            res = client.get(path)
        assert res.status_code < 400, res.text
        return res.json()

    monkeypatch.setattr(mcp_server, "_web_json", fake_web_json)

    asked = mcp_server.ask_user(
        question="是否立刻喝理智药剂？",
        options=["使用 1 瓶", "不用了，直接结束"],
        wait_seconds=0.0,
    )
    prompt_id = str(asked["prompt_id"])
    assert asked["state"] == "pending"
    assert asked["answered"] is False
    assert asked["async_continuation"]["poll_tool"] == "get_user_answer"

    client.post(f"/api/agent/prompts/{prompt_id}/respond", json={"selected_options": ["使用 1 瓶"]})
    polled = mcp_server.get_user_answer(prompt_id=prompt_id, wait_seconds=0.0)
    assert polled["state"] == "answered"
    assert polled["answered"] is True
    assert polled["selected_options"] == ["使用 1 瓶"]
    assert polled["async_continuation"]["terminal"] is True

    asked2 = mcp_server.ask_user(question="待取消测试", wait_seconds=0.0)
    cancelled = mcp_server.cancel_user_prompt(str(asked2["prompt_id"]), reason="超时放弃")
    assert cancelled["state"] == "cancelled"
    assert cancelled["answered"] is False
