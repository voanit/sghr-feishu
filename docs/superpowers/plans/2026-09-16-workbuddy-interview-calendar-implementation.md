# WorkBuddy 面试日程工作台 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: 使用 `superpowers:subagent-driven-development`（推荐）或 `superpowers:executing-plans` 按任务执行。步骤使用 checkbox（`- [ ]`）跟踪。执行时以当前工作区事实为准，并保留所有无关的未提交改动。

**Goal:** 在现有 freeaihr 服务中提供个人令牌认证的 HTTP MCP，让 WorkBuddy 展示面试排期工作台，并使用当前企微授权身份为岗位需求人创建日程后回写结果。

**Architecture:** freeaihr 继续作为招聘数据、权限、状态机和幂等边界，MCP 以 `/api/mcp/` 挂在现有 FastAPI 服务内。WorkBuddy 技能只把卡片中的 `round_id` 当作入口，创建前重新调用 MCP 获取服务端真实数据，再使用现有 `wecom-cli` 能力校验当前身份、解析需求人、查忙闲并创建日程。企微自建应用退出新排期日程链路，但保留历史数据和历史来源识别，避免误操作既有日程。

**Tech Stack:** Python 3.11、FastAPI、SQLAlchemy 2、Alembic、官方 Python MCP SDK/FastMCP、pytest、React 18、TypeScript、TanStack Query、WorkBuddy `show_widget`、企业微信 `wecom-cli`。

## Global Constraints

- 不修改 JWT 默认值、`JWT_SECRET` 或现有登录 JWT 有效期；MCP 使用独立个人令牌。
- 数据库只保存 MCP 令牌 SHA-256 摘要，明文只在创建接口响应中出现一次。
- 令牌绑定 `user_id` 和 `tenant_id`；所有 MCP 工具继续执行用户状态、角色权限、租户和组织范围校验。
- 候选人只进入日程主题和描述，不进入企业微信参与人列表。
- 日程组织者必须是当前 WorkBuddy 企业微信授权人，且其 `userid` 必须等于 freeaihr 当前用户绑定值。
- 日程参与人只包含岗位需求人；已绑定 `wecom_userid` 的需求人直接使用，未绑定者按姓名搜索后必须用邮箱唯一匹配。
- `success`、有效 `sending` 和 `uncertain` 状态都不能自动再次创建日程；超时 `sending` 转为 `uncertain`。
- 新排期不再调用企业微信自建应用创建或更新日程；候选人邮件和内部群机器人通知保持原行为。
- 历史自建应用日程不迁移、不删除；首版不支持 WorkBuddy 日程自动改期或取消。
- 不读取、打印或写入 `~/.workbuddy/mcp.json`；个人令牌不进入仓库、技能文件、日志或聊天。
- 不执行真实企业微信创建，不写真实业务测试数据；真实联调需要用户针对指定测试排期另行授权。
- 不执行 `git add`、`git commit`、`git push`、分支、合并、变基或 tag 操作。
- 不执行 `mvn package`、`npm run build` 等打包/编译命令；验证仅使用定向 pytest、ruff、TypeScript typecheck/lint 和只读 MCP/WorkBuddy 能力检查。

---

## 文件结构

**新增后端文件**

- `backend/alembic/versions/0034_workbuddy_interview_calendar.py`：个人 MCP 令牌表、面试轮次日程来源和操作锁字段。
- `backend/app/infra/mcp_tokens.py`：个人令牌生成与摘要函数，不包含数据库逻辑。
- `backend/app/services/mcp_tokens.py`：创建、认证、列表和撤销个人令牌。
- `backend/app/api/mcp_tokens.py`：当前登录用户的令牌管理 API。
- `backend/app/services/interview_calendar.py`：待办列表、准备创建、结果回写、权限和状态机。
- `backend/app/mcp/__init__.py`：MCP 包入口。
- `backend/app/mcp/auth.py`：Bearer 令牌 ASGI 中间件和当前 MCP 身份上下文。
- `backend/app/mcp/server.py`：FastMCP 三个工具及 HTTP 应用。
- `backend/tests/test_mcp_tokens.py`：令牌摘要、隔离、过期和撤销测试。
- `backend/tests/test_interview_calendar.py`：工作台查询、权限、状态机和幂等测试。
- `backend/tests/test_mcp_server.py`：MCP 鉴权、工具发现和调用协议测试。

**新增 WorkBuddy 文件**

- `integrations/workbuddy/shiguang-hr-workbench/SKILL.md`：仓库内可审查的工作台技能源。
- `~/.workbuddy/skills/shiguang-hr-workbench/SKILL.md`：本机运行副本，仅同步无凭据技能内容。

**修改文件**

- `backend/app/domain/models.py`：新增 `McpPersonalToken`，扩展 `InterviewRound`。
- `backend/pyproject.toml`：增加官方 MCP SDK 运行依赖。
- `backend/app/main.py`：注册令牌 API、挂载 `/api/mcp/` 并合并 MCP lifespan。
- `backend/app/api/recruitment.py`：新建/改期不再接收自建应用日程开关，新日程状态固定进入 WorkBuddy 待处理态。
- `backend/app/workers/tasks/round_notification.py`：移除新日程创建/更新，只保留邮件、群通知和历史来源取消保护。
- `backend/tests/test_round_notification.py`：改为断言不调用自建应用日程接口，邮件和群通知仍执行。
- `frontend/nginx.conf`：为 Streamable HTTP MCP 增加禁用代理缓冲的精确路径。
- `frontend/src/pages/WeComSettings.tsx`：移除自建应用主动配置区，增加个人 MCP 令牌生成、一次展示和撤销区。
- `frontend/src/pages/TalentDetail.tsx`：移除“创建/更新企业微信日程”开关和请求字段，保留日程状态展示。

---

## DSH 派发矩阵

本计划按更新后的 `shiguang-fullstack` 门禁执行。DSH 负责边界闭合、文件互斥的实现任务；主代理负责需求和接口冻结、派发前复核、共享集成、WorkBuddy 本机能力、真实 diff 审查和最终验证。所有 DSH 任务使用同一仓库 `/Users/lixiaowei/voanitData/vscodeProject/hr/freeaihr`，默认路由 `voanit / gpt-5.6-luna / max`，严格串行，不在同一工作区并发写入。

