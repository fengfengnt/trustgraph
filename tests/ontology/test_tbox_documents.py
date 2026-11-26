"""Exercise the deployed TBox import worker in a disposable test lane."""

from uuid import uuid4

from tests.ontology.fixtures import MANIFEST, ROOT
from tests.ontology.test_bootstrap_access import _company, _status
from tests.ontology.test_browser import _wait


def tbox_documents(ctx):
    ctx.target.validate("empty")
    client = ctx.session()
    base = f"/api/companies/{_company(ctx)}"
    batches = base + "/tbox-document-batches"
    role = MANIFEST["roles"][ctx.role]
    class_key = role["facts"][0]["subject_type"]
    iri = role["namespace"] + class_key
    label = role["terms"][class_key]["label"]
    alias = label + "记录"

    def workspace():
        return _status(client.get(base), 200).json()

    before = workspace()
    formal = next((term for term in before["terms"] if term["iri"] == iri), None)
    if formal is None:
        term_id = str(uuid4())
        _status(client.put(f"{base}/terms/{term_id}", json={
            "kind": "class", "label": label, "iri": iri, "definition": "合成业务合同",
            "baseRevision": before["tboxRevision"],
        }), 200)
        formal = next(term for term in workspace()["terms"] if term["id"] == term_id)
    assert alias not in formal.get("aliases", [])

    def extract(fixture):
        pdf = ROOT / MANIFEST["cases"][f"{ctx.role}-{fixture}"]["pdf"]
        batch = _status(client.post(batches), 201).json()
        path = batches + "/" + batch["id"]
        file = _status(client.post(path + "/files", files={
            "file": (pdf.name, pdf.read_bytes(), "application/pdf"),
        }), 202).json()

        def parsed():
            row = _status(client.get(path), 200).json()["files"][0]
            assert row["status"] != "failed", row["error"]
            return row["status"] == "succeeded"

        _wait(parsed, "Docling did not finish parsing", timeout=150)
        _status(client.post(path + "/extract", json={"jobIds": [file["id"]]}), 202)

        def completed():
            result = _status(client.get(path), 200).json()
            assert result["status"] != "failed", result["error"]
            return result if result["status"] == "succeeded" else None

        return path, _wait(completed, "fixed TBox model did not finish extraction", timeout=150)

    path, primary = extract("primary")
    candidate = next(row for row in primary["candidates"] if row["label"] == alias)
    assert candidate["iri"] == "urn:yunhe:term:" + candidate["id"]
    assert any(target["iri"] == formal["iri"] and target["mergeable"] for target in candidate["similar"])
    assert candidate["evidence"][0]["page"] == 1
    assert candidate["evidence"][0]["excerpt"] == role["facts"][0]["excerpt"]
    merged = _status(client.patch(f"{path}/candidates/{candidate['id']}", json={
        "action": "merge", "version": candidate["version"], "targetIri": formal["iri"],
        "currentRevision": primary["currentRevision"],
    }), 200).json()
    assert next(row for row in merged["candidates"] if row["id"] == candidate["id"])["status"] == "merged"
    assert {row["structure"]["ownerClassId"] for row in merged["candidates"] if row["kind"] == "attribute"} == {formal["id"]}
    current = next(term for term in workspace()["terms"] if term["id"] == formal["id"])
    assert current["iri"] == iri and alias in current["aliases"]

    _, peer = extract("peer")
    assert peer["candidates"] and all(row["kind"] == "attribute" for row in peer["candidates"])
    assert {row["structure"]["ownerClassId"] for row in peer["candidates"]} == {formal["id"]}
    assert _status(client.get(base + "/document-jobs"), 200).json() == []
