"""请求与响应模型。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator

MAX_MATCHES = 12
MAX_TOPICS = 12


class TeamIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    # 该队初始禁题（辩题下标，0 起）
    forbidden: list[int] = Field(default_factory=list)

    @field_validator("forbidden")
    @classmethod
    def _unique(cls, v: list[int]) -> list[int]:
        if len(set(v)) != len(v):
            raise ValueError("forbidden topic indices must be unique")
        return v


class MatchIn(BaseModel):
    label: str = Field(min_length=1, max_length=100)
    # 两队在 teams 列表中的下标（0 起）
    team_a: int = Field(ge=0)
    team_b: int = Field(ge=0)


class RoundCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    topics: list[str] = Field(min_length=1, max_length=MAX_TOPICS)
    teams: list[TeamIn] = Field(min_length=1, max_length=2 * MAX_MATCHES)
    matches: list[MatchIn] = Field(min_length=1, max_length=MAX_MATCHES)
    # 测试用途：固定抽签随机种子（生产可不传）
    seed: int | None = None

    @field_validator("topics")
    @classmethod
    def _topics_nonempty(cls, v: list[str]) -> list[str]:
        if any(not t.strip() for t in v):
            raise ValueError("topic titles must not be blank")
        return v

    @field_validator("matches")
    @classmethod
    def _distinct_teams(cls, v: list[MatchIn]) -> list[MatchIn]:
        for m in v:
            if m.team_a == m.team_b:
                raise ValueError("a match cannot have the same team on both sides")
        return v


class ForbidIn(BaseModel):
    # 队下标（建轮时 teams 列表中的下标，0 起）
    team_idx: int = Field(ge=0)
    topic_idx: int = Field(ge=0)


class DrawIn(BaseModel):
    match_idx: int = Field(ge=0)
    seed: int | None = None


class MatchOut(BaseModel):
    idx: int
    label: str
    team_a: str
    team_b: str
    status: Literal["pending", "revealed"]
    drawn_topic_idx: int | None
    drawn_topic_title: str | None


class RoundOut(BaseModel):
    id: int
    name: str
    topics: list[str]
    teams: list[str]
    matches: list[MatchOut]


class DrawResult(BaseModel):
    round_id: int
    match_idx: int
    label: str
    team_a: str
    team_b: str
    topic_idx: int
    topic_title: str
    reused: bool
    # 本次各候选辩题的权重（=固定该题后的剩余完备匹配数），便于核验等概率性
    candidate_weights: dict[str, int]


class ForbidResult(BaseModel):
    round_id: int
    team_idx: int
    team_name: str
    forbidden_topic_indices: list[int]
    rejected: Literal[False] = False


class ForbidRejected(BaseModel):
    rejected: Literal[True] = True
    reason: str
    # 退回补报：禁题集合维持原样
    current_forbidden_topic_indices: list[int]


class EventOut(BaseModel):
    seq: int
    round_id: int | None
    kind: str
    detail: str
    created_at: str
