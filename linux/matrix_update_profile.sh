#!/bin/bash

# ============================================================
# 脚本名称: matrix_update_profile.sh
# 功能: 更新 Matrix 用户的 displayname 和/或 avatar_url
# 用法:
#   ./matrix_update_profile.sh -u <user_id> -t <access_token> -h <homeserver> [-n <new_displayname>] [-a <avatar_image_path>]
# 依赖: curl, jq (可选，用于解析JSON，没有时会用 grep/sed)
# ============================================================

set -e # 遇到错误立即退出

# 默认值
HOMESERVER=""
USER_ID=""
ACCESS_TOKEN=""
NEW_DISPLAYNAME=""
AVATAR_FILE=""

# 显示帮助信息
show_help() {
  cat <<EOF
用法: $0 -u <user_id> -t <access_token> -h <homeserver> [-n <displayname>] [-a <image_path>]

必需参数:
  -u <user_id>        Matrix 用户 ID (例如 @alice:matrix.example.com)
  -t <access_token>   access_token (从登录获取)
  -h <homeserver>     homeserver 基础 URL (例如 https://matrix.example.com)

可选参数:
  -n <displayname>    新的显示名称 (若不修改则省略)
  -a <image_path>     要上传的头像图片文件路径 (若不修改则省略)

示例:
  $0 -u "@alice:example.com" -t "syt_xxx" -h "https://matrix.example.com" -n "Alice Blue" -a "./avatar.png"
EOF
  exit 0
}

# 解析命令行参数
while getopts "u:t:h:n:a:" opt; do
  case "$opt" in
  u) USER_ID="$OPTARG" ;;
  t) ACCESS_TOKEN="$OPTARG" ;;
  h) HOMESERVER="$OPTARG" ;;
  n) NEW_DISPLAYNAME="$OPTARG" ;;
  a) AVATAR_FILE="$OPTARG" ;;
  *) show_help ;;
  esac
done

# 检查必需参数
if [[ -z "$USER_ID" || -z "$ACCESS_TOKEN" || -z "$HOMESERVER" ]]; then
  echo "错误: 缺少必需参数 (-u, -t, -h)"
  show_help
fi

# 检查是否至少有一个修改项
if [[ -z "$NEW_DISPLAYNAME" && -z "$AVATAR_FILE" ]]; then
  echo "错误: 至少提供 -n 或 -a 其中之一"
  show_help
fi

# 去除可能的末尾斜杠
HOMESERVER="${HOMESERVER%/}"

# 检查 curl 是否可用
if ! command -v curl &>/dev/null; then
  echo "错误: curl 未安装，请先安装 curl"
  exit 1
fi

# 解析 JSON 的辅助函数 (优先使用 jq，否则用 grep/sed)
parse_json_value() {
  local json="$1"
  local key="$2"
  if command -v jq &>/dev/null; then
    echo "$json" | jq -r ".$key // empty"
  else
    # 简单但脆弱的手动解析
    echo "$json" | grep -o "\"$key\"[[:space:]]*:[[:space:]]*\"[^\"]*\"" | sed -E 's/.*"([^"]+)"$/\1/' | head -1
  fi
}

# ------------------- 更新 displayname -------------------
if [[ -n "$NEW_DISPLAYNAME" ]]; then
  echo "正在更新 displayname 为: $NEW_DISPLAYNAME"
  DISPLAYNAME_URL="${HOMESERVER}/_matrix/client/v3/profile/${USER_ID}/displayname"
  RESPONSE=$(curl -s -X PUT "$DISPLAYNAME_URL" \
    -H "Authorization: Bearer $ACCESS_TOKEN" \
    -H "Content-Type: application/json" \
    -d "{\"displayname\":\"$NEW_DISPLAYNAME\"}" 2>&1)

  if [[ $? -ne 0 ]]; then
    echo "错误: 无法连接服务器"
    exit 1
  fi

  # 检查响应是否包含错误
  ERROR=$(parse_json_value "$RESPONSE" "errcode")
  if [[ -n "$ERROR" ]]; then
    echo "设置 displayname 失败: $RESPONSE"
    exit 1
  else
    echo "✅ displayname 已更新"
  fi
fi

# ------------------- 更新 avatar_url -------------------
if [[ -n "$AVATAR_FILE" ]]; then
  # 检查图片文件是否存在
  if [[ ! -f "$AVATAR_FILE" ]]; then
    echo "错误: 头像文件不存在: $AVATAR_FILE"
    exit 1
  fi

  # 获取文件类型 (MIME)
  MIME_TYPE=$(file --mime-type -b "$AVATAR_FILE")
  if [[ -z "$MIME_TYPE" ]]; then
    MIME_TYPE="application/octet-stream"
  fi
  echo "检测到文件类型: $MIME_TYPE"

  # 提取文件名（仅用于URL参数）
  FILENAME=$(basename "$AVATAR_FILE")

  echo "正在上传头像: $AVATAR_FILE"
  UPLOAD_URL="${HOMESERVER}/_matrix/media/v3/upload?filename=${FILENAME}"
  UPLOAD_RESPONSE=$(curl -s -X POST "$UPLOAD_URL" \
    -H "Authorization: Bearer $ACCESS_TOKEN" \
    -H "Content-Type: $MIME_TYPE" \
    --data-binary "@$AVATAR_FILE" 2>&1)

  if [[ $? -ne 0 ]]; then
    echo "错误: 上传图片失败"
    exit 1
  fi

  # 提取 mxc URL
  MXC_URL=$(parse_json_value "$UPLOAD_RESPONSE" "content_uri")
  if [[ -z "$MXC_URL" ]]; then
    echo "上传失败，响应内容: $UPLOAD_RESPONSE"
    exit 1
  fi
  echo "✅ 图片上传成功，mxc URL: $MXC_URL"

  # 设置 avatar_url
  echo "正在设置 avatar_url..."
  AVATAR_URL="${HOMESERVER}/_matrix/client/v3/profile/${USER_ID}/avatar_url"
  RESPONSE=$(curl -s -X PUT "$AVATAR_URL" \
    -H "Authorization: Bearer $ACCESS_TOKEN" \
    -H "Content-Type: application/json" \
    -d "{\"avatar_url\":\"$MXC_URL\"}" 2>&1)

  if [[ $? -ne 0 ]]; then
    echo "错误: 无法连接服务器"
    exit 1
  fi

  ERROR=$(parse_json_value "$RESPONSE" "errcode")
  if [[ -n "$ERROR" ]]; then
    echo "设置 avatar_url 失败: $RESPONSE"
    exit 1
  else
    echo "✅ avatar_url 已更新"
  fi
fi

echo "所有操作完成！"
exit 0
