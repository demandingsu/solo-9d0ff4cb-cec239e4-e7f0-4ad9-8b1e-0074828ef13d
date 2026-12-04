"""业务逻辑：建轮、抽题、补报禁题、查询。

并发模型（单进程单容器部署）：

* 每轮一把 ``round_lock``：同一轮的抽题/补报串行，按抢到锁的先后入账；
  不同轮的请求互不阻塞，可同时抽题、补报。
* 锁内先读快照、做纯计算（权重 / 可行性），最后才进短写事务落库。
  落库时再次复核快照未被同轮的其他请求改写（轮锁保证同轮不会改，
  但保留校验以防将来锁被绕过），失败则整体回滚、不记流水。
"""

from __future__ import annotations

import json
import random
import sqlite3

from . import matching
from .db import get_conn, round_lock, transaction
from .schemas import DrawIn, ForbidIn, RoundCreate


class ServiceError(Exception):
    """业务校验失败（映射为 HTTP 4xx）。"""

    def __init__(self, status_code: int, message: str):
        self.status_code = status_code
        super().__init__(message)


# ---------------------------------------------------------------- 读取辅助

def _load_round(conn: sqlite3.Connection, round_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM rounds WHERE id = ?", (round_id,)).fetchone()
    if row is None:
        raise ServiceError(404, f"round {round_id} not found")
    return row


def _forbidden_map(conn: sqlite3.Connection, round_id: int, topic_count: int) -> list[int]:
    """返回每队的禁题位掩码列表（按下标对齐）。"""
    teams = conn.execute(
        "SELECT idx FROM teams WHERE round_id = ? ORDER BY idx", (round_id,)
    ).fetchall()
    masks = [0] * len(teams)
    rows = conn.execute(
        """
        SELECT t.idx AS team_idx, f.topic_idx
        FROM team_forbidden f JOIN teams t ON t.id = f.team_id
        WHERE f.round_id = ?
        """,
        (round_id,),
    ).fetchall()
    for r in rows:
        masks[r["team_idx"]] |= 1 << r["topic_idx"]
    assert len(masks) == len(teams)
    return masks


def _allowed_masks(
    conn: sqlite3.Connection, round_id: int, topic_count: int
) -> list[int]:
    """每个场次的允许辩题掩码：全集去掉两队禁题。"""
    full = (1 << topic_count) - 1
    forb = _forbidden_map(conn, round_id, topic_count)
    matches = conn.execute(
        """
        SELECT m.idx, ta.idx AS a_idx, tb.idx AS b_idx
        FROM matches m
        JOIN teams ta ON ta.id = m.team_a
        JOIN teams tb ON tb.id = m.team_b
        WHERE m.round_id = ?
        ORDER BY m.idx
        """,
        (round_id,),
    ).fetchall()
    return [full & ~(forb[m["a_idx"]] | forb[m["b_idx"]]) for m in matches]


def _pending_state(
    conn: sqlite3.Connection,
    round_id: int,
    topic_count: int,
    extra_forbidden: tuple[int, int] | None = None,
) -> tuple[list[int], list[int], list[int]]:
    """返回 ``(待抽场次 idx, 各自剩余允许掩码, 已用辩题掩码)``。

    * 已揭晓场次不进入待抽列表；
    * 已揭晓场次用过的辩题从所有待抽场次的允许集合中剔除；
    * ``extra_forbidden=(team_id, topic_idx)`` 用于补报可行性模拟：
      只从该队参与的待抽场次允许集合中去掉该题，不改数据库。
    """
    allowed = _allowed_masks(conn, round_id, topic_count)
    used = 0
    pending_idx: list[int] = []
    masks: list[int] = []
    for m in conn.execute(
        """
        SELECT m.idx, m.team_a, m.team_b, m.drawn_topic_idx
        FROM matches m WHERE m.round_id = ? ORDER BY m.idx
        """,
        (round_id,),
    ):
        if m["drawn_topic_idx"] is not None:
            used |= 1 << m["drawn_topic_idx"]
            continue
        mask = allowed[m["idx"]]
        if extra_forbidden is not None and (
            m["team_a"] == extra_forbidden[0] or m["team_b"] == extra_forbidden[0]
        ):
            mask &= ~(1 << extra_forbidden[1])
        pending_idx.append(m["idx"])
        masks.append(mask)
    masks = [row & ~used for row in masks]
    return pending_idx, masks, used


def _weights_dict(weights: list[int]) -> dict[str, int]:
    """权重列表 → {辩题下标字符串: 权重}，原样存库并回显。"""
    return {str(i): w for i, w in enumerate(weights)}


def _append_event(
    conn: sqlite3.Connection, round_id: int, kind: str, detail: dict
) -> None:
    """在写事务内追加一条入账流水；与业务变更同事务提交。"""
    conn.execute(
        "INSERT INTO event_log(round_id, kind, detail) VALUES (?, ?, ?)",
        (round_id, kind, json.dumps(detail)),
    )


# ---------------------------------------------------------------- 建轮

def create_round(payload: RoundCreate) -> int:
    n_topics = len(payload.topics)
    n_teams = len(payload.teams)
    for m in payload.matches:
        if m.team_a >= n_teams or m.team_b >= n_teams:
            raise ServiceError(422, "match references unknown team index")
    for t in payload.teams:
        bad = [i for i in t.forbidden if i >= n_topics]
        if bad:
            raise ServiceError(422, f"forbidden topic index out of range: {bad}")

    # 预演一遍禁题掩码，确认建轮时就能分齐所有场次
    forb = [0] * n_teams
    for i, t in enumerate(payload.teams):
        for f in t.forbidden:
            forb[i] |= 1 << f
    full = (1 << n_topics) - 1
    allowed = [full & ~(forb[m.team_a] | forb[m.team_b]) for m in payload.matches]
    if matching.count_matchings(allowed) == 0:
        raise ServiceError(
            422,
            "cannot build a complete assignment: some match has no allowed topic "
            "or no perfect matching covers all matches under the given forbidden sets",
        )

    with transaction() as conn:
        cur = conn.execute("INSERT INTO rounds(name, topic_count) VALUES (?, ?)",
                           (payload.name, n_topics))
        round_id = cur.lastrowid
        conn.executemany(
            "INSERT INTO topics(round_id, idx, title) VALUES (?, ?, ?)",
            [(round_id, i, title) for i, title in enumerate(payload.topics)],
        )
        conn.executemany(
            "INSERT INTO teams(round_id, idx, name) VALUES (?, ?, ?)",
            [(round_id, i, t.name) for i, t in enumerate(payload.teams)],
        )
        team_pk = {
            r["idx"]: r["id"]
            for r in conn.execute(
                "SELECT id, idx FROM teams WHERE round_id = ?", (round_id,)
            )
        }
        conn.executemany(
            "INSERT INTO matches(round_id, idx, label, team_a, team_b) "
            "VALUES (?, ?, ?, ?, ?)",
            [
                (round_id, i, m.label, team_pk[m.team_a], team_pk[m.team_b])
                for i, m in enumerate(payload.matches)
            ],
        )
        conn.executemany(
            "INSERT INTO team_forbidden(round_id, team_id, topic_idx) VALUES (?, ?, ?)",
            [
                (round_id, team_pk[i], f)
                for i, t in enumerate(payload.teams)
                for f in t.forbidden
            ],
        )
        conn.execute(
            "INSERT INTO event_log(round_id, kind, detail) VALUES (?, ?, ?)",
            (round_id, "round_created",
             json.dumps({"matches": len(payload.matches), "topics": n_topics})),
        )
    return round_id


# ---------------------------------------------------------------- 抽题

def draw(round_id: int, payload: DrawIn) -> dict:
    # 只在本轮锁内串行；其他轮次不等待本轮的读快照与权重计算。
    with round_lock(round_id):
        rng = random.Random(payload.seed) if payload.seed is not None else random

        # 1) 读快照并做纯计算（不持有 SQLite 写事务）
        with get_conn() as conn:
            _load_round(conn, round_id)
            match = conn.execute(
                "SELECT * FROM matches WHERE round_id = ? AND idx = ?",
                (round_id, payload.match_idx),
            ).fetchone()
            if match is None:
                raise ServiceError(
                    404, f"match {payload.match_idx} not found in round {round_id}"
                )

            # 已揭晓：再次抽返回原题（幂等），不改库、不新增流水
            if match["drawn_topic_idx"] is not None:
                weights = json.loads(match["draw_weights"] or "{}")
                return _draw_response(conn, round_id, match, reused=True, weights=weights)

            topic_count = conn.execute(
                "SELECT topic_count FROM rounds WHERE id = ?", (round_id,)
            ).fetchone()["topic_count"]
            pending_idx, remaining, _ = _pending_state(conn, round_id, topic_count)
            snapshot_idx = pending_idx
            pos = pending_idx.index(payload.match_idx)

            if matching.count_matchings(remaining) == 0:
                # 正常流程不应出现：补报拦截保证始终可分齐
                raise ServiceError(409, "remaining matches can no longer be fully assigned")

            topic_idx, weights = matching.weighted_draw(
                remaining, pos, rng, topic_count=topic_count
            )

        # 2) 短写事务：按最新已揭晓结果/禁题复核并落库；
        #    任何失败都整体回滚，原有结果与禁题不变、本次不记流水。
        with transaction() as conn:
            row = conn.execute(
                "SELECT * FROM matches WHERE round_id = ? AND idx = ?",
                (round_id, payload.match_idx),
            ).fetchone()
            if row is None:
                raise ServiceError(
                    404, f"match {payload.match_idx} not found in round {round_id}"
                )
            if row["drawn_topic_idx"] is not None:
                # 快照后被同轮其他请求抢先入账：按入账先后，本次只回显已入账结果
                return _draw_response(
                    conn, round_id, row, reused=True,
                    weights=json.loads(row["draw_weights"] or "{}"),
                )
            topic_count = conn.execute(
                "SELECT topic_count FROM rounds WHERE id = ?", (round_id,)
            ).fetchone()["topic_count"]
            pending_idx, latest, _ = _pending_state(conn, round_id, topic_count)
            pos_now = pending_idx.index(payload.match_idx)
            weights_obj = _weights_dict(weights)
            if pending_idx != snapshot_idx or latest != remaining:
                # 读快照到落库之间同轮的已揭晓结果/禁题已变化：
                # 以入账时点为准重算权重并重抽，保证以最新禁题与已揭晓题为前提。
                try:
                    topic_idx, weights = matching.weighted_draw(
                        latest, pos_now, rng, topic_count=topic_count
                    )
                except ValueError:
                    raise ServiceError(
                        409,
                        "remaining matches can no longer be fully assigned; "
                        "please retry the draw",
                    )
                weights_obj = _weights_dict(weights)
            if not (latest[pos_now] & (1 << topic_idx)):
                raise ServiceError(
                    409, "concurrent change in this round; please retry the draw"
                )
            conn.execute(
                "UPDATE matches SET drawn_topic_idx = ?, drawn_at = datetime('now'), "
                "draw_weights = ? WHERE id = ?",
                (topic_idx, json.dumps(weights_obj), row["id"]),
            )
            _append_event(
                conn, round_id, "draw",
                {"match_idx": payload.match_idx, "topic_idx": topic_idx},
            )
            row = conn.execute("SELECT * FROM matches WHERE id = ?", (row["id"],)).fetchone()
            return _draw_response(conn, round_id, row, reused=False, weights=weights_obj)


def _draw_response(
    conn: sqlite3.Connection,
    round_id: int,
    match: sqlite3.Row,
    reused: bool,
    weights: dict,
) -> dict:
    teams = conn.execute(
        "SELECT id, name FROM teams WHERE round_id = ? ORDER BY idx", (round_id,)
    ).fetchall()
    names = {r["id"]: r["name"] for r in teams}
    title = conn.execute(
        "SELECT title FROM topics WHERE round_id = ? AND idx = ?",
        (round_id, match["drawn_topic_idx"]),
    ).fetchone()["title"]
    return {
        "round_id": round_id,
        "match_idx": match["idx"],
        "label": match["label"],
        "team_a": names[match["team_a"]],
        "team_b": names[match["team_b"]],
        "topic_idx": match["drawn_topic_idx"],
        "topic_title": title,
        "reused": reused,
        "candidate_weights": weights,
    }


# ---------------------------------------------------------------- 补报禁题

def add_forbidden(round_id: int, payload: ForbidIn) -> dict:
    # 只锁本轮；其他轮的补报与抽题可同时入账。
    with round_lock(round_id):
        # 1) 读快照 + 校验/模拟（不持有 SQLite 写事务）
        with get_conn() as conn:
            _load_round(conn, round_id)
            topic_count = conn.execute(
                "SELECT topic_count FROM rounds WHERE id = ?", (round_id,)
            ).fetchone()["topic_count"]
            if payload.topic_idx >= topic_count:
                raise ServiceError(422, f"topic index {payload.topic_idx} out of range")
            team = conn.execute(
                "SELECT * FROM teams WHERE round_id = ? AND idx = ?",
                (round_id, payload.team_idx),
            ).fetchone()
            if team is None:
                raise ServiceError(
                    404, f"team index {payload.team_idx} not found in round {round_id}"
                )
            team_id = team["id"]
            team_name = team["name"]

        # 2) 短写事务：复核后落库；任何校验失败都整体回滚，原禁题/结果/流水不变
        with transaction() as conn:
            # 快照后同轮入账可能已推进：重新读取当前禁题集合
            current = [
                r["topic_idx"]
                for r in conn.execute(
                    "SELECT topic_idx FROM team_forbidden WHERE team_id = ? "
                    "ORDER BY topic_idx",
                    (team_id,),
                )
            ]
            if payload.topic_idx in current:
                # 重复补报视为幂等成功
                return _forbid_ok(round_id, payload.team_idx, team_name, current)

            # 规则 1：不得使已揭晓的题违规（该队参与的已揭晓场次抽到了这道题）
            viol = conn.execute(
                """
                SELECT m.idx FROM matches m
                WHERE m.round_id = ? AND m.drawn_topic_idx = ?
                  AND (m.team_a = ? OR m.team_b = ?)
                """,
                (round_id, payload.topic_idx, team_id, team_id),
            ).fetchall()
            if viol:
                raise ServiceError(
                    409,
                    "rejected: topic already drawn for a match involving this team "
                    f"(matches {[r['idx'] for r in viol]})",
                )

            # 规则 2：加上该禁题后剩余场次仍须能分齐
            _, sim_masks, _ = _pending_state(
                conn, round_id, topic_count, extra_forbidden=(team_id, payload.topic_idx)
            )
            if matching.count_matchings(sim_masks) == 0:
                raise ServiceError(
                    409,
                    "rejected: adding this forbidden topic leaves no complete assignment "
                    "for the remaining matches",
                )

            conn.execute(
                "INSERT INTO team_forbidden(round_id, team_id, topic_idx) VALUES (?, ?, ?)",
                (round_id, team_id, payload.topic_idx),
            )
            _append_event(
                conn, round_id, "forbid_added",
                {"team_idx": payload.team_idx, "topic_idx": payload.topic_idx},
            )
            new_list = sorted(current + [payload.topic_idx])
            return _forbid_ok(round_id, payload.team_idx, team_name, new_list)


def _forbid_ok(round_id: int, team_idx: int, team_name: str, forbidden: list[int]) -> dict:
    return {
        "round_id": round_id,
        "team_idx": team_idx,
        "team_name": team_name,
        "forbidden_topic_indices": forbidden,
        "rejected": False,
    }


# ---------------------------------------------------------------- 查询

def get_round(round_id: int) -> dict:
    with get_conn() as conn:
        r = _load_round(conn, round_id)
        topics = [
            row["title"]
            for row in conn.execute(
                "SELECT idx, title FROM topics WHERE round_id = ? ORDER BY idx", (round_id,)
            )
        ]
        teams = [
            row["name"]
            for row in conn.execute(
                "SELECT idx, name FROM teams WHERE round_id = ? ORDER BY idx", (round_id,)
            )
        ]
        name_by_pk = {
            row["id"]: row["name"]
            for row in conn.execute("SELECT id, name FROM teams WHERE round_id = ?", (round_id,))
        }
        title_by_idx = {
            row["idx"]: row["title"]
            for row in conn.execute("SELECT idx, title FROM topics WHERE round_id = ?", (round_id,))
        }
        matches = []
        for m in conn.execute(
            "SELECT * FROM matches WHERE round_id = ? ORDER BY idx", (round_id,)
        ):
            revealed = m["drawn_topic_idx"] is not None
            matches.append({
                "idx": m["idx"],
                "label": m["label"],
                "team_a": name_by_pk[m["team_a"]],
                "team_b": name_by_pk[m["team_b"]],
                "status": "revealed" if revealed else "pending",
                "drawn_topic_idx": m["drawn_topic_idx"],
                "drawn_topic_title": title_by_idx[m["drawn_topic_idx"]] if revealed else None,
            })
        return {
            "id": r["id"],
            "name": r["name"],
            "topics": topics,
            "teams": teams,
            "matches": matches,
        }


def list_rounds() -> list[dict]:
    with get_conn() as conn:
        return [
            {"id": r["id"], "name": r["name"],
             "topic_count": r["topic_count"], "created_at": r["created_at"]}
            for r in conn.execute("SELECT * FROM rounds ORDER BY id")
        ]


def revealed_results(round_id: int) -> list[dict]:
    with get_conn() as conn:
        _load_round(conn, round_id)
        name_by_pk = {
            row["id"]: row["name"]
            for row in conn.execute("SELECT id, name FROM teams WHERE round_id = ?", (round_id,))
        }
        title_by_idx = {
            row["idx"]: row["title"]
            for row in conn.execute("SELECT idx, title FROM topics WHERE round_id = ?", (round_id,))
        }
        out = []
        for m in conn.execute(
            "SELECT * FROM matches WHERE round_id = ? AND drawn_topic_idx IS NOT NULL ORDER BY idx",
            (round_id,),
        ):
            out.append({
                "match_idx": m["idx"],
                "label": m["label"],
                "team_a": name_by_pk[m["team_a"]],
                "team_b": name_by_pk[m["team_b"]],
                "topic_idx": m["drawn_topic_idx"],
                "topic_title": title_by_idx[m["drawn_topic_idx"]],
            })
        return out


def pending_matches(round_id: int) -> list[dict]:
    with get_conn() as conn:
        _load_round(conn, round_id)
        name_by_pk = {
            row["id"]: row["name"]
            for row in conn.execute("SELECT id, name FROM teams WHERE round_id = ?", (round_id,))
        }
        return [
            {
                "match_idx": m["idx"],
                "label": m["label"],
                "team_a": name_by_pk[m["team_a"]],
                "team_b": name_by_pk[m["team_b"]],
            }
            for m in conn.execute(
                "SELECT * FROM matches WHERE round_id = ? AND drawn_topic_idx IS NULL ORDER BY idx",
                (round_id,),
            )
        ]


def list_events(round_id: int | None = None) -> list[dict]:
    with get_conn() as conn:
        if round_id is not None:
            _load_round(conn, round_id)
            rows = conn.execute(
                "SELECT * FROM event_log WHERE round_id = ? ORDER BY id", (round_id,)
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM event_log ORDER BY id").fetchall()
        return [
            {
                "seq": r["id"],
                "round_id": r["round_id"],
                "kind": r["kind"],
                "detail": r["detail"],
                "created_at": r["created_at"],
            }
            for r in rows
        ]
