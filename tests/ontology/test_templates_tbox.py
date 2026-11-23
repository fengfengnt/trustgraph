"""HTTPS acceptance cases for shared templates and TBox changes."""

from contextlib import contextmanager
from hashlib import sha256
from io import BytesIO
from unittest.mock import patch
from uuid import uuid4

from psycopg.types.json import Jsonb
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject

from tests.ontology.fixtures import MANIFEST, ROOT, extraction_fact, wait_for
from tests.ontology.runtime import COMPANY_ROLES, CaseContext, EnvironmentBlocked
from tests.ontology.test_bootstrap_access import _company, _status

REVISION_ORIGINAL = "ontology revision original"
REVISION_EDITED = "ontology revision edited"


def _template_state(connection):
    return (
        {str(row["id"]): row for row in connection.execute("SELECT * FROM template_candidates")},
        {str(row["id"]): row for row in connection.execute("SELECT * FROM template_releases")},
    )


def _role_inputs(connection, role):
    terms = connection.execute("""
        SELECT t.company_id,t.id::text,t.kind,t.label,t.iri,t.definition,
            EXISTS (SELECT 1 FROM jsonb_array_elements(r.snapshot->'terms') AS term
                    WHERE term->>'id'=t.id::text) AS inherited
        FROM tbox_terms t JOIN companies c ON c.id=t.company_id
        LEFT JOIN template_releases r ON r.id=c.template_release_id
        WHERE c.role=%s ORDER BY t.company_id,t.id
    """, (COMPANY_ROLES[role],)).fetchall()
    facts = connection.execute("""
        SELECT f.company_id,f.id::text,cls.label AS class_label,prop.kind AS predicate_kind,
               prop.label AS predicate,f.subject,f.object,d.sha256
        FROM abox_facts f JOIN companies c ON c.id=f.company_id
        JOIN source_documents d ON (d.company_id,d.id)=(f.company_id,f.document_id)
        JOIN tbox_terms cls ON (cls.company_id,cls.iri)=(f.company_id,f.subject_type) AND cls.kind='class'
        JOIN tbox_terms prop ON (prop.company_id,prop.iri)=(f.company_id,f.predicate_iri) AND prop.kind=f.predicate_kind
        WHERE c.role=%s AND f.status='approved' AND f.publication_status='published'
        ORDER BY f.company_id,f.id
    """, (COMPANY_ROLES[role],)).fetchall()
    return terms, facts


def _fixture_candidates(ctx):
    import templates

    role = ctx.role
    spec = MANIFEST["roles"][role]
    formal = next(fact for fact in spec["facts"] if fact.get("publish"))
    class_ = spec["terms"][formal["subject_type"]]
    property_ = spec["terms"][formal["predicate"]]
    rejected = spec["terms"][next(fact["predicate"] for fact in spec["facts"] if not fact.get("publish"))]
    key = lambda term: templates.term_key(term["kind"], term["label"])
    term_id = lambda term: str(templates.candidate_id(role, "tbox", key(term)))
    abox = str(templates.candidate_id(role, "abox", (
        key(class_), key(property_), formal["subject"], formal["object"],
    )))
    companies, digests, proven_terms, proven_facts = set(), set(), {}, set()
    for alias, part in (("default", "primary"), ("peer", "peer")):
        company = _company(ctx, identity=alias)
        client = ctx.session(identity=alias)
        prefix = f"/api/companies/{company}"
        filename = MANIFEST["cases"][f"{role}-{part}"]["pdf"]
        expected = extraction_fact(spec, formal)
        workspace = _status(client.get(prefix), 200).json()
        facts = [row for row in workspace["facts"] if row["file"] == filename
                 and row["status"] == "approved" and row["publicationStatus"] == "published"
                 and all(row[field] == value for field, value in expected.items())]
        if len(facts) != 1:
            raise EnvironmentBlocked("same-role company is missing its published fixture fact")
        raw = _status(client.get(f"{prefix}/documents/{facts[0]['documentId']}"), 200).content
        if raw != (ROOT / filename).read_bytes():
            raise EnvironmentBlocked("template fixture document differs from the declared PDF")
        companies.add(company)
        digest = sha256(raw).hexdigest()
        digests.add(digest)
        proven_facts.add((company, facts[0]["id"], digest))
        fixture_iris = {spec["namespace"] + name: term for name, term in spec["terms"].items()}
        for term in workspace["terms"]:
            expected = fixture_iris.get(term["iri"])
            if expected and all(term[field] == expected[field] for field in ("kind", "label")):
                proven_terms.setdefault(term_id(expected), set()).add((company, term["id"]))
    assert len(companies) == len(digests) == 2
    shared = {candidate: ids for candidate, ids in proven_terms.items()
              if {company for company, _ in ids} == companies}
    return shared, proven_facts, term_id(class_), term_id(property_), abox, term_id(rejected), class_, property_, formal


