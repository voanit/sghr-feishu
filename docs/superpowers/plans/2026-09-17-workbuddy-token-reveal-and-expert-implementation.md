# WorkBuddy 令牌查看与专家封装 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让当前登录用户在刷新页面后仍能主动查看自己的有效 MCP 个人令牌，并把现有拾光 HR 工作台技能封装成 WorkBuddy 可搜索专家。

**Architecture:** MCP 认证继续只比较 SHA-256 摘要；新令牌额外使用现有 Fernet 工具保存密文，独立查看接口在网页登录、用户、租户和令牌状态校验后按需解密。前端只在内存中保存当前展开的明文。WorkBuddy 专家只包装仓库内现有技能，不内置连接地址或凭据。

**Tech Stack:** Python 3.11、FastAPI、SQLAlchemy 2、Alembic、pytest、React 18、TypeScript、TanStack Query、lucide-react、WorkBuddy expert plugin。

## Global Constraints

- MCP 请求不依赖拾光 HR 网页登录态，必须携带 `Authorization: Bearer <个人令牌>`。
- 生成、查看和撤销个人令牌必须通过拾光 HR 的当前网页登录鉴权。
- `token_hash` 继续作为 MCP 认证的唯一比较字段；认证过程不解密 `token_encrypted`。
- 令牌密文只使用现有 `app.infra.crypto.encrypt/decrypt`，不新增加密实现或依赖。
- 查看接口只允许当前 `user_id` 和 `tenant_id` 所属的未撤销、未过期令牌；跨用户和跨租户统一返回 404。
- 历史 `token_encrypted IS NULL` 令牌不可恢复，返回 409 并提示撤销后重新生成。
- 解密失败返回 409，不把密文、密钥或底层异常返回前端。
- 前端不把明文写入 React Query 缓存、Local Storage、Session Storage、URL 或日志。
- 不读取或修改 `~/.workbuddy/mcp.json`，专家插件不包含 MCP URL、令牌或真实人员标识。
- 不执行真实企业微信日程创建、数据库迁移、编译/打包、Git 写入或生产部署。

---

### Task 1: MCP 令牌加密保存与本人查看

**Files:**

- Modify: `backend/app/domain/models.py`
- Create: `backend/alembic/versions/0035_mcp_token_encrypted.py`
- Modify: `backend/app/services/mcp_tokens.py`
- Modify: `backend/app/api/mcp_tokens.py`
- Modify: `backend/tests/test_mcp_tokens.py`

**Interfaces:**

- Produces: `McpPersonalToken.token_encrypted: str | None`。
- Produces: `get_personal_token_secret(db: Session, user: User, token_id: str) -> str`，不存在时抛 `McpTokenNotFoundError`，不可查看时抛 `McpTokenSecretUnavailableError`。
- HTTP: `GET /api/mcp-tokens/{token_id}/secret -> {"token": string}`。

- [x] **Step 1: 写失败测试**

更新 schema 断言以包含 `token_encrypted`，并在现有服务/API 测试中增加以下行为：

```python
assert row.token_encrypted is not None
assert plaintext not in row.token_encrypted
assert get_personal_token_secret(db, user, row.id) == plaintext

revealed = client.get(f"/api/mcp-tokens/{token_id}/secret")
assert revealed.status_code == 200
assert revealed.json() == {"token": plaintext}
```

同一测试必须覆盖：同租户其他用户返回 404、已撤销和已过期令牌返回 409、`token_encrypted=None` 的历史令牌返回 409，且任何错误响应都不包含摘要或密文。

- [ ] **Step 2: 运行测试确认按预期失败**（本轮接续时未重新复现 RED 阶段）

Run: `cd backend && pytest tests/test_mcp_tokens.py -q`

Expected: FAIL，缺少 `token_encrypted`、查看服务或查看路由；不是导入或测试夹具错误。

- [x] **Step 3: 增加模型和迁移**

模型增加可空字段并说明摘要和密文的职责不同：

```python
token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
# 摘要用于 MCP 认证；密文只允许令牌所属用户登录设置页后主动查看。
token_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
```

迁移使用 `revision = "0035"`、`down_revision = "0034"`：

```python
def upgrade() -> None:
    op.add_column("mcp_personal_tokens", sa.Column("token_encrypted", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("mcp_personal_tokens", "token_encrypted")
```

- [x] **Step 4: 实现最小服务逻辑**

创建令牌时同时写摘要和密文；MCP 认证函数保持只查询摘要。查看函数先按 `id + user_id + tenant_id` 取行，再校验撤销、过期、历史密文和解密结果：

