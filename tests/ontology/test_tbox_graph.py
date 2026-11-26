"""Acceptance cases for the enterprise TBox graph and its shared definitions."""

from hashlib import sha256
import json
from uuid import uuid4

from psycopg.types.json import Jsonb

from tests.ontology.test_bootstrap_access import _company, _status
from tests.ontology.test_browser import BrowserSession, _chrome, _screenshot, _wait


def _owned_scope(ctx, company, ids, drafts=()):
    with ctx.database() as connection:
        start = connection.execute(
            "SELECT tbox_revision FROM companies WHERE id=%s", (company,),
        ).fetchone()["tbox_revision"]

    revision = [start]

    def restore():
        with ctx.database() as connection:
            current = connection.execute(
                "SELECT tbox_revision FROM companies WHERE id=%s FOR UPDATE", (company,),
            ).fetchone()["tbox_revision"]
            assert current == revision[0], "untracked TBox revision change during the case"
            referenced = connection.execute("""
                SELECT EXISTS (SELECT 1 FROM source_documents WHERE company_id=%s AND tbox_revision>%s)
                    OR EXISTS (SELECT 1 FROM document_jobs WHERE company_id=%s AND tbox_revision>%s)
                    OR EXISTS (SELECT 1 FROM tbox_imports WHERE company_id=%s AND base_revision>%s
                               AND NOT (id=ANY(%s))) AS used
            """, (company, start, company, start, company, start, list(drafts))).fetchone()["used"]
            assert not referenced, "another operation recorded a TBox revision from this case"
            connection.execute("DELETE FROM tbox_imports WHERE company_id=%s AND id=ANY(%s)", (company, list(drafts)))
            connection.execute("DELETE FROM tbox_terms WHERE company_id=%s AND id=ANY(%s)", (company, list(ids)))
            if current != start:
                connection.execute("UPDATE companies SET tbox_revision=%s WHERE id=%s", (start, company))

    ctx.defer_cleanup(f"restore test-owned TBox definitions for {company}", restore)
    return revision


def _terms(client, base):
    state = _status(client.get(base), 200).json()
    return state["tboxRevision"], {term["id"]: term for term in state["terms"]}


def _save(client, base, term_id, revision, **data):
    saved = _status(client.put(f"{base}/terms/{term_id}", json=data), 200).json()["tbox_revision"]
    revision[0] += 1
    assert saved == revision[0]
    return saved


def tbox_graph_api(ctx):
    ctx.target.validate("fixed")
    other_role = "supplier" if ctx.role == "buyer" else "buyer"
    company, other = _company(ctx), _company(ctx, other_role)
    client, foreign = ctx.session(), ctx.session(other_role)
    base = f"/api/companies/{company}"
    other_base = f"/api/companies/{other}"
    order, supplier, relation, attribute, rejected = [str(uuid4()) for _ in range(5)]
    foreign_class = str(uuid4())
    revision = _owned_scope(ctx, company, [order, supplier, relation, attribute, rejected])
    foreign_revision = _owned_scope(ctx, other, [foreign_class])
    assert _terms(client, base)[0] == revision[0]

    initial = revision[0]
    _save(client, base, order, revision, kind="class", label="采购订单", baseRevision=initial)
    payload = {"kind": "class", "label": "采购订单", "baseRevision": initial}
    _status(client.put(f"{base}/terms/{order}", json=payload), 409)
    seen_revision, terms = _terms(client, base)
    assert seen_revision == initial + 1
    assert terms[order]["iri"] == f"urn:yunhe:term:{order}"
    assert sum(item["iri"] == terms[order]["iri"] for item in terms.values()) == 1

    supplier_iri = f"urn:test:tbox:{supplier}"
    _save(client, base, supplier, revision, kind="class", label="供应商", iri=supplier_iri)
    _save(foreign, other_base, foreign_class, foreign_revision, kind="class", label="另一企业的类")
    edge = {"sourceClassId": order, "targetClassId": supplier}
    field = {"ownerClassId": order, "valueType": "decimal"}
    _save(client, base, relation, revision, kind="relation", label="供货方", structure=edge, baseRevision=revision[0])
    _save(client, base, attribute, revision, kind="attribute", label="订单金额", structure=field, baseRevision=revision[0])
    _save(client, base, relation, revision, kind="relation", label="原客户端更新供货方")
    before = _terms(client, base)
    assert before[0] == revision[0]
    assert before[1][supplier]["iri"] == supplier_iri
    assert before[1][relation]["structure"] == edge
    assert before[1][attribute]["structure"] == field

    for data in (
        {"kind": "relation", "structure": {"sourceClassId": order}},
        {"kind": "relation", "structure": {**edge, "targetClassId": attribute}},
        {"kind": "relation", "structure": {**edge, "targetClassId": foreign_class}},
        {"kind": "attribute", "structure": {**field, "valueType": "unknown"}},
    ):
        _status(client.put(f"{base}/terms/{rejected}", json={"label": "无效定义", **data}), 422)
    _status(client.put(f"{other_base}/terms/{foreign_class}", json=payload), 403)
    for data in ({"kind": "relation", "baseRevision": revision[0] - 1},
                 {"kind": "relation", "iri": "urn:test:replacement"}, {"kind": "attribute"}):
        _status(client.put(f"{base}/terms/{relation}", json={"label": "冲突定义", **data}), 409)
    assert _terms(client, base) == before

    _save(client, base, relation, revision, kind="relation", label="供货方", structure=None)
    _save(client, base, attribute, revision, kind="attribute", label="订单金额", structure=None)
    final_revision, terms = _terms(client, base)
    assert final_revision == revision[0]
    assert "structure" not in terms[relation] and "structure" not in terms[attribute]
    assert terms[relation]["iri"] == before[1][relation]["iri"]


