"""端到端试跑脚本（对运行中的服务发真实 HTTP 请求）。

覆盖额度协议的四个基础场景，外加改稿特性的三个场景：

  A. 两个请求争用最后一个名额（总量=1，看谁先拿到、另一个保留输出并等待，
     调额后从原处续写）；
  B. 解码中调额（在途步照常结算，调小后新步挂起，再调大后续写）；
  C. 结束标记 EOS：归还名额、不扣账；
  D. 解码器报错：归还名额、不扣账，请求置 failed；
  E. 解码中（首个正文词元扣账前）改稿：新稿另领名额，有空额时在旧步结束前
     开跑；旧步迟到词元被丢弃、名额只归还一次，输出只含新稿；
  F. 首个正文词元已扣账后改稿 -> 409，原稿/输出/额度保留，原请求不重复执行；
  G. 旧步迟到的 EOS / 报错不能结束或失败新稿；终态请求改稿 -> 409。

用法：
    python tests/run_tests.py                 # 默认 http://127.0.0.1:8000
    BASE_URL=http://127.0.0.1:8000 python tests/run_tests.py
"""

from __future__ import annotations

import asyncio
import os
import sys
import uuid

import httpx

BASE_URL = os.environ.get("BASE_URL", "http://127.0.0.1:8000").rstrip("/")
STEP = 0.15  # 模拟解码步耗时（秒），便于观察中间状态


class CheckFailure(AssertionError):
    pass


def check(cond: bool, msg: str) -> None:
    mark = "PASS" if cond else "FAIL"
    print(f"    [{mark}] {msg}")
    if not cond:
        raise CheckFailure(msg)


async def wait_state(
    client: httpx.AsyncClient,
    request_id: str,
    expected_used: int | None = None,
    statuses: set[str] | None = None,
    timeout: float = 10.0,
) -> dict:
    """轮询直到请求达到指定（已用词元数, 状态集合）之一的稳定点。"""
    deadline = asyncio.get_running_loop().time() + timeout
    last: dict = {}
    while asyncio.get_running_loop().time() < deadline:
        last = (await client.get(f"/requests/{request_id}/progress")).json()
        used_ok = expected_used is None or last["used_tokens"] == expected_used
        status_ok = statuses is None or last["status"] in statuses
        if used_ok and status_ok:
            return last
        await asyncio.sleep(STEP / 3)
    raise CheckFailure(
        f"timeout waiting for request {request_id}: expected used={expected_used}, "
        f"statuses={statuses}, last={last}"
    )


async def settle(client: httpx.AsyncClient, request_id: str, timeout: float = 15.0) -> dict:
    """等待请求进入终态。"""
    terminal = {"completed", "failed", "limit"}
    return await wait_state(client, request_id, statuses=terminal, timeout=timeout)


async def wait_in_flight(client: httpx.AsyncClient, request_id: str) -> dict:
    """等待到某一步名额已预留、解码正在进行中（in_flight=True）。"""
    deadline = asyncio.get_running_loop().time() + 10.0
    last: dict = {}
    while asyncio.get_running_loop().time() < deadline:
        last = (await client.get(f"/requests/{request_id}/progress")).json()
        if last["in_flight"] and last["status"] == "decoding":
            return last
        await asyncio.sleep(STEP / 4)
    raise CheckFailure(f"request {request_id} never entered decoding state: {last}")


async def wait_reserved(
    client: httpx.AsyncClient, group: str, count: int, timeout: float = 6.0
) -> dict:
    """轮询组状态直到 reserved_slots == count（用于证明新旧步同时占名额）。"""
    deadline = asyncio.get_running_loop().time() + timeout
    last: dict = {}
    while asyncio.get_running_loop().time() < deadline:
        last = (await client.get(f"/groups/{group}")).json()
        if last["reserved_slots"] == count:
            return last
        await asyncio.sleep(0.02)
    raise CheckFailure(
        f"group {group} reserved_slots never reached {count}: last={last}"
    )