| 顺序 | Owner | 唯一目标 | 计划任务 | 依赖 |
|---|---|---|---|---|
| 1 | DSH-1 | 建立个人 MCP 令牌的数据与 HTTP 管理边界 | Task 1-2 | 无 |
| 2 | DSH-2 | 实现与传输无关的面试日程权限和幂等状态机 | Task 3 | DSH-1 diff 已复核 |
| 3 | DSH-3 | 用 FastMCP 暴露三个工具并挂载 Streamable HTTP | Task 4 | DSH-1/2 测试通过 |
| 4 | DSH-4 | 停止旧应用创建新日程且保持邮件/群通知 | Task 5 | DSH-2 状态约定已冻结 |
| 5 | DSH-5 | 将 freeaihr 设置页改为个人 WorkBuddy 接入 | Task 6 | DSH-1 API 契约已冻结 |
| 6 | 主代理 | 编写并同步无凭据 WorkBuddy 技能 | Task 7 | DSH-3 工具契约已复核 |
| 7 | 主代理 | 汇总 diff、处理交叉影响并完成验证 | Task 8 | 前六项完成 |

每个 DSH 执行单都使用七字段任务包，`unknowns` 必须为空：

```json
{
  "version": 1,
  "repo": "/Users/lixiaowei/voanitData/vscodeProject/hr/freeaihr",
  "goal": "使用本任务 Owner 行定义的唯一目标，不扩展到相邻任务",
  "acceptance": ["执行对应 Task 的全部可观察验收和定向验证"],
  "scope": ["只修改对应 Task Files 中列出的文件", "按 Task Steps 顺序实施"],
  "evidence": ["设计稿和本计划", "派发时重新读取的磁盘最新版、AGENTS.md、Git 状态和真实调用链"],
  "unknowns": []
}
```

派发执行单必须附加以下共同边界：保留已有未提交改动；禁止 Git 写入、编译/打包、数据库迁移执行、生产/部署、凭据读取和外部业务写入；证据与计划冲突、需要修改范围外文件或需要改变接口时立即停止并回报。DSH 最终只回传实际修改文件、关键 diff、验证命令和结果、未完成项、剩余风险。主代理逐包重新读取 `git diff`、`git status` 和测试证据，复核通过后才派发下一个任务；DSH 已经开始后不得在主代理侧重复实现同一包。

---

### Task 1: 数据模型和迁移

**Owner:** DSH-1，与 Task 2 合并为“个人 MCP 令牌基础”单目标任务包。

**Files:**

- Modify: `backend/app/domain/models.py`
- Create: `backend/alembic/versions/0034_workbuddy_interview_calendar.py`
- Test: `backend/tests/test_mcp_tokens.py`

**Interfaces:**

- Produces: `McpPersonalToken` 模型。
- Produces: `InterviewRound.calendar_source`、`calendar_operation_id`、`calendar_operation_started_at`。
- State values: `calendar_source in {None, "legacy_app", "workbuddy"}`；`calendar_status in {"not_requested", "queued", "sending", "success", "failed", "uncertain", "cancelled"}`。

- [ ] **Step 1: 写模型结构测试**

在 `backend/tests/test_mcp_tokens.py` 增加表结构级测试，先固定列名、外键和令牌摘要唯一约束：

```python
def test_mcp_personal_token_schema():
    columns = McpPersonalToken.__table__.columns
    assert set(columns.keys()) == {
        "id", "tenant_id", "user_id", "name", "token_hash",
        "last_used_at", "expires_at", "revoked_at", "created_at",
    }
    assert columns["token_hash"].unique is True


def test_interview_round_has_workbuddy_calendar_lock_fields():
    columns = InterviewRound.__table__.columns
    assert "calendar_source" in columns
    assert "calendar_operation_id" in columns
    assert "calendar_operation_started_at" in columns
```

- [ ] **Step 2: 运行测试确认失败**

Run: `cd backend && pytest tests/test_mcp_tokens.py -q`

Expected: FAIL，提示 `McpPersonalToken` 或新增列不存在。

- [ ] **Step 3: 增加 SQLAlchemy 模型**

在 `backend/app/domain/models.py` 中增加模型；令牌行只保存摘要，不增加明文、密文或可恢复字段：

```python
class McpPersonalToken(Base):
    """WorkBuddy 访问 freeaihr MCP 的个人令牌；数据库仅保存不可逆摘要。"""

    __tablename__ = "mcp_personal_tokens"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid_str)
    tenant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
```

在 `InterviewRound` 中增加：

```python
    # 日程来源决定后续取消/改期由旧自建应用还是 WorkBuddy 处理，禁止混用凭据。
    calendar_source: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # WorkBuddy 创建前生成一次性操作号，结果回写必须命中同一次操作。
    calendar_operation_id: Mapped[str | None] = mapped_column(
        String(36), nullable=True, index=True
    )
    calendar_operation_started_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True
    )
```

- [ ] **Step 4: 增加 `0034` 迁移**

迁移必须以当前未跟踪但已存在的 `0033` 为父版本，并将已有日程标识标记成历史来源：

```python
revision = "0034"
down_revision = "0033"


def upgrade() -> None:
    op.create_table(
        "mcp_personal_tokens",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("tenant_id", sa.String(36), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(64), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("last_used_at", sa.DateTime(), nullable=True),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.Column("revoked_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_mcp_personal_tokens_tenant_id", "mcp_personal_tokens", ["tenant_id"])
    op.create_index("ix_mcp_personal_tokens_user_id", "mcp_personal_tokens", ["user_id"])
    op.add_column("interview_rounds", sa.Column("calendar_source", sa.String(16), nullable=True))
    op.add_column("interview_rounds", sa.Column("calendar_operation_id", sa.String(36), nullable=True))
    op.add_column("interview_rounds", sa.Column("calendar_operation_started_at", sa.DateTime(), nullable=True))
    op.create_index("ix_interview_rounds_calendar_operation_id", "interview_rounds", ["calendar_operation_id"])
    op.execute(
        "UPDATE interview_rounds SET calendar_source = 'legacy_app' "
        "WHERE wecom_schedule_id_encrypted IS NOT NULL"
    )
```

