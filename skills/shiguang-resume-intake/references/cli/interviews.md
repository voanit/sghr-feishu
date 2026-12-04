# 多轮面试与企微

一条面试关联唯一应聘；轮次为文本，可命名初试、复试、终试，不硬编码最多三轮。各轮时间、时区、面试官、方式、地点/会议链接、评价和结果分别保存。新增下一轮不覆盖上一轮，反馈未齐时明确谁待处理。题目以应聘ID+面试ID+输入版本保存，不能仅按候选人ID覆盖。

面试题读取真实岗位、简历与前轮待核实点，每题给出问题、依据、追问、观察点；证据不足就写待核实，不补造经历。题目字段/版本存储需按实际Base schema接通。

企微使用官方wecom-cli1.3.4，先读wecomcli-shared和calendar/meeting指南。DSH有官方连接器时用其绝对路径，独立宿主用明确CLI路径。不读取授权配置，未授权由本人扫码。先确认真实登录/机器人身份及其可操作范围，人员用通讯录返回userid，不按同名猜。

已核实命令族：
- `calendar schedules list/get/search --json ...`
- `calendar schedules create --json ...`，字段subject/begin_time/end_time/attendees。
- `calendar schedules update/cancel --json ...`必须引用原schedule_id。
- `calendar schedules free list --json ...`查询共同空闲。

具体参数必须按当前工具schema检查。该CLI动态服务连help也可能需要网络与授权，不能当作无副作用离线探测。日程CRUD不支持周期日程与RSVP；list只有当前前后30天。已有在线会议链接的安排按meeting指南创建/修改在线会议，不能用普通日程假称已生成腾讯会议。

执行前展示候选人/轮次/时间/时区/参加人/方式；确认后先写操作任务和永久pending凭证，再调CLI。已返回ID先保存，再回写Base。超时/异常可能已经创建，结果待核对，禁止盲重建。改期/取消同样保留原ID，报告外部成功与Base回写状态。保存排期、外部日程、给候选人的通知是三个独立结果。