def _template_review(ctx, *, publish):
    import templates

    role = ctx.role
    contributors, fact_sources, cls, prop, abox, rejected, class_, property_, formal = _fixture_candidates(ctx)
    allowed = set(contributors) | {abox}
    path = f"/api/templates/{role}"
    client = ctx.session("platform")
    chosen = {cls, prop, abox} if publish else {cls, rejected}
    planned_changes = {}
    review_intents = {}
    reviewer = ctx.credentials("platform").username

    def guard(connection, current, published):
        if (_role_inputs(connection, role) != input_baseline or published != releases
                or {key: row for key, row in current.items() if key not in allowed}
                != {key: row for key, row in candidates.items() if key not in allowed}):
            raise EnvironmentBlocked("unrelated template records or same-type inputs changed")

    def verify_contributors(inputs):
        terms, facts = inputs
        actual_terms = {key: set() for key in contributors}
        for row in terms:
            key = str(templates.candidate_id(role, "tbox", templates.term_key(row["kind"], row["label"])))
            if key in contributors and not row["inherited"]:
                actual_terms[key].add((row["company_id"], row["id"]))
        actual_facts = {(row["company_id"], row["id"], row["sha256"]) for row in facts
                        if templates.term_key("class", row["class_label"]) == templates.term_key("class", class_["label"])
                        and templates.term_key(row["predicate_kind"], row["predicate"])
                        == templates.term_key(property_["kind"], property_["label"])
                        and templates.text_key(row["subject"]) == formal["subject"]
                        and templates.text_key(row["object"]) == formal["object"]}
        if actual_terms != contributors or actual_facts != fact_sources:
            raise EnvironmentBlocked("template candidate has fixture inputs or outside contributors that changed")

    def preflight(connection, required):
        @contextmanager
        def local_database():
            yield connection

        # Preview the global recomputation transactionally before permitting any HTTPS write.
        before, release_before = _template_state(connection)
        guard(connection, before, release_before)
        with connection.transaction(force_rollback=True), patch.object(templates, "database", local_database):
            predicted = {str(row["id"]) for row in templates.extract(role)["candidates"]}
            after, release_after = _template_state(connection)
            drift = {key for key in before.keys() | after.keys() if before.get(key) != after.get(key)}
            if (not drift <= allowed or release_after != release_before
                    or any((after.get(key) or before[key])["company_type"] != role for key in drift)):
                raise EnvironmentBlocked("template recomputation would change unrelated records")
            if not required <= predicted:
                raise EnvironmentBlocked("expected fixture candidates are missing")
            for key in drift:
                planned_changes.setdefault(key, []).append(after.get(key))

    with ctx.database() as connection:
        candidates, releases = _template_state(connection)
        input_baseline = _role_inputs(connection, role)
        verify_contributors(input_baseline)
        if not chosen | {abox, prop} <= allowed:
            raise EnvironmentBlocked("expected shared terms lack two proven fixture contributors")
        if any(candidates[key]["status"] != "pending" for key in chosen & candidates.keys()):
            raise EnvironmentBlocked("fixture candidates already have a review decision")
        preflight(connection, chosen | {abox})

    new_release = None

    def restore():
        with ctx.database() as connection:
            templates.lock_template(connection, role)
            current, published = _template_state(connection)
            assert _role_inputs(connection, role) == input_baseline
            assert {key: row for key, row in current.items() if key not in allowed} == {
                key: row for key, row in candidates.items() if key not in allowed
            }
            assert all(current.get(key, candidates.get(key))["company_type"] == role
                       for key in allowed & (current.keys() | candidates.keys()))
            assert all(published.get(key) == row for key, row in releases.items())
            for key in published.keys() - releases.keys():
                row = published[key]
                assert new_release is not None and (
                    row["company_type"], row["version"], row["snapshot"], row["published_by"]
                ) == new_release
                connection.execute("DELETE FROM template_releases WHERE id=%s", (row["id"],))
            drift = {key for key in allowed if current.get(key) != candidates.get(key)}
            if drift:
                for key in drift:
                    row = current.get(key)
                    if row in planned_changes.get(key, ()):
                        continue
                    decision, source = review_intents.get(key, (None, None))
                    assert decision and row and row["status"] == decision and row["decided_by"] == reviewer
                    assert row["decided_at"] is not None and all(
                        row[field] == source[field] for field in ("kind", "data", "company_count")
                    )
                connection.execute("DELETE FROM template_candidates WHERE company_type=%s AND id=ANY(%s::uuid[])",
                                   (role, sorted(drift)))
                for key in drift & candidates.keys():
                    row = {**candidates[key], "data": Jsonb(candidates[key]["data"])}
                    connection.execute("""
                        INSERT INTO template_candidates
                        (id,company_type,kind,data,company_count,status,decided_by,decided_at)
                        VALUES (%(id)s,%(company_type)s,%(kind)s,%(data)s,%(company_count)s,
                                %(status)s,%(decided_by)s,%(decided_at)s)
                    """, row)
            assert _template_state(connection) == (candidates, releases)

    ctx.defer_cleanup("template candidates and release baseline", restore)
    before = _status(client.get(path), 200).json()
    extracted = _status(client.post(path + "/extract"), 200).json()
    listed = {row["id"]: row for row in extracted["candidates"]}
    assert extracted["release"] == before["release"]
    assert listed[cls]["kind"] == "tbox" and listed[cls]["data"]["label"] == class_["label"]
    fact = listed[abox]
    assert fact["kind"] == "abox" and fact["company_count"] == listed[cls]["company_count"] == 2
    assert {key: fact["data"][key] for key in ("classLabel", "predicate", "subject", "object")} == {
        "classLabel": class_["label"], "predicate": property_["label"],
        "subject": formal["subject"], "object": formal["object"],
    }
    decisions = {key: "approved" for key in chosen} if publish else {cls: "approved", rejected: "rejected"}
    for key, decision in sorted(decisions.items()):
        assert listed[key]["status"] == "pending"
        with ctx.database() as connection:
            current, released = _template_state(connection)
            guard(connection, current, released)
            row = current[key]
            assert row["status"] == "pending" and all(
                row[field] == listed[key][field] for field in ("kind", "data", "company_count")
            )
        review_intents[key] = decision, listed[key]
        assert _status(client.patch(f"{path}/candidates/{key}", json={"decision": decision}), 200).json() == {
            "status": decision,
        }
    with ctx.database() as connection:
        preflight(connection, chosen)
    again = _status(client.post(path + "/extract"), 200).json()
    reviewed = {row["id"]: row for row in again["candidates"]}
    assert again["release"] == before["release"]
    assert all(reviewed[key]["data"] == listed[key]["data"] and reviewed[key]["status"] == decision
               for key, decision in decisions.items())
    if publish:
        with ctx.database() as connection:
            guard(connection, *_template_state(connection))
        approved = [row for _, row in sorted(reviewed.items()) if row["status"] == "approved"]
        snapshot = {"terms": [row["data"] for row in approved if row["kind"] == "tbox"],
                    "facts": [row["data"] for row in approved if row["kind"] == "abox"]}
        previous = before["release"]
        version = 1 if previous is None else previous["version"] + (previous["snapshot"] != snapshot)
        new_release = (role, version, snapshot, reviewer)
        release = _status(client.post(path + "/publish"), 200).json()
        assert release["version"] == version and release["snapshot"] == snapshot
        return client, path, release
    _status(client.patch(f"{path}/candidates/{rejected}", json={"decision": "approved"}), 409)


