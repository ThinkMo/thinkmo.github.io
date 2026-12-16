+++
keywords = ["agent", "durable-execution", "architecture", "langgraph", "postgres", "temporal"]
title = "生产级 Agent 持久化执行架构实战：从故障恢复到长任务闭环"
slug = "agent-durable-execution"
description = "聚焦生产级 Agent 平台的持久化执行（Durable Execution）架构，通过长任务断线续传与审批挂起、双写丢消息、Worker Crash 脑裂、工具副作用与 Sandbox 崩溃四大实战场景，拆解 Postgres 事务消息表（Transactional Outbox）、CAS/Lease/Fencing、带 Lease 版本号校验的断点（Fenced Checkpoint）与 Workspace Snapshot 的轻量闭环，并横向对比 Temporal 等业界高并发方案。"
categories = ["llm"]
disqusIdentifier = "agent-durable-execution"
comments = true
clearReading = true
date = 2026-12-16T19:20:00+08:00
showSocial = false
showPagination = true
showTags = true
showDate = true
+++

在上一篇《[2026 Agent Harness 生态演进](/2026/12/agent-harness-2026/)》中提到一个核心趋势：随着模型能力跃升，Prompt这一层中的限制/规则在变薄，而底层的**持久化状态与执行底座**正在成为不可替代的工程壁垒。

把一个本地能跑的 Agent Demo 推向生产环境，最大的分水岭是**持久化执行（Durable Execution）**。普通 Web 服务的一次 HTTP 请求几十毫秒结束，挂了重试即可；但生产级 Agent 是一串**长周期、有状态、非确定性、且带有真实外部副作用的分布式任务**——它可能连续推理十几分钟，中途等待人工审批两小时，在 Sandbox 里写了几十个文件，可能还要调用外部写接口。只要进程重启、网络抖动或客户端关闭页面或会话，内存中的 `while` 循环就会瞬间丢失。

在我们自己的 Agent Platform 架构实践中，没有引入重型工作流引擎，而是确立了一条非常务实的底层模式：

```text
at-least-once delivery
+ conditional state transition (CAS)
+ lease & fencing
+ idempotent side effects
```

遵循的第一性原理是：**故障后重放（Replay），而不是试图恢复原进程。**

下面这张动图展示了这套持久化执行架构的端到端全链路——从任务创建、事务消息表落盘与异步投递、CAS 抢占、带 Lease 版本号校验的断点（Fenced Checkpoint）与 Workspace Snapshot 持久化，到实时事件流返回与终态回收：

![Agent 平台持久化执行整体架构与端到端执行流程](images/01-durable-architecture-flow.gif)

在拆解具体故障场景之前，先记住这套架构最底层的**状态分层契约**——所有可靠性保证，都建立在“谁是事实真相、谁只是临时视图”的清晰边界上：

| 状态类型 | 存储位置 | 生命周期 | 核心职责 |
| :--- | :--- | :--- | :--- |
| **Runtime Context** | Worker 内存 | 单次 run | 当前 `run_id`、`sandbox_id`、`lease_token` 等运行时路由上下文 |
| **Graph State** | Postgres（`checkpoints`） | thread 级 | LangGraph 每步持久化的消息、pending writes 与中断元数据 |
| **Run Current State** | Postgres（`runs`） | run 生命周期 | 唯一状态机、当前 `owner_id`、`lease_token` 与过期时间 |
| **Event Facts** | Postgres（`run_events`） | 长期审计 | 只追加、不可变的顺序事件事实，主键 `(run_id, seq)` |
| **Delivery Work** | Postgres（`outbox_messages`） | 发布后清理 | **事务消息表（Transactional Outbox）**，存放待投递到 Redis 的命令与事件意图 |
| **Live Transport** | Redis Stream | 短期缓冲 | 任务命令交接与实时事件推送，**丢失后可由 Postgres 重建** |
| **Workspace & Artifacts** | Sandbox + Object Storage | run 级 / 长期 | 临时代码执行环境与增量工作区快照、最终产物 |

下面，我们直接进入四个最容易把生产 Agent 打垮的真实场景，看这套架构如何逐一兜底。

---

## 场景一：长任务运行——客户端断线、事件回放与人工审批挂起

