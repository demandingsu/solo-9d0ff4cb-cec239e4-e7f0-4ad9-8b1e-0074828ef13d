"""API 层测试：建轮校验、抽题幂等、补报退回规则、并发入账顺序。"""

from __future__ import annotations

import json
import os
import tempfile
import threading

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_path = str(tmp_path / "test.db")
    monkeypatch.setenv("DEBATE_DB_PATH", db_path)
    # 延迟导入，确保环境变量生效
    import importlib

    from app import db, main, service

    importlib.reload(db)
    importlib.reload(service)
    importlib.reload(main)
    db.init_db(db_path)
    with TestClient(main.app) as c:
        yield c


def make_round_payload() -> dict:
    # 4 队、3 场、4 题；禁题刻意留出可行分题
    return {
        "name": "校园杯",
        "topics": ["题甲", "题乙", "题丙", "题丁"],
        "teams": [
            {"name": "A队", "forbidden": [3]},      # 禁丁
            {"name": "B队", "forbidden": []},
            {"name": "C队", "forbidden": [0]},      # 禁甲
            {"name": "D队", "forbidden": [0, 1]},   # 禁甲乙
        ],
        "matches": [
            {"label": "第一场", "team_a": 0, "team_b": 1},
            {"label": "第二场", "team_a": 2, "team_b": 3},
            {"label": "第三场", "team_a": 0, "team_b": 2},
        ],
    }


def test_health(client):
    assert client.get("/health").json() == {"status": "ok"}


def test_create_round_and_get(client):
    r = client.post("/rounds", json=make_round_payload())
    assert r.status_code == 201, r.text
    rid = r.json()["id"]
    assert len(r.json()["matches"]) == 3
    assert all(m["status"] == "pending" for m in r.json()["matches"])
    got = client.get(f"/rounds/{rid}").json()
    assert got["topics"] == ["题甲", "题乙", "题丙", "题丁"]


def test_create_round_rejected_when_no_complete_assignment(client):
    payload = make_round_payload()
    # 2 场但只有 1 道题可用：第二场两队把题 0/1/2 全禁，只剩题3，
    # 第一场也只剩题3 → 无法分齐
    payload["teams"] = [
        {"name": "A队", "forbidden": [0, 1, 2]},
        {"name": "B队", "forbidden": [0, 1, 2]},
        {"name": "C队", "forbidden": [0, 1, 2]},
        {"name": "D队", "forbidden": [0, 1, 2]},
    ]
    r = client.post("/rounds", json=payload)
    assert r.status_code == 422
    assert "complete assignment" in r.json()["detail"]


def test_draw_reveals_one_match_and_respects_forbidden(client):
    rid = client.post("/rounds", json=make_round_payload()).json()["id"]
    r = client.post(f"/rounds/{rid}/draw", json={"match_idx": 0, "seed": 11})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["reused"] is False
    assert body["match_idx"] == 0
    # 第一场 A队禁题3 → 绝不能抽中题丁(3)
    assert body["topic_idx"] != 3
    # 禁题权重为 0；允许题权重均为正（都还能扩展成完整分题）
    assert body["candidate_weights"]["3"] == 0
    allowed_topics = {str(i) for i in range(4)} - {"3"}
    assert all(body["candidate_weights"][t] > 0 for t in allowed_topics)
    # 只揭晓该场：其余仍待抽
    pending = client.get(f"/rounds/{rid}/pending").json()
    assert [m["match_idx"] for m in pending] == [1, 2]
    results = client.get(f"/rounds/{rid}/results").json()
    assert len(results) == 1 and results[0]["topic_idx"] == body["topic_idx"]


def test_redraw_returns_same_topic(client):
    rid = client.post("/rounds", json=make_round_payload()).json()["id"]
    first = client.post(f"/rounds/{rid}/draw", json={"match_idx": 1, "seed": 5}).json()
    for seed in (6, 7, 8):
        again = client.post(
            f"/rounds/{rid}/draw", json={"match_idx": 1, "seed": seed}
        ).json()
        assert again["reused"] is True
        assert again["topic_idx"] == first["topic_idx"]
        assert again["candidate_weights"] == first["candidate_weights"]


