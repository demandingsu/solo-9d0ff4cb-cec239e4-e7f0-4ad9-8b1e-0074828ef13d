"""端到端演示脚本：对运行中的服务走一遍完整业务流程。

用法（先启动服务）：
    python scripts/demo.py
可选环境变量 BASE_URL 指向其他地址。

演示两件事：
1. 单轮：抽题、同场重抽幂等、补报退回、补报生效、抽完剩余；
2. 两轮并办：一轮补报/抽题时，另一轮照常抽题，流水各自按入账先后。
"""

from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.request

BASE_URL = os.environ.get("BASE_URL", "http://127.0.0.1:8000")


def call(method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        BASE_URL + path,
        data=data,
        headers={"Content-Type": "application/json"},
        method=method,
    )
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


ROUND_1 = {
    "name": "金秋杯",
    "topics": ["人工智能伦理", "内卷", "躺平", "全球化退潮"],
    "teams": [
        {"name": "春风队", "forbidden": [3]},
        {"name": "夏雨队", "forbidden": []},
        {"name": "秋霜队", "forbidden": [0]},
        {"name": "冬雪队", "forbidden": [0, 1]},
    ],
    "matches": [
        {"label": "初赛一", "team_a": 0, "team_b": 1},
        {"label": "初赛二", "team_a": 2, "team_b": 3},
        {"label": "决赛", "team_a": 0, "team_b": 2},
    ],
}


def demo_round_1() -> None:
    print("1) 建轮（4 题 / 4 队 / 3 场，含初始禁题）")
    status, body = call("POST", "/rounds", ROUND_1)
    assert status == 201, body
    rid = body["id"]
    print(f"   -> round {rid} 创建成功，建轮时已校验可分齐全部场次\n")

    print("2) 抽初赛一（权重=固定该题后的剩余完备匹配数，禁题权重为0）")
    status, body = call("POST", f"/rounds/{rid}/draw", {"match_idx": 0, "seed": 7})
    print(f"   -> {status} 抽中题{body['topic_idx']}《{body['topic_title']}》，"
          f"权重 {body['candidate_weights']}\n")

    print("3) 再抽初赛一（幂等，返回原题，不新增流水）")
    status, body2 = call("POST", f"/rounds/{rid}/draw", {"match_idx": 0, "seed": 999})
    assert body2["reused"] is True and body2["topic_idx"] == body["topic_idx"]
    print(f"   -> reused=True，仍是题{body2['topic_idx']}\n")

    print("4) 领队补报禁题：春风队补禁已抽中的题 → 必须退回，规则照用")
    status, body = call("POST", f"/rounds/{rid}/forbidden",
                        {"team_idx": 0, "topic_idx": body["topic_idx"]})
    print(f"   -> {status} {body['detail']}\n")

    print("5) 合法补报：夏雨队补禁题2")
    status, body = call("POST", f"/rounds/{rid}/forbidden",
                        {"team_idx": 1, "topic_idx": 2})
    print(f"   -> {status} 现行禁题 {body['forbidden_topic_indices']}\n")

    print("6) 抽完剩余场次，确认每题只用一次")
    used = {body2["topic_idx"]}
    for idx in (1, 2):
        status, body = call("POST", f"/rounds/{rid}/draw", {"match_idx": idx, "seed": 7})
        assert body["topic_idx"] not in used
        used.add(body["topic_idx"])
        print(f"   -> {body['label']} 抽中题{body['topic_idx']}《{body['topic_title']}》")
    print()

    print("7) 查询已揭晓结果与待抽场次")
    _, results = call("GET", f"/rounds/{rid}/results")
    _, pending = call("GET", f"/rounds/{rid}/pending")
    print(f"   -> 已揭晓 {len(results)} 场，待抽 {len(pending)} 场")
    _, events = call("GET", f"/rounds/{rid}/events")
    print("   入账流水：")
    for e in events:
        print(f"     #{e['seq']} {e['kind']} {e['detail']}")


def demo_two_rounds() -> None:
    print("\n8) 两轮并办（每轮 4 题 3 场；用相同模型便于对照权重）")
    ids = []
    for name in ("甲轮", "乙轮"):
        payload = dict(ROUND_1, name=name)
        status, body = call("POST", "/rounds", payload)
        assert status == 201, body
        ids.append(body["id"])
    r1, r2 = ids
    print(f"   -> 甲轮 round {r1}，乙轮 round {r2}\n")

    results: dict[str, dict] = {}
    statuses: dict[str, int] = {}

    def draw(rid: int) -> None:
        statuses[f"draw{rid}"], results[f"draw{rid}"] = call(
            "POST", f"/rounds/{rid}/draw", {"match_idx": 0, "seed": 8}
        )

    def forbid(rid: int) -> None:
        statuses[f"forbid{rid}"], results[f"forbid{rid}"] = call(
            "POST", f"/rounds/{rid}/forbidden", {"team_idx": 1, "topic_idx": 2}
        )

    threads = [
        threading.Thread(target=draw, args=(r1,)),
        threading.Thread(target=forbid, args=(r1,)),
        threading.Thread(target=draw, args=(r2,)),
        threading.Thread(target=forbid, args=(r2,)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    for rid in (r1, r2):
        d = results[f"draw{rid}"]
        f_status = statuses[f"forbid{rid}"]
        f = results[f"forbid{rid}"]
        if f_status == 200:
            forbid_msg = f"补报入账，禁题 {f['forbidden_topic_indices']}"
        else:
            forbid_msg = f"补报 {f_status} 退回（{f['detail']}）"
        print(f"   -> round {rid}: 抽中题{d['topic_idx']}《{d['topic_title']}》，"
              f"权重 {d['candidate_weights']}；{forbid_msg}")
    # 补报与抽题同轮并发时，按入账先后生效：流水顺序即生效顺序
    for rid in (r1, r2):
        _, events = call("GET", f"/rounds/{rid}/events")
        print(f"   round {rid} 流水: " +
              " -> ".join(e["kind"] for e in events))
    # 同场重抽：返回原题、原权重，流水不增加
    d = results[f"draw{r1}"]
    again = call("POST", f"/rounds/{r1}/draw", {"match_idx": 0, "seed": 777})[1]
    assert again["reused"] is True and again["topic_idx"] == d["topic_idx"]
    assert again["candidate_weights"] == d["candidate_weights"]
    _, events = call("GET", f"/rounds/{r1}/events")
    print(f"   -> 甲轮重抽返回原题与原权重，流水条数仍为 {len(events)}")


def main() -> None:
    demo_round_1()
    demo_two_rounds()


if __name__ == "__main__":
    main()
