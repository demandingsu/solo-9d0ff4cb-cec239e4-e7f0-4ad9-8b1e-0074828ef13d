"""校园辩论赛抽题服务 FastAPI 入口。"""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from . import service
from .db import init_db
from .schemas import (
    DrawIn,
    DrawResult,
    EventOut,
    ForbidIn,
    ForbidResult,
    ForbidRejected,
    MatchOut,
    RoundCreate,
    RoundOut,
)


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="校园辩论赛抽题服务",
    description=(
        "录入比赛场次、辩题与各队禁题，逐场等概率揭晓辩题。\n\n"
        "- 每题本轮只用一次，两队禁题均不可抽；\n"
        "- 以现行禁题和已揭晓结果为前提，剩余各套可行完整分题等概率参与抽签；\n"
        "- 重复抽已揭晓场次返回原题；\n"
        "- 领队补报禁题若使已抽题违规或剩余场次无法分齐，则退回补报。"
    ),
    version="1.0.0",
    lifespan=lifespan,
)


@app.exception_handler(service.ServiceError)
async def _service_error_handler(_: Request, exc: service.ServiceError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={"detail": str(exc)})


@app.post("/rounds", response_model=RoundOut, status_code=201, tags=["轮次"])
def create_round(payload: RoundCreate) -> dict:
    """建轮。建轮时即校验在当前禁题下能分齐所有场次，否则 422。"""
    round_id = service.create_round(payload)
    return service.get_round(round_id)


@app.get("/rounds", tags=["轮次"])
def list_rounds() -> list[dict]:
    return service.list_rounds()


@app.get("/rounds/{round_id}", response_model=RoundOut, tags=["轮次"])
def get_round(round_id: int) -> dict:
    return service.get_round(round_id)


@app.post("/rounds/{round_id}/draw", response_model=DrawResult, tags=["抽题"])
def draw(round_id: int, payload: DrawIn) -> dict:
    """任选待抽场次揭晓题目；已揭晓场次再抽返回原题（reused=true）。"""
    return service.draw(round_id, payload)


@app.post(
    "/rounds/{round_id}/forbidden",
    response_model=ForbidResult,
    responses={409: {"model": ForbidRejected}},
    tags=["补报禁题"],
)
def add_forbidden(round_id: int, payload: ForbidIn) -> dict:
    """领队补报一道禁题；违规或导致无法分齐时退回（409，原禁题集合不变）。"""
    return service.add_forbidden(round_id, payload)


@app.get("/rounds/{round_id}/results", tags=["查询"])
def revealed_results(round_id: int) -> list[dict]:
    """已揭晓结果。"""
    return service.revealed_results(round_id)


@app.get("/rounds/{round_id}/pending", tags=["查询"])
def pending_matches(round_id: int) -> list[dict]:
    """待抽场次。"""
    return service.pending_matches(round_id)


@app.get("/events", response_model=list[EventOut], tags=["入账流水"])
def all_events() -> list[dict]:
    return service.list_events()


@app.get("/rounds/{round_id}/events", response_model=list[EventOut], tags=["入账流水"])
def round_events(round_id: int) -> list[dict]:
    return service.list_events(round_id)


@app.get("/health", tags=["运维"])
def health() -> dict:
    return {"status": "ok"}
