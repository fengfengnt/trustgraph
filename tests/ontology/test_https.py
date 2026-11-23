import importlib
import json
import os
from pathlib import Path
import ssl
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
import httpx
from websockets.sync.client import connect

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))
from test_env_config import ORIGINS, load_config


class TestLaneReadiness(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.marker = Path(directory.name) / "ready.json"
        self.target = {
            "lane": "manual", "database_id": "ontology_manual", "workspace_ids": ["manual-buyer"],
        }
        self.db = MagicMock()
        self.db.execute.side_effect = self.query
        self.owner = {"lane": "manual", "origin": ORIGINS["manual"]}
        self.database_id = self.database_user = "ontology_manual"
        self.bindings = [{"company_id": "buyer", "workspace": "manual-buyer"}]
        env = patch.dict(os.environ, {
            "ONTOLOGY_TEST_LANE": "manual",
            "ONTOLOGY_TEST_DATABASE": "ontology_manual",
            "ONTOLOGY_TEST_DB_USER": "ontology_manual",
            "ONTOLOGY_TEST_READY_FILE": str(self.marker),
            "ONTOLOGY_ALLOWED_HOSTS": "ontology.lvh.me",
            "TRUSTGRAPH_URL": "http://tg-gateway:8088",
            "TRUSTGRAPH_WORKSPACE": "manual-buyer",
            "TRUSTGRAPH_TOKEN": "test-token",
            "TRUSTGRAPH_FLOW": "pilot",
            "TRUSTGRAPH_COLLECTION": "approved",
        })
        env.start()
        self.main = importlib.reload(importlib.import_module("main"))
        self.addCleanup(importlib.reload, self.main)
        self.addCleanup(env.stop)
        database = patch.object(self.main, "database")
        database.start().return_value.__enter__.return_value = self.db
        self.addCleanup(database.stop)

    def query(self, sql):
        result = MagicMock()
        if "current_database()" in sql:
            result.fetchone.return_value = {"database_id": self.database_id, "database_user": self.database_user}
        elif "test_env_identity_lane" in sql:
            result.fetchone.return_value = self.owner
        elif "test_env_company_identity" in sql:
            result.fetchall.return_value = self.bindings
        return result

    def test_bootstrapped_lane_requires_matching_sample_marker(self):
        with TestClient(self.main.app, base_url=ORIGINS["manual"]) as client:
            self.assertEqual(client.get("/api/session").status_code, 401)
            self.assertEqual(client.get("/api/test-ready").status_code, 503)
            self.marker.write_text(json.dumps({**self.target, "workspace_ids": ["auto-buyer"]}), encoding="utf-8")
            self.assertEqual(client.get("/api/test-ready").status_code, 503)
            self.marker.write_text(json.dumps(self.target), encoding="utf-8")
            ready = client.get("/api/test-ready")
            self.assertEqual(ready.status_code, 200)
            self.assertEqual(ready.json(), {**self.target, "ready": True})
            self.assertEqual(ready.headers["cache-control"], "no-store")
            self.database_user = "postgres"
            self.assertEqual(client.get("/api/test-ready").status_code, 503)

    def test_missing_company_bindings_never_serve_the_lane(self):
        self.bindings.clear()
        self.marker.write_text(json.dumps({**self.target, "workspace_ids": []}), encoding="utf-8")
        with TestClient(self.main.app, base_url=ORIGINS["manual"]) as client:
            self.assertEqual(client.get("/api/test-ready").status_code, 503)
            self.assertEqual(client.get("/api/session").status_code, 503)

    def test_wrong_database_or_runtime_workspace_never_serves_the_lane(self):
        self.marker.write_text(json.dumps(self.target), encoding="utf-8")
        for invalid in ({"TRUSTGRAPH_WORKSPACE": "auto-buyer"}, {"ONTOLOGY_TEST_DATABASE": "ontology_auto"}):
            with self.subTest(invalid=invalid), patch.dict(os.environ, invalid):
                with TestClient(self.main.app, base_url=ORIGINS["manual"]) as client:
                    self.assertEqual(client.get("/api/test-ready").status_code, 503)
                    self.assertEqual(client.get("/api/session").status_code, 503)

    def test_test_lane_requires_exact_host_and_scheme_for_origin_writes(self):
        with TestClient(self.main.app, base_url=ORIGINS["manual"]) as client:
            self.assertEqual(client.get("/api/session", headers={"Host": "localhost"}).status_code, 400)
            for origin in (ORIGINS["auto"], ORIGINS["manual"].replace("https:", "http:"), "null"):
                self.assertEqual(client.post("/api/logout", headers={"Origin": origin}).status_code, 403)
            self.assertEqual(client.post("/api/logout", headers={"Origin": ORIGINS["manual"]}).status_code, 200)


LIVE_PHASE = os.environ.get("ONTOLOGY_TEST_HTTPS_PHASE")
WORKBENCH = "https://trustgraph.lvh.me"


@unittest.skipUnless(LIVE_PHASE, "需要在 Compose 私有网络内显式启用 HTTPS 验证")
class TestLiveHttps(unittest.TestCase):
    def setUp(self):
        self.tls = ssl.create_default_context(cafile=os.environ["ONTOLOGY_TEST_CA_FILE"])
        self.client = httpx.Client(verify=self.tls, timeout=12, trust_env=False)
        self.addCleanup(self.client.close)

    def login_manual(self):
        admin = load_config(Path(os.environ["ONTOLOGY_TEST_CONFIG"])).manual.platform_admin
        return self.client.post(f'{ORIGINS["manual"]}/api/login', headers={"Origin": ORIGINS["manual"]},
                                json={"username": admin.username, "password": admin.password})

    @unittest.skipUnless(LIVE_PHASE == "manual-only", "需要自动和空环境均未启动")
    def test_manual_https_survives_inactive_profiles(self):
        self.assertEqual(self.client.get(ORIGINS["manual"]).status_code, 200)
        self.assertEqual(self.login_manual().status_code, 200)
        for lane in ("auto", "empty"):
            with self.subTest(lane=lane):
                self.assertEqual(self.client.get(ORIGINS[lane]).status_code, 503)
                self.assertEqual(self.client.get(f"{ORIGINS[lane]}/api/test-ready").status_code, 503)
                self.assertEqual(self.client.get(f"{ORIGINS[lane]}/api/session").status_code, 503)
                self.assertEqual(self.client.post(f"{ORIGINS[lane]}/api/login", json={}).status_code, 503)

    def test_unknown_host_is_rejected(self):
        self.assertEqual(self.client.get(ORIGINS["manual"], headers={"Host": "unknown.lvh.me"}).status_code, 421)
        self.assertEqual(self.client.get(ORIGINS["manual"], headers={"Host": "ontology-auto.lvh.me"}).status_code, 421)

    @unittest.skipUnless(LIVE_PHASE == "lanes-ready", "需要手工和固定自动化样例")
    def test_cookie_and_origin_are_host_scoped(self):
        manual = ORIGINS["manual"]
        auto = ORIGINS["auto"]
        login = self.login_manual()
        self.assertEqual(login.status_code, 200)
        cookie = login.headers["Set-Cookie"]
        attributes = {item.strip().partition("=")[0].lower() for item in cookie.split(";")[1:]}
        self.assertIn("secure", attributes)
        self.assertIn("httponly", attributes)
        self.assertNotIn("domain", attributes)
        self.assertEqual(self.client.get(f"{manual}/api/session").status_code, 200)
        target = self.client.get(f"{auto}/api/test-ready")
        self.assertEqual(target.status_code, 200)
        self.assertEqual(target.json()["lane"], "auto")
        replay = self.client.get(f"{auto}/api/session", headers={"Cookie": cookie.split(";", 1)[0]})
        self.assertEqual(replay.status_code, 401)
        self.assertEqual(self.client.post(f"{manual}/api/logout", headers={"Origin": auto}).status_code, 403)

    def test_workbench_http_and_websocket(self):
        self.assertEqual(self.client.get(WORKBENCH).status_code, 200)
        ws = "wss://" + WORKBENCH.removeprefix("https://") + "/api/v1/socket"
        with connect(ws, ssl=self.tls, origin=WORKBENCH, proxy=None, open_timeout=12) as socket:
            self.assertEqual(socket.response.status_code, 101)
