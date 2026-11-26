# 共享摘要推理节点（FastAPI 演示）

多组应用共用一个摘要推理节点。各组可随时调整自己的**生成词元总额**，同组请求共享该额度；每个解码步开始前先预留一个名额，只有产出**正文词元**才扣账，遇到结束标记或解码器报错则归还名额并结束请求。调额立即约束新的解码步，已经开跑的步照常结算；没有名额时请求保留已有输出并挂起，一旦有名额就从原处续写。

## 目录结构

```
app/
  main.py           FastAPI 路由、改稿裁决与按“稿本代际”运行的解码协程
  quota.py          组级额度/名额状态机（asyncio 条件变量）
  mock_decoder.py   本地模拟解码器（可配 EOS / 报错 / 步耗时 / 稿本前缀）
  models.py         Pydantic 模型与状态枚举
tests/
  run_tests.py      端到端试跑脚本（A–G 共 7 个场景）
  stress_revise.py  改稿并发压测（30 请求，核对输出隔离与全局额度恒等）
Dockerfile
docker-compose.yml
requirements.txt
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 打开交互文档
open http://localhost:8000/docs   # Linux: xdg-open http://localhost:8000/docs
```

不用 Docker 时可直接本地运行：

```bash
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## API 一览（详见 /docs）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/requests` | 提交请求（`group`、`prompt`、`max_tokens`，另带模拟解码器参数） |
| POST | `/requests/{id}/revise` | **改稿**：首个正文词元扣账前替换提示词，**沿用原请求 ID** |
| PATCH | `/requests/{id}` | 改稿的 REST 别名（请求体同样传 `prompt`） |
| GET | `/requests` | 查看已有请求及输出，可按 `?group=` 过滤 |
| GET | `/requests/{id}` | 查看单个请求完整输出 |
| GET | `/requests/{id}/progress` | 查询请求进度 |
| GET | `/requests/{id}/events` | 查看改稿、旧步迟到结果被丢弃等审计事件 |
| GET | `/groups` | 列出所有组的余量、预留名额、请求计数 |
| GET | `/groups/{group}` | 查询组内余量 |
| PATCH | `/groups/{group}/quota` | 调整生成词元总额（绝对值，立即生效） |

> 改稿接口另注册了若干不出现在 `/docs` 里的兼容别名（`POST /requests/{id}/revision(s)`、`/prompt`、`/correct`、`/redraft`、`/rewrite`，以及 `PUT/PATCH …/prompt`、`PUT /requests/{id}`），请求体也接受 `new_prompt` 等字段名和 `?prompt=` 查询参数。

请求状态：`pending`（等待首个名额）→ `decoding`（名额已预留，步执行中）/ `waiting`（等待下一个名额，输出保留）→ 终态 `completed`（遇 EOS）、`limit`（达到单篇上限）、`failed`（解码报错）。

## 改稿（沿用原请求 ID）

调用方在摘要**还没出词**时发现材料有误，可调 `POST /requests/{id}/revise` 换掉提示词，ID 不变。

**裁决以改稿生效瞬间的状态为准**（裁决段在单事件循环内没有 `await`，不会与解码协程交错）：

- 请求不存在 → `404`；
- 请求已结束（`completed/failed/limit`），或**首个正文词元已扣账**（`used_tokens >= 1`）→ `409 Conflict`，**原稿、已有输出、额度全部保留**，不会另起协程；
- 否则 → `200`，`revision +1`，新稿开始。

改稿成功后的名额与隔离协议（与需求逐条对应）：

1. **新稿另领名额**：新稿协程重新走一遍 `quota.reserve()`，与旧稿名额相互独立；
2. **旧在途步继续占原名额**：改稿瞬间若旧稿第一步正在解码，把它标记为一个 orphan（响应里 `orphan_steps=1`、`in_flight=true`），**不取消**；
3. **原名额只归还一次**：旧步醒来后无论拿到迟到的正文词元、EOS 还是报错，都只 `quota.release()` 一次，**不 `commit`**；
4. **迟到结果全部隔离**：旧词元不追加到输出、不扣账；旧 EOS 不会 `completed` 新稿；旧报错不会 `failed` 新稿。这些事件可在 `GET /requests/{id}/events` 看到（`orphan_token/eos/error_discarded`）；
5. **有空额即可并发先跑**：组内 `available >= 1` 时，新稿会在旧步结束前预留第二个名额并开跑（此时 `GET /groups/{g}` 可见 `reserved_slots=2`）；总额=1 时新稿则挂起，等旧步归还唯一名额后才跑；
6. 若改稿时旧稿只是 `pending` 挂起等名额（尚未预留），直接取消那个等待协程，避免它醒来仍用旧稿。