async def wait_used_at_least(
    client: httpx.AsyncClient, request_id: str, count: int, timeout: float = 6.0
) -> dict:
    """轮询请求直到 used_tokens >= count，返回完整请求快照。"""
    deadline = asyncio.get_running_loop().time() + timeout
    last: dict = {}
    while asyncio.get_running_loop().time() < deadline:
        last = (await client.get(f"/requests/{request_id}")).json()
        if last["used_tokens"] >= count:
            return last
        await asyncio.sleep(0.02)
    raise CheckFailure(
        f"request {request_id} used_tokens never reached {count}: last={last}"
    )


async def wait_event(
    client: httpx.AsyncClient,
    request_id: str,
    code: str,
    count: int = 1,
    timeout: float = 6.0,
) -> list[dict]:
    """轮询事件列表直到出现至少 count 条指定 code 的事件。"""
    deadline = asyncio.get_running_loop().time() + timeout
    last: list[dict] = []
    while asyncio.get_running_loop().time() < deadline:
        last = (await client.get(f"/requests/{request_id}/events")).json()
        hits = [e for e in last if e["code"] == code]
        if len(hits) >= count:
            return hits
        await asyncio.sleep(0.02)
    raise CheckFailure(
        f"request {request_id} event {code!r} x{count} not observed: {last}"
    )


async def wait_orphan_drained(
    client: httpx.AsyncClient, request_id: str, timeout: float = 6.0
) -> dict:
    """等待所有旧稿在途步结算完（orphan_steps == 0）。"""
    deadline = asyncio.get_running_loop().time() + timeout
    last: dict = {}
    while asyncio.get_running_loop().time() < deadline:
        last = (await client.get(f"/requests/{request_id}")).json()
        if last["orphan_steps"] == 0:
            return last
        await asyncio.sleep(0.02)
    raise CheckFailure(f"request {request_id} orphan steps did not drain: {last}")


async def scenario_a_contention(client: httpx.AsyncClient) -> None:
    print("\n=== 场景 A：两个请求争用最后一个名额（总额=1）===")
    group = f"e2e-contention-{uuid.uuid4().hex[:8]}"

    g = (await client.patch(f"/groups/{group}/quota", json={"total_tokens": 1})).json()
    check(g["total_tokens"] == 1 and g["available_tokens"] == 1, "组总额初始化为 1，余量为 1")

    r1 = (
        await client.post(
            "/requests",
            json={
                "group": group,
                "prompt": "摘要请求一",
                "max_tokens": 5,
                "eos_after": 3,
                "step_delay": STEP,
            },
        )
    ).json()
    r2 = (
        await client.post(
            "/requests",
            json={
                "group": group,
                "prompt": "摘要请求二",
                "max_tokens": 5,
                "eos_after": 3,
                "step_delay": STEP,
            },
        )
    ).json()
    print(f"    创建请求 r1={r1['id']} / r2={r2['id']}")

    # 等一个请求拿到唯一名额产出 1 个词元，另一个挂起
    await asyncio.sleep(STEP * 2.2)
    p1 = (await client.get(f"/requests/{r1['id']}/progress")).json()
    p2 = (await client.get(f"/requests/{r2['id']}/progress")).json()
    snap = (await client.get(f"/groups/{group}")).json()
    used = sorted([p1["used_tokens"], p2["used_tokens"]])
    check(used == [0, 1], f"只有一个请求拿到名额（已用词元分布={used}，期望 [0, 1]）")
    check(
        snap["used_tokens"] == 1 and snap["available_tokens"] == 0,
        f"组内已扣账 1、余量 0（实际 used={snap['used_tokens']}, available={snap['available_tokens']}）",
    )
    waiter = r2["id"] if p2["used_tokens"] == 0 else r1["id"]
    worker = r1["id"] if waiter == r2["id"] else r2["id"]
    pw = (await client.get(f"/requests/{waiter}/progress")).json()
    check(pw["status"] in ("pending", "waiting"), f"未拿到名额的请求 {waiter} 处于挂起态（{pw['status']}）")
    check(pw["output_text"] == "", "挂起请求尚无输出，且输出被保留为空列表")

    # 解码中的请求会在第 1 个词元后因余量为 0 而挂起（max_tokens=3 未完成）
    await wait_state(client, worker, expected_used=1)
    await asyncio.sleep(STEP * 1.5)
    pw2 = (await client.get(f"/requests/{worker}/progress")).json()
    check(
        pw2["used_tokens"] == 1 and pw2["status"] == "waiting",
        f"先跑的请求产出 1 个词元后也挂起等待（used={pw2['used_tokens']}, status={pw2['status']}）",
    )

    # 调额到 8：6 个正文词元之外还要留名额执行产出 EOS 的解码步（EOS 步只预留不扣账）
    g2 = (await client.patch(f"/groups/{group}/quota", json={"total_tokens": 8})).json()
    check(g2["total_tokens"] == 8, "调额为 8（绝对值）立即生效")

    e1 = await settle(client, r1["id"])
    e2 = await settle(client, r2["id"])
    check(
        e1["status"] == "completed" and e2["status"] == "completed",
        "两个请求均以 completed 结束（遇到 EOS）",
    )
    check(
        e1["used_tokens"] == 3 and e2["used_tokens"] == 3,
        f"各产出 3 个正文词元（实际 {e1['used_tokens']}/{e2['used_tokens']}）",
    )
    final = (await client.get(f"/groups/{group}")).json()
    check(
        final["used_tokens"] == 6 and final["reserved_slots"] == 0,
        f"组内累计扣账 6、无残留名额（实际 used={final['used_tokens']}, reserved={final['reserved_slots']}）",
    )
    check(
        (await client.get(f"/requests/{waiter}")).json()["output_tokens"]
        == ["tok1", "tok2", "tok3"],
        "挂起请求恢复后从原处续写，输出连续完整",
    )


