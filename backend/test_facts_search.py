import unittest

from fastapi.testclient import TestClient

from main import app


class FormalSearchTests(unittest.TestCase):
    def test_identifier_keeps_separators_and_zeros(self):
        from facts_search import infer_identifier, normalize_identifier

        self.assertEqual(normalize_identifier(" ＰＯ-００4/01 "), "PO-004/01")
        self.assertEqual(infer_identifier("合同 HB-2801 采购多少"), ("contract", "HB-2801"))
        self.assertEqual(infer_identifier("Show contract HB-2801."), ("contract", "HB-2801"))
        self.assertEqual(infer_identifier("Purchase order PO-004/01"), ("order", "PO-004/01"))
        self.assertIsNone(infer_identifier("Compare batch PO-004/01"))
        self.assertIsNone(infer_identifier("比较合同 HB-2801 和合同 HB-3301"))

    def test_search_requires_company_session(self):
        response = TestClient(app).get("/api/companies/buyer/facts/search?identifierType=contract&identifier=HB-2801")
        self.assertEqual(response.status_code, 401)