```python
class McpTokenNotFoundError(LookupError):
    pass


class McpTokenSecretUnavailableError(ValueError):
    pass


def get_personal_token_secret(db: Session, user: User, token_id: str) -> str:
    row = db.scalar(
        select(McpPersonalToken).where(
            McpPersonalToken.id == token_id,
            McpPersonalToken.user_id == user.id,
            McpPersonalToken.tenant_id == user.tenant_id,
        )
    )
    if row is None:
        raise McpTokenNotFoundError("令牌不存在")
    if row.revoked_at is not None or (
        row.expires_at is not None and row.expires_at <= _utcnow_naive()
    ):
        raise McpTokenSecretUnavailableError("已撤销或已过期的令牌无法查看")
    if not row.token_encrypted:
        raise McpTokenSecretUnavailableError("历史令牌无法查看，请撤销后重新生成")
    plaintext = decrypt(row.token_encrypted)
    if plaintext is None:
        raise McpTokenSecretUnavailableError("令牌暂时无法解密，请检查服务加密密钥")
    return plaintext
```

- [x] **Step 5: 增加登录鉴权查看接口**

```python
class McpTokenSecretOut(BaseModel):
    token: str


@router.get("/{token_id}/secret", response_model=McpTokenSecretOut)
def reveal_token(token_id: str, db: DbDep, current: CurrentUserDep) -> McpTokenSecretOut:
    try:
        return McpTokenSecretOut(token=get_personal_token_secret(db, current, token_id))
    except McpTokenNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except McpTokenSecretUnavailableError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
```

- [x] **Step 6: 运行后端验证**

Run: `cd backend && pytest tests/test_mcp_tokens.py -q`

Expected: 全部通过。

Run: `cd backend && ruff check app/domain/models.py alembic/versions/0035_mcp_token_encrypted.py app/services/mcp_tokens.py app/api/mcp_tokens.py tests/test_mcp_tokens.py`

Expected: 无 lint 错误。

---

### Task 2: 设置页配置说明与刷新后查看

**Files:**

- Modify: `frontend/src/pages/WeComSettings.tsx`

**Interfaces:**

- Consumes: `GET /api/mcp-tokens/{token_id}/secret -> { token: string }`。
- Produces: 每个有效令牌独立的查看、复制、收起 UI；页面刷新后可重新请求。

- [x] **Step 1: 增加最小内存状态和请求**

不增加前端测试文件。增加 `Eye`、`EyeOff` 图标、当前展开令牌 ID 和明文状态；请求直接由 mutation 返回，不写 query cache：

```typescript
type McpTokenSecret = { token: string };

const [visibleToken, setVisibleToken] = useState<{ id: string; token: string } | null>(null);

const revealMcpToken = useMutation({
  mutationFn: (id: string) =>
    fetchJSON<McpTokenSecret>(`/api/mcp-tokens/${id}/secret`),
  onSuccess: (result, id) => setVisibleToken({ id, token: result.token }),
  onError: (error: unknown) =>
    setFeedback({ ok: false, message: errorMessage(error, "查看个人令牌失败"), scope: "token" }),
});
```

撤销当前展开令牌后立即清理 `visibleToken`。复制函数接收要复制的字符串，供新生成区域和列表展开区域复用。

- [x] **Step 2: 修改配置说明**

在“WorkBuddy 个人接入”标题下展示：

- 完整 MCP 地址：`${window.location.origin}/api/mcp/`；
- 认证方式：Bearer 个人令牌；
- WorkBuddy 调用无需登录拾光 HR，生成、查看和撤销令牌仍需登录；
- 在 WorkBuddy 搜索“拾光HR个人工作台”专家；
- 当 `window.location.protocol === "http:"` 时显示“HTTP 仅用于临时联调，正式使用请配置 HTTPS”。

- [x] **Step 3: 增加查看、复制和收起界面**

新生成区域文案改为“可稍后在下方重新查看”，关闭只清理组件内明文。有效令牌行增加眼睛图标按钮；点击后调用查看接口，成功后在该行下方展示明文和复制按钮，再次点击 `EyeOff` 收起。已撤销令牌不显示查看按钮。

请求中的令牌行显示 `Loader2`，其他行尺寸保持稳定。接口返回 409 时直接展示后端的历史令牌提示，不增加字段猜测或前端兼容映射。

- [x] **Step 4: 运行前端静态验证**

Run: `cd frontend && npm run typecheck`

Expected: 通过。该命令只做 TypeScript 检查，不执行 `npm run build`。

Run: `cd frontend && npm run lint -- src/pages/WeComSettings.tsx`

