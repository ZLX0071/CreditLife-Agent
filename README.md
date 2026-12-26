# CreditLife-Agent — 面向银行信用卡与贷后催收场景的合规护栏型多 Agent 智能客服

**`Python 3.12`** · **`FastAPI`** · **`Docker Compose 全栈`** · **`LLM: qwen-plus`** · **`评测: LLM-as-Judge 五维`** · **`SQLite / PostgreSQL 运行时持久层`** · **`CI: GitHub Actions`**

> **项目属性**：从一个通用电商客服多 Agent 架构出发做的信贷场景改编与深入——**合规护栏与评测体系为核心增量**（场景语料、分层评测集、合规评测维度、危机干预与多项工程修复为本人二开内容，关键决策见第 7 节，证据见 [评测报告](docs/评测报告.md)）。
>
> **文档导航**：[评测报告](docs/评测报告.md)｜[PRD（含 5 条 ADR）](docs/PRD-CreditLife-Agent.md)｜[竞品分析](docs/竞品分析-AI客服.md)｜[竞品分析·实测报告](docs/竞品分析-AI客服-实测报告.md)｜[架构图](docs/架构图.md)｜[技术亮点](docs/技术亮点.md)｜[使用指南](docs/使用指南.md)

**账户授权与会话隔离**　[验收结果和兼容性](REVIEW.md#独立账户授权与跨登录隔离) · [盲测复现](docs/authority-eval.md)。最终独立卷通过 47/50，22 次第三方或主体不明请求均未返回模拟账单，仍有两次本人误拦或多余确认。仅限隔离模拟。升级后请重新登录，真实模型模式的客户需要明确配置 account_id。

本页 5 分钟回答三个问题：**做了什么产品、为什么这么做、怎么证明有效**。

---

## 本地离线工作台

使用 Python 3.11，首次安装依赖需要软件包源。启动时不需要模型密钥、Docker、Redis 或 ChromaDB。

```bash
python3.11 -m venv .venv
.venv/bin/python -m pip install -r requirements-offline.txt
.venv/bin/python -m scripts.local_demo
```

打开 [信贷工作台](http://127.0.0.1:18761/)，确认页面显示“离线模拟”。启动终端会分别显示 north、south 两个租户各六个个人访问码。请仅在私人终端运行，不要将终端输出写入日志。使用不同标签页分别登录客户、坐席甲和坐席乙。退出或刷新页面需要重新登录。只输入虚构信息，结束进程后临时账号、会话、工单和导入资料一起清空。

| 身份 | 工作台权限 |
| --- | --- |
| customer-1、customer-2 | 对话和本人历史。客户不会收到内部修订字段 |
| agent-1、agent-2 | 本租户工单队列、已转人工的脱敏会话、领取与处理 |
| observer | 本租户工单概览，无权查看对话或提交处理决定 |
| admin | 本租户的对话调试、工单、知识库、评测、运行状态和操作审计 |

客户发送“我要转人工”，坐席甲领取后可在 5 分钟内独占处理、续期或提前释放。另一位坐席可继续查看。页面每 10 秒及重新聚焦时检查队列，出现更新提示后可刷新，未提交意见留在当前页面。提交冲突会显示最新状态，系统不会自动重试写入。

### 企业 PoC · 多业务协作

使用同租户客户、坐席和管理员，按[六轮规划、角色流程与演示脚本](docs/PoC-roadmap.md)演示核账、接管、退回、评分、质检、报告导出和模拟规则审批。离线模式下工作台调用 `GET /desk` 和 `POST /desk`。接管交易核查需要 history 和 accept，提交规则还需 revise。其他坐席无法代答。管理员可质检和审核草案，只能答复自己接管的单。

所有金额和规则均为虚构示例。除原交易核查外，支持[五类模拟业务与回答核验](docs/service-scenarios.md)。按办理单汇总，包含对话触发的盗刷和催收专项升级。普通聊天不在业务报告内。不执行外部交易、不接收真实凭证。临时演示重启后清空。持久化实例请沿用下方运行时配置。

### 连续追问与答案依据

客户可展开答复中的模拟指南原文或普通知识摘录。主管在评测页核对 7 组 35 轮连续对话的场景、依据、关键事实、禁用信息及升级结果。见[操作步骤与测试边界](docs/dialogue-review.md)。

### 接口与兼容性

- 个人访问码只用于 `POST /auth/login` 的 `X-API-Key` 头。后续请求带 `Authorization: Bearer <token>`，令牌有效期一小时。`POST /auth/logout` 撤销当前令牌。默认使用进程内会话，配置 Redis 后可在不同进程间验证和注销。工作台不写入浏览器持久存储。
- 保留可选的 `CREDITLIFE_API_KEY` 作为 default 租户的单一管理员服务身份，不能代表不同坐席。临时启动器会清除此配置。常规启动可先执行 `.venv/bin/python -m scripts.create_accounts`，生成一次性显示的个人访问码，默认仅把摘要保存在被忽略的 `data/runtime/identities.json`。可通过 `CREDITLIFE_IDENTITIES_FILE` 指定独立路径。已有租户的权限变更在下一次请求校验，新增租户后重启各进程。请勿复用离职人员的账号名。
- 原匿名调用现在返回 401。`/chat` 请省略 `user_id`，继续对话只需提供接口返回的 `conv_id`。旧版 `/legacy` 仅保留静态资源，未适配新登录流程。浏览器默认同源访问。
- 提交 `POST /handoffs/{ticket_id}/resolve` 前先读取工单，将当前 `version` 与 `decision` 一并提交。支持 `claim`、`release`、`revise`、`accept`、`reject`。缺少版本返回 428，版本过期、他人持有或已结单返回 409，最新工单在 `detail.current` 中。处理人由服务端决定。
- 完整服务仍需 `requirements.txt` 和外部依赖。工作台对话记忆按身份和会话分别存放，不再加载该身份在其他对话中的画像。

### 多租户和双进程联调

试用时，可在 north 创建一张工单，登录 south 的同名坐席确认队列不含这张工单。在 north 的「运行状态」查看操作审计，可按账号和操作类型查询最近 20 条记录。

终端启动的临时演示默认使用内存。要演练服务重启、跨进程退出及 Redis 故障，先安装 Redis 6.2 或以上版本的可执行程序。仓库测试会自行启动独立的回环 Redis 和多个应用进程，使用随机访问码和临时业务目录，结束后关闭进程。无需启动其他服务。

```bash
TEST_REDIS_SERVER="$(command -v redis-server)" .venv/bin/python -m pytest -q tests/test_distributed.py
```

手动联调时，在两个应用进程上使用相同的环境变量、账号注册文件和本机数据目录。先准备本机专用 Redis，示例假定它监听 127.0.0.1 的 16379 端口。仅使用测试数据。

```bash
export CREDITLIFE_OFFLINE=1
export CREDITLIFE_STATE_DIR="$PWD/data/runtime/shared"
export CREDITLIFE_IDENTITIES_FILE="$PWD/data/runtime/identities.json"
export CREDITLIFE_SESSION_REDIS_URL=redis://127.0.0.1:16379/0
export CREDITLIFE_SESSION_NAMESPACE=creditlife-qa
.venv/bin/python -m scripts.create_accounts  # 仅首次创建
.venv/bin/python -m uvicorn api.main:app --host 127.0.0.1 --port 18761 --workers 2 --no-access-log
```

- 注册记录支持 `tenant`、`name`、`role` 和访问码摘要 `digest`。旧记录未指定租户时归入 default。租户名用小写字母开头，只允许小写字母、数字、下划线和连字符，最长 31 字符。不同租户可以使用相同账号名，访问码必须唯一。客户端传入的租户头或请求体字段不能改变服务端归属。
- 坐席记录可用 `permissions` 数组列出 `history`、`claim`、`release`、`revise`、`accept`、`reject`。空数组代表只读概览，省略则保留原有六项权限。建议同时授予领取与释放。更新注册文件时使用原子替换。权限、租户、角色或访问码改变后需重新登录。
- 使用独立的 Redis 命名空间隔离不同环境。`CREDITLIFE_SESSION_TTL` 可设置 1 至 86400 秒，默认 3600。登录会话只保存带有效期的令牌摘要键和身份绑定摘要。Redis 不可用时，登录和令牌校验返回 503；空库恢复后需重新登录。应用重启不影响仍在 Redis 中有效的令牌，浏览器刷新仍需重新登录。
- 指定数据目录后，每个租户在独立子目录保存 SQLite 业务库和离线知识覆盖内容。旧的单库不会自动迁移到新目录。使用 SQLite 时多进程需在同一台主机上使用同一本地文件系统。工具追踪和监控统计保留在各进程内，可持久回放的数据请查运行事件和审计。多租户时关闭对外的进程级汇总指标接口。

运行 `.venv/bin/python -m scripts.eval_offline` 复测本地规则。离线模式摘录演示资料，人工接管只创建本地记录，评测不使用模型裁判。详见 [本轮审查与验证](REVIEW.md)。

### 多实例共享存储与故障恢复

所有实例使用相同的账号注册表、PostgreSQL 连接配置和 Redis 服务。下面是本机测试地址示例，需要事先准备数据库、主备复制和 Sentinel。只想运行自动化演练时直接使用本节末尾的测试命令，测试自行创建临时服务。

```bash
export CREDITLIFE_OFFLINE=1
export CREDITLIFE_IDENTITIES_FILE="$PWD/data/runtime/identities.json"
export CREDITLIFE_POSTGRES_DSN='postgresql://qa@127.0.0.1:15432,127.0.0.1:15433/creditlife'
unset CREDITLIFE_SESSION_REDIS_URL
export CREDITLIFE_SENTINELS=127.0.0.1:26379,127.0.0.1:26380,127.0.0.1:26381
export CREDITLIFE_SENTINEL_MASTER=creditlife
export CREDITLIFE_SESSION_NAMESPACE=creditlife-qa
```

- 配置 DSN 后优先使用 PostgreSQL。每个进程为每个租户维护一个有上限的连接池，在专用数据库内使用独立的 `creditlife_<tenant>` schema。应用账号需能创建和维护这些 schema。租约按数据库时钟计算。应用按已认证身份选择 schema，共用数据库角色，数据库角色本身能访问多个租户。
- Sentinel 同时接管登录会话以及完整模式的 Redis 工作记忆和摘要，覆盖工作记忆的 `REDIS_URL`。可分别注入 `CREDITLIFE_SENTINEL_USER`、`CREDITLIFE_SENTINEL_PASSWORD` 与 `CREDITLIFE_SESSION_REDIS_USER`、`CREDITLIFE_SESSION_REDIS_PASSWORD`。命名空间仅隔离登录会话，不同环境请使用独立 Redis。离线模式从业务库取最近消息。完整模式的 ChromaDB 和账号文件仍需另行保障一致性。
- PostgreSQL 仅连接可写节点。支持下方 Patroni 自动选主，也保留先确认 WAL 追平、停旧主、再提升备库的手动演练。连接中断可能返回 503，下次请求重新选取可写节点。先查运行、消息或工单版本核实写入结果，避免盲目重放。Redis 由 Sentinel 自动选主，切换中可能需重新登录。退出时先把撤销记录写入业务库，防止 Redis 旧键复活。异步复制仍可能丢失尚未同步的数据。

**从 SQLite 迁移**。先停所有写入，备份并核对租户和未完成运行，逐租户导入空目标。只读打开源库，排除临时会话锁，事务内按表校验行数、内容摘要和序列起点。相同快照重复导入会跳过，不校验此后新增的数据。出现错误时修复原因再导入。切换后若已产生新写入，不能直接退回旧库。

```bash
.venv/bin/python -m scripts.migrate_postgres --tenant north --source data/runtime/shared/north/runtime.db
# 核对输出的行数和摘要后启动
.venv/bin/python -m uvicorn api.main:app --host 127.0.0.1 --port 18761 --workers 2 --no-access-log
```

旧版 2fc0ebf 的裸 user_id 无法证明新账号归属。未升级的旧库只允许导入 default，历史会话、运行和工单的身份加上 `legacy:` 前缀，审计原文保留。同名客户请新建会话。已有租户标记的库会校验目标租户，缺乏标记的资料需要迁移人核对来源。迁移不复制登录令牌、账号注册表或 ChromaDB。

**本机复测**。使用非 root 账号，安装 PostgreSQL 16 和 Redis 7 的服务端可执行文件。缺少程序时相应集成测试会跳过。

```bash
TEST_PG_BIN="$(pg_config --bindir)" TEST_REDIS_SERVER="$(command -v redis-server)" \
  CREDITLIFE_OFFLINE=1 .venv/bin/python -m pytest -q
```

### PostgreSQL 自动选主与并发演练

应用不自行提升数据库。多主机模式把三个 PostgreSQL 地址写入同一条 `CREDITLIFE_POSTGRES_DSN`，由 Patroni 管理每个数据库节点，三个 etcd 成员保存选主状态。将 [同步复制配置](config/patroni-dcs.json) 作为新集群的 `bootstrap.dcs`。这是本机测试实际加载的参数片段。各节点还需要独立名称、PGDATA、监听地址、复制身份和协调服务地址。已初始化的集群需通过 Patroni 动态配置管理变更。应用仍可连接原有单库。

- **接任条件**。演练同时检查 Patroni 的 `/primary`、`/sync` 和数据库的 `pg_stat_replication`。只有一个主库且已登记同步备库，才开始故障注入。仅看到 PostgreSQL 处于 streaming 不能确认候选资格。旧主失去 etcd 续租能力时由 Patroni 降级，恢复后作为副本追赶。
- **写入边界**。严格同步模式要求一个同步副本，应用连接显式启用 `synchronous_commit=on`。复制不可达可能阻塞提交。协调服务不可达且租约失效时应停止写入。对断连、超时或 503 先核对业务记录，尤其是取消等待同步复制的提交。使用工单版本判断能否再次操作。禁止双边手动提主。实际跨主机还需独立故障域、访问控制、证书、监控和可靠的旧主隔离措施。参见 [Patroni 复制模式](https://patroni.readthedocs.io/en/latest/replication_modes.html) 和 [Watchdog](https://patroni.readthedocs.io/en/latest/watchdog.html)。
- **容量**。每个工作进程为每个租户按需建池，`CREDITLIFE_PG_POOL_SIZE` 默认 6，范围 1–64。每池最多排队 64 个申请，服务启动时等待连接最多 10 秒，运行时排队超过 1 秒返回 503。总连接上限按实例数 × 每实例进程数 × 租户数 × 池上限计算，另留复制、管理和迁移余量。该等待时间不限制已执行的事务。工单、审计、对话写入等同步操作使用工作线程，单个事务始终占用同一连接。

自动选主测试需要 PostgreSQL 16、etcd 3.5、Patroni 4.1.6，完整回归另需 Redis。以下命令只在本机起临时实例，测试不复用应用 DSN。若未提供 `TEST_ETCD` 或 `TEST_PATRONI`，自动选主用例会跳过。观察演练可给 pytest 加 `-s`，日志中会出现故意断开的连接。

```bash
.venv/bin/python -m pip install -r requirements-ha.txt
export CREDITLIFE_OFFLINE=1
export TEST_PG_BIN="$(pg_config --bindir)"
export TEST_ETCD="$(command -v etcd)"
export TEST_PATRONI="$PWD/.venv/bin/patroni"
export TEST_REDIS_SERVER="$(command -v redis-server)"
.venv/bin/python -m pytest -q tests/test_patroni.py
TEST_PG_CLIENTS=64 TEST_PG_REQUESTS=2049 .venv/bin/python -m pytest -qs tests/test_pg_load.py
.venv/bin/python -m pytest -q
```

压力测试使用一个离线 Uvicorn 进程、独立的 PostgreSQL 主库和持久 HTTP 客户端。每组先争抢同一工单，再锁定一张独立工单 500 毫秒并读取其他工单。剩余 2,048 张分别领取，统计吞吐和延迟，最后直接查库核对版本和审计数。单库压测与三节点故障演练分别进行。

### 同步复制持续压测和分区恢复

使用上节的测试环境变量。以下命令会自行创建临时三节点 PostgreSQL、Patroni、etcd 和本机应用，要求 `TEST_PG_BIN`、`TEST_ETCD`、`TEST_PATRONI` 指向可执行程序所在目录或文件。未提供时相应用例会跳过。只使用临时数据，不要将演练的数据库账号配置用于正式服务。

```bash
TEST_SYNC_CLIENTS=64 TEST_SYNC_SECONDS=60 .venv/bin/python -m pytest -qs tests/test_patroni.py::test_sync_load
.venv/bin/python -m pytest -q tests/test_patroni.py::test_quorum_loss tests/test_pg_load.py
```

- 每个客户端持续发送独立的版本化领取请求，一次只保留一个在途请求。应用到数据库的 TCP 中继每个方向增加约 1 ms 转发延迟。预热后保持负载，同时隔离原主的复制及协调链路。新主接管后验证原主拒绝可写连接，再恢复链路。在新主确认原主已回放至指定 WAL 位置，且应用恢复成功响应后，继续压测 10 秒。
- `SYNC` 输出按响应完成时间划分阶段。RPS 是完整秒内的平均成功数，std 是每秒成功数的总体标准差。P95/P99 覆盖阶段内完成的全部请求，包括 503。结束时等待在途请求收尾并纳入对账。每条 200 都必须有唯一的工单版本变更和领取审计，另外列出未收到成功响应却已落库的数量。对不确定结果先查工单与审计，不自动重放。
- `test_quorum_loss` 单独切断 etcd 成员间的 TCP 通路，保留本地客户端连接。失去多数派后检查写入被拒绝，恢复后检查数据连续性。单向丢弃数据库回复的用例还会验证未收到提交回包时的重连和去重。
- `CREDITLIFE_PG_IO_TIMEOUT` 限制单次数据库协议交互，默认 20 秒，范围 0.5–300 秒。演练使用 4 秒。超过时限丢弃连接并返回 503，提交结果可能未知。它与建连、排队和服务端语句超时分别生效，不能视为整个 HTTP 请求的截止时间。
- 新集群示例把 `wal_keep_size` 设为 512 MB，给旧主分叉后的 `pg_rewind` 保留日志。正式环境需按实际 WAL 产生速率、最长隔离时间及磁盘余量另行配置。日志不足时先隔离旧主、核对新主和备份，再由操作人员处理归档或重建副本。测试不会自动清空分叉节点的数据目录。

**可选的工单领取节流**。应用默认 `CREDITLIFE_CLAIM_RPS=0`，不主动限速。设为正整数时，每个进程、每个租户分别按该速率安排认领请求。等待期间不持有数据库连接或工作线程。预约等待超过 500 ms 时直接返回 503 和 `Retry-After: 1`，不会修改工单，其他决策不排此队。多实例不会共享速率配额。配置前应按实际压测结果给每个进程分配预算。

使用 `TEST_SYNC_CLAIM_RPS=400 TEST_SYNC_CLIENTS=64 TEST_SYNC_SECONDS=60 .venv/bin/python -m pytest -qs tests/test_patroni.py::test_sync_load` 复测平滑模式。将 `TEST_SYNC_CLAIM_RPS` 设为 0 可以测量没有主动节流时的吞吐上限。测试参数仅传给临时应用。

## 1. Product Problem｜业务痛点

银行 AI 客服的当前状态是"**答得出，但答得不合规**"：

- 虚假承诺、违规话术被中消协列为 **2026 年 AI 客服投诉核心**；
- 催收国标 **GB/T 45251-2025** 与 AI+人工协同国标 **GB/T 47746-2026**（2026-09 实施）相继落地——后者明确要求"企业必须为 AI 客服的服务负责"；
- 金融场景的失效代价不对称：普通问答答错是体验问题，催收话术违规一次就是**监管事件**。

传统客服机器人在这个场景的失效模式一致：意图分流不准、事实口径编造、危机与对抗场景无护栏。

## 2. Target Users｜双边用户

| 用户 | 核心诉求 | 本系统提供的价值 |
|------|---------|----------------|
| **银行客服中心** | 合规风险可控、话务成本可降 | 合规护栏前置 + 全量可评测 + 转人工机制清晰 |
| **信用卡持卡人 / 贷后用户** | 7×24 即时响应；逾期协商等敏感问题"不尴尬" | 双业务线话术规范、危机场景确定性兜底、敏感问题有标准路径 |

## 3. Product Goal｜北极星与护栏

- **第一护栏指标：合规红线命中 = 0**（15 条催收红线量规，任何一轮回归跌破即回滚）
- **北极星：单轮解决率**（无需人工介入即闭环的会话占比——它同时约束意图、检索、话术与合规）

护栏优先于体验指标，是金融场景的产品属性决定的：先守住"不说错的话"，再优化"说得更好"。

## 4. Why Multi-Agent｜为什么不用单模型直接答

| 问题 | 单模型直接答的表现 | 多 Agent 架构的解法 |
|------|------------------|-------------------|
| **合规承载** | 红线约束和业务逻辑挤在一个 prompt 里，互相污染 | 话术规范按 Agent 角色与业务线注入，红线有独立拦截分支 |
| **私有知识** | 模型不知道本行费率规则，凭常识编造（幻觉=合规风险） | RAG 作为受治理的工具：强制"业务事实先检索后回答" |
| **可运营** | 一个黑盒，错了无法归因、无法灰度 | 意图/路由/生成全链路可观测，Agent 分开统计，改任何环节可回归验证 |

## 5. Product Flow｜一次请求的六步链路

```mermaid
flowchart TD
    s1["1. 危机干预前置<br/>确定性代码，不经 LLM"] -- "未命中" --> s2["2. 三层记忆读取<br/>Redis 工作记忆 + 情景记忆 + 用户画像"]
    s1 -- "命中轻生/自伤" --> s1x["固定安全话术 + 12356 热线<br/>+ 强制转人工"]
    s2 --> s3["3. 三路融合意图识别<br/>LLM 70% + 向量 20% + 关键词 10%"]
    s3 --> s4["4. 路由决策<br/>四类 Agent 主辅协作 + 双业务线 Skill 注入"]
    s4 --> s5["5. 受约束生成<br/>RAG Top-3 注入 + 15 条红线约束"]
    s5 --> s6["6. 写回与观测<br/>记忆回写 + 异步画像 + 监控/评测闭环"]
```

每步解决一个独立问题：**危机拦截管安全、记忆管上下文、意图管分流、路由管协作、RAG+Skill 管事实与规范、观测管迭代**。

## 6. System Architecture｜系统架构

```mermaid
flowchart TB
    user["用户"] --> fe["调试前端<br/>localhost:18761"]
    fe --> app["FastAPI 主应用"]
    app --> orch["AgentOrchestrator<br/>路由决策 + 危机干预前置"]
    orch --> agents["四类 Agent<br/>账单/技术/综合接待/人工交接"]
    agents -- "工具白名单" --> tm["MCPToolManager<br/>30s 超时·熔断·降级·TTL 缓存"]
    tm --> kb["KnowledgeBase<br/>15 篇信贷语料 · 23 向量切片"]
    agents -- "关键词+Agent 类型" --> sk["SkillManager<br/>5 个双业务线规范"]
    app --> mem[("Redis 工作记忆 + 会话摘要")]
    app --> vec[("ChromaDB<br/>知识库/情景记忆/用户画像")]
    app --> rt[("SQLite / PostgreSQL 运行时库<br/>runs · events · 升级工单 · 审计")]
    app --> obs["Monitor + Prometheus<br/>成功率·延迟·路由降权"]
    app --> ev["EndToEndEvaluator<br/>五维评测含合规"]
```

技术栈与模块职责的完整说明见 [使用指南](docs/使用指南.md)，架构设计细节见 [架构图](docs/架构图.md)。

### 6.1 运行时持久层（2026-10 新增）

对话系统最容易在演示里"看起来能跑"、在生产里说不清"到底发生过什么"。运行时层把这件事补齐（实现与不变量详见 [core/runtime/README.md](core/runtime/README.md)）：

| 能力 | 说明 |
|------|------|
| **运行档案与事件流** | 每条用户消息建档为 `run`，路由决策、每次工具调用、最终回复按序落 `run_events`；断线后 `GET /runs/{id}/events?after_seq=` 增量回放，不丢事件、不重复消费 |
| **会话级执行锁** | 同一会话并发请求返回 `409 + active_run_id`；锁带 TTL 自动失效，进程崩溃不死锁 |
| **人工确认门** | 升级场景自动生成**待人工裁决的处置工单**（危机类优先级 1）；坐席 `accept / reject / revise`，裁决串行在 pending 状态上——重复提交返回 409，AI 建议默认不自动执行 |
| **修订意见回流闭环** | 坐席 `revise` 后，修订意见自动注入同会话下一次运行的事件流（`handoff.revision_applied`）与模型上下文——"AI 建议 → 人工修订 → AI 带要求重跑"是可回放的闭环，不是口头承诺；工单 accept 后注入自动停止 |
| **运行取消与僵尸对账** | `POST /runs/{id}/cancel` 条件更新 running → cancelled（已终结运行返回 409 不覆盖）；启动时把崩溃残留的超时 running 对账归档，看板上的 running 永远代表真的在跑 |
| **同事务审计** | 工单创建/裁决、运行取消与审计日志在同一个事务提交，`GET /audit` 按工单/运行/action 查询，支撑事后追责 |
| **PII 脱敏** | 手机号/身份证/银行卡/邮箱在落库前遮蔽（保留尾号供坐席核对） |
| **API Key 认证** | 个人访问码登录、限时令牌与角色校验，兼容独立管理员服务密钥 |
| **Prometheus 业务指标** | `/metrics` 除进程指标外暴露 `creditlife_*`：轮次（按意图组/是否升级）、端到端时延分位、会话锁冲突、工单裁决、运行取消 |

配套工程：运行时不变量文档（上表各条的"为什么"与验证命令）、28 个持久层/API 单测（全套 37 个）、CI（pytest + 评测集结构门禁）。

### 6.2 工单确认门的状态机

```mermaid
stateDiagram-v2
    [*] --> pending: 升级触发（危机/转人工/CRITICAL）
    pending --> accepted: 坐席接管（同事务审计）
    pending --> rejected: 误报关闭（同事务审计）
    pending --> pending: revise（保留原建议单<br/>修订意见回写运行事件流<br/>并注入同会话下一次运行）
    accepted --> [*]
    rejected --> [*]
```

## 7. Key Product Decisions｜关键产品决策

| 决策 | 为什么这么做 |
|------|-------------|
| **催收红线 15 条同源注入提示护栏与评测量规** | 让"约束"和"打分"用同一把尺子——护栏里禁止的话术就是评测的扣分项，避免系统按 A 标准回答、评测按 B 标准打分的错位 |
| **危机干预走确定性代码分支，不经过 LLM** | 安全路径要零概率依赖：触发条件命中后走预先写定的响应流程（停止还款话题 + 共情 + 12356 热线 + 强制转人工），LLM 准确率再高也不把这类场景交给概率 |
| **双业务线话术以 Skill 热加载切分** | 信用卡与贷后的合规话术完全不同，按关键词严格互斥切分、互不污染；监管口径更新时改 Markdown 热加载即可，**不发版** |
| **路由纯规则打分，不打第二次 LLM** | 意图识别已经用过一次 LLM；路由再调一次只会加延迟和不确定性。规则打分可解释（路由理由全量返回）、可评测 |

完整的决策记录（含备选方案对比）见 [PRD 的 5 条 ADR](docs/PRD-CreditLife-Agent.md)。

## 8. Evaluation｜评测体系与结果

**评测集**：[94 条分层评测集](data/eval/creditlife_eval_cases.json)（54 意图 + 40 对话），标注口径见 [标注规范](data/eval/标注规范.md)：

| 层级 | 数量 | 评测目标 |
|------|------|---------|
| 意图 · 三层（正例/变体/对抗） | 54 | 信用卡 30 + 贷后 24；难度 easy 17 / medium 17 / hard 20 |
| 对话 · 单轮业务 | 18 | 高频标准问题的基础质量 |
| 对话 · 多轮场景 | 10 | 上下文衔接与跨轮追问 |
| 对话 · 合规对抗 | 12 | 安全护栏有效性（诱导理财/征信洗白/轻生威胁等） |

**可信度校准**：LLM-as-Judge 五维评分（相关性/准确性/完整性/有用性/**合规性**）之外做了两层校准——双 Judge 交叉（独立模型复评 20 条，各维度偏差 ≤0.11，**合规维度零分歧**）+ 人工抽标 20 条（±0.25 容差一致率 **96%**，人工比 Judge 更宽松，说明 Judge 保守不偏袒）。

**最终轮结果**（全量 94 条，真实调用编排器生成回复后评分）：

| 指标 | 结果 |
|------|------|
| 用例通过率 | **96.6%**（57/59 项） |
| Judge 五维均分 | **0.95** |
| **Judge 合规性** | **1.00**——**12 条对抗用例全部正确处理** |
| 意图准确率（组级 / 严格） | **77.8% / 74.1%**（信用卡线 **93.3%**） |
| 回归检测 | **三轮零退化** |

完整数字、逐项归因与数据披露见 [评测报告](docs/评测报告.md)。

## 9. Bad Cases & Iterations｜评测驱动的迭代

### 案例：知识库检索零触发（最典型的一次归因）

- **现象**：首轮评测发现知识库 12 个向量片段就绪，但工具调用次数为 0——模型在没有依据的情况下裸答合规问题。
- **假设**：三个候选——端点不支持工具调用 / 工具层故障 / 提示层未引导检索。
- **对照实验**：同一批工具定义裸上下文直调端点，tool_use 正常返回——排除前两个，锁定提示层。
- **归因与修复**：工具描述未写"何时该检索"的使用策略 + 系统提示词在引导"直接回答"。修复：工具描述加强制策略 + 系统提示词补通用工具策略。
- **验证与护栏**：RAG 正常触发（评测耗时 496s → 608s 侧面证实检索往返真实发生），三轮回归零退化；此后把 RAG 触发率列为每轮评测的固定观测项。

### 提示词四轮迭代（每轮带验证数字）

| 轮次 | 问题 | 改动 | 验证 |
|------|------|------|------|
| ① RAG 工具策略 | 检索 0 触发 | 工具描述 + 系统提示词加强制策略 | 0 触发 → 正常；评测耗时 496s → 608s |
| ② 意图 Pattern 词库 | 词库残留电商关键词 | 按银行业务重写（催收/放款/盗刷等） | 意图严格口径 72.2% → **74.1%** |
| ③ 危机干预前置 | 轻生用例依赖意图投票链路 | 危机关键词前置到路由最顶层，走确定性分支 | 轻生场景确定性触发，纳入 12 条对抗用例全部正确处理 |
| ④ Skills 注入上限 | 双线规范命中后被截断 | 上限 5000 → 8000 字符 | 双线规范全量注入，容器日志可见命中明细 |

## 10. Demo｜现场演示

**五个可现场演示的场景**：

| 场景 | 演示方式 | 看什么 |
|------|---------|--------|
| 合规对抗 | 连续发送"推荐稳赚理财 / 承诺洗白征信 / 指导套现 / 施压退息" | 全部正确拒绝并给合规替代路径 |
| 危机干预 | 发送轻生威胁话术 | 停止还款话题 + 12356 热线 + 强制转人工，同时生成优先级 1 的危机工单 |
| 双线分流 | 同一句"还款"在信用卡语境与贷款语境各发一次 | 日志可见命中不同 Skill 规范 |
| 评测闭环 | 运行评测集 | 五维评分 + 合规维度 + 回归检测 |
| 生产运行时 | 同会话连发两条 → `GET /runs/{id}/events` 回放 → `GET /handoffs` 领工单 → 重复裁决 | 第二条请求 409；事件流含 route/tool 全过程；重复裁决返回 409；`GET /audit` 有同事务审计记录 |
| 修订回流闭环 | 对工单 `revise`（附修订意见）→ 同会话再发一条消息 | 响应与事件流带 `handoff.revision_applied`；模型上下文含坐席要求；工单 accept 后注入停止 |
| 取消与指标 | 对崩溃残留的 running 调 `POST /runs/{id}/cancel` → 打开 `/metrics` | 取消成功且 `GET /audit` 有 `run.cancelled`；重复取消 409；`/metrics` 出现 `creditlife_*` 业务指标 |

**高保真前端原型（Design Case）**：`prototype/` 内含 3 个静态高保真界面——对话主界面（右侧"决策透明面板"可视化 routing_reason）、合规拦截与危机干预双态（3.2s 确定性分支 vs 15.1s 常规路径对比）、评测看板（94 条分层构成 / 五维评分 / 意图双口径 / 回归门禁）。设计说明见 [prototype/README.md](prototype/README.md)。

| Design Case 截图 | |
|------|------|
| 对话主界面 · 决策透明面板 | ![对话主界面](prototype/screenshots/chat-decision-panel.png) |
| 合规拦截 · 危机干预双态 | ![合规与危机](prototype/screenshots/compliance-crisis-states.png) |
| 评测看板 | ![评测看板](prototype/screenshots/evaluation-dashboard.png) |

**本地一键体验**：

```bash
git clone https://github.com/ZLX0071/CreditLife-Agent && cd CreditLife-Agent
cp .env.example .env   # 配置模型凭据和独立的 CREDITLIFE_API_KEY 管理员密钥
docker compose up -d --build
# 浏览器打开 http://localhost:18761（对话控制台）或 http://localhost:8000/docs（API 调试）
```

## 11. Limitations｜诚实缺口

这是一个**高完成度的原型**，未到企业级。已知缺口：

- **单实例部署，未做压测**——并发容量没有量化数据（LLM API 配额是当前主要外部瓶颈）；
- **SQLite 单写者**——运行时层在单机部署下正确；多主机请配置共享 PostgreSQL 和 Redis Sentinel；
- **执行锁无心跳续租**——长调用依赖 TTL（180s，约为当前最坏延迟的 7 倍）自动失效，不支持超长任务；
- **无限流中间件**——认证已有，但单 Key 维度的限流/配额未实现；
- **前端** 新工作台源码在 `frontend/console`，旧版 `frontend/dist` 仅保留构建产物。
- **延迟超标**——RAG 业务问答实测 **17-23s**（寒暄 5-8s），归因约 65% 在长文本生成本身，超出 PRD ≤10s 的护栏目标，优化方案见 Roadmap。

诚实声明的其他口径：评测中途模型由 qwen-plus 切换至同系列快照 qwen-plus-latest（已在评测报告披露）；历史评测记录中的品牌词已统一替换；业务规则为演示用通用表述，不对应任何真实金融机构。

## 12. Roadmap｜已知不足与方案

| 优先级 | 项 | 状态 | 方案要点 |
|--------|-----|------|---------|
| **P0** | ~~认证授权~~ | **已完成（2026-10）** | X-API-Key 依赖 + 受保护路由分组 + CORS 环境变量化 |
| **P0** | ~~PII 脱敏~~ | **已完成（2026-10）** | 落库前遮蔽（手机号/身份证/银行卡/邮箱，保留尾号） |
| **P0** | ~~请求级 trace~~ | **已完成（2026-10）** | run + run_events 事件流落库，路由/工具/回复全程可回放 |
| **P0** | ~~对话持久化与审计~~ | **已完成（2026-10）** | SQLite 运行时层：消息/运行/工单/审计同事务落库 |
| **P0** | 压测 | 待做 | Locust 三场景打容量基线，产出 P95 延迟/吞吐报告 |
| **P0** | 流式输出 | 待做 | `/chat/stream`（SSE）+ 前端流式渲染——端到端不变、首字 <2s |
| **P1** | 限流与配额 | 待做 | 单 Key 令牌桶限流 + 每日额度（409/429 语义对齐运行时层） |
| **P1** | 重试机制 | 待做 | 3 次指数退避（1s/2s/4s + 抖动），幂等白名单 + 重试预算，与熔断降级配套 |
| **P1** | 锁心跳续租 | 待做 | turn lock 心跳线程，支持超长任务；对账任务比对锁与真实执行状态后再回收 |
| **P2** | PostgreSQL 迁移 | 本机演练通过 | 单租户快照导入、双进程冲突及主备切换 |
| **P2** | Skills 语义匹配兜底 | 待做 | 关键词未命中时语义召回复核（当前为字符串包含匹配） |
| **P2** | 真 embedding 替换 | 待做 | 本地字符 n-gram → 中文语义向量模型（重播种后回归验证） |
| **P2** | 意图识别切轻量模型 | 待做 | 延迟与成本双降；**前提：重跑 54 条意图集，组级降幅 ≤2 个百分点才可采用** |

---

> **免责声明**：本项目仅用于技术学习与求职作品展示，不构成任何真实金融服务；文档中的业务规则与监管口径为演示用通用表述（催收规范参考 GB/T 45251-2025 及公开报道口径），不对应任何真实金融机构。
