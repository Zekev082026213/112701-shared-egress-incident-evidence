"""Web 工作台与 JSON API 的端到端冒烟测试（内存端口，无第三方依赖）。"""
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.client import HTTPConnection
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import webapp

RECORDS = Path(__file__).with_name("records")


class WebAppTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        state = Path(cls._tmp.name) / "web-state.json"
        cls.httpd = webapp.build_server(
            "127.0.0.1", 0, state_path=state, records_dir=RECORDS)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=3)
        cls._tmp.cleanup()

    def _get(self, path):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=5) as resp:
            return resp.status, resp.read().decode("utf-8"), dict(resp.headers)

    def _post_json(self, path, payload):
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read().decode())

    def test_dashboard_renders_canonical_state(self):
        status, body, _ = self._get("/")
        self.assertEqual(status, 200)
        self.assertIn("离线研判", body)
        self.assertIn("sample-c", body)
        self.assertIn("daily-sync", body)
        # 标准场景结案后的状态也应渲染。
        self.assertIn("case-c", body)

    def test_api_overview_and_triage(self):
        status, body, _ = self._get("/api/overview")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertGreaterEqual(data["observations"], 3)
        ids = {i["id"] for i in data["incidents"]}
        self.assertEqual(ids, {"case-e", "case-c"})

        _, triage_body, _ = self._get("/api/triage")
        triage = json.loads(triage_body)
        self.assertTrue(triage["overlap_groups"])

    def test_api_call_closure_blocked_for_pending_case(self):
        status, payload = self._post_json("/api/call/closure_check",
                                          {"incident_id": "case-c", "at": 90})
        self.assertEqual(status, 200)
        self.assertFalse(payload["result"]["closable"])

    def test_api_rejects_stale_renewal_with_400(self):
        status, payload = self._post_json("/api/call/renew_mitigation", {
            "mitigation_id": "mitigate-1", "new_until": 95, "at": 78,
            "basis": ["case-e"], "approval": "recorded",
        })
        self.assertEqual(status, 400)
        self.assertEqual(payload["code"], "stale_basis_rejected")

    def test_unknown_api_method_400(self):
        status, payload = self._post_json("/api/call/drop_database", {})
        self.assertEqual(status, 400)
        self.assertEqual(payload["code"], "not_found")

    def test_form_action_redirects_and_persists(self):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        body = ("incident_id=case-c&message=" + urllib.parse.quote("浏览器表单通知测试")
                + "&at=91")
        conn.request("POST", "/action/notify", body=body,
                     headers={"Content-Type": "application/x-www-form-urlencoded"})
        response = conn.getresponse()
        self.assertEqual(response.status, 303)
        response.read()
        conn.close()

        _, body, _ = self._get("/api/notifications")
        notes = json.loads(body)
        self.assertTrue(any("浏览器表单通知测试" in n["message"] for n in notes))

    def test_form_rejection_redirects_with_error(self):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        body = ("scope=shared&until=120&approval=recorded"
                "&basis=%5B%7B%22total%22%3A2480%7D%5D")
        # basis 文本是逗号分隔 id；这里给的不是合法 id，且未勾选整面核准 -> 仍应拒绝。
        conn.request("POST", "/action/mitigate", body=body,
                     headers={"Content-Type": "application/x-www-form-urlencoded"})
        response = conn.getresponse()
        self.assertEqual(response.status, 303)
        location = response.getheader("Location")
        response.read()
        self.assertIn("err=", location)


if __name__ == "__main__":
    unittest.main()