def template_common(ctx: CaseContext) -> None:
    ctx.target.validate("fixed")
    _template_review(ctx, publish=False)


def template_onboard(ctx: CaseContext) -> None:
    ctx.target.validate("fixed")
    role = ctx.role
    fixture = MANIFEST["onboarding"][role]
    company = "auto-" + fixture["company_suffix"]
    graph = ctx.graph(company)
    collections = graph.list_collections()
    approved = next((item for item in collections if item["collection"] == "approved"), None)
    if approved is None or not graph.collection_empty("approved"):
        raise EnvironmentBlocked("reserved onboarding collection is missing or is not empty")
    platform = ctx.session("platform")
    company_path = f"/api/companies/{company}"

    def company_rows():
        with ctx.database() as connection:
            return connection.execute("SELECT id FROM companies WHERE id=%s", (company,)).fetchall()

    before = platform.get(company_path)
    if before.status_code == 200 or company_rows():
        raise EnvironmentBlocked("reserved onboarding company already exists")
    _status(before, 404)
    client, path, release = _template_review(ctx, publish=True)
    terms = release["snapshot"]["terms"]
    payload = {"id": company, "name": fixture["name"], "version": release["version"]}

    def restore_collection():
        current = graph.list_collections()
        if not any(item["collection"] == "approved" for item in current):
            graph.restore_collection(approved)
        assert sorted(graph.list_collections(), key=lambda item: item["collection"]) == sorted(
            collections, key=lambda item: item["collection"]
        )
        assert graph.collection_empty("approved")

    def remove_company():
        with ctx.database() as connection:
            row = connection.execute("""
                SELECT c.name,c.role,r.version,r.company_type FROM companies c
                JOIN template_releases r ON c.template_release_id=r.id WHERE c.id=%s FOR UPDATE OF c
            """, (company,)).fetchone()
            if row is not None:
                assert row == {"name": fixture["name"], "role": COMPANY_ROLES[role],
                               "version": release["version"], "company_type": role}
                rows = connection.execute("""
                    SELECT id::text,kind,label,iri,definition FROM tbox_terms WHERE company_id=%s
                """, (company,)).fetchall()
                assert sorted(rows, key=lambda row: row["id"]) == sorted(terms, key=lambda row: row["id"])
                connection.execute("DELETE FROM tbox_terms WHERE company_id=%s", (company,))
                connection.execute("DELETE FROM companies WHERE id=%s", (company,))
        assert company_rows() == []
        _status(platform.get(company_path), 404)

    ctx.defer_cleanup("reserved onboarding collection", restore_collection)
    ctx.defer_cleanup("reserved onboarding company", remove_company)
    assert _status(client.post(path + "/onboard/check", json=payload, timeout=35), 200).json()["ready"] is True
    graph.delete_collection("approved")
    missing = _status(client.post(path + "/onboard/check", json=payload, timeout=35), 200).json()
    assert missing["ready"] is False
    assert any(row["name"] == "正式集合" and row["ok"] is False for row in missing["checks"])
    rejected = _status(client.post(path + "/onboard", json=payload, timeout=35), 422).json()["detail"]
    assert rejected["checks"] == missing["checks"]
    assert company_rows() == []
    _status(platform.get(company_path), 404)
    restore_collection()
    assert _status(client.post(path + "/onboard/check", json=payload, timeout=35), 200).json()["ready"] is True
    assert _status(client.post(path + "/onboard", json=payload, timeout=35), 201).json() == {
        "id": company, "name": fixture["name"], "role": COMPANY_ROLES[role],
    }
    onboarded = _status(platform.get(company_path), 200).json()
    assert sorted(onboarded["terms"], key=lambda row: row["id"]) == sorted(terms, key=lambda row: row["id"])
    assert onboarded["template"] == {"version": release["version"], "facts": release["snapshot"]["facts"]}


