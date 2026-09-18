---
name: shiguang-hr-workbench
description: 当用户要求打开拾光招聘工作台、拾光HR工作台、查看今日面试、查看待创建面试日程、为面试创建企业微信日程，或消息以“[拾光HR创建面试日程]”开头时使用。通过 freeaihr MCP 读取今日排期，并用当前 WorkBuddy 已授权的企业微信身份创建日程。
version: 1.1.0
display_name: "拾光招聘工作台"
visibility: "private"
agent_created: true
---

# 拾光招聘工作台

## 目标

用 freeaihr 提供的真实排期和权限数据展示今日全部面试。用户点击创建后，使用当前 WorkBuddy 已授权的企业微信身份创建面试日程，并把结果回写 freeaihr。

本技能不保存 MCP 令牌，不读取或修改 `~/.workbuddy/mcp.json`，也不使用企业微信自建应用的 Secret。

## 依赖

- 已连接一个同时暴露以下工具的 freeaihr MCP：
  - `list_interview_calendar_tasks`
  - `prepare_interview_calendar`
  - `record_interview_calendar_result`
- WorkBuddy 提供 `show_widget`。
- 本机已安装 `wecom-unified` 技能及 `wecom-cli >= 1.1.0`。

找不到上述 MCP 工具时停止，并提示用户先在 WorkBuddy 中配置 freeaihr MCP 连接。不得搜索、读取或打印本机 MCP 配置和个人令牌。

## 触发规则

以下意图直接打开工作台：

- “打开拾光招聘工作台”
- “打开拾光HR工作台”
- “查看今日面试”
- “查看待创建面试日程”
- “看看面试日程任务”

消息以 `[拾光HR创建面试日程]` 开头时进入创建流程。前缀后的 JSON 必须恰好是只含字符串 `round_id` 的对象；结构不符时停止，不猜测或补字段。

## 打开工作台

1. 用 WorkBuddy 当前运行环境执行等价 JavaScript，读取 IANA 系统时区并计算本地今日零点和明日零点对应的 UTC 边界：

```javascript
const now = new Date();
const start = new Date(now.getFullYear(), now.getMonth(), now.getDate());
const end = new Date(now.getFullYear(), now.getMonth(), now.getDate() + 1);
console.log(JSON.stringify({
  time_zone: Intl.DateTimeFormat().resolvedOptions().timeZone,
  scheduled_from: start.toISOString(),
  scheduled_before: end.toISOString(),
}));
```

2. `time_zone` 为空、边界不是有效 ISO 时间或结束时间不晚于开始时间时停止，提示无法确定系统时区；禁止猜测时区。
3. 调用 `list_interview_calendar_tasks`：

```json
{
  "statuses": ["not_requested", "queued", "failed", "uncertain", "sending", "success"],
  "scheduled_from": "<本地今日零点对应的 UTC ISO 时间>",
  "scheduled_before": "<本地明日零点对应的 UTC ISO 时间>",
  "limit": 100
}
```

4. 按 `scheduled_at` 升序展示工具返回的候选人姓名、岗位、轮次、起止时间、地点、需求人可读信息和日程状态；所有时间按第 1 步取得的同一系统时区显示。
5. 使用 `show_widget` 渲染工作台。所有业务字段必须通过 `createElement`、`textContent` 和 `dataset` 写入 DOM，不得把业务返回值拼进 HTML、属性字符串或可执行脚本。
6. 按钮只携带 `round_id`，不得携带或回传候选人、时间、需求人、主题等业务字段。
7. 只有 `not_requested`、`queued`、`failed` 可创建；`sending`、`success`、`uncertain`、`cancelled` 必须禁用按钮。

状态文案固定为：

| 状态 | 文案 | 按钮 |
|---|---|---|
| `not_requested` | 待创建 | 可用 |
| `queued` | 待创建 | 可用 |
| `failed` | 创建失败，可重试 | 可用 |
| `sending` | 创建中 | 禁用 |
| `success` | 已创建 | 禁用 |
| `uncertain` | 结果需核对 | 禁用 |
| `cancelled` | 已取消 | 禁用 |

### Widget 固定结构

Widget 必须直接呈现工作台，不增加欢迎语、功能说明或使用教程。使用白色背景、深灰正文、灰色分隔线，绿色表示正常/已创建，琥珀色表示待处理，红色表示异常；圆角不超过 `8px`，不得使用渐变、装饰性背景、嵌套卡片和大面积留白。

