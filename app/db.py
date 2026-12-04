"""SQLite 持久化与并发控制。

并发语义：

* **轮内串行**：每轮一把可重入锁（``_round_locks[round_id]``，见
  ``round_lock()``），同一轮的抽题/补报按抢到该轮锁的先后入账；
  后到者看到的是前一请求提交后的状态。
* **轮间并行**：一轮在锁内读取快照、计算抽题权重或补报可行性时，
  不持有 SQLite 写事务，因此其他轮次仍可继续抽题、补报并入账。
* **短写事务**：只在最后落库时进入 ``transaction()``（进程内短写锁 +
  ``BEGIN IMMEDIATE``），把“更新结果/禁题 + 记流水”原子提交。
  本服务单容器单进程部署，轮锁即确定轮内入账顺序；SQLite 的
  ``busy_timeout`` 与 WAL 负责短写事务之间的互斥和读写并发。
"""

from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager
from collections.abc import Iterator

# 所有写事务的短锁：只覆盖真正的落库动作，不覆盖业务计算。
# 可重入：service 层偶尔在同一线程内嵌套。
WRITE_LOCK = threading.RLock()

# 每轮一把锁：同一轮抽题/补报串行，不同轮互不影响。
_round_locks: dict[int, threading.RLock] = {}
_round_locks_guard = threading.Lock()


def round_lock(round_id: int) -> threading.RLock:
    """返回某轮的写锁（按 round_id 懒创建，进程内唯一）。"""
    with _round_locks_guard:
        lock = _round_locks.get(round_id)
        if lock is None:
            lock = threading.RLock()
            _round_locks[round_id] = lock
        return lock


DEFAULT_DB_PATH = os.environ.get("DEBATE_DB_PATH", "/data/debate.db")


def get_db_path() -> str:
    return os.environ.get("DEBATE_DB_PATH", DEFAULT_DB_PATH)


def _connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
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
        # WAL 只在初始化时设置一次并持久化在数据库文件里；只读连接不再执行
        # 这个“可能写库”的 PRAGMA，避免多轮并发读取时无谓争抢写锁。
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()
