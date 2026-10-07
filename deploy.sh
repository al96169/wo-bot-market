#!/usr/bin/env bash
# ============================================================
# wo-bot-market 一键部署脚本
#
# 用法:
#   MARKET_DEPLOY_HOST=<服务器地址> bash deploy.sh
#
# 部署目标不写死在仓库里（本仓库公开）。按以下优先级解析：
#   1. 环境变量 MARKET_DEPLOY_HOST / MARKET_DEPLOY_USER
#   2. 本地不入库的配置文件 <repo 上级>/secret/market-deploy.env
#      （内容形如 MARKET_DEPLOY_HOST=1.2.3.4）
# 两者都没有时报错退出。
# ============================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
SSH_KEY="${SSH_KEY_PATH:-${PROJECT_DIR}/secret/腾讯云/SSH密钥/dev.pem}"

# 本地部署配置（不入库；见 .gitignore）
DEPLOY_ENV_FILE="${PROJECT_DIR}/secret/market-deploy.env"
if [ -f "$DEPLOY_ENV_FILE" ]; then
    # shellcheck disable=SC1090
    . "$DEPLOY_ENV_FILE"
fi

DEPLOY_HOST="${MARKET_DEPLOY_HOST:-}"
DEPLOY_USER="${MARKET_DEPLOY_USER:-ubuntu}"
SSH_TARGET="${DEPLOY_USER}@${DEPLOY_HOST}"
REMOTE_MARKET_DIR="/home/ubuntu/wo-bot-market"
REMOTE_CADDY_DIR="/home/ubuntu/wo-bot-account"

# 颜色输出
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
NC='\033[0m'

log()  { echo -e "${GREEN}[INFO]${NC}  $*"; }
warn() { echo -e "${YELLOW}[WARN]${NC}  $*"; }
err()  { echo -e "${RED}[ERROR]${NC} $*"; }

# ---- 前置检查 ----
log "===== 1/6 前置检查 ====="

if [ -z "$DEPLOY_HOST" ]; then
    err "未指定部署目标服务器"
    err "请设置环境变量 MARKET_DEPLOY_HOST=<服务器地址>"
    err "或创建 ${DEPLOY_ENV_FILE} 并写入 MARKET_DEPLOY_HOST=<服务器地址>"
    exit 1
fi

if [ ! -f "$SSH_KEY" ]; then
    err "SSH 密钥不存在: $SSH_KEY"
    exit 1
fi
chmod 600 "$SSH_KEY"

# 测试 SSH 连通性
if ! ssh -i "$SSH_KEY" -o ConnectTimeout=5 -o BatchMode=yes "$SSH_TARGET" "echo 'SSH OK'" 2>/dev/null; then
    err "无法连接到服务器 $SSH_TARGET"
    err "请检查 SSH 密钥和网络连接"
    exit 1
fi
log "SSH 连接正常"

# ---- 复制市场服务文件 ----
log "===== 2/6 复制市场服务文件 ====="

ssh -i "$SSH_KEY" "$SSH_TARGET" "mkdir -p ${REMOTE_MARKET_DIR}/packages"

scp -i "$SSH_KEY" \
    "${SCRIPT_DIR}/server.py" \
    "${SCRIPT_DIR}/manifest.json" \
    "${SSH_TARGET}:${REMOTE_MARKET_DIR}/"

# 复制已有软件包（如果有）
if ls "${SCRIPT_DIR}/packages/"*.deb 2>/dev/null | head -1 >/dev/null; then
    log "复制软件包文件..."
    scp -i "$SSH_KEY" \
        "${SCRIPT_DIR}/packages/"*.deb \
        "${SSH_TARGET}:${REMOTE_MARKET_DIR}/packages/"
fi

log "文件复制完成"

# ---- 安装 systemd 服务 ----
log "===== 3/6 安装 systemd 服务 ====="

scp -i "$SSH_KEY" \
    "${SCRIPT_DIR}/market.service" \
    "${SSH_TARGET}:/tmp/market.service"