async def scenario_b_adjust_during_decode(client: httpx.AsyncClient) -> None:
    print("\n=== 场景 B：解码中调额（在途步照常结算，新步受新额度约束）===")
    group = f"e2e-adjust-{uuid.uuid4().hex[:8]}"

    await client.patch(f"/groups/{group}/quota", json={"total_tokens": 3})
    r = (
        await client.post(
            "/requests",
            json={
                "group": group,
                "prompt": "长摘要",
                "max_tokens": 8,
                "step_delay": STEP,
            },
        )
    ).json()
    print(f"    创建请求 r={r['id']}（上限 8，组总额 3）")

    # 第 1 个词元结算后，等第 2 个解码步进入 in-flight（名额已预留）
    await wait_state(client, r["id"], expected_used=1)
    inflight = await wait_in_flight(client, r["id"])
    print(f"    第 2 步进行中（in_flight=True），此时把总额从 3 调小到 1")
    snap = (await client.get(f"/groups/{group}")).json()
    check(snap["reserved_slots"] == 1, f"调额前已占用一个解码名额（reserved={snap['reserved_slots']}）")
    check(inflight["used_tokens"] == 1, "调额瞬间在途步尚未结算（used 仍为 1）")

    # 在途解码步不受调额影响，照常结算第 2 个词元
    await client.patch(f"/groups/{group}/quota", json={"total_tokens": 1})
    g = (await client.get(f"/groups/{group}")).json()
    check(g["total_tokens"] == 1, "调小为 1 立即生效")
    check(g["available_tokens"] < 0, f"调额后余量为负（available={g['available_tokens']}），新步必须等待")

    settled = await wait_state(client, r["id"], expected_used=2)
    check(
        settled["status"] in ("waiting", "decoding"),
        f"在途步照常结算出第 2 个词元（used=2，status={settled['status']}）",
    )
    await asyncio.sleep(STEP * 3)
    p = (await client.get(f"/requests/{r['id']}/progress")).json()
    check(
        p["used_tokens"] == 2 and p["status"] == "waiting",
        f"在途步结算后请求挂起，未超发新词元（used={p['used_tokens']}, status={p['status']}）",
    )
    check(p["output_text"] == "tok1 tok2", "已有输出在等待期间完整保留")

    # 调大到 3：在已扣账 2 的基础上只够再产出 1 个词元，随后再次挂起
    await client.patch(f"/groups/{group}/quota", json={"total_tokens": 3})
    await wait_state(client, r["id"], expected_used=3)
    await asyncio.sleep(STEP * 2)
    p2 = (await client.get(f"/requests/{r['id']}/progress")).json()
    check(
        p2["used_tokens"] == 3 and p2["status"] == "waiting",
        f"再产出 1 个词元后重新挂起（used={p2['used_tokens']}, status={p2['status']}）",
    )

    # 调大到 8：请求一路跑到单篇上限
    await client.patch(f"/groups/{group}/quota", json={"total_tokens": 8})
    end = await settle(client, r["id"])
    check(
        end["status"] == "limit" and end["used_tokens"] == 8,
        f"达到单篇上限 8 后以 limit 结束（status={end['status']}, used={end['used_tokens']}）",
    )
    final = (await client.get(f"/groups/{group}")).json()
    check(
        final["used_tokens"] == 8 and final["available_tokens"] == 0,
        f"组内扣账 8、余量 0、无残留名额（reserved={final['reserved_slots']}）",
    )


