"""改稿并发压测（对运行中的服务发真实 HTTP 请求）。

30 个请求并发提交，随机在 pending / 在途首步 / 首词扣账后改稿 0~2 次，
结束后核对：

- 每次改稿返回 200（扣账前）或 409（扣账后），稿本号与输出前缀一致；
- 成功改稿后的输出只含最终稿前缀（v2#/v3#），绝不混入原稿 v1# 词元；
- 每个请求 orphan_steps 归零、组 reserved_slots 归零；
- 组 used_tokens 恰好等于组内各请求 used_tokens 之和，余量恒等且非负。

用法：
    python tests/stress_revise.py
    BASE_URL=http://127.0.0.1:8000 N=60 python tests/stress_revise.py
"""

import asyncio
import os
import uuid
import random

import httpx

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:8000").rstrip("/")
N = int(os.environ.get("N", "30"))
GROUPS = [f"stress-{uuid.uuid4().hex[:6]}-{i}" for i in range(3)]
TOTAL = 100_000
random.seed(11)

TERMINAL = {"completed", "failed", "limit"}


async def get_req(client, rid):
    return (await client.get(f"/requests/{rid}")).json()


async def one(client, idx):
    group = GROUPS[idx % 3]
    mt = random.randint(2, 5)
    delay = random.uniform(0.03, 0.20)
    body = {
        "group": group, "prompt": f"P1-{idx}", "draft_label": "v1",
        "max_tokens": mt, "step_delay": delay,
    }
    if random.random() < 0.7:
        body["eos_after"] = max(1, mt - 1)
    rid = (await client.post("/requests", json=body)).json()["id"]

    # Half the requests specifically wait for the in-flight first step;
    # the rest revise immediately (often while still pending).
    if idx % 2 == 0:
        for _ in range(300):
            p = (await client.get(f"/requests/{rid}/progress")).json()
            if p["used_tokens"] >= 1:
                break
            if p["in_flight"] and p["status"] == "decoding":
                break
            await asyncio.sleep(0.005)

    r = await client.post(
        f"/requests/{rid}/revise",
        json={"prompt": f"P2-{idx}", "draft_label": "v2",
              "step_delay": random.uniform(0.01, 0.08)},
    )
    assert r.status_code in (200, 409), (rid, r.status_code, r.text)

    revised = r.status_code == 200
    did_two = False
    if revised and idx % 5 == 0:
        # optional second revision, tolerate the token-winning race -> 409
        r3 = await client.post(
            f"/requests/{rid}/revise",
            json={"prompt": f"P3-{idx}", "draft_label": "v3"},
        )
        assert r3.status_code in (200, 409), r3.status_code
        did_two = r3.status_code == 200

    # settle + orphan drain
    final = None
    for _ in range(500):
        final = await get_req(client, rid)
        if final["status"] in TERMINAL and final["orphan_steps"] == 0:
            break
        await asyncio.sleep(0.02)
    assert final and final["status"] in TERMINAL and final["orphan_steps"] == 0, (rid, final)

    assert final["used_tokens"] == len(final["output_tokens"]), final

    if not revised:
        assert final["revision"] == 1, final["revision"]
        assert all(t.startswith("v1#") for t in final["output_tokens"]), final["output_tokens"]
    elif did_two:
        assert final["revision"] == 3, final["revision"]
        assert all(t.startswith("v3#") for t in final["output_tokens"]), final["output_tokens"]
        assert not any(t.startswith(("v1#", "v2#")) for t in final["output_tokens"])
    else:
        assert final["revision"] == 2, final["revision"]
        assert all(t.startswith("v2#") for t in final["output_tokens"]), final["output_tokens"]
        assert not any(t.startswith("v1#") for t in final["output_tokens"])

    return group, final["used_tokens"]


async def main():
    async with httpx.AsyncClient(base_url=BASE, timeout=20) as client:
        for g in GROUPS:
            await client.patch(f"/groups/{g}/quota", json={"total_tokens": TOTAL})
        results = await asyncio.gather(*[one(client, i) for i in range(N)])
        used_by_group = {g: 0 for g in GROUPS}
        for g, u in results:
            used_by_group[g] += u

        snaps = {g["group"]: g for g in (await client.get("/groups")).json()}
        for g in GROUPS:
            snap = snaps[g]
            assert snap["reserved_slots"] == 0, snap
            assert snap["used_tokens"] == used_by_group[g], (g, snap, used_by_group[g])
            assert snap["available_tokens"] == TOTAL - used_by_group[g], snap
        n_revised = sum(1 for _g, _u in results)
        print("STRESS OK:", N, "requests settled; total charged",
              sum(used_by_group.values()), "; per-group", used_by_group)


asyncio.run(main())
