"""HTTP 层的 Pydantic 模型。"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator


def utcnow_iso() -> str:
    """统一的 UTC ISO-8601 时间戳。"""
    return datetime.now(timezone.utc).isoformat()


class RequestStatus(str, Enum):
    """请求生命周期状态。"""

    PENDING = "pending"        # 已创建/改稿后，等待第一个名额
    DECODING = "decoding"      # 正在执行某个解码步（名额已被本步预留）
    WAITING = "waiting"        # 一步已结算，等待下一个名额，已有输出保留
    COMPLETED = "completed"    # 遇到结束标记，正常结束
    FAILED = "failed"          # 解码器报错，已归还名额并结束
    LIMIT = "limit"            # 达到单篇生成上限，正常结束


TERMINAL_STATUSES = {
    RequestStatus.COMPLETED,
    RequestStatus.FAILED,
    RequestStatus.LIMIT,
}


class CreateRequestIn(BaseModel):
    """POST /requests 的入参。"""

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "group": "demo-group",
                "prompt": "第一份提示词（原稿）",
                "max_tokens": 6,
                "eos_after": 4,
                "step_delay": 0.4,
                "draft_label": "原稿",
            }
        }
    )

    group: str = Field(..., min_length=1, description="组名，同组共享生成词元总额")
    prompt: str = Field(..., min_length=1, description="提示词")
    max_tokens: int = Field(
        ..., ge=1, le=10_000, description="单篇生成上限（正文词元数）"
    )
    # 模拟解码器参数（本地试跑用）
    eos_after: Optional[int] = Field(
        None,
        ge=0,
        description="模拟解码器产出多少个正文词元后返回结束标记；缺省为不主动结束",
    )
    fail_after: Optional[int] = Field(
        None,
        ge=0,
        description="模拟解码器在产出多少个正文词元后的下一步报错；缺省为不报错",
    )
    step_delay: float = Field(
        0.0, ge=0.0, le=60.0, description="每个解码步的模拟耗时（秒）"
    )
    draft_label: Optional[str] = Field(
        None,
        max_length=80,
        description=(
            "稿本标记：会作为每个模拟词元的前缀，便于肉眼区分词元来自哪份稿；"
            "不传时原稿词元保持 tok1/tok2...，改稿后的词元默认以新提示词为前缀。"
        ),
    )


class ReviseRequestIn(BaseModel):
    """POST /requests/{id}/revise（改稿）的入参。

    只需给新的 ``prompt``；其余模拟解码器参数不传表示沿用当前稿配置，
    显式传入则覆盖。为兼容不同调用习惯，提示词也可用 ``new_prompt`` 等别名。
    """

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "prompt": "第二份提示词（更正稿）",
                "step_delay": 0.2,
                "draft_label": "新稿",
            }
        }
    )

    # 主字段；下列别名二选一/多选一即可
    prompt: Optional[str] = Field(None, description="替换后的新提示词")
    new_prompt: Optional[str] = Field(
        None, description="``prompt`` 的兼容别名：新提示词"
    )
    prompt_text: Optional[str] = Field(None, description="``prompt`` 的兼容别名")
    content: Optional[str] = Field(None, description="``prompt`` 的兼容别名")

    max_tokens: Optional[int] = Field(
        None, ge=1, le=10_000, description="覆盖单篇生成上限；不传则沿用"
    )
    eos_after: Optional[int] = Field(None, ge=0, description="覆盖 EOS 位置；不传则沿用")
    fail_after: Optional[int] = Field(None, ge=0, description="覆盖报错位置；不传则沿用")
    step_delay: Optional[float] = Field(
        None, ge=0.0, le=60.0, description="覆盖每步模拟耗时；不传则沿用"
    )
    draft_label: Optional[str] = Field(
        None, max_length=80, description="覆盖稿本标记；不传则按新提示词生成词元前缀"
    )
    # 稿本标记的常见别名字段，全部等价
    label: Optional[str] = Field(None, description="``draft_label`` 的兼容别名")
    tag: Optional[str] = Field(None, description="``draft_label`` 的兼容别名")
    draft_tag: Optional[str] = Field(None, description="``draft_label`` 的兼容别名")
    token_prefix: Optional[str] = Field(
        None, description="``draft_label`` 的兼容别名：模拟词元前缀"
    )

    @model_validator(mode="after")
    def _require_any_prompt(self) -> "ReviseRequestIn":
        if not (self.prompt or self.new_prompt or self.prompt_text or self.content):
            raise ValueError("改稿必须提供新的 prompt（或 new_prompt）")
        return self

    @property
    def effective_prompt(self) -> str:
        for value in (self.prompt, self.new_prompt, self.prompt_text, self.content):
            if value and value.strip():
                return value
        # 校验器已保证至少有一个非空值；若只传了空白串，回退到首个非 None
        for value in (self.prompt, self.new_prompt, self.prompt_text, self.content):
            if value is not None:
                return value
        raise ValueError("prompt is required")

    @property
    def effective_label(self) -> Optional[str]:
        for value in (
            self.draft_label,
            self.label,
            self.tag,
            self.draft_tag,
            self.token_prefix,
        ):
            if value:
                return value
        return None


class QuotaUpdateIn(BaseModel):
    """PATCH /groups/{group}/quota 的入参：随时调整该组生成词元总额。"""

    total_tokens: int = Field(
        ..., ge=0, le=1_000_000, description="新的生成词元总额（绝对值，立即生效）"
    )


class RequestOut(BaseModel):
    """单个请求的快照。"""

    id: str
    group: str
    prompt: str
    max_tokens: int
    status: RequestStatus
    output_tokens: list[str]
    output_text: str
    used_tokens: int
    in_flight: bool = Field(
        ..., description="该请求当前是否占有至少一个解码名额（含改稿后尚未结算的旧步）"
    )
    error: Optional[str]
    revision: int = Field(1, description="当前稿本号：原稿=1，每次成功改稿 +1")
    version: int = Field(1, description="``revision`` 的兼容别名")
    draft_label: Optional[str] = Field(None, description="当前稿本标记（词元前缀）")
    orphan_steps: int = Field(
        0, description="已被改稿取代、但仍在解码并占用名额的旧稿步数"
    )
    created_at: str
    updated_at: str


class ProgressOut(BaseModel):
    """请求进度。"""

    id: str
    status: RequestStatus
    used_tokens: int
    max_tokens: int
    remaining: int
    in_flight: bool
    output_text: str
    error: Optional[str]
    revision: int = 1
    version: int = 1
    orphan_steps: int = 0


class EventOut(BaseModel):
    """请求内部事件/审计记录（用于观察旧步迟到结果被丢弃等）。"""

    seq: int
    ts: str
    revision: int
    code: str
    message: str
    detail: Optional[dict[str, Any]] = None


class GroupOut(BaseModel):
    """组级余量快照（可查组内余量与占用）。"""

    group: str
    total_tokens: int
    used_tokens: int
    available_tokens: int
    reserved_slots: int
    active_requests: int
    waiting_requests: int
    finished_requests: int
    updated_at: str