async def scenario_c_eos_releases_slot(client: httpx.AsyncClient) -> None:
    print("\n=== 场景 C：结束标记归还名额且不扣账 ===")
    group = f"e2e-eos-{uuid.uuid4().hex[:8]}"
    await client.patch(f"/groups/{group}/quota", json={"total_tokens": 3})
    r = (
        await client.post(
            "/requests",
            json={
                "group": group,
                "prompt": "短摘要",
                "max_tokens": 5,
                "eos_after": 2,
                "step_delay": STEP,
            },
        )
    ).json()
    end = await settle(client, r["id"])
    check(end["status"] == "completed", f"遇 EOS 正常完成（status={end['status']}）")
    check(end["used_tokens"] == 2, "EOS 本身不扣账，只结算 2 个正文词元")
    g = (await client.get(f"/groups/{group}")).json()
    check(
        g["used_tokens"] == 2 and g["reserved_slots"] == 0 and g["available_tokens"] == 1,
        f"名额已归还、余量恢复为 1（used={g['used_tokens']}, reserved={g['reserved_slots']}, available={g['available_tokens']}）",
    )


async def scenario_d_error_releases_slot(client: httpx.AsyncClient) -> None:
    print("\n=== 场景 D：解码器报错归还名额且不扣账 ===")
    group = f"e2e-error-{uuid.uuid4().hex[:8]}"
    await client.patch(f"/groups/{group}/quota", json={"total_tokens": 3})
    r = (
        await client.post(
            "/requests",
            json={
                "group": group,
                "prompt": "会失败的摘要",
                "max_tokens": 5,
                "fail_after": 2,
                "step_delay": STEP,
            },
        )
    ).json()
    end = await settle(client, r["id"])
    check(end["status"] == "failed", f"请求以 failed 结束（status={end['status']}）")
    check(end["used_tokens"] == 2, "出错前的 2 个正文词元照常扣账")
    check(bool(end["error"]) and "mock decoder failure" in end["error"], "错误信息已记录")
    g = (await client.get(f"/groups/{group}")).json()
    check(
        g["used_tokens"] == 2 and g["reserved_slots"] == 0 and g["available_tokens"] == 1,
        f"报错后名额归还、不额外扣账（used={g['used_tokens']}, reserved={g['reserved_slots']}, available={g['available_tokens']}）",
    )