顶栏、指标、筛选和时间轴按以下固定结构生成：

```html
<main class="workbench">
  <header class="workbench-header">
    <div>
      <p class="brand">拾光招聘工作台</p>
      <h1>今天的招聘节奏</h1>
      <time id="local-date"></time>
    </div>
    <button id="refresh" class="icon-button" title="刷新" aria-label="刷新">↻</button>
  </header>
  <section id="metrics" class="metrics" aria-label="今日面试统计"></section>
  <nav id="filters" class="filters" aria-label="查看范围"></nav>
  <section id="timeline" class="timeline" aria-live="polite"></section>
</main>
<script type="application/json" id="task-data">SAFE_JSON</script>
```

固定布局要求：

- 顶栏紧凑显示品牌、标题、本地日期和右侧刷新图标按钮；刷新按钮只发送“打开拾光招聘工作台”。
- 指标区固定三列：今日面试为全部任务数；待创建日程为 `not_requested + queued`；异常需处理为 `failed + uncertain`。
- 筛选固定为“今日全部”“待操作”“异常”“已创建”；待操作是 `not_requested + queued + failed`，异常是 `failed + uncertain`，已创建是 `success`。
- 时间轴每行使用稳定的 `72px minmax(0, 1fr) auto` 网格：左侧为本地开始时间和结束时间，中间为候选人、岗位、轮次、地点、需求人，右侧为状态和操作按钮。
- 候选人姓名是每行主标题，岗位和轮次位于次行；缺少地点时显示“地点待确认”，需求人只展示姓名。
- 窄屏时每行改为单列，时间、信息、状态和按钮依次换行；任何文本都可换行且不得与按钮重叠。
- 只有 `not_requested`、`queued`、`failed` 显示可用的“创建日程”按钮；其他状态只显示状态，不渲染无效按钮。
- 数组为空时隐藏指标区和筛选区，时间轴仅显示居中的“今天暂无面试安排”，不得保留零值指标、空框或大块最小高度。

`SAFE_JSON` 必须由 `JSON.stringify(tasks)` 生成，并把 `<`、`>`、`&` 分别替换成 `\u003c`、`\u003e`、`\u0026` 后再放入 `script[type=application/json]`。脚本只通过 DOM API 构造指标、筛选和时间轴；筛选只改变展示，不修改任务数组。

操作按钮必须写入 `button.dataset.roundId = task.round_id`。点击时只发送：

```javascript
window.sendPrompt(
  "[拾光HR创建面试日程]" + JSON.stringify({ round_id: button.dataset.roundId })
);
```

## 创建日程

以下步骤不可跳过或换序。

### 1. 重读状态并准备操作

1. 用 `list_interview_calendar_tasks` 重读服务端状态，必须复用打开当前工作台时的 `statuses`、`scheduled_from`、`scheduled_before` 和 `limit=100`，只按按钮中的 `round_id` 精确定位任务，不信任 widget 的其他显示数据。
2. 找不到唯一匹配任务时停止创建，并发送“打开拾光招聘工作台”刷新；不得跳过重读或直接使用旧卡片继续。
3. `success`、`sending`、`uncertain`、`cancelled` 时停止创建并展示当前可读状态。
4. 调用 `prepare_interview_calendar(round_id)`。
5. 返回 `already_created=true` 时停止，不调用企业微信创建。
6. 后续日程主题、描述、起止时间、地点、登录人和需求人信息全部只使用 prepare 返回值。

prepare 的起止时间是带 `Z` 的 UTC 时刻。传给企微 CLI 前必须先解析为 UTC，再转换成 WorkBuddy 所在系统的业务时区，最后格式化成 `YYYY-MM-DD HH:mm:ss` 墙上时间；禁止直接删除 `Z` 或把 UTC 数字原样当成本地时间。工作台展示、忙闲查询和创建必须复用同一组转换结果。系统时区无法确定时停止并回写 `failed`，不得猜时区。

### 2. 检查企业微信能力和当前身份

创建前完整读取本机以下规范，不凭记忆拼 CLI 参数：

- `~/.workbuddy/skills/wecom-unified/SKILL.md`
- `~/.workbuddy/skills/wecom-unified/references/wecomcli-contact.md`
- `~/.workbuddy/skills/wecom-unified/references/wecomcli-calendar.md`
- `~/.workbuddy/skills/wecom-unified/references/wecomcli-calendar-create.md`
- `~/.workbuddy/skills/wecom-unified/references/wecomcli-calendar-freebusy.md`

