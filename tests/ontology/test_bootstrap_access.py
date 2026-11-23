"""HTTPS acceptance cases for test environments and application identities."""

from dataclasses import replace
from hashlib import sha256
from hmac import compare_digest
from secrets import token_urlsafe

from tests.ontology.runtime import COMPANY_ROLES, CaseContext, EnvironmentBlocked


def _status(response, expected):
    assert response.status_code == expected, f"expected HTTP {expected}, got {response.status_code}"
    return response


def _ready(ctx):
    actual = _status(ctx.client.get("/api/test-ready"), 200).json()
    assert actual == {
        "ready": True,
        "lane": ctx.target.lane,
        "database_id": ctx.target.database_id,
        "workspace_ids": list(ctx.target.workspace_ids),
    }
    return actual


def _company(ctx, role=None, *, identity="default"):
    company = ctx.credentials(role, identity=identity).company_id
    if not company:
        raise EnvironmentBlocked("test company identity unavailable")
    return company


def _managed_admin(connection, username, company_id):
    record = connection.execute("""
        SELECT u.display_name,u.company_id,u.role,u.password_salt,u.password_hash
        FROM app_users u JOIN test_env_user_identity i USING (username)
        WHERE username=%s FOR UPDATE OF u
    """, (username,)).fetchone()
    role = "platform_admin" if company_id is None else "company_admin"
    if record is None or (record["company_id"], record["role"]) != (company_id, role):
        raise EnvironmentBlocked("expected managed test account unavailable")
    return record


def _matches_password(record, password):
    from auth import password_hash

    return compare_digest(password_hash(password, record["password_salt"]), record["password_hash"])


def _identity_settings(ctx, connection, aliases):
    from test_env_config import AdminConfig, CompanyConfig, LaneConfig

    connection.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"ontology-test-identities:{ctx.target.lane}",))

    def admin(credential):
        record = _managed_admin(connection, credential.username, credential.company_id)
        if not _matches_password(record, credential.password):
            raise EnvironmentBlocked("configured test account password does not match")
        return AdminConfig(credential.username, record["display_name"], credential.password)

    companies = {}
    for role, identity in aliases:
        credential = ctx.credentials(role, identity=identity)
        record = connection.execute("""
            SELECT c.id, c.name, c.role, i.workspace FROM companies c
            JOIN test_env_company_identity i ON i.company_id=c.id WHERE c.id=%s
        """, (credential.company_id,)).fetchone()
        if (record is None or record["role"] != COMPANY_ROLES[role]
                or record["workspace"] not in ctx.target.workspace_ids):
            raise EnvironmentBlocked("expected managed test company unavailable")
        company = companies.get(record["id"])
        account = admin(credential)
        if company is None:
            company = CompanyConfig(record["id"], record["name"], role, record["workspace"], (account,))
        else:
            company = replace(company, admins=(*company.admins, account))
        companies[company.id] = company
    platform = ctx.credentials("platform")
    if platform.company_id is not None:
        raise EnvironmentBlocked("configured platform identity has a company")
    return LaneConfig(ctx.target.lane, ctx.base_url, ctx.target.database_id, admin(platform), tuple(companies.values()))


def _managed_identity(connection):
    return (
        connection.execute("SELECT * FROM test_env_identity_lane").fetchall(),
        connection.execute("SELECT * FROM test_env_company_identity ORDER BY company_id").fetchall(),
        connection.execute("SELECT * FROM test_env_user_identity ORDER BY username").fetchall(),
    )


