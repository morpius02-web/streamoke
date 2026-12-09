import os
import re
import base64
import json
import urllib.request
import urllib.error
import urllib.parse
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.abspath(__file__))
UPSTREAM = "https://wbapp-0hvf1672tfnoyqevloztwf.apps.workbuddy.host"
SHARE_CODE = "X4TVVLNXXC"
API_RE = re.compile(r"^/(?:home|filter|movies|tv-series|cats|search|detail/|episodes/|api/)")


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=ROOT, **kwargs)

    def log_message(self, fmt, *args):
        pass

    def _send_bytes(self, status, data, content_type):
        self.send_response(status)
        self.send_header("Content-Type", content_type or "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _api(self):
        url = UPSTREAM + self.path
        req = urllib.request.Request(url, headers={
            "X-Share-Code": SHARE_CODE,
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0",
        })
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = resp.read()
                ctype = resp.headers.get("Content-Type", "application/json")
                status = resp.status
        except urllib.error.HTTPError as exc:
            data = exc.read()
            ctype = exc.headers.get("Content-Type", "application/json")
            status = exc.code
        except Exception as exc:
            self._send_bytes(502, ('{"error":"proxy failed: %s"}' % exc).encode(), "application/json")
            return
        self._send_bytes(status, data, ctype)

    def _proxy(self):
        query = urllib.parse.urlsplit(self.path).query
        params = urllib.parse.parse_qs(query, keep_blank_values=True)
        target = params.get("u", [""])[0]
        if not target:
            self._send_bytes(400, b'{"error":"missing u"}', "application/json")
            return

        headers = {}
        blob = params.get("h", [""])[0]
        if blob.startswith("\x01"):
            inner = blob[1:].split("\x02", 1)[0]
            for line in inner.split("\n"):
                if ":" in line:
                    key, value = line.split(":", 1)
                    key = key.strip()
                    if key:
                        headers[key] = value.strip()
        elif blob:
            try:
                padded = blob + "=" * (-len(blob) % 4)
                decoded = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
                if isinstance(decoded, dict):
                    for key, value in decoded.items():
                        if value is not None:
                            headers[str(key)] = str(value)
            except Exception:
                pass
        if not headers.get("User-Agent"):
            headers["User-Agent"] = "Mozilla/5.0"
        rng = self.headers.get("Range")
        if rng:
            headers["Range"] = rng
        req = urllib.request.Request(target, headers=headers)
        try:
            try:
                resp = urllib.request.urlopen(req, timeout=90)
            except urllib.error.HTTPError as exc:
                resp = exc
            ctype = resp.headers.get("Content-Type", "application/octet-stream")
            self.send_response(resp.status)
            self.send_header("Content-Type", ctype)
            for key in ("Content-Range", "Accept-Ranges", "Content-Length"):
                value = resp.headers.get(key)
                if value:
                    self.send_header(key, value)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
            resp.close()
        except (BrokenPipeError, ConnectionResetError):
            try:
                resp.close()
            except Exception:
                pass
        except Exception as exc:
            try:
                self._send_bytes(502, ('{"error":"stream proxy failed: %s"}' % exc).encode(), "application/json")
            except Exception:
                pass

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        if path == "/proxy":
            self._proxy()
            return
        if API_RE.match(path):
            self._api()
            return
        super().do_GET()

    def do_HEAD(self):
        path = urllib.parse.urlsplit(self.path).path
        if path == "/proxy" or API_RE.match(path):
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.end_headers()
            return
        super().do_HEAD()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "3000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print("Stream Oke web running on port", port, flush=True)
    server.serve_forever()
