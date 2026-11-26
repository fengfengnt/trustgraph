import unittest

from fastapi import HTTPException

from main import extract_candidates, read_pages


class Model:
    def __init__(self, facts):
        self.facts = facts

    def complete_json(self, _prompt, _data):
        return {"facts": self.facts}


class EvidenceTest(unittest.TestCase):
    terms = [
        {"kind": "class", "iri": "urn:test:contract"},
        {"kind": "attribute", "iri": "urn:test:quantity", "label": "采购数量"},
    ]
    fact = {
        "subject": "ORBIT-7431", "subject_type": "urn:test:contract",
        "predicate_iri": "urn:test:quantity", "object": "37 laptops",
        "page": 1, "excerpt": "ORBIT-7431 requires 37 laptops.",
    }

    def test_keeps_verified_evidence_and_deduplicates(self):
        candidates = extract_candidates(Model([self.fact, self.fact]), self.terms, [self.fact["excerpt"]])
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0][-2:], (1, self.fact["excerpt"]))

    def test_rejects_off_schema_or_unverifiable_facts(self):
        for patch in (
            {"object": "72 laptops"}, {"excerpt": "Fabricated sentence"},
            {"page": 2}, {"predicate_iri": "urn:test:unknown"},
        ):
            with self.subTest(patch=patch), self.assertRaises(HTTPException) as result:
                extract_candidates(Model([{**self.fact, **patch}]), self.terms, [self.fact["excerpt"]])
            self.assertEqual(result.exception.status_code, 422)

    def test_rejects_non_pdf_bytes(self):
        with self.assertRaises(HTTPException) as result:
            read_pages(b"not a PDF")
        self.assertEqual(result.exception.status_code, 422)

    def test_structured_schema_constrains_subject_and_relation_target(self):
        terms = [
            {"kind": "class", "iri": "urn:test:contract"},
            {"kind": "class", "iri": "urn:test:supplier", "aliases": ["供货商"]},
            {"kind": "relation", "iri": "urn:test:provided-by", "label": "由其供货",
             "sourceClassIri": "urn:test:contract", "targetClassIri": "urn:test:supplier"},
        ]
        pages = ["ORBIT-7431 supplied by ACME."]
        fact = {**self.fact, "predicate_iri": "urn:test:provided-by", "object": "ACME",
                "object_type": "urn:test:supplier", "excerpt": pages[0]}
        bad_subject = {**fact, "subject_type": "urn:test:supplier"}
        wrong_target = {**fact, "object_type": "urn:test:contract"}
        self.assertEqual(len(extract_candidates(Model([fact, bad_subject, wrong_target]), terms, pages)), 1)
        with self.assertRaises(HTTPException):
            extract_candidates(Model([bad_subject, wrong_target]), terms, pages)
