# 共享摘要推理节点（FastAPI 演示）

多组应用共用一个摘要推理节点。各组可随时调整自己的**生成词元总额**，同组请求共享该额度；每个解码步开始前先预留一个名额，只有产出**正文词元**才扣账，遇到结束标记或解码器报错则归还名额并结束请求。调额立即约束新的解码步，已经开跑的步照常结算；没有名额时请求保留已有输出并挂起，一旦有名额就从原处续写。

## 目录结构

```
app/
  main.py           FastAPI 路由与请求执行协程
  quota.py          组级额度/名额状态机（asyncio 条件变量）
  mock_decoder.py   本地模拟解码器（可配 EOS / 报错 / 步耗时）
  models.py         Pydantic 模型与状态枚举
tests/
  run_tests.py      端到端试跑脚本（4 个场景）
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
| GET | `/requests` | 查看已有请求及输出，可按 `?group=` 过滤 |
| GET | `/requests/{id}` | 查看单个请求完整输出 |
| GET | `/requests/{id}/progress` | 查询请求进度 |
| GET | `/groups` | 列出所有组的余量、预留名额、请求计数 |
| GET | `/groups/{group}` | 查询组内余量 |
| PATCH | `/groups/{group}/quota` | 调整生成词元总额（绝对值，立即生效） |

请求状态：`pending`（等待首个名额）→ `decoding`（名额已预留，步执行中）/ `waiting`（等待下一个名额，输出保留）→ 终态 `completed`（遇 EOS）、`limit`（达到单篇上限）、`failed`（解码报错）。

## 端到端试跑

```bash
python tests/run_tests.py
```

覆盖场景：

- A. 两个请求争用最后一个名额（总额=1）：一个先跑、一个挂起，调额后两者从原处续写到完成；
- B. 解码中调额：在途步照常结算，调小后新步挂起且不超发，再调大后续写，直到单篇上限；
- C. EOS：结束标记归还名额、本身不扣账；
- D. 解码报错：归还名额、出错前正文词元照常扣账，请求置 `failed`。

## 额度协议（实现要点）

1. `quota.reserve()`：`available = total - used - reserved < 1` 时在条件变量上等待；
2. 解码返回正文词元 → `quota.commit()`：名额转扣账（`reserved -= 1, used += 1`）；
3. 解码返回 EOS 或抛错 → `quota.release()`：仅归还名额（`reserved -= 1`），不扣账；
4. `quota.adjust_total()`：改 `total` 后 `notify_all()`，挂起请求立即按新额度竞争；
5. 全部状态在单事件循环内的锁/条件变量保护下修改，无后台轮询。

## 已知边界

- 存储为进程内内存态，重启丢失；多副本部署需换共享存储与分布式额度协调；
- 演示用单事件循环协程模拟解码并发，真实推理引擎接入时把 `MockDecoder` 替换为实际客户端即可，额度协议不变。
