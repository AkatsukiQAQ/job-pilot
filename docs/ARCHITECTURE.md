# AcruX JobPilot 架构与技术选型

| 项目 | 内容 |
|---|---|
| 状态 | v0.4（2026-09-18） |
| 前置 | [REQUIREMENTS.md](REQUIREMENTS.md) 需求与硬约束 |
| 后续 | [ROADMAP.md](ROADMAP.md) 分步落地 |

> **阶段编号说明**：本文写于原 Phase 0 到 7 的排期下。2026-09-18 决策 D26 把顺序重排为「步 1 网页看板 → 2a Gmail → 2b LinkedIn 导出 → 2c Calendar → 3a 只读对话 → 3b 提议确认 → 4 岗位搜索 → 5 记忆 → 6 加固 → 7 发布与部署」。下文出现的「Phase N」按此对照：Phase 1 ≈ 2a，Phase 2 ≈ 2b + 3b（Web 看板已提前到步 1），Phase 3 ≈ 2c + 5，Phase 4 = 4，Phase 5 ≈ 3a（语音部分已取消，D31），Phase 6 = 6，Phase 7 = 7。迁移编号与表的归属不变。

本文描述推荐的系统架构。它综合了三个独立架构提案（MVP 优先 / 数据模型优先 / 集成风险优先）与三位评审的意见：以 MVP 优先的分期为骨架，吸收数据模型优先提案的数据纪律（优先级矩阵、公司别名、规则统计、画像快照、岗位目击台账），以及风险优先提案的运维安全（信息源状态、出站日志、令牌浸泡测试、密钥槽位白名单）。所有库版本与模型 ID 在实现时以官方页面为准。

---

## 1. 架构原则

1. **一个数据库，多个视图**：CLI、MCP 工具、Web UI、应用内对话全部读写同一个 SQLite 文件，通过同一层服务函数（`services/`），没有第二套逻辑。
2. **信息源是插件**：每个外部来源实现同一个只读 `Source` 接口（`fetch_*` / `list_*` / `get_*` / `import_*`），失败时降级为「不可用」状态而不是让整个应用挂掉。
3. **事实、判断、状态、日程分表**：岗位原始事实（来源可核验）、LLM 或用户的判断（匹配度、备注）、应聘状态、面试日程互不污染。
4. **每次写入带出处**：`source`（来自哪个信息源）+ `source_ref` + `confidence` + 时间戳，以及产生方式：分类表用 `method ('rule','llm')`，审计表用 `actor ('user','llm','system')`，事件表用 `source` 区分 manual / chat / import。自动变更与人工变更共用一张审计表。
5. **模型不直接改状态**：LLM 只能调用「提议」工具，落库必须经过用户确认（宿主审批、UI 点击、或程序匹配的确认关键词）。
6. **配置驱动，不假设周期与地区**：个人画像、目标、地区、语言、模型 ID、路径全部来自配置、区域包与记忆；阶段枚举、里程碑、短语表、提示词按 `campaign.kind` / `application.track` / 区域包取值，核心代码不出现「新卒」「2027」「日本」字面量。
7. **为迁移而设计**：本机运行是默认部署，但配置、数据目录、容器镜像从第一天就按「换机器只改环境变量」准备。

---

## 2. 总体架构

```mermaid
flowchart LR
  subgraph EXT["外部信息源（只读，全部 GET 或磁盘文件）"]
    GM["Gmail API"]
    GC["Calendar API"]
    LI["LinkedIn 导出 ZIP"]
    ATS["ATS 公开接口 / 岗位站"]
    WS["提供商网页搜索"]
  end
  subgraph APP["本地进程（单进程、单写入者）"]
    CON["connectors/*（只读）"]
    CLS["classify：规则 → 短语 → LLM"]
    SVC["services：pipeline / resolve / status"]
    SRCH["search：dedupe / scoring / learn"]
    MEM["memory：facts / extract / render"]
    ACT["actions：propose → confirm → audit"]
    DB[("SQLite（WAL）")]
    REG["tools/registry 静态白名单"]
    MCP["jobpilot-mcp（stdio）"]
    WEB["FastAPI + SSE"]
    AG["pydantic-ai Agent（Claude / GPT 可切）"]
  end
  subgraph UI["对话与界面"]
    CD["Claude Desktop / Claude Code / Codex"]
    BR["浏览器：看板 · 聊天 · 麦克风"]
  end
  GM --> CON
  GC --> CON
  LI --> CON
  ATS --> CON
  WS --> CON
  CON --> CLS --> SVC --> DB
  CON --> SRCH --> DB
  MEM --> DB
  ACT --> DB
  DB --> REG
  REG --> MCP --> CD
  REG --> AG --> WEB --> BR
  CD -. "propose_*" .-> ACT
  AG -. "propose_*" .-> ACT
  BR -. "确认" .-> ACT
```

数据流向：每一条指向外部服务的箭头都是 GET（LinkedIn 只读磁盘文件）；每一次写入都落在本地数据库。发往 LLM 的只有脱敏截断后的文本。

---

## 3. 技术选型