def tbox_graph_import(ctx):
    ctx.target.validate("fixed")
    company = _company(ctx)
    client = ctx.session()
    base = f"/api/companies/{company}"
    imports = base + "/tbox-imports"
    node, relation, attribute = [str(uuid4()) for _ in range(3)]
    drafts = []
    revision = _owned_scope(ctx, company, [node, relation, attribute], drafts)
    node_iri, relation_iri, attribute_iri = (f"urn:yunhe:term:{ident}" for ident in (node, relation, attribute))
    _save(client, base, node, revision, kind="class", label="采购订单")
    edge = {"sourceClassId": node, "targetClassId": node}
    _save(client, base, relation, revision, kind="relation", label="续接订单", structure=edge)
    _save(client, base, attribute, revision, kind="attribute", label="订单金额",
          structure={"ownerClassId": node, "valueType": "decimal"})
    turtle = f"""
        @prefix owl: <http://www.w3.org/2002/07/owl#> .
        @prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
        <{relation_iri}> a owl:ObjectProperty ; rdfs:label "关联订单" ;
          rdfs:domain <{node_iri}> ; rdfs:range <{node_iri}> .
    """.encode()
    draft = _status(client.post(imports, files={"file": (f"{relation}.ttl", turtle)}), 201).json()
    drafts.append(draft["id"])
    assert draft["revision"] == revision[0]
    assert all(any(warning.endswith(f"#{predicate}") for warning in draft["warnings"])
               for predicate in ("domain", "range"))
    applied = _status(client.post(f"{imports}/{draft['id']}/apply", json={"iris": [relation_iri]}), 200).json()
    revision[0] += 1
    assert applied == {"count": 1, "revision": revision[0]}
    _, terms = _terms(client, base)
    assert terms[relation]["label"] == "关联订单" and terms[relation]["structure"] == edge

    # A normal edit expires any old preview before it can reach this guard.
    # Seed an inverse draft with the current revision to exercise the guard itself.
    inverse = str(uuid4())
    drafts.append(inverse)
    with ctx.database() as connection:
        connection.execute("""
            INSERT INTO tbox_imports(company_id,id,filename,sha256,base_revision,changes,warnings)
            VALUES (%s,%s,%s,%s,%s,%s,%s)
        """, (company, inverse, f"撤回 {relation}.ttl", sha256(turtle).hexdigest(), revision[0],
              Jsonb([{"iri": iri, "operation": "remove", "before": terms[ident], "after": None}
                     for iri, ident in ((node_iri, node), (relation_iri, relation), (attribute_iri, attribute))]), Jsonb([])))
    apply_path = f"{imports}/{inverse}/apply"
    rejected = _status(client.post(apply_path, json={"iris": [node_iri]}), 409).json()
    assert "解除引用" in rejected["detail"]
    assert _status(client.get(f"{imports}/{inverse}"), 200).json()["status"] == "draft"
    assert _terms(client, base) == (revision[0], terms)

    applied = _status(client.post(apply_path, json={"iris": [node_iri, relation_iri, attribute_iri]}), 200).json()
    revision[0] += 1
    assert applied == {"count": 3, "revision": revision[0]}
    _, remaining = _terms(client, base)
    assert not {node, relation, attribute} & remaining.keys()


