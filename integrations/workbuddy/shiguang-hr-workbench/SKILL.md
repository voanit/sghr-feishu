---
name: shiguang-hr-workbench
description: 当用户要求打开拾光招聘工作台、查询招聘总览、候选人、岗位、全部或历史面试、查看今日面试、安排或改期面试、创建企业微信日程，或发送面试邀请及 Offer 邮件时使用。
version: 2.3.0
display_name: "拾光招聘工作台"
visibility: "private"
agent_created: true
---

# 拾光招聘工作台

## 目标

直接打开 freeaihr MCP 提供的固定工作台。页面自行读取排期，支持全部、今日、自选日期、状态筛选、分页、统计和刷新；历史包含已取消的已排期面试。创建日程时使用当前 WorkBuddy 已授权的企业微信身份，并把结果回写 freeaihr。

本技能不保存 MCP 令牌，不读取或修改 `~/.workbuddy/mcp.json`，也不使用企业微信自建应用的 Secret。

## 依赖

- 已连接的 freeaihr MCP 提供 `open_recruitment_workbench`、`get_recruitment_overview`、`list_candidates`、`get_candidate_detail`、`list_positions`、`schedule_interview_round`、`preview_interview_invite`、`confirm_interview_invite`、`preview_offer`、`confirm_offer`、`get_interview_calendar_task`、`prepare_interview_calendar`、`record_interview_calendar_result`。
- WorkBuddy 支持 MCP Apps 的固定页面展开。
- 创建日程时需要本机 `wecom-unified` 技能及 `wecom-cli >= 1.1.0`。

每次业务操作开始时，先用 `ToolSearch` 即时检索本次需要的准确工具名；这会读取当前 MCP 工具清单。第一次未找到时再检索一次，仍未找到才提示 freeaihr 服务尚未暴露该工具。不要让用户断开重连 MCP 或重启 WorkBuddy，也不得读取本机 MCP 配置或寻找个人令牌。仅查看工作台不检查企微 CLI，不要求先绑定企微。

## 打开工作台

调用 `open_recruitment_workbench`，由 WorkBuddy 自动展开关联的 MCP App：

- 默认或“全部”“历史”：`{"period":"all","status_filter":"all"}`。
- 明确“今日”：`{"period":"today","status_filter":"all"}`。
- “待操作”：`status_filter="pending"`；“异常”：`"attention"`；“已创建”：`"success"`；“创建中”：`"sending"`；“已取消”：`"cancelled"`。没有明确今日时 `period="all"`。
- 自选历史日期在页面的“日期范围”中选择；结束日期当天包含在内。

打开后直接呈现工作台，不再生成 HTML、不调用 `show_widget`、不让模型计算日期或统计，不重复输出列表。页面通过同一 MCP 连接读取只读资源；筛选、翻页、刷新均不触发 AI。

固定页面通过 `callServerTool` 直接读取招聘数据：

- `get_recruitment_overview`：默认全历史；选择今日或日期范围时传入页面计算出的带时区边界。候选人数、岗位数、AI 面试数、待排期数和招聘漏斗必须使用工具返回值，不由模型自行计数。
- `list_candidates`：使用接口定义的 `keyword`、`job_id`、`recruitment_status`、`interview_status`、`limit`、`offset`；不得猜测别名。候选人联系方式按当前业务规则返回完整值。
- `get_candidate_detail`：页面只传 `candidate_id`，详情中的联系方式、简历、标签、应聘岗位、面试排期与 Offer 均以工具本次返回为准。
- `list_positions`：使用 `status`、`keyword`、`limit`、`offset` 获取岗位及招聘状态。

用户在对话中查询同类数据时同样调用上述工具。候选人同名时先通过列表和岗位等信息让用户确定 `candidate_id`，不得凭姓名猜人。

若宿主只返回文字而没有展开页面，提示当前宿主尚未成功渲染 MCP App；不要把工具成功返回等同于页面已显示，也不要生成替代页面。

## 创建入口

用户要求安排或改期候选人面试时：

