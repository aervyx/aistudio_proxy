"""Проверка проброса сторонних запросов через прокси (HTTP и CONNECT).

Запускает proxy.py отдельным процессом на свободном порту и проверяет:
  - обычные HTTP-запросы через прокси (absolute-form) уходят на сторонний сайт;
  - POST-тело и заголовки пробрасываются;
  - gzip-ответ не декодируется повторно;
  - HTTPS-туннель через CONNECT работает;
  - HTTPS-запрос к generativelanguage.googleapis.com перехватывается и
    переводится в Gemini-роуты прокси (с подменой ключа на серверный);
  - Gemini API на локальном Host продолжает обрабатываться прокси;
  - пути Gemini на сторонём Host уходят на сторонний сайт, а не в Gemini-роуты.
"""
import gzip
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


UP_PORT = free_port()
PUB_PORT = free_port()
ECHO_PORT = free_port()
CERT_DIR = tempfile.mkdtemp(prefix="aistudio_proxy_certs_")
UPSTREAM_REQUESTS = []

GZIP_BODY = b"compressed-forward-body"


class UpstreamHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, *args):
        pass

    def _send(self, status: int, body: bytes, content_type="text/plain", extra=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _handle(self):
        length = int(self.headers.get("content-length") or 0)
        body = self.rfile.read(length) if length else b""
        path = self.path
        UPSTREAM_REQUESTS.append(
            {"path": path, "auth": self.headers.get("authorization"), "body": body}
        )
        if path.startswith("/api/v1/chat/completions"):
            resp = {
                "id": "mock-gemini",
                "choices": [
                    {"index": 0, "message": {"role": "assistant", "content": "pong"}, "finish_reason": "stop"}
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            }
            self._send(200, json.dumps(resp).encode(), "application/json")
            return
        if path.startswith("/gzip"):
            self._send(
                200,
                gzip.compress(GZIP_BODY),
                "application/octet-stream",
                {"Content-Encoding": "gzip", "Set-Cookie": "a=1"},
            )
            return
        echo = json.dumps(
            {
                "method": self.command,
                "path": path,
                "x_test": self.headers.get("x-test"),
                "body": body.decode("utf-8", errors="replace"),
            },
            ensure_ascii=False,
        ).encode()
        self._send(200, echo, "application/json")

    do_GET = _handle
    do_POST = _handle
    do_PUT = _handle
    do_DELETE = _handle
    do_HEAD = _handle
    do_OPTIONS = _handle


upstream = ThreadingHTTPServer(("127.0.0.1", UP_PORT), UpstreamHandler)
threading.Thread(target=upstream.serve_forever, daemon=True).start()


echo_stop = threading.Event()


def echo_server():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", ECHO_PORT))
    srv.listen(5)
    srv.settimeout(0.2)
    while not echo_stop.is_set():
        try:
            conn, _ = srv.accept()
        except socket.timeout:
            continue
        except OSError:
            break
        threading.Thread(target=echo_conn, args=(conn,), daemon=True).start()
    srv.close()


def echo_conn(conn):
    try:
        while True:
            data = conn.recv(4096)
            if not data:
                break
            conn.sendall(data)
    except OSError:
        pass
    finally:
        conn.close()


threading.Thread(target=echo_server, daemon=True).start()

env = os.environ.copy()
env["PORT"] = str(PUB_PORT)
env["ROUTERAI_API_KEY"] = "test-forward-key"
env["ROUTERAI_BASE_URL"] = f"http://127.0.0.1:{UP_PORT}/api/v1"
env["PROXY_CA_DIR"] = CERT_DIR
env["PYTHONIOENCODING"] = "utf-8"
proc = subprocess.Popen(
    [sys.executable, str(ROOT / "proxy.py")],
    cwd=str(ROOT),
    env=env,
    stdout=subprocess.PIPE,
    stderr=subprocess.STDOUT,
)

fails = []


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (f" :: {str(extra)[:400]}" if extra and not cond else ""))
    if not cond:
        fails.append(name)


def wait_port(port, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return True
        except OSError:
            if proc.poll() is not None:
                return False
            time.sleep(0.05)
    return False


def raw_exchange(data: bytes, read_until_close=True, timeout=5.0) -> bytes:
    with socket.create_connection(("127.0.0.1", PUB_PORT), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall(data)
        chunks = []
        while True:
            try:
                part = sock.recv(65536)
            except socket.timeout:
                break
            if not part:
                break
            chunks.append(part)
            if not read_until_close and b"\r\n\r\n" in b"".join(chunks):
                break
        return b"".join(chunks)


def split_response(raw: bytes):
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    status = int(lines[0].split()[1]) if lines and len(lines[0].split()) > 1 else 0
    headers = {}
    for line in lines[1:]:
        if b":" in line:
            k, v = line.split(b":", 1)
            headers[k.decode().lower()] = v.strip().decode("latin-1")
    return status, headers, body


try:
    check("proxy started", wait_port(PUB_PORT), proc.stdout.read().decode(errors="replace") if proc.poll() is not None else "timeout")

    # 1. GET absolute-form через HTTP-прокси
    raw = raw_exchange(
        f"GET http://127.0.0.1:{UP_PORT}/hello?x=1 HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{UP_PORT}\r\n"
        f"X-Test: abc\r\n"
        f"Connection: close\r\n\r\n".encode()
    )
    status, headers, body = split_response(raw)
    check("forward GET 200", status == 200, raw[:300])
    try:
        data = json.loads(body)
    except ValueError:
        data = {}
    check("forward GET method/path/query", data.get("method") == "GET" and data.get("path") == "/hello?x=1", data)
    check("forward GET header", data.get("x_test") == "abc", data)

    # 2. POST с телом
    raw = raw_exchange(
        f"POST http://127.0.0.1:{UP_PORT}/submit HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{UP_PORT}\r\n"
        f"Content-Type: text/plain\r\n"
        f"Content-Length: 10\r\n"
        f"Connection: close\r\n\r\n"
        f"hello-body".encode()
    )
    status, _headers, body = split_response(raw)
    data = json.loads(body) if status == 200 else {}
    check("forward POST 200", status == 200, raw[:300])
    check("forward POST body", data.get("method") == "POST" and data.get("body") == "hello-body", data)

    # 3. gzip-ответ не пережимается/не декодируется повторно
    raw = raw_exchange(
        f"GET http://127.0.0.1:{UP_PORT}/gzip HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{UP_PORT}\r\n"
        f"Connection: close\r\n\r\n".encode()
    )
    status, headers, body = split_response(raw)
    check("forward gzip 200", status == 200, raw[:300])
    check("forward gzip header preserved", headers.get("content-encoding") == "gzip", headers)
    try:
        plain = gzip.decompress(body)
    except Exception as exc:
        plain = b""
        check("forward gzip decompresses", False, f"{exc}: {body[:60]!r}")
    else:
        check("forward gzip decompresses", plain == GZIP_BODY, plain)

    # 4. CONNECT-туннель к локальному TCP-эху
    with socket.create_connection(("127.0.0.1", PUB_PORT), timeout=5) as sock:
        sock.settimeout(5)
        sock.sendall(
            f"CONNECT 127.0.0.1:{ECHO_PORT} HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{ECHO_PORT}\r\n\r\n".encode()
        )
        resp = b""
        while b"\r\n\r\n" not in resp:
            part = sock.recv(4096)
            if not part:
                break
            resp += part
        check("CONNECT 200 established", resp.startswith(b"HTTP/1.1 200"), resp[:200])
        sock.sendall(b"ping-through-tunnel\n")
        got = b""
        deadline = time.time() + 3
        while b"ping-through-tunnel" not in got and time.time() < deadline:
            part = sock.recv(4096)
            if not part:
                break
            got += part
        check("CONNECT tunnel echoes", got == b"ping-through-tunnel\n", got)

    # 5. Gemini API на локальном Host работает через тот же порт
    payload = json.dumps({"contents": [{"role": "user", "parts": [{"text": "ping"}]}]}).encode()
    raw = raw_exchange(
        f"POST /v1beta/models/gemini-2.5-flash:generateContent HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{PUB_PORT}\r\n"
        f"Content-Type: application/json\r\n"
        f"Content-Length: {len(payload)}\r\n"
        f"Connection: close\r\n\r\n".encode()
        + payload
    )
    status, _headers, body = split_response(raw)
    try:
        j = json.loads(body)
    except ValueError:
        j = {}
    parts = (j.get("candidates") or [{}])[0].get("content", {}).get("parts", []) if status == 200 else []
    check("gemini route 200 pong", status == 200 and parts == [{"text": "pong"}], (status, raw[:400]))

    # 6. локальный неизвестный путь не зацикливается и отдаёт 501
    raw = raw_exchange(
        f"GET /unknown-local-path HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{PUB_PORT}\r\n"
        f"Connection: close\r\n\r\n".encode()
    )
    status, _headers, _body = split_response(raw)
    check("local unknown path 501", status == 501, raw[:300])

    # 7. путь Gemini на сторонём Host уходит на сторонний сайт
    raw = raw_exchange(
        f"POST http://127.0.0.1:{UP_PORT}/v1beta/interactions HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{UP_PORT}\r\n"
        f"Content-Length: 2\r\n"
        f"Connection: close\r\n\r\n"
        f"{{}}".encode()
    )
    status, _headers, body = split_response(raw)
    data = json.loads(body) if status == 200 else {}
    check(
        "external host /v1beta path forwarded",
        status == 200 and data.get("method") == "POST" and data.get("path") == "/v1beta/interactions" and data.get("body") == "{}",
        (status, data),
    )

    # 8. HTTPS-перехват generativelanguage.googleapis.com через CONNECT
    ca_file = Path(CERT_DIR) / "ca.pem"
    check("intercept CA generated", ca_file.exists(), CERT_DIR)
    mitm_body = json.dumps(
        {"model": "gemini-4-hydrogen", "input": "ping through mitm", "store": False}
    ).encode()
    tls_ctx = ssl.create_default_context(cafile=str(ca_file))
    with socket.create_connection(("127.0.0.1", PUB_PORT), timeout=5) as sock:
        sock.settimeout(10)
        sock.sendall(
            b"CONNECT generativelanguage.googleapis.com:443 HTTP/1.1\r\n"
            b"Host: generativelanguage.googleapis.com:443\r\n\r\n"
        )
        resp = b""
        while b"\r\n\r\n" not in resp:
            part = sock.recv(4096)
            if not part:
                break
            resp += part
        check("MITM CONNECT 200", resp.startswith(b"HTTP/1.1 200"), resp[:200])
        tls = tls_ctx.wrap_socket(sock, server_hostname="generativelanguage.googleapis.com")
        try:
            tls.sendall(
                b"POST /v1beta/interactions HTTP/1.1\r\n"
                b"Host: generativelanguage.googleapis.com\r\n"
                b"x-goog-api-key: AIzaMUST_NOT_LEAK\r\n"
                b"Content-Type: application/json\r\n"
                b"Content-Length: " + str(len(mitm_body)).encode() + b"\r\n"
                b"Connection: close\r\n\r\n" + mitm_body
            )
            chunks = []
            while True:
                part = tls.recv(65536)
                if not part:
                    break
                chunks.append(part)
            raw_https = b"".join(chunks)
        finally:
            tls.close()
    status, _headers, body = split_response(raw_https)
    try:
        j = json.loads(body)
    except ValueError:
        j = {}
    blocks = [
        b
        for s in j.get("steps", [])
        if s.get("type") == "model_output"
        for b in s.get("content", [])
    ] if status == 200 else []
    check(
        "MITM interactions translated to text",
        status == 200 and {"type": "text", "text": "pong"} in blocks,
        (status, raw_https[:400]),
    )
    rec = UPSTREAM_REQUESTS[-1] if UPSTREAM_REQUESTS else {}
    try:
        up_body = json.loads(rec.get("body") or b"{}")
    except ValueError:
        up_body = {}
    check("MITM upstream chat/completions", str(rec.get("path", "")).startswith("/api/v1/chat/completions"), rec)
    check("MITM upstream server key", rec.get("auth") == "Bearer test-forward-key", rec)
    check("MITM upstream client key not leaked", "AIzaMUST_NOT_LEAK" not in str(rec), rec)
    check("MITM upstream model mapped", up_body.get("model") == "google/gemini-4-hydrogen", up_body)
    user_msgs = [m for m in up_body.get("messages", []) if m.get("role") == "user"]
    check(
        "MITM upstream input translated",
        bool(user_msgs) and user_msgs[0].get("content") == "ping through mitm",
        up_body.get("messages"),
    )
finally:
    echo_stop.set()
    upstream.shutdown()
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
    shutil.rmtree(CERT_DIR, ignore_errors=True)

print()
print("FAILED:", fails if fails else "none")
sys.exit(1 if fails else 0)
