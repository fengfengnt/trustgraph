import hashlib
import json
import os
import re
import time

import httpx
from websockets.exceptions import WebSocketException
from websockets.sync.client import connect

NS = "urn:yunhe:ontology:"
RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"
RDFS_LABEL = "http://www.w3.org/2000/01/rdf-schema#label"


class TrustGraphError(Exception):
    pass


class TrustGraph:
    def __init__(self, company):
        if not re.fullmatch(r"[a-z][a-z0-9-]{1,39}", company):
            raise TrustGraphError("无效的公司标识")
        prefix = "TRUSTGRAPH_" if company == "buyer" else "TRUSTGRAPH_" + company.replace("-", "_").upper() + "_"
        workspace_key = prefix + "WORKSPACE"
        try:
            self.url = os.environ["TRUSTGRAPH_URL"].rstrip("/")
            self.headers = {"Authorization": f"Bearer {os.environ[prefix + 'TOKEN']}"}
            self.workspace = os.environ[workspace_key]
            self.flow = os.environ[prefix + "FLOW"]
            self.collection = os.environ[prefix + "COLLECTION"]
        except KeyError as error:
            raise TrustGraphError("当前公司的 TrustGraph 配置不完整") from error
        if any(key != workspace_key and key.startswith("TRUSTGRAPH_") and key.endswith("_WORKSPACE")
               and value == self.workspace for key, value in os.environ.items()):
            raise TrustGraphError("每家公司必须使用独立的 TrustGraph 工作空间")

    def request(self, service, body):
        return self._post(f"/api/v1/flow/{self.flow}/service/{service}", body, service)

    def library(self, operation, *, missing_ok=False, **body):
        return self._post("/api/v1/librarian", {"operation": operation, **body}, operation,
                          timeout=10, missing_ok=missing_ok)

    def collection_names(self):
        result = self._post("/api/v1/collection-management", {"operation": "list-collections"},
                            "collection-management", timeout=10)
        return {item["collection"] for item in result.get("collections") or []}

    def flow_names(self):
        result = self._post("/api/v1/flow", {"operation": "list-flows"}, "list-flows", timeout=10)
        return set(result.get("flow-ids") or [])

    def embed(self, texts):
        vectors = self.request("embeddings", {"texts": texts}).get("vectors")
        if not isinstance(vectors, list) or len(vectors) != len(texts) or not all(vectors):
            raise TrustGraphError("TrustGraph 未返回有效向量")
        return vectors

    def open_import(self, resource):
        url = "ws" + self.url.removeprefix("http")
        path = f"/api/v1/flow/{self.flow}/import/{resource}?workspace={self.workspace}"
        return connect(url + path, additional_headers=self.headers, proxy=None, open_timeout=12, close_timeout=8)

    def import_rows(self, resource, payloads):
        try:
            with self.open_import(resource) as socket:
                for payload in payloads:
                    socket.send(json.dumps(payload, ensure_ascii=False))
        except (OSError, TimeoutError, WebSocketException) as error:
            raise TrustGraphError(f"TrustGraph {resource} 写入通道不可用") from error

    def _post(self, path, body, operation, *, timeout=90, missing_ok=False):
        try:
            response = httpx.post(
                f"{self.url}{path}",
                json={**body, "workspace": self.workspace},
                headers=self.headers, timeout=timeout, trust_env=False,
            )
            response.raise_for_status()
            result = response.json()
            error = result.get("error")
            if (missing_ok and isinstance(error, dict) and error.get("message") in {
                    f"Document not found: {body['document-id']}", "No such document row?"}):
                return None
            if error:
                raise ValueError("TrustGraph returned an application error")
            return result
        except (httpx.HTTPError, ValueError) as error:
            raise TrustGraphError(f"TrustGraph {operation} 调用失败") from error

    def complete_json(self, system, data):
        result = self.request("text-completion", {
            "system": system, "prompt": json.dumps(data, ensure_ascii=False),
        })
        text = result.get("response")
        if not isinstance(text, str):
            raise TrustGraphError("TrustGraph 模型未返回文本")
        text = text.strip()
        if text.startswith("```") and text.endswith("```"):
            text = text.split("\n", 1)[-1][:-3].strip()
        try:
            value = json.loads(text)
        except ValueError as error:
            raise TrustGraphError("TrustGraph 模型未返回有效 JSON") from error
        if not isinstance(value, dict):
            raise TrustGraphError("TrustGraph 模型返回格式不符")
        return value

    def publish(self, facts):
        triples = []
        for fact in facts:
            identifier = fact_uri(fact["id"])
            subject = entity_uri(fact["subject"])
            value = ref(entity_uri(fact["object"])) if fact["predicate_kind"] == "relation" else literal(fact["object"])
            triples.extend([
                triple(subject, RDF_TYPE, ref(fact["subject_type"])),
                triple(subject, RDFS_LABEL, literal(fact["subject"])),
                triple(subject, fact["predicate_iri"], value),
                triple(identifier, NS + "subject", literal(fact["subject"])),
                triple(identifier, NS + "predicate", literal(fact["predicate"])),
                triple(identifier, NS + "value", literal(fact["object"])),
                triple(identifier, NS + "excerpt", literal(fact["excerpt"])),
                triple(identifier, NS + "document", ref("urn:uuid:" + str(fact["documentId"]))),
                triple(identifier, NS + "filename", literal(fact["file"])),
                triple(identifier, NS + "page", literal(str(fact["page"]))),
            ])
            if fact["predicate_kind"] == "relation":
                triples.append(triple(value["i"], RDFS_LABEL, literal(fact["object"])))
        expected = {str(fact["id"]) for fact in facts}
        self.import_rows("triples", ({
            "metadata": {"id": NS + "approved", "collection": self.collection},
            "triples": triples[offset:offset + 100],
        } for offset in range(0, len(triples), 100)))
        for _ in range(12):
            if expected.issubset(self.read_facts(expected)):
                return
            time.sleep(0.8)
        raise TrustGraphError("TrustGraph 尚未确认发布内容，可重试")

    def read_facts(self, ids):
        if not ids:
            return {}
        values = " ".join(f"<{fact_uri(identifier)}>" for identifier in sorted(ids))
        query = f"""SELECT ?fact ?subject ?predicate ?object ?excerpt WHERE {{
            VALUES ?fact {{ {values} }}
            ?fact <{NS}subject> ?subject ;
                  <{NS}predicate> ?predicate ;
                  <{NS}value> ?object ;
                  <{NS}excerpt> ?excerpt .
        }}"""
        result = self.request("sparql", {"query": query, "collection": self.collection, "limit": len(ids)})
        facts = {}
        for row in result.get("bindings", []):
            identifier, subject, predicate, obj, excerpt = row["values"]
            key = identifier["i"].removeprefix(NS + "fact:")
            if key in ids:
                facts[key] = {"subject": subject["v"], "predicate": predicate["v"], "object": obj["v"], "excerpt": excerpt["v"]}
        return facts


def ref(value):
    return {"t": "i", "i": value}


def literal(value):
    return {"t": "l", "v": value}


def fact_uri(identifier):
    return NS + "fact:" + str(identifier)


def entity_uri(text):
    return NS + "entity:" + hashlib.sha256(text.encode()).hexdigest()


def triple(subject, predicate, value):
    return {"s": ref(subject), "p": ref(predicate), "o": value}