async def scenario_e_revise_during_decode(client: httpx.AsyncClient) -> None:
    print("\n=== 场景 E：解码中换稿（新稿另领名额并发先跑，旧步迟到词元被隔离）===")
    group = f"e2e-revise-{uuid.uuid4().hex[:8]}"
    old_delay, new_delay = 0.7, 0.12

    await client.patch(f"/groups/{group}/quota", json={"total_tokens": 6})
    r = (
        await client.post(
            "/requests",
            json={
                "group": group,
                "prompt": "E-OLD-PROMPT",
                "draft_label": "EOLD",
                "max_tokens": 4,
                "eos_after": 3,
                "step_delay": old_delay,
            },
        )
    ).json()
    rid = r["id"]
    print(f"    创建请求 r={rid}，原稿第一步解码耗时 {old_delay}s（足够改稿）")

    await wait_in_flight(client, rid)
    before = (await client.get(f"/groups/{group}")).json()
    check(before["reserved_slots"] == 1, f"改稿前旧步占着 1 个名额（reserved={before['reserved_slots']}）")

    rv = await client.post(
        f"/requests/{rid}/revise",
        json={"prompt": "ENEW-PROMPT", "step_delay": new_delay},
    )
    check(rv.status_code == 200, f"首个正文词元扣账前改稿返回 200（实际 {rv.status_code}）")
    rb = rv.json()
    check(rb["id"] == rid and rb["revision"] == 2, "沿用原请求 ID，稿本号变为 2")
    check(rb["orphan_steps"] == 1 and rb["in_flight"] is True, "旧在途步被记为 1 个 orphan，仍显示 in_flight")

    # 关键：组内出现 2 个预留名额 = 旧步的原名额 + 新稿另领的名额同时存在
    g2 = await wait_reserved(client, group, 2)
    check(g2["reserved_slots"] == 2, "有空额时新稿在旧步结束前另领名额开跑（reserved=2）")

    # 新稿很快产出第一个词元（远早于 0.7s 旧步结束），且带新稿前缀
    first = await wait_used_at_least(client, rid, 1)
    check(first["orphan_steps"] == 1, "新稿出词时旧步仍未结束（orphan_steps=1）")
    check(
        first["output_tokens"][0] == "ENEW-PROMPT#tok1",
        f"第一个词元来自新稿（{first['output_tokens'][:1]}）",
    )

    # 旧步在 ~0.7s 醒来，迟到的原稿词元被丢弃，恰好记录一次
    hits = await wait_event(client, rid, "orphan_token_discarded")
    check(len(hits) == 1 and hits[0]["revision"] == 1, "旧稿 r1 迟到词元恰好被隔离一次")
    check(
        hits[0].get("detail", {}).get("payload") == "EOLD#tok1",
        f"被丢弃的是原稿第一步词元（detail={hits[0].get('detail')}）",
    )

    end = await settle(client, rid)
    check(end["status"] == "completed" and end["used_tokens"] == 3,
          f"新稿按自身配置产出 3 词元后遇 EOS 完成（{end['status']}, used={end['used_tokens']}）")
    end_req = (await client.get(f"/requests/{rid}")).json()
    check(
        end_req["output_tokens"] == ["ENEW-PROMPT#tok1", "ENEW-PROMPT#tok2", "ENEW-PROMPT#tok3"],
        f"输出全部来自新稿且连续（{end_req['output_tokens']}）",
    )
    check("EOLD#tok1" not in end_req["output_tokens"], "原稿迟到词元没有改写输出")

    drained = await wait_orphan_drained(client, rid)
    check(drained["orphan_steps"] == 0, "旧步结算后 orphan_steps 归零")
    final = (await client.get(f"/groups/{group}")).json()
    check(
        final["used_tokens"] == 3 and final["reserved_slots"] == 0 and final["available_tokens"] == 3,
        f"旧名额只归还一次、无泄漏（used={final['used_tokens']}, reserved={final['reserved_slots']}, available={final['available_tokens']}）",
    )