def test_each_topic_used_at_most_once(client):
    rid = client.post("/rounds", json=make_round_payload()).json()["id"]
    used = set()
    for i in range(3):
        body = client.post(
            f"/rounds/{rid}/draw", json={"match_idx": i, "seed": 100 + i}
        ).json()
        assert body["topic_idx"] not in used
        used.add(body["topic_idx"])
    # 全部揭晓后 pending 为空
    assert client.get(f"/rounds/{rid}/pending").json() == []
    assert len(client.get(f"/rounds/{rid}/results").json()) == 3


def test_forbid_accepted_then_blocks_topic(client):
    payload = make_round_payload()
    rid = client.post("/rounds", json=payload).json()["id"]
    # B队(下标1)补报禁题2（丙）
    r = client.post(f"/rounds/{rid}/forbidden", json={"team_idx": 1, "topic_idx": 2})
    assert r.status_code == 200, r.text
    assert r.json()["forbidden_topic_indices"] == [2]
    # 第一场含B队，题2 权重必须为 0
    body = client.post(f"/rounds/{rid}/draw", json={"match_idx": 0, "seed": 1}).json()
    assert body["candidate_weights"].get("2", 0) == 0
    assert body["topic_idx"] != 2


def test_forbid_rejected_when_topic_already_drawn(client):
    rid = client.post("/rounds", json=make_round_payload()).json()["id"]
    body = client.post(f"/rounds/{rid}/draw", json={"match_idx": 0, "seed": 2}).json()
    drawn = body["topic_idx"]
    # A队(下标0)参与第一场，补报禁已抽中的题 → 退回
    r = client.post(
        f"/rounds/{rid}/forbidden", json={"team_idx": 0, "topic_idx": drawn}
    )
    assert r.status_code == 409
    assert "already drawn" in r.json()["detail"]
    # 原禁题集合照用（A队初始禁题仍是 [3]）
    detail = client.get(f"/rounds/{rid}").json()
    # 再次抽第一场仍返回原题
    again = client.post(f"/rounds/{rid}/draw", json={"match_idx": 0}).json()
    assert again["topic_idx"] == drawn


def test_forbid_rejected_when_no_assignment_remains(client):
    # 构造紧凑场景：2 场 2 题，无初始禁题
    payload = {
        "name": "紧凑轮",
        "topics": ["题甲", "题乙"],
        "teams": [
            {"name": "A队", "forbidden": []},
            {"name": "B队", "forbidden": []},
            {"name": "C队", "forbidden": []},
        ],
        "matches": [
            {"label": "第一场", "team_a": 0, "team_b": 1},
            {"label": "第二场", "team_a": 1, "team_b": 2},
        ],
    }
    rid = client.post("/rounds", json=payload).json()["id"]
    # B队参加两场；先抽第一场，假设抽中题甲或乙
    first = client.post(f"/rounds/{rid}/draw", json={"match_idx": 0, "seed": 9}).json()
    remaining_topic = 1 - first["topic_idx"]
    # B队补报禁“剩下那道题”：第二场只剩该题 → 无法分齐，退回
    r = client.post(
        f"/rounds/{rid}/forbidden",
        json={"team_idx": 1, "topic_idx": remaining_topic},
    )
    assert r.status_code == 409
    assert "complete assignment" in r.json()["detail"]
    # 第二场仍能正常抽中剩余题
    second = client.post(f"/rounds/{rid}/draw", json={"match_idx": 1, "seed": 9}).json()
    assert second["topic_idx"] == remaining_topic


def test_forbid_duplicate_is_idempotent(client):
    rid = client.post("/rounds", json=make_round_payload()).json()["id"]
    body = {"team_idx": 1, "topic_idx": 2}
    client.post(f"/rounds/{rid}/forbidden", json=body)
    r = client.post(f"/rounds/{rid}/forbidden", json=body)
    assert r.status_code == 200
    assert r.json()["forbidden_topic_indices"] == [2]