生产级 Agent 任务动辄运行几分钟甚至跨小时。如果 API Gateway 直接把客户端的 HTTP/SSE 连接和后端 Worker 的执行生命周期绑死，只要用户切个网络、刷新页面，或者 Gateway 发版重启，任务就会中断或丢进度；而如果任务中途需要人工审批（Human-in-the-loop），让 Worker 一直挂着协程空等，几十个并发就能把进程和 Sandbox 槽位占满。

我们的解法是把**控制面、执行面、持久事实与实时传输彻底解耦**：

![场景一：长任务断线续传与人工审批挂起恢复](images/02-long-run-resume.gif)

### 1. 客户端断线续传：Postgres 高水位 + Redis 实时拼接

Gateway 既不直接调用 Worker，也不轮询完整数据库表，而是组合 `Postgres（持久回放） + Redis Stream（实时投递）`。当客户端断线重连，只需在请求头中带上最后收到的事件序号：

```http
GET /v1/runs/{run_id}/events
Last-Event-ID: 20
```

Gateway 收到请求后严格执行四步拼接：
1. 先查询 Postgres，获取该 `run_id` 当前已提交事件的高水位 `H`（例如 `H = 25`）。
2. 从 Postgres `run_events` 顺序回放 `20 < seq <= 25` 的事件，补齐断线期间漏掉的所有事实。
3. 追平高水位后，无缝切换到 Redis Stream 订阅 `seq > 25` 的实时事件。
4. 全程按 `seq` 去重并检测连续性——一旦发现序号缺口，立即回查 Postgres 补齐。

这里有一个很关键的性能细节：**不要把逐个 Token Delta 写进 Postgres**。纯打字机动画性质的 Token 流只走 Redis；面向持久化的文本可以每 200ms 或 4KB 合并为一个 `message.chunk`，最终落盘 `message.completed`。这样既保住了完整回放与审计，又不会把关系型数据库写爆。

### 2. 人工审批挂起：零计算空转的 Suspend / Resume

当 Agent 执行到高风险工具（如发送外部请求、执行破坏性变更）触发 Human-in-the-loop 中断时：
- Worker 先把当前 Graph State 完整提交到 Postgres `checkpoints`，记录 `approval.required` 事件。
- Coordinator 将 `runs.status` 切换为 `waiting_approval`，**立刻释放 Worker 内存与 Lease**。此时即使人类 8 小时后才审批，平台也不会占用任何 Worker 线程。
- 审批通过后，Coordinator 在同一事务中写入 `approval.resolved` 和事务消息表（`outbox_messages`），将状态切回 `queued`。
- 新 Worker 领取任务，按同一 `thread_id` 恢复 Checkpoint，传入审批结果原地续跑：

```python
await agent.ainvoke(
    Command(resume=approval_result),
    config=config,
    context=runtime_context,
)
```

---

## 场景二：任务创建瞬间崩溃——消除数据库与队列的双写窗口

回到任务起点：用户发起 `POST /sessions/{session_id}/runs` 创建任务时，最经典的分布式坑就是**双写窗口**：

```text
INSERT runs (status='queued')
COMMIT
<-- 进程在这里 Crash 或网络超时 -->
XADD Redis (run.dispatch_requested)  // 永远没发出去！
```

结果就是数据库里躺着一条永远处于 `queued` 的僵尸任务，而 Worker 永远收不到调度消息。反过来先写 Redis 再写数据库更糟，Worker 拿到消息去查库直接报错。

我们的做法是在 Coordinator 的单一数据库事务里引入**事务消息表（Transactional Outbox）**：API Gateway 绝不先写库再发队列，而是同步调用 `Coordinator.create_run()`，在一个 Postgres 事务中同时落盘“业务状态”和“待发送消息”：

```sql
BEGIN;

INSERT INTO runs(run_id, status)
VALUES (:run_id, 'queued');

INSERT INTO run_events(run_id, seq, event_type)
VALUES (:run_id, 1, 'run.created');

INSERT INTO outbox_messages(
    message_kind, message_type, topic, aggregate_id, aggregate_seq
)
VALUES
    ('event', 'run.created', 'run.events', :run_id, 1),
    ('command', 'run.dispatch_requested', 'run.commands', :run_id, NULL);

COMMIT;
```

事务提交后，API 立刻返回 `202 Accepted`。后台独立的 **Dispatcher** 周期扫描事务消息表 `outbox_messages`，用 `FOR UPDATE SKIP LOCKED` 无锁竞争地领取待发记录，异步投递至 Redis Stream 后标记 `published_at`。

