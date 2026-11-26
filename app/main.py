"""FastAPI 入口：请求提交、进度/输出查询、组级余量与调额。

每个提交的请求在后台协程里执行「预留名额 -> 解码 -> 扣账/归还」循环，
HTTP 请求本身立即返回，随后可通过查询接口观察全过程。
"""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import RedirectResponse

from .mock_decoder import EOS, DecodeError, MockDecoder
from .models import (
    CreateRequestIn,
    GroupOut,
    ProgressOut,
    QuotaUpdateIn,
    RequestOut,
    RequestStatus,
    utcnow_iso,
)
from .quota import GroupQuota, GroupRegistry


@dataclass
class RequestRecord:
    """一个推理请求的完整运行态。"""

    id: str
    group: str
    prompt: str
    max_tokens: int
    eos_after: int | None
    fail_after: int | None
    step_delay: float
    status: RequestStatus = RequestStatus.PENDING
    output_tokens: list[str] = field(default_factory=list)
    error: str | None = None
    in_flight: bool = False
    created_at: str = field(default_factory=utcnow_iso)
    updated_at: str = field(default_factory=utcnow_iso)
    task: asyncio.Task | None = None

    @property
    def used_tokens(self) -> int:
        return len(self.output_tokens)

    @property
    def output_text(self) -> str:
        return " ".join(self.output_tokens)

    def touch(self) -> None:
        self.updated_at = utcnow_iso()

    def to_out(self) -> RequestOut:
        return RequestOut(
            id=self.id,
            group=self.group,
            prompt=self.prompt,
            max_tokens=self.max_tokens,
            status=self.status,
            output_tokens=list(self.output_tokens),
            output_text=self.output_text,
            used_tokens=self.used_tokens,
            in_flight=self.in_flight,
            error=self.error,
            created_at=self.created_at,
            updated_at=self.updated_at,
        )

    def to_progress(self) -> ProgressOut:
        return ProgressOut(
            id=self.id,
            status=self.status,
            used_tokens=self.used_tokens,
            max_tokens=self.max_tokens,
            remaining=max(0, self.max_tokens - self.used_tokens),
            in_flight=self.in_flight,
            output_text=self.output_text,
            error=self.error,
        )


class RequestStore:
    """进程内请求存储（演示实现；生产可替换为持久化后端）。"""

    def __init__(self) -> None:
        self._items: dict[str, RequestRecord] = {}

    def add(self, record: RequestRecord) -> None:
        self._items[record.id] = record

    def get(self, request_id: str) -> RequestRecord | None:
        return self._items.get(request_id)

    def list(self, group: str | None = None) -> list[RequestRecord]:
        items = list(self._items.values())
        if group is not None:
            items = [r for r in items if r.group == group]
        return items

    def counts(self, group: str) -> tuple[int, int, int]:
        """返回组内 (活跃数, 等待数, 已结束数)。"""
        active = waiting = finished = 0
        terminal = {
            RequestStatus.COMPLETED,
            RequestStatus.FAILED,
            RequestStatus.LIMIT,
        }
        for req in self._items.values():
            if req.group != group:
                continue
            if req.status in terminal:
                finished += 1
            elif req.status == RequestStatus.DECODING:
                active += 1
            else:
                waiting += 1
        return active, waiting, finished


async def _run_request(record: RequestRecord, quota: GroupQuota) -> None:
    """请求协程：逐步解码，严格遵守先预留、后扣账/归还的额度协议。"""
    decoder = MockDecoder(
        request_id=record.id,
        eos_after=record.eos_after,
        fail_after=record.fail_after,
        step_delay=record.step_delay,
    )
    try:
        while record.used_tokens < record.max_tokens:
            # 一步结算后到下一个名额之间处于 waiting，输出原样保留
            record.status = (
                RequestStatus.PENDING
                if record.used_tokens == 0
                else RequestStatus.WAITING
            )
            record.touch()

            # 1) 先占一个名额；无名额则在此等待，调额/释放会唤醒
            await quota.reserve()
            record.in_flight = True
            record.status = RequestStatus.DECODING
            record.touch()

            try:
                token = await decoder.decode(record.prompt, record.output_tokens)
            except asyncio.CancelledError:
                await quota.release()
                record.in_flight = False
                record.touch()
                raise
            except DecodeError as exc:
                # 2a) 报错：归还名额、不扣账，请求结束
                await quota.release()
                record.in_flight = False
                record.status = RequestStatus.FAILED
                record.error = str(exc)
                record.touch()
                return

            if token == EOS:
                # 2b) 结束标记：归还名额、不扣账，请求结束
                await quota.release()
                record.in_flight = False
                record.status = RequestStatus.COMPLETED
                record.touch()
                return

            # 2c) 正文词元：名额转扣账，输出保留
            await quota.commit()
            record.output_tokens.append(token)
            record.in_flight = False
            record.touch()

            if record.used_tokens >= record.max_tokens:
                record.status = RequestStatus.LIMIT
                record.touch()
                return

            record.status = RequestStatus.WAITING
            record.touch()
    except asyncio.CancelledError:
        # 兜底：确保任何取消路径都不泄漏名额
        if record.in_flight:
            await quota.release()
            record.in_flight = False
        record.status = RequestStatus.FAILED
        record.error = "request cancelled"
        record.touch()
        raise
    except Exception as exc:  # pragma: no cover - 防御性兜底
        if record.in_flight:
            await quota.release()
            record.in_flight = False
        record.status = RequestStatus.FAILED
        record.error = f"unexpected error: {exc!r}"
        record.touch()


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.registry = GroupRegistry()
    app.state.store = RequestStore()
    yield


