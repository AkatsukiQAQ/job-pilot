# AcruX JobPilot 分步路线图

| 项目 | 内容 |
|---|---|
| 状态 | v0.4（2026-09-18 按决策 D26 重排；2026-09-21 第 1 步验收通过） |
| 前置 | [REQUIREMENTS.md](REQUIREMENTS.md) · [ARCHITECTURE.md](ARCHITECTURE.md) · [design/v1/](design/v1/) |

原则：**先有每天能打开、能手动记录的看板，再让数据自动流入，最后加对话**。每一步独立可用；每一步一个 git 分支（`step1-board`、`step2a-gmail` …），用户验收后合回 `main`。托管部署（Docker、云、登录自启）全部放在最后一步（D27），此前只在本机 `jobpilot serve` 运行。不做语音（D31）。

---

## 0. 总览

| 步 | 名称 | 交付物 | 状态 |
|---|---|---|---|
| 0 | 骨架 | `src/` 布局、配置、密钥、迁移器、区域包协议、CI 基线 | 完成（2026-09-17） |
| 0.5 | 追踪域与 Google 连接器 | 迁移 0001 全部表、枚举、仓储、FTS；`ReadOnlyHttp`、多账号 `auth google`、Gmail API 层 | 完成（原 Phase 1 S1 / S2，`9ab39b3`、`1e95673`） |
| 1 | 基础网页看板 | FastAPI 看板 API + 手动录入 + React 四页（看板 / Pipeline / 申请详情 / 周期设置） | 完成（2026-09-21 验收通过；`step1-board` + `feat/ui-reconstruction`） |
| 2a | Gmail 接入 | 规则与短语、同步与分类管线、`sync / senders / watch`、信息源页、待复核页 | |
| 2b | LinkedIn 导出导入 | `import linkedin <zip>`、Easy Apply 合并 | |
| 2c | Calendar 面试 | gcal 只读同步与匹配（已随 2a 做掉，见下）、面试页、看板「后续面试」 | 接入部分完成（2026-10-19，`step2b-calendar`） |
| 3a | 只读对话 | MCP 只读工具 + 应用内对话页只读问答 | |
| 3b | 提议 / 确认 | `pending_actions`、确认卡片、语言操作、待复核裁决 | |
| 4 | 岗位搜索 v1 | 只读岗位源、目击与核验、去重、排序、研究请求、评估粘贴岗位、比较 | |
| 5 | 记忆 v1 | `profile_facts`、记忆收件箱、引导问卷、历史聊天导入 | |
| 6 | 学习循环与加固 | 结果学习、语义检索、可选加密、清理、备份 | |
| 7 | 发布与部署 | 引导向导、Docker、托管指南、i18n 文档、脱敏、许可、登录自启 | |

---

## 第 0 步 · 骨架（完成）

`pyproject.toml`（uv_build、控制台入口）、`settings.py`（`JOBPILOT_` 前缀，无个人默认值）、`secrets.py`（槽位白名单 + keyring / DPAPI / Fernet / env）、`store/db.py` + `0001_init.sql`、`regions/`（协议、注册表、`global_en` 与 `japan`）、`cli.py`（`campaign add / list`、`init`、`doctor`）、pre-commit（ruff、pyright、`check_pii`、守卫测试）。

## 第 0.5 步 · 追踪域与 Google 只读连接器（完成）

- 迁移 0001：`campaign / audit_log / company / company_alias / application（12 态、effective_status 生成列）/ application_event / email_account / email_message + FTS5 双表 / email_classification / classification_rule / rule_stat / pii_aliases / llm_call_log / source_state`。领域枚举与推导表在 `domain.py`；仓储在 `store/repo.py`；搜索在 `store/search.py`。
- `connectors/gmail/`：`ReadOnlyHttp`（仅 GET、白名单主机、令牌刷新为唯一 POST）、`auth.py`（loopback + PKCE、精确范围断言、`login_hint`、多账号 token）、`parse.py`、`sync.py`（配额预算、`history.list` 游标）。`jobpilot auth google / list / forget`。
- 用户侧：Google Cloud 项目、Gmail + Calendar API、External / Testing、测试用户、Desktop OAuth 客户端已就位（2026-09-18）。

---

## 第 1 步 · 基础网页看板（完成，2026-09-21 验收通过）

**目标**：在浏览器里建周期、手动添加申请、记事件、改状态，看板与 Pipeline 随之变化；界面按 MITA Finance 设计语言，三语，暗色可切。数据全部手动录入，不接任何外部源。

