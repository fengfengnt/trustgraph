"""Local-only OpenAI and Ollama adapters for the versioned ontology test data."""

from collections import deque
from hashlib import sha256
import json
from math import sqrt
import re
from threading import Lock
from unicodedata import normalize

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from fixtures import MANIFEST, extraction_fact
from graph_queries import ANSWER as GRAPH_ANSWER
from main import ANSWER_PROMPT, EXTRACT_PROMPT
from tbox_extraction import PROMPT as TBOX_PROMPT


MODEL = "ontology-fixed"
DIMENSION = 384
app = FastAPI()
_retry_nonces = deque(maxlen=128)
_retry_lock = Lock()


class UnmatchedRequest(ValueError):
    pass


@app.exception_handler(UnmatchedRequest)
async def unmatched(_request, error):
    return JSONResponse(status_code=400, content={
        "error": {"message": str(error), "type": "invalid_request_error"},
    })


@app.get("/healthz")
def health():
    return {"model": MODEL, "fixtureVersion": MANIFEST["version"], "dimension": DIMENSION}


@app.get("/v1/models")
def models():
    return {"object": "list", "data": [
        {"id": MODEL, "object": "model", "created": 0, "owned_by": "ontology-tests"},
    ]}


def check_model(body):
    if body.get("model") != MODEL:
        raise UnmatchedRequest("Unknown fixed model")


def physical_pages(raw_pages):
    if (not isinstance(raw_pages, list) or not 1 <= len(raw_pages) <= 8
            or any(type(page["page"]) is not int or page["page"] != number
                   or not isinstance(page["text"], str) for number, page in enumerate(raw_pages, 1))):
        raise UnmatchedRequest("Invalid physical page list")
    return {page["page"]: " ".join(page["text"].split()) for page in raw_pages}


def registered_document(payload):
    pages = physical_pages(payload["pages"])
    cases = [case for case in MANIFEST["cases"].values()
             if re.search(r"(?<!\S)" + re.escape(case["marker"]) + r"(?!\S)", pages[1])]
    if len(cases) != 1:
        raise UnmatchedRequest("PDF does not match a single versioned fixture")
    role = MANIFEST["roles"][cases[0]["role"]]
    expected = [extraction_fact(role, fact) for fact in role["facts"]]
    if any(fact["excerpt"] not in pages.get(fact["page"], "") for fact in expected):
        raise UnmatchedRequest("Fixed PDF evidence does not match the expected physical pages")
    return pages, role, expected


def extract_tbox(payload):
    _, role, facts = registered_document(payload)
    present = {(term["kind"], term["iri"]) for term in payload["tbox"]}
    class_key = role["facts"][0]["subject_type"]
    class_label = role["terms"][class_key]["label"] + "记录"
    class_iri = role["namespace"] + class_key
    def quote(fact):
        return [{"page": fact["page"], "excerpt": fact["excerpt"]}]
    candidates = [{
        "kind": "class", "label": class_label, "definition": "记录合同的采购或供货约定。",
        "similarIris": [class_iri] if ("class", class_iri) in present else [], "evidence": quote(facts[0]),
    }]
    for fact, definition in zip(facts, role["facts"], strict=True):
        candidates.append({
            "kind": "attribute", "label": role["terms"][definition["predicate"]]["label"],
            "definition": "合同记载的" + role["terms"][definition["predicate"]]["label"] + "。",
            "ownerClass": class_label, "valueType": "text", "evidence": quote(fact),
        })
    return {"candidates": candidates}


def extract(payload):
    pages, _, expected = registered_document(payload)
    revision = re.search(r"(?<!\S)Ontology revision input (ontology-reg-[a-f0-9]{32})(?!\S)", pages[1])
    if revision:
        iri = f"urn:yunhe:{revision[1]}:RevisionCheck"
        original = {"iri": iri, "kind": "class", "label": "修订验收词条",
                    "definition": "ontology revision original"}
        if [term for term in payload["tbox"] if term["iri"] == iri] != [original]:
            raise UnmatchedRequest("TBox revision fixture requires the queued definition")
    terms = {(term["kind"], term["iri"]) for term in payload["tbox"]}
    facts = [fact for fact in expected
             if ("class", fact["subject_type"]) in terms and ("attribute", fact["predicate_iri"]) in terms]
    retry = re.findall(r"(?<!\S)Ontology task7 auto retry ([a-f0-9]{32})(?!\S)", pages[1])
    if retry:
        if len(retry) != 1 or facts != expected:
            raise UnmatchedRequest("Task 7 retry fixture requires one nonce and all synthetic facts")
        nonce = retry[0]
        with _retry_lock:
            if nonce not in _retry_nonces:
                _retry_nonces.append(nonce)
                raise UnmatchedRequest("Task 7 injected a single extraction failure")
    return {"facts": facts}