async def scenario_f_revise_after_first_charge(client: httpx.AsyncClient) -> None:
    print("\n=== 场景 F：首个正文词元已扣账后改稿 -> 409，原稿/输出/额度保留 ===")
    group = f"e2e-409-{uuid.uuid4().hex[:8]}"
    # 总额=1：第一个词元扣账后 available=0，请求稳定挂起在 waiting，额度快照不变
    await client.patch(f"/groups/{group}/quota", json={"total_tokens": 1})
    r = (
        await client.post(
            "/requests",
            json={
                "group": group,
                "prompt": "F-ORIGINAL",
                "max_tokens": 3,
                "step_delay": 0.05,
            },
        )
    ).json()
    rid = r["id"]

    await wait_state(client, rid, expected_used=1, statuses={"waiting"})
    before_req = (await client.get(f"/requests/{rid}")).json()
    before_g = (await client.get(f"/groups/{group}")).json()
    check(before_req["output_tokens"] == ["tok1"], "前置：首个正文词元已产出并扣账")
    check(
        (before_g["used_tokens"], before_g["reserved_slots"], before_g["available_tokens"]) == (1, 0, 0),
        f"前置额度 used=1/reserved=0/available=0（{before_g}）",
    )

    resp = await client.post(f"/requests/{rid}/revise", json={"prompt": "F-NEW"})
    check(resp.status_code == 409, f"首词扣账后改稿返回 409（实际 {resp.status_code}）")
    patch = await client.patch(f"/requests/{rid}", json={"prompt": "F-NEW"})
    check(patch.status_code == 409, f"PATCH 别名同样返回 409（实际 {patch.status_code}）")

    after_req = (await client.get(f"/requests/{rid}")).json()
    after_g = (await client.get(f"/groups/{group}")).json()
    check(after_req["prompt"] == "F-ORIGINAL", "409 后提示词仍是原稿")
    check(after_req["revision"] == 1, "409 后稿本号仍为 1")
    check(after_req["output_tokens"] == ["tok1"], "409 后已有输出原样保留")
    check(
        (after_g["used_tokens"], after_g["reserved_slots"], after_g["available_tokens"]) == (1, 0, 0),
        "409 后组额度分文不动",
    )

    # 调高额度让原请求跑完：若 409 曾误起新协程，会出现重复词元/重复扣账
    await client.patch(f"/groups/{group}/quota", json={"total_tokens": 5})
    end = await settle(client, rid)
    end_req = (await client.get(f"/requests/{rid}")).json()
    check(
        end["status"] == "limit" and end["used_tokens"] == 3
        and end_req["output_tokens"] == ["tok1", "tok2", "tok3"],
        f"原请求唯一协程续跑到上限，无重复词元（{end['status']}, {end_req['output_tokens']}）",
    )
    final_g = (await client.get(f"/groups/{group}")).json()
    check(
        final_g["used_tokens"] == 3 and final_g["reserved_slots"] == 0,
        f"只扣了 3 个词元、无名额泄漏（used={final_g['used_tokens']}, reserved={final_g['reserved_slots']}）",
    )


