#!/bin/sh
# git 凭据助手：从 .tools/cloud_token.txt 读取（令牌只在本机文件，不进命令行/日志/仓库）
# 文件格式：单行=令牌；两行=第一行用户名、第二行令牌（GitHub PAT / Gitee 私人令牌均可）
test "$1" = get || exit 0
f="$(dirname "$0")/cloud_token.txt"
user="xiaozhuo"
pass=""
if [ -f "$f" ]; then
  pass=$(grep -v '^[[:space:]]*$' "$f" 2>/dev/null | tail -n 1)
  n=$(grep -c -v '^[[:space:]]*$' "$f" 2>/dev/null)
  [ -n "$n" ] && [ "$n" -ge 2 ] && user=$(grep -v '^[[:space:]]*$' "$f" 2>/dev/null | head -n 1)
fi
echo "username=$user"
echo "password=$pass"
