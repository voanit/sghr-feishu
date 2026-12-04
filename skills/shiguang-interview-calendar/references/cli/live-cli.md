# 可独立运行的招聘办理

面板和其他Agent调用同一 `scripts/base.py`，不依赖DSH会话或HR服务。工具路径、现有Base链接通过参数传入；不要复制应用secret或账号凭据。

```sh
python3 scripts/base.py status --lark-cli /当前宿主/官方/lark-cli --lark-profile 招聘专用配置名 --expected-app-id 本企业招聘应用ID
python3 scripts/base.py read --view tasks --kind 简历初筛 --base-token '现有Base链接或标识' --lark-cli /当前宿主/官方/lark-cli --lark-profile 招聘专用配置名 --expected-app-id 本企业招聘应用ID
python3 scripts/base.py read --view tasks --kind 约面联系 --base-token '现有Base链接或标识' --lark-cli /当前宿主/官方/lark-cli --lark-profile 招聘专用配置名 --expected-app-id 本企业招聘应用ID
python3 scripts/base.py read --view interviews --base-token '现有Base链接或标识' --lark-cli /当前宿主/官方/lark-cli --lark-profile 招聘专用配置名 --expected-app-id 本企业招聘应用ID
```

其他视图：applications/candidates/offers/positions/demands/mailboxes/templates。记录均保留真实 `record_id`。本人身份从CLI取得；先核对成员表“飞书人员”、启用和招聘角色。待办按处理人过滤；候选人、应聘按可访问人员过滤；待办、面试和Offer均复核唯一关联应聘的当前权限。管理层查看可以读授权记录，不能完成待办。该业务过滤不替代飞书原生权限，不能将本机共享CLI暴露成多人代办API。受控员工网页方式见 [employees.md](employees.md)。

读取使用当前CLI NDJSON和manifest，正确保留has_more/next_offset；`--offset`继续分页。当前页不是全公司统计，关联读取失败会报错，不能当成空表。链接解析必须返回真实base_token；不会新建同名Base。

## 本人处理初筛与联系待办

读取当前待办后核对任务类型、归属、状态和关联应聘。结果来自用户本次判断；不能擅自判定录用结果。

```sh
python3 scripts/base.py prepare-task --record-id '真实待办record_id' --result '进入约面' --note '负责人确认的处理依据' --preview './本次待办预览.json' --base-token '现有Base' --lark-cli /当前宿主/官方/lark-cli --lark-profile 招聘专用配置名 --expected-app-id 本企业招聘应用ID
```

向本人展示预览中的任务标题、结论、说明、关联应聘和版本；确认具体内容后执行：

```sh
python3 scripts/base.py confirm-task --preview './本次待办预览.json' --base-token '现有Base' --lark-cli /当前宿主/官方/lark-cli --lark-profile 招聘专用配置名 --expected-app-id 本企业招聘应用ID
```

默认私有凭证目录：`~/.local/state/shiguang-recruitment/operations`。本机同一待办串行处理，pending先落盘；未知结果时修改说明也不能另开意图。再次运行相同确认只读回核查。进程异常可能留下`.lock`，先核查原远端记录和凭证，不能删锁后盲重试。

确认只完成当前待办并递增任务版本；下一待办创建、应聘阶段变更和通知分别办理，当前不声称跨表事务。多台机器写同一待办仍可能竞争，初期固定一个执行身份/宿主，不以本机锁冒充云端条件更新。

## 面试、Offer与收件

工作台派发提供Base引用、工具绝对路径、当前视图和所选record_id。先重新加载技能和读取真实对象，不能仅按姓名定位。面试题关联真实面试轮次，原表尚无题目版本字段时输出待审提纲，不写猜测字段。

邮件账号未配置时停止收取；企微CLI授权存在也要核实具体日程权限及人员映射。当前脚本没有自动SMTP发送、邮箱到Base全流程或企微日程状态机，相关任务按对应专项技能逐步办理并报告每一步结果。

本人授权和操作确认同时绑定appId。用户已创建的招聘应用不等于当前CLI默认应用；管理后台角色、应用可用范围、用户API权限、Base原生权限与成员业务权限分别核对，不购买或赋予无关的飞书招聘产品席位。
