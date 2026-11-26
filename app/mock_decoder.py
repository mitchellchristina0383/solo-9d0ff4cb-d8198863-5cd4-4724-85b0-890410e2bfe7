"""本地模拟解码器。

真实场景下这里会调用推理引擎；试跑环境用一个可配置的假实现代替，
支持：
- 每个解码步耗时 ``step_delay`` 秒；
- 产出 ``eos_after`` 个正文词元后返回结束标记；
- 产出 ``fail_after`` 个正文词元后的下一步抛错；
- 每步固定产出一个正文词元，便于额度按词元精确核对。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

# 结束标记（不产生正文词元，不扣账）
EOS = "<EOS>"


class DecodeError(RuntimeError):
    """模拟解码器抛出的错误，上层需据此归还名额并结束请求。"""


@dataclass
class MockDecoder:
    """每个稿本代际持有一个解码器实例，记录已走的步数。"""

    request_id: str
    eos_after: int | None = None
    fail_after: int | None = None
    step_delay: float = 0.0
    tag: str | None = None
    """非空时每个正文词元形如 ``f"{tag}#tok{n}"``，用于肉眼区分来自哪份稿。"""

    async def decode(self, prompt: str, produced: list[str]) -> str:
        """执行一个解码步，返回一个正文词元或 :data:`EOS`。

        语义与真实解码对齐：
        - 正常返回正文词元 -> 该词元扣账；
        - 返回 :data:`EOS` -> 不扣账，请求结束；
        - 抛 :class:`DecodeError` -> 不扣账，请求失败结束。

        当 :attr:`tag` 非空时，正文词元会带上稿本前缀（提示词或显式标记），
        这样在 ``/docs`` 里也能直接看出当前输出用的是哪一份提示词。
        """
        # 步号必须在“这一步开始时”就确定：改稿后旧步仍在 sleep，而新稿可能已经
        # 往同一个输出列表追加了词元；不能在醒来后再按最新长度计算，否则旧步的
        # 步号 / EOS / 报错时机会被新稿输出污染。
        n = len(produced)

        if self.step_delay:
            await asyncio.sleep(self.step_delay)

        if self.fail_after is not None and n >= self.fail_after:
            raise DecodeError(
                f"mock decoder failure for request {self.request_id} "
                f"after {n} content token(s)"
            )

        if self.eos_after is not None and n >= self.eos_after:
            return EOS

        token = f"tok{n + 1}"
        if self.tag:
            return f"{self.tag}#{token}"
        return token
