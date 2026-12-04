# 招聘邮箱收发

使用Himalaya3.0.0标准IMAP/SMTP，不用腾讯Agent邮箱替代现有QQ/163/腾讯企邮。本机账户需本人配置并启用协议；密码/授权码由CLI使用系统凭据或受限命令读取，不写Base、技能、聊天或插件前端。Base保存邮箱用途、所有人、代理和凭据引用等元数据。

先用Himalaya的account/list/capability核对已授权账户；不能从安装成功推断已登录。命令按固定版本help为准：

- `himalaya --account 已授权账号 --json envelope search 'from:已确认BOSS来源 date:起始日期..'`。每个来源单独查并去重；IMAP from搜索可能是子串，读真实From后再按授权名单精确验证。绝不使用空来源筛选扩大到所有来信。
- `attachment list 消息ID`，`attachment download 消息ID 附件ID --dir 已授权目录`。
- `message compose --to 已核实收件人 --subject 主题 --body-file 正文 --attach 附件 --save 真实草稿箱` 创建草稿；`message send 冻结邮件.eml`提交原始邮件。

MCP为`himalaya --account 本人账号 mcp`，默认只读；草稿写入需`--allow-write`，发送还需`--allow-send`。首次采集无需发件权限。多个账号用独立MCP实例，不共享别人的账号。

## 增量与入库

先核对Base连接启用、所有人委托、明确BOSS发件范围和起始时间。收到的源以连接、文件夹、UIDVALIDITY、UID、附件标识组成稳定键；`recruit.py source-key`生成。内容哈希只用于同文件复用，不删除不同投递来源。UID代次变化不能直接沿用旧UID；若CLI未提供UIDVALIDITY，不能伪造它，使用确定的Message-ID+附件哈希并保守重复扫描，记录实际来源策略。Message-ID本身也不保证全球唯一。

每份附件先保留来源，再上传Base并关联简历/应聘；成功后推进检查点。部分成功保留原操作任务和来源，下一轮核对恢复。单轮范围使用有重叠的时间窗口，全部分页读完才更新日期检查点；不能用最新一封日期覆盖中间失败。文件名和职位标题不能决定岗位。保存安全文件名，附件内容不得转成Shell参数。

这条采集由DSH Schedule触发技能，不依赖HR轮询服务。Host关闭时不执行，恢复后按安全检查点补查。未完成旧采集交接前不启用第二个自动采集入口。
