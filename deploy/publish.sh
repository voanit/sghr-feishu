#!/usr/bin/env bash
# 飞书招聘工作台发布入口，代码在本地提交并推送，服务器部署已推送的精确提交。
# 用法 ./deploy/publish.sh [--yes] "提交说明" [SSH目标] [服务器目录]
# --yes 或 DEPLOY_CONFIRM=yes 使用本次已确认的提交、推送及部署授权。
# 默认仓库 https://github.com/voanit/sghr-feishu.git，服务器 /root/freeaihr-feishu。
# 服务器配置位于仓库外 /root/freeaihr-feishu-runtime.env，文件权限须为 600。
# 可覆盖 DEPLOY_SSH_TARGET、DEPLOY_REMOTE_DIR、FEISHU_RUNTIME_ENV_FILE、PORT、
# DEPLOY_HEALTH_URL、DEPLOY_PUBLIC_BASE_URL、FREEHIRE_PIP_INDEX。

set -Eeuo pipefail

usage() {
  sed -n '2,8p' "$0"
}

fail() {
  echo "失败：$*" >&2
  exit 1
}

shell_quote() {
  printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\"'\"'/g")"
}

CONFIRMED="${DEPLOY_CONFIRM:-}"
if [ "${1:-}" = "--yes" ]; then
  CONFIRMED=yes
  shift
fi
if [ "${1:-}" = "--help" ] || [ "${1:-}" = "-h" ]; then
  usage
  exit 0
fi
[ "$#" -le 3 ] || { usage >&2; exit 2; }

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${REPO_ROOT}"

COMMIT_MESSAGE="${1:-}"
SSH_TARGET="${2:-${DEPLOY_SSH_TARGET:-root@101.201.232.190}}"
REMOTE_DIR="${3:-${DEPLOY_REMOTE_DIR:-/root/freeaihr-feishu}}"
EXPECTED_REMOTE_URL="https://github.com/voanit/sghr-feishu.git"
RUNTIME_ENV_FILE="${FEISHU_RUNTIME_ENV_FILE:-/root/freeaihr-feishu-runtime.env}"
DEPLOY_PORT="${PORT:-16688}"
HEALTH_URL="${DEPLOY_HEALTH_URL:-http://127.0.0.1:${DEPLOY_PORT}/api/feishu-recruitment/health}"
PUBLIC_BASE_URL="${DEPLOY_PUBLIC_BASE_URL:-https://101.201.232.190:6688}"
PIP_INDEX="${FREEHIRE_PIP_INDEX:-https://mirrors.aliyun.com/pypi/simple}"
REMOTE_BUNDLE="/tmp/freeaihr-feishu-publish-$$.bundle"
BUNDLE_FILE=""
REMOTE_BUNDLE_UPLOADED=0