Expected: 通过；若脚本不支持文件参数，记录真实错误后运行 `npx eslint src/pages/WeComSettings.tsx`。

---

### Task 3: “拾光HR个人工作台”专家插件

**Files:**

- Create: `/Users/lixiaowei/.workbuddy/plugins/marketplaces/my-experts/plugins/shiguang-hr-workbench-expert/.codebuddy-plugin/plugin.json`
- Create: `/Users/lixiaowei/.workbuddy/plugins/marketplaces/my-experts/plugins/shiguang-hr-workbench-expert/agents/shiguang-hr-workbench-expert.md`
- Create: `/Users/lixiaowei/.workbuddy/plugins/marketplaces/my-experts/plugins/shiguang-hr-workbench-expert/README.md`
- Create: `/Users/lixiaowei/.workbuddy/plugins/marketplaces/my-experts/plugins/shiguang-hr-workbench-expert/skills/shiguang-hr-workbench/SKILL.md` as a copy of `integrations/workbuddy/shiguang-hr-workbench/SKILL.md`
- Modify: `/Users/lixiaowei/.workbuddy/plugins/marketplaces/my-experts/.codebuddy-plugin/marketplace.json`
- Create: `/Users/lixiaowei/.workbuddy/plugins/cache/my-experts/shiguang-hr-workbench-expert/1.0.0/` as the installed cache copy

**Interfaces:**

- Expert ID: `shiguang-hr-workbench-expert`。
- Agent ID: `shiguang-hr-workbench-expert`。
- Display name: `拾光HR个人工作台`。
- Bound skill: `shiguang-hr-workbench`。

- [x] **Step 1: 按 WorkBuddy 插件规范创建专家源**

清单版本使用 `1.0.0`，`expertType` 使用 `agent`，并将搜索词写入描述和 tags：面试日程、候选人排期、企业微信日程、WorkBuddy。Agent frontmatter 只绑定 `shiguang-hr-workbench`，正文要求先检查 MCP 工具是否存在，再按技能规定执行；不自行读取本机配置。

- [x] **Step 2: 注册市场并同步安装缓存**

向 `marketplace.json.plugins` 追加唯一的 `shiguang-hr-workbench-expert` 条目，不改动现有专家顺序和内容。将源目录同步为缓存版本 `1.0.0`，缓存内容与源一致；`.in_use` 由 WorkBuddy 自己管理，不手工伪造。

- [x] **Step 3: 校验结构、注册和敏感信息**

Run: `python3 -m json.tool <plugin.json>` 和 `python3 -m json.tool <marketplace.json>`。

Expected: 两个 JSON 均合法。

Run: `diff -ru --exclude=.in_use <source-plugin-dir> <cache-plugin-dir>`。

Expected: 无差异。

Run: `rg -n "sghr_mcp_[A-Za-z0-9_-]+|Authorization: Bearer [A-Za-z0-9_-]+|101\\.201\\.232\\.190" <source-plugin-dir> <cache-plugin-dir>`。

Expected: 无真实令牌、Bearer 值或固定服务器地址命中。

---

### Task 4: 集成复核

**Files:**

- Verify only: 本计划涉及的仓库文件、专家源和缓存。

- [ ] **Step 1: 定向回归**（MCP/日程测试中 25 项通过；通知测试因本机无法解析 PostgreSQL 主机 `postgres` 而阻塞）

Run: `cd backend && pytest tests/test_mcp_tokens.py tests/test_mcp_server.py -q`

Expected: 全部通过，MCP Bearer 鉴权仍只使用摘要。

Run: `cd frontend && npm run typecheck && npx eslint src/pages/WeComSettings.tsx`

Expected: 全部通过；不执行打包。

- [x] **Step 2: 工作区和安全核对**

Run: `git status --short`、`git diff --check`、`git diff --stat`。

Expected: 只出现设计、计划和本功能代码改动，无凭据、构建产物或依赖缓存。

确认没有读取或修改 `~/.workbuddy/mcp.json`，没有执行数据库迁移、真实日程创建、Git 写入或生产部署。

## 计划自检

- Spec coverage: 刷新后查看、登录边界、旧令牌处理、配置说明和专家搜索均有对应任务。
- Placeholder scan: 无 `TBD`、`TODO`、猜测字段或待定接口。
- Type consistency: 后端固定返回 `{token: str}`，前端固定消费 `{token: string}`；路由统一为 `/api/mcp-tokens/{id}/secret`。
- Security: MCP 认证不解密；网页查看严格绑定用户与租户；明文不持久化到浏览器；专家不含连接凭据。