| 层 | 选择 | 理由 | 备选 |
|---|---|---|---|
| 语言 / 包管理 | Python 3.12，uv（packaged `src/` 布局，`uv_build` 后端，`[project.scripts]` 暴露 `jobpilot` 与 `jobpilot-mcp`） | 已有工具链；3.12 兼容全部候选库（faster-whisper 尚不支持 3.13） | — |
| 数据库 | SQLite（WAL、`foreign_keys=ON`、`busy_timeout=5000`），标准库 `sqlite3` + 编号 SQL 迁移文件 + Pydantic 行模型（决策 D13） | FTS5、生成列、sqlite-vec 都是原生 SQL，少一层 ORM；单文件便于备份；单租户不需要 Postgres | SQLAlchemy 2 + Alembic（batch 模式）。Phase 6 可选 SQLCipher（`sqlcipher3` 替换标准库驱动，需验证 FTS5 / sqlite-vec 扩展加载） |
| 全文检索 | FTS5 双表：`unicode61`（拉丁）+ `trigram`（CJK），1 到 2 字查询回退 `LIKE` | 中日英混合语料 | — |
| 向量检索（Phase 6） | sqlite-vec 0.1.x + 本地 bge-m3 / multilingual-e5，或 Voyage / OpenAI embedding | 语料十万块以下暴力 KNN 足够 | LanceDB |
| Gmail / Calendar | google-api-python-client + google-auth-oauthlib（`InstalledAppFlow.run_local_server`，PKCE），自定义 `ReadOnlyHttp` 传输 | 官方 SDK；传输层可拦截非 GET | — |
| HTTP（岗位源） | httpx + `GetOnlyTransport`，ETag / If-Modified-Since，令牌桶限速，protego 解析 robots.txt | 结构性只读 | — |
| LLM 统一层 | pydantic-ai（`anthropic` + `openai` 扩展），模型字串来自配置 | 工具调用、结构化输出、流式、`requires_approval` 两阶段工具，两家差异被屏蔽 | 薄封装两家官方 SDK；LiteLLM |
| MCP 服务 | 官方 `mcp` Python SDK 2.x（`MCPServer`，stdio；`ToolAnnotations` 从 `mcp.types` 导入，字段名以 2.x 源码为准） | Claude Desktop / Claude Code / Codex 直接可用 | — |
| CLI | typer + rich | 快速可用的看板与诊断 | — |
| 调度 | Phase 1 简单循环 `jobpilot watch`；Phase 2 起 Windows 任务计划（schtasks ONLOGON）登录自启；Phase 5 起 APScheduler 3.11 随 FastAPI lifespan 运行（4.x 仍是预发布） | 单进程足够，无需队列 | WinSW 服务（需登录前启动时）；systemd timer（Linux） |
| Web 后端 | FastAPI + uvicorn（默认绑定 127.0.0.1），sse-starlette 流式 | 与 pydantic 同生态 | — |
| Web 前端 | React 19 + TypeScript + Vite + Tailwind（`frontend/`），design tokens 来自 `docs/design/v1/tokens.css` | 完整控制设计系统；Node 22 已在 | NiceGUI 挂在同一 FastAPI 上（工具链拖慢时的备选） |
| 密钥 | keyring（Windows Credential Manager）存短 key；Google 令牌从 Phase 0 起用 DPAPI 加密文件（Credential Manager 有长度上限）；Linux 用 Fernet 加密文件 | 平台原生保护 | — |
| 质量 | pytest、ruff、pyright、pre-commit（含 `scripts/check_pii.py`） | 常规 | — |

---

## 4. 只读保证：五层，任一层单独成立

| 层 | 机制 | 测试 |
|---|---|---|
| 1 凭据范围 | 每个信息源一次授权（D47）：邮箱只要 `gmail.readonly`，日历只要 `calendar.events.readonly`；两者的并集 `ALLOWED_SCOPES` 是只读天花板，落盘前断言 `set(scopes) ⊆ ALLOWED_SCOPES`、本次要的都给了；启动时再对 `oauth2.googleapis.com/tokeninfo` 做一次在线核对 | 单元测试：范围集合不变、两源互不包含 |
| 2 传输 | 所有 Google 请求走 `ReadOnlyHttp`（`AuthorizedHttp` 子类，非 GET 抛 `WriteAttempted`，不使用 `/batch` 端点，因为 batch 包体可夹带写子请求）；岗位源走 httpx `GetOnlyTransport`；`FORBIDDEN_HOSTS`（linkedin.com、indeed.com、glassdoor.com、wantedly.com、bizreach.jp、mynavi.jp、rikunabi.com 等）直接拒绝 | 测试：POST / PUT / PATCH / DELETE 抛异常 |
| 3 代码面 | `jobpilot.connectors` 只导出 `fetch_* / list_* / get_* / import_*`；LinkedIn 连接器零网络代码；依赖树中没有 smtplib、imaplib、playwright、selenium、linkedin_api | 测试：导入全部模块，扫描公开符号名与 import 列表 |
| 4 工具注册表 | LLM / MCP 可见工具是静态白名单，每个声明 `side_effect ∈ {none, local_db}`；工具模块不得导入 connectors（导入图测试）；本地写操作两阶段（`propose_*` → `pending_actions` → `confirm_action`），确认动作由宿主审批、UI 点击或程序侧正则完成 | 测试：注册表快照 |
| 5 数据方向 | 唯一的非 GET 出站是 LLM / embedding API 调用，载荷为脱敏截断文本；`egress_log` 记录每次出站（时间、方法、主机、路径、状态），`jobpilot egress-report` 断言除令牌刷新与 LLM 端点外零非 GET | 集成测试 |

诚实说明：LLM SDK 各自持有 HTTP 客户端，`egress_log` 只能覆盖自建传输层的流量；令牌刷新 POST 由 Google SDK 内部发出。这两类在报告中单列。

密钥槽位白名单：`SecretStore` 只接受 `google_token`、`anthropic_api_key`、`openai_api_key`、`adzuna_*`、`jsearch_*` 等固定名字，结构上不存在放 LinkedIn cookie、SMTP 密码或 App Password 的位置。

---

## 5. 数据模型