`downgrade()` 按索引、列、表的逆序移除，不修改历史日程标识。

- [ ] **Step 5: 运行模型测试和迁移静态检查**

Run: `cd backend && pytest tests/test_mcp_tokens.py::test_mcp_personal_token_schema tests/test_mcp_tokens.py::test_interview_round_has_workbuddy_calendar_lock_fields -q`

Expected: `2 passed`。

Run: `cd backend && ruff check app/domain/models.py alembic/versions/0034_workbuddy_interview_calendar.py tests/test_mcp_tokens.py`

Expected: 无 lint 错误。

---

### Task 2: 个人 MCP 令牌管理

**Owner:** DSH-1，与 Task 1 一次派发；完成后主代理复核模型、迁移、令牌泄漏和 API diff。

**Files:**

- Create: `backend/app/infra/mcp_tokens.py`
- Create: `backend/app/services/mcp_tokens.py`
- Create: `backend/app/api/mcp_tokens.py`
- Modify: `backend/app/main.py`
- Test: `backend/tests/test_mcp_tokens.py`

**Interfaces:**

- Produces: `generate_mcp_token() -> str`。
- Produces: `hash_mcp_token(plaintext: str) -> str`。
- Produces: `create_personal_token(db, user, *, name, expires_at) -> tuple[McpPersonalToken, str]`。
- Produces: `authenticate_personal_token(db, plaintext) -> User | None`。
- HTTP: `POST /api/mcp-tokens`、`GET /api/mcp-tokens`、`DELETE /api/mcp-tokens/{token_id}`。

- [ ] **Step 1: 写令牌行为测试**

测试必须覆盖“明文只返回一次、摘要入库、跨用户不可撤销、过期/撤销不可认证”：

```python
def test_create_token_returns_plaintext_once_and_stores_only_hash(client, login_headers, db_session):
    response = client.post(
        "/api/mcp-tokens",
        headers=login_headers,
        json={"name": "WorkBuddy", "expires_at": None},
    )
    assert response.status_code == 201
    plaintext = response.json()["token"]
    row = db_session.scalar(select(McpPersonalToken).where(McpPersonalToken.name == "WorkBuddy"))
    assert row is not None
    assert row.token_hash == hash_mcp_token(plaintext)
    assert plaintext not in repr(row.__dict__)


def test_revoked_expired_and_other_user_tokens_are_rejected(
    client, login_headers, second_user_headers, mcp_token_rows, db_session
):
    active, revoked, expired = mcp_token_rows
    assert authenticate_personal_token(db_session, revoked.plaintext) is None
    assert authenticate_personal_token(db_session, expired.plaintext) is None

    response = client.delete(
        f"/api/mcp-tokens/{active.row.id}",
        headers=second_user_headers,
    )
    assert response.status_code == 404

    response = client.delete(
        f"/api/mcp-tokens/{active.row.id}",
        headers=login_headers,
    )
    assert response.status_code == 204
    assert authenticate_personal_token(db_session, active.plaintext) is None
```

- [ ] **Step 2: 运行测试确认失败**

Run: `cd backend && pytest tests/test_mcp_tokens.py -q`

Expected: FAIL，提示令牌模块或路由不存在。

- [ ] **Step 3: 实现标准库令牌原语**

`backend/app/infra/mcp_tokens.py`：

```python
import hashlib
import secrets

TOKEN_PREFIX = "sghr_mcp_"


def generate_mcp_token() -> str:
    return f"{TOKEN_PREFIX}{secrets.token_urlsafe(32)}"


def hash_mcp_token(plaintext: str) -> str:
    return hashlib.sha256(plaintext.encode("utf-8")).hexdigest()
```

- [ ] **Step 4: 实现令牌服务**

核心认证必须同时检查摘要、撤销、过期、用户状态和令牌行绑定租户：

```python
def authenticate_personal_token(db: Session, plaintext: str) -> User | None:
    now = utcnow_naive()
    row = db.scalar(
        select(McpPersonalToken).where(
            McpPersonalToken.token_hash == hash_mcp_token(plaintext),
            McpPersonalToken.revoked_at.is_(None),
            or_(McpPersonalToken.expires_at.is_(None), McpPersonalToken.expires_at > now),
        )
    )
    if row is None:
        return None
    user = db.get(User, row.user_id)
    if user is None or user.status != "active" or user.tenant_id != row.tenant_id:
        return None
    row.last_used_at = now
    db.commit()
    return user
```

`create_personal_token` 校验名称非空、过期时间在未来，生成明文后只把摘要写入；`revoke_personal_token` 的查询条件必须同时包含 `id`、`user_id`、`tenant_id`。

- [ ] **Step 5: 实现当前用户令牌 API 并注册路由**

创建响应包含一次性 `token`，列表响应不包含 `token_hash`，删除采用软撤销：

```python
class McpTokenCreateIn(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    expires_at: datetime | None = None


class McpTokenCreatedOut(McpTokenOut):
    token: str


@router.post("", response_model=McpTokenCreatedOut, status_code=201)
def create_token(body: McpTokenCreateIn, db=Depends(get_db), current=Depends(get_current_user)):
    row, plaintext = create_personal_token(
        db, current, name=body.name.strip(), expires_at=body.expires_at
    )
    return _created_out(row, plaintext)
```

在 `backend/app/main.py` 使用现有 `/api` 前缀注册 `mcp_tokens_api.router`。

- [ ] **Step 6: 验证令牌 API**

Run: `cd backend && pytest tests/test_mcp_tokens.py -q`

Expected: 全部通过，测试输出和日志中不出现明文令牌。

Run: `cd backend && ruff check app/infra/mcp_tokens.py app/services/mcp_tokens.py app/api/mcp_tokens.py tests/test_mcp_tokens.py`

Expected: 无 lint 错误。

---

### Task 3: 面试日程工作台服务和状态机

**Owner:** DSH-2。只修改本 Task 文件；不接触 MCP 传输、通知 worker 或前端。

**Files:**

- Create: `backend/app/services/interview_calendar.py`
- Create: `backend/tests/test_interview_calendar.py`

**Interfaces:**

