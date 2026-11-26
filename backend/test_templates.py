import unittest
from uuid import uuid4

from fastapi.testclient import TestClient

from auth import current_user
from main import app


class TemplateTests(unittest.TestCase):
    def test_template_routes_are_platform_only(self):
        base = "/api/templates/buyer"
        requests = [
            ("GET", base, {}),
            ("POST", base + "/extract", {}),
            ("PATCH", base + "/candidates/" + str(uuid4()), {"json": {"decision": "approved"}}),
            ("POST", base + "/publish", {}),
            ("POST", base + "/onboard", {"json": {"id": "new-buyer", "name": "验收", "version": 1}}),
        ]
        client = TestClient(app)
        for method, path, kwargs in requests:
            with self.subTest(path=path):
                self.assertEqual(client.request(method, path, **kwargs).status_code, 401)
        app.dependency_overrides[current_user] = lambda: {"role": "company_admin", "companyId": "buyer"}
        try:
            for method, path, kwargs in requests:
                with self.subTest(path=path):
                    self.assertEqual(client.request(method, path, **kwargs).status_code, 403)
        finally:
            del app.dependency_overrides[current_user]

    def test_only_independent_companies_support_a_candidate(self):
        from templates import common_candidates

        def term(company, kind, label, definition):
            return dict(company_id=company, kind=kind, label=label, definition=definition)

        def fact(company, **extra):
            return dict({"company_id": company, "subject_type": "标准", "predicate_kind": "attribute",
                         "predicate": "编码", "subject": "通用 标准", "object": "SPEC 01", "doc_hash": company}, **extra)

        terms = [
            term("a", "class", "标准", "定义 A"), term("b", "class", " 标准 ", "定义 B"),
            term("a", "attribute", "编码", "代码"), term("b", "attribute", "编码", "代码"),
            term("a", "relation", "独有关系", ""), term("a", "relation", "独有关系", ""),
        ]
        a = fact("a", filename="private.pdf", excerpt="private text")
        self.assertEqual([row["kind"] for row in common_candidates("buyer", terms, [a, a])], ["tbox", "tbox"])
        self.assertEqual(len(common_candidates("buyer", terms, [a, fact("b", doc_hash="a")])), 2)
        result = common_candidates("buyer", terms, [a, fact("b")])
        self.assertEqual(len(result), 3)
        self.assertTrue(all(row["company_count"] == 2 for row in result))
        self.assertTrue(all("private" not in str(row) for row in result))
        self.assertEqual(next(row for row in result if row["data"].get("label") == "标准")["data"]["definition"], "")
        self.assertEqual(result, common_candidates("buyer", list(reversed(terms)), [fact("b"), a]))
        rejected = {result[-1]["id"]}
        self.assertEqual(common_candidates("buyer", terms, [a, fact("b")], rejected=rejected), result[:-1])
        inherited = [dict(row, inherited=row["company_id"] == "b") for row in terms]
        self.assertEqual(common_candidates("buyer", inherited, []), [])
        self.assertEqual(
            common_candidates("buyer", inherited, [a, fact("b")], approved_terms=[row["data"] for row in result[:-1]]),
            result[-1:],
        )