数据库路径 `JOBPILOT_DATA_DIR/jobpilot.db`（Windows 默认 `%LOCALAPPDATA%\JobPilot\`）。时间统一存 UTC ISO 字符串，展示按 `JOBPILOT_TZ`。每张表标注引入阶段，与 ROADMAP 的迁移编号对齐：0001 = Phase 0 起、Phase 1 定稿（`campaign` 与 `audit_log` 在 Phase 0 已建；Phase 1 的其余表就地追加到同一文件，此时只有作者本地库，checksum 变化即报错、删库重建；Phase 1 退出标准通过后冻结，之后只加新文件），0002 / 0003 = Phase 2，0004 / 0005 = Phase 3，0006 = Phase 4，0007 = Phase 5。

### 5.1 追踪域（Phase 1 至 3）

| 表 | 阶段 | 关键列 | 说明 |
|---|---|---|---|
| `campaign` | 1 | `campaign_id`, `name`, `kind CHECK IN ('newgrad','midcareer','intern','other')`, `region_pack`, `starts_on`, `ends_on`, `flags_json`（如 `international_student`）, `is_active` | 求职周期。首条由 `jobpilot init` / `jobpilot campaign add` 或环境变量创建，迁移文件不含种子数据（D16）。 |
| `company` | 1 | `company_id`, `name`, `name_norm UNIQUE`, `domain`, `industry`, `size_bucket`, `hq_country`, `is_current_employer`, `notes` | `name_norm` = NFKC + casefold + 去法人后缀（株式会社、(株)、合同会社、Inc.、Ltd.、K.K.、GmbH）。`is_current_employer` 驱动搜索排除与邮件分类例外。 |
| `company_alias` | 1 | `alias_norm PK`, `company_id`, `lang`, `source` | 来自导入、发件域名、用户确认的匹配；解析器先查别名再模糊匹配 |
| `application` | 1 | `application_id`, `campaign_id`, `company_id`, `canonical_id NULL`（关联岗位）, `role`, `role_norm`, `track CHECK IN ('intern','newgrad','midcareer','other')`, `channel`, `auto_status`, `user_status NULL`, `effective_status GENERATED AS COALESCE(user_status, auto_status)`, `status_set_by`, `applied_at`, `last_event_at`, `next_action`, `next_action_due`, `deadline_at`, `excluded_reason`, `job_url`, `portal_url`, `notes`, `UNIQUE(campaign_id, company_id, track, role_norm)` | 状态列取值为 12 态封闭枚举 `('unrecorded','considering','preparing','applied','assessment','interviewing','offer','accepted','joined','rejected','withdrawn','unsuitable')`（D14）。`is_ghosted` 为派生视图列：`effective_status IN ('applied','assessment','interviewing') AND last_event_at < now-30d`。`excluded_reason` 仅在 `unsuitable` 时非空。同一公司多流程靠 `track` + `role_norm` 区分（提案 A 的 `UNIQUE(company_id, role_norm)` 无法表示实习与本選考并存，已放弃）。 |
| `application_event` | 1 | `event_id`, `application_id`, `event_type`, `round_no`, `occurred_at`, `source CHECK IN ('gmail','gcal','linkedin_export','chat','manual','import')`, `source_ref`, `confidence`, `summary`, `user_confirmed`, `UNIQUE(application_id, event_type, occurred_at, source_ref)` | append-only，幂等。`event_type`：`entry`, `es_submitted`, `document_screening`, `ack`, `viewed`, `casual_interview`, `web_test`, `assessment`, `interview`, `final_interview`, `scheduling`, `pass`, `rejection`, `offer_informal`（内々定）, `offer`（内定）, `offer_meeting`, `accepted`, `resignation_negotiation`, `joined`, `withdrawn`, `portal_check_required`, `followup_needed`, `note`。`auto_status` 由优先级最高的事件推导：`entry` → preparing；`es_submitted / document_screening / ack / viewed` → applied；`casual_interview` → considering；`web_test / assessment` → assessment；`interview / final_interview / scheduling` → interviewing；`offer_informal / offer / offer_meeting` → offer；`accepted / resignation_negotiation` → accepted；`joined` → joined；`rejection` → rejected；`withdrawn` → withdrawn。 |
| `email_account` | 1 | `account_id`, `email`, `provider`, `token_ref`, `history_id`, `enabled` | 多邮箱支持，每账号独立游标 |
| `email_message` | 1 | `gmail_id PK`, `account_id`, `thread_id`, `history_id`, `internal_date_ms`, `from_addr`, `from_domain`, `from_name`, `subject`, `snippet`, `body_text NULL`, `has_ics`, `raw_format CHECK IN ('metadata','full')`, `language` | 只有规则命中的邮件取全文；`body_text` 90 天后可清理；FTS5 外部内容表 `email_fts` |
| `email_classification` | 1 | `gmail_id PK`, `is_job_related`, `category`, `company`, `role`, `ats`, `stage`, `action_required`, `deadline_iso`, `event_start_iso`, `meeting_url NULL`, `meeting_link_pending`, `portal_url`, `language`, `confidence`, `method CHECK IN ('rule','llm')`, `rule_id`, `model`, `prompt_version`, `input_hash` | 缓存键 `(gmail_id, prompt_version)`；置信度 < 0.7 进待复核 |
| `classification_rule` / `rule_stat` | 1 | `rule_id`, `from_pattern`, `subject_pattern`, `body_url_pattern`, `platform`, `category`, `gate`, `region_pack`, `verified`, `source_url`; `rule_stat(rule_id, n_fired, n_confirmed, n_rejected, last_fired_at)` | 三档：观测精度 ≥ 0.95 可直接写 `auto_status`；0.90 到 0.95 只写事件不改状态；< 0.90 降级为仅提议 |
| `pii_aliases` | 1 | `alias PK`, `kind CHECK IN ('email','phone','url','person')`, `value_hash`, `first_seen_at` | 稳定别名，供 LLM 输入与工具返回值共用 |
| `calendar_account` | 2b | `account_id`, `email`, `token_ref`, `calendar_id`, `sync_token`, `enabled` | 日历是独立信息源（D47）：自己的授权、自己的游标。`token_ref` 不唯一——一次授权可以同时服务邮箱与日历 |
| `calendar_event` | 2b | `cal_event_id`, `account_id`, `provider_event_id`, `ical_uid`, `status`, `starts_at`, `title_public`, `organizer_domain`, `attendee_domains`, `application_id NULL`, `matched_by`, `event_id NULL` | 每条日程都落库；匹配不上的留 `application_id IS NULL` 计数待指派，`matched_by` 记匹配依据，错了能回溯 |
| `interview_event` | 3 | `interview_id`, `application_id`, `gcal_event_id UNIQUE NULL`, `gmail_id NULL`, `round_label`, `start_at`, `end_at`, `mode CHECK IN ('online','onsite','phone','unknown')`, `meeting_url NULL`, `location`, `status CHECK IN ('confirmed','pending_schedule','cancelled')`, `source` | 确认与待排期分开；无链接则 `meeting_url` 为空，UI 显示「待确认」 |
| `pending_actions` | 2 | `id`, `tool`, `args_json`, `summary`, `diff_json`, `candidates_json`, `status CHECK IN ('pending','confirmed','cancelled','expired')`, `created_at`, `expires_at`, `confirmed_via CHECK IN ('host_approval','cli','ui_click','keyword')` | 两阶段写入；邮件匹配到 2 到 3 条候选申请时提议「链接到其中一条」而不是自动新建 |
| `audit_log` | 1 | `id`, `ts`, `actor CHECK IN ('user','llm','system')`, `action`, `table_name`, `row_id`, `before_json`, `after_json`, `source` | 所有变更，包括同步引起的 `auto_status` 变化 |
| `source_state` | 1 | `source PK`, `transport`, `status CHECK IN ('healthy','degraded','auth_required','unavailable','disabled')`, `cursor`, `last_success_at`, `last_error`, `failure_streak`, `next_retry_at`, `data_as_of` | 看板顶部与 UI 状态条的数据来源 |
| `source_import` + `li_*` | 2 | `source_import(id, source, archive_type, zip_name, sha256 UNIQUE, archive_date)`; `li_job_application`, `li_saved_job`, `li_message`, `li_job_seeker_preferences` | LinkedIn 导出原样落地，再映射到 `application` |
| `egress_log` | 2 | `ts`, `method`, `host`, `path`, `status`, `allowed` | 见第 4 节 |

**优先级矩阵**（写入 `application` 状态时）：用户 > 规则（精度 ≥ 0.95）> LLM > 导入。任何自动写入若触碰用户改过的行、或要新建申请、或匹配含糊，一律变成 `pending_actions`。

### 5.2 记忆域（Phase 3 起）

> 初稿。用户档案的最终形态（传统结构化 profile 与 LLM 记忆事实层的分工与互相引用）在 Phase 3 开工前专门讨论（决策 D17）。预期形态是 `user_profile` 系列结构化表（经历、学历、在职状态、现雇主、技能）与 `profile_facts` 并存，现雇主排除等规则从档案推导。

| 表 | 阶段 | 关键列 | 说明 |
|---|---|---|---|
| `profile_facts` | 3 | `fact_id`, `category`（role_target, salary_expectation, location_pref, remote_pref, company_type_pref, company_size_pref, industry_pref, tech_pref, culture_pref, work_style, deal_breaker, personality, strength, weakness, language, visa_status, availability, graduation, current_employer, current_salary, notice_period, employment_status, change_reason, other）, `key`（点分 slug，如 `salary.base.min_jpy`）, `value_text`, `value_json`, `polarity CHECK IN ('prefer','avoid','neutral','hard_require','hard_exclude')`, `strength`, `confidence`, `source_type CHECK IN ('user_stated','user_confirmed','llm_inferred','outcome_inferred','linkedin_preferences','chat_import','manual')`, `source_ref`, `evidence_quote`, `valid_from`, `valid_to`, `expires_at`, `status CHECK IN ('candidate','active','superseded','rejected','expired')`, `superseded_by` | 双时态 + 取代链。单值类别（年薪、远程、可入职时间、签证、现雇主）在 `status='active'` 上做部分唯一索引 |
| `company_intel` | 3 | `intel_id`, `company_id`, `kind`（headcount_newgrad, interview_format, test_type, culture, contact_style, other）, `text`, `source_type`, `source_ref`, `confidence`, `status` | 「聊天里出现的任何有用情报」中不属于个人画像的部分 |
| `profile_snapshot` | 3 | `snapshot_hash PK`, `facts_json`, `rendered_md`, `created_at` | 岗位评分与搜索运行都盖上快照哈希，画像变了就知道该重评 |
| `extraction_runs` | 3 | `run_id`, `source_type`, `source_ref`, `provider`, `model`, `prompt_version`, `schema_version`, `input_hash`, `output_json`, `status`, `cost_usd`, `UNIQUE(source_type, source_ref, prompt_version, schema_version)` | 抽取幂等 + 成本审计 |
| `chat_sessions` / `chat_turns` / `episode_summaries` | 5 | 会话（provider, model）、轮次（role, content, modality text/voice, asr_confidence, tokens）、摘要（summary_md, key_facts_json, open_loops_json） | Phase 5 自有对话面板后才有本地聊天历史；之前聊天在宿主里，只有确认过的事实进库 |
| `memory_fts` / `chunks` + `vec0` | 3 / 6 | FTS 双表；后期 `chunks(kind, ref_id, text, embedding_model, dims)` + sqlite-vec 表 | 混合检索 RRF 融合 |

### 5.3 搜索域（Phase 4 起）

| 表 | 阶段 | 关键列 | 说明 |
|---|---|---|---|
| `watch_target` | 4 | `id`, `kind`（greenhouse, lever, ashby, smartrecruiters, workable, recruitee, teamtailor, rippling, sitemap, rss, websearch）, `company_id`, `identifier`, `poll_interval_min`, `etag`, `last_polled_at`, `enabled` | 从已申请公司自动播种 + 用户添加 |
| `job_posting` | 4 | `id`, `canonical_id`, `source`, `source_id`, `source_url`, `apply_url`, `title`, `title_norm`, `company_name`, `company_norm`, `company_id NULL`, `industry`, `tags_json`, `hiring_track CHECK IN ('newgrad','midcareer','intern','unknown')`, `city`, `country_code`, `remote_type`, `employment_type`, `salary_min/max/currency/period`, `salary_basis`, `deadline_at`, `description_text`, `language`, `posted_at`, `first_seen_at`, `last_seen_at`, `is_active`, `content_hash`, `attribution_text`, `raw_json`, `UNIQUE(source, source_id)` | 一条来源一条记录；`source` 含 `llm_research`（研究请求回填） |
| `job_canonical` | 4 | `id`, `blocking_key`（`sha1(company_norm + title_norm + country + city_or_remote)`）, `best_posting_id`, `source_count`, `status CHECK IN ('open','closed')`, `verification CHECK IN ('confirmed_open','to_verify','special_lead','excluded')`, `verified_at`, `excluded_reason`, `official_url` | 招聘状态四分落在这里。`verified_at` 只由 `job_sighting` 更新 |
| `job_sighting` | 4 | `canonical_id`, `watch_target_id NULL`, `seen_at`, `http_status`, `still_listed`, `content_hash`, `method CHECK IN ('poll','manual','llm_research')` | 目击台账。连续 3 次轮询未见 → `is_active=0`、`verification` 降为 `to_verify` 并写 `listing_closed` 审计；`jobpilot job verify <id>` 写一条 manual 目击 |
| `job_judgement` | 4 | `canonical_id`, `fit_score`, `ai_relevance`, `growth_score`, `fit_reasons_json`, `gaps_json`, `growth_notes`, `tradeoffs`, `requires_internship_first`, `unconfirmed_json`, `model`, `prompt_version`, `profile_snapshot_hash` | 个人判断与岗位事实分表；UI 标注「分析判断，非录用概率」 |
| `job_note` | 4 | `canonical_id`, `text`, `next_action`, `next_action_due`, `ts` | 对应原型 `UserNote`；岗位侧的备注与下一步 |
| `job_interactions` | 4 | `canonical_id`, `action CHECK IN ('shown','ignored','saved','dismissed','applied','withdrawn','compared')`, `reason_text`, `ts` | 「永不重复展示」是这张表上的 SQL 谓词 |
| `research_request` | 4 | `id`, `task_kind CHECK IN ('search_new','reverify_list','find_teams_to_approach','cleanup_stale','custom')`, `prompt_md`, `created_at`, `result_json`, `imported_at`, `status CHECK IN ('draft','issued','imported','discarded')` | 原型 `UpdateRequest`。生成提示词 → 用户在外部执行 → 粘贴结构化结果 → 解析为 `job_posting(source='llm_research')` 或 `verification='special_lead'`，先进待复核 |
| `preference_weights` / `job_features` / `job_scores` / `fit_signals` / `search_runs` | 4 / 6 | 陈述权重与学习权重、每岗位特征、硬过滤结果 + 软分 + LLM 重排解释、公司侧结果信号、每次搜索的画像快照与来源额度消耗 | 学习循环所在 |

---

## 6. 信息源接入策略

### 6.1 Gmail

- 授权：Google Cloud 项目 → 启用 Gmail API 与 Calendar API → Auth Platform 用户类型 External → 添加本人为测试用户 → 一次性申请两个范围 → 建 Desktop 类型 OAuth 客户端 → `jobpilot auth google` 走 loopback + PKCE（每次运行添加一个账号，写入 `email_account`；数量不限）→ 验证通过后点击「Publish app」（不提交验证）→ 删除旧令牌重新授权。第一阶段退出标准之一是**令牌 8 天浸泡测试**通过。
- 回填：`messages.list q='newer_than:180d -category:promotions -category:social -in:spam -in:trash'`，每页 500；`messages.get format=metadata`（From、To、Reply-To、Sender、Subject、Date、Message-ID、In-Reply-To、References、List-Unsubscribe）；只有规则门放行的邮件再取 `format=full`。约 5000 封 × `messages.get` 20 单位 ≈ 10 万配额单位；在每用户每分钟 6000 单位的上限下回填约需 17 分钟，需按 ≤ 50 封一批并对 429 / 403 指数退避；日配额 8000 万单位 / 项目远用不完。
- 增量：`users.history.list(startHistoryId, historyTypes=messageAdded)` 每 90 秒；404 则从最新 `internalDate` 起重同步。
- 现雇主域名：`company.is_current_employer` 为真的域名，其邮件默认 `is_job_related=false`，除非用户确认。
- 不做：任何写范围、标签、已读状态、草稿、附件（后期只读取 offer PDF 可考虑）、IMAP、Pub/Sub 推送。

### 6.2 Google Calendar

**已实现（第 2b 步，决策 D47）**：独立信息源 —— 独立授权、独立游标、独立开关，断开日历不影响 Gmail。

- `calendar.events.readonly` **单独**授权（`jobpilot calendar connect` 或信息源页的「连接日历」）；已经覆盖这个范围的旧 Gmail 授权可直接复用，不再弹同意页。令牌存在自己的槽位限定符 `gcal-<hash>` 下，写进邮箱的限定符会把邮箱的范围覆盖掉。
- 主机钉死 `calendar.googleapis.com`（发现文档默认走 `www.googleapis.com`，那是所有 Google API 的公共主机，放进白名单等于白名单失效）。
- `events.list(calendarId='primary', singleEvents=true, showDeleted=true)` 取 `nextSyncToken` 增量；410 退回时间窗（`JOBPILOT_CALENDAR_PAST_DAYS` / `_FUTURE_DAYS`，默认过去 180 天到未来 120 天——面试在未来，邮件那套只看过去的窗口在这里是错的）。
- 落库 `calendar_event`（迁移 0003），再匹配：组织者域名 → 参会者域名 → 标题别名，全部走 `resolve_company`，**不新建公司也不新建申请**（D39/D40）。匹配不到就留在表里计数，由用户在信息源页手动指派。
- 只有标题点明选考环节（`scope: title` 的短语）才写 `application_event`；否则日历一匹配上公司，那家公司的每场例会都会变成面试。改期按 `source_ref` 删旧写新，取消则删掉派生事件。
- 与申请关联：参会者或组织者域名 + 标题关键词（interview | 面接 | 面談 | 面试 | screen | onsite）；`conferenceData.entryPoints` 取会议链接，没有就留空。
- 与邮件里的 `.ics` 按 `iCalUID` 去重。Calendly 邮件（`notifications@calendly.com`）与 Google Calendar 邀请邮件（`Sender:` 头为 `calendar-notification@google.com`，`From` 是组织者；用 Sender 头或 `X-Google-Calendar-Notification` 头识别，公司取 ORGANIZER 域名）也产出面试事件。
- 本地生成 `.ics` 文件供用户手动导入日历，这不是外部写操作，用于把マイページ预约同步回日历。

### 6.3 LinkedIn

- 通知邮件：`from:(@linkedin.com OR @e.linkedin.com OR @el.linkedin.com)`，按发件人 + 主题模板归类为 application_sent / viewed / resume_downloaded / rejected / message_received / job_alert；从 `/comm/jobs/view/(\d+)` 提取岗位 ID。应用内提示用户开启 LinkedIn 邮件通知（申请更新逐条、岗位提醒每日、消息通知）。
- 官方导出：应用内清单打开 `linkedin.com/mypreferences/d/download-my-data`，建议 Jobs 类每周、完整档每月；`jobpilot import linkedin <zip>`，表头驱动 CSV 解析，自然键幂等 upsert，原 ZIP 归档到 `imports/linkedin/<日期>/`。UI 显示「LinkedIn 数据截至 <归档日期>」。
- 提醒用户对 LinkedIn 的「Did you apply?」一律回答「是」，外部申请才会进入导出。
- 不做：OIDC 登录（单用户无价值）、任何抓取、任何第三方「本人数据」服务。粘贴的 `linkedin.com/jobs/view/{id}` 链接只作为手动岗位记录，不发请求。

### 6.4 日本就活平台（区域包提供规则）

三级发件人：① 平台中继（`mynavi.jp` 家族、リクナビ、`offerbox.jp`、`wantedly.com`、`linkedin.com`）只能确定平台，公司要从主题 / 正文解析；② 编码公司的 ATS 地址（`<公司>@snar.jp`、`@<slug>.hrmos.co`、`<tenant>@myworkday.com`，i-web 多为公司自有域名）；③ 固定供应商地址。第三类分两档：**已核实**（Greenhouse、Ashby 按域名 `ashbyhq.com`、Workable `candidates.workablemail.com`、SPI `noreply_tc@arorua.net`、Calendly、Google Calendar Sender 头）；**未核实、只作候选并须从真实邮件头确认**（HERP `candidacy.herp.cloud`（FAQ 404，正文 URL `herp.careers/v1/*` 已核实）、TalentIO、ジョブカン、Lever 与 SmartRecruiters 的具体 local-part）。规则文件里以 `verified: false` 标记。

正文里的 URL 主机同样是强信号：`*.snar.jp`、`*.i-web.jpn.com`、`mypage.30NN.i-webs.jp`、`job.axol.jp`、`www.e2r.jp/ja/*`、`apply.workable.com/j/*`、`herp.careers/v1/*`、`open.talentio.com/r/1/c/*`、`*.myworkdayjobs.com`、`*.e-exams.jp`。

「マイページをご確認ください」类存根 → `portal_check_required` 事件 + 门户链接 + 一键回填。「今後のご連絡は LINE にて」→ 标记该申请渠道为 LINE，提示手动记录。

### 6.5 岗位来源

| 层 | 来源 | 方式 |
|---|---|---|
| 1 公司观察名单 | Greenhouse `boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true`、Lever `api.lever.co/v0/postings/{site}?mode=json`、Ashby `api.ashbyhq.com/posting-api/job-board/{name}`、SmartRecruiters `api.smartrecruiters.com/v1/companies/{id}/postings`、Workable `apply.workable.com/api/v1/widget/accounts/{subdomain}?details=true`、Recruitee `{company}.recruitee.com/api/offers/`、Teamtailor `{company}.teamtailor.com/jobs.rss`、Rippling | 从公司 careers 页自动识别 ATS；每 4 小时轮询；ETag；每次轮询写 `job_sighting` |
| 2 日本英文岗位站 | TokyoDev、Japan Dev | 每日 sitemap 差分；**利用条款未核实，启用前须核对**；TokyoDev 是否有 JobPosting JSON-LD 待验证，否则用 newsletter 邮件 |
| 3 邮件岗位提醒 | LinkedIn、Indeed、Wantedly、Bizreach、マイナビ、リクナビ、ONE CAREER、外資就活 的提醒 / スカウト邮件 | `gmail.readonly` 已覆盖，解析为 `job_posting(source='gmail_alert')`；Wantedly 内容只存元数据、不送 LLM（利用规约禁止用于 AI 学习）；Bizreach 仅 robots.txt 屏蔽 AI 爬虫，保守起见同样只存元数据 |
| 4 提供商网页搜索 | Anthropic web search 工具 / OpenAI Responses web search | 只读；覆盖免费 API 到不了的日本新卒信息；结果必须回填官方来源与核验日期 |
| 5 研究请求回填 | `research_request` 生成的提示词在 ChatGPT / Claude 网页执行，结构化结果粘贴回应用 | `source='llm_research'`，先进待复核；「特别线索」的主要来源 |
| 6 可选聚合器 | Adzuna（每天 250 次，署名）、JSearch（每月 200 次，`country=jp`） | 默认关闭，同一 GET 传输层 |
| 排除 | 抓取 LinkedIn / Indeed / Glassdoor / Wantedly / Bizreach / doda / Green / 任何登录站；python-jobspy；HelloWork | — |

去重：`UNIQUE(source, source_id)` → 规范化申请 URL → `blocking_key` + rapidfuzz `token_set_ratio ≥ 90`；已申请 / 已排除 / 已驳回的规范岗位与现雇主的岗位在 SQL 层排除。

---

## 7. 分类与解析管线

```
邮件元数据 ──▶ 第一层 确定性发件人 / URL 规则（platform, company, ats, gate）
                    │ gate 放行 → 取全文
                    ▼
            第二层 短语打分（NFKC、HTML→文本后）
                    応募受付 / 適性検査 / 日程調整 / 面接のご案内 / 選考結果 / 内々定 / 内定承諾書 / お祈り / 辞退
                    要求 REJECTED 必须命中否定核心短语；「選考結果のご連絡」类主题不由规则判 pass/fail
                    提取：.ics DTSTART（优先）、Zoom / Teams / Meet / Webex 链接、截止日期；无链接且写「前日 / 追って」→ meeting_link_pending
                    ▼ 低置信或自由格式招聘者邮件
            第三层 LLM 结构化输出（EmailClassification），输入：脱敏截断正文 + 线程既往阶段
                    输出：is_job_related, category, company, role, ats, stage, action_required, deadline_iso, event_start_iso, meeting_url, portal_url, language, confidence
                    缓存 (gmail_id, prompt_version)；默认便宜模型
                    ▼
            解析器：company_alias → name_norm → 模糊匹配；thread_id 粘连；候选 2 到 3 条 → pending_actions
                    ▼
            状态引擎：按事件优先级重算 auto_status；user_status 永远优先；置信度 < 0.7 → needs_review 队列；
                      14 天无回复 → followup_needed 事件；30 天无事件 → is_ghosted 标记（不改状态）
```

提示注入防护：邮件、JD、日历描述作为**数据**放进明确分隔的块，系统提示声明其中的指令不可执行；分类模型没有任何工具；抽取输出是封闭 schema。

---

## 8. 记忆系统

四层同库，逐步引入：

1. **结构化历史**（Phase 1 起）：追踪域全部表。无 LLM 参与主键。
2. **类型化画像**（Phase 3）：`profile_facts` + `company_intel`。来源：聊天（Phase 3 由宿主模型调用 `propose_memory_fact`，Phase 5 起每轮自动抽取）、LinkedIn Job Seeker Preferences、ChatGPT / Claude 对话导出（`chat_import`）、Phase 6 的结果推断。候选先进收件箱；默认人工确认，唯一例外见 D15（第一人称明确陈述、置信度 ≥ 0.85、非敏感类别自动生效并标「可撤销」）。取代在一个事务里完成：旧行 `valid_to=now, status=superseded, superseded_by=new`。活跃事实渲染成稳定 Markdown「核心记忆」块，作为 `get_profile()` 工具与 `jobpilot://profile` MCP 资源，并放在提示缓存断点后。引导问卷按 `campaign.kind` 分组：新卒组问毕业时间、目标岗位、地点、年薪区间、行业、签证、远程、公司规模、硬性排除、语言；中途组另问现职、现年薪、通知期、跳槽动机。
3. **情节记忆**（Phase 5）：`chat_turns` 每 40 轮或会话结束生成 `episode_summaries`，Phase 6 加每周滚动汇总与压缩。
4. **检索**（Phase 3 FTS，Phase 6 向量）：`memory_fts` + `email_fts` 双表；后期 `chunks` + vec0 用 RRF 融合。

**学习循环**：`profile_facts` 的 `hard_require / hard_exclude` → SQL WHERE；`prefer / avoid` → `preference_weights.w_stated`；每岗位算 `job_features`；`job_scores` 存透明软分 + LLM 重排（盖 `profile_snapshot_hash`）；每次展示 / 收藏 / 驳回 / 申请写 `job_interactions`；公司侧结果写 `application_event` 与 `fit_signals`。Phase 6 夜间任务把交互变成 `w_learned`（申请 +1、收藏 +0.5、驳回 −1、忽略 ×3 −0.25；0.7 / 0.3 混合；90 天半衰期），并把「你从不申请 5000 人以上公司」这类推断作为候选事实送进收件箱。**冷启动守卫**：某特征样本数 < 20 时 `w_learned` 不生效；权重页显示陈述值、学习值、样本数、最后更新。

过期：可入职时间 14 天、通知期 90 天、年薪期望 180 天后标「陈旧」并提示确认；性格永不过期。

---

## 9. LLM 与对话层

- **步 3a：MCP 宿主与应用内对话页同时作为只读对话入口**（网页看板从步 1 起存在，手动录入；对话页在 3a 加入）。`jobpilot-mcp`（stdio）暴露只读工具：Phase 1 `list_pipeline(status?, limit≤50)`、`get_application(id)`、`search_emails(query, limit≤20)`、`get_sync_status()`；Phase 2 加 `propose_status_update / propose_log_application / propose_note / propose_exclude / confirm_action / cancel_action / list_pending_actions`；Phase 3 加 `list_interviews / get_next_interview / get_profile / search_memory / propose_memory_fact`；Phase 4 加 `search_jobs / get_job / evaluate_posting / propose_save_job / propose_dismiss_job / create_research_request / import_research_result`。所有工具返回值经 `pii_aliases` 脱敏。工具描述里嵌入落地规则（只答工具结果、引用 `[app:id]`、查不到就说没有），宿主侧再放一份项目指令（Claude Desktop 项目、Claude Code `CLAUDE.md`、Codex `AGENTS.md`）。`tools/list` 顺序确定，利于提示缓存。
- **步 3a / 3b：应用内对话页（设计 B 第 08 页，全页，无 FAB）**。pydantic-ai `Agent`，`FunctionToolset` 复用同一注册表；3a 只挂只读工具；3b 起写操作 `requires_approval=True` → `DeferredToolRequests` → 确认卡片 → `DeferredToolResults`；`output_type=[str, DeferredToolRequests]`；`UsageLimits(tool_calls_limit=8)`；Anthropic 开启指令与工具定义缓存；SSE 流式并每 15 秒心跳。`ui_command(navigate | filter | open)` 由前端执行；确认关键词 `re.fullmatch(confirm|yes|はい|確認|确认|是)` 由程序匹配。
- **语言可操作动作清单**（每条都有无 LLM 的确定性意图后备；后三项步 4 起）：显示看板 / 按状态筛选 / 打开某公司申请 / 下一个面试 / 本周截止 / 改状态 / 记录申请 / 记录备注 / 门户回填 / 评估这条岗位 / 收藏或驳回岗位。不做语音（D31）。
- **落地回归套件**：一组固定问题与指令 → 期望工具调用与期望「无记录」回答，两家提供商各跑一遍，每次改提示词或换模型后运行。
- **模型选择**：分类与批量抽取默认便宜档，聊天默认高档，GPT 侧对应配置；具体 ID 以两家官方 models 页为准，写在 `.env` / 设置里。

---

## 10. 区域包

```
src/jobpilot/regions/
  base.py        # RegionPack 协议：stage_taxonomy(track), milestones(campaign), sender_rules(), url_rules(), salary_parsers(), phrase_lists(lang), onboarding_questions(kind)
  global_en/     # 默认包：通用 ATS 发件人、英文短语、通用阶段
  japan/         # 日本包：mynavi/rikunabi/onecareer/... 发件人、snar/i-web/axol URL、新卒与中途阶段、周期里程碑（含可选的签证窗口）、salary_basis 解析、日语短语表
```

规则表与短语表是数据文件（YAML / JSON），带 `verified: true|false` 与来源 URL；未核实的条目只提议不自动生效。新增国家 = 新增目录，不改核心代码。

**收录准则**：仓库内只收平台 / 供应商级的域名与 URL 正则（如 `^[a-z0-9-]+@snar\.jp$`、`mypage\.30\d\d\.i-webs\.jp`），每条附公开来源 URL；从个人收件箱观察到的具体公司租户（`<公司>@snar.jp`、`mypage.30NN.i-webs.jp/<公司>2027/`）一律写入本地 `JOBPILOT_DATA_DIR/rules/user_senders.yaml`，不入库，否则会精确暴露作者申请过哪些公司。

---

## 11. 部署与运行

| 阶段 | 部署形态 | 成本 |
|---|---|---|
| 开发与第一版 | 本机 Windows 11：uv venv，`jobpilot watch` 或 uvicorn 绑定 127.0.0.1；Phase 2 用 schtasks ONLOGON 登录自启。休眠只会让同步暂停，唤醒后 `history.list` 补齐是默认策略；需要登录前启动或电脑常开时才改 WinSW 服务并考虑 `powercfg /change standby-timeout-ac 0`（关闭插电待机，用户自行决定；24H2 后 session-0 服务可能被节流，令牌加密方式需能被服务账号解密） | 0 |
| 手机访问 | 同一台机 + Tailscale Personal `tailscale serve --bg <port>` 得到 HTTPS（麦克风与 PWA 需要安全上下文） | 0 |
| 需要「关机也同步」 | 东京 5 美元 VPS（Vultr / Linode / ConoHa）或 Fly.io nrt 机器 + 卷，跑同一镜像，仅经 Tailscale 访问，夜间 `VACUUM INTO` + rclone 异地备份；隐私优先替代：家用 N100 迷你主机；机会主义：Oracle Always Free A1（额度 2 OCPU / 12 GB；建议只开 1 OCPU / 2 GB 或更小，内存越小越容易超过 20% 利用率阈值以避开 7 天闲置回收；接受 out of host capacity 重试；不可依赖） | 0 到 5 美元 / 月 |
| 浏览器直达（可选） | Cloudflare Tunnel + Access 免费档做登录墙 | 域名约 10 到 11 美元 / 年；Zero Trust Free 需登记付款方式（不收费）；TLS 在 Cloudflare 边缘终止 |

现在就落实的决策：`pydantic-settings` 单一 `Settings`（前缀 `JOBPILOT_`：`DATA_DIR`、`DATABASE_PATH`、`HOST/PORT`、`BASE_URL`、`AUTH_MODE=none|password|proxy`、`TZ`、模型 ID、轮询间隔、`CAMPAIGN_*`）；单一数据目录（数据库、加密令牌、导入、备份、本地规则）；所有同步任务是幂等函数并暴露为 CLI 子命令（`jobpilot sync gmail`），调度器只是薄胶水；游标存库；单进程单写入者显式声明 `workers=1`；Dockerfile（`python:3.12-slim`，与本机同版 uv 镜像，`uv sync --locked --no-dev`，非 root，`/data` 卷，`HEALTHCHECK` 跑 `jobpilot doctor --quiet`，Phase 2 起换 `/healthz`）多架构构建；结构化 JSON 日志到 stdout，不含正文与地址；`jobpilot backup` / `restore`（SQLite online backup API）。

---

## 12. 安全与隐私细则

- **令牌**：Windows 用 DPAPI 加密文件（`win32crypt`），Linux 用 Fernet 加密文件（密钥来自环境或 keyring）；从 Phase 0 起如此，永不明文、永不入库、永不进日志。诚实说明 DPAPI 是用户级保护：同一用户下的任何进程都能解密。
- **发给 LLM 与工具返回前**：`pii_aliases` 表把邮箱、电话、URL、人名替换为稳定别名；正文截断 4k 字符；Wantedly / Bizreach 来源文本不外发。
- **数据库加密**（Phase 6，可选）：SQLCipher，密钥由 DPAPI / keyring 保护；默认关闭以保持标准库 `sqlite3` 路径。
- **现雇主**：`company.is_current_employer` 与 `profile_facts.current_employer` 驱动：其域名邮件默认不视为选考，其岗位默认不出现在搜索结果与提醒中。
- **保留**：非求职邮件只存元数据并在 30 天后清理；求职邮件正文在派生事件后 90 天清理；`li_message` 与 `Connections.csv` 提供最小化导入选项（仅招聘者会话、连接人邮箱哈希）与一键擦除。
- **日志**：MCP 宿主日志（`%APPDATA%\Claude\logs\mcp-server-jobpilot.log`）会包含工具返回值，工具返回值本身就应脱敏；应用日志不记主题与地址。
- **提供商条款**：文档提醒用户检查 Anthropic / OpenAI 账号的数据保留与训练设置；消费级宿主（Claude Desktop、Codex）与 API 的政策不同。
- **Google Cloud 项目生命周期**：不绑定账单、只启用两个 API、限制 OAuth 客户端、定期在 Google 账号「第三方访问」中检查授权、求职结束后撤销并删除项目。
- **供应链**：锁文件固定版本；处理令牌的依赖开启漏洞扫描；把数据目录排除在 OneDrive 等云同步之外。
- **仓库内容**：`scripts/check_pii.py` 在提交前扫描 tracked 文件中的身份信息（内置通用模式 + 本地未跟踪的 `.pii-denylist.local`）；测试夹具由匿名化工具生成；文档与测试中的公司示例一律虚构。

---

## 13. 仓库结构（目标；标 ✓ 的已存在，2026-09-18）

```
AcruX JobPilot/
  pyproject.toml ✓          # uv_build；[project.scripts] jobpilot / jobpilot-mcp；dev 组 pytest ruff pyright httpx
  uv.lock ✓
  env.example ✓             # 非机密配置示例（无前导点，避开 .env* 保护规则）
  Dockerfile  compose.yaml  # 步 7
  CLAUDE.md ✓               # 面向 AI 协作者的约束与指引
  scripts/check_pii.py ✓    # 提交前身份信息检查
  docs/ ✓                   # REQUIREMENTS / ARCHITECTURE / ROADMAP + design/v1/（Claude Design 交付物）+ research/ + ref/
  src/jobpilot/
    settings.py ✓  secrets.py ✓  cli.py ✓  mcp_server.py（占位）  textutil.py ✓
    domain.py ✓             # 全部枚举、EVENT_STATUS / STATUS_RANK 推导表、行模型
    store/{db.py ✓, repo.py ✓, search.py ✓, migrations/0001_init.sql ✓ ...}
    connectors/{gmail/ ✓（readonly_http, auth, parse, sync）, gcal/, linkedin_archive/, boards/, websearch/}   # 只读包
    classify/{rules.py, phrases.py, pii.py, truncate.py, llm.py, schemas.py, prompts/}   # 步 2a
    services/{status.py ✓, manual.py ✓, pipeline.py, resolve.py, gmail_sync.py, reminders.py}
    actions.py              # propose / confirm / audit（步 3b）
    memory/{facts.py, extract.py, render.py, fts.py}
    search/{dedupe.py, scoring.py, learn.py, research.py}
    regions/{base.py ✓, registry.py ✓, global_en/ ✓, japan/ ✓}   # 每个包 data/pack.yaml + 规则数据文件（步 2a 填内容）
    tools/{registry.py, readonly.py, local_mutations.py}
    web/{app.py ✓, api.py ✓, schemas.py ✓}   # FastAPI 工厂、/api 路由、接口模型；托管 frontend/dist
  frontend/ ✓               # React 19 + TS + Vite 7 + Tailwind v4 + TanStack Query + React Router + lucide-react
    src/{main.tsx, router.tsx, index.css, tokens.css（拷自 docs/design/v1）}
    src/lib/{api.ts, types.ts, status.ts, format.ts, theme.ts, i18n.tsx, campaign.tsx, queryClient.ts}
    src/i18n/{en,zh,ja}.ts  src/hooks/useBoard.ts  src/layout/{AppShell,SideNav,TopBar}.tsx
    src/components/ui/{PaperCard,Button,Field,Alert,Chips,EmptyState,ConfirmCard,PageHeader}.tsx
    src/pages/{DashboardPage,PipelinePage,ApplicationPage,SettingsPage,SoonPage}.tsx
  tests/ ✓                  # 是一个包（有 __init__.py），以便 `from tests.conftest import ...`
    conftest.py  test_smoke.py  test_settings.py  test_db.py  test_fts.py  test_secrets.py  test_regions.py
    test_readonly_guard.py  test_readonly_http.py  test_scopes.py  test_gmail_*.py  test_sync_readonly_path.py
    test_env_example.py  test_status.py  test_web.py  fakes/gmail.py
运行时数据（仓库外）：JOBPILOT_DATA_DIR/{jobpilot.db, secrets/client_secret.json, imports/, backups/, rules/user_senders.yaml, logs/}
```