async def scenario_g_stale_eos_and_error(client: httpx.AsyncClient) -> None:
    print("\n=== 场景 G：旧步迟到的 EOS / 报错不能结束或失败新稿；终态改稿 409 ===")

    # G1：旧稿第一步注定返回 EOS（eos_after=0），在途时改稿
    group = f"e2e-stale-eos-{uuid.uuid4().hex[:8]}"
    await client.patch(f"/groups/{group}/quota", json={"total_tokens": 3})
    rid = (
        await client.post(
            "/requests",
            json={"group": group, "prompt": "G-OLD-EOS", "max_tokens": 5,
                  "eos_after": 0, "step_delay": 0.6},
        )
    ).json()["id"]
    await wait_in_flight(client, rid)
    rv = await client.post(
        f"/requests/{rid}/revise",
        json={"prompt": "G-NEW-EOS", "eos_after": 1, "fail_after": None, "step_delay": 0.08},
    )
    check(rv.status_code == 200, "G1 EOS 旧步在途时改稿 200")
    end = await settle(client, rid)
    end_req = (await client.get(f"/requests/{rid}")).json()
    check(end["status"] == "completed", f"G1 由新稿 EOS 正常完成，而非被旧 EOS 提前结束（{end['status']}）")
    check(end_req["output_tokens"] == ["G-NEW-EOS#tok1"], f"G1 输出 {end_req['output_tokens']}")
    hits = await wait_event(client, rid, "orphan_eos_discarded")
    check(len(hits) == 1 and hits[0]["revision"] == 1, "G1 旧稿迟到 EOS 恰好被隔离一次")
    await wait_orphan_drained(client, rid)
    g = (await client.get(f"/groups/{group}")).json()
    check((g["used_tokens"], g["reserved_slots"]) == (1, 0), f"G1 额度干净（{g['used_tokens']},{g['reserved_slots']}）")

    # G2：旧稿第一步注定报错（fail_after=0），在途时改稿
    group = f"e2e-stale-err-{uuid.uuid4().hex[:8]}"
    await client.patch(f"/groups/{group}/quota", json={"total_tokens": 3})
    rid = (
        await client.post(
            "/requests",
            json={"group": group, "prompt": "G-OLD-ERR", "max_tokens": 5,
                  "fail_after": 0, "step_delay": 0.6},
        )
    ).json()["id"]
    await wait_in_flight(client, rid)
    rv = await client.post(
        f"/requests/{rid}/revise",
        json={"prompt": "G-NEW-OK", "eos_after": 1, "fail_after": None, "step_delay": 0.08},
    )
    check(rv.status_code == 200, "G2 报错旧步在途时改稿 200")
    end = await settle(client, rid)
    end_req = (await client.get(f"/requests/{rid}")).json()
    check(end["status"] == "completed" and end["error"] is None,
          f"G2 新稿照常完成且无错误，不被旧报错带失败（{end['status']}, error={end['error']}）")
    check(end_req["output_tokens"] == ["G-NEW-OK#tok1"], f"G2 输出 {end_req['output_tokens']}")
    hits = await wait_event(client, rid, "orphan_error_discarded")
    check(len(hits) == 1 and hits[0]["revision"] == 1, "G2 旧稿迟到报错恰好被隔离一次")
    await wait_orphan_drained(client, rid)
    g = (await client.get(f"/groups/{group}")).json()
    check((g["used_tokens"], g["reserved_slots"]) == (1, 0), f"G2 额度干净（{g['used_tokens']},{g['reserved_slots']}）")

    # G3：已结束请求改稿 -> 409
    group = f"e2e-term-{uuid.uuid4().hex[:8]}"
    await client.patch(f"/groups/{group}/quota", json={"total_tokens": 3})
    rid = (
        await client.post(
            "/requests",
            json={"group": group, "prompt": "G-DONE", "max_tokens": 3,
                  "eos_after": 0, "step_delay": 0.02},
        )
    ).json()["id"]
    await settle(client, rid)
    resp = await client.post(f"/requests/{rid}/revise", json={"prompt": "G-X"})
    check(resp.status_code == 409, f"G3 终态请求改稿返回 409（实际 {resp.status_code}）")


async def main() -> int:
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=10.0) as client:
        try:
            docs = await client.get("/docs")
            check(docs.status_code == 200, f"服务在线且 /docs 可访问（{BASE_URL}/docs）")
        except httpx.HTTPError as exc:
            print(f"无法连接服务 {BASE_URL}: {exc}")
            return 2

        failures = 0
        for scenario in (
            scenario_a_contention,
            scenario_b_adjust_during_decode,
            scenario_c_eos_releases_slot,
            scenario_d_error_releases_slot,
            scenario_e_revise_during_decode,
            scenario_f_revise_after_first_charge,
            scenario_g_stale_eos_and_error,
        ):
            try:
                await scenario(client)
            except Exception as exc:  # 含 CheckFailure 与意外错误：记录后继续其余场景
                failures += 1
                print(f"    !! 场景失败: {type(exc).__name__}: {exc}")

        print("\n=== 服务端留存的全部请求与组状态 ===")
        for req in (await client.get("/requests")).json():
            print(
                f"  - {req['id']} group={req['group']} status={req['status']} "
                f"used={req['used_tokens']}/{req['max_tokens']} output={req['output_tokens']}"
            )
        for grp in (await client.get("/groups")).json():
            print(
                f"  - group={grp['group']} total={grp['total_tokens']} used={grp['used_tokens']} "
                f"available={grp['available_tokens']} reserved={grp['reserved_slots']}"
            )

    print(f"\n结论：{'全部通过' if failures == 0 else f'{failures} 个场景失败'}")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
