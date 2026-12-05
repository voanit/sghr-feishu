# FreeAiHR - AI时代下的人力资源系统-全量代码
<p align="left">
  <img src="https://img.shields.io/badge/Java-17-orange" alt="Java">
  <img src="https://img.shields.io/badge/Spring%20Boot-3.2.5-green" alt="Spring Boot">
  <img src="https://img.shields.io/badge/React-18-blue" alt="React">
  <img src="https://img.shields.io/badge/Ant%20Design-5.x-blue" alt="Ant Design">
  <img src="https://img.shields.io/badge/PostgreSQL-16-blue" alt="PostgreSQL">
  <img src="https://img.shields.io/badge/License-AGPL-yellow" alt="License">
</p>
 
## 📖 简介

AI HR，AI辅助面试，AI陪练，AI面试系统，AI 简历，AI考评系统，AI带教系统，AI培训系统，AI 人力资源，人工智能人力资源系统！AI interview,AI assisted interview,AI resume,AI evaluation system,AI coaching system,AI training system,AI human resources.
FreeAiHR 是一款企业级、人工智能时代下的智能招聘解决方案，支持私有化部署，AI 驱动的全流程招聘管理系统！

全量代码，无缺失，如遇bug，尽快提交。

# Roadmap 路线图 (欢迎多多star，fork，提出需求或Bug)

（1）V1.0功能：企业自助发布简历，求职者可以直接投递；已完成，还在迭代升级，该模块完整代码请fork：https://github.com/FreeAiHR/FreeAiHR-PostJobs

（2）V2.0功能：AI辅助面试，AI一面；已完成，还在迭代升级，见本项目。

（3）V3.0功能：AI评价，360度评价系统，已完成，还在迭代升级，该模块完整代码请fork：https://github.com/FreeAiHR/FreeAiHR-HR360 

（4）V4.0功能：AI培训、AI考核，已完成，还在迭代升级，该模块完整代码请fork：https://github.com/FreeAiHR/FreeAiHR-Learn

## 目前：将上述1-4的功能，整合为一个统一系统！

## 项目特性

- 简历上传、解析、候选人去重与原件管理
- 人才库沉淀，聚合简历版本、面试历史、标签、备注与时间线
- 岗位创建、岗位详情、岗位匹配与岗位治理
- 基于简历或岗位生成题集，支持题库复用与 AI 批量生成
- 候选人远程文本 / 语音面试，自动评分并生成报告
- KPI、漏斗、趋势、评分分布等分析能力
- 多角色权限、团队协作、SSO、审计与系统配置


## 角色模型

系统默认包含以下角色：

- `admin`：系统管理、团队、审计等全权限操作
- `hr`：岗位、简历、面试、报告等日常招聘操作
- `interviewer`：参与面试和查看结果
- `hiring_manager`：查看职责范围内的岗位与报告，并可编辑岗位
- `viewer`：只读查看

接口会结合角色权限和组织范围做访问控制。

## 快速启动

前置要求：

- Docker Desktop 或 Docker Engine 24+
- 已启用 BuildKit

启动开发体验环境：

```bash
cd deploy
docker compose up -d --build
```

首次构建通常需要 5-10 分钟。服务启动后访问 <http://localhost:6688>，默认账号如下：

```text
邮箱: admin@example.com
密码: admin123456
```

默认体验包含：

- 自动 bootstrap 管理员账号
- 自动注入示例岗位
- 私有化部署默认开启全部功能，简历、岗位和团队账号数量不设产品配额
- LLM 按登录用户独立配置；未配置时明确提示，不会静默使用 mock

完整体验步骤见 [`docs/ops/quickstart.md`](docs/ops/quickstart.md)。

## 飞书招聘工作台

公司统一配置一个飞书自建应用和一个招聘多维表格。招聘同事各自扫码登录，默认按「邮箱连接」的飞书所有人查看投递，也可切换查看全部简历。简历附件、应聘阶段、邮箱设置和共享模型配置读写现有 Base。

