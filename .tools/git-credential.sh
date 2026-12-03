#!/bin/sh
# git 凭据助手：读取 .tools/cloud_token.txt 作为密码（令牌只在本机文件，不进命令行/日志/仓库）
test "$1" = get || exit 0
echo "username=xiaozhuo"
echo "password=$(cat "$(dirname "$0")/cloud_token.txt" 2>/dev/null)"
