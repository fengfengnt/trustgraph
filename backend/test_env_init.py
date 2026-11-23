import secrets
from dataclasses import dataclass
from hmac import compare_digest

from psycopg.pq import TransactionStatus
from psycopg.rows import dict_row

from auth import password_hash
from test_env_config import LaneConfig


COMPANY_ROLES = {"buyer": "采购商", "supplier": "供应商"}


class IdentityConflict(ValueError):
    pass


@dataclass(frozen=True)
class SyncResult:
    added: int
    updated: int
    revoked_sessions: int
    summary: str


def _sync_company(db, company):
    role = COMPANY_ROLES[company.kind]
    current = db.execute("""
        SELECT c.name, c.role, m.workspace
        FROM companies c LEFT JOIN test_env_company_identity m ON m.company_id=c.id
        WHERE c.id=%s
    """, (company.id,)).fetchone()
    if current:
        if current["role"] != role or current["workspace"] != company.workspace:
            raise IdentityConflict(f"公司 {company.id} 的类型、配置归属或 Workspace 冲突")
        if current["name"] != company.name:
            db.execute("UPDATE companies SET name=%s WHERE id=%s", (company.name, company.id))
            return 0, 1
        return 0, 0

    if db.execute("SELECT company_id FROM test_env_company_identity WHERE workspace=%s",
                  (company.workspace,)).fetchone():
        raise IdentityConflict(f"公司 {company.id} 的 Workspace 已绑定其他公司")
    db.execute("INSERT INTO companies (id, name, role) VALUES (%s, %s, %s)", (company.id, company.name, role))
    db.execute("INSERT INTO test_env_company_identity VALUES (%s, %s)", (company.id, company.workspace))
    return 1, 0


def _sync_admin(db, admin, company_id=None):
    role = "company_admin" if company_id else "platform_admin"
    current = db.execute("""
        SELECT display_name, role, company_id, password_salt, password_hash,
               EXISTS (SELECT 1 FROM test_env_user_identity m WHERE m.username=u.username) AS managed
        FROM app_users u WHERE username=%s FOR UPDATE""", (admin.username,)).fetchone()
    if current is None:
        salt = secrets.token_bytes(16)
        db.execute("""
            INSERT INTO app_users (username, display_name, role, company_id, password_salt, password_hash)
            VALUES (%s, %s, %s, %s, %s, %s)
        """, (admin.username, admin.display_name, role, company_id, salt, password_hash(admin.password, salt)))
        db.execute("INSERT INTO test_env_user_identity VALUES (%s)", (admin.username,))
        return 1, 0, 0
    if not current["managed"] or (current["role"], current["company_id"]) != (role, company_id):
        raise IdentityConflict("账号的角色、公司归属或配置归属冲突")

    old_salt = current["password_salt"]
    if not compare_digest(password_hash(admin.password, old_salt), current["password_hash"]):
        salt = secrets.token_bytes(16)
        db.execute("""
            UPDATE app_users SET display_name=%s, password_salt=%s, password_hash=%s,
                                 failed_attempts=0, failed_at=NULL
            WHERE username=%s
        """, (admin.display_name, salt, password_hash(admin.password, salt), admin.username))
        revoked = db.execute("DELETE FROM app_sessions WHERE username=%s", (admin.username,)).rowcount
        return 0, 1, revoked
    if current["display_name"] != admin.display_name:
        db.execute("UPDATE app_users SET display_name=%s WHERE username=%s", (admin.display_name, admin.username))
        return 0, 1, 0
    return 0, 0, 0


def sync_identities(conn, settings: LaneConfig) -> SyncResult:
    """Sync inside the caller's transaction after applying both schema files."""
    if conn.autocommit and conn.info.transaction_status == TransactionStatus.IDLE:
        raise ValueError("身份同步需要调用方事务")
    with conn.cursor(row_factory=dict_row) as db:
        if db.execute("SELECT current_database() AS database").fetchone()["database"] != settings.database:
            raise IdentityConflict("当前数据库与验收配置不匹配")
        with conn.transaction():
            db.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"ontology-test-identities:{settings.lane}",))
            owner = db.execute("SELECT lane, origin FROM test_env_identity_lane").fetchone()
            if owner is None:
                db.execute("INSERT INTO test_env_identity_lane (lane, origin) VALUES (%s, %s)",
                           (settings.lane, settings.origin))
            elif (owner["lane"], owner["origin"]) != (settings.lane, settings.origin):
                raise IdentityConflict("数据库已归属另一验收环境")

            added, updated, revoked = _sync_admin(db, settings.platform_admin)
            for company in settings.companies:
                new, changed = _sync_company(db, company)
                added += new
                updated += changed
                for admin in company.admins:
                    new, changed, deleted = _sync_admin(db, admin, company.id)
                    added += new
                    updated += changed
                    revoked += deleted
    return SyncResult(added, updated, revoked, f"已同步 {settings.lane} 环境的公司和管理员")
