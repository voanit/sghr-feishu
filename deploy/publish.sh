#!/usr/bin/env bash
# 本地一键发布：代码只在本地提交并推送；服务器只接收已推送的提交并重建服务。
# 服务器工作区必须干净，发现人工改动时立即停止，不在服务器 stash、提交、合并或编辑源码。
#
# 用法:
#   ./deploy/publish.sh "feat: 发布招聘工作台"
#   ./deploy/publish.sh "fix: 修复登录" root@example.com /opt/freeaihr
#
# 可选环境变量:
#   DEPLOY_SSH_TARGET   默认 root@101.201.232.190
#   DEPLOY_REMOTE_DIR   默认 /root/freeaihr
#   DEPLOY_HEALTH_URL   默认 http://127.0.0.1:6688/api/healthz
#   DEPLOY_PUBLIC_BASE_URL  候选人邮件链接根地址，默认 http://101.201.232.190:6688
#   FREEHIRE_PIP_INDEX  Python 镜像源，默认使用阿里云镜像

set -Eeuo pipefail

usage() {
  sed -n '2,15p' "$0"
}

fail() {
  echo "失败：$*" >&2
  exit 1
}

shell_quote() {
  printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\"'\"'/g")"
}

if [ "${1:-}" = "--help" ] || [ "${1:-}" = "-h" ]; then
  usage
  exit 0
fi

if [ "$#" -gt 3 ]; then
  usage >&2
  exit 2
fi

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${REPO_ROOT}"

COMMIT_MESSAGE="${1:-}"
SSH_TARGET="${2:-${DEPLOY_SSH_TARGET:-root@101.201.232.190}}"
REMOTE_DIR="${3:-${DEPLOY_REMOTE_DIR:-/root/freeaihr}}"
HEALTH_URL="${DEPLOY_HEALTH_URL:-http://127.0.0.1:6688/api/healthz}"
PUBLIC_BASE_URL="${DEPLOY_PUBLIC_BASE_URL:-http://101.201.232.190:6688}"
PIP_INDEX="${FREEHIRE_PIP_INDEX:-https://mirrors.aliyun.com/pypi/simple}"
REMOTE_BUNDLE="/tmp/freeaihr-publish-$$.bundle"
BUNDLE_FILE=""
REMOTE_BUNDLE_UPLOADED=0

case "${SSH_TARGET}" in
  ""|-*) fail "SSH 目标不能为空或以 - 开头" ;;
