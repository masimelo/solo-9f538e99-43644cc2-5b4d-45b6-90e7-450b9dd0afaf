"""演练冻结测试：确认计时、确认超时撤回、父子组交错解除、失败重试。"""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from tests.drill_fake import DrillKernel


@pytest.fixture
def kernel(tmp_path):
    k = DrillKernel(tmp_path)
    yield k
    k.stop()


@pytest.fixture
def drill_client(kernel):
    app = create_app(kernel.settings())
    with TestClient(app) as client:
        client.app = app  # type: ignore[attr-defined]
        yield client


def _wait_ticket(client, ticket: str, predicate, timeout: float = 8.0) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = client.get(f"/api/drill/freezes/{ticket}").json()
        if predicate(last):
            return last
        time.sleep(0.03)
    raise AssertionError(f"ticket {ticket} state not reached; last={last}")


def test_groups_visible(drill_client):
    resp = drill_client.get("/api/drill/groups")
    assert resp.status_code == 200
    body = resp.json()
    assert body["available"] is True and body["enabled"] is True
    assert [g["group"] for g in body["groups"]] == ["parent", "child-a", "child-b"]
    paths = {g["group"]: g["path"] for g in body["groups"]}
    assert paths["parent"] == "/cgdoctor-drill"
    assert all(g["effective_state"] == "thawed" for g in body["groups"])