如果 Dispatcher 刚把消息推进 Redis、还没来得及更新 `published_at` 就崩溃了怎么办？重启后这条消息会被再投递一次。这正是我们坚持 **`at-least-once` 语义** 的原因——Dispatcher 只管可靠投递，下游 Worker 通过 CAS 保证重复消息绝对安全。同时，后台还配有一个 **Reconciler** 专门巡检跨组件异常漂移（例如 `queued` 超时却没有待发事务消息、终态 run 仍残留 Sandbox），与 Dispatcher 形成“正常投递 + 异常兜底”的双保险。

---

## 场景三：Worker 故障 Crash 与网络分区脑裂

这是生产级 Agent 平台最核心的稳定性考验。假设一个复杂任务已经跑了 10 轮模型推理，承载它的 Worker Pod 突然 OOM Crash、宿主机重启，或者遭遇长时间 GC / 网络分区假死。

如果没有严谨的所有权机制，会出现两种灾难：要么任务永久卡死在 `running`；要么新 Worker 接管后，假死的旧 Worker 突然恢复网络，两个 Worker 同时向同一个 `thread_id` 的 Checkpoint 疯狂写入，直接把会话状态写脏（脑裂）。

我们用 **`CAS 领取 + Lease 租约 + Reaper 回收 + Fencing Token + 带 Lease 版本号校验的断点（Fenced Checkpoint）`** 五环相扣来彻底封死脑裂：

![场景三：Worker 故障 Crash 接管与 Fencing 防脑裂](images/03-worker-crash-fencing.gif)

### 1. CAS 原子领取与 Lease 心跳

同一 Session 同一时刻严格坚持**单写者原则**（不同 Session 可并行，同一 Session 串行）。当多个 Worker 同时收到重复的调度消息时，通过单条条件更新抢占执行权：

```sql
UPDATE runs
SET status = 'running',
    owner_id = :worker_id,
    lease_token = lease_token + 1,
    lease_expires_at = clock_timestamp() + interval '30 seconds'
WHERE run_id = :run_id
  AND status = 'queued'
RETURNING lease_token;
```

更新 1 行即领取成功，拿到单调递增的 `lease_token`；更新 0 行则直接静默丢弃重复消息。

领取成功后，每个 run 由独立的 **Run Supervisor** 以结构化并发同时托管五件事：`agent execution`、`lease heartbeat`、`cancellation watcher`、`event stream sink` 和 `run timeout`。初始租约参数为：
- `lease TTL = 30s`、`heartbeat = 10s`、`reaper scan = 5s`、`safety margin = 5s`。
- **所有时间判断统一使用 Postgres `clock_timestamp()`**，彻底消除多节点服务器时钟漂移带来的误判。

### 2. Reaper 接管与断点重放

一旦 Worker-A Crash 停止续租，超过 30s 后 **Reaper** 巡检发现租约过期，立即驱动状态机流转：

```text
running -> recovering -> queued
```

Reaper 会记录租约到期事件、请求终止旧 Sandbox、释放会话所有权、递增 `attempt` 并在未超重试上限时重新入队。随后 Worker-B 通过 CAS 接管，拿到更大的 `lease_token`（例如从 `41` 变为 `42`），用相同的 `thread_id` 从最近一次持久 Checkpoint 恢复 Graph，并用空输入继续推进：

```python
await agent.ainvoke(
    None,
    config=config,
    context=runtime_context,
    durability="sync",
)
```

### 3. 带 Lease 版本号校验的断点（Fenced Checkpoint）：彻底杀死脑裂

**Lease 只能发现失联，只有 Fencing（单调递增的租约版本号校验）才能阻止旧 Owner 复活后继续写入。**

普通开源 Checkpointer（如默认的 `PostgresSaver`）并不理解业务层的 Lease，只管往数据库里覆盖写断点。在生产环境中，必须将它包装为**带 Lease 版本号校验的 `FencedPostgresSaver`**，让每一次断点写入（`put`、`put_writes`），以及 `run_events`、tool journal、artifact 发布和 Sandbox 执行，都在同一数据库事务（或 Sandbox Manager 门禁）中强制校验租约版本号：

```text
run_id + owner_id + lease_token + lease_expires_at > clock_timestamp()
```

