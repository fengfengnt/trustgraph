import os
import sqlite3
import unittest
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory


ROOT = Path(__file__).parent


def lane_toml(lane, host):
    return f'''
[{lane}]
origin = "https://{host}.lvh.me"
database = "ontology_{lane}"
company_password_file = "{lane}-company.secret"

[{lane}.platform_admin]
username = "Administrator"
display_name = "测试管理员"
password_file = "{lane}-admin.secret"

[[{lane}.companies]]
id = "{lane}-buyer"
name = "测试采购商"
kind = "buyer"
workspace = "{lane}-buyer-ws"

[[{lane}.companies.admins]]
username = "Buyer.Admin"
display_name = "采购管理员"

[[{lane}.companies]]
id = "{lane}-supplier"
name = "测试供应商"
kind = "supplier"
workspace = "{lane}-supplier-ws"

[[{lane}.companies.admins]]
username = "Supplier.Admin"
display_name = "供应商管理员"
password_file = "{lane}-supplier.secret"
'''


class IdentityStore:
    """Keep SQL constraints and savepoints real; substitute PostgreSQL-only primitives."""

    autocommit = False

    def __init__(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = lambda cursor, row: dict(zip((col[0] for col in cursor.description), row))
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript((ROOT / "schema.sql").read_text(encoding="utf-8").split(
            "CREATE TABLE IF NOT EXISTS template_candidates")[0])
        self.db.executescript((ROOT / "test_env_state.sql").read_text(encoding="utf-8"))

    def execute(self, sql, params=()):
        if "current_database()" in sql:
            sql = "SELECT 'ontology_auto' AS database"
        if "pg_advisory_xact_lock" in sql:
            return self.db.execute("SELECT 1")
        return self.db.execute(sql.replace("%s", "?").removesuffix(" FOR UPDATE"), params)

    def cursor(self, *, row_factory):
        return nullcontext(self)

    @contextmanager
    def transaction(self):
        self.db.execute("SAVEPOINT identity_sync")
        try:
            yield
        except Exception:
            self.db.execute("ROLLBACK TO identity_sync")
            raise
        finally:
            self.db.execute("RELEASE identity_sync")


class IdentityInitTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "test-config.toml"
        self.config = lane_toml("manual", "ontology") + lane_toml("auto", "ontology-auto")
        for lane in ("manual", "auto"):
            for role in ("company", "admin", "supplier"):
                secret = self.path.parent / f"{lane}-{role}.secret"
                secret.write_text(f"unit-only-{lane}-{role}\n", encoding="utf-8")
                secret.chmod(0o600)

    def load(self, config):
        from test_env_config import load_config

        self.path.write_text(config, encoding="utf-8")
        self.path.chmod(0o600)
        return load_config(self.path)

    def test_config_rejects_cross_lane_workspace_and_duplicate_login(self):
        config = self.load(self.config)
        self.assertEqual(config.auto.platform_admin.username, "administrator")
        self.assertEqual(config.manual.platform_admin.username, "administrator")
        self.assertEqual(config.auto.companies[1].admins[0].password, "unit-only-auto-supplier")
        self.assertNotIn("unit-only", repr(config))
        for original, replacement in (
            ('username = "Buyer.Admin"', 'username = "ADMINISTRATOR"'),
            ('workspace = "auto-buyer-ws"', 'workspace = "manual-buyer-ws"'),
            ('id = "auto-supplier"', 'id = "auto-buyer"'),
            ('https://ontology-auto.lvh.me', 'https://public.example'),
            ('https://ontology-auto.lvh.me', 'https://ontology-auto.lvh.me:444'),
            ('"ontology_auto"', '"ontology_manual"'),
        ):
            with self.subTest(field=original), self.assertRaises(ValueError):
                self.load(self.config.replace(original, replacement, 1))

    def test_config_rejects_workspace_ids_that_cannot_map_to_storage(self):
        original = 'workspace = "auto-buyer-ws"'
        for workspace in ("auto_buyer_ws", "7-auto-buyer", "a" * 49):
            with self.subTest(workspace=workspace), self.assertRaisesRegex(ValueError, "Workspace"):
                self.load(self.config.replace(original, f'workspace = "{workspace}"'))
        workspace = "a" * 48
        config = self.load(self.config.replace(original, f'workspace = "{workspace}"'))
        self.assertEqual(config.auto.companies[0].workspace, workspace)

    @unittest.skipIf(os.name == "nt", "POSIX file modes are checked on WSL and Linux")
    def test_config_rejects_shared_secret_and_config_file(self):
        from test_env_config import load_config

        self.load(self.config)
        secret = self.path.parent / "auto-company.secret"
        secret.chmod(0o644)
        with self.assertRaises(ValueError):
            load_config(self.path)
        secret.chmod(0o600)
        self.path.chmod(0o644)
        with self.assertRaises(ValueError):
            load_config(self.path)

    def test_sync_conflict_rolls_back_and_password_rotation_revokes_only_target(self):
        from auth import password_hash
        from test_env_init import sync_identities

        conn = IdentityStore()
        self.addCleanup(conn.db.close)
        settings = self.load(self.config).auto

        with self.assertRaises(ValueError):
            sync_identities(conn, self.load(self.config).manual)
        conn.db.execute("BEGIN")
        first = sync_identities(conn, settings)
        self.assertEqual((first.added, first.updated, first.revoked_sessions), (5, 0, 0))
        for username in ("buyer.admin", "supplier.admin"):
            conn.execute("INSERT INTO app_sessions VALUES (%s, %s, %s)",
                         (username.encode(), username, "2030-01-01"))
        conn.db.commit()

        def users():
            return conn.execute("SELECT * FROM app_users ORDER BY username").fetchall()

        def sessions():
            return conn.execute("SELECT username FROM app_sessions ORDER BY username").fetchall()

        initial_users = users()
        initial_sessions = sessions()
        conn.db.execute("BEGIN")
        repeat = sync_identities(conn, settings)
        self.assertEqual((repeat.added, repeat.updated, repeat.revoked_sessions), (0, 0, 0))
        self.assertEqual(users(), initial_users)
        self.assertEqual(sessions(), initial_sessions)

        buyer, supplier = settings.companies
        new_company = replace(buyer, id="auto-extra", workspace="auto-extra-ws",
                              admins=(replace(buyer.admins[0], username="new.admin"),))
        wrong_tenant = replace(supplier, admins=buyer.admins)
        with self.assertRaises(ValueError):
            sync_identities(conn, replace(settings, companies=(new_company, wrong_tenant)))
        conn.db.commit()
        self.assertEqual(conn.execute("SELECT id FROM companies ORDER BY id").fetchall(),
                         [{"id": "auto-buyer"}, {"id": "auto-supplier"}])
        self.assertEqual(users(), initial_users)
        self.assertEqual(sessions(), initial_sessions)

        conn.db.execute("BEGIN")
        name_only = replace(buyer.admins[0], display_name="只修改名称")
        renamed = sync_identities(conn, replace(settings, companies=(replace(buyer, admins=(name_only,)), supplier)))
        self.assertEqual((renamed.added, renamed.updated, renamed.revoked_sessions), (0, 1, 0))
        self.assertEqual(users()[1], {**initial_users[1], "display_name": "只修改名称"})
        self.assertEqual(sessions(), initial_sessions)
        conn.db.rollback()

        conn.db.execute("BEGIN")
        rotate = replace(buyer.admins[0], password="unit-rotated-buyer", display_name="改名测试")
        result = sync_identities(conn, replace(settings, companies=(replace(buyer, admins=(rotate,)),)))
        self.assertEqual((result.added, result.updated, result.revoked_sessions), (0, 1, 1))
        self.assertNotIn("unit-rotated", repr(result))
        record = conn.execute("SELECT * FROM app_users WHERE username=%s", ("buyer.admin",)).fetchone()
        self.assertEqual(record["display_name"], "改名测试")
        self.assertEqual(record["password_hash"], password_hash("unit-rotated-buyer", record["password_salt"]))
        self.assertEqual(sessions(), [{"username": "supplier.admin"}])
        self.assertEqual(users()[-1], initial_users[-1])
        self.assertEqual(conn.execute("SELECT id FROM companies WHERE id='auto-supplier'").fetchone(),
                         {"id": "auto-supplier"})
        with self.assertRaises(ValueError):
            sync_identities(conn, replace(settings, companies=(replace(new_company, workspace=supplier.workspace),)))
        conn.db.rollback()
        self.assertEqual(users(), initial_users)
        self.assertEqual(sessions(), initial_sessions)


if __name__ == "__main__":
    unittest.main()
