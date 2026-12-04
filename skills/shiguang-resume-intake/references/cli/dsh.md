# DSH宿主

原生插件以main/sidebar.panellist槽位呈现招聘工作台，不另开独立网页替换官方外壳。按钮与对话加载同一技能和真实Base对象；直接查表用lark-cli本人权限。

定时复用DSH ctx.schedule：create请求title/prompt/timing/target。every类型为`{"kind":"every","every_seconds":300}`；首次创建会话并复用用target.kind=new_once，传create.cwd绑定本技能工作区。注册前先查现有任务避免重复。Schedule投递到Session不等于业务成功；采集以操作任务、来源记录和回执为准。Host必须运行；无后台服务器不等于关机后任务仍能执行。

机器人入口复用现有dsh-im；消息桥接不赋予Base/邮箱权限。当前工具在本机共享账号模式下，普通成员消息只能触发自己已授权范围内的查询或生成待审核任务；发件和改日程由已绑定真实HR身份办理。不得用聊天传入actor字符串冒充权限。审批会话与业务授权都要满足。

cc-connect暂不额外安装：其ACP适配会新起进程，不自动继承Desktop插件、MCP与模型；当前还有model分组选项和reasoning_effort映射差异。将来确需独立Agent桥接时可另配，不作为本技能依赖。

Himalaya提供标准stdio MCP，读附件可用只读实例；大附件优先CLI文件通道，不将base64全部塞入模型上下文。企微和飞书已有官方CLI，无需再自造一个网络MCP服务器。
