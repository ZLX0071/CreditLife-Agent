# CreditLife-Agent 离线迭代审查

2026-12-26 · codex/modernize · 起点 ca6f2dc

**本地模拟验收通过。** 同会话按需求复核。两位子助手分别处理路由与护栏、RAG 与评测，主助手负责 API、工作台、集成测试与最终复核。未推送、未部署、未使用真实业务数据或付费模型。

## 启动与体验

在仓库根目录执行。已有本次虚拟环境时只需最后一行。

```bash
python3.11 -m venv .venv
.venv/bin/python -m pip install -r requirements-offline.txt
CREDITLIFE_OFFLINE=1 .venv/bin/python -m uvicorn api.main:app --host 127.0.0.1 --port 18761
```

打开 [工作台](http://127.0.0.1:18761/)，确认右上角显示离线模拟。若设置了 CREDITLIFE_API_KEY，在右上角输入密钥。推荐从账单分期开始，发送后展开路由依据和运行事件，再新建会话尝试人工服务。在人工工单查看脱敏对话、填写修订意见或接管。知识库支持检索、添加和上传，评测页可查每轮答复，运行状态展示技能、工具和告警。

仅限本机单进程和测试数据。重启清空模拟会话、工单和新增知识。仅模拟工单状态，未连接真人服务。修订意见随下一轮请求传递，摘录模式不会按意见重写答案。不要把示例资料或固定回复作为真实业务政策使用。

## 基线和改动

| 范围 | 起点与风险 | 本轮处理 |
| --- | --- | --- |
| 服务入口、会话与监控 | 原有 37 项测试通过，但完整启动依赖密钥、Redis 与 Chroma | 显式启用离线模式，复用 SQLite 内存运行记录、事件回放、审计和工单，禁用告警外发，保留默认在线模式。工具追踪应用已有密钥鉴权 |
| 意图、路由和护栏 | 模型不可用时弱相似度可能误导分流，危机文本含分隔符时易漏判 | 危机与明确人工请求优先，统一危机工单判断，补充拒答和人工核实规则，低置信度澄清。补测借款未到账、通讯录骚扰和拒绝转人工 |
| 检索和知识维护 | 依赖向量服务，上传容忍无效编码及畸形数据 | 保留在线向量路径，离线使用中文二字词与词频加权检索，按标题替换，回答附资料名。限制上传格式、大小和结构，验证更新后可立即检索 |
| 评测 | 通用默认集与业务数据不同，模型评分异常可能污染均值 | 离线默认读取信贷 94 例，禁写正式基线。模型裁判增加评分有效性和合规门槛，异常评分排除出均值 |
| 界面 | 原版只有压缩构建产物，快捷示例偏电商 | 新增 frontend/console 原生 HTML、CSS、JS，同源直接提供，无打包步骤。旧版资源保留在 /legacy，静态原型未动 |

## 实测记录

Python 3.11，使用 requirements-offline.txt。重现实测时，在仓库根目录先执行 `source .venv/bin/activate`。

| 命令 | 实测 |
| --- | --- |
| `python -m pytest -q` | 61 通过，包括 24 项新增。Starlette 引用 AnyIO 旧别名产生 1 条弃用警告。离线 API 测试阻断 socket 连接，覆盖无密钥启动、危机优先级、鉴权、空输入、非法裁决、文件异常、缓存更新与基线保护 |
| `python scripts/check_eval_dataset.py` | 54 条意图，40 组对话，其中 10 组多轮、12 组对抗，结构通过 |
| `python -m scripts.eval_offline` | 23 个知识片段，意图 54/54，Macro-F1 1.000，58/58 轮通过工具执行、非空、隐私和必要转接规则 |
| `node --check frontend/console/app.js`、`python -m compileall -q agents api core evaluation mcp memory monitor scripts tests`、`pip check` | 语法、编译和已安装依赖检查通过 |
| `node scripts/console_smoke.cjs` | Chrome 390×900、1440×900 均通过。检查空白输入、快捷填入、回车发送、事件回放、重置、转人工、脱敏历史、修订及接管、检索、添加含 HTML 的纯文本、评测和运行状态。无页面异常或横向溢出 |
| `docker compose --env-file .env.example config --no-env-resolution -q` | Compose 静态配置通过，未解析服务端 .env |

浏览器脚本需要 Chrome 和 Playwright，本机使用 `NODE_PATH=$HOME/.local/share/codex-kit/node_modules node scripts/console_smoke.cjs`。仅在刚启动的专用离线实例运行，会写入临时文档和测试工单。实测后已重启并确认健康检查为离线模式，恢复 23 个知识片段。

## 验收边界

- 这组意图用例参与了规则开发。首轮 52/54，修复借款到账和催收骚扰的匹配后为 54/54。需要独立留出集才能评估泛化。评测接口将意图合为一个结果，加上 58 个对话轮次，共 59 项，不能将其当作 94 个独立评分。
- 离线只取本地资料片段。规则通过不保证语义正确、处置合规或跨轮理解。人工仍需审阅对抗题预期行为。真实 LLM、模型裁判、并行回复合成、Redis、ChromaDB、外部告警、旧版完整交互及线上性能均未实测。
- Docker 守护进程不可用，未构建完整镜像。未运行远程 CI。生产使用前还应复核密钥、跨域白名单、用户级会话隔离和业务知识审批。

## 轻量模型联调

使用 requirements-offline.txt 安装依赖。设置 CREDITLIFE_LOCAL=1、CREDITLIFE_OFFLINE=0、ANTHROPIC_MODEL=deepseek-v4.1-flash，并从环境注入支持 Anthropic Messages 的 ANTHROPIC_BASE_URL 与 ANTHROPIC_API_KEY。另设独立随机的 CREDITLIFE_API_KEY 保护本机接口，在工作台设置中只输入本地访问令牌。启动命令为 `.venv/bin/python -m uvicorn api.main:app --host 127.0.0.1 --port 18762`。

联调时不连接 Redis、Chroma，使用内存会话、示例知识库。重启即清空。问题、对话上下文及检索结果可能发往网关，请只用虚构内容。在线评测另计调用量。完全断网测试仍设 CREDITLIFE_OFFLINE=1。新增模式的鉴权、健康检查和知识检索已在模拟环境复核，合计 62 项测试通过。

## 第二轮 · 长对话与人工工单

本轮从 a691e65 开始，单助手本机复核，全部使用模拟数据。保留既有网关、同源及 Host 检查。本轮验收使用独立端口 18769。

- 复现用户 B 复用 A 的会话号可收到 A 的修订意见。现在读取历史和修订之前检查会话归属，异主请求返回 403，不追加消息。旧库按运行记录确定归属，混合用户记录拒绝续聊。新建工作台会话时同时更换模拟用户。
- 长对话支持返回最新消息、从每条转接回复打开准确工单。按编号、摘要或修订内容检索，支持状态筛选和分页。摘要使用本会话最近八次运行中至多三类业务主题，未将客户原文放入摘要。展开后每次读取 20 条脱敏消息，标记对应轮次。空白修订返回 422，已处理工单只读。
- 基线 65 项，最终 70 项测试通过。Python 编译、JS 语法、差异检查通过。94 条数据结构校验通过，离线意图 54/54，基础规则 58/58 轮。仍有一条 Starlette / AnyIO 弃用警告。
- Chrome 390×900 与 1440×900 实测 12 轮对话，24 条消息跨页回看、模拟手机号脱敏、返回最新、工单直达、筛选重置、关闭误报、空修订、有效修订、接管及新会话隔离均通过。另用 12 张待处理工单验证首屏 10 张、直接检索第 12 张、加载更多后顺序正确且无重复。
- 复测时使用空白离线进程。运行浏览器测试会添加模拟工单和知识文档，结束后重启可清空。

```bash
CREDITLIFE_OFFLINE=1 .venv/bin/python -m uvicorn api.main:app --host 127.0.0.1 --port 18769 --no-access-log
# 另开终端
CONSOLE_PORT=18769 NODE_PATH=$HOME/.local/share/codex-kit/node_modules node scripts/console_smoke.cjs
.venv/bin/python -m pytest -q
.venv/bin/python -m scripts.eval_offline
```

**边界** 归属校验使用请求声明的 user_id，不能代替可信登录身份。共享坐席仍能查看工作队列与脱敏历史。未验证生产租户权限、真实模型、外部存储、真实转接或多坐席并发翻页。未部署或推送。

## 第三轮 · 个人身份、会话边界与多坐席协作

基于 2fc0ebf，单助手同会话自查。本机离线范围通过。此节替代上两轮关于匿名访问、身份来源、启动和浏览器测试的说明。

### 体验路径

在仓库根目录运行 `.venv/bin/python -m scripts.local_demo`，浏览器打开 http://127.0.0.1:18761/ 。个人访问码仅在本次终端显示，请勿转发。分别登录客户、两个坐席和管理员，使用虚构问题转人工。临时启动器忽略 .env 和管理员服务密钥，使用独立临时身份文件、回环地址和内存数据库。退出进程后清空。常规配置与接口兼容变化见 README。

### 验收结果

| 检查 | 本次证据 |
| --- | --- |
| 身份和会话 | 登录失败、过期和撤销令牌均返回 401。客户伪造身份、跨用户续聊及读取、越权读取工单或审计返回 403。客户看不到内部修订字段。未交接对话不能由其他坐席读取。替身存储验证同一身份下不同对话的记忆读写和画像更新隔离 |
| 并发与异常 | 两条独立 SQLite 连接并发领取、修订和接管，每组仅一个写入生效。校验五分钟租期、释放、模拟到期、身份不可伪造及旧表迁移后重开。缺少版本返回 428，过期、占用、重复处理返回 409，附最新状态 |
| 工作台 | Chrome 390×900、1440×900 分别运行管理员回归和客户、双坐席独立浏览器上下文。实际验证错误访问码、领取、更新提醒、草稿保留、释放、修订冲突、接管后拒绝旧写入、退出清屏。保留 12 轮对话、历史翻页、知识库、评测和监控回归 |
| 自动化 | 78 项测试通过，Starlette / AnyIO 仍有一条弃用警告。94 个样例结构通过，意图 54/54，58/58 轮离线规则通过。Python 编译、Node 语法和 git diff --check 通过 |

复测命令如下。浏览器脚本自行启动专用服务和随机测试身份，结束时自动清理。CONSOLE_PORT 指定的是空闲端口。

```bash
.venv/bin/python -m pytest -q
.venv/bin/python scripts/check_eval_dataset.py
.venv/bin/python -m scripts.eval_offline
CONSOLE_PORT=18779 NODE_PATH=$HOME/.local/share/codex-kit/node_modules node scripts/console_smoke.cjs
```

### 剩余边界

仅验证单进程个人访问码与本机 SQLite。坐席共享已转人工队列，领取限制写入，其他坐席仍能查看脱敏历史。未验证组织 SSO、多租户、分布式会话、真实 Redis / ChromaDB 或模型服务。未改造旧版静态工作台。未推送、未部署，验收服务已关闭。

## 第四轮 · 租户边界、共享会话和坐席审计

基于 df2740a 在本机同会话复核。**本机多进程验收通过。** 本节与 README 的启动说明取代前文关于单进程限制、账号数量和坐席权限的描述。服务已停止，仅本地提交。

### 实测及修复

- 两个租户复用同名账号 alex 和同一个会话号，分别写入不同测试消息。通过请求头、请求体指定另一租户均不能切换身份。会话、工单、运行、工具追踪、知识文档和审计查询分别验证。跨租户查工单返回 404。查询方审计库仅记录其本地失败请求，不包含目标租户的业务事件。多租户时禁止读取进程级聚合指标。
- 实际编译并启动 Redis 7.4.7，使用多个独立 Uvicorn 进程和按租户分库的本地 SQLite。进程 A 签发令牌后 B 可用，同时领取同一工单得到一次 200、一次 409。强制终止 A、停止 B 并重新启动服务后，原会话、工单版本、领取人、脱敏修订、审计和知识文档可恢复。
- 在另一进程退出，原令牌返回 401。用 1 秒有效期实测自然过期，修改权限后两端旧令牌均失效。停止 Redis 后登录和令牌校验返回 503；空库重启后旧令牌返回 401，重新登录可读原业务数据。未测试 Redis 自身持久化恢复。
- 旧数据库自动增加操作人列与索引。工单裁决、修订事件与成功审计同一事务写入。身份可确认的权限拒绝、冲突、查看历史、队列读取和登录退出分别留痕。未认证请求不归入任意租户。普通访问审计不保存请求体、访问码或令牌。处理意见按现有规则脱敏。管理员可按操作人和事件类型筛选。
- 只读坐席无权提交工单操作或查看脱敏全文，五类写入逐项实测 403 且工单版本不变。跨连接模拟启动对账，活跃租约跳过，过期锁不能续租，失效运行可被回收。
- Chrome 390×900、1440×900 通过原有长对话、双坐席、知识与评测回归，新增租户标签、另一租户空队列、只读坐席隐藏操作、管理员审计筛选及空结果检查。临时启动器单独验证未登录访问工单、审计均为 401。

### 复现

本机测试使用虚拟环境内的 Redis 可执行程序，不在 Git 中提交。其他机器用已安装的 Redis 6.2+ 可执行程序替换该路径。未提供可执行程序且 PATH 不可用时，分布式集成用例会跳过。

```bash
TEST_REDIS_SERVER="$PWD/.venv/qa/redis-7.4.7/src/redis-server" .venv/bin/python -m pytest -q
NODE_PATH=$HOME/.local/share/codex-kit/node_modules node scripts/console_smoke.cjs
.venv/bin/python scripts/check_eval_dataset.py
.venv/bin/python -m scripts.eval_offline
```

82 项通过，无跳过。仍有 Starlette / AnyIO 弃用警告一条。94 例结构通过，意图 54/54，58/58 轮基础规则通过。Python 编译、Node 语法、Git 差异检查通过。未运行远程 CI。

### 未验证范围

共享的是 Redis 登录会话。业务存储仍为同机 SQLite，多主机共享业务数据库、跨机文件同步、Redis 集群与故障转移、真实模型和在线向量服务均未验收。工具追踪和监控统计按租户在各进程内维护。审计未接外部防篡改归档。临时演示使用内存会话，需按 README 配置 Redis 与持久化目录才能复现跨进程与重启行为。

## 2026-12-26 多实例一致性与故障恢复

起点 `c007eaf`。本轮全部使用回环地址、随机测试身份、临时数据目录和离线模型。测试进程已退出。启动、迁移与配置见 README 的「多实例共享存储与故障恢复」。快速体验可运行 `.venv/bin/python -m scripts.local_demo`，该入口固定使用隔离的内存环境。

### 实测结果

| 场景 | 证据 |
| --- | --- |
| 迁移 | 复现 2fc0ebf 旧字段，拒绝运行中快照。强制 run_events 约束失败，先写入的消息整体回滚。成功后重复导入无新增，源文件字节未变，下一条消息 ID 正确递增。裸账号和仿冒 principal 格式的旧用户都不能被同名新账号认领。其他租户、已有业务目标均拒绝写入 |
| 服务读取 | 通过 scripts.migrate_postgres 导入当前版 north 会话、事件及知识，两个独立数据目录的 Uvicorn 进程共享 PostgreSQL。原客户读到历史，同名 south 客户返回 403，跨租户工单返回 404。独立连接并发绑定和申请会话锁各仅一方成功，旧令牌不能解锁 |
| 事务与冲突 | 工单写入后注入异常，助手回复和工单回滚，保留用户消息及失败状态。两个坐席竞争相同版本，得到 200 和 409。切换和重启后版本为 1，领取与冲突审计各一条 |
| Redis 7.4.7 | 一主两副本、三个 Sentinel。确认复制后强制终止主节点，三个 Sentinel 选主一致。原登录会话可读、新登录成功，完整模式 MemoryManager 连接真实 Redis，在新主读到原消息并追加第二条。模拟已注销的旧键重新出现，令牌返回 401。另测提交后工作记忆写失败不改变已完成运行 |
| PostgreSQL 16.2 | pg_basebackup 建立流复制，写入后核对 WAL 回放位置，停止旧主并用 pg_ctl 提升备库。两进程原连接首次读取返回 503，后续读取恢复。重启应用后历史、审计、工单、离线知识和注销状态保留，可继续发送消息 |
| 回归 | Python 87 通过，零跳过，Starlette 有一条 AnyIO 弃用警告。评测集 94 条结构通过，意图 54/54，对话 58/58 轮规则通过。Node 语法通过，390 和 1440 宽度下管理员、客户和双坐席交互均通过。git check-ignore 验证环境文件、测试账号及数据文件被忽略，保留 .env.example |

### 复测命令

```bash
export CREDITLIFE_OFFLINE=1
TEST_PG_BIN="$PWD/.venv/lib/python3.11/site-packages/pgserver/pginstall/bin" \
TEST_REDIS_SERVER="$PWD/.venv/qa/redis-7.4.7/src/redis-server" .venv/bin/python -m pytest -q
.venv/bin/python scripts/check_eval_dataset.py
.venv/bin/python -m scripts.eval_offline
node --check frontend/console/app.js
NODE_PATH="$HOME/.local/share/codex-kit/node_modules" CONSOLE_PORT=18779 node scripts/console_smoke.cjs
```

### 验收边界

真实数据库和多进程运行在同一台机器。PostgreSQL 提升由测试脚本显式执行，应用只负责重新选择可写节点。未验证物理跨机、网络分区、双主隔离、异步复制未追平时的数据损失、TLS/ACL、持续负载、在线模型、真实 ChromaDB 或远端 CI。Redis 工作记忆测试替代了向量依赖。浏览器测试使用隔离演示服务。同步 PostgreSQL 调用可能阻塞当前工作进程，需要按实际网络延迟和并发量压测。切换中断的业务写入不自动重放，须核对状态后再决定是否重试。
