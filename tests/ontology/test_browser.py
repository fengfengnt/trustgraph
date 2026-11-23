"""Exercise the deployed workbench with a disposable, certificate-validating Chrome profile."""

import base64
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic, sleep

import httpx
from websockets.sync.client import connect
from websockets.exceptions import WebSocketException

from tests.ontology.fixtures import ROOT
from tests.ontology.runtime import COMPANY_ROLES, CaseContext, EnvironmentBlocked
from tests.ontology.test_graph_agent import read_graph_fixture


CHROME = Path("/opt/chrome/chrome")
CA = Path("/run/ontology-test-ca.pem")


def _wait(predicate, message, timeout=25):
    end = monotonic() + timeout
    while monotonic() < end:
        result = predicate()
        if result:
            return result
        sleep(.15)
    raise AssertionError(message)


class DevTools:
    def __init__(self, socket, origin):
        self.socket = socket
        self.origin = origin
        self.serial = 0
        self.requests = {}
        self.responses = []

    def receive(self, timeout=10):
        message = json.loads(self.socket.recv(timeout=timeout))
        event = message.get("method")
        if event == "Network.requestWillBeSent":
            data = message["params"]
            request = data["request"]
            self.requests[data["requestId"]] = request["method"]
        elif event == "Network.responseReceived":
            data = message["params"]
            response = data["response"]
            if response["url"].startswith(self.origin + "/"):
                self.responses.append((self.requests.get(data["requestId"]), response["url"],
                                       response["status"], response["mimeType"]))
        return message

    def call(self, method, **params):
        self.serial += 1
        self.socket.send(json.dumps({"id": self.serial, "method": method, "params": params}))
        deadline = monotonic() + 15
        while monotonic() < deadline:
            message = self.receive(timeout=deadline - monotonic())
            if message.get("id") == self.serial:
                if "error" in message:
                    raise AssertionError(f"Chrome DevTools command failed: {method}")
                return message["result"]
        raise AssertionError(f"Chrome DevTools command timed out: {method}")

    def js(self, expression):
        result = self.call("Runtime.evaluate", expression=expression, returnByValue=True, awaitPromise=True)
        if "exceptionDetails" in result:
            raise AssertionError("workbench browser action failed")
        return result["result"].get("value")

    def page(self):
        navigation = self.call("Page.navigate", url=self.origin + "/")
        if navigation.get("errorText"):
            raise EnvironmentBlocked("Chrome could not open the scoped HTTPS workbench")
        _wait(lambda: self.js("document.readyState !== 'loading' && location.href !== 'about:blank' && "
                              f"location.pathname === '/'"), "Chrome did not load the workbench")
        if not self.js(f"location.origin === {json.dumps(self.origin)} && isSecureContext"):
            raise EnvironmentBlocked("Chrome workbench origin or TLS context differs from the scoped target")

    def element(self, selector, text=None, *, click=False, substring=False):
        expression = f"""(() => {{
            const expected = {json.dumps(text)};
            const node = Array.from(document.querySelectorAll({json.dumps(selector)})).find(node => {{
              const label = (node.innerText || '').trim();
              return node.getClientRects().length && !node.disabled && (expected === null ||
                       ({json.dumps(substring)} ? label.includes(expected) : label === expected));
            }});
            if (!node) return false;
            if ({json.dumps(click)}) node.click();
            return true;
        }})()"""
        return _wait(lambda: self.js(expression), f"required workbench control missing: {text or selector}")

    def fill(self, selector, value):
        self.element(selector)
        assert self.js(f"""(() => {{
            if (location.origin !== {json.dumps(self.origin)} || !isSecureContext) return false;
            const node = Array.from(document.querySelectorAll({json.dumps(selector)})).find(item => item.getClientRects().length);
            Object.getOwnPropertyDescriptor(Object.getPrototypeOf(node), 'value').set.call(node, {json.dumps(value)});
            node.dispatchEvent(new Event('input', {{bubbles: true}}));
            return true;
        }})()"""), "browser input refused outside verified HTTPS origin"

    def wait_response(self, method, path, since):
        end = monotonic() + 30
        while monotonic() < end:
            response = self.find_response(method, path, since)
            if response:
                return response
            try:
                self.receive(timeout=min(1, max(0, end - monotonic())))
            except TimeoutError:
                pass
        raise AssertionError("expected HTTPS browser response was not observed")

    def find_response(self, method, path, since):
        url = self.origin + path
        return next(((status, mime) for request_method, request_url, status, mime in self.responses[since:]
                     if request_method == method and request_url.split("#", 1)[0] == url), None)