def _import_scope(ctx, company, *, term_id=None):
    marker = "ontology-reg-" + uuid4().hex
    prefix = f"urn:yunhe:{marker}:"
    filenames = [marker + ext for ext in (".ttl", ".owl", "-dtd.owl")]
    filenames.extend("撤回 " + name for name in filenames[:2])

    def state(connection):
        terms = connection.execute("""
            SELECT * FROM tbox_terms WHERE company_id=%s ORDER BY id
        """, (company,)).fetchall()
        drafts = connection.execute("""
            SELECT * FROM tbox_imports WHERE company_id=%s ORDER BY id
        """, (company,)).fetchall()
        return terms, drafts

    def newer_references(connection, revision):
        return connection.execute("""
            SELECT 'document' AS kind, id FROM source_documents WHERE company_id=%s AND tbox_revision>%s
            UNION ALL
            SELECT 'job' AS kind, id FROM document_jobs WHERE company_id=%s AND tbox_revision>%s
            ORDER BY kind,id
        """, (company, revision, company, revision)).fetchall()

    with ctx.database() as connection:
        revision = connection.execute("SELECT tbox_revision FROM companies WHERE id=%s",
                                      (company,)).fetchone()["tbox_revision"]
        baseline = state(connection)
        references = newer_references(connection, revision)
        assert not any(row["iri"].startswith(prefix) for row in baseline[0])
        assert not any(row["filename"] in filenames for row in baseline[1])

    def restore():
        with ctx.database() as connection:
            current = connection.execute("SELECT tbox_revision FROM companies WHERE id=%s FOR UPDATE",
                                         (company,)).fetchone()["tbox_revision"]
            terms, drafts = state(connection)
            owned_terms = [row for row in terms if row["iri"].startswith(prefix)]
            owned_drafts = [row for row in drafts if row["filename"] in filenames]
            assert ([row for row in terms if row not in owned_terms],
                    [row for row in drafts if row not in owned_drafts]) == baseline
            manual = next((row for row in owned_terms if row["id"] == term_id), None)
            manual_writes = 0 if manual is None else 1 + (manual["definition"] == REVISION_EDITED)
            delta = manual_writes + sum(row["status"] == "applied" for row in owned_drafts)
            assert current == revision + delta
            assert newer_references(connection, revision) == references
            if owned_drafts:
                connection.execute("DELETE FROM tbox_imports WHERE company_id=%s AND id=ANY(%s)",
                                   (company, [row["id"] for row in owned_drafts]))
            if owned_terms:
                connection.execute("DELETE FROM tbox_terms WHERE company_id=%s AND id=ANY(%s)",
                                   (company, [row["id"] for row in owned_terms]))
            if delta:
                connection.execute("UPDATE companies SET tbox_revision=%s WHERE id=%s", (revision, company))
            assert state(connection) == baseline

    ctx.defer_cleanup("test-owned TBox imports and revision", restore)
    return marker, prefix, revision


