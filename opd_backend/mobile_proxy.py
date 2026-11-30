"""Loopback-only authenticated proxy for a temporary synthetic demo tunnel."""
import argparse
import base64
import hmac
from http.client import HTTPConnection, HTTPException
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
from urllib.parse import urlsplit

PUBLIC_GET = {
    "/", "/health", "/voice/sdk.js", "/demo/mobile", "/demo/mobile-qr", "/assets/index.html", "/assets/demo.css",
    "/assets/demo.js", "/assets/voice.js", "/assets/mic.js", "/assets/chat.js",
}
PUBLIC_POST = {
    "/demo/registrations", "/demo/sample-receipt", "/demo/interpret",
    "/demo/emergency-handoff", "/voice/session", "/chat/sessions", "/chat/turn",
}
LOOKUP = re.compile(r"/demo/tickets/(OPD-[A-F0-9]{8}|DEMO-KGMU-[A-F0-9]{16})(/(position|patients-ahead|wait-time|consultation))?")
VOICE_TICKET = re.compile(r"/voice/session/[A-Za-z0-9_-]{16,128}/ticket")
HOST = re.compile(r"[a-z0-9-]+\.trycloudflare\.com", re.IGNORECASE)
SHARE = re.compile(r"/try/([a-f0-9]{32})")
SESSION_COOKIE = "__Host-opd-mobile"
HEADERS = ("Content-Type", "Origin", "X-Patient-Token", "X-Voice-Session", "X-Chat-Session", "Idempotency-Key")
MAX_BODY = 8192
MAX_RESPONSE = 4 * 1024 * 1024


def public_route(method, path):
    if method == "GET":
        return path in PUBLIC_GET or bool(LOOKUP.fullmatch(path) or VOICE_TICKET.fullmatch(path))
    return method == "POST" and path in PUBLIC_POST


class MobileHandler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(12)

    def log_message(self, *_args):
        pass

    def do_GET(self):
        self.forward()

    def do_POST(self):
        self.forward()

    def reply(self, status, body=b"", headers=()):
        self.send_response(status)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Permissions-Policy", "microphone=(self), camera=()")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Length", str(len(body)))
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def forward(self):
        try:
            target = urlsplit(self.path)
        except ValueError:
            self.reply(400)
            return
        share = SHARE.fullmatch(target.path) if self.command == "GET" else None
        webhook = target.path == "/whatsapp/webhook" and self.command in ("GET", "POST")
        query_allowed = webhook and self.command == "GET" and len(target.query) <= 2048
        if (target.scheme or target.netloc or (target.query and not query_allowed)
                or (not share and not webhook and not public_route(self.command, target.path))):
            self.reply(404)
            return
        host = self.headers.get("Host", "")
        if not HOST.fullmatch(host):
            self.reply(400)
            return
        if share:
            if not hmac.compare_digest(share[1], self.server.share_code):
                self.reply(404)
                return
            cookie = f"{SESSION_COOKIE}={self.server.share_session}; Path=/; Secure; HttpOnly; SameSite=Lax"
            self.reply(303, headers=(("Location", "/"), ("Set-Cookie", cookie)))
            return
        supplied = self.headers.get("Authorization", "").encode()
        if not webhook and not hmac.compare_digest(supplied, self.server.authorization) and not self.has_share_session():
            self.reply(401, b"Sign in to the synthetic OPD demo.",
                       (("WWW-Authenticate", 'Basic realm="KGMU synthetic demo", charset="UTF-8"'),))
            return
        if self.headers.get("Transfer-Encoding"):
            self.reply(400)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.reply(400)
            return
        if not 0 <= length <= (128000 if webhook else MAX_BODY):
            self.reply(413)
            return
        body = self.rfile.read(length) if length else None
        headers = {key: self.headers[key] for key in HEADERS if key in self.headers}
        if webhook and self.headers.get("X-Hub-Signature-256"):
            headers["X-Hub-Signature-256"] = self.headers["X-Hub-Signature-256"]
        headers.update({"Host": host, "X-Forwarded-Proto": "https"})
        upstream = HTTPConnection("127.0.0.1", self.server.upstream_port, timeout=12)
        try:
            path = target.path + ("?" + target.query if target.query else "")
            upstream.request(self.command, path, body=body, headers=headers)
            result = upstream.getresponse()
            payload = result.read(MAX_RESPONSE + 1)
            if len(payload) > MAX_RESPONSE:
                self.reply(502)
                return
            self.reply(result.status, payload, (("Content-Type", result.getheader("Content-Type", "text/plain")),))
        except (OSError, HTTPException):
            self.reply(502, b"Local demo unavailable.")
        finally:
            upstream.close()

    def has_share_session(self):
        try:
            cookies = SimpleCookie(self.headers.get("Cookie", ""))
        except CookieError:
            return False
        session = cookies.get(SESSION_COOKIE)
        return session is not None and hmac.compare_digest(session.value.encode(), self.server.share_session.encode())


def share_credentials(password):
    code = hmac.digest(password.encode(), b"opd-mobile-link-v1", "sha256").hex()[:32]
    session = hmac.digest(password.encode(), b"opd-mobile-cookie-v1", "sha256").hex()
    return code, session


def make_server(port, upstream_port, password):
    if len(password) < 16:
        raise ValueError("Supply a randomly generated password of at least 16 characters.")
    server = ThreadingHTTPServer(("127.0.0.1", port), MobileHandler)
    server.upstream_port = upstream_port
    server.authorization = b"Basic " + base64.b64encode(("demo:" + password).encode())
    server.share_code, server.share_session = share_credentials(password)
    return server


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8316)
    parser.add_argument("--upstream-port", type=int, default=8315)
    parser.add_argument("--password-file", type=Path, required=True)
    args = parser.parse_args()
    password = args.password_file.read_text(encoding="utf-8").strip()
    with make_server(args.port, args.upstream_port, password) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
