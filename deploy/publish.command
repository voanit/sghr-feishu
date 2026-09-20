#!/bin/bash
# Finder 双击入口；实际发布逻辑统一由 publish.sh 执行。

set -u
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "${SCRIPT_DIR}/.." || exit 1

"${SCRIPT_DIR}/publish.sh" "$@"
STATUS=$?

echo
if [ "${STATUS}" -eq 0 ]; then
  echo "发布流程已结束。"
else
  echo "发布流程失败，退出码：${STATUS}"
fi
read -r -p "按回车关闭此窗口..." _
exit "${STATUS}"