def _preview(client, path, marker, prefix, ext, *, dtd=False):
    raw = (ROOT / f"ontology-change.{ext}").read_bytes().replace(
        b"urn:yunhe:ontology-test:v1:", prefix.encode("ascii")
    )
    if dtd:
        raw = raw.replace(b"<rdf:RDF", b"<!DOCTYPE rdf:RDF []>\n<rdf:RDF", 1)
    name = marker + ("-dtd" if dtd else "") + "." + ext
    media = "text/turtle" if ext == "ttl" else "application/rdf+xml"
    return _status(client.post(path, files={"file": (name, raw, media)}), 422 if dtd else 201)


def tbox_import(ctx: CaseContext) -> None:
    ctx.target.validate("fixed")
    company, other = _company(ctx), _company(ctx, identity="peer")
    assert company != other
    client, peer = ctx.session(), ctx.session(identity="peer")
    base, peer_base = (f"/api/companies/{item}" for item in (company, other))
    path, peer_path = (item + "/tbox-imports" for item in (base, peer_base))
    peer_marker, peer_prefix, _ = _import_scope(ctx, other)
    other_draft = _preview(peer, peer_path, peer_marker, peer_prefix, "ttl").json()
    other_id = other_draft["id"]
    _status(client.get(f"{peer_path}/{other_id}"), 403)
    _status(client.get(f"{path}/{other_id}"), 404)
    _status(client.post(f"{path}/{other_id}/apply", json={"iris": [peer_prefix + "InspectionReport"]}), 404)
    assert _status(peer.get(f"{peer_path}/{other_id}"), 200).json() == other_draft

    marker, prefix, revision = _import_scope(ctx, company)
    iri, method, support = (prefix + name for name in ("InspectionReport", "inspectionMethod", "supportsInspection"))

    def terms():
        return {row["iri"]: row for row in _status(client.get(base), 200).json()["terms"]}

    def apply(draft, chosen, expected_revision):
        result = _status(client.post(f"{path}/{draft['id']}/apply", json={"iris": chosen}), 200).json()
        assert result == {"revision": expected_revision, "count": len(chosen)}

    before = _status(client.get(path), 200).json()
    _preview(client, path, marker, prefix, "owl", dtd=True)
    assert _status(client.get(path), 200).json() == before
    ttl = _preview(client, path, marker, prefix, "ttl").json()
    assert ttl["revision"] == revision and ttl["status"] == "draft"
    assert {row["iri"]: row["operation"] for row in ttl["changes"]} == {iri: "add", method: "add"}
    apply(ttl, [iri], revision + 1)
    assert terms()[iri]["definition"] == "合成检验报告类。" and method not in terms()
    owl = _preview(client, path, marker, prefix, "owl").json()
    assert owl["revision"] == revision + 1
    assert {row["iri"]: row["operation"] for row in owl["changes"]} == {iri: "update", support: "add"}
    apply(owl, [iri, support], revision + 2)
    updated = terms()
    assert updated[iri]["definition"] == "合成检验报告及其复核说明。"
    assert updated[support]["kind"] == "relation"
    inverse = _status(client.post(f"{path}/{owl['id']}/reverse"), 201).json()
    assert {row["iri"]: row["operation"] for row in inverse["changes"]} == {iri: "update", support: "remove"}
    apply(inverse, [iri, support], revision + 3)
    restored = terms()
    assert restored[iri]["definition"] == "合成检验报告类。" and support not in restored
    _status(client.post(f"{path}/{owl['id']}/reverse"), 409)