1. 先用 `ToolSearch` 检索 `list_candidates`、`get_candidate_detail`、`schedule_interview_round` 和后续日历工具，再确认唯一候选人与岗位。
2. 调用 `schedule_interview_round` 时只传必填字段和用户实际提供的非空选填字段；未选择的 `group_id`、地点、会议号、会议链接和通知邮箱必须省略，禁止传 `null` 或空字符串。
3. 工具返回 `action="created"`、`"existing"` 或 `"rescheduled"` 时，都继续使用返回的 `round_id` 进入下面的创建日程流程。用户已经明确说“重新安排”或“改期”并给出时间时，不再询问是否要改期。
4. 首次返回“已有轮次”时，不得直接向用户宣告失败。立即调用 `get_candidate_detail(candidate_id)`，按准确的 `job_id + stage` 检查 `schedule_history`，然后省略全部空选填字段重试 `schedule_interview_round` 一次。重试仍失败时才停止并展示工具的实际错误；不得自行改写为“系统拒绝重复创建”。

消息以 `[拾光HR创建面试日程]` 开头时进入以下创建流程。前缀后的 JSON 必须恰好是只含字符串 `round_id` 的对象；结构不符时停止，不猜测或补字段。网页只回传轮次 ID，任何显示数据都不能作为创建依据。

## 创建日程

以下步骤不可跳过或换序。

### 1. 重读状态并准备操作

1. 用 `get_interview_calendar_task(round_id)` 按轮次精确重读服务端状态，不受工作台日期、页码或旧列表 100 条上限影响；不信任页面其他显示数据。
2. 找不到或无权读取任务时停止创建；不得跳过重读或使用旧卡片继续。
3. `round_status="cancelled"` 或 `calendar_status` 不属于 `not_requested`、`queued`、`failed` 时停止创建并展示当前可读状态。
4. 调用 `prepare_interview_calendar(round_id)`。
5. 返回 `already_created=true` 时停止，不调用企业微信创建。
6. 后续日程主题、描述、起止时间、地点、登录人和参与人邮箱全部只使用 prepare 返回值。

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

### 3. 解析日程参与人

以 prepare 返回的 `attendee_emails` 作为本次日程参与人的唯一来源，先按去空格、大小写不敏感去重，并删除与 `current_user_email` 相同的邮箱（当前用户是组织者，不重复加入参与人）。然后逐一处理剩余邮箱：

- 邮箱与 prepare 的某位岗位面试官邮箱一致，且该面试官已有 `wecom_userid`：直接内部使用，不再搜索。
- 其他邮箱：按完整邮箱调用通讯录搜索，再对返回邮箱做去空格、大小写不敏感的完整相等匹配。
- 邮箱唯一匹配：内部使用该成员 `userid`；只有该邮箱来自岗位面试官且原来没有绑定时，才把 `{owner_id, wecom_userid}` 放入本次 `resolved_owners`。
- 0 个匹配或多个匹配：停止，不让用户凭姓名猜人，并回写 `failed`。

手工增加的邮箱只参与本次日程，不写回岗位面试官；不得覆盖已绑定面试官的账号，也不得把不属于当前岗位的人员写回 freeaihr。候选人邮箱绝不参与解析。

### 4. 查询忙闲

1. 查询对象必须包含当前授权人和上一步解析出的全部参与人；去重后按 `[{"userid": "..."}]` 对象数组传入。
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
- `attendees` 只包含从 `attendee_emails` 解析出的成员 `userid` 对象数组。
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

回写 `success` 后告知用户可在固定工作台点击“刷新”；用户明确要求重新打开时才调用 `open_recruitment_workbench`。成功反馈只展示主题、时间和需求人姓名，不展示任何内部 ID。

## 幂等和停止条件

- 任意重试前先读 freeaihr 状态。
- `success`、有效 `sending`、`uncertain` 均禁止再次创建。
- 只有服务端允许的 `not_requested`、`queued`、`failed` 才能进入 prepare。
- MCP 工具、CLI 返回或本技能规范发生冲突时停止，不猜字段、不调用相似工具兜底。
- 错误回写只保留最多一条可读业务摘要，不包含令牌、Authorization header、企业微信原始响应或人员内部标识。

## 邮件与 Offer 确认规则

- 面试邀请或 Offer 邮件必须先调用对应预览工具，向用户展示收件人、主题和正文摘要；预览动作不得提交邮件任务。
- 只有用户在看到预览后明确回复“确认发送”，才可调用对应确认工具，并且 `confirmation` 参数必须严格传 `"确认发送"`。
- 用户只说“看看”“生成”“准备”“写一封”时只做预览，不视为发送确认。
- 确认工具返回 `queued`、`sending` 或 `sent` 后不得重复发送；`failed` 必须重新预览并再次取得用户确认后才能重试。
- 任何邮件操作都只使用 MCP 返回的候选人、岗位、收件地址和模板内容，不凭会话文字猜邮箱，不把内部 ID 或确认凭据展示给最终用户。