def _initialize_empty(ctx, *, interrupt):
    from test_env_init import IdentityConflict, sync_identities

    with ctx.database() as connection, connection.transaction(force_rollback=True):
        settings = _identity_settings(ctx, connection, [(role, "default") for role in COMPANY_ROLES])
        company_ids = {company.id for company in settings.companies}
        usernames = {settings.platform_admin.username, *(user.username for company in settings.companies
                                                          for user in company.admins)}
        baseline = _managed_identity(connection)
        if ({row["id"] for row in connection.execute("SELECT id FROM companies")} != company_ids
                or {row["username"] for row in connection.execute("SELECT username FROM app_users")} != usernames):
            raise EnvironmentBlocked("empty target has unexpected identities")
        company_ids, usernames = sorted(company_ids), sorted(usernames)
        connection.execute("DELETE FROM test_env_user_identity WHERE username=ANY(%s)", (usernames,))
        connection.execute("DELETE FROM app_users WHERE username=ANY(%s)", (usernames,))
        connection.execute("DELETE FROM test_env_company_identity WHERE company_id=ANY(%s)", (company_ids,))
        connection.execute("DELETE FROM companies WHERE id=ANY(%s)", (company_ids,))
        connection.execute("DELETE FROM test_env_identity_lane WHERE lane=%s AND origin=%s",
                           (settings.lane, settings.origin))
        assert _managed_identity(connection) == ([], [], [])
        if interrupt:
            second = settings.companies[1]
            connection.execute("INSERT INTO companies (id,name,role) VALUES (%s,%s,%s)",
                               (second.id, second.name, COMPANY_ROLES[second.kind]))
            try:
                sync_identities(connection, settings)
            except IdentityConflict:
                assert _managed_identity(connection) == ([], [], [])
                assert connection.execute("SELECT username FROM app_users").fetchall() == []
                assert connection.execute("SELECT id FROM companies").fetchall() == [{"id": second.id}]
            else:
                raise AssertionError("interrupted initialization must roll back the whole identity sync")
            connection.execute("DELETE FROM companies WHERE id=%s", (second.id,))
        outcome = sync_identities(connection, settings)
        assert (outcome.added, outcome.updated, outcome.revoked_sessions) == (5, 0, 0)
        assert _managed_identity(connection) == baseline


def _empty_state(ctx):
    ctx.target.validate("empty")
    expected = {
        _company(ctx, role): name for role, name in COMPANY_ROLES.items()
    }
    assert len(expected) == len(ctx.target.workspace_ids) == 2
    platform = ctx.session("platform")
    listed = _status(platform.get("/api/companies"), 200).json()
    assert len(listed) == 2 and {row["id"]: row["role"] for row in listed} == expected
    for role in COMPANY_ROLES:
        company = _company(ctx, role)
        client = ctx.session(role)
        workspace = _status(client.get(f"/api/companies/{company}"), 200).json()
        assert workspace["terms"] == workspace["facts"] == []
        assert workspace["template"] is None
        assert _status(client.get(f"/api/companies/{company}/tbox-imports"), 200).json() == []
        assert _status(client.get(f"/api/companies/{company}/document-jobs"), 200).json() == []
    _ready(ctx)


def bootstrap_empty(ctx: CaseContext) -> None:
    ctx.target.validate("empty")
    _initialize_empty(ctx, interrupt=False)
    _empty_state(ctx)


def bootstrap_interrupted(ctx: CaseContext) -> None:
    ctx.target.validate("empty")
    _initialize_empty(ctx, interrupt=True)
    _empty_state(ctx)


def bootstrap_idempotent(ctx: CaseContext) -> None:
    from test_env_init import sync_identities

    ctx.target.validate("fixed")
    before = _ready(ctx)
    platform = ctx.session("platform")
    session = _status(platform.get("/api/session"), 200).json()
    with ctx.database() as connection:
        aliases = [(role, alias) for role in COMPANY_ROLES for alias in ("default", "peer")]
        settings = _identity_settings(ctx, connection, [*aliases, ("buyer", "rotation")])
        identities = _managed_identity(connection)
        outcome = sync_identities(connection, settings)
        assert (outcome.added, outcome.updated, outcome.revoked_sessions) == (0, 0, 0)
        assert _managed_identity(connection) == identities
    assert _ready(ctx) == before
    assert _status(platform.get("/api/session"), 200).json() == session
    assert _status(ctx.session("platform").get("/api/companies"), 200).json() == session["companies"]


def auth_scope(ctx: CaseContext) -> None:
    ctx.target.validate("fixed")
    role = ctx.role
    other_role = "supplier" if role == "buyer" else "buyer"
    own, other = _company(ctx), _company(ctx, other_role)
    assert own != other
    own_path, other_path = (f"/api/companies/{company}" for company in (own, other))
    missing = "/api/companies/nonexistent-auth-scope-company"
    _status(ctx.client.get("/api/session"), 401)
    _status(ctx.client.get(own_path), 401)
    company = ctx.session()
    visible = _status(company.get("/api/companies"), 200).json()
    assert [(row["id"], row["role"]) for row in visible] == [(own, COMPANY_ROLES[role])]
    own_workspace = _status(company.get(own_path), 200).json()
    _status(company.get(other_path), 403)
    _status(company.get(other_path + "/tbox-imports"), 403)
    _status(company.get(f"/api/templates/{role}"), 403)
    platform = ctx.session("platform")
    visible = {row["id"]: row["role"] for row in _status(platform.get("/api/companies"), 200).json()}
    assert visible[own] == COMPANY_ROLES[role] and visible[other] == COMPANY_ROLES[other_role]
    assert _status(platform.get(own_path), 200).json() == own_workspace
    assert _status(platform.get(other_path), 200).json() == _status(ctx.session(other_role).get(other_path), 200).json()
    _status(platform.get(missing), 404)


