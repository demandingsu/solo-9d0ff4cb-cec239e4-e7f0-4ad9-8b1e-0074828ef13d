"""API 层测试：建轮校验、抽题幂等、补报退回规则、并发入账顺序、多轮并办。"""

from __future__ import annotations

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


# ---------------------------------------------------------------- 多轮并行

def test_two_rounds_progress_independently(client):
    """两轮并办：一轮抽题/补报不影响另一轮的结果与权重。"""
    p1 = make_round_payload()
    p1["name"] = "甲轮"
    p2 = make_round_payload()
    p2["name"] = "乙轮"
    r1 = client.post("/rounds", json=p1).json()["id"]
    r2 = client.post("/rounds", json=p2).json()["id"]

    # 交替抽题与补报，两轮互不干扰
    d1 = client.post(f"/rounds/{r1}/draw", json={"match_idx": 0, "seed": 21}).json()
    d2 = client.post(f"/rounds/{r2}/draw", json={"match_idx": 0, "seed": 22}).json()
    assert set(d1["candidate_weights"]) == set(d2["candidate_weights"])
    assert d1["candidate_weights"] == d2["candidate_weights"]

    f1 = client.post(f"/rounds/{r1}/forbidden", json={"team_idx": 1, "topic_idx": 2})
    assert f1.status_code == 200
    # 甲轮补报后，甲轮第一场再抽仍然是原题（幂等），乙轮不受影响
    again1 = client.post(f"/rounds/{r1}/draw", json={"match_idx": 0}).json()
    assert again1["reused"] is True and again1["topic_idx"] == d1["topic_idx"]
    again2 = client.post(f"/rounds/{r2}/draw", json={"match_idx": 0}).json()
    assert again2["reused"] is True and again2["topic_idx"] == d2["topic_idx"]

    # 两轮的流水各自独立，序号全局递增但绝不串轮
    e1 = client.get(f"/rounds/{r1}/events").json()
    e2 = client.get(f"/rounds/{r2}/events").json()
    assert all(e["round_id"] == r1 for e in e1)
    assert all(e["round_id"] == r2 for e in e2)
    assert [e["kind"] for e in e1] == ["round_created", "draw", "forbid_added"]
    assert [e["kind"] for e in e2] == ["round_created", "draw"]

    for rid in (r1, r2):
        assert client.get(f"/rounds/{rid}/pending").json() == [
            {"match_idx": 1, "label": "第二场", "team_a": "C队", "team_b": "D队"},
            {"match_idx": 2, "label": "第三场", "team_a": "A队", "team_b": "C队"},
        ]