范围：
- 后端：`services/status.py`（事件 → 自动状态推导、`is_ghosted`）、`services/manual.py`（添加申请（可带初始状态）/ 编辑申请 / 记事件 / 删事件 / 改用户状态 / 删申请 / 删周期，直接写库 + 审计，D29、D33）、`CampaignRepo.set_active`、`web/`（FastAPI 工厂、13 个 JSON 接口、错误码化的 `detail`、托管 `frontend/dist`）、`jobpilot serve`。
- 前端 `frontend/`：React 19 + Vite 7 + Tailwind v4 + TanStack Query + React Router + lucide-react；`tokens.css` 拷自 `docs/design/v1/`；应用外壳（完整导航树，未做项标 Soon；顶栏周期切换下拉 / 语言分段控件 / 主题）；页面 01 看板（KPI、今日与本周分组待办、手绘风状态分布）、02 Pipeline（表格视图、整行可点、状态组 / track / 关键词筛选记在 URL、添加申请可选初始状态并可连续录入）、03 申请详情（编辑基本信息与截止 / 下一步 / 门户链接、改状态确认卡、事件卡片可编辑 / 删除、低置信待复核标记、备注保存为事件、删除申请）、01 看板（整行可点、已过期组、下一步一键完成、按时段问候）、12 信息源空态 · 设置（周期管理，删除周期需两步确认）；成功 toast；字体自托管（D34）；本地 API Host 校验（D35）；i18n 跟随浏览器回退 en（D28）。
- 文档：本文件、REQUIREMENTS D26 到 D31、`docs/design/` 说明、CLAUDE.md 前端约定。

不做：⌘K 搜索、AI 提醒卡、信息源健康条、Pipeline 看板视图、手机版、面试页、任何自动数据源、`pending_actions`、CLI 录入命令。

退出标准：
- `uv run jobpilot serve` 后打开 `http://127.0.0.1:8765`：新建周期 → 添加申请 → 记一条「面试」事件 → 状态自动变为面试中 → 手动改为落选 → 看板计数与 Pipeline 分组随之变化；`audit_log` 有前后值。
- 语言三选一切换并记住；暗色切换正常。
- `pytest / ruff / pyright / check_pii` 全绿；`npm run build && npm run lint` 通过。
- 由用户验收。Claude Design 四页 HTML、组件规范、三语字典已于 2026-09-18 到齐（`docs/design/v1/dashboard-v1/`）；2026-09-20 对照校正完毕（分支 `feat/ui-reconstruction`），面试卡 / 门户卡 / 邮件引用 / ⌘K 搜索等依赖后续数据源的设计元素留给 2a / 2c。
- UAT 复查（2026-09-20，6 个视角、28 项确认）全部修复：编辑 / 删除申请、删事件、删周期、初始状态、toast，以及事件时间按显示时区解析、看板 KPI 口径、错误反馈与重试、错误文案三语化、a11y 细节。
- 第二轮 UAT（2026-09-20 用户反馈 + Fable 7 视角深查，去重后 45 项）全部修复：事件可编辑、整行 / 整卡可点、删周期两步确认可被绕过、看板窗口与 closed 排除、最近事件口径、公司改名 no-op、applied_at 口径、时区跟随选中周期、Safari 下周期菜单、字体自托管、Host 校验等。

---

## 第 2 步 · 信息获取

### 2a · Gmail 接入

**目标**：过去 180 天在 Gmail 留下痕迹的每一个选考流程自动出现在看板上；新邮件 2 分钟内更新；外部写操作在结构上不可能。

范围：
- 区域包数据：`regions/japan/data/` 与 `regions/global_en/data/` 的 senders / urls / phrases / company_suffixes / stages（平台级模式，每条 `verified` + 来源 URL；公司租户写本地 `user_senders.yaml`）。
- `classify/rules.py`、`classify/phrases.py`：发件人 / URL 匹配、短语打分、放行门。
- `services/resolve.py`（别名 → 归一化 → 模糊匹配，thread 粘连）、`services/pipeline.py`（每封一事务：分类 → 公司解析 → 申请 / 事件 upsert → 状态重算 → 待复核门 → 分类落库）、`services/gmail_sync.py`（回填 + `history.list` 增量 + 404 重拉 + 退避）。
- `classify/pii.py`、`truncate.py`、`schemas.py`、`llm.py`（pydantic-ai 分类器）：**默认关闭**，`JOBPILOT_CLASSIFIER_MODEL` 为空时只走规则 + 待复核；用户回答 REQUIREMENTS 9.2 第 3 问后再开。
- 14 天 → `followup_needed`；30 天 → ghosted；现雇主域名例外；D23 自动新建申请的条件。
- CLI：`sync --backfill-days`、`senders`、`watch`、`company employer`；网页：信息源页（账号列表、健康状态、最近同步）、待复核页（接受 / 改归 / 忽略）、看板的信息源健康条与「最近变化」接自动事件、Pipeline 来源徽标 Gmail。
- 用户侧：Auth Platform 点击 Publish app（In production，不提交验证），重新授权，8 天后确认令牌仍有效。