def answer(system, payload):
    mode = "graph" if system == GRAPH_ANSWER else "formal"
    question = payload["question"]
    invalid_citation = mode == "formal" and re.fullmatch(
        r"([^\n]+)\nOntology task7 auto invalid citation [a-f0-9]{32}", question
    )
    if invalid_citation:
        question = invalid_citation[1]
    role = next((data for data in MANIFEST["roles"].values() if question == data[f"{mode}_question"]), None)
    if role is None:
        raise UnmatchedRequest("Question is not registered for this fixed prompt")
    if mode == "graph":
        required = [(edge["source"]["key"], edge["target"]["key"], edge["excerpt"]) for edge in role["edges"]]
    else:
        required = [(fact["subject"], fact["object"], fact["excerpt"]) for fact in role["facts"] if fact.get("publish")]
    citations = []
    for subject, value, excerpt in required:
        matches = {fact["id"] for fact in payload["facts"] if (fact["subject"], fact["object"], fact["excerpt"]) ==
                   (subject, value, excerpt) and isinstance(fact["id"], str) and fact["id"]}
        if invalid_citation:
            if not matches:
                raise UnmatchedRequest("Task 7 invalid citation fixture requires real synthetic evidence")
            continue
        if len(matches) != 1:
            return {"answer": "当前已发布证据不足以回答这个问题。", "citations": []}
        citations.append(matches.pop())
    if invalid_citation:
        return {"answer": "无效引用测试", "citations": ["00000000-0000-0000-0000-000000000000"]}
    return {"answer": role[f"{mode}_answer"], "citations": citations}


@app.post("/v1/chat/completions")
def complete(body: dict):
    check_model(body)
    try:
        system, prompt = chat_request(body)
        payload = json.loads(prompt)
        if system == EXTRACT_PROMPT:
            result = extract(payload)
        elif system == TBOX_PROMPT:
            result = extract_tbox(payload)
        elif system in (ANSWER_PROMPT, GRAPH_ANSWER):
            result = answer(system, payload)
        else:
            raise UnmatchedRequest("Fixed system prompt is not registered")
    except UnmatchedRequest:
        raise
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise UnmatchedRequest("Invalid fixed chat request") from error
    encoded = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
    input_tokens = len(system.split()) + len(prompt.split())
    output_tokens = len(encoded.split())
    return {
        "id": "chatcmpl-" + sha256((system + prompt).encode()).hexdigest()[:24],
        "object": "chat.completion", "created": 0, "model": MODEL,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": encoded}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": input_tokens, "completion_tokens": output_tokens,
                  "total_tokens": input_tokens + output_tokens},
    }


def chat_request(body):
    messages = body["messages"]
    if len(messages) != 1 or messages[0]["role"] != "user" or body.get("stream", False):
        raise UnmatchedRequest("Expected one non-streaming user message")
    content = messages[0]["content"]
    if len(content) != 1 or content[0]["type"] != "text":
        raise UnmatchedRequest("Expected one text content part")
    return content[0]["text"].split("\n\n", 1)


@app.post("/api/show")
def show(body: dict):
    check_model(body)
    return {"details": {"family": "ontology-fixed"}, "model_info": {"ontology-fixed.embedding_length": DIMENSION}}


def embedding(text):
    words = re.findall(r"[^\W_]+(?:[-./][^\W_]+)*", normalize("NFKC", text).casefold())
    words += [character for character in text if "\u4e00" <= character <= "\u9fff"]
    vector = [0.0] * DIMENSION
    for word in words or [""]:
        index = int.from_bytes(sha256(word.encode()).digest()[:4], "big") % DIMENSION
        vector[index] += 1
    length = sqrt(sum(value * value for value in vector))
    return [value / length for value in vector]


@app.post("/api/embed")
def embed(body: dict):
    check_model(body)
    texts = body.get("input")
    if not isinstance(texts, list) or not texts or not all(isinstance(text, str) for text in texts):
        raise UnmatchedRequest("Expected an array of texts")
    return {"model": MODEL, "embeddings": [embedding(text) for text in texts]}