- Produces: `list_calendar_tasks(db, current, *, statuses=None, limit=50) -> list[CalendarTask]`。
- Produces: `prepare_calendar(db, current, *, round_id) -> CalendarPreparation`。
- Produces: `record_calendar_result(db, current, *, round_id, operation_id, result_status, schedule_id=None, error_summary=None, resolved_owners=()) -> CalendarTask`。
- Produces: `ResolvedOwnerIdentity(owner_id: str, wecom_userid: str)`。
- Timeout: `CALENDAR_OPERATION_TIMEOUT = timedelta(minutes=15)`。

- [ ] **Step 1: 写权限、列表和状态机测试**

至少覆盖以下断言：

```python
def test_list_tasks_applies_tenant_and_org_scope(db_session, calendar_context):
    tasks = list_calendar_tasks(db_session, calendar_context.hr_user)
    assert [task.round_id for task in tasks] == [calendar_context.visible_round.id]


def test_prepare_moves_allowed_state_to_sending_once(db_session, calendar_context):
    round_row = calendar_context.visible_round
    prepared = prepare_calendar(
        db_session, calendar_context.hr_user, round_id=round_row.id
    )
    assert prepared.operation_id
    assert round_row.calendar_status == "sending"
    with pytest.raises(HTTPException) as exc:
        prepare_calendar(db_session, calendar_context.hr_user, round_id=round_row.id)
    assert exc.value.status_code == 409


def test_stale_sending_becomes_uncertain_and_cannot_retry(db_session, calendar_context):
    round_row = calendar_context.visible_round
    round_row.calendar_status = "sending"
    round_row.calendar_operation_started_at = utcnow_naive() - timedelta(minutes=16)
    db_session.commit()
    with pytest.raises(HTTPException) as exc:
        prepare_calendar(db_session, calendar_context.hr_user, round_id=round_row.id)
    assert exc.value.status_code == 409
    db_session.refresh(round_row)
    assert round_row.calendar_status == "uncertain"


def test_result_requires_matching_operation_and_success_is_idempotent(
    db_session, calendar_context
):
    round_row = calendar_context.visible_round
    prepared = prepare_calendar(
        db_session, calendar_context.hr_user, round_id=round_row.id
    )
    with pytest.raises(HTTPException) as exc:
        record_calendar_result(
            db_session,
            calendar_context.hr_user,
            round_id=round_row.id,
            operation_id="wrong-operation",
            result_status="success",
            schedule_id="schedule-test",
        )
    assert exc.value.status_code == 409

    result = record_calendar_result(
        db_session,
        calendar_context.hr_user,
        round_id=round_row.id,
        operation_id=prepared.operation_id,
        result_status="success",
        schedule_id="schedule-test",
    )
    assert result.calendar_status == "success"
    assert result.calendar_source == "workbuddy"
    repeated = prepare_calendar(
        db_session, calendar_context.hr_user, round_id=round_row.id
    )
    assert repeated.already_created is True
    assert repeated.operation_id == prepared.operation_id
```

另测：无写权限、当前用户未绑定企微、岗位无需求人、未绑定需求人缺邮箱、跨租户、跨组织范围、`failed` 可生成新操作、`uncertain` 不可重试、错误摘要截断且不保存原始响应。

- [ ] **Step 2: 运行测试确认失败**

Run: `cd backend && pytest tests/test_interview_calendar.py -q`

Expected: FAIL，提示服务模块不存在。

- [ ] **Step 3: 定义服务输出类型**

使用 Pydantic 模型固定 MCP 对外字段，不返回候选人邮箱、数据库密文或内部配置：

```python
class CalendarOwner(BaseModel):
    owner_id: str
    name: str
    email: str | None
    wecom_userid: str | None


class CalendarTask(BaseModel):
    round_id: str
    candidate_name: str
    job_title: str
    stage: str
    stage_label: str
    scheduled_at: datetime
    scheduled_end_at: datetime
    location: str | None
    calendar_status: str
    calendar_error: str | None
    calendar_source: str | None
    owners: list[CalendarOwner]


class CalendarPreparation(CalendarTask):
    operation_id: str | None
    already_created: bool
    subject: str
    description: str
    current_user_email: str
    current_user_wecom_userid: str
```

- [ ] **Step 4: 实现统一权限与真实数据读取**

服务层不依赖 FastAPI `Depends`，必须显式检查写权限并复用组织范围：

```python
def _require_calendar_access(db: Session, current: User, round_id: str) -> tuple[InterviewRound, Candidate, Job]:
    if not has_permission(current, PERM_WRITE_RESUMES):
        raise HTTPException(403, "权限不足")
    round_row = db.get(InterviewRound, round_id)
    if round_row is None or round_row.tenant_id != current.tenant_id:
        raise HTTPException(404, "面试轮次不存在")
    candidate = db.get(Candidate, round_row.candidate_id)
    job = db.get(Job, round_row.job_id)
    if candidate is None or job is None:
        raise HTTPException(410, "候选人或岗位不存在")
    scope = get_org_scope(db, current)
    ensure_can_see(scope, candidate.org_unit_id)
    ensure_can_see(scope, job.org_unit_id)
    return round_row, candidate, job
```

列表查询同时应用 `tenant_id`、候选人组织范围和岗位组织范围，只包含 `scheduled_at/scheduled_end_at` 非空且轮次未取消的数据，按开始时间升序并限制最大 100 条。

- [ ] **Step 5: 实现原子 prepare**

先校验用户企微绑定、真实需求人、时间和状态，再使用条件更新抢占操作号：

```python
operation_id = str(uuid.uuid4())
updated = db.execute(
    update(InterviewRound)
    .where(
        InterviewRound.id == round_id,
        InterviewRound.tenant_id == current.tenant_id,
        InterviewRound.calendar_status.in_(("not_requested", "queued", "failed")),
    )
    .values(
        calendar_status="sending",
        calendar_error=None,
        calendar_operation_id=operation_id,
        calendar_operation_started_at=utcnow_naive(),
    )
).rowcount
if updated != 1:
    db.rollback()
    raise HTTPException(409, "日程状态已变化，请刷新工作台")
db.commit()
```

`success` 返回 `already_created=True`；`sending`、`uncertain`、`cancelled` 返回 409。超时 `sending` 先更新成 `uncertain` 并提交，再返回 409。

- [ ] **Step 6: 实现受 operation_id 约束的回写**