ssh -i "$SSH_KEY" "$SSH_TARGET" << 'SYSTEMD_EOF'
    sudo mv /tmp/market.service /etc/systemd/system/market.service
    sudo systemctl daemon-reload
    echo "systemd 服务文件已安装"
SYSTEMD_EOF

log "systemd 服务已就绪"

# ---- 更新 Caddy 配置 ----
log "===== 4/6 更新 Caddy 反向代理 ====="

# 在 Caddyfile 末尾追加 market 路由（如果尚未添加）
ssh -i "$SSH_KEY" "$SSH_TARGET" << 'CADDY_EOF'
    CADDYFILE="/home/ubuntu/wo-bot-account/Caddyfile"

    if grep -q "market.\${DOMAIN}" "$CADDYFILE" 2>/dev/null; then
        echo "Caddyfile 已包含 market 路由，跳过"
    else
        echo "" >> "$CADDYFILE"
        echo "# ===== market.{\$DOMAIN} — 软件市场 API（自动添加）=====" >> "$CADDYFILE"
        cat >> "$CADDYFILE" << 'CADDY_BLOCK'
http://market.{$DOMAIN} {
    reverse_proxy 127.0.0.1:9099 {
        header_up X-Forwarded-For {http.request.header.CF-Connecting-IP}
        header_up X-Real-IP {http.request.header.CF-Connecting-IP}
        header_up X-Forwarded-Proto https
    }

    request_body {
        max_size 1MB
    }

    log {
        output file /data/caddy/logs/market-access.log
        format json
    }
}
CADDY_BLOCK
        echo "Caddyfile 已更新，添加 market 路由"
    fi

    # 重载 Caddy（热重载，不中断其他服务）
    cd /home/ubuntu/wo-bot-account
    docker compose exec -T caddy caddy reload --config /etc/caddy/Caddyfile 2>/dev/null || \
    docker compose restart caddy
    echo "Caddy 已重载"
CADDY_EOF

log "Caddy 配置完成"

# ---- 启动市场服务 ----
log "===== 5/6 启动 market 服务 ====="

ssh -i "$SSH_KEY" "$SSH_TARGET" << 'START_EOF'
    sudo systemctl enable market
    sudo systemctl restart market
    sleep 2
    sudo systemctl status market --no-pager -l
START_EOF

log "market 服务已启动"

# ---- 验证部署 ----
log "===== 6/6 端到端验证 ====="

echo ""
echo "--- 本地端口检查 ---"
ssh -i "$SSH_KEY" "$SSH_TARGET" "curl -s http://127.0.0.1:9099/health" || warn "本地健康检查失败"

echo ""
echo "--- 无需 Token 的请求应返回 401 ---"
HTTP_CODE=$(ssh -i "$SSH_KEY" "$SSH_TARGET" "curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:9099/api/manifest")
if [ "$HTTP_CODE" = "401" ]; then
    log "认证拦截正常: GET /api/manifest → 401"
else
    warn "认证拦截异常: GET /api/manifest → $HTTP_CODE (期望 401)"
fi

echo ""
echo "--- 带 Token 的请求应返回 200 ---"
TOKEN="376ca45a9007ad82263c61e97902ed75c5fa81f341e9842f127aedae507fea9a"
HTTP_CODE=$(ssh -i "$SSH_KEY" "$SSH_TARGET" "curl -s -o /dev/null -w '%{http_code}' -H 'X-API-Token: ${TOKEN}' http://127.0.0.1:9099/api/manifest")
if [ "$HTTP_CODE" = "200" ]; then
    log "认证通过正常: GET /api/manifest → 200"
else
    warn "认证通过异常: GET /api/manifest → $HTTP_CODE (期望 200)"
fi

echo ""
echo "========================================"
log "部署完成！"
echo ""
echo "  服务状态:  sudo systemctl status market"
echo "  查看日志:  sudo journalctl -u market -f"
echo "  健康检查:  curl https://market.wo-bot.com/health"
echo "  API 端点:  https://market.wo-bot.com/api/manifest"
echo ""
warn "⚠ 请确保 Cloudflare DNS 已添加 market.wo-bot.com 的 A 记录 → ${DEPLOY_HOST}（橙色云朵代理）"
echo "========================================"