def _point(cdp, selector):
    return cdp.js(f"""(() => {{
        const r = document.querySelector({json.dumps(selector)}).getBoundingClientRect();
        return [r.x + r.width / 2, r.y + r.height / 2];
    }})()""")


def _drag(cdp, start, end):
    cdp.call("Input.dispatchMouseEvent", type="mouseMoved", x=start[0], y=start[1])
    cdp.call("Input.dispatchMouseEvent", type="mousePressed", x=start[0], y=start[1], button="left", buttons=1, clickCount=1)
    for step in range(1, 9):
        x, y = (a + (b - a) * step / 8 for a, b in zip(start, end))
        cdp.call("Input.dispatchMouseEvent", type="mouseMoved", x=x, y=y, button="left", buttons=1)
    cdp.call("Input.dispatchMouseEvent", type="mouseReleased", x=end[0], y=end[1], button="left", buttons=0, clickCount=1)


def _fit(cdp):
    cdp.element('button[aria-label="适应视图"]', click=True)
    before = None

    def settled():
        nonlocal before
        transform = cdp.js('document.querySelector(".react-flow__viewport")?.style.transform')
        unchanged = transform and transform == before
        before = transform
        return unchanged

    _wait(settled, "graph viewport did not settle")


def _pick(cdp, label, option):
    selector = f'[role="combobox"][aria-label="{label}"]'
    cdp.element(selector)
    cdp.js(f'document.querySelector({json.dumps(selector)}).focus()')
    cdp.call("Input.dispatchKeyEvent", type="rawKeyDown", key="ArrowDown", code="ArrowDown", windowsVirtualKeyCode=40)
    cdp.call("Input.dispatchKeyEvent", type="keyUp", key="ArrowDown", code="ArrowDown", windowsVirtualKeyCode=40)
    list_id = _wait(lambda: cdp.js(f'document.querySelector({json.dumps(selector)})?.getAttribute("aria-controls")'),
                    f"select did not open: {label}")
    cdp.element(f'.ant-select-dropdown:has([id={json.dumps(list_id)}]) .ant-select-item-option-content', option, click=True)