成功必须有 `schedule_id`，失败/不确定只保存最多 500 字的可读摘要：

```python
if result_status == "success":
    if not schedule_id:
        raise HTTPException(422, "成功结果缺少日程标识")
    round_row.wecom_schedule_id_encrypted = encrypt(schedule_id)
    round_row.calendar_status = "success"
    round_row.calendar_source = "workbuddy"
    round_row.calendar_error = None
elif result_status == "failed":
    round_row.calendar_status = "failed"
    round_row.calendar_error = sanitize_error(error_summary)
else:
    round_row.calendar_status = "uncertain"
    round_row.calendar_error = sanitize_error(error_summary)
```

回写前必须匹配 `calendar_status == "sending"` 和当前 `calendar_operation_id`。`resolved_owners` 只能包含当前岗位真实关联的 `owner_id`；仅为原来未绑定的需求人写入唯一匹配的 `wecom_userid`，已绑定但值不同则拒绝，避免覆盖人工绑定。

- [ ] **Step 7: 验证服务状态机**

Run: `cd backend && pytest tests/test_interview_calendar.py -q`

Expected: 全部通过。

Run: `cd backend && ruff check app/services/interview_calendar.py tests/test_interview_calendar.py`

Expected: 无 lint 错误。

---

### Task 4: HTTP MCP 鉴权、工具和挂载

**Owner:** DSH-3。派发前由主代理确认本机官方 MCP SDK 版本和 FastMCP 构造参数；若实际 API 与计划不同，DSH 必须停止回报，不得猜测兼容层。

**Files:**

- Modify: `backend/pyproject.toml`
- Create: `backend/app/mcp/__init__.py`
- Create: `backend/app/mcp/auth.py`
- Create: `backend/app/mcp/server.py`
- Modify: `backend/app/main.py`
- Modify: `frontend/nginx.conf`
- Create: `backend/tests/test_mcp_server.py`

**Interfaces:**

- HTTP endpoint: `/api/mcp/`，Streamable HTTP。
- MCP tools: `list_interview_calendar_tasks`、`prepare_interview_calendar`、`record_interview_calendar_result`。
- Produces: `McpPrincipal(user_id: str, tenant_id: str)` 上下文。

- [ ] **Step 1: 加入官方 MCP SDK 依赖**

在 `backend/pyproject.toml` 运行依赖中增加兼容 1.x 的版本范围：

```toml
  "mcp>=1.12,<2",
```

不运行安装或打包；实际执行阶段只检查当前环境是否已经具备该依赖。若缺失，将 MCP 协议测试标记为环境阻塞，并在用户明确允许安装后再安装。

- [ ] **Step 2: 写 MCP 协议和鉴权测试**

测试使用无效 Bearer、有效个人令牌和另一租户数据，覆盖：

```python
def test_mcp_rejects_missing_or_invalid_bearer(client):
    response = client.post("/api/mcp/", json=initialize_request())
    assert response.status_code == 401


def test_mcp_lists_exactly_three_tools(mcp_client):
    tools = mcp_client.list_tools()
    assert {tool.name for tool in tools} == {
        "list_interview_calendar_tasks",
        "prepare_interview_calendar",
        "record_interview_calendar_result",
    }


def test_mcp_tool_call_uses_token_user_scope(mcp_client, visible_round, hidden_round):
    result = mcp_client.call_tool("list_interview_calendar_tasks", {})
    ids = {item["round_id"] for item in result.structuredContent["result"]}
    assert visible_round.id in ids
    assert hidden_round.id not in ids
```

使用 SDK 自带 `ClientSession`/Streamable HTTP 测试客户端时，先 `initialize()` 再 `list_tools()`/`call_tool()`；若当前 SDK 测试 API 与版本不同，只调整测试接入方式，不改变三个工具的名称和参数。

- [ ] **Step 3: 实现纯 ASGI Bearer 中间件**

中间件只把不可变身份放进 `ContextVar`，不把 SQLAlchemy 对象跨任务保存：

```python
@dataclass(frozen=True)
class McpPrincipal:
    user_id: str
    tenant_id: str


class McpBearerAuthMiddleware:
    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        token = parse_bearer(scope.get("headers", []))
        with SessionLocal() as db:
            user = authenticate_personal_token(db, token) if token else None
        if user is None:
            await JSONResponse({"detail": "无效或已失效的 MCP 令牌"}, status_code=401)(
                scope, receive, send
            )
            return
        reset = current_mcp_principal.set(McpPrincipal(user.id, user.tenant_id))
        try:
            await self.app(scope, receive, send)
        finally:
            current_mcp_principal.reset(reset)
```

`parse_bearer` 只接受单个 `Authorization: Bearer <token>`，不得把 header 或 token 写入日志。

- [ ] **Step 4: 实现三个 FastMCP 工具**

FastMCP 配置无状态 Streamable HTTP，挂载后路径为 `/api/mcp/`：

```python
mcp = FastMCP(
    "拾光HR个人工作台",
    stateless_http=True,
    json_response=True,
    streamable_http_path="/",
)


@mcp.tool()
def list_interview_calendar_tasks(
    statuses: list[str] | None = None,
    limit: int = 50,
) -> list[dict]:
    with _principal_session() as (db, current):
        return [item.model_dump(mode="json") for item in list_calendar_tasks(
            db, current, statuses=statuses, limit=limit
        )]


@mcp.tool()
def prepare_interview_calendar(round_id: str) -> dict:
    with _principal_session() as (db, current):
        return prepare_calendar(db, current, round_id=round_id).model_dump(mode="json")


@mcp.tool()
def record_interview_calendar_result(
    round_id: str,
    operation_id: str,
    result_status: Literal["success", "failed", "uncertain"],
    schedule_id: str | None = None,
    error_summary: str | None = None,
    resolved_owners: list[ResolvedOwnerIdentity] | None = None,
) -> dict:
    with _principal_session() as (db, current):
        return record_calendar_result(
            db,
            current,
            round_id=round_id,
            operation_id=operation_id,
            result_status=result_status,
            schedule_id=schedule_id,
            error_summary=error_summary,
            resolved_owners=resolved_owners or (),
        ).model_dump(mode="json")
```

