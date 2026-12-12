#!/usr/bin/env python3
"""
Argon AI v3 — Lightweight Cloud / Termux / Linux VM Companion Agent

Runs on a Linux VM, PC, or spare Android/Termux device so heavy commands,
Python code, and FFmpeg video renders run off the user's primary phone.

Modes:
  1) Direct HTTP server mode:
     python3 vm-agent.py --serve --port 8080 --token mysecret
  2) Worker queue poll mode:
     python3 vm-agent.py --poll-worker https://argon-worker.example.workers.dev --token mysecret
"""

import argparse
import http.server
import json
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path


def run_shell_command(cmd: str, timeout_sec: int = 25) -> str:
    if not cmd.strip():
        return "Empty command."
    try:
        proc = subprocess.run(
            ["/bin/sh", "-c", cmd],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
        )
        out = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
        return out.strip() or f"(exit {proc.returncode})"
    except subprocess.TimeoutExpired:
        return f"Command timed out after {timeout_sec}s."
    except Exception as exc:
        return f"Exec error: {exc}"


def run_python_code(code: str, timeout_sec: int = 25) -> str:
    if not code.strip():
        return "Empty code."
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as tf:
        tf.write(code)
        script_path = Path(tf.name)
    try:
        proc = subprocess.run(
            [sys.executable, str(script_path)],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
        )
        out = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
        return out.strip() or f"(exit {proc.returncode})"
    except subprocess.TimeoutExpired:
        return f"Python execution timed out after {timeout_sec}s."
    except Exception as exc:
        return f"Python error: {exc}"
    finally:
        script_path.unlink(missing_ok=True)


def serve_http(host: str, port: int, token: str) -> None:
    class Handler(http.server.BaseHTTPRequestHandler):
        def _send(self, code: int, data: dict) -> None:
            raw = json.dumps(data).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _authorized(self) -> bool:
            if not token:
                return True
            return self.headers.get("X-Argon-Token", "") == token

        def do_GET(self) -> None:
            if self.path in ("/health", "/"):
                self._send(200, {"ok": True, "service": "Argon VM Agent", "python": sys.version.split()[0]})
                return
            self._send(404, {"error": "Not found"})

        def do_POST(self) -> None:
            if not self._authorized():
                self._send(401, {"error": "Unauthorized"})
                return
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            if self.path == "/api/vm/exec":
                out = run_shell_command(str(body.get("command", "")))
                self._send(200, {"ok": True, "output": out})
                return
            if self.path == "/api/vm/run":
                lang = str(body.get("language", "python")).lower()
                code = str(body.get("code", ""))
                out = run_python_code(code) if lang == "python" else run_shell_command(code)
                self._send(200, {"ok": True, "output": out})
                return
            self._send(404, {"error": "Unknown endpoint"})

        def log_message(self, fmt: str, *args) -> None:
            print("[vm-agent]", fmt % args)

    srv = http.server.ThreadingHTTPServer((host, port), Handler)
    print(f"[vm-agent] Listening on http://{host}:{port}")
    srv.serve_forever()


def poll_worker(worker_url: str, token: str) -> None:
    base = worker_url.rstrip("/")
    print(f"[vm-agent] Polling {base} for VM tasks...")
    while True:
        try:
            headers = {"Content-Type": "application/json", "User-Agent": "ArgonVM/11.0 (GitHub Actions; +https://github.com/kpillu911-del/argon-vm)"}
            if token:
                headers["X-Argon-Token"] = token
            req = urllib.request.Request(f"{base}/api/vm/claim", data=b"{}", headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            task = data.get("task")
            if task:
                if task.get("kind") == "code" and task.get("language") == "python":
                    out = run_python_code(task.get("code", ""))
                else:
                    out = run_shell_command(task.get("command") or task.get("code") or "")
                done_req = urllib.request.Request(
                    f"{base}/api/vm/{task['id']}/complete",
                    data=json.dumps({"output": out}).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                urllib.request.urlopen(done_req, timeout=20).close()
            else:
                time.sleep(5)
        except Exception as exc:
            print(f"[vm-agent] Poll error: {exc}")
            time.sleep(10)


def main() -> int:
    ap = argparse.ArgumentParser(description="Argon AI VM Companion Agent")
    ap.add_argument("--serve", action="store_true", help="Run direct HTTP VM server")
    ap.add_argument("--host", default="0.0.0.0", help="Bind host (default 0.0.0.0)")
    ap.add_argument("--port", type=int, default=8080, help="HTTP port (default 8080)")
    ap.add_argument("--token", default="", help="Optional X-Argon-Token")
    ap.add_argument("--poll-worker", default="", help="Cloudflare Worker URL to poll")
    args = ap.parse_args()

    if args.poll_worker:
        poll_worker(args.poll_worker, args.token)
        return 0
    serve_http(args.host, args.port, args.token)
    return 0


if __name__ == "__main__":
    sys.exit(main())
