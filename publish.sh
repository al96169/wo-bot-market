#!/usr/bin/env bash
# ============================================================
# wo-bot-market 发布脚本（通过 API）
# 将本地构建的 .deb 包通过 POST /api/publish 上传到市场服务器
#
# 用法: bash publish.sh <version> <deb_path>
#       bash publish.sh 1.0.4 ../wo-bot-control/dist/wobot-control_1.0.4_arm64.deb
#
# 环境变量（可选，用于 CI 环境）:
#   MARKET_ENDPOINT  市场 API 地址（默认 https://market.wo-bot.com）
#   MARKET_ADMIN_TOKEN  管理员 Token（默认从 secret 文件读取）
# ============================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"

GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
NC='\033[0m'

log()  { echo -e "${GREEN}[PUBLISH]${NC} $*"; }
warn() { echo -e "${YELLOW}[WARN]${NC}    $*"; }
err()  { echo -e "${RED}[ERROR]${NC}   $*"; }

# ---- 参数 ----
VERSION="${1:-}"
DEB_PATH="${2:-}"

if [ -z "$VERSION" ] || [ -z "$DEB_PATH" ]; then
    echo "用法: bash publish.sh <version> <deb_path>"
    echo "示例: bash publish.sh 1.0.5 ../wo-bot-control/dist/wobot-control_1.0.5_arm64.deb"
    exit 1
fi

if [ ! -f "$DEB_PATH" ]; then
    err ".deb 文件不存在: $DEB_PATH"
    exit 1
fi

# ---- 配置 ----
MARKET_ENDPOINT="${MARKET_ENDPOINT:-https://market.wo-bot.com}"
MARKET_ADMIN_TOKEN="${MARKET_ADMIN_TOKEN:-8f3a1c02b5e47d9a6c0f2e8d4b7a3159c62fd40e58a9713b2246e0d7c9b5fa84}"

PACKAGE_NAME="wobot-control"

log "发布 ${PACKAGE_NAME} v${VERSION} → ${MARKET_ENDPOINT}"
log ".deb: ${DEB_PATH} ($(du -h "$DEB_PATH" | cut -f1))"
echo ""

# ---- 1. 计算本地 SHA256 ----
log "[1/3] 计算 SHA256..."
LOCAL_SHA256=$(shasum -a 256 "$DEB_PATH" | cut -d' ' -f1)
log "  SHA256: ${LOCAL_SHA256}"

# ---- 2. 通过 API 上传 ----
log "[2/3] 上传到市场服务器..."
API_URL="${MARKET_ENDPOINT}/api/publish"

RESPONSE=$(curl -s -w "\n%{http_code}" \
    -X POST "$API_URL" \
    -H "X-Admin-Token: ${MARKET_ADMIN_TOKEN}" \
    -F "package_name=${PACKAGE_NAME}" \
    -F "version=${VERSION}" \
    -F "file=@${DEB_PATH};type=application/vnd.debian.binary-package" \
    --connect-timeout 30 \
    --max-time 120)

HTTP_CODE=$(echo "$RESPONSE" | tail -1)
BODY=$(echo "$RESPONSE" | sed '$d')

if [ "$HTTP_CODE" = "200" ]; then
    log "  上传成功！"
    echo "$BODY" | python3 -m json.tool 2>/dev/null || echo "$BODY"
elif [ "$HTTP_CODE" = "409" ]; then
    err "  版本冲突: ${VERSION} 已存在"
    echo "$BODY"
    exit 1
elif [ "$HTTP_CODE" = "403" ]; then
    err "  认证失败！请检查 MARKET_ADMIN_TOKEN"
    echo "$BODY"
    exit 1
elif [ "$HTTP_CODE" = "400" ]; then
    err "  请求参数错误："
    echo "$BODY"
    exit 1
else
    err "  上传失败 (HTTP ${HTTP_CODE})"
    echo "$BODY"
    exit 1
fi

# 提取服务器返回的 SHA256
SERVER_SHA256=$(echo "$BODY" | python3 -c "import json,sys; print(json.load(sys.stdin)['sha256'])" 2>/dev/null || echo "")

# ---- 3. 校验和比对 ----
echo ""
log "[3/3] 校验和比对..."
if [ -n "$SERVER_SHA256" ] && [ "$SERVER_SHA256" = "$LOCAL_SHA256" ]; then
    log "  SHA256 一致: 本地 = 服务器 = ${SERVER_SHA256}"
else
    warn "  SHA256 不一致！本地=${LOCAL_SHA256}, 服务器=${SERVER_SHA256}"
fi

echo ""
echo "========================================"
log "发布完成！"
echo "  包名:     ${PACKAGE_NAME}"
echo "  版本:     ${VERSION}"
echo "  SHA256:   ${LOCAL_SHA256}"
echo "  API:      ${MARKET_ENDPOINT}/api/manifest"
echo ""
echo "  查看审计日志: curl -H 'X-Admin-Token: ...' ${MARKET_ENDPOINT}/api/audit"
echo "========================================"