工具异常只返回可读业务错误，不把堆栈、令牌、企业微信响应体或数据库密文放进工具结果。

- [ ] **Step 5: 合并 MCP lifespan 并挂载**

在 `backend/app/main.py` 的现有 lifespan 外层启动 `mcp.session_manager`，保留已有启动检查和邮箱同步：

```python
@asynccontextmanager
async def lifespan(app: FastAPI):
    async with mcp.session_manager.run():
        _check_jwt_secret()
        _check_bootstrap_admin_credentials()
        _bootstrap_admin()
        _seed_demo_data()
        db = SessionLocal()
        try:
            seed_from_env(db)
        finally:
            db.close()
        task = asyncio.create_task(_email_sync_loop())
        try:
            yield
        finally:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass


app.mount("/api/mcp", McpBearerAuthMiddleware(mcp.streamable_http_app()))
```

挂载必须在普通 `/api` routers 注册后完成，不能接管其他 API 路径。

- [ ] **Step 6: 配置 nginx 的 MCP 流式反代**

在通用 `location /api/` 前增加精确 MCP 前缀：

```nginx
location /api/mcp/ {
    set $backend_upstream backend:8000;
    proxy_pass http://$backend_upstream;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header Authorization $http_authorization;
    proxy_buffering off;
    proxy_cache off;
    proxy_read_timeout 300s;
}
```

- [ ] **Step 7: 验证 MCP 协议**

Run: `cd backend && pytest tests/test_mcp_server.py tests/test_interview_calendar.py tests/test_mcp_tokens.py -q`

Expected: initialize、tools/list、三个 tools/call、401 和数据隔离测试全部通过。

Run: `cd backend && ruff check app/mcp app/main.py tests/test_mcp_server.py`

Expected: 无 lint 错误。

---

### Task 5: 停止自建应用创建新日程并保持通知行为

**Owner:** DSH-4。只处理新排期链路、历史来源取消保护和对应前端开关；不删除旧配置表/API。

**Files:**

- Modify: `backend/app/api/recruitment.py`
- Modify: `backend/app/workers/tasks/round_notification.py`
- Modify: `backend/tests/test_round_notification.py`
- Modify: `frontend/src/pages/TalentDetail.tsx`

**Interfaces:**

- `RoundIn`/`RoundScheduleIn` 不再接收 `create_wecom_calendar`。
- 新建和改期固定设置 `calendar_status="not_requested"`、清空操作锁。
- Celery schedule 动作只处理 `group_notify_status` 和 `candidate_email_status`。
- cancel 动作仅在 `calendar_source == "legacy_app"` 时允许调用旧 `delete_schedule`。

- [ ] **Step 1: 改写通知回归测试**

把原“全部渠道成功”测试改为明确禁止日程写入：

```python
def test_round_schedule_sends_group_and_email_without_legacy_calendar(
    client, context, monkeypatch
):
    candidate, job, group, token = context
    calls: list[str] = []
    monkeypatch.setattr(
        task,
        "create_schedule",
        lambda *_a, **_k: pytest.fail("不应创建企微日程"),
        raising=False,
    )
    monkeypatch.setattr(
        task,
        "update_schedule",
        lambda *_a, **_k: pytest.fail("不应更新企微日程"),
        raising=False,
    )
    monkeypatch.setattr(task, "send_webhook_markdown", lambda *_a, **_k: calls.append("group"))
    monkeypatch.setattr(task, "send_email", lambda *_a, **_k: calls.append("email"))

    response = client.post(
        f"/api/candidates/{candidate.id}/jobs/{job.id}/round",
        headers={"Authorization": f"Bearer {token}"},
        json=_payload(group.id),
    )

    assert response.status_code == 201
    assert response.json()["calendar_status"] == "not_requested"
    assert response.json()["group_notify_status"] == "success"
    assert response.json()["candidate_email_status"] == "success"
    assert calls == ["group", "email"]
```

另加取消测试：`legacy_app` 且有日程标识时仍走旧删除；`workbuddy` 来源只取消 freeaihr 轮次和已有通知，不调用旧应用，并返回/记录“请在企业微信中处理日程”的可读提示。

- [ ] **Step 2: 运行通知测试确认旧行为不符合新要求**

Run: `cd backend && pytest tests/test_round_notification.py -q`

Expected: 至少旧测试因仍调用 `create_schedule` 而失败。

- [ ] **Step 3: 修改排期 API**

删除两个输入模型的 `create_wecom_calendar` 字段。新建和改期统一：

```python
round_row.calendar_status = "not_requested"
round_row.calendar_error = None
round_row.calendar_source = None
round_row.calendar_operation_id = None
round_row.calendar_operation_started_at = None
```

`_queue_round_notification` 提交失败时只修改群通知和候选人邮件的 `queued` 状态，不再修改日程状态。重试通知同样只重置这两个渠道。

- [ ] **Step 4: 修改通知 worker**

删除 schedule 路径的 `_notify_calendar` 调用及 `create_schedule/update_schedule` import。排期是否成功只由本次实际请求的群通知和邮件决定：

```python
requested = [
    status
    for status in (round_row.group_notify_status, round_row.candidate_email_status)
    if status != "not_requested"
]
```

取消路径分流：

```python
if round_row.calendar_source == "legacy_app":
    _cancel_legacy_calendar(db, round_row)
elif round_row.calendar_source == "workbuddy" and round_row.wecom_schedule_id_encrypted:
    round_row.calendar_error = "该日程由 WorkBuddy 创建，请在企业微信中取消"
```

保留旧配置模型和 API，仅停止新日程使用；不要删除历史表、密文或旧接口。

- [ ] **Step 5: 修改排期前端**

在 `frontend/src/pages/TalentDetail.tsx` 删除 `createCalendar` state、`create_wecom_calendar` 请求字段和复选框。保留“日程”状态展示，首版显示 `not_requested` 为“待 WorkBuddy 创建”，`success` 为“已创建”，`uncertain` 为“需核对”。

- [ ] **Step 6: 验证通知和排期接口**

Run: `cd backend && pytest tests/test_round_notification.py tests/test_interview_calendar.py -q`

Expected: 不触发自建应用 create/update，邮件和群通知成功，历史取消保护通过。

Run: `cd backend && ruff check app/api/recruitment.py app/workers/tasks/round_notification.py tests/test_round_notification.py`