app = FastAPI(
    title="共享摘要推理节点",
    description=(
        "多组应用共用一个摘要推理节点的演示服务：同组共享生成词元总额，"
        "每个解码步先预留名额，仅正文词元扣账，结束标记/报错归还名额，"
        "支持随时调额与无名额时挂起续写。"
    ),
    version="1.0.0",
    lifespan=lifespan,
)


@app.get("/", include_in_schema=False)
async def root() -> RedirectResponse:
    return RedirectResponse(url="/docs")


@app.post("/requests", response_model=RequestOut, status_code=202, tags=["requests"])
async def create_request(body: CreateRequestIn) -> RequestOut:
    """提交一个推理请求，后台开始解码，立即返回请求快照。"""
    registry: GroupRegistry = app.state.registry
    store: RequestStore = app.state.store

    quota = registry.get_or_create(body.group)
    record = RequestRecord(
        id=uuid.uuid4().hex[:12],
        group=body.group,
        prompt=body.prompt,
        max_tokens=body.max_tokens,
        eos_after=body.eos_after,
        fail_after=body.fail_after,
        step_delay=body.step_delay,
    )
    record.task = asyncio.create_task(_run_request(record, quota), name=f"req-{record.id}")
    store.add(record)
    return record.to_out()


@app.get("/requests", response_model=list[RequestOut], tags=["requests"])
async def list_requests(
    group: str | None = Query(None, description="按组名过滤"),
) -> list[RequestOut]:
    """查看已有请求及其输出。"""
    store: RequestStore = app.state.store
    return [r.to_out() for r in store.list(group)]


@app.get("/requests/{request_id}", response_model=RequestOut, tags=["requests"])
async def get_request(request_id: str) -> RequestOut:
    """查看单个请求的完整输出与状态。"""
    store: RequestStore = app.state.store
    record = store.get(request_id)
    if record is None:
        raise HTTPException(status_code=404, detail="request not found")
    return record.to_out()


@app.get("/requests/{request_id}/progress", response_model=ProgressOut, tags=["requests"])
async def get_progress(request_id: str) -> ProgressOut:
    """查询请求进度（状态、已用词元、剩余上限、是否在解码中）。"""
    store: RequestStore = app.state.store
    record = store.get(request_id)
    if record is None:
        raise HTTPException(status_code=404, detail="request not found")
    return record.to_progress()


@app.get("/groups", response_model=list[GroupOut], tags=["groups"])
async def list_groups() -> list[GroupOut]:
    """列出所有组的余量与占用。"""
    registry: GroupRegistry = app.state.registry
    store: RequestStore = app.state.store
    result = []
    for quota in registry.all():
        snap = quota.snapshot()
        active, waiting, finished = store.counts(quota.name)
        result.append(
            GroupOut(
                active_requests=active,
                waiting_requests=waiting,
                finished_requests=finished,
                **snap,
            )
        )
    return result


@app.get("/groups/{group}", response_model=GroupOut, tags=["groups"])
async def get_group(group: str) -> GroupOut:
    """查询单个组的组内余量、预留名额与请求计数。"""
    registry: GroupRegistry = app.state.registry
    store: RequestStore = app.state.store
    quota = registry.get(group)
    if quota is None:
        raise HTTPException(status_code=404, detail="group not found")
    active, waiting, finished = store.counts(group)
    return GroupOut(
        active_requests=active,
        waiting_requests=waiting,
        finished_requests=finished,
        **quota.snapshot(),
    )


@app.patch("/groups/{group}/quota", response_model=GroupOut, tags=["groups"])
async def update_quota(group: str, body: QuotaUpdateIn) -> GroupOut:
    """随时调整组的生成词元总额，立即约束新步，在途步照常结算。"""
    registry: GroupRegistry = app.state.registry
    store: RequestStore = app.state.store
    quota = registry.get_or_create(group)
    await quota.adjust_total(body.total_tokens)
    active, waiting, finished = store.counts(group)
    return GroupOut(
        active_requests=active,
        waiting_requests=waiting,
        finished_requests=finished,
        **quota.snapshot(),
    )