def test_rounds_can_draw_concurrently(client):
    """两轮同时在多个线程里抽题/补报：全部成功，结果自洽、无 5xx。"""
    p1 = make_round_payload()
    p1["name"] = "甲轮"
    p2 = make_round_payload()
    p2["name"] = "乙轮"
    r1 = client.post("/rounds", json=p1).json()["id"]
    r2 = client.post("/rounds", json=p2).json()["id"]

    barrier = threading.Barrier(6)
    errors: list[str] = []

    def draw(rid: int, match_idx: int, seed: int):
        barrier.wait()
        c = TestClient(client.app)
        r = c.post(f"/rounds/{rid}/draw", json={"match_idx": match_idx, "seed": seed})
        if r.status_code != 200:
            errors.append(f"draw {rid}/{match_idx}: {r.status_code} {r.text}")

    def forbid(rid: int, team_idx: int, topic_idx: int):
        barrier.wait()
        c = TestClient(client.app)
        r = c.post(
            f"/rounds/{rid}/forbidden",
            json={"team_idx": team_idx, "topic_idx": topic_idx},
        )
        if r.status_code not in (200, 409):
            errors.append(f"forbid {rid}/{team_idx}/{topic_idx}: {r.status_code} {r.text}")

    threads = [
        threading.Thread(target=draw, args=(r1, 0, 31)),
        threading.Thread(target=draw, args=(r1, 1, 32)),
        threading.Thread(target=draw, args=(r2, 0, 33)),
        threading.Thread(target=draw, args=(r2, 1, 34)),
        threading.Thread(target=forbid, args=(r1, 1, 2)),
        threading.Thread(target=forbid, args=(r2, 1, 2)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []

    for rid in (r1, r2):
        # 各轮内两场抽中的题互不相同；已抽题不违规（B队补报禁题2 若入账则题2 不应被该队场次抽中）
        results = client.get(f"/rounds/{rid}/results").json()
        assert len(results) == 2
        assert results[0]["topic_idx"] != results[1]["topic_idx"]
        events = client.get(f"/rounds/{rid}/events").json()
        assert [e["kind"] for e in events][0] == "round_created"
        assert len(events) <= 4
        # 剩余场次仍可抽齐
        rest = client.post(f"/rounds/{rid}/draw", json={"match_idx": 2, "seed": 35}).json()
        assert rest["topic_idx"] not in {m["topic_idx"] for m in results}


def test_redraw_does_not_add_event_and_rejected_forbid_keeps_state(client):
    """同场重抽只回显原题、流水只记首次；补报退回时结果/禁题/流水都不变。"""
    rid = client.post("/rounds", json=make_round_payload()).json()["id"]
    first = client.post(f"/rounds/{rid}/draw", json={"match_idx": 0, "seed": 1}).json()
    client.post(f"/rounds/{rid}/draw", json={"match_idx": 0, "seed": 2})
    client.post(f"/rounds/{rid}/draw", json={"match_idx": 0, "seed": 3})
    events = client.get(f"/rounds/{rid}/events").json()
    assert [e["kind"] for e in events] == ["round_created", "draw"]

    # 补报已抽中的题 → 409，禁题集合与流水均不变
    r = client.post(
        f"/rounds/{rid}/forbidden", json={"team_idx": 0, "topic_idx": first["topic_idx"]}
    )
    assert r.status_code == 409
    assert client.get(f"/rounds/{rid}/events").json() == events
    detail = client.get(f"/rounds/{rid}").json()
    assert detail["matches"][0]["drawn_topic_idx"] == first["topic_idx"]

    # 剩余无法分齐的补报同样退回，不落禁题（紧凑场景）
    tight = {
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
    rid2 = client.post("/rounds", json=tight).json()["id"]
    d = client.post(f"/rounds/{rid2}/draw", json={"match_idx": 0, "seed": 9}).json()
    before = client.get(f"/rounds/{rid2}/events").json()
    rr = client.post(
        f"/rounds/{rid2}/forbidden", json={"team_idx": 1, "topic_idx": 1 - d["topic_idx"]}
    )
    assert rr.status_code == 409
    assert client.get(f"/rounds/{rid2}/events").json() == before
    # 该队禁题仍为空（没有落库）
    got = client.post(f"/rounds/{rid2}/draw", json={"match_idx": 1, "seed": 9}).json()
    assert got["topic_idx"] == 1 - d["topic_idx"]


def test_write_failure_keeps_previous_results_and_forbidden(client, monkeypatch):
    """落库中途失败：抽题结果/禁题集合回滚，本次不记流水。"""
    from app import service

    rid = client.post("/rounds", json=make_round_payload()).json()["id"]
    first = client.post(f"/rounds/{rid}/draw", json={"match_idx": 0, "seed": 2}).json()
    events_before = client.get(f"/rounds/{rid}/events").json()
    forbidden_before = client.get(f"/rounds/{rid}").json()

    def boom(*_args, **_kwargs):
        raise RuntimeError("simulated write failure")

    monkeypatch.setattr(service, "_append_event", boom)
    # 让异常透出为 500，而不是测试客户端直接抛出
    with TestClient(client.app, raise_server_exceptions=False) as failing:
        r = failing.post(f"/rounds/{rid}/draw", json={"match_idx": 1, "seed": 3})
        assert r.status_code == 500
        r2 = failing.post(f"/rounds/{rid}/forbidden", json={"team_idx": 1, "topic_idx": 2})
        assert r2.status_code == 500

    # 失败后：第一场仍是原题，第二场仍未揭晓，禁题与流水均未变
    assert [m["match_idx"] for m in client.get(f"/rounds/{rid}/results").json()] == [0]
    got = client.get(f"/rounds/{rid}").json()
    assert got["matches"][0]["drawn_topic_idx"] == first["topic_idx"]
    assert got["matches"][1]["status"] == "pending"
    assert client.get(f"/rounds/{rid}/events").json() == events_before
    assert got["teams"] == forbidden_before["teams"]

    # 恢复后仍可正常抽题与补报
    monkeypatch.undo()
    r3 = client.post(f"/rounds/{rid}/draw", json={"match_idx": 1, "seed": 3})
    assert r3.status_code == 200, r3.text
    r4 = client.post(f"/rounds/{rid}/forbidden", json={"team_idx": 1, "topic_idx": 2})
    assert r4.status_code == 200, r4.text


def test_one_round_drawing_does_not_block_another_round(client, monkeypatch):
    """一轮计算权重时，另一轮的抽题/补报仍能入账（按轮加锁、短写事务）。"""
    from app import service

    p1 = make_round_payload()
    p1["name"] = "慢轮"
    p2 = make_round_payload()
    p2["name"] = "快轮"
    r1 = client.post("/rounds", json=p1).json()["id"]
    r2 = client.post("/rounds", json=p2).json()["id"]

    orig = service.matching.weighted_draw
    entered = threading.Event()
    release = threading.Event()
    other_done = threading.Event()

    def slow_draw(*args, **kwargs):
        # 慢轮先发起抽题，因此第一次进入权重计算的一定是慢轮；
        # 让它在“计算中”停住，验证快轮仍能完成整笔入账。
        if not entered.is_set():
            entered.set()
            assert release.wait(timeout=5), "other round made no progress"
        return orig(*args, **kwargs)

    monkeypatch.setattr(service.matching, "weighted_draw", slow_draw)

    def slow():
        c = TestClient(client.app)
        r = c.post(f"/rounds/{r1}/draw", json={"match_idx": 0, "seed": 1})
        assert r.status_code == 200, r.text

    def fast():
        assert entered.wait(timeout=5)
        c = TestClient(client.app)
        r = c.post(f"/rounds/{r2}/draw", json={"match_idx": 0, "seed": 2})
        assert r.status_code == 200, r.text
        rf = c.post(f"/rounds/{r2}/forbidden", json={"team_idx": 1, "topic_idx": 2})
        assert rf.status_code == 200, rf.text
        other_done.set()
        release.set()

    t_slow = threading.Thread(target=slow, name="slow-round")
    t_fast = threading.Thread(target=fast, name="fast-round")
    t_slow.start(); t_fast.start()
    t_slow.join(timeout=10); t_fast.join(timeout=10)
    assert other_done.is_set()
    assert not t_slow.is_alive() and not t_fast.is_alive()

    # 两轮都完整入账：慢轮 1 条 draw，快轮 1 条 draw + 1 条 forbid
    e1 = client.get(f"/rounds/{r1}/events").json()
    e2 = client.get(f"/rounds/{r2}/events").json()
    assert [e["kind"] for e in e1] == ["round_created", "draw"]
    assert [e["kind"] for e in e2] == ["round_created", "draw", "forbid_added"]


def test_same_round_draw_rechecks_at_final_write(client, monkeypatch):
    """同轮抽题与补报撞车：补报先入账 → 抽题按最新禁题重算，不得抽中该题。

    正常部署下同轮写操作由轮锁串行，此场景不会发生；这里临时去掉轮锁，
    专门验证“读快照→落库”之间的复核逻辑（也覆盖未来多进程部署的兜底）。
    """
    import contextlib

    from app import service

    rid = client.post("/rounds", json=make_round_payload()).json()["id"]
    orig = service.matching.weighted_draw
    entered = threading.Event()
    release = threading.Event()

    def slow_draw(*args, **kwargs):
        # 该用例只有 draw 线程会进入权重计算
        entered.set()
        assert release.wait(timeout=5), "forbid made no progress"
        return orig(*args, **kwargs)

    monkeypatch.setattr(service.matching, "weighted_draw", slow_draw)
    monkeypatch.setattr(service, "round_lock", lambda _rid: contextlib.nullcontext())
    out: dict = {}

    def draw():
        c = TestClient(client.app)
        out["draw"] = c.post(
            f"/rounds/{rid}/draw", json={"match_idx": 0, "seed": 4}
        ).json()

    def forbid():
        assert entered.wait(timeout=5)
        c = TestClient(client.app)
        r = c.post(f"/rounds/{rid}/forbidden", json={"team_idx": 1, "topic_idx": 2})
        out["forbid_status"] = r.status_code
        out["forbid"] = r.json()
        release.set()

    t1 = threading.Thread(target=draw, name="draw-thread")
    t2 = threading.Thread(target=forbid, name="forbid-thread")
    t1.start(); t2.start()
    t1.join(timeout=10); t2.join(timeout=10)

    # 补报在抽题读快照之后、落库之前入账：抽题落库时按最新禁题复核，
    # 若原权重里题2 会被抽中，则改抽其他题（等价于补报先生效）
    assert out["forbid_status"] == 200
    assert out["draw"]["topic_idx"] != 2
    assert out["draw"]["candidate_weights"]["2"] == 0
    results = client.get(f"/rounds/{rid}/results").json()
    assert len(results) == 1 and results[0]["topic_idx"] != 2
    # 流水严格按入账先后：先补报、后抽题
    kinds = [e["kind"] for e in client.get(f"/rounds/{rid}/events").json()]
    assert kinds == ["round_created", "forbid_added", "draw"]