Expected: 无 lint 错误。

Run: `cd frontend && npm run typecheck`

Expected: TypeScript 类型检查通过；这是类型检查，不是打包。

---

### Task 6: freeaihr 设置页改为 WorkBuddy 个人接入

**Owner:** DSH-5。只修改 `WeComSettings.tsx`，基于已复核的令牌 API 契约实现，不调整全局设计系统或路由。

**Files:**

- Modify: `frontend/src/pages/WeComSettings.tsx`

**Interfaces:**

- Consumes: `GET/POST/DELETE /api/mcp-tokens`。
- 保留: `/api/wecom/me-binding` 和 `/api/wecom/groups`。
- 移除页面调用: `/api/wecom/config`、`/api/wecom/config/test`。

- [ ] **Step 1: 删除自建应用页面状态和请求**

移除 `WeComConfig`、`corpId`、`agentId`、`secret`、`configEnabled`、对应 query/mutation/表单以及“企业微信自建应用”section。后端历史 API 暂不删除，以免扩大迁移风险。

- [ ] **Step 2: 增加个人令牌类型和请求**

```typescript
type McpToken = {
  id: string;
  name: string;
  last_used_at: string | null;
  expires_at: string | null;
  revoked_at: string | null;
  created_at: string;
};

type McpTokenCreated = McpToken & { token: string };
```

查询当前用户令牌，创建成功只将明文放在组件 state 中，不写 localStorage/sessionStorage/query cache：

```typescript
const [createdToken, setCreatedToken] = useState<string | null>(null);

const createMcpToken = useMutation({
  mutationFn: () => fetchJSON<McpTokenCreated>("/api/mcp-tokens", {
    method: "POST",
    body: JSON.stringify({ name: tokenName.trim(), expires_at: null }),
  }),
  onSuccess: (result) => {
    setCreatedToken(result.token);
    qc.invalidateQueries({ queryKey: ["mcp-tokens"] });
  },
});
```

- [ ] **Step 3: 增加一次展示和撤销界面**

“WorkBuddy 个人接入”section 包含令牌名称输入、生成按钮、一次性明文区域、复制图标按钮和现有令牌列表。离开页面或关闭明文区域后不再从服务端取回。撤销使用现有确认框，调用 `DELETE /api/mcp-tokens/{id}`。

页面只展示 MCP 地址 `/api/mcp/` 的相对路径和必要接入信息，不展示数据库摘要，不预填或持久化令牌。保留“我的企微成员绑定”和“内部面试群”。

- [ ] **Step 4: 前端静态验证**

Run: `cd frontend && npm run typecheck`

Expected: 通过。

Run: `cd frontend && npm run lint -- src/pages/WeComSettings.tsx src/pages/TalentDetail.tsx`

Expected: 通过；若项目脚本不接受文件参数，则运行 `npm run lint` 并只修复本次文件产生的问题。

---

### Task 7: WorkBuddy 工作台技能

**Owner:** 主代理。该任务涉及本机 WorkBuddy 能力、技能同步和后续凭据注册边界，不派给 DSH。

**Files:**

- Create: `integrations/workbuddy/shiguang-hr-workbench/SKILL.md`
- Create: `~/.workbuddy/skills/shiguang-hr-workbench/SKILL.md`

**Interfaces:**

- Consumes MCP tools: `list_interview_calendar_tasks`、`prepare_interview_calendar`、`record_interview_calendar_result`。
- Consumes WorkBuddy tools: `show_widget`、`wecom-cli identity whoami`、联系人搜索、日程忙闲、日程创建、日程详情。
- Widget command: `'[拾光HR创建面试日程]' + JSON.stringify({round_id})`。

- [ ] **Step 1: 写技能安全流程**

技能 frontmatter 和正文必须明确触发语句、工具顺序和失败回写，不包含 MCP URL 令牌或任何真实用户标识。核心规则写成不可跳过的顺序：

```markdown
1. 打开工作台时调用 list_interview_calendar_tasks。
2. show_widget 只展示工具返回字段；按钮只发送 round_id。
3. 收到固定前缀后先重读列表状态，再调用 prepare_interview_calendar。
4. 调用 wecom-cli identity whoami；身份不等于 current_user_wecom_userid 时停止并回写 failed。
5. 已绑定需求人直接使用返回的 wecom_userid；未绑定者按 name 搜索，并用 email 精确筛成唯一结果。
6. 将当前授权人和全部需求人一起查询目标时段忙闲。
7. 无冲突时创建；有冲突时只询问“坚持这个时间 / 换一个时间”，等待用户选择。
8. 创建成功后先保存 schedule_id，只重试 record 回写，不再次 create。
9. 创建明确失败回写 failed；结果无法确认回写 uncertain。
```

- [ ] **Step 2: 构造原生工作台 widget**

widget 使用稳定卡片尺寸和状态筛选；HTML 对所有业务字段做文本转义，不将工具返回值拼进可执行脚本。按钮行为固定：

```html
<button type="button" data-round-id="${escapeAttribute(task.round_id)}">创建日程</button>
<script>
  document.addEventListener("click", (event) => {
    const button = event.target.closest("button[data-round-id]");
    if (!button || button.disabled) return;
    window.sendPrompt(
      "[拾光HR创建面试日程]" + JSON.stringify({ round_id: button.dataset.roundId })
    );
  });
</script>
```

只有 `not_requested`、`queued`、`failed` 可点击；`sending`、`success`、`uncertain`、`cancelled` 禁用按钮并展示可读状态。

- [ ] **Step 3: 按企业微信技能规范处理身份、联系人和忙闲**

技能引用本机已存在的 `wecom-unified` 日程规则，不复制或猜测 CLI 参数。关键约束：

- `identity whoami` 的 `userid` 只在内部比较，不显示给用户。
- 未绑定需求人按姓名搜索后，用 freeaihr 返回邮箱做大小写不敏感的完整相等匹配；0 或多条都停止。
- `attendees` 只传需求人的 `userid` 对象数组；当前授权人作为组织者，不重复加入参与人。
- 忙闲查询包含当前授权人和全部需求人，时间严格使用 prepare 返回值。
- 创建参数的 subject、description、begin/end、location 只来自 prepare；不采用 widget 中的同名显示字段。
- 创建成功取得日程标识后立即调用回写；回写失败时保存会话内的标识并只重试回写。