退出标准：看板列出过去 6 个月每一个流程，随机 30 条 ≥ 27 条正确；`watch` 运行时新邮件 2 分钟内成为事件；只读守卫通过；若开了 LLM，180 天回填费用有记录且约 15 美元以内。

### 2b · LinkedIn 导出导入

迁移 0002：`source_import` + `li_*`。`jobpilot import linkedin <zip>`（表头驱动、自然键幂等、原 ZIP 归档、Easy Apply 合并为 `application(channel='linkedin_easy_apply')`）；信息源页「导入 ZIP」入口与摘要。退出：同一 ZIP 导入两次零新增；每条 Easy Apply 申请在 `application` 中并链接到 Gmail 事件。

### 2c · Calendar 面试

**提前到 2a 之后做了接入部分**（用户 2026-10-19 要求「gmail 和 google calendar 拆开，日历也能单独同步、补面试时间」），分支 `step2b-calendar`：迁移 0003 建的是 `calendar_account` + `calendar_event`（不是 `interview_event`——面试时间直接进 `application_event`，时间线只有一条，决策 D47）；`connectors/gcal/sync.py`（syncToken 增量，410 退回时间窗，主机钉死 `calendar.googleapis.com`）；日历独立授权、独立开关，信息源页两张卡片，未匹配日程手动指派。

**本步剩下的**：Calendly 与日历邀请邮件产出事件；面试页（月份概览 + Agenda，确认 vs 待排期，无链接显示待确认）；看板「后续面试」区接真实数据。退出：过去 90 天每个面试邀请链接到正确申请；`meeting_url` 缺失时 UI 显示待确认。

### 2d · 分诊评测台

**提前到第 6 步之前做**（用户 2026-10-20：「感觉精度很差」；实测 510 条 LLM 判定进待复核的是 0 条，`llm_call_log` 零行，没有任何可测口径），分支 `step2d-eval`，决策 D48：`src/jobpilot/evals/` 六个命令 `sample / prelabel / label / split / run / score`，抽样分 `random` / `stratified` / `probe` 三段，标签由强模型预标后用户逐条确认，判对分三层（严格类别、行为分组、动作召回与误报），另报队列经济学与置信度校准。数据只落 `JOBPILOT_DATA_DIR/eval/`，重放走只读连接，`test` 段冻结。

退出：`eval run` 对 `rules` 与配置中的 LLM 后端各跑一遍，`eval score --vs` 给出两者的对比表——这张表是此后每次改提示词、换模型、调阈值的基线；评测集不参与训练。

---

## 第 3 步 · 对话

### 3a · 只读问答

- `tools/readonly.py`（`list_pipeline / get_application / search_emails / get_sync_status`，返回值经 `pii_aliases` 脱敏）；`mcp_server.py`（`MCPServer('jobpilot')`，`ToolAnnotations` 只读提示）；注册到 Claude Desktop / Claude Code / Codex（`docs/guides/mcp-hosts.md`）。
- 应用内对话页（设计 B 第 08 页）：pydantic-ai `Agent` 复用同一工具注册表，Claude / GPT 切换，流式，动作卡；只读，不产生提议。
- 退出：在宿主与应用内各问一次「我在面试哪些公司，本周截止什么」，回答引用 `[app:id]`，查不到时说无记录；MCP 返回值不含原始邮箱 / 电话 / 人名。

### 3b · 提议 / 确认与语言操作

- 迁移 0004：`pending_actions`、`egress_log`。`actions.py` 与 `propose_* / confirm_action` 工具；确认卡片；`jobpilot review` 与网页待复核裁决回写 `user_confirmed` 与 `rule_stat`；`jobpilot today`；`egress-report`。
- 退出：说「把 Acme SWE 标为落选」产生提议摘要，确认前无变化，确认后 `audit_log` 有前后值；`egress-report` 零非 GET（令牌刷新与 LLM 端点除外）。

