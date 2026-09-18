#!/usr/bin/env bash

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "${HERE}/.." && pwd)"
CONFIG_FILE="${HERE}/.db-switch.env"
CONFIG_EXAMPLE="${HERE}/db-switch.example.env"
CONTAINER="shiguang-hr-backend-local-src"
LOCAL_WORKER="shiguang-hr-worker-1"
IMAGE="shiguang-hr-backend"
NETWORK="shiguang-hr_default"
SSH_SOCKET="/tmp/freeaihr-db-switch-${UID}.sock"
INTERACTIVE=0
RUNTIME_ENV=""

cleanup() {
  if [ -n "${RUNTIME_ENV}" ] && [ -f "${RUNTIME_ENV}" ]; then
    rm -f "${RUNTIME_ENV}"
  fi
}
trap cleanup EXIT INT TERM

pause_if_needed() {
  if [ "${INTERACTIVE}" = "1" ]; then
    echo
    read -r -p "按回车关闭窗口..." _
  fi
}

fail() {
  echo "失败：$*" >&2
  pause_if_needed
  exit 1
}

load_server_config() {
  if [ ! -f "${CONFIG_FILE}" ]; then
    cp "${CONFIG_EXAMPLE}" "${CONFIG_FILE}"
    chmod 600 "${CONFIG_FILE}"
    echo "已生成 ${CONFIG_FILE}，请填写服务器连接信息后重新运行。"
    open -e "${CONFIG_FILE}" >/dev/null 2>&1 || true
    pause_if_needed
    exit 0
  fi

  set -a
  # shellcheck disable=SC1090
  source "${CONFIG_FILE}"
  set +a

  [ -n "${SERVER_SSH_TARGET:-}" ] || fail "SERVER_SSH_TARGET 未配置"
  [ "${SERVER_SSH_TARGET}" != "root@your-server" ] || fail "SERVER_SSH_TARGET 仍是示例值"
  [ -n "${SERVER_DATABASE_URL:-}" ] || fail "SERVER_DATABASE_URL 未配置"
  case "${SERVER_DATABASE_URL}" in
    *replace-me*) fail "SERVER_DATABASE_URL 仍包含示例密码" ;;
  esac
}

close_server_tunnel() {
  if [ -S "${SSH_SOCKET}" ]; then
    ssh -S "${SSH_SOCKET}" -O exit "${SERVER_SSH_TARGET:-localhost}" >/dev/null 2>&1 || true
  fi
  rm -f "${SSH_SOCKET}"
}

open_server_tunnel() {
  close_server_tunnel
  ssh \
    -M -S "${SSH_SOCKET}" -fNT \
    -p "${SERVER_SSH_PORT:-22}" \
    -o BatchMode=yes \
    -o ConnectTimeout=10 \
    -o ExitOnForwardFailure=yes \
    -L "127.0.0.1:${LOCAL_TUNNEL_PORT:-15432}:${SERVER_DB_HOST:-127.0.0.1}:${SERVER_DB_PORT:-5432}" \
    "${SERVER_SSH_TARGET}" \
    || fail "SSH 数据库隧道建立失败"
}

check_runtime() {
  command -v docker >/dev/null 2>&1 || fail "未安装 Docker"
  command -v curl >/dev/null 2>&1 || fail "未安装 curl"
  docker info >/dev/null 2>&1 || fail "Docker Desktop 未启动"
  docker image inspect "${IMAGE}" >/dev/null 2>&1 || fail "缺少镜像 ${IMAGE}，请先构建本地后端镜像"
  docker network inspect "${NETWORK}" >/dev/null 2>&1 || fail "缺少网络 ${NETWORK}，请先启动本地 Docker Compose"
}

start_backend() {
  local target="$1"
  local database_url="$2"

  RUNTIME_ENV="$(mktemp -t freeaihr-db-switch.XXXXXX)"
  chmod 600 "${RUNTIME_ENV}"
  {
    printf 'DATABASE_URL=%s\n' "${database_url}"
    printf 'EMAIL_SYNC_INTERVAL_SECONDS=0\n'
    printf 'BOOTSTRAP_ADMIN_EMAIL=\n'
    printf 'BOOTSTRAP_ADMIN_PASSWORD=\n'
    printf 'MACHINE_FINGERPRINT_OVERRIDE=local-source-backend\n'
  } > "${RUNTIME_ENV}"

  docker rm -f "${CONTAINER}" >/dev/null 2>&1 || true
  docker run -d --rm \
    --name "${CONTAINER}" \
    --label "com.freeaihr.db-target=${target}" \
    --network "${NETWORK}" \
    --add-host host.docker.internal:host-gateway \
    -p 127.0.0.1:8001:8000 \
    --env-file "${REPO}/backend/.env.example" \
    --env-file "${RUNTIME_ENV}" \
    -v "${REPO}/backend/app:/app/app:ro" \
    -v "${REPO}/backend/alembic:/app/alembic:ro" \
    -v "${REPO}/backend/alembic.ini:/app/alembic.ini:ro" \
    -v shiguang-hr_object-data:/var/lib/shiguang-hr/objects \
    "${IMAGE}" \
    uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload --reload-dir /app/app \
    >/dev/null

  for _ in $(seq 1 30); do
    if curl -fsS http://127.0.0.1:8001/api/healthz >/dev/null 2>&1; then
      echo "已切换到${target}数据库，开发后端：http://127.0.0.1:8001"
      echo "前端继续使用：http://127.0.0.1:6688"
      return 0
    fi
    sleep 1
  done

  docker logs --tail 40 "${CONTAINER}" >&2 || true
  fail "开发后端 30 秒内未通过健康检查"
}

TARGET="${1:-}"
if [ -z "${TARGET}" ]; then
  INTERACTIVE=1
  echo "拾光 HR 数据库切换"
  echo
  echo "1. 本地数据库"
  echo "2. 服务器数据库（SSH 隧道）"
  echo
  read -r -p "请选择 [1/2]：" choice
  case "${choice}" in
    1) TARGET="local" ;;
    2) TARGET="server" ;;
    *) fail "请选择 1 或 2" ;;
  esac
fi

check_runtime

case "${TARGET}" in
  local)
    if [ -f "${CONFIG_FILE}" ]; then
      set -a
      # shellcheck disable=SC1090
      source "${CONFIG_FILE}"
      set +a
    fi
    close_server_tunnel
    start_backend "本地" "postgresql+psycopg://freehire:freehire@postgres:5432/freehire"
    docker start "${LOCAL_WORKER}" >/dev/null 2>&1 || true
    ;;
  server)
    command -v ssh >/dev/null 2>&1 || fail "未安装 ssh"
    load_server_config
    open_server_tunnel
    docker stop "${LOCAL_WORKER}" >/dev/null 2>&1 || true
    start_backend "服务器" "${SERVER_DATABASE_URL}"
    echo "服务器数据库模式已停止本地 worker，请勿在该模式测试异步解析任务。"
    ;;
  *)
    fail "用法：$0 [local|server]"
    ;;
esac

pause_if_needed