当假死后复活的 Worker-A 带着过期的 `fence=41` 试图写入时，`FencedPostgresSaver` 发现数据库里已经变成 `42`，直接拒绝并抛出 `LeaseLostError`。Run Supervisor 捕获异常后立刻取消所有子协程并退出，旧 Worker 的脏写连数据库大门都进不去。

同时，每次 run 都记录 `agent_version` 与兼容的 Graph 版本，避免发版期间新 Worker 用不兼容的节点结构去恢复旧 Checkpoint。

---

## 场景四：最危险的故障窗口——工具已执行但 Checkpoint 未落盘，以及 Sandbox 崩溃

即使有了 Lease 和 Fencing，还有一个分布式系统里最致命的故障窗口：

```text
1. Worker 调用外部写接口（扣款 / 创建工单 / 发送邮件）-> 成功返回 200
2. Worker 在 Sandbox 里生成了中间数据文件
3. <-- Worker 在这里 Crash，LangGraph Checkpoint 还没来得及提交！ -->
4. 新 Worker 接管，从上一个 Checkpoint 重放该工具节点
```

如果不做额外防护，新 Worker 会**把扣款/发邮件接口再调一遍**；而且更隐蔽的是：**LangGraph Checkpoint 只存图状态，不存 Sandbox 里的本地文件系统**——旧 Sandbox 已经随着崩溃销毁，新 Worker 重跑后续节点时，上一步生成的代码和中间文件全没了。

我们通过 **`tool_executions` 幂等账本 + `Workspace Snapshot` 恢复序** 封住这个窗口：

![场景四：最危险故障窗口——工具幂等账本与 Sandbox 快照恢复](images/04-tool-idempotency-snapshot.gif)

### 1. 工具幂等账本（`tool_executions`）

以 `(run_id, tool_call_id)` 为唯一键建立持久化账本，每次工具调用生成确定性幂等键 `idempotency_key = run_id + tool_call_id`。当新 Worker 重放工具节点时，先查账本再决定动作：

- **命中 `completed`**：说明上次已经执行成功且结果落盘，**直接返回已保存的 `result_ref`**，彻底跳过重复的外部调用。
- **记录不存在**：正常登记 `started` 并调用外部接口，完成后更新 `completed`。
- **停留在 `started`（结果未知）**：先拿 `external_idempotency_key` 向外部系统反查真实状态；如果外部系统根本不支持幂等，则进入人工或自动补偿流程，**绝不盲目重试**。

> 一条必须牢记的底线：**CAS 和 Fencing 只保证同一时刻只有一个合法 Owner，绝不保证外部副作用天然 `exactly-once`。** 幂等键和账本是外部副作用的最后一道护城河。

### 2. Workspace Snapshot 与严格的恢复顺序

为了弥补 Checkpoint 不存 Sandbox 文件系统的缺口，重要文件要么直写 Durable Backend，要么在每个关键工具节点完成后增量上传 `workspace_snapshots` 到 Object Storage（记录 `snapshot_id`、`checkpoint_id` 与 `manifest_hash`）。

此外，共享的 Worker Backend 绝不能把当前 Sandbox 存在实例字段中，必须采用 **`RuntimeRoutedSandboxBackend`**，每次调用动态从当前 `RunContext` 路由出独立的 `sandbox_id` 和 `lease_token`：

```python
class RuntimeRoutedSandboxBackend:
    def _client(self):
        runtime = get_runtime(RunContext)
        return sandbox_manager.client(
            sandbox_id=runtime.context.sandbox_id,
            lease_token=runtime.context.lease_token,
        )
```

故障恢复时，严格遵守**四步恢复顺序**：

```text
create sandbox -> restore workspace snapshot -> restore graph checkpoint -> resume pending node
```

而在正常结束时，则按相反的安全闭环收尾：`stop new tools -> final checkpoint -> upload artifacts -> mark completed -> release lease -> ACK queue message -> terminate sandbox`。

---

## 故障恢复全景速查

把上述机制串联起来，几乎所有单点与网络异常都能收敛为可验证的确定性恢复路径：