1. 按 [`deploy/feishu-web.env.example`](deploy/feishu-web.env.example) 在服务器创建 `/root/freeaihr-feishu-runtime.env`，权限设为 `600`。填写应用、Base、实际表 ID、模型密钥、管理员和通知群。飞书应用需开放招聘成员登录，并具备招聘 Base 和附件访问权限。已存邮箱及模型密文继续使用原 Fernet 密钥。
2. 公网入口为 `https://101.201.232.190:6688`，外层 Nginx 使用有效证书，将请求代理至 `127.0.0.1:16688`。在飞书应用登记 `https://101.201.232.190:6688/api/feishu-recruitment/auth/callback`，并在代理中关闭或脱敏回调查询参数日志。
3. 功能分支验证并合入 `main` 后，从干净的 `main` 运行 `./deploy/publish.command --yes`，或使用 `DEPLOY_CONFIRM=yes ./deploy/publish.sh`。入口校验当前分支、全部未跟踪文件、工作区和 `origin`，推送并核对精确提交，再通过 Git bundle 部署至 `/root/freeaihr-feishu`。本地或服务器工作区有改动时停止发布。首次建立 `main` 时还需在 GitHub 仓库设置中将默认分支切换为 `main`，再同步本地 `origin/HEAD`。
4. 发布使用 `deploy/docker-compose.feishu-web.yml`，运行前端、飞书 HTTP 服务、飞书长连接机器人和独立持久化 Redis。前端仅绑定 `127.0.0.1:${PORT:-16688}`。新状态与通知回执使用独立 Redis 的 db3，服务通过 `shiguang-hr_default` 网络连接旧容器 `shiguang-hr-redis-1` 的 db0，共用已交接邮箱的执行锁。
5. HTTP 服务启动即从飞书「邮箱连接」加载自动拉取设置，每 300 秒检查一次，登录会话无需保持。网页手动拉取共用该执行器。交接邮箱时先停旧采集，再启动新服务并核对试投简历和负责人通知。

发布入口检查 `/api/feishu-recruitment/health`，该路径由前端 Nginx 精确代理至飞书服务的 `/health`。发布后还需使用真实飞书账号核对扫码登录、简历列表、原生附件预览及新简历群通知。

## 配置真实模型

若需要接入真实 LLM，请登录后进入「系统 → LLM 配置」，为当前用户添加并激活
兼容 OpenAI 的 endpoint、API key 和模型名称。未配置时系统会明确提示缺少个人
Provider，不会读取租户级 `.env` 或静默回退到 mock。

支持 OpenAI 兼容 API，包括 OpenAI、阿里通义、自建 vLLM / Ollama 或其他网关。

## 私有化部署能力

拾光HR的私有化部署默认开启全部招聘、面试、匹配、语音和团队协作能力。
简历数量、岗位数量和 HR / 管理员账号数量不设产品配额；角色权限、组织范围和登录认证仍按系统安全规则执行。

## 技术栈

- Backend: FastAPI, SQLAlchemy, Alembic, Celery
- Frontend: React, Vite, TypeScript
- Infra: Docker Compose, Nginx, PostgreSQL, Redis

## 仓库结构

```text
backend/        FastAPI 服务、领域模型、任务与测试
frontend/       React 前端与 E2E 用例
deploy/         Docker Compose、Dockerfile、Nginx 配置
docs/           公开运维与部署文档
```

## 文档

- 本地体验：[`docs/ops/quickstart.md`](docs/ops/quickstart.md)
- 部署说明：[`docs/ops/customer-guide.md`](docs/ops/customer-guide.md)
- 离线安装：[`docs/ops/offline-install.md`](docs/ops/offline-install.md)
- 安全披露：[`SECURITY.md`](SECURITY.md)

## 🤝 部分截图

登录页面：
<img width="1600" height="864" alt="926db4452a465f515ac2a22a4786375a" src="https://github.com/user-attachments/assets/377ab974-7e3a-4c5e-a367-4a4f06b8aa51" />

工作岗位发布界面：
<img width="1183" height="754" alt="8843a450ab16a0616744eb7a5244beb2" src="https://github.com/user-attachments/assets/6519d671-d7a0-4ae1-98ee-b92d2995f747" />

HR发布岗位界面：
<img width="1753" height="829" alt="d7731d1f36aa1146c351acfe3bb4ffec" src="https://github.com/user-attachments/assets/13caa020-4917-4aac-87bf-f1716c05af1a" />

工作台界面：
<img width="1440" height="778" alt="31065121555f4874b08999925bdae5c8" src="https://github.com/user-attachments/assets/82702ca1-a04f-4f68-b463-2a815b247ec6" />

大模型配置界面：
<img width="2369" height="1280" alt="70a6f9f13f480f631d50564670700f89" src="https://github.com/user-attachments/assets/2dbfcc4a-88d3-49d7-ae8f-19664fe577b6" />

企业个性化界面：
<img width="1430" height="694" alt="d9ef22a0099c7e6239f62b957075db81" src="https://github.com/user-attachments/assets/eeb8ba0b-4149-4027-a5e0-7a2a145cd3cb" />

AI面试界面：
<img width="1616" height="921" alt="image" src="https://github.com/user-attachments/assets/8bcb5669-bb2a-444f-b3a6-a38a8e702dd1" />

报告页面：
<img width="1601" height="923" alt="image" src="https://github.com/user-attachments/assets/892fbbf1-84c5-4391-ad9d-890f370c5b33" />

SSO登录界面，方便使用：
<img width="1592" height="911" alt="image" src="https://github.com/user-attachments/assets/7f68213d-110f-400a-b8ca-8610940833ec" />

增加了审计功能：
<img width="1837" height="922" alt="image" src="https://github.com/user-attachments/assets/862ac14d-84ba-4053-b0f2-0fb8fe412f5a" />




