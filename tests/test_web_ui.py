"""Integration tests for the Web GUI HTTP server."""

import json
import shutil
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

from icloud_eagle_sync.web_server import create_server


class TestWebServer(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="icloud_eagle_gui_test_"))
        self.icloud = self.tmp / "iCloud"
        self.eagle = self.tmp / "Backup.library"
        self.icloud.mkdir()
        (self.eagle / "images").mkdir(parents=True)

        # Seed one iCloud file and one Eagle file with identical content but conflicting readable names
        (self.icloud / "京都红叶.jpg").write_bytes(b"SAME_IMAGE_CONTENT_123")
        info_dir = self.eagle / "images" / "EG100.info"
        info_dir.mkdir(parents=True)
        (info_dir / "日本旅行红叶.jpg").write_bytes(b"SAME_IMAGE_CONTENT_123")
        (info_dir / "metadata.json").write_text(
            json.dumps(
                {
                    "id": "EG100",
                    "name": "日本旅行红叶",
                    "ext": "jpg",
                    "isDeleted": False,
                    "lastModified": 1700000000000,
                }
            ),
            encoding="utf-8",
        )

        self.server = create_server(host="127.0.0.1", port=0)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _get(self, path: str):
        with urllib.request.urlopen(f"{self.base_url}{path}", timeout=10) as resp:
            return resp.status, resp.read().decode("utf-8")

    def _post_json(self, path: str, body: dict):
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_static_assets_served(self):
        status, html = self._get("/")
        self.assertEqual(status, 200)
        self.assertIn("iCloud ⇄ Eagle", html)

        status_css, _ = self._get("/style.css")
        self.assertEqual(status_css, 200)

        status_js, _ = self._get("/app.js")
        self.assertEqual(status_js, 200)

    def test_scan_endpoint_produces_plan_and_conflicts(self):
        status, res = self._post_json(
            "/api/scan",
            {
                "icloud_dir": str(self.icloud),
                "eagle_library": str(self.eagle),
                "conflict_policy": "readable",
            },
        )
        self.assertEqual(status, 200)
        job_id = res["job_id"]

        # Poll job until done
        job_data = None
        for _ in range(50):
            _, raw = self._get(f"/api/job/{job_id}")
            job_data = json.loads(raw)
            if job_data["status"] != "running":
                break
            time.sleep(0.05)

        self.assertIsNotNone(job_data)
        self.assertEqual(job_data["status"], "done")
        plan = job_data["plan"]
        self.assertEqual(plan["counts"]["conflicts"], 1)
        self.assertEqual(plan["conflicts"][0]["icloud_name"], "京都红叶")
        self.assertEqual(plan["conflicts"][0]["eagle_name"], "日本旅行红叶")


if __name__ == "__main__":
    unittest.main()