def _revision_pdf(role, marker):
    writer = PdfWriter(clone_from=ROOT / MANIFEST["cases"][f"{role}-primary"]["pdf"])
    page = writer.pages[0]
    content = page.get_contents().get_data()
    footer = b"BT /F1 10 Tf 56 55 Td (Synthetic ontology acceptance data) Tj ET"
    assert content.count(footer) == 1
    stream = DecodedStreamObject()
    line = f"BT /F1 12 Tf 56 680 Td (Ontology revision input {marker}) Tj ET"
    stream.set_data(content.replace(footer, line.encode("ascii")))
    page.replace_contents(stream)
    pdf = BytesIO()
    writer.write(pdf)
    return pdf.getvalue()


def _revision_job(ctx, client, company, marker, revision):
    graph = ctx.graph(company)
    pdf = _revision_pdf(ctx.role, marker)
    filename, digest = marker + ".pdf", sha256(pdf).hexdigest()
    path = f"/api/companies/{company}/document-jobs"

    def job():
        with ctx.database() as connection:
            return connection.execute("""
                SELECT id,filename,status,document_id,attempt,result FROM document_jobs
                WHERE company_id=%s AND sha256=%s AND tbox_revision=%s
            """, (company, digest, revision)).fetchone()

    def terminal(row):
        return row is None or row["status"] == "failed" or (
            row["status"] == "succeeded" and (row["result"] or {}).get("extractionStatus") in
            {"succeeded", "failed", "empty"}
        )

    def wait():
        return wait_for(job, terminal, "TBox revision document job has not reached terminal state")

    def remove():
        row = job()
        if row is None:
            return
        assert terminal(row) and row["filename"] == filename
        graph.remove_job_documents(str(row["id"]), row["attempt"])
        ids = (company, row["document_id"])
        with ctx.database() as connection:
            if row["document_id"]:
                document = connection.execute("""
                    SELECT sha256,filename,tbox_revision FROM source_documents
                    WHERE company_id=%s AND id=%s FOR UPDATE
                """, ids).fetchone()
                assert document == {"sha256": digest, "filename": filename, "tbox_revision": revision}
                assert connection.execute("""
                    SELECT count(*) AS count FROM abox_facts
                    WHERE company_id=%s AND document_id=%s AND (status<>'pending' OR publication_status<>'unpublished')
                """, ids).fetchone()["count"] == 0
                connection.execute("DELETE FROM abox_facts WHERE company_id=%s AND document_id=%s", ids)
                connection.execute("DELETE FROM document_chunks WHERE company_id=%s AND document_id=%s", ids)
            connection.execute("DELETE FROM document_jobs WHERE company_id=%s AND id=%s", (company, row["id"]))
            if row["document_id"]:
                connection.execute("DELETE FROM source_documents WHERE company_id=%s AND id=%s", ids)
        assert job() is None
        _status(client.get(f"{path}/{row['id']}"), 404)

    assert job() is None
    ctx.defer_wait("run-owned TBox document job", wait)
    ctx.defer_cleanup("run-owned TBox document and parsing artifacts", remove)
    queued = _status(client.post(path, files={"file": (filename, pdf, "application/pdf")}), 202).json()
    assert queued["status"] == "queued" and queued["tboxRevision"] == revision and queued["attempt"] == 1
    return f"{path}/{queued['id']}", wait