esac
case "${REMOTE_DIR}" in
  /*) ;;
  *) fail "服务器目录必须是绝对路径：${REMOTE_DIR}" ;;
esac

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

command -v git >/dev/null 2>&1 || fail "需要安装 git"
command -v ssh >/dev/null 2>&1 || fail "需要安装 ssh"
command -v scp >/dev/null 2>&1 || fail "需要安装 scp"

BRANCH="$(git symbolic-ref --quiet --short HEAD 2>/dev/null)" || \
  fail "当前处于 detached HEAD，无法按当前分支发布"
REMOTE_URL="$(git remote get-url origin 2>/dev/null)" || \
  fail "未找到 origin 远端"
git diff --check || fail "本地 diff 存在空白错误，请先修复"

STATUS="$(git status --short)"

echo "当前仓库：${REPO_ROOT}"
echo "当前分支：${BRANCH}"
echo "推送远端：${REMOTE_URL}"
echo "部署目标：${SSH_TARGET}:${REMOTE_DIR}"
echo "候选人邮件链接根地址：${PUBLIC_BASE_URL}"
echo
if [ -n "${STATUS}" ]; then
  echo "待提交文件："
  printf '%s\n' "${STATUS}"
  echo

  if [ -z "${COMMIT_MESSAGE}" ]; then
    read -r -p "请输入提交说明：" COMMIT_MESSAGE
  fi
  [ -n "${COMMIT_MESSAGE}" ] || fail "提交说明不能为空"

  read -r -p "确认执行 git add -A、commit、push 并部署？[y/N] " CONFIRM
  case "${CONFIRM}" in
    y|Y|yes|YES) ;;
    *) echo "已取消"; exit 0 ;;
  esac

  # 先统一暂存当前仓库改动，提交前再次展示暂存结果，避免误提交不可见文件。
  git add -A
  git diff --cached --quiet && fail "git add -A 后没有可提交的内容"
  git diff --cached --check || fail "暂存内容存在空白错误，请先修复"
  echo
  echo "本次提交内容："
  git diff --cached --stat

  git commit -m "${COMMIT_MESSAGE}"
else
  LOCAL_HEAD="$(git rev-parse HEAD)"
  echo "工作区没有可提交的改动。"
  echo "将继续推送并部署当前版本：${BRANCH}@${LOCAL_HEAD}"
  read -r -p "确认继续自动部署？[y/N] " CONFIRM
  case "${CONFIRM}" in
    y|Y|yes|YES) ;;
    *) echo "已取消"; exit 0 ;;
  esac
fi

LOCAL_HEAD="$(git rev-parse HEAD)"
git push origin "${BRANCH}"

PUSHED_HEAD="$(git ls-remote --heads origin "refs/heads/${BRANCH}" | awk '{print $1}')"
[ "${PUSHED_HEAD}" = "${LOCAL_HEAD}" ] || \
  fail "推送后远端 ${BRANCH} 未指向 ${LOCAL_HEAD}"

# 完整 bundle 只用于把本地已推送的 Git 对象送到服务器，服务器无需保存 GitHub 私有仓库凭据。
# 使用 --all 兼容本地浅仓库和服务器缺少中间对象的情况；部署目标仍严格校验为 LOCAL_HEAD。
BUNDLE_FILE="$(mktemp -t freeaihr-publish.XXXXXX)"
git bundle create "${BUNDLE_FILE}" --all
git bundle verify "${BUNDLE_FILE}" >/dev/null

echo
echo "已推送 ${BRANCH}@${LOCAL_HEAD}，开始连接服务器部署..."
REMOTE_BUNDLE_UPLOADED=1
scp -o BatchMode=yes -o ConnectTimeout=10 \
  "${BUNDLE_FILE}" "${SSH_TARGET}:${REMOTE_BUNDLE}"

# 服务器端只读检查工作区，然后 fetch 并 fast-forward 到本地已推送的精确 SHA。
# 任何服务器本地改动都直接停止，避免把服务器当开发工作区或覆盖人工文件。
REMOTE_ARGS="$(shell_quote "${REMOTE_DIR}") $(shell_quote "${REMOTE_BUNDLE}") $(shell_quote "${BRANCH}") $(shell_quote "${LOCAL_HEAD}") $(shell_quote "${HEALTH_URL}") $(shell_quote "${PIP_INDEX}") $(shell_quote "${PUBLIC_BASE_URL}")"
ssh -o BatchMode=yes -o ConnectTimeout=10 "${SSH_TARGET}" \
  "bash -s -- ${REMOTE_ARGS}" <<'REMOTE_SCRIPT'
set -Eeuo pipefail

REMOTE_DIR="$1"
REMOTE_BUNDLE="$2"
BRANCH="$3"
EXPECTED_HEAD="$4"
HEALTH_URL="$5"
PIP_INDEX="$6"
# 发布入口统一指定公网地址，避免示例配置为空时向候选人发送 localhost 链接。
export PUBLIC_BASE_URL="$7"

cd "${REMOTE_DIR}"
[ -z "$(git status --porcelain --untracked-files=all)" ] || {
  echo "服务器工作区有未提交或未跟踪改动，已停止，避免覆盖服务器文件。" >&2
  git status --short >&2
  exit 20
}

git fetch "${REMOTE_BUNDLE}" "refs/heads/${BRANCH}:refs/remotes/deploy/${BRANCH}"
if git show-ref --verify --quiet "refs/heads/${BRANCH}"; then
  git checkout "${BRANCH}"
else
  git checkout -b "${BRANCH}" "refs/remotes/deploy/${BRANCH}"
fi
git merge --ff-only "refs/remotes/deploy/${BRANCH}"
test "$(git rev-parse HEAD)" = "${EXPECTED_HEAD}"
test "$(git symbolic-ref --short HEAD)" = "${BRANCH}"
test -z "$(git status --porcelain --untracked-files=all)"

cd "${REMOTE_DIR}/deploy"
if [ -n "${PIP_INDEX}" ]; then
  docker compose build --build-arg "PIP_INDEX=${PIP_INDEX}"
else
  docker compose build
fi
docker compose up -d

# 容器启动后后端还需要执行迁移和应用初始化，等待就绪后再判断发布结果。
echo "等待服务健康检查（最多 120 秒）..."
HEALTH_RESPONSE=""
HEALTHY=0
for _ in $(seq 1 24); do
  if HEALTH_RESPONSE="$(curl --fail --silent "${HEALTH_URL}" 2>/dev/null)"; then
    printf '%s\n' "${HEALTH_RESPONSE}"
    HEALTHY=1
    break
  fi
  sleep 5
done
if [ "${HEALTHY}" -ne 1 ]; then
  echo "服务未在 120 秒内通过健康检查：${HEALTH_URL}" >&2
  docker compose ps >&2
  docker compose logs --tail=80 backend frontend >&2
  exit 1
fi
docker compose ps
REMOTE_SCRIPT

echo
echo "部署完成：${BRANCH}@${LOCAL_HEAD}"
