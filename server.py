"""
wo-bot-market 软件市场服务器
提供软件包白名单与元数据的 HTTP API。

安全机制:
  - 双 Token 分离：X-API-Token（读）vs X-Admin-Token（写）
  - IP 级别请求限流（滑动窗口）+ 渐进惩罚
  - 发布操作审计日志

API:
  GET  /api/manifest            — 完整白名单（需读 Token）
  GET  /api/packages/<name>     — 单个软件包（需读 Token）
  GET  /packages/<filename>     — 下载软件包（需读 Token）
  POST /api/publish             — 发布新版本（需管理员 Token）
  GET  /health                  — 健康检查（公开）
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import hmac
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from http.server import HTTPServer, SimpleHTTPRequestHandler
from typing import Any, cast

MANIFEST_PATH = os.path.join(os.path.dirname(__file__), "manifest.json")
PACKAGES_DIR = os.path.join(os.path.dirname(__file__), "packages")
AUDIT_LOG_PATH = os.path.join(os.path.dirname(__file__), "publish_audit.log")
DEFAULT_PORT = 9099

os.makedirs(PACKAGES_DIR, exist_ok=True)

# ---- Token 配置 ----
# 读 Token：客户端拉取白名单和下载包
_API_TOKEN = os.environ.get("MARKET_API_TOKEN", "")
# 管理员 Token：发布新版本（应不同于读 Token）
_ADMIN_TOKEN = os.environ.get("MARKET_ADMIN_TOKEN", os.environ.get("MARKET_API_TOKEN", ""))

if not _API_TOKEN:
    print("[WARN] MARKET_API_TOKEN 未设置，所有受保护端点将返回 401", file=sys.stderr)
if _ADMIN_TOKEN == _API_TOKEN and _API_TOKEN:
    print("[WARN] MARKET_ADMIN_TOKEN 与 MARKET_API_TOKEN 相同，建议分离读写密钥", file=sys.stderr)
if not _ADMIN_TOKEN:
    print("[WARN] MARKET_ADMIN_TOKEN 未设置，发布端点将不可用", file=sys.stderr)

_API_TOKEN_BYTES = _API_TOKEN.encode("utf-8")
_ADMIN_TOKEN_BYTES = _ADMIN_TOKEN.encode("utf-8")

# 公开端点
_PUBLIC_PATHS: tuple[str, ...] = ("/health",)

# 允许上传的最大文件大小（100MB）
_MAX_UPLOAD_SIZE = 100 * 1024 * 1024

# 合法的包名格式（字母、数字、连字符、下划线、点）
_PKG_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._\-]*$")
# 合法的版本号格式（semver-like）
_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")


# ---- 审计日志 ----
def _audit_log(action: str, client_ip: str, detail: str) -> None:
    """记录管理工作事件"""
    timestamp = datetime.now(timezone.utc).isoformat()
    entry = json.dumps(
        {
            "ts": timestamp,
            "action": action,
            "ip": client_ip,
            "detail": detail,
        },
        ensure_ascii=False,
    )
    try:
        with open(AUDIT_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(entry + "\n")
    except Exception as e:
        print(f"[ERROR] 审计日志写入失败: {e}", file=sys.stderr)
    print(f"[AUDIT] {action} | IP: {client_ip} | {detail}", file=sys.stderr)


# ---- 限流器 ----
class RateLimiter:
    """基于 IP 的滑动窗口限流器，带渐进惩罚机制"""

    def __init__(self, max_requests: int = 60, window_seconds: float = 60.0, ban_threshold: int = 3) -> None:
        self._max_requests = max_requests
        self._window = window_seconds
        self._ban_threshold = ban_threshold
        self._ban_duration = 300.0
        self._requests: dict[str, list[float]] = {}
        self._bans: dict[str, tuple[float, int]] = {}

    def _cleanup(self, ip: str, now: float) -> None:
        if ip in self._requests:
            cutoff = now - self._window
            self._requests[ip] = [t for t in self._requests[ip] if t > cutoff]
            if not self._requests[ip]:
                del self._requests[ip]
        if ip in self._bans:
            ban_until, _ = self._bans[ip]
            if now >= ban_until:
                del self._bans[ip]

    def is_banned(self, ip: str) -> bool:
        now = time.time()
        self._cleanup(ip, now)
        if ip in self._bans:
            ban_until, _ = self._bans[ip]
            if now < ban_until:
                return True
        return False

    def allow_request(self, ip: str) -> tuple[bool, str]:
        now = time.time()
        self._cleanup(ip, now)
        if ip in self._bans:
            ban_until, violations = self._bans[ip]
            if now < ban_until:
                remaining = int(ban_until - now)
                return False, f"IP 已被临时封禁，剩余 {remaining}s（违规 {violations} 次）"
            else:
                del self._bans[ip]
        if ip not in self._requests:
            self._requests[ip] = []
        self._requests[ip].append(now)
        if len(self._requests[ip]) > self._max_requests:
            violations = 1
            if ip in self._bans:
                _, violations = self._bans[ip]
                violations += 1
            if violations >= self._ban_threshold:
                multiplier = min(2 ** (violations - self._ban_threshold), 16)
                ban_duration = self._ban_duration * multiplier
                self._bans[ip] = (now + ban_duration, violations)
                return False, f"请求过于频繁，IP 已被封禁 {int(ban_duration)}s"
            else:
                self._bans[ip] = (now + self._ban_duration, violations)
                return False, "请求过于频繁，请稍后重试"
        return True, ""

    def get_remaining(self, ip: str) -> int:
        if ip in self._requests:
            return max(0, self._max_requests - len(self._requests[ip]))
        return self._max_requests


_rate_limiter = RateLimiter(max_requests=60, window_seconds=60.0, ban_threshold=3)


# ---- Token 认证 ----
def _verify_token(token: str | None, expect_admin: bool = False) -> bool:
    """验证 token，支持读 Token 和管理员 Token"""
    if not token:
        return False
    token_bytes = token.encode("utf-8")
    if expect_admin:
        return hmac.compare_digest(token_bytes, _ADMIN_TOKEN_BYTES)
    # 读操作接受读 Token 或管理员 Token
    return hmac.compare_digest(token_bytes, _API_TOKEN_BYTES) or hmac.compare_digest(token_bytes, _ADMIN_TOKEN_BYTES)


def _is_public_path(path: str) -> bool:
    return any(path == p or path.startswith(p) for p in _PUBLIC_PATHS)


# ---- Manifest 操作（带文件锁保护） ----
def _load_manifest() -> dict[str, Any]:
    with open(MANIFEST_PATH, encoding="utf-8") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_SH)
        try:
            return json.load(f)
        finally:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def _save_manifest(data: dict[str, Any]) -> None:
    """原子写回 manifest，使用临时文件 + rename 保证一致性"""
    tmp_path = MANIFEST_PATH + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp_path, MANIFEST_PATH)


# ---- 请求处理器 ----
class MarketHandler(SimpleHTTPRequestHandler):
    """市场 API 请求处理器"""

    disable_nagle_algorithm = True

    def _get_client_ip(self) -> str:
        forwarded = self.headers.get("X-Forwarded-For")
        if forwarded:
            return forwarded.split(",")[0].strip()
        return self.client_address[0]

    def log_message(self, format: str, *args: str) -> None:
        client_ip = self._get_client_ip()
        sys.stderr.write(f"[{self.log_date_time_string()}] {client_ip} - {format % args}\n")

    def _send_json(self, code: int, data: dict[str, Any], extra_headers: dict[str, str] | None = None) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _verify_auth(self) -> bool:
        path = self.path.split("?")[0]
        if _is_public_path(path):
            return True
        # 接受 X-API-Token 或 X-Admin-Token（管理员也可读）
        token = self.headers.get("X-API-Token") or self.headers.get("X-Admin-Token")
        if not _verify_token(token):
            client_ip = self._get_client_ip()
            print(f"[SECURITY] 认证失败 - IP: {client_ip}, Path: {path}", file=sys.stderr)
            self._send_json(
                401,
                {
                    "error": "未授权访问",
                    "detail": "缺少或无效的 X-API-Token",
                },
            )
            return False
        return True

    def _verify_admin(self) -> bool:
        """验证管理员 Token（用于写操作）"""
        path = self.path.split("?")[0]
        token = self.headers.get("X-Admin-Token")
        if not token:
            token = self.headers.get("X-API-Token")  # 兼容单 Token 模式

        if not _verify_token(token, expect_admin=True):
            client_ip = self._get_client_ip()
            _audit_log("PUBLISH_DENIED", client_ip, f"Path: {path} — 缺少或无效的管理员 Token")
            print(f"[SECURITY] 管理员认证失败 - IP: {client_ip}, Path: {path}", file=sys.stderr)
            self._send_json(
                403,
                {
                    "error": "权限不足",
                    "detail": "此操作需要管理员 Token（X-Admin-Token）",
                },
            )
            return False
        return True

    def _check_rate_limit(self) -> bool:
        path = self.path.split("?")[0]
        if _is_public_path(path):
            return True
        client_ip = self._get_client_ip()
        allowed, reason = _rate_limiter.allow_request(client_ip)
        if not allowed:
            remaining = _rate_limiter.get_remaining(client_ip)
            print(f"[SECURITY] 限流触发 - IP: {client_ip}, Path: {path}, Reason: {reason}", file=sys.stderr)
            status = 429 if "频繁" in reason else 403
            self._send_json(
                status,
                {
                    "error": reason,
                    "retry_after": 60,
                },
                extra_headers={
                    "Retry-After": "60",
                    "X-RateLimit-Remaining": str(remaining),
                },
            )
            return False
        return True

    def _send_file(self, filepath: str) -> None:
        if not os.path.isfile(filepath):
            self._send_json(404, {"error": "File not found"})
            return

        file_size = os.path.getsize(filepath)
        filename = os.path.basename(filepath)

        content_type = "application/octet-stream"
        if filename.endswith(".deb"):
            content_type = "application/vnd.debian.binary-package"
        elif filename.endswith(".tar.gz") or filename.endswith(".tgz"):
            content_type = "application/gzip"

        range_header = self.headers.get("Range")
        if range_header:
            try:
                range_str = range_header.replace("bytes=", "")
                start_str, _, end_str = range_str.partition("-")
                start = int(start_str) if start_str else 0
                end = int(end_str) if end_str else file_size - 1
                if end >= file_size:
                    end = file_size - 1
                if start > end:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{file_size}")
                    self.end_headers()
                    return
                chunk_size = end - start + 1
                self.send_response(206)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(chunk_size))
                self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                with open(filepath, "rb") as f:
                    f.seek(start)
                    remaining = chunk_size
                    while remaining > 0:
                        buf = f.read(min(64 * 1024, remaining))
                        if not buf:
                            break
                        self.wfile.write(buf)
                        remaining -= len(buf)
                return
            except (ValueError, IndexError):
                pass

        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(file_size))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        with open(filepath, "rb") as f:
            while True:
                buf = f.read(64 * 1024)
                if not buf:
                    break
                self.wfile.write(buf)

    # ---- 发布端点 ----

    def _validate_publish_fields(self, client_ip: str) -> dict[str, str | bytes] | None:
        """解析并校验 multipart 上传表单，返回 {pkg_name, version, filedata} 或 None（已发错误响应）"""
        content_type = self.headers.get("Content-Type", "")
        if "multipart/form-data" not in content_type:
            self._send_json(400, {"error": "请求格式错误", "detail": "需要 multipart/form-data"})
            return None

        # 解析 multipart
        try:
            # Content-Length 检查
            content_length = int(self.headers.get("Content-Length", "0"))
            if content_length > _MAX_UPLOAD_SIZE:
                _audit_log("PUBLISH_REJECTED", client_ip, f"文件过大: {content_length} bytes")
                self._send_json(413, {"error": "文件过大", "detail": f"最大允许 {_MAX_UPLOAD_SIZE // 1024 // 1024}MB"})
                return None

            # 读取请求体
            body = self.rfile.read(content_length)
        except Exception as e:
            self._send_json(400, {"error": "读取请求体失败", "detail": str(e)})
            return None

        # 手动解析 multipart（避免 cgi.FieldStorage 在 Python 3.13 的兼容问题）
        boundary = content_type.split("boundary=")[-1].strip()
        if boundary.startswith('"') and boundary.endswith('"'):
            boundary = boundary[1:-1]

        parts = self._parse_multipart(body, boundary.encode("utf-8"))
        if parts is None:
            self._send_json(400, {"error": "multipart 解析失败"})
            return None

        pkg_name: str = str(parts.get("package_name", ""))
        version: str = str(parts.get("version", ""))
        filedata = parts.get("file")

        if not filedata:
            self._send_json(400, {"error": "缺少参数", "detail": "需要上传 file 字段（.deb 文件）"})
            return None
        if not pkg_name:
            self._send_json(400, {"error": "缺少参数", "detail": "需要 package_name 字段"})
            return None
        if not version:
            self._send_json(400, {"error": "缺少参数", "detail": "需要 version 字段"})
            return None

        # 校验格式
        if not _PKG_NAME_RE.match(pkg_name):
            _audit_log("PUBLISH_REJECTED", client_ip, f"非法包名: {pkg_name}")
            self._send_json(400, {"error": "非法包名", "detail": "包名只能包含字母、数字、连字符、下划线、点"})
            return None
        if not _VERSION_RE.match(version):
            _audit_log("PUBLISH_REJECTED", client_ip, f"非法版本号: {version}")
            self._send_json(400, {"error": "非法版本号", "detail": "版本号格式应为 X.Y.Z（如 1.0.4）"})
            return None

        # 校验文件是 .deb（检查 ar 魔数: !<arch>\n）
        if len(filedata) < 8 or filedata[:8] != b"!<arch>\n":
            _audit_log("PUBLISH_REJECTED", client_ip, f"非 .deb 文件: {pkg_name} v{version}")
            self._send_json(400, {"error": "文件格式错误", "detail": "上传的不是有效的 .deb 包"})
            return None

        return {"pkg_name": pkg_name, "version": version, "filedata": filedata}

    def _parse_multipart(self, body: bytes, boundary: bytes) -> dict[str, str | bytes] | None:
        """手动解析 multipart/form-data，返回 {field_name: value} 字典"""
        parts: dict[str, str | bytes] = {}
        boundary_with_prefix = b"--" + boundary

        sections = body.split(boundary_with_prefix)
        for section in sections:
            section = section.strip(b"\r\n")
            if not section or section == b"--":
                continue

            # 分离 headers 和 body
            header_end = section.find(b"\r\n\r\n")
            if header_end == -1:
                continue
            headers_raw = section[:header_end].decode("utf-8", errors="replace")
            body_data = section[header_end + 4 :]
            if body_data.endswith(b"\r\n"):
                body_data = body_data[:-2]

            # 解析 Content-Disposition
            name_match = re.search(r'name="([^"]+)"', headers_raw)
            if not name_match:
                continue
            field_name = name_match.group(1)

            # 判断是文件字段还是文本字段
            if "filename=" in headers_raw:
                parts[field_name] = body_data
            else:
                parts[field_name] = body_data.decode("utf-8", errors="replace")

        return parts if parts else None

    def do_POST(self) -> None:
        """处理 POST 请求（发布包）"""
        path = self.path.split("?")[0]

        # 1. 限流
        if not self._check_rate_limit():
            return

        # 2. 管理员认证
        if not self._verify_admin():
            return

        client_ip = self._get_client_ip()

        # 3. 路由
        if path == "/api/publish":
            self._handle_publish(client_ip)
        else:
            self._send_json(404, {"error": f"Unknown path: {path}"})

    def _handle_publish(self, client_ip: str) -> None:
        """处理包发布"""
        # 解析和校验
        parsed = self._validate_publish_fields(client_ip)
        if parsed is None:
            return

        pkg_name: str = str(parsed["pkg_name"])
        version: str = str(parsed["version"])
        filedata: bytes = cast(bytes, parsed["filedata"])

        # 计算 SHA256
        sha256 = hashlib.sha256(filedata).hexdigest()

        # 保存 .deb 文件
        deb_filename = f"{pkg_name}_{version}_arm64.deb"
        deb_path = os.path.join(PACKAGES_DIR, deb_filename)

        if os.path.exists(deb_path):
            _audit_log("PUBLISH_REJECTED", client_ip, f"{pkg_name} v{version} — 文件已存在")
            self._send_json(409, {"error": "版本冲突", "detail": f"{deb_filename} 已存在"})
            return

        try:
            with open(deb_path, "wb") as f:
                f.write(filedata)
        except Exception as e:
            _audit_log("PUBLISH_FAILED", client_ip, f"{pkg_name} v{version} — 文件写入失败: {e}")
            self._send_json(500, {"error": "文件保存失败", "detail": str(e)})
            return

        # 更新 manifest.json
        try:
            manifest = _load_manifest()
            manifest["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT00:00:00Z")

            # 服务器自身域名构建下载 URL
            host = self.headers.get("Host", "market.wo-bot.com")
            scheme = "https"
            download_url = f"{scheme}://{host}/packages/{deb_filename}"

            found = False
            for pkg in manifest.get("packages", []):
                if pkg.get("name") == pkg_name:
                    pkg["latest_version"] = version
                    pkg["source"] = {
                        "type": "url",
                        "url": download_url,
                        "checksum": f"sha256:{sha256}",
                    }
                    found = True
                    break

            if not found:
                # 包不在白名单中，自动添加
                manifest["packages"].append(
                    {
                        "name": pkg_name,
                        "display_name": pkg_name,
                        "description": "",
                        "category": "core",
                        "critical": True,
                        "source": {
                            "type": "url",
                            "url": download_url,
                            "checksum": f"sha256:{sha256}",
                        },
                        "latest_version": version,
                        "icon": "package",
                    }
                )

            _save_manifest(manifest)

        except Exception as e:
            # manifest 更新失败，清理已保存的 .deb
            with contextlib.suppress(Exception):
                os.remove(deb_path)
            _audit_log("PUBLISH_FAILED", client_ip, f"{pkg_name} v{version} — manifest 更新失败: {e}")
            self._send_json(500, {"error": "白名单更新失败", "detail": str(e)})
            return

        # 成功 — 审计日志
        _audit_log(
            "PUBLISH_SUCCESS", client_ip, f"{pkg_name} v{version} | SHA256: {sha256} | Size: {len(filedata)} bytes"
        )

        self._send_json(
            200,
            {
                "status": "published",
                "package": pkg_name,
                "version": version,
                "sha256": sha256,
                "url": download_url,
                "size": len(filedata),
            },
        )

    # ---- GET / HEAD ----

    def do_GET(self) -> None:
        path = self.path.split("?")[0]

        if not self._check_rate_limit():
            return

        if not self._verify_auth():
            return

        if path == "/health":
            self._send_json(200, {"status": "ok"})
            return

        if path == "/api/manifest":
            try:
                manifest = _load_manifest()
                self._send_json(200, manifest)
            except Exception as e:
                self._send_json(500, {"error": str(e)})
            return

        if path.startswith("/api/packages/"):
            pkg_name = path[len("/api/packages/") :]
            try:
                manifest = _load_manifest()
                for pkg in manifest.get("packages", []):
                    if pkg.get("name") == pkg_name:
                        self._send_json(200, pkg)
                        return
                self._send_json(404, {"error": f"Package '{pkg_name}' not found"})
            except Exception as e:
                self._send_json(500, {"error": str(e)})
            return

        if path.startswith("/packages/"):
            filename = path[len("/packages/") :]
            if ".." in filename or "/" in filename or "\\" in filename:
                self._send_json(400, {"error": "Invalid filename"})
                return
            filepath = os.path.join(PACKAGES_DIR, filename)
            self._send_file(filepath)
            return

        if path == "/api/audit":
            # 管理员可查看审计日志（直接走管理员认证，跳过读认证）
            if not self._check_rate_limit():
                return
            if not self._verify_admin():
                return
            try:
                with open(AUDIT_LOG_PATH, encoding="utf-8") as f:
                    lines = [json.loads(line) for line in f.readlines()[-100:]]
                self._send_json(200, {"entries": lines})
            except FileNotFoundError:
                self._send_json(200, {"entries": []})
            except Exception as e:
                self._send_json(500, {"error": str(e)})
            return

        self._send_json(404, {"error": f"Unknown path: {path}"})

    def do_HEAD(self) -> None:
        path = self.path.split("?")[0]
        if not self._check_rate_limit():
            return
        if not self._verify_auth():
            return
        if path == "/health":
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            return
        self.send_response(405)
        self.end_headers()


def main() -> None:
    port = int(os.environ.get("MARKET_PORT", DEFAULT_PORT))
    server = HTTPServer(("0.0.0.0", port), MarketHandler)
    server.socket.setsockopt(__import__("socket").SOL_SOCKET, __import__("socket").SO_REUSEADDR, 1)
    print(f"wo-bot-market server started on http://0.0.0.0:{port}")
    print(f"  读 Token:  {'已启用' if _API_TOKEN else '⚠ 未设置'}")
    print(f"  管理员 Token: {'已启用' if _ADMIN_TOKEN else '⚠ 未设置（发布功能停用）'}")
    if _ADMIN_TOKEN == _API_TOKEN and _API_TOKEN:
        print("  ⚠ 读写 Token 相同，建议设置 MARKET_ADMIN_TOKEN 独立密钥")
    print(f"  限流: {_rate_limiter._max_requests} 请求/{_rate_limiter._window:.0f}s/IP")
    print(f"  文件限制: {_MAX_UPLOAD_SIZE // 1024 // 1024}MB")
    print(f"  审计日志: {AUDIT_LOG_PATH}")
    print("  GET  /api/manifest            — 完整白名单")
    print("  GET  /api/packages/<name>     — 单个软件包")
    print("  GET  /packages/<filename>     — 下载软件包文件")
    print("  POST /api/publish             — 发布新版本（管理员）")
    print("  GET  /api/audit               — 审计日志（管理员）")
    print("  GET  /health                  — 健康检查（公开）")
    server.serve_forever()


if __name__ == "__main__":
    main()
