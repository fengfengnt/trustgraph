import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx

from test_env_config import AdminConfig, CompanyConfig, LaneConfig


class TrustGraphWorkspaceTests(unittest.TestCase):
    def setUp(self):
        private = tempfile.TemporaryDirectory()
        self.addCleanup(private.cleanup)
        self.root = Path(private.name)
        admin = self.root / "trustgraph-admin-token"
        admin.write_text("tg_admin", encoding="utf-8")
        admin.chmod(0o600)
        env = patch.dict("os.environ", {
            "ONTOLOGY_TEST_STATE_DIR": str(self.root),
        })
        env.start()
        self.addCleanup(env.stop)
        self.company = CompanyConfig("buyer-one", "Buyer", "buyer", "company-workspace", ())
        self.lane = LaneConfig("auto", "https://ontology-auto.lvh.me", "ontology_auto", AdminConfig("test-admin", "Admin", "fixture-password"), (self.company,))
        self.server = LocalGateway()
        transport = patch("httpx.post", side_effect=self.server.post)
        transport.start()
        self.addCleanup(transport.stop)

    def test_workspace_reuse_and_foreign_binding_rejection(self):
        from test_env_trustgraph import WorkspaceError, ensure_workspace

        first = ensure_workspace(self.lane, self.company)
        self.assertEqual(first.workspace_id, "company-workspace")
        self.assertEqual(first.company_id, "buyer-one")
        self.assertEqual(first, ensure_workspace(self.lane, self.company))
        self.assertEqual(self.server.created_keys, 1)
        self.assertEqual(first.runtime_env()["TRUSTGRAPH_BUYER_ONE_COLLECTION"], "approved")
        foreign = CompanyConfig("buyer-two", "Other", "buyer", "company-workspace", ())
        foreign_lane = LaneConfig(self.lane.lane, self.lane.origin, self.lane.database,
                                  self.lane.platform_admin, (foreign,))
        with self.assertRaisesRegex(WorkspaceError, "归属"):
            ensure_workspace(foreign_lane, foreign)
        self.assertEqual(self.server.created_keys, 1)

    def test_probe_requires_scoped_storage_and_queue(self):
        from test_env_trustgraph import ensure_workspace, probe_workspace

        binding = ensure_workspace(self.lane, self.company)
        with patch("test_env_trustgraph.connect") as socket:
            self.assertTrue(probe_workspace(binding).ready)
            parse = self.server.flows.pop("ontology-docling-parse")
            result = probe_workspace(binding)
            self.assertFalse(result.ready)
            self.assertIn("ontology-docling-parse", " ".join(result.failures))
            self.server.flows["ontology-docling-parse"] = parse
            parse["interfaces"]["document-load"]["flow"] = "flow:tg:document-load:foreign-workspace:ontology-docling-parse"
            self.assertFalse(probe_workspace(binding).ready)

            self.server.collections.pop("ontology-document-search")
            socket.side_effect = OSError("unavailable")
            result = probe_workspace(binding)
            self.assertIn("缺少 TrustGraph 集合 ontology-document-search", result.failures)
            self.assertTrue(any("WebSocket" in failure for failure in result.failures))

            self.server.writer_workspace = "foreign-workspace"
            result = probe_workspace(binding)
            self.assertFalse(result.ready)
            self.assertIn("IAM", " ".join(result.failures))


class LocalGateway:
    def __init__(self):
        self.workspace = None
        self.writer = None
        self.writer_workspace = "company-workspace"
        self.created_keys = 0
        self.blueprints = {}
        self.flows = {}
        self.collections = {}

    def post(self, url, *, json, headers, **kwargs):
        result = self.handle(url, json, headers.get("Authorization"))
        return httpx.Response(200, json=result, request=httpx.Request("POST", url))

    def handle(self, url, body, authorization):
        import json

        operation = body.get("operation")
        if operation == "list-workspaces":
            return {"workspaces": [self.workspace] if self.workspace else []}
        if operation == "create-workspace":
            self.workspace = body["workspace_record"]
            return {"workspace": self.workspace}
        if operation == "list-users":
            return {"users": [self.writer] if self.writer else []}
        if operation == "create-user":
            self.writer = {"id": "writer-id", "username": body["user"]["username"], "default_workspace": body["workspace"],
                           "roles": ["writer"], "enabled": True}
            return {"user": self.writer}
        if operation == "create-api-key":
            self.created_keys += 1
            return {"api_key_plaintext": "tg_writer", "api_key": {"id": "key-id", "name": body["key"]["name"]}}
        if operation == "list-api-keys":
            return {"api_keys": []}
        if operation == "whoami":
            if authorization == "Bearer tg_writer":
                return {"user": {**self.writer, "default_workspace": self.writer_workspace}}
            raise AssertionError("Expected the scoped writer bearer")
        if operation == "list-blueprints":
            return {"blueprint-names": list(self.blueprints)}
        if operation == "put-blueprint":
            self.blueprints[body["blueprint-name"]] = body["blueprint-definition"]
            return {}
        if operation == "get-blueprint":
            return {"blueprint-definition": self.blueprints[body["blueprint-name"]]}
        if operation == "list-flows":
            return {"flow-ids": list(self.flows)}
        if operation == "start-flow":
            definition = json.loads(self.blueprints[body["blueprint-name"]])
            self.flows[body["flow-id"]] = {
                "blueprint-name": body["blueprint-name"], "parameters": body.get("parameters", {}),
                "interfaces": {name: {direction: topic.format(workspace=body["workspace"], id=body["flow-id"])
                                      for direction, topic in endpoints.items()}
                               for name, endpoints in definition["interfaces"].items()},
            }
            return {}
        if operation == "get-flow":
            return {"flow": json.dumps(self.flows[body["flow-id"]])}
        if operation == "list-collections":
            return {"collections": list(self.collections.values())}
        if operation == "update-collection":
            self.collections[body["collection"]] = {"collection": body["collection"], "name": body["name"],
                                                   "description": body["description"], "tags": body["tags"]}
            return {"collections": [self.collections[body["collection"]]]}
        if operation == "list-documents":
            return {"document-metadatas": []}
        if url.endswith("/sparql"):
            return {"bindings": []}
        if url.endswith("/triples"):
            return {"triples": []}
        if url.endswith("embeddings"):
            return {"entities": [], "ids": []}
        raise AssertionError(f"Unexpected gateway operation {operation} at {url}")


if __name__ == "__main__":
    unittest.main()
