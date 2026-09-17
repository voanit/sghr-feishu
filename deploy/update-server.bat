@echo off
setlocal EnableExtensions
chcp 65001 >nul

rem 用法:
rem   update-server.bat [ssh目标] [服务器仓库目录] [WorkBuddy MCP URL]
rem 示例:
rem   update-server.bat root@101.201.232.190 /root/freeaihr http://101.201.232.190:6688/api/mcp/
rem
rem 服务器无权读取 GitHub 私有仓库。本脚本从当前本机仓库生成 Git bundle，
rem 通过 SSH 上传后 fast-forward 服务器 main，不保存 GitHub 或 MCP 凭据。

for %%I in ("%~dp0..") do set "LOCAL_REPO=%%~fI"
set "SSH_TARGET=%~1"
if "%SSH_TARGET%"=="" set "SSH_TARGET=root@101.201.232.190"

set "REMOTE_DIR=%~2"
if "%REMOTE_DIR%"=="" set "REMOTE_DIR=/root/freeaihr"

set "MCP_URL=%~3"
if "%MCP_URL%"=="" set "MCP_URL=http://101.201.232.190:6688/api/mcp/"

set "SSH_OPTIONS=-o BatchMode=yes -o ConnectTimeout=10"
set "PIP_INDEX=https://mirrors.aliyun.com/pypi/simple"
set "BUNDLE_FILE=%TEMP%\freeaihr-update-%RANDOM%.bundle"
set "REMOTE_BUNDLE=/tmp/freeaihr-update.bundle"

where git >nul 2>&1 || goto missing_tools
where ssh >nul 2>&1 || goto missing_tools
where scp >nul 2>&1 || goto missing_tools

echo [1/7] 检查本机 main 和工作区...
for /f "delims=" %%B in ('git -C "%LOCAL_REPO%" branch --show-current') do set "LOCAL_BRANCH=%%B"
if not "%LOCAL_BRANCH%"=="main" (
  echo 失败：本机当前分支不是 main，已停止。
  goto fail
)
git -C "%LOCAL_REPO%" diff --quiet || goto local_dirty
git -C "%LOCAL_REPO%" diff --cached --quiet || goto local_dirty
for /f "delims=" %%F in ('git -C "%LOCAL_REPO%" ls-files --others --exclude-standard') do goto local_dirty

echo [2/7] 同步并校验 GitHub origin/main...
git -C "%LOCAL_REPO%" fetch origin main || goto fail
git -C "%LOCAL_REPO%" merge --ff-only origin/main || goto fail
for /f "delims=" %%H in ('git -C "%LOCAL_REPO%" rev-parse main') do set "LOCAL_HEAD=%%H"
for /f "delims=" %%H in ('git -C "%LOCAL_REPO%" rev-parse origin/main') do set "ORIGIN_HEAD=%%H"
if not "%LOCAL_HEAD%"=="%ORIGIN_HEAD%" (
  echo 失败：本机 main 与 origin/main 不一致，未部署未推送的提交。
  goto fail
)

echo [3/7] 生成无凭据代码包...
if exist "%BUNDLE_FILE%" del /q "%BUNDLE_FILE%"
git -C "%LOCAL_REPO%" bundle create "%BUNDLE_FILE%" main || goto fail

echo [4/7] 检查服务器工作区...
ssh %SSH_OPTIONS% "%SSH_TARGET%" "cd '%REMOTE_DIR%' && test -z \"$(git status --porcelain)\"" || goto remote_dirty

echo [5/7] 上传并 fast-forward 服务器 main...
scp %SSH_OPTIONS% "%BUNDLE_FILE%" "%SSH_TARGET%:%REMOTE_BUNDLE%" || goto fail
ssh %SSH_OPTIONS% "%SSH_TARGET%" "cd '%REMOTE_DIR%' && git fetch '%REMOTE_BUNDLE%' refs/heads/main:refs/remotes/origin/main && git merge --ff-only refs/remotes/origin/main && test \"$(git rev-parse HEAD)\" = '%LOCAL_HEAD%'" || goto fail

echo [6/7] 重建并启动 Docker Compose...
ssh %SSH_OPTIONS% "%SSH_TARGET%" "cd '%REMOTE_DIR%/deploy' && docker compose build --build-arg PIP_INDEX='%PIP_INDEX%' && docker compose up -d" || goto fail

echo [7/7] 健康检查...
ssh %SSH_OPTIONS% "%SSH_TARGET%" "curl --fail --silent --show-error http://127.0.0.1:6688/api/healthz && echo. && cd '%REMOTE_DIR%/deploy' && docker compose ps" || goto health_failed

del /q "%BUNDLE_FILE%" >nul 2>&1
ssh %SSH_OPTIONS% "%SSH_TARGET%" "rm -f '%REMOTE_BUNDLE%'" >nul 2>&1

echo.
echo 部署完成。WorkBuddy MCP 地址：%MCP_URL%
echo 请在拾光 HR 页面生成一次性个人令牌后，在 WorkBuddy 中配置：
echo {
echo   "mcpServers": {
echo     "shiguang-hr": {
echo       "url": "%MCP_URL%",
echo       "headers": {
echo         "Authorization": "Bearer ^<粘贴拾光HR页面生成的个人令牌^>"
echo       }
echo     }
echo   }
echo }
echo.
echo 安全提示：当前默认地址是 HTTP + IP，仅适合临时联调；生产请改成 HTTPS 域名，并且不要把令牌写入脚本、Git 或日志。
exit /b 0

:missing_tools
echo 失败：需要 Windows Git 和 OpenSSH（git、ssh、scp）。
goto fail

:local_dirty
echo 失败：本机仓库有未提交或未跟踪改动，为避免部署错误版本，已停止。
goto fail

:remote_dirty
echo 失败：服务器工作区有未提交或未跟踪改动，为避免覆盖服务器改动，已停止。
goto fail

:health_failed
echo 失败：部署后健康检查未通过，请检查服务器容器状态和日志。
goto fail

:fail
if exist "%BUNDLE_FILE%" del /q "%BUNDLE_FILE%" >nul 2>&1
exit /b 1