def test_freeze_confirm_starts_timer_and_auto_releases(drill_client, kernel):
    resp = drill_client.post(
        "/api/drill/freezes", json={"group": "child-a", "pause_seconds": 0.8}
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    ticket = body["ticket"]

    frozen = _wait_ticket(drill_client, ticket, lambda b: b["status"] == "frozen")
    assert frozen["confirmed_at"] is not None
    assert frozen["deadline_at"] is not None
    assert frozen["observation"]["effective_state"] == "frozen"
    assert frozen["observation"]["frozen_by"] == ["self"]
    assert frozen["observation"]["events"]["frozen"] == 1
    # 计时起点必须是 confirmed_at；deadline 与 confirmed 相隔 pause_seconds。
    from datetime import datetime

    confirmed = datetime.fromisoformat(frozen["confirmed_at"])
    deadline = datetime.fromisoformat(frozen["deadline_at"])
    assert (deadline - confirmed).total_seconds() == pytest.approx(0.8, abs=0.05)

    released = _wait_ticket(drill_client, ticket, lambda b: b["status"] == "released", timeout=6)
    assert released["release_reason"] == "expired"
    assert kernel.flag("child-a") == 0
    assert kernel.wait_events_thawed("child-a")
    released = drill_client.get(f"/api/drill/freezes/{ticket}").json()
    assert released["observation"]["effective_state"] == "thawed"
    assert released["released_at"] is not None


def test_second_request_on_same_group_rejected_until_released(drill_client, kernel):
    first = drill_client.post(
        "/api/drill/freezes", json={"group": "child-a", "pause_seconds": 5}
    ).json()
    second = drill_client.post(
        "/api/drill/freezes", json={"group": "child-a", "pause_seconds": 5}
    )
    assert second.status_code == 409
    detail = second.json()["detail"]
    assert detail["code"] == "group_busy"
    assert detail["ticket"] == first["ticket"]

    # 另一组可以同时受理
    other = drill_client.post(
        "/api/drill/freezes", json={"group": "child-b", "pause_seconds": 1}
    )
    assert other.status_code == 201


def test_confirmation_timeout_rolls_back(kernel):
    kernel.ignore_groups.add("child-a")
    app = create_app(kernel.settings())
    with TestClient(app) as client:
        resp = client.post(
            "/api/drill/freezes", json={"group": "child-a", "pause_seconds": 5}
        )
        assert resp.status_code == 201, resp.text
        ticket = resp.json()["ticket"]
        final = _wait_ticket(
            client, ticket, lambda b: b["status"] in ("confirm_timeout", "rollback_failed")
        )
        assert final["status"] == "confirm_timeout"
        assert final["release_reason"] == "confirmation_timeout"
        assert final["release_error"] and "未从 cgroup.events 读到 frozen 1" in final["release_error"]
        assert final["confirmed_at"] is None and final["deadline_at"] is None
        # 撤回后本组自身冻结标记必须归零
        assert kernel.flag("child-a") == 0
        assert final["observation"]["effective_state"] == "thawed"
        # 已结束，不占用组
        again = client.post("/api/drill/freezes", json={"group": "child-a", "pause_seconds": 1})
        assert again.status_code == 201


def test_early_release_and_parent_child_interleaving(drill_client, kernel):
    """父组解除后：仍在暂停期的子组持续冻结，其余子组随父组恢复。"""
    parent = drill_client.post(
        "/api/drill/freezes", json={"group": "parent", "pause_seconds": 6}
    ).json()
    _wait_ticket(drill_client, parent["ticket"], lambda b: b["status"] == "frozen")

    child_a = drill_client.post(
        "/api/drill/freezes", json={"group": "child-a", "pause_seconds": 6}
    ).json()
    _wait_ticket(drill_client, child_a["ticket"], lambda b: b["status"] == "frozen")

    # 子组 B 没有自己的申请，但父组冻结使它实际冻结
    groups = {g["group"]: g for g in drill_client.get("/api/drill/groups").json()["groups"]}
    assert groups["child-b"]["self_freeze_flag"] == 0
    assert groups["child-b"]["effective_state"] == "frozen"
    assert groups["child-b"]["frozen_by"] == ["ancestor:/cgdoctor-drill"]
    assert groups["child-a"]["frozen_by"] == ["self", "ancestor:/cgdoctor-drill"]

    # 提前解除父组
    released_parent = drill_client.post(f"/api/drill/freezes/{parent['ticket']}/release")
    assert released_parent.status_code == 200
    parent_view = _wait_ticket(drill_client, parent["ticket"], lambda b: b["status"] == "released")
    assert parent_view["release_reason"] == "early_release"

    # 等模拟内核刷新 events
    assert kernel.wait_until(lambda: kernel.events_frozen("child-a") == 1)
    assert kernel.wait_until(lambda: kernel.events_frozen("child-b") == 0)

    child_a_view = drill_client.get(f"/api/drill/freezes/{child_a['ticket']}").json()
    assert child_a_view["status"] == "frozen"  # 仍在自己的暂停期
    assert child_a_view["observation"]["effective_state"] == "frozen"
    assert child_a_view["observation"]["frozen_by"] == ["self"]
    assert child_a_view["remaining_seconds"] > 0

    groups = {g["group"]: g for g in drill_client.get("/api/drill/groups").json()["groups"]}
    assert groups["child-a"]["effective_state"] == "frozen"
    assert groups["child-b"]["effective_state"] == "thawed"

    # 子组 A 提前解除后恢复
    drill_client.post(f"/api/drill/freezes/{child_a['ticket']}/release")
    child_a_done = _wait_ticket(
        drill_client, child_a["ticket"], lambda b: b["status"] == "released"
    )
    assert kernel.wait_events_thawed("child-a")
    child_a_done = drill_client.get(f"/api/drill/freezes/{child_a['ticket']}").json()
    assert child_a_done["observation"]["effective_state"] == "thawed"


def test_child_release_while_parent_still_frozen_shows_frozen_due_to_ancestor(
    drill_client, kernel
):
    parent = drill_client.post(
        "/api/drill/freezes", json={"group": "parent", "pause_seconds": 6}
    ).json()
    _wait_ticket(drill_client, parent["ticket"], lambda b: b["status"] == "frozen")
    child = drill_client.post(
        "/api/drill/freezes", json={"group": "child-b", "pause_seconds": 6}
    ).json()
    _wait_ticket(drill_client, child["ticket"], lambda b: b["status"] == "frozen")

    drill_client.post(f"/api/drill/freezes/{child['ticket']}/release")
    child_view = _wait_ticket(drill_client, child["ticket"], lambda b: b["status"] == "released")
    # 本组自己已解除，但父组仍冻结——如实显示为冻结
    assert child_view["observation"]["self_freeze_flag"] == 0
    assert kernel.wait_until(lambda: kernel.events_frozen("child-b") == 1)
    refreshed = drill_client.get(f"/api/drill/freezes/{child['ticket']}").json()
    assert refreshed["observation"]["effective_state"] == "frozen"
    assert refreshed["observation"]["events"]["frozen"] == 1
    assert refreshed["observation"]["frozen_by"] == ["ancestor:/cgdoctor-drill"]
    assert refreshed["status"] == "released"

    drill_client.post(f"/api/drill/freezes/{parent['ticket']}/release")


def test_release_failure_reports_reason_and_retry_succeeds(drill_client, kernel):
    body = drill_client.post(
        "/api/drill/freezes", json={"group": "child-a", "pause_seconds": 5}
    ).json()
    ticket = body["ticket"]
    _wait_ticket(drill_client, ticket, lambda b: b["status"] == "frozen")

    kernel.make_freeze_readonly("child-a")
    resp = drill_client.post(f"/api/drill/freezes/{ticket}/release")
    assert resp.status_code == 200
    failed = _wait_ticket(drill_client, ticket, lambda b: b["status"] == "release_failed")
    assert failed["release_error"]
    # 实际状态仍冻结（本组自己的标记仍是 1）
    assert failed["observation"]["effective_state"] == "frozen"
    assert failed["observation"]["self_freeze_flag"] == 1
    assert kernel.flag("child-a") == 1

    # 仍不可写时重试：接口允许，但会如实返回新的失败原因
    still_failing = drill_client.post(f"/api/drill/freezes/{ticket}/retry-release")
    assert still_failing.status_code == 200
    still_body = still_failing.json()
    assert still_body["status"] == "release_failed"
    assert still_body["release_error"] and "Permission denied" in still_body["release_error"]

    kernel.make_freeze_writable("child-a")
    retried = drill_client.post(f"/api/drill/freezes/{ticket}/retry-release")
    assert retried.status_code == 200, retried.text
    retried_body = retried.json()
    assert retried_body["status"] == "released"
    assert retried_body["release_reason"] == "retry_release"
    assert retried_body["release_attempts"] >= 2
    assert kernel.flag("child-a") == 0
    assert kernel.wait_events_thawed("child-a")
    assert drill_client.get(f"/api/drill/freezes/{ticket}").json()["observation"][
        "effective_state"
    ] == "thawed"


def test_retry_release_rejected_for_healthy_ticket(drill_client, kernel):
    body = drill_client.post(
        "/api/drill/freezes", json={"group": "child-b", "pause_seconds": 3}
    ).json()
    ticket = body["ticket"]
    _wait_ticket(drill_client, ticket, lambda b: b["status"] == "frozen")
    resp = drill_client.post(f"/api/drill/freezes/{ticket}/retry-release")
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "release_not_allowed"
    drill_client.post(f"/api/drill/freezes/{ticket}/release")


def test_pause_validation_and_unknown_ticket(drill_client):
    assert drill_client.post(
        "/api/drill/freezes", json={"group": "child-a", "pause_seconds": 0}
    ).status_code == 422
    assert drill_client.post(
        "/api/drill/freezes", json={"group": "child-a", "pause_seconds": 999}
    ).status_code == 422
    assert drill_client.post(
        "/api/drill/freezes", json={"group": "not-a-group", "pause_seconds": 1}
    ).status_code == 422
    assert drill_client.get("/api/drill/freezes/nope").status_code == 404
    assert drill_client.post("/api/drill/freezes/nope/release").status_code == 404
    assert drill_client.post("/api/drill/freezes/nope/retry-release").status_code == 404


def test_drill_disabled_returns_503(tmp_path):
    from app.config import Settings

    cg = tmp_path / "cgroup"
    cg.mkdir()
    (cg / "cgroup.controllers").write_text("cpu\n", encoding="utf-8")
    app = create_app(
        Settings(cgroup_root=str(cg), proc_root=str(tmp_path / "proc"), drill_enabled=False)
    )
    with TestClient(app) as client:
        groups = client.get("/api/drill/groups").json()
        assert groups["available"] is False
        resp = client.post(
            "/api/drill/freezes", json={"group": "child-a", "pause_seconds": 1}
        )
        assert resp.status_code == 503
        assert resp.json()["detail"]["code"] == "drill_unavailable"
        # 诊断功能不受影响
        assert client.get("/healthz").status_code == 200


def test_list_freezes(drill_client, kernel):
    a = drill_client.post(
        "/api/drill/freezes", json={"group": "child-a", "pause_seconds": 1}
    ).json()
    b = drill_client.post(
        "/api/drill/freezes", json={"group": "child-b", "pause_seconds": 1}
    ).json()
    listing = drill_client.get("/api/drill/freezes").json()
    tickets = [item["ticket"] for item in listing]
    assert a["ticket"] in tickets and b["ticket"] in tickets
    drill_client.post(f"/api/drill/freezes/{a['ticket']}/release")
    drill_client.post(f"/api/drill/freezes/{b['ticket']}/release")
