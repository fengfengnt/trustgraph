import unittest
from io import BytesIO
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
from pypdf import PdfWriter

from auth import current_user
from main import app


class DocumentJobRoutes(unittest.TestCase):
    def test_job_routes_require_company_access(self):
        client = TestClient(app)
        root = "/api/companies/supplier/document-jobs"
        job = root + "/" + str(uuid4())
        requests = [
            ("POST", root, {"files": {"file": ("demo.pdf", b"%PDF-")}}),
            ("GET", root, {}),
            ("GET", job, {}),
            ("GET", job + "/source", {}),
            ("POST", job + "/retry", {}),
        ]
        try:
            for method, path, args in requests:
                self.assertEqual(client.request(method, path, **args).status_code, 401)
            app.dependency_overrides[current_user] = lambda: {"role": "company_admin", "companyId": "buyer"}
            for method, path, args in requests:
                self.assertEqual(client.request(method, path, **args).status_code, 403)
        finally:
            app.dependency_overrides.pop(current_user, None)

    @patch("document_jobs.database")
    def test_preview_preserves_bytes_and_checks_task_source(self, db):
        target = uuid4()
        path = f"/api/companies/buyer/document-jobs/{target}/source"
        reader = db.return_value.__enter__.return_value
        out = BytesIO()
        writer = PdfWriter()
        writer.add_blank_page(612, 792)
        writer.write(out)
        raw = out.getvalue()
        app.dependency_overrides[current_user] = lambda: {"role":"company_admin","companyId":"buyer"}
        try:
            client = TestClient(app)
            reader.execute.return_value.fetchone.return_value = {"filename":"合同.pdf", "content":raw}
            response = client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.content, raw)
            self.assertIn("no-store", response.headers["cache-control"])
            self.assertIn("%E5%90%88", response.headers["content-disposition"])
            self.assertEqual(reader.execute.call_args.args[1], ("buyer", target))
            reader.execute.return_value.fetchone.return_value = {"filename":"broken.pdf", "content":b"%PDF-1.4\nbroken"}
            response = client.get(path)
            self.assertEqual(response.status_code, 422)
            self.assertEqual(response.json()["detail"]["code"], "pdf_unreadable")
            reader.execute.return_value.fetchone.return_value = None
            self.assertEqual(client.get(path).status_code, 404)
        finally:
            app.dependency_overrides.pop(current_user, None)

    def test_result_preserves_physical_page_numbers(self):
        from document_jobs import ParsedDocument

        page = {"page": 2, "id": "urn:page:2", "text": "56 pairs",
                "chunks": [{"id": "urn:chunk:2", "text": "56 pairs"}],
                "tables": [[["Quantity", "Unit"], ["56", "pairs"]]]}
        parsed = ParsedDocument.model_validate({"status": "succeeded", "page_count": 2, "pages": [page]})
        self.assertEqual(parsed.evidence_pages(), ["", "56 pairs"])

    def test_invalid_success_manifest_is_rejected(self):
        from document_jobs import ParsedDocument
        from pydantic import ValidationError

        with self.assertRaises(ValidationError):
            ParsedDocument.model_validate({"status": "succeeded", "page_count": 1, "pages": []})