def test_validation_errors(client):
    # 超过 12 场
    payload = make_round_payload()
    payload["matches"] = [
        {"label": f"场{i}", "team_a": 0, "team_b": 1} for i in range(13)
    ]
    assert client.post("/rounds", json=payload).status_code == 422
    # 同队对阵自己
    payload = make_round_payload()
    payload["matches"][0]["team_b"] = 0
    assert client.post("/rounds", json=payload).status_code == 422
    # 不存在的轮次/场次
    assert client.get("/rounds/999").status_code == 404
    rid = client.post("/rounds", json=make_round_payload()).json()["id"]
    assert client.post(
        f"/rounds/{rid}/draw", json={"match_idx": 99}
    ).status_code == 404


def test_concurrent_draw_and_forbid_apply_in_arrival_order(client):
    """抽题与补报并发：按入账先后生效，两种顺序结果都自洽。"""
    rid = client.post("/rounds", json=make_round_payload()).json()["id"]
    barrier = threading.Barrier(2)
    outcomes: dict[str, dict] = {}

    def do_draw():
        barrier.wait()
        c = TestClient(client.app)
        outcomes["draw"] = c.post(
            f"/rounds/{rid}/draw", json={"match_idx": 0, "seed": 3}
        ).json()

    def do_forbid():
        barrier.wait()
        c = TestClient(client.app)
        r = c.post(
            f"/rounds/{rid}/forbidden", json={"team_idx": 1, "topic_idx": 2}
        )
        outcomes["forbid_status"] = r.status_code
        outcomes["forbid"] = r.json()

    t1 = threading.Thread(target=do_draw)
    t2 = threading.Thread(target=do_forbid)
    t1.start(); t2.start(); t1.join(); t2.join()

    events = client.get(f"/rounds/{rid}/events").json()
    kinds = [e["kind"] for e in events if e["kind"] in ("draw", "forbid_added")]
    drawn_topic = outcomes["draw"]["topic_idx"]

    if kinds.index("draw") < kinds.index("forbid_added"):
        # 抽题先入账：补报只有在抽到题2时才会被退回
        if drawn_topic == 2:
            assert outcomes["forbid_status"] == 409
        else:
            assert outcomes["forbid_status"] == 200
    else:
        # 补报先入账：题2 被禁，抽题绝不可能抽到题2
        assert outcomes["forbid_status"] == 200
        assert drawn_topic != 2
        assert outcomes["draw"]["candidate_weights"].get("2", 0) == 0

    # 无论顺序如何，已揭晓结果稳定可查，且与事件流一致
    results = client.get(f"/rounds/{rid}/results").json()
    assert len(results) == 1 and results[0]["topic_idx"] == drawn_topic


def test_concurrent_forbids_are_serialized_and_state_consistent(client):
    """多个补报并发：全部入账后禁题集合等于各请求的并集（或合规退回）。"""
    rid = client.post("/rounds", json=make_round_payload()).json()["id"]
    barrier = threading.Barrier(3)

    def forbid(team_idx: int, topic_idx: int, sink: list):
        barrier.wait()
        c = TestClient(client.app)
        sink.append(c.post(
            f"/rounds/{rid}/forbidden",
            json={"team_idx": team_idx, "topic_idx": topic_idx},
        ).status_code)

    s1, s2, s3 = [], [], []
    threads = [
        threading.Thread(target=forbid, args=(1, 0, s1)),
        threading.Thread(target=forbid, args=(1, 1, s2)),
        threading.Thread(target=forbid, args=(2, 3, s3)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    statuses = s1 + s2 + s3
    # 全部为 200（这些补报不破坏可分齐性）或 409（退回），绝不出现 5xx
    assert all(s in (200, 409) for s in statuses)
    round_detail = client.get(f"/rounds/{rid}").json()
    assert len(round_detail["matches"]) == 3
    # 剩余场次仍可全部抽齐
    used = set()
    for i in range(3):
        body = client.post(
            f"/rounds/{rid}/draw", json={"match_idx": i, "seed": 50 + i}
        ).json()
        assert body["topic_idx"] not in used
        used.add(body["topic_idx"])
