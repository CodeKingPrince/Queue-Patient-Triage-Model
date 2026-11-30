from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
import base64
import json
import unittest

import httpx

from opd_backend.mobile_proxy import SESSION_COOKIE, make_server, share_credentials


@contextmanager
def serve(server):
    thread = Thread(target=server.serve_forever)
    thread.start()
    try:
        yield server.server_port
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


class Upstream(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        self.do_POST()

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        payload = json.dumps({
            "host": self.headers.get("Host"),
            "scheme": self.headers.get("X-Forwarded-Proto"),
            "authorization": self.headers.get("Authorization"),
            "integration": self.headers.get("X-Integration-Key"),
            "origin": self.headers.get("Origin"),
            "cookie": self.headers.get("Cookie"),
            "body": body.decode(),
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(payload)


class MobileProxyTests(unittest.TestCase):
    def test_protected_public_routes_and_filtered_credentials(self):
        password = "a" * 20
        auth = "Basic " + base64.b64encode(f"demo:{password}".encode()).decode()
        host = "test-phone.trycloudflare.com"
        with serve(ThreadingHTTPServer(("127.0.0.1", 0), Upstream)) as upstream, \
                serve(make_server(0, upstream, password)) as proxy, \
                httpx.Client(base_url=f"http://127.0.0.1:{proxy}", headers={"Host": host}, trust_env=False) as client:
            self.assertEqual(client.get("/").status_code, 401)
            self.assertEqual(client.get("/", headers={"Authorization": auth}).status_code, 200)
            for path in ("/docs", "/openapi.json", "/voice/worker/context", "/voice/worker/ticket", "/v1/staff/demo-receipts"):
                self.assertEqual(client.get(path, headers={"Authorization": auth}).status_code, 404)
                self.assertEqual(client.post(path, headers={"Authorization": auth}).status_code, 404)
            self.assertEqual(client.get("/", headers={"Host": "bad.example", "Authorization": auth}).status_code, 400)
            response = client.post("/voice/session", json={"language": "hi"}, headers={
                "Authorization": auth, "Origin": f"https://{host}", "X-Integration-Key": "strip-test",
                "X-Forwarded-Proto": "http",
            })
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["Permissions-Policy"], "microphone=(self), camera=()")
            result = response.json()
            self.assertEqual(result["scheme"], "https")
            self.assertEqual(result["host"], host)
            self.assertEqual(result["origin"], f"https://{host}")
            self.assertEqual(json.loads(result["body"]), {"language": "hi"})
            self.assertIsNone(result["authorization"])
            self.assertIsNone(result["integration"])

    def test_one_tap_tester_access_keeps_admin_routes_blocked(self):
        password = "b" * 20
        code, session = share_credentials(password)
        with serve(ThreadingHTTPServer(("127.0.0.1", 0), Upstream)) as upstream, \
                serve(make_server(0, upstream, password)) as proxy, \
                httpx.Client(base_url=f"http://127.0.0.1:{proxy}",
                             headers={"Host": "test-phone.trycloudflare.com"}, trust_env=False) as client:
            self.assertEqual(client.get("/try/" + "0" * 32).status_code, 404)
            assert code != session
            joined = client.get("/try/" + code)
            self.assertEqual(joined.status_code, 303)
            self.assertEqual(joined.headers["location"], "/")
            cookie = joined.headers["set-cookie"]
            self.assertIn("Secure; HttpOnly; SameSite=Lax", cookie)
            self.assertNotIn(code, cookie)
            header = {"Cookie": f"{SESSION_COOKIE}={session}"}
            home = client.get("/", headers=header)
            self.assertEqual(home.status_code, 200)
            self.assertIsNone(home.json()["cookie"])
            self.assertEqual(client.get("/openapi.json", headers=header).status_code, 404)
            self.assertEqual(client.post("/v1/staff/demo-receipts", headers=header).status_code, 404)