- [ ] **Step 4: 同步无凭据技能文件**

确认仓库技能源不含 `sghr_mcp_`、Bearer 值或真实人员 ID 后，将同一内容同步到 `~/.workbuddy/skills/shiguang-hr-workbench/SKILL.md`。不要读取或修改 `~/.workbuddy/mcp.json`。

- [ ] **Step 5: 技能静态检查**

Run: `rg -n "sghr_mcp_|Authorization: Bearer|wo[A-Za-z0-9_-]+" integrations/workbuddy/shiguang-hr-workbench ~/.workbuddy/skills/shiguang-hr-workbench`

Expected: 无真实凭据或真实内部标识命中；文档中的字段名说明可以保留，示例值必须是占位符。

Run: `diff -u integrations/workbuddy/shiguang-hr-workbench/SKILL.md ~/.workbuddy/skills/shiguang-hr-workbench/SKILL.md`

Expected: 无差异。

---

### Task 8: 集成验证与人工接入边界

**Owner:** 主代理。重新读取全部真实 diff 和 DSH 验证输出后执行，不以 DSH 完成声明代替验收。

**Files:**

- Verify only: 本计划涉及的所有文件。

**Interfaces:**

- 只读/本地验证，不创建真实企微日程。
- WorkBuddy MCP 凭据注册由用户在 UI 手工完成，或在后续明确授权后执行。

- [ ] **Step 1: 后端定向回归**

Run: `cd backend && pytest tests/test_mcp_tokens.py tests/test_interview_calendar.py tests/test_mcp_server.py tests/test_round_notification.py tests/test_wecom.py tests/test_smtp.py -q`

Expected: 全部通过；旧企微群机器人和 SMTP 测试无回归。

- [ ] **Step 2: 后端静态检查**

Run: `cd backend && ruff check app/domain/models.py app/infra/mcp_tokens.py app/services/mcp_tokens.py app/services/interview_calendar.py app/api/mcp_tokens.py app/mcp app/api/recruitment.py app/workers/tasks/round_notification.py app/main.py tests/test_mcp_tokens.py tests/test_interview_calendar.py tests/test_mcp_server.py tests/test_round_notification.py`

Expected: 无 lint 错误。

- [ ] **Step 3: 前端静态检查**

Run: `cd frontend && npm run typecheck`

Expected: 通过。

Run: `cd frontend && npm run lint -- src/pages/WeComSettings.tsx src/pages/TalentDetail.tsx`

Expected: 通过或明确记录项目脚本不支持文件参数；不运行 `npm run build`。

- [ ] **Step 4: MCP 无外部写入烟测**

使用测试数据库创建个人令牌和测试排期，通过 SDK 客户端执行：

1. `initialize`
2. `tools/list`
3. `list_interview_calendar_tasks`
4. `prepare_interview_calendar`
5. 用模拟 schedule id 调 `record_interview_calendar_result(success)`
6. 再次 `prepare_interview_calendar`，确认 `already_created=True`

Expected: 状态依次为 `not_requested -> sending -> success`，不调用 `wecom-cli`，不产生真实企微写入。

- [ ] **Step 5: WorkBuddy 本机能力只读检查**

Run: `wecom-cli --version`

Expected: `>=1.1.0`。

Run: `wecom-cli auth show --status`

Expected: `authorized`；只报告状态，不输出凭据。

在 WorkBuddy 中加载技能并使用测试工具响应验证 `show_widget` 能渲染卡片、按钮只回传固定前缀和 `round_id`。身份不匹配场景必须在调用日程创建前停止。

- [ ] **Step 6: 用户手工注册 MCP 连接**

在 freeaihr 设置页生成一次性个人令牌后，由用户在 WorkBuddy 的 MCP 连接界面填写：

- URL: 当前 freeaihr 实际可访问地址加 `/api/mcp/`。
- Authorization: Bearer 个人令牌。

此步骤不由代码自动完成，不读取或修改 `~/.workbuddy/mcp.json`。注册后只调用 `tools/list` 和待办列表做连通检查，不创建日程。

- [ ] **Step 7: 最终工作区和差异核对**

Run: `git status --short`

Expected: 只新增/修改计划列出的文件以及用户原有改动；不出现凭据文件、构建产物或依赖缓存。

Run: `git diff --check`

Expected: 无空白错误。

最终交付分别报告：代码测试结果、MCP 协议结果、WorkBuddy widget 结果、企微 CLI 授权状态，以及“真实企业微信日程创建未执行”。

---

## 执行顺序和检查点

1. Task 1-2 先建立数据和独立认证边界；检查点是令牌不可恢复、不可跨用户/租户使用。
2. Task 3 建立不依赖 MCP 传输的业务状态机；检查点是权限、组织范围和幂等测试全部通过。
3. Task 4 再暴露 MCP；检查点是协议工具发现和 Bearer 鉴权通过。
4. Task 5 切断旧日程创建链路；检查点是邮件/群通知无回归，历史来源取消不误用凭据。
5. Task 6-7 完成 freeaihr 设置页和 WorkBuddy 工作台；检查点是无凭据进入源码或技能。
6. Task 8 做无外部写入的集成验证；真实企微创建留到用户指定测试排期并再次授权后。

## 计划自检

- Spec coverage: 三个 MCP 工具、个人令牌、租户/组织权限、企微身份一致性、需求人解析、忙闲、状态机、历史来源、通知保留、设置页和 WorkBuddy widget 均有对应任务。
- Placeholder scan: 没有 `TBD`、`TODO` 或“以后再处理”类占位步骤；首版明确排除自动改期、自动取消和真实外部写入。
- Type consistency: `round_id`、`operation_id`、`result_status`、`schedule_id`、`resolved_owners` 在业务服务、MCP 工具和 WorkBuddy 技能中命名一致。
- Security review: JWT 未变；令牌摘要存储；header/token 不入日志；widget 不信任业务字段；企业微信内部标识不出现在用户文案。
- Existing changes: 计划基于当前 `main` 的未提交工作区继续，不覆盖 `0033`、`round_notification.py` 及其他已有改动。
