import unittest

from fastapi import HTTPException
from fastapi.testclient import TestClient

from main import app


class TBoxImportTests(unittest.TestCase):
    def test_turtle_maps_named_terms_and_reports_imports(self):
        from tbox_imports import parse_terms

        terms, warnings = parse_terms("terms.ttl", b"""
            @prefix owl: <http://www.w3.org/2002/07/owl#> .
            @prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
            <urn:test:order> a owl:Class; rdfs:label "Order"@en .
            <urn:test:owner> a owl:ObjectProperty .
            <urn:test:source> owl:imports <https://invalid.example/remote.ttl> .
        """)
        self.assertEqual([(term["iri"], term["kind"]) for term in terms],
                         [("urn:test:order","class"),("urn:test:owner","relation")])
        self.assertTrue(any("imports" in warning for warning in warnings))

    def test_xml_disallows_external_entities_and_maps_data_properties(self):
        from tbox_imports import parse_terms

        with self.assertRaises(HTTPException) as error:
            parse_terms("bad.owl", b'<!DOCTYPE rdf:RDF [<!ENTITY leak SYSTEM "file:///ignored">]><rdf:RDF/>')
        self.assertEqual(error.exception.status_code, 422)
        terms, _ = parse_terms("valid.owl", b"""<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
                   xmlns:owl="http://www.w3.org/2002/07/owl#">
                   <owl:DatatypeProperty rdf:about="urn:test:number"/></rdf:RDF>""")
        self.assertEqual(terms[0]["kind"], "attribute")

    def test_preview_requires_login(self):
        response = TestClient(app).post("/api/companies/buyer/tbox-imports", files={"file": ("test.ttl", b"")})
        self.assertEqual(response.status_code, 401)