| 故障类型 | 检测方式 | 恢复策略 |
| :--- | :--- | :--- |
| **Client 断线** | SSE 连接关闭 | 后台 run 继续推进；重连按 `Last-Event-ID` 从 PG 高水位回放并切 Redis |
| **API Gateway 崩溃** | 健康检查摘除 | 新 Gateway 从 PG 回放并接管 Redis Stream |
| **Dispatcher 崩溃** | Outbox 未标记发布 | 新实例通过 `SKIP LOCKED` 继续扫描投递 |
| **Redis 故障** | publish / read 失败 | Outbox 保留在 PG，Gateway 临时退化为直查 PG |
| **Worker Crash** | Lease 30s 到期 | Reaper 状态切 `recovering → queued`，新 Worker 拿新 `fence` 恢复 Checkpoint |
| **网络分区脑裂** | Lease 无法续期 | `FencedPostgresSaver` 与 Sandbox 拒绝旧 `fence` 写入，旧 Supervisor 自杀 |
| **工具完成前崩溃** | 重放时查 `tool_executions` | `completed` 直接复用结果；`started` 反查外部状态或走补偿 |
| **Sandbox 崩溃** | 心跳 / 命令失败 | 重建 Sandbox → 恢复 Object Storage Snapshot → 恢复 Graph Checkpoint |
| **Postgres 故障** | DB 操作报错 | **Fail Closed**，立即停止续租与状态提交，防止无事实依据的盲跑 |

---

## 业界高并发架构对照：为什么我们现阶段没上 Temporal？

聊完我们自己的实现，回到一个架构评审时几乎必被问到的问题：**目前业界高并发 Agent Platform 都用什么做持久化执行？为什么我们不直接上 Temporal？**

纵观 2025–2026 年业界生产级 Agent 平台，持久化执行大致分化为四条路线：

| 架构路线 | 代表方案 | 核心机制 | 优势与局限 |
| :--- | :--- | :--- | :--- |
| **1. 独立事件溯源工作流引擎** | **Temporal**（OpenAI Codex、Replit 等大规模场景）、**Restate** | 不可变 Event History + 确定性代码重放（或流式日志状态机） | 极强的跨天编排、Saga 补偿与海量并发调度；但运维重、编程模型约束强 |
| **2. Serverless 步骤级持久执行** | **Inngest**、**Trigger.dev**、**Cloudflare Workflows / Durable Objects** | `step.run()` 粒度落盘 + 休眠唤醒（Suspend/Resume） | 极佳的 Serverless / 边缘弹性，等待审批零空转；强绑定特定云厂商或 TypeScript 生态 |
| **3. 数据库原生 / 轻量自研状态机** | **DBOS**、**本文方案（PG 事务消息表 + Lease/Fencing + LangGraph）** | 业务库 Postgres 单事务守住状态机与事务消息表，Redis 仅做实时传输 | 零新增重型中间件、本地 ACID 事务清晰、故障模式易推理；需自建 Dispatcher/Reaper 与带 Lease 校验的断点存储 |
| **4. 纯应用层图检查点** | **LangGraph Platform** | Super-step 级 Checkpointer（Postgres / Redis） | 天然贴合循环 Agent 图与人工中断；但本身缺少完整分布式调度与 Fencing，生产需外包控制面或底层跑在 Temporal/DBOS 上 |

### 我们的演进判断

在几十到几百并发活跃 run、以分钟至小时级任务为主、且团队已经重度依赖 Postgres + Redis + LangGraph 的阶段，**“Coordinator + 事务消息表（Transactional Outbox） + CAS/Lease/Fencing + 带 Lease 版本号校验的断点 + Workspace Snapshot”** 是性价比最高、最容易推理和验证的架构选择——整个系统只有 Postgres 一个持久化事实源，没有任何神秘的黑盒状态机。

什么时候应该考虑引入 Temporal？拐点也很明确：**当平台开始出现大量跨天/跨周的多 Agent 复杂编排、深层嵌套子工作流、密集的定时回调与复杂 Saga 补偿步骤，手写状态机和 Reconciler 的维护成本超过维护一套 Temporal 集群的成本时**，再平滑演进也不迟。

## 结语

把长时间运行、有状态、会调用外部工具甚至执行不可信代码的 Agent 变成可靠的生产系统，10% 在模型能力，90% 在分布式系统工程。无论是自研轻量级 Postgres 状态机，还是未来演进到 Temporal，底层的核心命题永远不变：**让每一次状态流转有事实可依，让每一次故障接管有租约版本号校验兜底，让每一次外部副作用有幂等可验。**