然后执行只读前置检查：

1. `wecom-cli --version` 必须不低于 `1.1.0`。
2. `wecom-cli auth show --status` 必须返回 `authorized`。
3. 调用 `wecom-cli identity whoami`，将返回的 `userid` 与 prepare 的 `current_user_wecom_userid` 完整比较。

CLI 缺失、版本不足或未授权时停止并回写 `failed`；不得自动安装、初始化授权或输出凭据。身份不一致时立即停止并回写 `failed`，错误摘要使用“当前企业微信授权身份与 freeaihr 绑定不一致”。任何面向用户的文字都不得显示 `userid`。

### 3. 解析岗位需求人

对 prepare 返回的每位需求人逐一处理：

- 已有 `wecom_userid`：直接内部使用，不再搜索。
- 没有 `wecom_userid`：必须同时有姓名和邮箱；按姓名调用通讯录搜索，再对返回邮箱做去空格、大小写不敏感的完整相等匹配。
- 邮箱唯一匹配：内部使用该成员 `userid`，并把 `{owner_id, wecom_userid}` 放入本次 `resolved_owners`。
- 缺少邮箱、0 个匹配或多个匹配：停止，不让用户凭姓名猜人，并回写 `failed`。

不得覆盖已绑定需求人的账号，也不得把不属于当前岗位的人员写回 freeaihr。

### 4. 查询忙闲

1. 查询对象必须包含当前授权人和全部需求人；去重后按 `[{"userid": "..."}]` 对象数组传入。
2. 查询窗口严格使用 prepare 返回并按上述规则转换后的开始和结束时间，不改变对应时刻。
3. `min_duration_minutes` 使用本次面试完整时长，至少为 1 分钟。
4. 只有返回的空闲时段完整覆盖目标区间，且 `available_count == total_count` 时，才视为无冲突。

有冲突时只询问：`该时间段存在日程冲突，如何处理？（请回复：坚持这个时间 / 换一个时间）`

- 用户选择“坚持这个时间”：继续使用 prepare 返回的原时间创建。
- 用户选择“换一个时间”：调用结果回写工具记录 `failed`，摘要为“用户选择更换时间，请先在 freeaihr 修改排期”，本技能不自动改期。

等待用户选择期间不得创建。操作超过服务端时限后不得自动重试 prepare；重新读取到 `uncertain` 时停止并提示人工核对。

### 5. 创建企业微信日程

按 `wecom-unified` 当前日程创建规范调用 `wecom-cli calendar schedules create`：

- `subject`、`description`、`begin_time`、`end_time`、`location` 只来自 prepare。
- `attendees` 只包含岗位需求人的 `userid` 对象数组。
- 当前授权人是组织者，不得重复加入 `attendees`。
- 候选人绝不加入 `attendees`，只允许出现在主题和描述中。
- 首版不预订会议室；prepare 的 `location` 仅作为现有排期的文本地点，不推导或编造 `meeting_room_id`。
- 不创建在线会议、不增加未要求的提醒、不修改时间。

所有 CLI JSON 参数必须用结构化序列化生成，禁止把业务文本直接拼进 shell 命令。最终用户回复不得显示 `userid`、`schedule_id`、`round_id` 或其他内部 ID。

### 6. 回写结果

- 创建成功并取得日程标识：立即调用 `record_interview_calendar_result`，传入 `success`、当前 `operation_id`、日程标识和本次新解析的 `resolved_owners`。
- 企业微信明确拒绝创建：回写 `failed`，只传可读摘要，不传原始响应、命令、堆栈或内部 ID。
- 企业微信请求超时、连接中断或无法判断是否已经创建：回写 `uncertain`，绝不再次调用 create。
- 创建成功但 freeaihr 回写失败：在当前会话中保留日程标识，只重试结果回写；绝不再次创建日程。

回写 `success` 后重新调用列表工具刷新工作台。成功反馈只展示主题、时间和需求人姓名，不展示任何内部 ID。

## 幂等和停止条件

- 任意重试前先读 freeaihr 状态。
- `success`、有效 `sending`、`uncertain` 均禁止再次创建。
- 只有服务端允许的 `not_requested`、`queued`、`failed` 才能进入 prepare。
- MCP 工具、CLI 返回或本技能规范发生冲突时停止，不猜字段、不调用相似工具兜底。
- 错误回写只保留最多一条可读业务摘要，不包含令牌、Authorization header、企业微信原始响应或人员内部标识。