def auth_rotate(ctx: CaseContext) -> None:
    from test_env_init import sync_identities

    ctx.target.validate("fixed")
    fixture = ctx.credentials(identity="rotation")
    default = ctx.credentials()
    peer = ctx.credentials(identity="peer")
    if (fixture.username != "auto-buyer-rotation" or fixture.username in {default.username, peer.username}
            or not fixture.company_id or fixture.company_id != peer.company_id
            or fixture.company_id == default.company_id):
        raise EnvironmentBlocked("dedicated rotation fixture is required")
    first = ctx.session(identity="rotation")
    second = ctx.session(identity="rotation")
    unaffected = ctx.session()
    changed = token_urlsafe(32)
    with ctx.database() as connection:
        settings = _identity_settings(ctx, connection, [(ctx.role, "rotation")])
    company = settings.companies[0]

    def owned_sessions():
        from auth import COOKIE

        return {sha256(token.encode("ascii")).digest() for client in (first, second)
                if (token := client.cookies.get(COOKIE))}

    def rotate(password, *, restoring=False):
        updated = replace(company, admins=(replace(company.admins[0], password=password),))
        with ctx.database() as connection:
            connection.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",
                               (f"ontology-test-identities:{ctx.target.lane}",))
            platform = _managed_admin(connection, settings.platform_admin.username, None)
            account = _managed_admin(connection, fixture.username, fixture.company_id)
            if (not _matches_password(platform, settings.platform_admin.password)
                    or platform["display_name"] != settings.platform_admin.display_name
                    or account["display_name"] != company.admins[0].display_name):
                raise EnvironmentBlocked("rotation fixture settings changed")
            unchanged = _matches_password(account, fixture.password)
            if not unchanged and (not restoring or not _matches_password(account, changed)):
                raise EnvironmentBlocked("rotation fixture credential changed outside this run")

            def scoped_state():
                other_users = connection.execute("""
                    SELECT * FROM app_users WHERE username<>%s ORDER BY username
                """, (fixture.username,)).fetchall()
                other_sessions = connection.execute("""
                    SELECT * FROM app_sessions WHERE username<>%s ORDER BY token_hash
                """, (fixture.username,)).fetchall()
                all_companies = connection.execute("SELECT * FROM companies ORDER BY id").fetchall()
                return _managed_identity(connection), other_users, other_sessions, all_companies

            def account_sessions():
                return {row["token_hash"] for row in connection.execute("""
                    SELECT token_hash FROM app_sessions WHERE username=%s FOR UPDATE
                """, (fixture.username,))}

            sessions = account_sessions()
            owned = owned_sessions()
            if not sessions <= owned or (not restoring and (sessions != owned or len(sessions) != 2)):
                raise EnvironmentBlocked("rotation account has sessions outside this run")
            before = scoped_state()
            should_update = not (restoring and unchanged)
            outcome = sync_identities(connection, replace(settings, companies=(updated,)))
            assert (outcome.added, outcome.updated, outcome.revoked_sessions) == (
                0, int(should_update), len(sessions) if should_update else 0,
            )
            assert scoped_state() == before
            assert account_sessions() == (set() if should_update else sessions)
            assert _matches_password(_managed_admin(connection, fixture.username, fixture.company_id), password)
            return should_update

    def login(client, password, expected):
        return _status(client.post("/api/login", json={
            "username": fixture.username, "password": password,
        }), expected)

    def restore():
        if rotate(fixture.password, restoring=True):
            _status(first.get("/api/session"), 401)
        original = login(first, fixture.password, 200).json()["user"]
        assert original["username"] == fixture.username.lower() and original["companyId"] == fixture.company_id

    rotate(changed)
    ctx.defer_cleanup("dedicated test account password", restore)
    _status(first.get("/api/session"), 401)
    _status(second.get("/api/session"), 401)
    _status(unaffected.get("/api/session"), 200)
    login(first, fixture.password, 401)
    rotated = login(first, changed, 200).json()["user"]
    assert rotated["username"] == fixture.username.lower() and rotated["companyId"] == fixture.company_id
    _status(first.get("/api/session"), 200)
