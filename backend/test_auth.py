import unittest
from uuid import uuid4

from fastapi.testclient import TestClient

from auth import current_user
from main import app


class TenantAccessTests(unittest.TestCase):
    def test_company_routes_require_login(self):
        ident = str(uuid4())
        prefix = "/api/companies/buyer"
        client = TestClient(app)
        for method, path, kwargs in (
            ("GET", "/api/companies", {}),
            ("GET", prefix, {}),
            ("PUT", f"{prefix}/terms/{ident}", {"json": {"kind": "class", "label": "Test", "iri": f"urn:{ident}"}}),
            ("POST", f"{prefix}/documents", {"files": {"file": ("test.pdf", b"%PDF-")}}),
            ("GET", f"{prefix}/documents/{ident}", {}),
            ("POST", f"{prefix}/approvals", {"json": {"ids": [ident]}}),
            ("POST", f"{prefix}/questions", {"json": {"question": "Test?"}}),
        ):
            with self.subTest(method=method, path=path):
                response = client.request(method, path, **kwargs)
                self.assertEqual(response.status_code, 401)

    def test_company_administrators_cannot_use_the_other_company(self):
        client = TestClient(app)
        for own, other in (("buyer", "supplier"), ("supplier", "buyer")):
            with self.subTest(company=own):
                app.dependency_overrides[current_user] = lambda: {"companyId": own, "role": "company_admin"}
                try:
                    response = client.post(f"/api/companies/{other}/questions", json={"question": "Test?"})
                    self.assertEqual(response.status_code, 403)
                finally:
                    del app.dependency_overrides[current_user]
