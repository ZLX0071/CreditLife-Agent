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