def tbox_revision(ctx: CaseContext) -> None:
    ctx.target.validate("fixed")
    company = _company(ctx)
    client = ctx.session()
    base = f"/api/companies/{company}"
    term_id = uuid4()
    marker, prefix, revision = _import_scope(ctx, company, term_id=term_id)
    path = base + "/tbox-imports"
    draft = _preview(client, path, marker, prefix, "ttl").json()
    assert draft["revision"] == revision
    term = {"kind": "class", "label": "修订验收词条", "iri": prefix + "RevisionCheck", "definition": REVISION_ORIGINAL}
    term_path = f"{base}/terms/{term_id}"
    assert _status(client.put(term_path, json=term), 200).json()["tbox_revision"] == revision + 1
    _status(client.post(f"{path}/{draft['id']}/apply", json={"iris": [prefix + "InspectionReport"]}), 409)
    assert _status(client.get(f"{path}/{draft['id']}"), 200).json()["status"] == "draft"
    job_path, wait = _revision_job(ctx, client, company, marker, revision + 1)
    edited = {**term, "definition": REVISION_EDITED}
    assert _status(client.put(term_path, json=edited), 200).json()["tbox_revision"] == revision + 2
    in_flight = _status(client.get(job_path), 200).json()
    if in_flight["status"] not in {"queued", "running"}:
        raise EnvironmentBlocked("document parsing ended before revision overlap could be observed")
    assert [row for row in _status(client.get(base), 200).json()["terms"] if row["iri"] == term["iri"]] == [
        {"id": str(term_id), **edited},
    ]
    finished = wait()
    assert finished["status"] == "succeeded" and finished["result"]["extractionStatus"] == "succeeded"
    result = _status(client.get(job_path), 200).json()
    assert result["tboxRevision"] == revision + 1 and result["documentId"] == str(finished["document_id"])
    first_page = result["result"]["pages"][0]
    normalized = " ".join(first_page["text"].split())
    assert first_page["page"] == 1 and f" Ontology revision input {marker} " in f" {normalized} "
    with ctx.database() as connection:
        job = connection.execute("""
            SELECT j.terms, d.tbox_revision FROM document_jobs j JOIN source_documents d
            ON (d.company_id,d.id)=(j.company_id,j.document_id)
            WHERE j.company_id=%s AND j.id=%s
        """, (company, finished["id"])).fetchone()
    assert job["tbox_revision"] == revision + 1
    assert [row for row in job["terms"] if row["iri"] == term["iri"]] == [term]
