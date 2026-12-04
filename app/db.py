"""SQLite 持久化与并发控制。

并发语义（题目要求“抽题与补报并发时按入账先后生效”）：

* 所有写事务在进程内 ``WRITE_LOCK``（可重入锁）保护下串行执行，
  先抢到锁的请求先入账，后到者看到的是前一个请求提交后的状态；
* SQLite 自身以 ``PRAGMA busy_timeout`` 兜底，配合 WAL 提升读写并发。
  本服务单容器部署，进程内锁即确定全局入账顺序。
"""

from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager
from collections.abc import Iterator

# 可重入：service 层的业务事务内可能嵌套获取
WRITE_LOCK = threading.RLock()

DEFAULT_DB_PATH = os.environ.get("DEBATE_DB_PATH", "/data/debate.db")


def get_db_path() -> str:
    return os.environ.get("DEBATE_DB_PATH", DEFAULT_DB_PATH)


def _connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


@contextmanager
def get_conn() -> Iterator[sqlite3.Connection]:
    """读连接（自动提交模式，只读已提交的数据）。"""
    conn = _connect(get_db_path())
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def transaction() -> Iterator[sqlite3.Connection]:
    """写事务：进程内串行，BEGIN IMMEDIATE 立即拿写锁，按入账先后提交。"""
    with WRITE_LOCK:
        conn = _connect(get_db_path())
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


SCHEMA = """
CREATE TABLE IF NOT EXISTS rounds (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    topic_count INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS topics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    round_id INTEGER NOT NULL REFERENCES rounds(id) ON DELETE CASCADE,
    idx INTEGER NOT NULL,
    title TEXT NOT NULL,
    UNIQUE(round_id, idx)
);

CREATE TABLE IF NOT EXISTS teams (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    round_id INTEGER NOT NULL REFERENCES rounds(id) ON DELETE CASCADE,
    idx INTEGER NOT NULL,
    name TEXT NOT NULL,
    UNIQUE(round_id, idx)
);

CREATE TABLE IF NOT EXISTS team_forbidden (
    team_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    round_id INTEGER NOT NULL REFERENCES rounds(id) ON DELETE CASCADE,
    topic_idx INTEGER NOT NULL,
    PRIMARY KEY (team_id, topic_idx)
);

CREATE TABLE IF NOT EXISTS matches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    round_id INTEGER NOT NULL REFERENCES rounds(id) ON DELETE CASCADE,
    idx INTEGER NOT NULL,
    label TEXT NOT NULL,
    team_a INTEGER NOT NULL REFERENCES teams(id) ON DELETE RESTRICT,
    team_b INTEGER NOT NULL REFERENCES teams(id) ON DELETE RESTRICT,
    drawn_topic_idx INTEGER,
    drawn_at TEXT,
    -- 抽该场时各候选辩题的权重 JSON（重复抽返回原题时原样回显）
    draw_weights TEXT,
    UNIQUE(round_id, idx)
);

-- 入账流水：记录所有写操作的先后顺序，便于审计“按入账先后生效”
CREATE TABLE IF NOT EXISTS event_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    round_id INTEGER,
    kind TEXT NOT NULL,
    detail TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


def init_db(db_path: str | None = None) -> None:
    path = db_path or get_db_path()
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = _connect(path)
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()