class BrowserSession:
    def __init__(self, ctx, cdp):
        self.ctx = ctx
        self.cdp = cdp
        self.login_since = None
        self._token = None

    def read_cookie(self):
        cookies = self.cdp.call("Network.getCookies", urls=[self.ctx.base_url + "/api/session"])["cookies"]
        matching = [item for item in cookies if item["name"] == "ontology_session"]
        if not matching:
            return None
        if (len(matching) != 1 or matching[0]["domain"] != "ontology-auto.lvh.me"
                or matching[0]["path"] != "/" or not re.fullmatch(r"[A-Za-z0-9_-]{43}", matching[0]["value"])):
            raise EnvironmentBlocked("Chrome issued a session outside the expected ownership scope")
        return matching[0]["value"]

    def capture(self):
        if self.login_since is not None and self._token is None:
            self._token = self.read_cookie()
        return self._token is not None

    def revoke(self):
        if self.login_since is None:
            return
        if self._token is None:
            response = self.cdp.find_response("POST", "/api/login", self.login_since)
            if response and response[0] in (400, 401, 403, 422, 429):
                return
            raise EnvironmentBlocked("could not identify and revoke the Chrome login attempt")
        client = self.ctx.client
        headers = {"Cookie": f"ontology_session={self._token}"}
        status = client.get("/api/session", headers=headers).status_code
        if status == 200:
            response = client.post("/api/logout", headers={**headers, "Origin": self.ctx.base_url})
            if response.status_code != 200:
                raise EnvironmentBlocked("Chrome session logout was not accepted")
        if status not in (200, 401) or client.get("/api/session", headers=headers).status_code != 401:
            raise EnvironmentBlocked("Chrome session revocation was not confirmed by replay")
        self._token = None


@contextmanager
def _chrome(ctx):
    if not CHROME.is_file() or not CA.is_file() or os.getuid() == 0:
        raise EnvironmentBlocked("dedicated non-root Chrome and candidate CA are required")
    # Chrome helpers may still release cache files while the container's /tmp is being discarded.
    with TemporaryDirectory(prefix="ontology-chrome-", dir="/tmp", ignore_cleanup_errors=True) as temporary:
        home = Path(temporary)
        profile = home / "profile"
        nss = home / ".local/share/pki/nssdb"
        nss.mkdir(parents=True)
        env = {**os.environ, "HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"),
               "XDG_CACHE_HOME": str(home / ".cache"), "XDG_DATA_HOME": str(home / ".local/share")}
        env = {key: value for key, value in env.items() if not key.lower().endswith("_proxy")}
        try:
            for args in (["-N", "--empty-password"], ["-A", "-n", "Ontology candidate CA", "-t", "C,,", "-i", str(CA)]):
                subprocess.run(["certutil", *args, "-d", f"sql:{nss}"], env=env, check=True, timeout=10,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            process = subprocess.Popen([
                str(CHROME), "--headless", "--no-sandbox", "--disable-background-networking", "--no-first-run",
                "--disable-component-update", "--no-proxy-server", "--remote-debugging-port=0",
                "--remote-debugging-address=127.0.0.1", "--window-size=1440,1000",
                f"--user-data-dir={profile}", "about:blank",
            ], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            raise EnvironmentBlocked("cannot configure dedicated Chrome with candidate CA") from None
        try:
            def active_port():
                if process.poll() is not None:
                    raise EnvironmentBlocked("dedicated Chrome stopped during startup")
                port_file = profile / "DevToolsActivePort"
                return port_file.read_text().splitlines() if port_file.exists() else None

            try:
                port = int(_wait(active_port, "Chrome did not open a local debug port")[0])
                with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False) as client:
                    response = client.get("/json/list")
                    response.raise_for_status()
                    target = next(row for row in response.json() if row["type"] == "page" and row["url"] == "about:blank")
                socket = connect(f"ws://127.0.0.1:{port}/devtools/page/{target['id']}", proxy=None,
                                 open_timeout=10, max_size=16 * 1024 * 1024)
            except (OSError, ValueError, AssertionError, StopIteration, httpx.HTTPError, WebSocketException):
                raise EnvironmentBlocked("Chrome DevTools was unavailable locally") from None
            with socket:
                yield DevTools(socket, ctx.base_url)
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)


