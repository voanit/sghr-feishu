# 拾光招聘数字员工技能包

共8个技能：`shiguang-recruitment` 总入口，以及飞书登录、简历采集、岗位归并、招聘待办、企微日程、通知与Offer、招聘汇总7个子技能。每个子技能包含自身的规则和Python标准库客户端，可独立复制安装。

将所需技能文件夹放入目标宿主支持的技能目录。本机Codex为 `~/.codex/skills`；DSH使用实际运行家目录的 `skills` 文件夹，不要求安装WorkBuddy。不要复制其他机器的会话文件、令牌、邮箱凭据或应用密钥。

在技能执行环境设置 `SHIGUANG_HR_API_URL` 为企业已部署的技能服务HTTPS地址。先执行技能目录内 `python3 scripts/hr.py login`；本人在飞书官方页面完成授权，再执行 `me` 检查身份和实际能力。已有有效会话直接复用。`--no-browser` 仅显示授权网址，适合远程环境。

部署侧使用本仓库独立 `feishu-skills` 服务和现有 `feishu-bot`、`feishu-mailbox`，三者共享同一Base、成员授权和Redis db3。日程不依赖WorkBuddy，使用企业微信自建应用；现有HR网页与旧个人日程链路不受此技能包替换。

## 已实现与范围

- 登录：一次性state、PKCE、企业和成员校验、8小时会话、即时角色复查、注销。应用密钥只在服务端。
- 采集：受控清单内所有已交接BOSS招聘邮箱，默认300秒/继承原HR实际配置，增量游标、去重、失败隔离；客户端可手动入队并查询任务。没有迁入并完成所有人授权的邮箱不会自动启用。
- 企微日程：读取Base已有面试排期，受控人员映射，预览及确认，创建后写回；未知结果不自动重建。不能由此声称已创建腾讯会议或通知候选人。
- 其他：本人待办查询和完成、岗位/候选人/发布模板读取、当前授权记录统计。
- 尚未接通：人工岗位合并写接口、自动后续派单和催办、Offer渲染及发送、日期区间历史统计与日报推送、机器人自然语言模型调度。相关技能有业务规则，并明确运行能力边界，不把文档当上线结果。

## 服务配置和部署验收

1. 复用机器人专用应用配置。技能服务增加 `FEISHU_LOGIN_REDIRECT_URI`，在飞书自建应用登记完全一致的回调，确认用户信息权限和应用使用范围；通过既有HTTPS反向代理转发到本机8791。禁止公网明文暴露8791。
2. `FEISHU_INTAKE_TABLES_JSON` 配置全部实际表ID，`FEISHU_TABLE_SCHEMA_PATH` 使用当前schema v2。现场重新核对表结构与行列/附件权限，不能拿安装包基线冒充实时权限。
机器人配置 `FEISHU_SKILLS_ENABLED=true` 后可使用“技能帮助、招聘邮箱、拉取简历、采集进度 任务ID、预览企微日程 面试记录ID、确认企微日程 确认ID、招聘汇总”。这些命令与独立脚本共用授权和业务函数；自然语言模型调度尚未接通。

3. 多邮箱清单采用 `deploy/feishu-mailbox-manifest.example.json` 格式，只有5个连接字段。清单和原加密连接文件/密钥均须受限普通文件。原有单邮箱env保持兼容。
4. 把原HR实际 `EMAIL_SYNC_INTERVAL_SECONDS` 传给飞书邮箱进程；飞书专用变量优先。未设置默认300秒，≤0仅停自动。Base连接启用且“自动拉取设置”非空并非“停用”才会采集；新配置应明确写“启用/停用”。旧非空展示文本因已由受控清单授权而兼容。
5. 企微日程配置自建应用corp/agent/secret；`FEISHU_WECOM_MEMBERS_FILE` 指向受限JSON对象，键为已验证飞书open_id，值为企微userid，包含操作人及面试官。不能按姓名/邮箱自动认领。未提供配置时日程API明确报告未接通。
6. 保证Redis db3持久化且不淘汰。待执行/执行中采集任务、写入回执和日程pending永久保存；采集终态7天保留。旧邮箱锁仍在db0，旧采集无法与新采集同时写入。
7. 配置就绪后按授权部署：构建专用镜像，启用Compose的skills/mailbox profile。真实验收分别检查飞书登录、每个邮箱增量与重复拉取、两人权限、具体测试面试日程及Base回写；离线测试不等于上线。

部署命令需要在目标运行环境、受控配置路径就绪后执行：

```sh
docker compose -f deploy/docker-compose.feishu-bot.yml --profile skills --profile mailbox build feishu-bot
docker compose -f deploy/docker-compose.feishu-bot.yml --profile skills --profile mailbox up -d feishu-bot feishu-skills feishu-mailbox
```

本安装包没有启动上述服务、拉取真实邮箱、创建真实日程或发送Offer。
