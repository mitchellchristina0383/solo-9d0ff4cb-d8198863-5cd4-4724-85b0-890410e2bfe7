"""FastAPI 入口：请求提交、改稿、进度/输出查询、组级余量与调额。

每个稿本代际在后台协程里执行「预留名额 -> 解码 -> 扣账/归还」循环。

改稿（``POST /requests/{id}/revise``）的并发模型
--------------------------------------------------
裁决时刻以请求的同步状态为准（裁决段没有 ``await``，不会与后台协程交错）：

- 已扣过首个正文词元（``used_tokens >= 1``）或请求已进入终态 -> 409，
  原稿/输出/额度一律不动；
- 否则改稿生效、稿本号 +1，并起一个属于新稿的解码协程，由新稿**重新
  ``reserve()`` 领一个新名额**；
- 若改稿瞬间旧稿的第一步仍在解码且占着名额，则把它标记为 orphan（旧步），
  **不取消**：它继续占用原名额，等它返回时无论拿到迟到的词元 / EOS / 报错，
  都只 ``release()`` 归还**一次**名额并丢弃结果，绝不碰当前输出、扣账或状态；
- 若旧稿只是挂起等名额（没有预留），直接取消那个等待协程，避免它醒来用旧稿。

因此在组内还有空额时，新稿会另外预留名额，与尚未结束的旧步并发解码。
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
    TERMINAL_STATUSES,
    CreateRequestIn,
    EventOut,
    GroupOut,
    ProgressOut,
    QuotaUpdateIn,
    RequestOut,
    RequestStatus,
    ReviseRequestIn,
    utcnow_iso,
)
from .quota import GroupQuota, GroupRegistry


@dataclass(frozen=True)
class DraftParams:
    """某一个稿本代际的不可变运行参数快照。"""

    prompt: str
    max_tokens: int
    eos_after: int | None
    fail_after: int | None
    step_delay: float
    tag: str | None


@dataclass
class RequestRecord:
    """一个推理请求的完整运行态（跨多次改稿沿用同一个 id 与本对象）。"""

    id: str
    group: str
    prompt: str = ""
    max_tokens: int = 1
    eos_after: int | None = None
    fail_after: int | None = None
    step_delay: float = 0.0
    draft_label: str | None = None

    status: RequestStatus = RequestStatus.PENDING
    output_tokens: list[str] = field(default_factory=list)
    error: str | None = None

    # 当前稿本代际是否占有一个解码名额并正在解码（沿用基线字段名 in_flight）
    in_flight: bool = False
    # 已被改稿取代、但仍在解码并占用各自名额的旧稿步数
    orphan_steps: int = 0

    revision: int = 1
    events: list[dict] = field(default_factory=list)
    created_at: str = field(default_factory=utcnow_iso)
    updated_at: str = field(default_factory=utcnow_iso)

    task: asyncio.Task | None = None
    bg_tasks: set[asyncio.Task] = field(default_factory=set)
    _event_seq: int = 0

    @property
    def used_tokens(self) -> int:
        # 只有当前稿本会 append；旧步的迟到词元直接丢弃，所以长度即扣账词元数
        return len(self.output_tokens)

    @property
    def output_text(self) -> str:
        return " ".join(self.output_tokens)

    @property
    def any_in_flight(self) -> bool:
        """请求级“是否仍有解码步占着名额”（当前稿步或尚未结算的旧稿步）。"""
        return self.in_flight or self.orphan_steps > 0

    def touch(self) -> None:
        self.updated_at = utcnow_iso()

    def is_current(self, generation: int) -> bool:
        return self.revision == generation

    def resolved_tag(self) -> str | None:
        """模拟词元前缀：显式 label 优先；原稿默认无前缀（保持 tok1...）；
        改稿后的稿本默认用完整新提示词做前缀，一眼看出用的是哪份稿。"""
        if self.draft_label:
            return self.draft_label
        if self.revision <= 1:
            return None
        return self.prompt

    def current_draft(self) -> DraftParams:
        return DraftParams(
            prompt=self.prompt,
            max_tokens=self.max_tokens,
            eos_after=self.eos_after,
            fail_after=self.fail_after,
            step_delay=self.step_delay,
            tag=self.resolved_tag(),
        )

    def log_event(
        self,
        code: str,
        message: str,
        *,
        revision: int | None = None,
        detail: dict | None = None,
    ) -> None:
        self._event_seq += 1
        self.events.append(
            {
                "seq": self._event_seq,
                "ts": utcnow_iso(),
                "revision": self.revision if revision is None else revision,
                "code": code,
                "message": message,
                "detail": detail,
            }
        )
        # 只保留最近 100 条，避免无限增长
        if len(self.events) > 100:
            del self.events[: len(self.events) - 100]

    def detach_in_flight_step(self) -> bool:
        """把当前稿本正在解码的一步移交给 orphan 计数。返回是否真有此步。"""
        if self.in_flight:
            self.in_flight = False
            self.orphan_steps += 1
            return True
        return False

    def resolve_orphan(
        self, generation: int, outcome: str, payload: str | None
    ) -> None:
        """旧稿步结算后调用：orphan 计数 -1，并记录被丢弃的结果。"""
        self.orphan_steps = max(0, self.orphan_steps - 1)
        if outcome == "token":
            code = "orphan_token_discarded"
            message = (
                f"r{generation} late content token {payload!r} arrived after revision; "
                "it is not charged, not appended and its slot is released once"
            )
        elif outcome == "eos":
            code = "orphan_eos_discarded"
            message = (
                f"r{generation} late EOS arrived after revision; "
                "it does not finish the new draft and its slot is released once"
            )
        else:
            code = "orphan_error_discarded"
            message = (
                f"r{generation} late decoder error {payload!r} arrived after revision; "
                "it does not fail the new draft and its slot is released once"
            )
        self.log_event(
            code,
            message,
            revision=generation,
            detail={"outcome": outcome, "payload": payload},
        )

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
            in_flight=self.any_in_flight,
            error=self.error,
            revision=self.revision,
            version=self.revision,
            draft_label=self.draft_label,
            orphan_steps=self.orphan_steps,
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
            in_flight=self.any_in_flight,
            output_text=self.output_text,
            error=self.error,
            revision=self.revision,
            version=self.revision,
            orphan_steps=self.orphan_steps,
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
        for req in self._items.values():
            if req.group != group:
                continue
            if req.status in TERMINAL_STATUSES:
                finished += 1
            elif req.status == RequestStatus.DECODING or req.any_in_flight:
                # 含“新稿挂起等名额、但仍有旧稿步在解码”的请求
                active += 1
            else:
                waiting += 1
        return active, waiting, finished


def _spawn_generation(
    record: RequestRecord, quota: GroupQuota, generation: int, draft: DraftParams
) -> asyncio.Task:
    """起一个稿本代际协程并登记，避免任务被 GC，也便于关停时回收。"""
    task = asyncio.create_task(
        _run_generation(record, quota, generation, draft),
        name=f"req-{record.id}-r{generation}",
    )
    record.task = task
    record.bg_tasks.add(task)
    task.add_done_callback(record.bg_tasks.discard)
    return task


async def _run_generation(
    record: RequestRecord,
    quota: GroupQuota,
    generation: int,
    draft: DraftParams,
) -> None:
    """某个稿本代际的解码循环。

    严格遵守先预留、后扣账/归还；并通过 ``generation`` 比对识别自己是否已被
    改稿取代。被取代且手里还有名额时，只归还一次名额并丢弃解码结果后退出。
    """
    decoder = MockDecoder(
        request_id=record.id,
        eos_after=draft.eos_after,
        fail_after=draft.fail_after,
        step_delay=draft.step_delay,
        tag=draft.tag,
    )
    slot_held = False

    async def settle(*, commit: bool) -> None:
        """结算本代际当前步的那一个名额，保证调用方每 reserve 一次只结算一次。"""
        nonlocal slot_held
        if not slot_held:
            return
        if commit:
            await quota.commit()
        else:
            await quota.release()
        slot_held = False

    try:
        while record.used_tokens < draft.max_tokens:
            if not record.is_current(generation):
                # 已在等名额期间被新稿取代（正常会被 cancel，这里是兜底）
                return

            # 一步结算后到下一个名额之间处于 waiting/pending，输出原样保留
            record.status = (
                RequestStatus.PENDING
                if record.used_tokens == 0
                else RequestStatus.WAITING
            )
            record.touch()

            # 1) 先占一个名额；无名额则在此等待，调额/释放会唤醒
            await quota.reserve()
            slot_held = True

            if not record.is_current(generation):
                # 极端竞态兜底：刚拿到名额就已被取代，立刻原样归还，不解码
                await settle(commit=False)
                return

            record.in_flight = True
            record.status = RequestStatus.DECODING
            record.touch()

            try:
                result = await decoder.decode(draft.prompt, record.output_tokens)
            except asyncio.CancelledError:
                # 改稿只会 cancel “没占到名额、正在 reserve 等待”的旧代际；
                # 占着名额的在途步作为 orphan 保留、不会被 cancel。
                if slot_held:
                    await settle(commit=False)
                    record.in_flight = False
                raise
            except DecodeError as exc:
                # 2a) 解码器报错。
                await settle(commit=False)  # 无论新旧稿都先归还本步名额
                if record.is_current(generation):
                    record.in_flight = False
                    record.status = RequestStatus.FAILED
                    record.error = str(exc)
                    record.touch()
                else:
                    # 旧稿迟到的报错：不能结束新稿
                    record.resolve_orphan(generation, "error", str(exc))
                    record.touch()
                return

            # 关键分叉：返回时若已不是当前稿，迟到的词元/EOS 一律丢弃，
            # 不 append、不 commit、不改状态，只把旧名额归还一次。
            if not record.is_current(generation):
                await settle(commit=False)
                if result == EOS:
                    record.resolve_orphan(generation, "eos", EOS)
                else:
                    record.resolve_orphan(generation, "token", result)
                record.touch()
                return

            if result == EOS:
                # 2b) 当前稿遇到结束标记：归还名额、不扣账，请求结束
                await settle(commit=False)
                record.in_flight = False
                record.status = RequestStatus.COMPLETED
                record.touch()
                return

            # 2c) 当前稿正文词元：名额转扣账，输出保留。
            # settle(commit) 与下面的 append 之间没有 await，对其他协程是原子段，
            # 因此改稿裁决看到 used_tokens>=1 时，“扣账 + 出词”必然都已完成。
            await settle(commit=True)
            record.output_tokens.append(result)
            record.in_flight = False
            record.touch()

            if record.used_tokens >= draft.max_tokens:
                record.status = RequestStatus.LIMIT
                record.touch()
                return

            record.status = RequestStatus.WAITING
            record.touch()
    except asyncio.CancelledError:
        # 兜底：确保任何取消路径都不泄漏名额
        if slot_held:
            await quota.release()
            slot_held = False
        raise
    except Exception as exc:  # pragma: no cover - 防御性兜底
        if slot_held:
            await quota.release()
            slot_held = False
        if record.is_current(generation):
            record.in_flight = False
            record.status = RequestStatus.FAILED
            record.error = f"unexpected error: {exc!r}"
            record.touch()


async def _run_request(record: RequestRecord, quota: GroupQuota) -> None:
    """向后兼容基线函数名：按记录当前稿本代际运行解码循环。"""
    await _run_generation(record, quota, record.revision, record.current_draft())


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.registry = GroupRegistry()
    app.state.store = RequestStore()
    try:
        yield
    finally:
        # 关停时回收所有后台解码协程（含 orphan），避免悬挂任务
        store: RequestStore = app.state.store
        tasks: list[asyncio.Task] = []
        for record in store.list():
            for task in list(record.bg_tasks):
                task.cancel()
                tasks.append(task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


app = FastAPI(
    title="共享摘要推理节点",
    description=(
        "多组应用共用一个摘要推理节点的演示服务：同组共享生成词元总额，"
        "每个解码步先预留名额，仅正文词元扣账，结束标记/报错归还名额，"
        "支持随时调额、无名额时挂起续写，以及在首个正文词元扣账前"
        "**沿用原请求 ID 改稿**（旧在途步结果隔离、名额独立结算）。"
    ),
    version="1.1.0",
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
        draft_label=body.draft_label,
    )
    record.log_event(
        "created",
        f"request created with draft r1 for group {body.group!r}",
        detail={"prompt": body.prompt, "max_tokens": body.max_tokens},
    )
    store.add(record)
    _spawn_generation(record, quota, 1, record.current_draft())
    return record.to_out()


# ---- 改稿接口：主路径 + 常见 REST/命名别名（别名不在 /docs 中重复展示） ----

_REVISE_SUMMARY = "改稿：首个正文词元扣账前替换提示词并沿用原请求 ID"


@app.post(
    "/requests/{request_id}/revise",
    response_model=RequestOut,
    status_code=200,
    tags=["requests"],
    summary=_REVISE_SUMMARY,
)
@app.patch(
    "/requests/{request_id}",
    response_model=RequestOut,
    status_code=200,
    tags=["requests"],
    summary="改稿（PATCH /requests/{id} 等价别名）",
)
@app.put(
    "/requests/{request_id}",
    response_model=RequestOut,
    status_code=200,
    include_in_schema=False,
)
@app.post(
    "/requests/{request_id}/revision",
    response_model=RequestOut,
    status_code=200,
    include_in_schema=False,
)
@app.post(
    "/requests/{request_id}/revisions",
    response_model=RequestOut,
    status_code=200,
    include_in_schema=False,
)
@app.post(
    "/requests/{request_id}/prompt",
    response_model=RequestOut,
    status_code=200,
    include_in_schema=False,
)
@app.put(
    "/requests/{request_id}/prompt",
    response_model=RequestOut,
    status_code=200,
    include_in_schema=False,
)
@app.post(
    "/requests/{request_id}/rewrite",
    response_model=RequestOut,
    status_code=200,
    include_in_schema=False,
)
async def revise_request(
    request_id: str,
    body: ReviseRequestIn | None = None,
    prompt: str | None = Query(None, description="也可用 ?prompt= 传新提示词"),
    new_prompt: str | None = Query(None, description="?new_prompt= 兼容别名"),
) -> RequestOut:
    """替换该请求的提示词（可一并覆盖模拟参数），ID 不变。

    裁决（以改稿生效瞬间为准）：

    - 请求不存在 -> 404；
    - 请求已结束（completed/failed/limit），或首个正文词元已扣账
      （used_tokens >= 1）-> 409，原稿、已有输出与额度全部保留；
    - 否则 -> 200，稿本号 +1，新稿另行领取名额；旧稿在途步继续占用原名额，
      结束时只归还一次，其迟到词元/EOS/报错均被隔离。
    """
    store: RequestStore = app.state.store
    registry: GroupRegistry = app.state.registry

    record = store.get(request_id)
    if record is None:
        raise HTTPException(status_code=404, detail="request not found")

    # 兼容 query 传 prompt 的调用方式
    if body is None:
        query_prompt = prompt or new_prompt
        if query_prompt and query_prompt.strip():
            body = ReviseRequestIn(prompt=query_prompt)

    if body is None or not body.effective_prompt.strip():
        raise HTTPException(
            status_code=422,
            detail="revision requires a non-empty 'prompt' (or 'new_prompt')",
        )

    # ============ 原子裁决/变更段：此前没有 await，本段也没有 await ============
    if record.status in TERMINAL_STATUSES:
        raise HTTPException(
            status_code=409,
            detail=(
                f"request {request_id} already finished with status "
                f"{record.status.value!r}; revision is not allowed and the "
                "original draft, output and quota are preserved"
            ),
        )
    if record.used_tokens >= 1:
        raise HTTPException(
            status_code=409,
            detail=(
                f"the first content token of request {request_id} has already "
                f"been charged (used_tokens={record.used_tokens}); revision is "
                "not allowed and the original draft, output and quota are preserved"
            ),
        )

    new_prompt = body.effective_prompt
    old_revision = record.revision

    # 旧稿若有“已预留名额、正在解码”的一步，移交为 orphan：不取消、不改动名额，
    # 由旧代际协程在解码返回时自行 release 恰好一次。
    detached_step = record.detach_in_flight_step()

    # 旧稿若只是挂起等待名额（未预留），取消其 reserve 等待，避免醒来用旧稿。
    old_task = record.task
    cancelled_waiter = False
    if not detached_step and old_task is not None and not old_task.done():
        old_task.cancel()
        cancelled_waiter = True

    # 应用新稿参数。PATCH 语义：字段“未出现” -> 沿用；显式给值（含 null）->
    # 覆盖，eos_after/fail_after 传 null 可清除该模拟开关。
    provided = body.model_fields_set
    record.revision = old_revision + 1
    record.prompt = new_prompt
    if body.max_tokens is not None:
        record.max_tokens = body.max_tokens
    if "eos_after" in provided:
        record.eos_after = body.eos_after
    if "fail_after" in provided:
        record.fail_after = body.fail_after
    if "step_delay" in provided:
        record.step_delay = body.step_delay if body.step_delay is not None else 0.0
    explicit_label = body.effective_label
    # 不显式给 label 时清掉原稿 label，让新词元默认以“新提示词”为前缀
    record.draft_label = explicit_label if explicit_label is not None else None
    record.error = None

    # 200 快照里的状态：若旧步仍在解码则如实显示 decoding（in_flight 仍为 true，
    # orphan_steps=1）；否则新稿处于 pending，等待它自己的第一个名额。
    record.status = (
        RequestStatus.DECODING if record.orphan_steps > 0 else RequestStatus.PENDING
    )
    record.touch()
    record.log_event(
        "revision_applied",
        f"draft r{record.revision} replaces r{old_revision}",
        detail={
            "old_revision": old_revision,
            "new_revision": record.revision,
            "prompt": new_prompt,
            "detached_in_flight_step": detached_step,
            "cancelled_waiting_task": cancelled_waiter,
            "max_tokens": record.max_tokens,
            "eos_after": record.eos_after,
            "fail_after": record.fail_after,
            "step_delay": record.step_delay,
        },
    )

    quota = registry.get_or_create(record.group)
    _spawn_generation(record, quota, record.revision, record.current_draft())
    return record.to_out()


# 其他可能的改稿命名/方法别名，行为完全一致，但不在 /docs 中重复展示
for _method, _path in (
    ("POST", "/requests/{request_id}/correct"),
    ("POST", "/requests/{request_id}/correction"),
    ("POST", "/requests/{request_id}/redraft"),
    ("POST", "/requests/{request_id}/reprompt"),
    ("POST", "/requests/{request_id}/change-prompt"),
    ("PATCH", "/requests/{request_id}/prompt"),
):
    app.add_api_route(
        _path,
        revise_request,
        methods=[_method],
        response_model=RequestOut,
        status_code=200,
        include_in_schema=False,
        tags=["requests"],
    )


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


@app.get(
    "/requests/{request_id}/progress", response_model=ProgressOut, tags=["requests"]
)
async def get_progress(request_id: str) -> ProgressOut:
    """查询请求进度（状态、已用词元、剩余上限、是否在解码中、稿本号）。"""
    store: RequestStore = app.state.store
    record = store.get(request_id)
    if record is None:
        raise HTTPException(status_code=404, detail="request not found")
    return record.to_progress()


@app.get(
    "/requests/{request_id}/events",
    response_model=list[EventOut],
    tags=["requests"],
    summary="查看改稿/旧步隔离等内部事件",
)
async def get_events(request_id: str) -> list[EventOut]:
    """查看请求的审计事件，可据此确认旧稿迟到结果被丢弃、名额归还。"""
    store: RequestStore = app.state.store
    record = store.get(request_id)
    if record is None:
        raise HTTPException(status_code=404, detail="request not found")
    return [EventOut(**event) for event in record.events]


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
