"""组级生成词元额度与解码名额管理。

关键语义（与需求逐条对应）：

- 同组请求共享一个 ``total_tokens`` 生成词元总额；
- 每个解码步开始前先 :meth:`GroupQuota.reserve` 预留一个名额；
- 只有产出正文词元才 :meth:`GroupQuota.commit` 扣账（``used += 1``）；
- 遇到结束标记或解码器报错，调用 :meth:`GroupQuota.release` 归还名额，不扣账；
- 调额 :meth:`GroupQuota.adjust_total` 立即生效，只约束**新**的解码步，
  已经预留名额、正在执行的步照常结算；
- 名额不足时请求协程在条件变量上等待，已产出的输出原样保留，
  一旦有名额（调额或别的请求结算释放）被唤醒，从原处继续解码。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .models import utcnow_iso


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class GroupQuota:
    """单个组的额度状态。所有读写都在 :attr:`cond` 锁内完成。"""

    name: str
    total_tokens: int = 0
    used_tokens: int = 0
    reserved: int = 0
    updated_at: str = field(default_factory=_now)
    cond: asyncio.Condition = field(default_factory=asyncio.Condition)

    @property
    def available(self) -> int:
        """当前余量 = 总额 - 已扣账正文词元 - 已预留名额。

        调额把总额调到低于已占用量时可能为负，此时新步一律等待，
        直到在途步结算、额度被重新调高使余量恢复为正。
        """
        return self.total_tokens - self.used_tokens - self.reserved

    async def adjust_total(self, new_total: int) -> None:
        """调整生成词元总额（绝对值），立即约束后续新步并唤醒等待者。"""
        async with self.cond:
            self.total_tokens = new_total
            self.updated_at = utcnow_iso()
            self.cond.notify_all()

    async def reserve(self) -> None:
        """预留一个解码名额；余量不足则等待，直到有名额可用。"""
        async with self.cond:
            while self.available < 1:
                await self.cond.wait()
            self.reserved += 1
            self.updated_at = utcnow_iso()

    async def commit(self) -> None:
        """正文词元落账：归还名额并扣减一个词元额度。"""
        async with self.cond:
            if self.reserved <= 0:
                raise RuntimeError(
                    f"group {self.name!r}: commit without an active reservation"
                )
            self.reserved -= 1
            self.used_tokens += 1
            self.updated_at = utcnow_iso()
            self.cond.notify_all()

    async def release(self) -> None:
        """归还名额但不扣账（结束标记 / 解码报错路径）。"""
        async with self.cond:
            if self.reserved <= 0:
                # 容错：重复归还不应破坏状态机
                return
            self.reserved -= 1
            self.updated_at = utcnow_iso()
            self.cond.notify_all()

    def snapshot(self) -> dict:
        """读取一致快照（同步方法，字段均为即时值）。"""
        return {
            "group": self.name,
            "total_tokens": self.total_tokens,
            "used_tokens": self.used_tokens,
            "available_tokens": self.available,
            "reserved_slots": self.reserved,
            "updated_at": self.updated_at,
        }


class GroupRegistry:
    """组名到 :class:`GroupQuota` 的注册表，缺失时按需创建。"""

    def __init__(self) -> None:
        self._groups: dict[str, GroupQuota] = {}

    def get_or_create(self, name: str) -> GroupQuota:
        group = self._groups.get(name)
        if group is None:
            group = GroupQuota(name=name)
            self._groups[name] = group
        return group

    def get(self, name: str) -> GroupQuota | None:
        return self._groups.get(name)

    def all(self) -> list[GroupQuota]:
        return list(self._groups.values())