---

## 第 4 步 · 岗位搜索 v1

迁移 0005：`watch_target / job_posting / job_canonical / job_sighting / job_judgement / job_note / job_interactions / research_request / job_features / job_scores / preference_weights / fit_signals / search_runs`；`application.canonical_id`。`connectors/boards/`（`GetOnlyTransport`：限速、ETag、robots；Greenhouse / Lever / Ashby / SmartRecruiters / Workable / Recruitee / Teamtailor / Rippling + ATS 自动识别）；网页搜索工具作为只读发现源；核验（连续 3 次未见 → 待核实）；`search/dedupe.py`、`search/scoring.py`（硬过滤 → 陈述权重 → LLM 重排前 20）；`search/research.py`（研究请求模板 → 提示词 → 粘贴回填）；`evaluate_posting`；岗位工作台、侧板、并排比较、研究请求页；招聘状态四分与核验日期。可选 Adzuna / JSearch 默认关闭。不做登录站抓取、Workday `cxs`（待裁定）。

退出：`jobpilot jobs` 列出排序结果并解释过滤；驳回 5 条后不再出现；关闭岗位 3 个轮询内标记待核实；一次研究请求 10 分钟内回填；24 小时内所有岗位源请求为 GET / HEAD；粘贴 JD 30 秒内得到判断并可一键记录申请。

## 第 5 步 · 记忆 v1

用户档案设计讨论（D17）先定稿。迁移 0006：`profile_facts / company_intel / profile_snapshot / extraction_runs / memory_fts` 与**经历库**三张表（机构 → 经历 → 成果，D32，机构表独立于 `company`）；`memory/{facts,render}.py`；取代逻辑与过期默认值；MCP 工具 `get_profile / search_memory / propose_memory_fact`；引导问卷（按 `campaign.kind`）、LinkedIn Job Seeker Preferences、ChatGPT / Claude 对话导出（`jobpilot import chat`）→ 同一抽取管线 → 记忆收件箱页（经历类候选事实确认后写入经历库）；每轮对话后 `MemoryExtraction` 提议（D15 例外可自动生效）；会话摘要。网页：记忆收件箱页、经历库页（按机构分组编辑）、「导出经历库」按钮（Markdown 下载，供贴给外部 AI 写简历）。

退出：说「希望年収は 600 万以上、東京勤務、リモート可が理想」产生三条候选事实；确认后 `get_profile()` 返回；再说不同年薪后旧事实被取代且 `valid_to` 有值。聊天里说「我在 Acme 实习时做过 X」→ 收件箱候选 → 确认后出现在经历库对应机构下 → 导出的 Markdown 含这一条。

后续（第 5 步之后单独排期）：按目标岗位生成特化简历（挑选并改写相关经历，多版本）。

## 第 6 步 · 学习循环与加固

`search/learn.py` 夜间任务（`w_learned`、半衰期、冷启动守卫）；sqlite-vec + 本地多语言 embedding（先做 50 条真实查询小评测）；情节摘要滚动汇总；可选 SQLCipher；正文清理与非求职邮件 30 天清理；`jobpilot backup / restore`；Windows toast 提醒；手机 390 px 适配（看板、面试）与 Tailscale 访问文档。

退出：4 周后 precision@10 优于纯陈述权重；驳回 10 条纯现场岗位后排名可见下降；若启用加密，FTS5 与 sqlite-vec 在加密连接上工作。

## 第 7 步 · 发布与部署

`jobpilot init` 引导向导（数据目录、区域包、周期、Google Cloud 分步说明、OAuth 客户端导入、LLM key、现雇主域名）；Dockerfile 多架构、compose、托管指南（GCP 或其他云、Tailscale / VPS）、登录自启（schtasks ONLOGON / systemd）、日志轮转；文档英文版与 UI 文案复核；`docs/research` 脱敏；匿名化夹具与示例数据集；许可、贡献指南、安全披露；去除任何针对首个用户的默认值。

退出：一位没参与开发的人按 README 在另一台机器上完成安装、授权、回填并看到看板；`check_pii.py` 全量零命中。

---

## 与当前日期的关系

今天 2026-09-18 处于 2027 卒秋採用窗口；内定式 2026-10-01。第 1 步完成后即可手动记录进行中的流程；第 2a 步完成时看板应已覆盖秋採用期间收到的所有邮件；若周期开启了留学生标记，在留资格变更窗口（2026-12-01 至 2027-01-31）会作为日本包的周期里程碑在第 2c 步出现于日程视图。
