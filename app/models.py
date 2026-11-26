"""HTTP 层的 Pydantic 模型。"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field


def utcnow_iso() -> str:
    """统一的 UTC ISO-8601 时间戳。"""
    return datetime.now(timezone.utc).isoformat()


class RequestStatus(str, Enum):
    """请求生命周期状态。"""

    PENDING = "pending"        # 已创建，等待第一个名额
    DECODING = "decoding"      # 正在执行某个解码步（名额已被本步预留）
    WAITING = "waiting"        # 一步已结算，等待下一个名额，已有输出保留
    COMPLETED = "completed"    # 遇到结束标记，正常结束
    FAILED = "failed"          # 解码器报错，已归还名额并结束
    LIMIT = "limit"            # 达到单篇生成上限，正常结束


class CreateRequestIn(BaseModel):
    """POST /requests 的入参。"""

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
    in_flight: bool
    error: Optional[str]
    created_at: str
    updated_at: str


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