def _screenshot(cdp, path, filename):
    # Capture the workbench layout after removing every field, embedded asset and live text value.
    if cdp.js(f"""(() => {{
        if (location.origin !== {json.dumps(cdp.origin)} || !isSecureContext) return false;
        const allowed = new Set(['企业本体工作台', '企业知识空间', '企业资料库', 'ABox 审核', '企业关系图谱',
          '退出登录', '上传 PDF', '去 ABox 审核', '预览原 PDF', '原文证据', '已发布', '只读 Agent',
          '图索引状态', '局部关系', '图谱问答', '问题', '提问', {json.dumps(filename)}]);
        document.querySelectorAll('input, textarea, [contenteditable], iframe, embed, object, canvas, video, img, svg')
          .forEach(node => node.style.visibility = 'hidden');
        const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
        while (walker.nextNode()) {{
          const node = walker.currentNode;
          if (node.data.trim() && !allowed.has(node.data.trim())) node.data = '████';
        }}
        return true;
    }})()"""):
        path.write_bytes(base64.b64decode(cdp.call("Page.captureScreenshot", format="png")["data"]))


def browser_flow(ctx: CaseContext):
    if ctx.mode != "fixed":
        raise EnvironmentBlocked("browser fixtures require fixed mode")
    steps = []
    output = ctx.report_dir / f"browser-{ctx.role}"
    output.mkdir(parents=True, exist_ok=True)
    try:
        scenario = read_graph_fixture(ctx)
        fixture = scenario.fixture
        with ctx.database() as connection:
            job = connection.execute("""
                SELECT j.sha256, j.status, j.document_id::text, j.result->>'extractionStatus' AS extraction_status
                FROM document_jobs j JOIN companies c ON c.id=j.company_id AND c.tbox_revision=j.tbox_revision
                WHERE j.company_id=%s AND j.id=%s
            """, (fixture.company_id, fixture.job_id)).fetchone()
        if job != {"sha256": fixture.sha256, "status": "succeeded", "document_id": fixture.document_id,
                   "extraction_status": "succeeded"}:
            raise EnvironmentBlocked("the prepared upload is unavailable at the current TBox revision")
        steps.append("fixture.ready")
        with _chrome(ctx) as cdp:
            session = BrowserSession(ctx, cdp)
            ctx.defer_cleanup("Chrome application session revocation", session.revoke)
            try:
                _browser_steps(ctx, cdp, scenario, session, steps)
            except Exception:
                # Try to recover the issued cookie while Chrome is still alive. The runner verifies revocation.
                try:
                    session.capture()
                except Exception:
                    pass
                try:
                    _screenshot(cdp, output / "failure.png", fixture.file)
                except Exception:
                    pass
                raise
    finally:
        (output / "steps.json").write_text(json.dumps({"origin": ctx.base_url, "role": ctx.role,
            "mode": ctx.mode, "completed": steps,
            "failure_screenshot": (output / "failure.png").is_file()}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")


def _browser_steps(ctx, cdp, scenario, session, steps):
    fixture, spec = scenario.fixture, scenario.spec
    cdp.call("Page.enable")
    cdp.call("Network.enable")
    cdp.page()
    if session.read_cookie() is not None:
        raise EnvironmentBlocked("disposable Chrome profile contains an existing session")
    username = ctx.credentials().username
    cdp.fill(".login-card input[autocomplete=username]", username)
    cdp.fill(".login-card input[type=password]", ctx.credentials().password)
    session.login_since = len(cdp.responses)
    cdp.element(".login-card button[type=submit]", click=True)
    assert cdp.wait_response("POST", "/api/login", session.login_since)[0] == 200
    assert session.capture(), "Chrome did not expose the newly issued scoped session"
    cdp.element(".company-switch", COMPANY_ROLES[ctx.role], substring=True)
    assert cdp.js(f"""(async () => {{
        const response = await fetch('/api/session', {{redirect: 'error'}});
        if (!response.ok) return false;
        const session = await response.json();
        return session.user.username === {json.dumps(username.lower())} && session.user.role === 'company_admin' &&
           session.user.companyId === {json.dumps(fixture.company_id)};
    }})()"""), "Chrome logged in under the wrong test company"
    steps.append("login")

    cdp.element("[role=menuitem]", "企业资料库", click=True)
    cdp.element("h1", "企业资料库")
    cdp.call("DOM.enable")
    root = cdp.call("DOM.getDocument")["root"]["nodeId"]
    selector = '[role=tabpanel][aria-hidden=false] .page-heading input[type=file][accept=".pdf,application/pdf"]'
    file_input = _wait(lambda: cdp.call("DOM.querySelector", nodeId=root, selector=selector)["nodeId"],
                       "document library file input missing")
    since = len(cdp.responses)
    cdp.call("DOM.setFileInputFiles", nodeId=file_input, files=[str(ROOT / fixture.file)])
    assert cdp.wait_response("POST", scenario.prefix + "/document-jobs", since)[0] == 202
    cdp.element("button", "去 ABox 审核")
    steps.append("library.upload")

    since = len(cdp.responses)
    cdp.element("button", "预览原 PDF", click=True)
    cdp.element('iframe[title="原 PDF 预览"][src^="blob:"]')
    assert cdp.wait_response("GET", f"{scenario.prefix}/document-jobs/{fixture.job_id}/source", since) == (200, "application/pdf")
    cdp.element(".ant-modal-close", click=True)
    steps.append("library.preview")

    cdp.element("button", "去 ABox 审核", click=True)
    cdp.element("[role=alert]", f"当前资料：{fixture.file}", substring=True)
    cdp.element(".ant-segmented-item", "正式 ABox", click=True, substring=True)
    formal = next(row for row in spec["facts"] if row.get("publish"))
    cdp.element(".ant-table-tbody tr", formal["object"], substring=True)
    assert cdp.js(f"""(() => {{
        const row = [...document.querySelectorAll('.ant-table-tbody tr')].find(item =>
          item.getClientRects().length && item.innerText.includes({json.dumps(formal['object'])}));
        const evidence = [...row.querySelectorAll('button')].find(item => item.innerText.trim() === '查看证据');
        if (!evidence) return false;
        evidence.click(); return true;
    }})()"""), "published fixture evidence action missing"
    cdp.element(".evidence .ant-tag", "已发布")
    link = f"{scenario.pdf_path}#page={formal['page']}"
    selector = f'.evidence a[href="{link}"]'
    cdp.element(selector, fixture.file)
    assert cdp.js(f"""(async () => {{
        const response = await fetch({json.dumps(link)}, {{redirect: 'error'}});
        if (!response.ok || !response.headers.get('content-type').startsWith('application/pdf')) return false;
        const digest = await crypto.subtle.digest('SHA-256', await response.arrayBuffer());
        return Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, '0')).join('') === {json.dumps(fixture.sha256)};
    }})()"""), "published source PDF differs from the fixture"
    cdp.call("Network.setCacheDisabled", cacheDisabled=True)
    since = len(cdp.responses)
    cdp.js(f"""(() => {{
        const source = document.querySelector({json.dumps(selector)});
        source.target = '_self';
        source.click();
    }})()""")
    assert cdp.wait_response("GET", scenario.pdf_path, since) == (200, "application/pdf")
    steps.append("abox.published_pdf")

    cdp.page()
    cdp.element("[role=menuitem]", "企业关系图谱", click=True)
    cdp.element(".ant-tag", f"活动版本 {fixture.graph_version[:8]}", substring=True)
    seed = spec["edges"][0]["source"]["key"]
    cdp.fill('input[aria-label="实体名称或编号"]', seed)
    cdp.element("button", "查找实体", click=True)
    cdp.element("button", f"{seed}（{seed}）", click=True, substring=True)
    for edge in spec["edges"]:
        label = spec["terms"][edge["predicate"]]["label"]
        cdp.element(f'[role=group][aria-label="{label}"] button', "查看证据", click=True, substring=True)
        link = f"{scenario.pdf_path}#page={edge['page']}"
        cdp.element(f'.evidence a[href="{link}"]', f"{fixture.file} · 第 {edge['page']} 页")
        cdp.element(".evidence blockquote", edge["excerpt"])
    steps.append("graph.two_hop")

    cdp.element(".ant-segmented-item", "只读 Agent", click=True)
    cdp.fill("form textarea", spec["graph_question"])
    cdp.element("form button[type=submit]", click=True)
    cdp.element(".evidence.answer p", spec["graph_answer"])
    for tool in ("查询本企业局部关系", "校验已发布事实和原文证据"):
        cdp.element(".evidence.answer .ant-tag", tool)
    for edge in spec["edges"]:
        link = f"{scenario.pdf_path}#page={edge['page']}"
        cdp.element(f'.evidence.answer a[href="{link}"]', f"{fixture.file} · 第 {edge['page']} 页")
    steps.append("agent.read_only")

    cdp.element("button", "退出登录", click=True)
    cdp.element(".login-card input[autocomplete=username]")
    steps.append("logout")
