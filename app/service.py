"""业务逻辑：建轮、抽题、补报禁题、查询。"""

from __future__ import annotations

import json
import random
import sqlite3

from . import matching
from .db import get_conn, transaction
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


def _remaining_masks(allowed: list[int], conn: sqlite3.Connection, round_id: int) -> list[int]:
    """剔除已揭晓场次，并把已用辩题从剩余场次的允许集合中去掉。"""
    used = 0
    drawn = conn.execute(
        "SELECT idx, drawn_topic_idx FROM matches WHERE round_id = ?", (round_id,)
    ).fetchall()
    drawn_map = {r["idx"]: r["drawn_topic_idx"] for r in drawn}
    for idx, topic in drawn_map.items():
        if topic is not None:
            used |= 1 << topic
    return [row & ~used for i, row in enumerate(allowed) if drawn_map[i] is None]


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
    rng = random.Random(payload.seed) if payload.seed is not None else random
    with transaction() as conn:
        _load_round(conn, round_id)
        match = conn.execute(
            "SELECT * FROM matches WHERE round_id = ? AND idx = ?",
            (round_id, payload.match_idx),
        ).fetchone()
        if match is None:
            raise ServiceError(404, f"match {payload.match_idx} not found in round {round_id}")

        # 已揭晓：再次抽返回原题（幂等）
        if match["drawn_topic_idx"] is not None:
            weights = json.loads(match["draw_weights"] or "{}")
            return _draw_response(conn, round_id, match, reused=True, weights=weights)

        topic_count = conn.execute(
            "SELECT topic_count FROM rounds WHERE id = ?", (round_id,)
        ).fetchone()["topic_count"]
        allowed = _allowed_masks(conn, round_id, topic_count)
        remaining = _remaining_masks(allowed, conn, round_id)

        # 剩余场次在允许图中的原下标顺序；定位本场在其中的位置
        pending_idx = [
            r["idx"]
            for r in conn.execute(
                "SELECT idx FROM matches WHERE round_id = ? AND drawn_topic_idx IS NULL "
                "ORDER BY idx", (round_id,)
            )
        ]
        pos = pending_idx.index(payload.match_idx)

        if matching.count_matchings(remaining) == 0:
            # 正常流程不应出现：补报拦截保证始终可分齐
            raise ServiceError(409, "remaining matches can no longer be fully assigned")

        topic_idx, weights = matching.weighted_draw(remaining, pos, rng)
        weights_obj = {str(i): w for i, w in enumerate(weights)}
        conn.execute(
            "UPDATE matches SET drawn_topic_idx = ?, drawn_at = datetime('now'), "
            "draw_weights = ? WHERE id = ?",
            (topic_idx, json.dumps(weights_obj), match["id"]),
        )
        conn.execute(
            "INSERT INTO event_log(round_id, kind, detail) VALUES (?, ?, ?)",
            (round_id, "draw",
             json.dumps({"match_idx": payload.match_idx, "topic_idx": topic_idx})),
        )
        row = conn.execute("SELECT * FROM matches WHERE id = ?", (match["id"],)).fetchone()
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
    with transaction() as conn:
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
            raise ServiceError(404, f"team index {payload.team_idx} not found in round {round_id}")

        current = [
            r["topic_idx"]
            for r in conn.execute(
                "SELECT topic_idx FROM team_forbidden WHERE team_id = ? ORDER BY topic_idx",
                (team["id"],),
            )
        ]
        if payload.topic_idx in current:
            # 重复补报视为幂等成功
            return _forbid_ok(round_id, payload.team_idx, team["name"], current)

        # 规则 1：不得使已揭晓的题违规（该队参与的已揭晓场次抽到了这道题）
        viol = conn.execute(
            """
            SELECT m.idx FROM matches m
            WHERE m.round_id = ? AND m.drawn_topic_idx = ?
              AND (m.team_a = ? OR m.team_b = ?)
            """,
            (round_id, payload.topic_idx, team["id"], team["id"]),
        ).fetchall()
        if viol:
            raise ServiceError(
                409,
                "rejected: topic already drawn for a match involving this team "
                f"(matches {[r['idx'] for r in viol]})",
            )

        # 规则 2：加上该禁题后剩余场次仍须能分齐
        allowed = _allowed_masks(conn, round_id, topic_count)
        # 模拟补报：跳过已揭晓场次，先剔除已占用辩题，
        # 再把新禁题从该队参与的未揭晓场次允许集合中移除
        used = 0
        sim_masks = []
        pending_rows = conn.execute(
            """
            SELECT m.idx, m.team_a, m.team_b, m.drawn_topic_idx
            FROM matches m WHERE m.round_id = ? ORDER BY m.idx
            """,
            (round_id,),
        ).fetchall()
        for r in pending_rows:
            if r["drawn_topic_idx"] is not None:
                used |= 1 << r["drawn_topic_idx"]
                continue
            mask = allowed[r["idx"]]
            if r["team_a"] == team["id"] or r["team_b"] == team["id"]:
                mask &= ~(1 << payload.topic_idx)
            sim_masks.append(mask)
        sim_masks = [row & ~used for row in sim_masks]
        if matching.count_matchings(sim_masks) == 0:
            raise ServiceError(
                409,
                "rejected: adding this forbidden topic leaves no complete assignment "
                "for the remaining matches",
            )

        conn.execute(
            "INSERT INTO team_forbidden(round_id, team_id, topic_idx) VALUES (?, ?, ?)",
            (round_id, team["id"], payload.topic_idx),
        )
        conn.execute(
            "INSERT INTO event_log(round_id, kind, detail) VALUES (?, ?, ?)",
            (round_id, "forbid_added",
             json.dumps({"team_idx": payload.team_idx, "topic_idx": payload.topic_idx})),
        )
        new_list = sorted(current + [payload.topic_idx])
        return _forbid_ok(round_id, payload.team_idx, team["name"], new_list)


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
