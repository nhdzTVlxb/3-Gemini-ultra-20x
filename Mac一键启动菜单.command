#!/bin/bash
cd "$(dirname "$0")" || exit 1

if ! command -v python3 >/dev/null 2>&1; then
  echo "未检测到 python3，请先安装 Python 3.9+ 后重试。"
  read -r -p "按回车键退出..."
  exit 1
fi

echo "正在启动 Plan A（30GB + Gmail -> AI Ultra）..."
python3 plan_a_launcher.py --stage menu
rc=$?
echo ""
read -r -p "按回车键退出..."
exit $rc