def tbox_graph_browser(ctx):
    ctx.target.validate("fixed")
    company = _company(ctx)
    other_role = "supplier" if ctx.role == "buyer" else "buyer"
    other = _company(ctx, other_role)
    client = ctx.session()
    base = f"/api/companies/{company}"
    marker = uuid4().hex[:8]
    owned = []
    drafts = []
    revision = _owned_scope(ctx, company, owned, drafts)

    def acknowledge(label):
        def saved():
            seen, terms = _terms(client, base)
            return seen == revision[0] + 1 and next((row for row in terms.values() if row["label"] == label), None)

        row = _wait(saved, "saved graph definition was not readable over HTTP")
        revision[0] += 1
        if row["id"] not in owned:
            owned.append(row["id"])
        assert _terms(client, base)[0] == revision[0]
        return row

    with _chrome(ctx) as cdp:
        session = BrowserSession(ctx, cdp)
        ctx.defer_cleanup("Chrome TBox session revocation", session.revoke)
        try:
            cdp.call("Page.enable")
            cdp.call("Network.enable")
            cdp.page()
            credentials = ctx.credentials("platform")
            cdp.fill('.login-card input[autocomplete="username"]', credentials.username)
            cdp.fill('.login-card input[autocomplete="current-password"]', credentials.password)
            session.login_since = len(cdp.responses)
            cdp.element('button[type="submit"]', click=True)
            assert cdp.wait_response("POST", "/api/login", session.login_since)[0] == 200
            assert session.capture()
            companies = cdp.js("fetch('/api/session').then(response => response.json()).then(session => session.companies)")
            options = {row["id"]: f"{row['name']} · {row['role']}" for row in companies}
            if companies[0]["id"] != company:
                _pick(cdp, "切换公司", options[company])
            cdp.element('[role="menuitem"]', '企业本体 TBox', click=True)
            cdp.element('[role="tab"]', '关系图', click=True)

            def button(text):
                cdp.element("button", text, click=True)

            def cancel():
                assert cdp.js("""(() => {
                    const button = [...document.querySelectorAll('[role=dialog] button')].find(
                        item => item.innerText.replace(/\\s/g, '') === '取消');
                    if (!button) return false;
                    button.click();
                    return true;
                })()""")

            def save(label, *, check_pending=False):
                cdp.fill('[role="dialog"] input[aria-label="名称"]', label)
                if check_pending:
                    cdp.js("""(() => {
                        const fetch = window.fetch;
                        window.fetch = (url, options) => options?.method === 'PUT' && String(url).includes('/terms/')
                            ? new Promise(resolve => { window.releaseTBoxSave = () => {
                                window.fetch = fetch;
                                resolve(fetch(url, options));
                            }; }) : fetch(url, options);
                    })()""")
                cdp.element('[role="dialog"] button', "保存定义", click=True)
                if check_pending:
                    _wait(lambda: cdp.js('Boolean(window.releaseTBoxSave)'), "save did not enter its pending state")
                    protected = cdp.js("""!document.querySelector('[role=dialog] .ant-modal-close') &&
                        document.querySelector('[role=dialog] [aria-label=关系定义]')?.disabled""")
                    cdp.js('window.releaseTBoxSave(); delete window.releaseTBoxSave; true')
                result = acknowledge(label)
                _wait(lambda: cdp.js('!document.querySelector("[role=dialog]")'), "term editor did not close")
                if check_pending:
                    assert protected, "an in-flight save allowed the graph form to be replaced"
                return result

            node_labels = [f"采购订单 {marker}", f"供应商 {marker}"]
            nodes = []
            for name in node_labels:
                button("新建类")
                nodes.append(save(name))
            source, target = [node["id"] for node in nodes]
            assert nodes[0]["iri"] == f"urn:yunhe:term:{source}"
            order = f'[data-tbox-node="{source}"]'
            supplier = f'[data-tbox-node="{target}"]'
            edge = {"sourceClassId": source, "targetClassId": target}
            cdp.element(order)
            cdp.element(supplier)
            _fit(cdp)
            drag_start = _point(cdp, order + ' [data-tbox-handle="source"]')
            drag_end = _point(cdp, supplier + ' [data-tbox-handle="target"]')
            _drag(cdp, drag_start, drag_end)
            cdp.element('[role="dialog"]', substring=True)
            assert all(cdp.js(f'document.querySelector("[role=dialog]").innerText.includes({json.dumps(name)})')
                       for name in node_labels)
            cancel()
            assert _terms(client, base)[0] == revision[0]

            legacy, attribute = str(uuid4()), str(uuid4())
            owned.extend((legacy, attribute))
            relation_name, attribute_name = f"供货方 {marker}", f"订单金额 {marker}"
            _save(client, base, legacy, revision, kind="relation", label=relation_name, iri=f"urn:test:relation:{legacy}")
            _save(client, base, attribute, revision, kind="attribute", label=attribute_name)
            cdp.page()
            if companies[0]["id"] != company:
                _pick(cdp, "切换公司", options[company])
            cdp.element('[role="menuitem"]', '企业本体 TBox', click=True)
            cdp.element('[role="tab"]', '关系图', click=True)
            button("新建关系")
            _pick(cdp, "关系定义", relation_name)
            _pick(cdp, "起点类", node_labels[0])
            _pick(cdp, "终点类", node_labels[1])
            saved = save(relation_name, check_pending=True)
            assert saved["structure"] == edge and saved["iri"] == f"urn:test:relation:{legacy}"
            for index, target_index in enumerate((1, 0)):
                button("新建关系")
                _pick(cdp, "起点类", node_labels[0])
                _pick(cdp, "终点类", node_labels[target_index])
                saved = save(f"关系 {marker}-{index}")
                line = f'[data-tbox-edge="{saved["id"]}"]'
                cdp.element(line)
                _fit(cdp)
                x, y = _point(cdp, line)
                assert cdp.js(f'Boolean(document.elementFromPoint({x}, {y})?.closest({json.dumps(line)}))')
                cdp.call("Input.dispatchMouseEvent", type="mousePressed", x=x, y=y, button="left", buttons=1, clickCount=1)
                cdp.call("Input.dispatchMouseEvent", type="mouseReleased", x=x, y=y, button="left", buttons=0, clickCount=1)
                cancel()

            cdp.element(order + " .tbox-node-title", click=True)
            button("添加属性")
            _pick(cdp, "属性定义", attribute_name)
            _pick(cdp, "值类型", "小数")
            saved = save(attribute_name)
            assert saved["structure"] == {"ownerClassId": source, "valueType": "decimal"}
            cdp.element(order + ' button[aria-label="展开属性"]', click=True)
            cdp.element(order + " li", attribute_name, substring=True)
            button(attribute_name)
            cdp.element('[role="dialog"] button', "解除属性挂接", click=True)
            assert "structure" not in save(attribute_name)

            cdp.element(order + " .tbox-node-title", click=True)
            button("编辑类")
            cdp.fill('[role="dialog"] input[aria-label="名称"]', f"我的草稿 {marker}")
            _save(client, base, source, revision, kind="class", label=f"其他人已保存 {marker}")
            cdp.element('[role="dialog"] button', "保存定义", click=True)
            cdp.element('[role="dialog"] [role="alert"]', "TBox 已变更", substring=True)
            assert cdp.js('document.querySelector("[role=dialog] input[aria-label=名称]").value') == f"我的草稿 {marker}"
            assert _terms(client, base)[1][source]["label"] == f"其他人已保存 {marker}"
            cancel()
            cdp.element('[role="tab"]', '目录', click=True)
            cdp.element('.ant-tree-title', f"其他人已保存 {marker}", click=True)
            _wait(lambda: cdp.js('document.querySelector("input[aria-label=名称]")?.value') == f"其他人已保存 {marker}",
                  "directory did not select the class before import")
            imported_name, file_name = f"导入更新的类 {marker}", f"update-{marker}.ttl"
            turtle = f'<{nodes[0]["iri"]}> a <http://www.w3.org/2002/07/owl#Class> ; <http://www.w3.org/2000/01/rdf-schema#label> "{imported_name}" .'
            cdp.js(f"""(() => {{
                const upload = document.querySelector('input[type=file][accept=".ttl,.owl"]');
                const files = new DataTransfer();
                files.items.add(new File([{json.dumps(turtle)}], {json.dumps(file_name)}));
                upload.files = files.files;
                upload.dispatchEvent(new Event('change', {{ bubbles: true }}));
            }})()""")
            cdp.element('[role="dialog"]', file_name, substring=True)
            imports = base + "/tbox-imports"
            recent = _status(client.get(imports), 200).json()
            drafts.append(next(item["id"] for item in recent if item["filename"] == file_name))
            cdp.element('[role="dialog"] .ant-table-thead input[type="checkbox"]', click=True)
            cdp.element('[role="dialog"] button', '采纳所选差异', click=True)
            assert acknowledge(imported_name)["id"] == source
            _wait(lambda: cdp.js('document.querySelector("input[aria-label=名称]")?.value') == imported_name,
                  "clean directory form did not load the imported definition")
            cdp.element('[role="tab"]', '关系图', click=True)
            _fit(cdp)
            start = _point(cdp, order + " .tbox-node-title")
            _drag(cdp, start, (start[0] + 48, start[1] + 32))
            assert _point(cdp, order + " .tbox-node-title") != start
            assert _terms(client, base)[0] == revision[0]
            _pick(cdp, "切换公司", options[other])
            cdp.element('[role="menuitem"]', '企业本体 TBox', click=True)
            cdp.element('[role="tab"]', '关系图', click=True)
            assert not cdp.js(f'Boolean(document.querySelector({json.dumps(order)}))')

            _pick(cdp, "切换公司", options[company])
            client_path = base + "/tbox-imports"
            removed_name, removed_iri = f"待撤回定义 {marker}", f"urn:test:removed:{marker}"
            turtle = f'<{removed_iri}> a <http://www.w3.org/2002/07/owl#Class> ; <http://www.w3.org/2000/01/rdf-schema#label> "{removed_name}" .'.encode()
            imported = _status(client.post(client_path, files={"file": (f"{marker}.ttl", turtle)}), 201).json()["id"]
            drafts.append(imported)
            _status(client.post(f"{client_path}/{imported}/apply", json={"iris": [removed_iri]}), 200)
            removed_term = acknowledge(removed_name)
            cdp.page()
            if companies[0]["id"] != company:
                _pick(cdp, "切换公司", options[company])
            cdp.element('[role="menuitem"]', '企业本体 TBox', click=True)
            cdp.element('.ant-tree-title', removed_name, click=True)
            _wait(lambda: cdp.js('document.querySelector("input[aria-label=名称]")?.value') == removed_name,
                  "directory did not select the definition before reversal")
            inverse = _status(client.post(f"{client_path}/{imported}/reverse"), 201).json()["id"]
            drafts.append(inverse)
            _status(client.post(f"{client_path}/{inverse}/apply", json={"iris": [removed_iri]}), 200)
            revision[0] += 1
            button("保存定义")
            cdp.element('[role="alert"]', "此定义已移除", substring=True)
            cdp.element('[role="tab"]', '关系图', click=True)
            cdp.element('[role="tab"]', '目录', click=True)
            assert not cdp.js('Array.from(document.querySelectorAll("input[aria-label=名称]")).some(e => e.getClientRects().length)')
            assert removed_term["id"] not in _terms(client, base)[1]
        except Exception:
            session.capture()
            _screenshot(cdp, ctx.report_dir / "tbox-graph-failure.png", "")
            raise
