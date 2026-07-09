"""
wo-bot-market 软件市场服务器
提供软件包白名单与元数据的 HTTP API。

API:
  GET /api/manifest         — 返回完整白名单 manifest.json
  GET /api/packages/<name>  — 返回单个软件包元数据
  GET /health               — 健康检查
"""

from __future__ import annotations

import json
import os
from http.server import HTTPServer, SimpleHTTPRequestHandler

MANIFEST_PATH = os.path.join(os.path.dirname(__file__), "manifest.json")
DEFAULT_PORT = 9099


class MarketHandler(SimpleHTTPRequestHandler):
    """市场 API 请求处理器"""

    def _send_json(self, code: int, data: dict) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def _load_manifest(self) -> dict:
        with open(MANIFEST_PATH, "r", encoding="utf-8") as f:
            return json.load(f)

    def do_GET(self) -> None:
        path = self.path.split("?")[0]

        if path == "/health":
            self._send_json(200, {"status": "ok"})
            return

        if path == "/api/manifest":
            try:
                manifest = self._load_manifest()
                self._send_json(200, manifest)
            except Exception as e:
                self._send_json(500, {"error": str(e)})
            return

        if path.startswith("/api/packages/"):
            pkg_name = path[len("/api/packages/"):]
            try:
                manifest = self._load_manifest()
                for pkg in manifest.get("packages", []):
                    if pkg.get("name") == pkg_name:
                        self._send_json(200, pkg)
                        return
                self._send_json(404, {"error": f"Package '{pkg_name}' not found"})
            except Exception as e:
                self._send_json(500, {"error": str(e)})
            return

        self._send_json(404, {"error": f"Unknown path: {path}"})


def main() -> None:
    port = int(os.environ.get("MARKET_PORT", DEFAULT_PORT))
    server = HTTPServer(("0.0.0.0", port), MarketHandler)
    print(f"wo-bot-market server started on http://0.0.0.0:{port}")
    print(f"  GET /api/manifest         — 完整白名单")
    print(f"  GET /api/packages/<name>  — 单个软件包")
    print(f"  GET /health               — 健康检查")
    server.serve_forever()


if __name__ == "__main__":
    main()