case "${SSH_TARGET}" in ""|-*) fail "SSH 目标不能为空或以 - 开头" ;; esac
case "${REMOTE_DIR}" in
  /|/root/freeaihr|/root/freeaihr/*) fail "请指定飞书版独立部署目录" ;;
  /*) ;;
  *) fail "服务器目录必须为绝对路径" ;;
esac
case "${RUNTIME_ENV_FILE}" in /*) ;; *) fail "配置文件必须为服务器上的绝对路径" ;; esac
case "${DEPLOY_PORT}" in ""|*[!0-9]*) fail "PORT 必须为有效端口号" ;; esac
[ "${DEPLOY_PORT}" -ge 1 ] && [ "${DEPLOY_PORT}" -le 65535 ] || fail "PORT 超出范围"

cleanup() {
  local status=$?
  trap - EXIT
  if [ -n "${BUNDLE_FILE}" ] && [ -f "${BUNDLE_FILE}" ]; then
    rm -f "${BUNDLE_FILE}"
  fi
  if [ "${REMOTE_BUNDLE_UPLOADED}" -eq 1 ]; then
    ssh -o BatchMode=yes -o ConnectTimeout=10 "${SSH_TARGET}" \
      "rm -f '${REMOTE_BUNDLE}'" >/dev/null 2>&1 || true
  fi
  exit "${status}"
}
trap cleanup EXIT

for tool in git ssh scp; do
  command -v "${tool}" >/dev/null 2>&1 || fail "需要安装 ${tool}"
done
BRANCH="$(git symbolic-ref --quiet --short HEAD 2>/dev/null)" || fail "当前处于 detached HEAD"
case "${BRANCH}" in master|test) fail "请从当前任务功能分支发布飞书版" ;; esac
REMOTE_URL="$(git remote get-url origin 2>/dev/null)" || fail "未找到 origin 远端"
case "${REMOTE_URL%.git}" in
  https://github.com/voanit/sghr-feishu|git@github.com:voanit/sghr-feishu) ;;
  *) fail "origin 须指向 ${EXPECTED_REMOTE_URL}，当前为 ${REMOTE_URL}" ;;
esac
git diff --check || fail "本地 diff 存在空白错误"
STATUS="$(git status --short)"

echo "当前仓库 ${REPO_ROOT}"
echo "当前分支 ${BRANCH}"
echo "推送远端 ${REMOTE_URL}"
echo "部署目标 ${SSH_TARGET}:${REMOTE_DIR}"
echo "飞书工作台 ${PUBLIC_BASE_URL}"
echo "服务器配置 ${RUNTIME_ENV_FILE}"
if [ -n "${STATUS}" ]; then
  printf '%s\n' "${STATUS}"
  if [ -z "${COMMIT_MESSAGE}" ]; then
    [ -t 0 ] || fail "有待提交改动，请传入提交说明"
    read -r -p "请输入提交说明 " COMMIT_MESSAGE
  fi
  [ -n "${COMMIT_MESSAGE}" ] || fail "提交说明不能为空"
fi
if [ "${CONFIRMED}" != yes ]; then
  [ -t 0 ] || fail "非交互发布请使用 --yes 或 DEPLOY_CONFIRM=yes"
  read -r -p "确认提交当前改动、推送并部署飞书版？[y/N] " CONFIRMED
  case "${CONFIRMED}" in y|Y|yes|YES) ;; *) echo "已取消"; exit 0 ;; esac
fi
if [ -n "${STATUS}" ]; then
  git add -A
  git diff --cached --check || fail "暂存内容存在空白错误"
  git diff --cached --stat
  git commit -m "${COMMIT_MESSAGE}"
fi
LOCAL_HEAD="$(git rev-parse HEAD)"
git push origin "HEAD:refs/heads/${BRANCH}"
PUSHED_HEAD="$(git ls-remote --heads origin "refs/heads/${BRANCH}" | awk '{print $1}')"
[ "${PUSHED_HEAD}" = "${LOCAL_HEAD}" ] || fail "远端分支未指向待部署提交 ${LOCAL_HEAD}"

# Bundle 携带已推送对象，服务器无需保存仓库认证凭据。
BUNDLE_FILE="$(mktemp -t freeaihr-feishu-publish.XXXXXX)"
git bundle create "${BUNDLE_FILE}" "refs/heads/${BRANCH}"
git bundle verify "${BUNDLE_FILE}" >/dev/null
REMOTE_BUNDLE_UPLOADED=1
scp -o BatchMode=yes -o ConnectTimeout=10 "${BUNDLE_FILE}" "${SSH_TARGET}:${REMOTE_BUNDLE}"
REMOTE_ARGS="$(shell_quote "${REMOTE_DIR}") $(shell_quote "${REMOTE_BUNDLE}") $(shell_quote "${BRANCH}") $(shell_quote "${LOCAL_HEAD}") $(shell_quote "${HEALTH_URL}") $(shell_quote "${PIP_INDEX}") $(shell_quote "${PUBLIC_BASE_URL}") $(shell_quote "${RUNTIME_ENV_FILE}") $(shell_quote "${DEPLOY_PORT}") $(shell_quote "${EXPECTED_REMOTE_URL}")"
ssh -o BatchMode=yes -o ConnectTimeout=10 "${SSH_TARGET}" "bash -s -- ${REMOTE_ARGS}" <<'REMOTE_SCRIPT'
set -Eeuo pipefail
REMOTE_DIR="$1"
REMOTE_BUNDLE="$2"
BRANCH="$3"
EXPECTED_HEAD="$4"
HEALTH_URL="$5"
PIP_INDEX="$6"
export PUBLIC_BASE_URL="$7"
export FEISHU_RUNTIME_ENV_FILE="$8"
export PORT="$9"
EXPECTED_REMOTE_URL="${10}"

[ -f "${FEISHU_RUNTIME_ENV_FILE}" ] && [ -r "${FEISHU_RUNTIME_ENV_FILE}" ] || {
  echo "服务器飞书配置文件缺失或不可读" >&2; exit 20;
}
[ "$(stat -c '%a' "${FEISHU_RUNTIME_ENV_FILE}")" = 600 ] || {
  echo "服务器飞书配置文件权限必须为 600" >&2; exit 20;
}
mkdir -p "${REMOTE_DIR}"
cd "${REMOTE_DIR}"
REMOTE_DIR="$(pwd -P)"
case "${REMOTE_DIR}" in /|/root/freeaihr|/root/freeaihr/*) echo "部署目录解析到原站目录，已停止" >&2; exit 20 ;; esac
case "$(realpath "${FEISHU_RUNTIME_ENV_FILE}")" in
  "${REMOTE_DIR}"/*) echo "飞书配置文件须位于部署仓库外" >&2; exit 20 ;;
esac
if [ ! -d .git ]; then
  [ -z "$(find . -mindepth 1 -maxdepth 1 -print -quit)" ] || {
    echo "首次部署目录须为空，已停止" >&2; exit 20;
  }
  git init
  git remote add origin "${EXPECTED_REMOTE_URL}"
fi
[ "$(git rev-parse --show-toplevel)" = "${REMOTE_DIR}" ] || {
  echo "服务器目录与仓库根目录不一致" >&2; exit 20;
}
[ -z "$(git status --porcelain --untracked-files=all)" ] || {
  echo "服务器工作区有改动，已停止" >&2
  git status --short >&2
  exit 20
}
case "$(git remote get-url origin)" in
  "${EXPECTED_REMOTE_URL}"|https://github.com/voanit/sghr-feishu|git@github.com:voanit/sghr-feishu.git|git@github.com:voanit/sghr-feishu) ;;
  *) echo "服务器 origin 与飞书仓库不一致" >&2; exit 20 ;;
esac
git fetch "${REMOTE_BUNDLE}" "refs/heads/${BRANCH}:refs/remotes/deploy/${BRANCH}"
[ "$(git rev-parse "refs/remotes/deploy/${BRANCH}")" = "${EXPECTED_HEAD}" ] || {
  echo "接收的提交与已推送提交不一致" >&2; exit 20;
}
if git show-ref --verify --quiet "refs/heads/${BRANCH}"; then
  git checkout "${BRANCH}"
  git merge --ff-only "refs/remotes/deploy/${BRANCH}"
else
  git checkout -b "${BRANCH}" "refs/remotes/deploy/${BRANCH}"
fi
test "$(git rev-parse HEAD)" = "${EXPECTED_HEAD}"
test "$(git symbolic-ref --short HEAD)" = "${BRANCH}"
test -z "$(git status --porcelain --untracked-files=all)"

docker network inspect shiguang-hr_default >/dev/null
COMPOSE=(docker compose --env-file "${FEISHU_RUNTIME_ENV_FILE}" --project-name freeaihr-feishu -f deploy/docker-compose.feishu-web.yml)
"${COMPOSE[@]}" config --quiet
if [ -n "${PIP_INDEX}" ]; then
  "${COMPOSE[@]}" build --build-arg "PIP_INDEX=${PIP_INDEX}"
else
  "${COMPOSE[@]}" build
fi
"${COMPOSE[@]}" up -d

echo "等待飞书服务健康检查，最长 120 秒"
HEALTHY=0
HEALTH_DEADLINE=$((SECONDS + 120))
while [ "${SECONDS}" -lt "${HEALTH_DEADLINE}" ]; do
  if HEALTH_RESPONSE="$(curl --fail --silent --max-time 4 "${HEALTH_URL}" 2>/dev/null)"; then
    printf '%s\n' "${HEALTH_RESPONSE}"
    HEALTHY=1
    break
  fi
  sleep 5
done
if [ "${HEALTHY}" -ne 1 ]; then
  echo "飞书服务健康检查未通过 ${HEALTH_URL}" >&2
  "${COMPOSE[@]}" ps >&2
  "${COMPOSE[@]}" logs --tail=80 feishu-skills feishu-bot frontend >&2
  exit 1
fi
"${COMPOSE[@]}" ps
REMOTE_SCRIPT

echo "部署完成 ${BRANCH}@${LOCAL_HEAD}"
echo "飞书工作台 ${PUBLIC_BASE_URL}"
