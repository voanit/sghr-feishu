@echo off
setlocal
chcp 65001 >nul

rem 用法:
rem   update-server.bat [ssh目标] [服务器仓库目录] [WorkBuddy MCP URL]
rem 示例:
rem   update-server.bat root@101.201.232.190 /root/freeaihr http://101.201.232.190:6688/api/mcp/

set "SSH_TARGET=%~1"
if "%SSH_TARGET%"=="" set "SSH_TARGET=root@101.201.232.190"

set "REMOTE_DIR=%~2"
if "%REMOTE_DIR%"=="" set "REMOTE_DIR=/root/freeaihr"

set "MCP_URL=%~3"
if "%MCP_URL%"=="" set "MCP_URL=http://101.201.232.190:6688/api/mcp/"

set "SSH_OPTIONS=-o BatchMode=yes -o ConnectTimeout=10"

echo [1/4] 检查 SSH 和服务器工作区...
ssh %SSH_OPTIONS% "%SSH_TARGET%" "cd '%REMOTE_DIR%' && test -z \"$(git status --porcelain)\""
if errorlevel 1 (
  echo 失败：SSH 不可用，或服务器工作区有未提交/未跟踪改动。为避免覆盖服务器改动，已停止。
  exit /b 1
)

echo [2/4] 拉取 origin/main...
ssh %SSH_OPTIONS% "%SSH_TARGET%" "cd '%REMOTE_DIR%' && git pull --ff-only origin main"
if errorlevel 1 (
  echo 失败：git pull 未完成，未继续重部署。
  exit /b 1
)

echo [3/4] 重建并启动 Docker Compose...
ssh %SSH_OPTIONS% "%SSH_TARGET%" "cd '%REMOTE_DIR%/deploy' && docker compose up -d --build"
if errorlevel 1 (
  echo 失败：Docker Compose 部署未完成，请检查服务器构建日志。
  exit /b 1
)

echo [4/4] 健康检查...
ssh %SSH_OPTIONS% "%SSH_TARGET%" "curl --fail --silent --show-error http://127.0.0.1:6688/api/healthz && echo. && cd '%REMOTE_DIR%/deploy' && docker compose ps"
if errorlevel 1 (
  echo 警告：健康检查未通过，请查看上方容器状态和日志。
  exit /b 1
)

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
