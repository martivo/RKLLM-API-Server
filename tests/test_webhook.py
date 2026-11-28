"""python -m unittest tests.test_webhook   (standard library only, no model needed)"""
import json
import queue
import sys
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import wa_agent

GRAFANA = {
    "status": "firing",
    "alerts": [{
        "status": "firing",
        "labels": {"alertname": "DiskFull", "instance": "pi", "mount": "/"},
        "annotations": {"summary": "/ is 96% full"},
        "fingerprint": "abc123",
    }],
}


class Webhook(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        wa_agent.WEBHOOK_TOKEN = "secret"
        cls.inbox = queue.Queue()
        cls.server = wa_agent.start_webhook(cls.inbox, port=0)
        cls.url = f"http://127.0.0.1:{cls.server.server_address[1]}/"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def post(self, body, token="secret", query=""):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        req = urllib.request.Request(self.url + query, data=data)
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            return urllib.request.urlopen(req, timeout=5).status
        except urllib.error.HTTPError as exc:
            return exc.code

    def test_token_is_required(self):
        self.assertEqual(self.post(b"hello", token=""), 401)
        self.assertEqual(self.post(b"hello", token="wrong"), 401)
        self.assertTrue(self.inbox.empty())

    def test_alert_without_agent_annotation_is_only_passed_on(self):
        self.assertEqual(self.post(GRAFANA), 202)
        self.assertEqual(self.inbox.get(timeout=2),
                         ("say", None, "firing: DiskFull / is 96% full (instance=pi, mount=/)"))
        self.assertEqual(self.post(GRAFANA), 200)          # repeat of the same alert
        self.assertTrue(self.inbox.empty())

    def test_alert_with_agent_annotation_is_investigated_until_resolved(self):
        alert = json.loads(json.dumps(GRAFANA).replace("abc123", "def456"))
        alert["alerts"][0]["annotations"]["agent"] = "run df -h /"
        self.assertEqual(self.post(alert), 202)
        self.assertEqual(self.inbox.get(timeout=2),
                         ("event", None, "firing: DiskFull / is 96% full (instance=pi, mount=/)\n"
                                         "What to check: run df -h /"))
        resolved = json.loads(json.dumps(alert).replace("firing", "resolved"))
        self.assertEqual(self.post(resolved), 202)
        kind, _chat, text = self.inbox.get(timeout=2)
        self.assertEqual(kind, "say")
        self.assertNotIn("What to check", text)

    def test_plain_text_and_query_token(self):
        self.assertEqual(self.post(b"the garage door is open", token="", query="?token=secret"), 202)
        self.assertEqual(self.inbox.get(timeout=2), ("event", None, "the garage door is open"))
        self.assertEqual(self.post({"text": "backup failed"}), 202)
        self.assertEqual(self.inbox.get(timeout=2), ("event", None, "backup failed"))

    def test_empty_and_oversized_bodies_are_refused(self):
        self.assertEqual(self.post(b""), 413)
        self.assertEqual(self.post(b"x" * 70000), 413)


if __name__ == "__main__":
    unittest.main()