**怎么一眼看出用的是哪份稿**：模拟解码器给正文词元加稿本前缀——

- 原稿（r1，未给 `draft_label`）仍是 `tok1 tok2 ...`，与旧用例完全兼容；
- 改稿后的稿本默认以**新提示词原文**为前缀，如 `新摘要#tok1`；
- 也可在提交/改稿时传 `draft_label`（兼容 `label/tag/draft_tag/token_prefix`）自定义短标记，如 `v2#tok1`。

### 在 /docs 上点一遍

```bash
docker compose up --build
open http://localhost:8000/docs
```

1. `PATCH /groups/{group}/quota`：把 `total_tokens` 调成例如 `6`（新组总额默认 0，不调额会一直 `pending`）；
2. `POST /requests`：`step_delay` 给 `1.0`（留足改稿窗口），`draft_label` 可填 `原稿`，执行后记下返回的 `id`；
3. 在第一个词元出现前（约 1 秒内）`POST /requests/{id}/revise`：body 填新的 `prompt`，可把 `step_delay` 改成 `0.1`、`draft_label` 填 `新稿`；
4. 连续 `GET /requests/{id}` 或 `/progress`：输出最终只有 `新稿#tok1 ...`；`GET /groups/{group}` 能先看到 `reserved_slots=2` 再回落到 `0`；`GET /requests/{id}/events` 能看到被丢弃的 `原稿` 迟到结果；
5. 等 `used_tokens >= 1` 后再调一次 `/revise`：返回 `409`，原稿、输出与额度不变。

命令行等价流程也可直接跑下面的自测脚本。

## 端到端试跑

```bash
pip install -r requirements.txt   # 含 httpx；或单独 pip install httpx
uvicorn app.main:app --port 8000  # 另开一个终端起服务后：
python tests/run_tests.py
python tests/stress_revise.py     # 可选：30 并发改稿压测与全局额度核对
```

覆盖场景：

- A. 两个请求争用最后一个名额（总额=1）：一个先跑、一个挂起，调额后两者从原处续写到完成；
- B. 解码中调额：在途步照常结算，调小后新步挂起且不超发，再调大后续写，直到单篇上限；
- C. EOS：结束标记归还名额、本身不扣账；
- D. 解码报错：归还名额、出错前正文词元照常扣账，请求置 `failed`；
- E. **解码中换稿**：新稿另领名额，有空额时 `reserved_slots=2` 并发先跑；旧步迟到词元恰好隔离一次、名额只归还一次，输出只含新稿；
- F. **首词扣账后改稿 -> 409**：原稿/稿本号/输出/额度快照全部不变，调额后原请求唯一协程续跑到上限、无重复扣账；
- G. 旧步迟到的 **EOS / 报错**不会结束/失败新稿；终态请求改稿 -> 409。

最近一次本地运行：A–G 共 **64 个断言全部 PASS**（连跑 3 次稳定），`stress_revise.py` 30 个并发请求两轮均通过（详见 `DELIVERY.md`）。

## 额度协议（实现要点）

1. `quota.reserve()`：`available = total - used - reserved < 1` 时在条件变量上等待；
2. 解码返回正文词元 → `quota.commit()`：名额转扣账（`reserved -= 1, used += 1`）；
3. 解码返回 EOS 或抛错 → `quota.release()`：仅归还名额（`reserved -= 1`），不扣账；
4. `quota.adjust_total()`：改 `total` 后 `notify_all()`，挂起请求立即按新额度竞争；
5. 全部状态在单事件循环内的锁/条件变量保护下修改，无后台轮询。

## 已知边界

- 存储为进程内内存态，重启丢失；多副本部署需换共享存储与分布式额度协调；
- 演示用单事件循环协程模拟解码并发，真实推理引擎接入时把 `MockDecoder` 替换为实际客户端即可，额度协议不变。
