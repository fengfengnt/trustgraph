"""The egress boundary for explicit live ontology acceptance."""

from functools import cache
from hashlib import sha256
import json
import os
import re
from uuid import UUID

from fastapi import FastAPI, HTTPException
import httpx
from pypdf import PdfReader

from fixture_model import ANSWER_PROMPT, EXTRACT_PROMPT, GRAPH_ANSWER, UnmatchedRequest, chat_request, physical_pages, unmatched
from fixtures import MANIFEST, ROOT
from tbox_extraction import PROMPT as TBOX_PROMPT


app = FastAPI()
app.add_exception_handler(UnmatchedRequest, unmatched)


def vendor_config():
    model = os.getenv("ONTOLOGY_LIVE_MODEL")
    base_url = os.getenv("OPENAI_BASE_URL")
    key = os.getenv("OPENAI_TOKEN")
    if not (model and base_url and base_url.startswith("https://") and key):
        raise HTTPException(503, "Scoped live model is not configured")
    return model, base_url, key


@app.get("/healthz")
def health():
    vendor_config()
    return {"ready": True}


@app.get("/v1/models")
def models():
    model, _, _ = vendor_config()
    return {"object": "list", "data": [
        {"id": model, "object": "model", "created": 0, "owned_by": "ontology-tests"},
    ]}


@cache
def canonical_documents():
    return [(case, [" ".join(page.extract_text().split()) for page in PdfReader(ROOT / case["pdf"]).pages])
            for case in MANIFEST["cases"].values()]


def synthetic_identifier(texts, baseline):
    prefix = re.escape(baseline.partition("-")[0])
    ids = set(re.findall(r"(?<![A-Za-z0-9-])" + prefix + r"-AUTO-[A-F0-9]{12}(?![A-Za-z0-9-])",
                         " ".join(texts)))
    if len(ids) > 1 or (ids and any(baseline in text for text in texts)):
        return None
    return next(iter(ids), baseline)


def whitelist_extraction(payload):
    pages = list(physical_pages(payload["pages"]).values())
    for case, canonical in canonical_documents():
        role = MANIFEST["roles"][case["role"]]
        baseline = role["identifier"]
        identifier = synthetic_identifier(pages, baseline)
        if not identifier:
            continue
        comparison = [text.replace(identifier, baseline) for text in pages]
        hashes = [sha256(text.encode()).hexdigest() for text in comparison]
        if comparison == canonical or hashes == case.get("docling_page_hashes"):
            break
    else:
        raise UnmatchedRequest("Live extraction requires the entire registered synthetic PDF text")
    supplied = {(term["kind"], term["iri"]) for term in payload["tbox"]}
    required = {fact[key] for fact in role["facts"] for key in ("subject_type", "predicate")}
    tbox = [{"iri": role["namespace"] + key, "definition": "", **role["terms"][key]} for key in sorted(required)]
    if any((term["kind"], term["iri"]) not in supplied for term in tbox):
        raise UnmatchedRequest("Live extraction requires the registered synthetic TBox terms")
    return {"pages": [{"page": number, "text": text} for number, text in enumerate(pages, 1)], "tbox": tbox}, None


def whitelist_question(system, payload):
    mode = "graph" if system == GRAPH_ANSWER else "formal"
    question = payload["question"]
    if not isinstance(question, str):
        raise UnmatchedRequest("Live question must be text")
    for role_name, role in MANIFEST["roles"].items():
        baseline = role["identifier"]
        identifier = synthetic_identifier([question], baseline) if mode == "formal" else baseline
        if identifier and question == role[f"{mode}_question"].replace(baseline, identifier):
            break
    else:
        raise UnmatchedRequest("Live question is not registered")
    if mode == "graph":
        expected = [(edge["source"]["key"], edge["target"]["key"], edge["excerpt"], edge["predicate"], edge["page"])
                    for edge in role["edges"]]
    else:
        expected = [(fact["subject"].replace(baseline, identifier), fact["object"],
                     fact["excerpt"].replace(baseline, identifier), fact["predicate"], fact["page"])
                    for fact in role["facts"] if fact.get("publish")]
    bindings = {}
    facts = []
    for number, (subject, value, excerpt, predicate, page) in enumerate(expected, 1):
        allowed_pages = [texts[page - 1].replace(baseline, identifier)
                         for case, texts in canonical_documents() if case["role"] == role_name]
        candidates = {item["id"] for item in payload["facts"]
                      if (item["subject"], item["object"]) == (subject, value)
                      and isinstance(item["excerpt"], str) and excerpt in item["excerpt"]
                      and any(item["excerpt"] in text for text in allowed_pages)}
        if len(candidates) != 1:
            raise UnmatchedRequest("Live question requires unambiguous registered synthetic evidence")
        source_id = candidates.pop()
        if not isinstance(source_id, str) or str(UUID(source_id)) != source_id or source_id in bindings.values():
            raise UnmatchedRequest("Live evidence has an invalid identifier")
        label = f"fixture-{number}"
        bindings[label] = source_id
        facts.append({"id": label, "subject": subject, "object": value, "excerpt": excerpt,
                      "predicate": role["terms"][predicate]["label"]})
    return {"question": question, "facts": facts}, bindings


def clean_response(response, bindings, collection="facts"):
    content = response["choices"][0]["message"]["content"].strip()
    if content.startswith("``") and content.endswith("``"):
        content = content.split("\n", 1)[-1][:-3].strip()
    result = json.loads(content)
    if bindings is None:
        if not isinstance(result.get(collection), list):
            raise ValueError("unstructured extraction")
    else:
        if not isinstance(result.get("answer"), str) or not isinstance(result.get("citations"), list):
            raise ValueError("unstructured answer")
        result = {"answer": result["answer"], "citations": [bindings[ident] for ident in result["citations"]]}
    return json.dumps(result, ensure_ascii=False)


@app.post("/v1/chat/completions")
def complete(body: dict):
    model, base_url, key = vendor_config()
    if body.get("model") != model:
        raise UnmatchedRequest("Live model is not registered")
    try:
        system, text = chat_request(body)
        request = json.loads(text)
        if system in (EXTRACT_PROMPT, TBOX_PROMPT):
            approved, bindings = whitelist_extraction(request)
        elif system in (ANSWER_PROMPT, GRAPH_ANSWER):
            approved, bindings = whitelist_question(system, request)
        else:
            raise UnmatchedRequest("Live system prompt is not registered")
    except UnmatchedRequest:
        raise
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        raise UnmatchedRequest("Invalid registered live request") from None
    prompt = system + "\n\n" + json.dumps(approved, ensure_ascii=False)
    try:
        response = httpx.post(base_url + "/chat/completions",
            headers={"Authorization": f"Bearer {key}"}, trust_env=False, follow_redirects=False, timeout=75,
            json={"model": model, "messages": [{"role": "user", "content": prompt}]})
        response.raise_for_status()
        result = response.json()
        output = clean_response(result, bindings, "candidates" if system == TBOX_PROMPT else "facts")
        usage = result.get("usage") or {}
        incoming = int(usage.get("prompt_tokens") or 0)
        outgoing = int(usage.get("completion_tokens") or 0)
    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError, AttributeError):
        raise HTTPException(502, "Scoped live model returned an unusable result") from None
    return {"id": "ontology-live", "object": "chat.completion", "created": 0, "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": output}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": incoming, "completion_tokens": outgoing, "total_tokens": incoming + outgoing}}
