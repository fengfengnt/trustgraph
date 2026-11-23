"""Check the public HTTPS routes with an automatic test identity and anonymous probes."""

import asyncio
import json
from pathlib import Path
import re
import ssl

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from tests.ontology.runtime import GRAPH_ORIGIN, ORIGINS, CaseContext, EnvironmentBlocked


MANUAL_ORIGIN = "https://ontology.lvh.me"
PUBLIC_CA = Path("/run/ontology-test-ca.pem")


def _anonymous_lane(client, origin, lane):
    ready = client.get(origin + "/api/test-ready")
    root = client.get(origin + "/")
    session = client.get(origin + "/api/session")
    if ready.status_code == 503:
        assert root.status_code == session.status_code == 503, "inactive HTTPS lane did not fail closed"
        return "inactive (503)"
    assert ready.status_code == root.status_code == 200 and session.status_code == 401
    data = ready.json()
    assert data["ready"] is True and data["lane"] == lane and data["workspace_ids"]
    expected = r"ontology_manual" if lane == "manual" else r"ontology_empty_[a-z0-9][a-z0-9_]{0,47}"
    assert re.fullmatch(expected, data["database_id"]), "HTTPS lane routed to another database"
    return "ready (anonymous session 401)"


async def _verify_workbench_wss(tls):
    socket_url = "wss://" + GRAPH_ORIGIN.removeprefix("https://") + "/api/v1/socket"
    async with connect(socket_url, ssl=tls, origin=GRAPH_ORIGIN, proxy=None, open_timeout=12) as socket:
        assert socket.response.status_code == 101


def https_routing(ctx: CaseContext):
    if ctx.mode != "fixed" or ctx.target.lane != "auto" or ctx.base_url != ORIGINS["auto"]:
        raise EnvironmentBlocked("HTTPS routing requires the fixed automatic lane")
    try:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        tls.load_verify_locations(cafile=PUBLIC_CA)
    except OSError:
        raise EnvironmentBlocked("candidate HTTPS public CA is unavailable") from None

    auto = ctx.base_url
    targets = {"manual": MANUAL_ORIGIN, "empty": ORIGINS["empty"], "workbench": GRAPH_ORIGIN}
    with httpx.Client(verify=tls, timeout=12, trust_env=False) as public:
        assert public.get(auto + "/").status_code == 200
        assert public.get(auto + "/api/session").status_code == 401
        for alternate in ("unknown.lvh.me", MANUAL_ORIGIN.removeprefix("https://")):
            assert public.get(auto + "/", headers={"Host": alternate}).status_code == 421
        states = {lane: _anonymous_lane(public, targets[lane], lane) for lane in ("manual", "empty")}
        assert public.get(GRAPH_ORIGIN + "/").status_code == 200
        try:
            asyncio.run(_verify_workbench_wss(tls))
        except (OSError, WebSocketException):
            raise EnvironmentBlocked("anonymous Workbench WSS handshake unavailable") from None

    client = ctx.session()
    cookies = list(client.cookies.jar)
    assert len(cookies) == 1, "expected one scoped automatically issued session cookie"
    cookie = cookies[0]
    assert (cookie.name == "ontology_session" and cookie.domain == "ontology-auto.lvh.me"
            and not cookie.domain_specified and cookie.path == "/" and cookie.secure
            and cookie.has_nonstandard_attr("HttpOnly")
            and cookie.get_nonstandard_attr("SameSite", "").lower() == "strict")
    for origin in targets.values():
        assert "Cookie" not in client.build_request("GET", origin + "/api/session").headers
    for origin in (MANUAL_ORIGIN, auto.replace("https:", "http:"), "null"):
        assert client.post("/api/logout", headers={"Origin": origin}).status_code == 403
        assert client.get("/api/session").status_code == 200

    (ctx.report_dir / f"https-{ctx.role}.json").write_text(json.dumps({"auto": "ready",
        **states, "workbench": "HTTPS 200, WSS 101", "cross_origin_write": "403", "cookie_scope": "host-only"},
        ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
