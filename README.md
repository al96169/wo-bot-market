# wo-bot-market

wo-bot 的**软件包市场服务器**：以 HTTP API 提供白名单软件包的元数据分发，
供机器人端的软件管理页面查询可安装/可升级的软件。

> 机器人端只允许安装**白名单内**的软件包，白名单由本服务下发，避免任意装包带来的风险。

## 接口

| 方法 | 路径 | 鉴权 | 说明 |
|---|---|---|---|
| GET | `/health` | 无 | 健康检查 |
| GET | `/api/manifest` | `X-API-Token` | 完整白名单清单（含版本、描述、下载信息） |
| GET | `/api/packages/<name>` | `X-API-Token` | 单个软件包元数据 |
| GET | `/api/audit` | `X-API-Token` | 发布操作审计日志 |
| POST | `/api/publish` | `X-Admin-Token` | 发布/更新软件包 |

**双 Token 分离**：`X-API-Token` 只读（给机器人），`X-Admin-Token` 可写（给发布者）。
发布操作会写入审计日志。

## 技术栈

Python **3.9+**，仅用标准库（`http.server`），无第三方 Web 框架依赖。

## 快速开始

```bash
python3 server.py                 # 默认监听 0.0.0.0:9099
MARKET_PORT=9099 python3 server.py  # 或用环境变量指定端口
```

冒烟测试：

```bash
curl -s localhost:9099/health
curl -s -H "X-API-Token: <token>" localhost:9099/api/manifest | head
```

## 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `MARKET_PORT` | `9099` | 监听端口 |
| `MARKET_API_TOKEN` | （空） | 读 Token。**未设置时所有受保护端点一律返回 401** |
| `MARKET_ADMIN_TOKEN` | 回退用 `MARKET_API_TOKEN` | 写 Token（`/api/publish`）。未设置时发布端点不可用 |

```bash
export MARKET_API_TOKEN=$(openssl rand -hex 32)
export MARKET_ADMIN_TOKEN=$(openssl rand -hex 32)
python3 server.py
```

启动时若 Token 缺失或读写相同，会在 stderr 打印告警（建议读写分离）。
Token 比较使用 `hmac.compare_digest`，避免时序侧信道。

> 白名单数据本体在 `manifest.json`（`version` / `updated_at` / `packages`）。

## 项目结构

```
server.py             HTTP 服务（路由、鉴权、限流、审计）
manifest.json         软件包白名单数据
publish.sh            发布软件包到市场
deploy.sh             一键部署脚本
market.service        systemd 服务单元
nginx-market.conf     Nginx 反代配置样例
Caddyfile-market      Caddy 反代配置样例
pyproject.toml        项目元信息（requires-python >= 3.9）
```

## 部署

以 systemd 方式部署（推荐）：

```bash
sudo cp market.service /etc/systemd/system/
sudo systemctl enable --now market
sudo systemctl status market
```

或用仓库内 `deploy.sh`（脚本内含目标环境信息，使用前请先阅读）。

反向代理可用 `nginx-market.conf` 或 `Caddyfile-market`。

## 安全机制

- **双 Token 分离**：读写权限隔离，机器人侧只拿到只读 Token
- **IP 级限流**：滑动窗口 + 渐进惩罚，抑制暴力枚举
- **审计日志**：发布类操作全部留痕，可经 `/api/audit` 查询

## 相关项目

| 仓库 | 关系 |
|---|---|
| [wo-bot-control](https://github.com/al96169/wo-bot-control) | 机器人端，消费本服务的白名单与元数据 |
| [wo-bot-web-debug](https://github.com/al96169/wo-bot-web-debug) | Web 调试端，软件管理页面 |
| [wo-bot-wiki](https://github.com/al96169/wo-bot-wiki) | 项目文档；另见[多平台软件分发方案](https://github.com/al96169/wo-bot-wiki/blob/main/方案/wobot-control多平台软件分发方案.md) |

## License

[MIT](LICENSE)
