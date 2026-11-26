import unittest


class EntityIdentityTests(unittest.TestCase):
    def test_scope_and_type_are_identity_dimensions(self):
        from graph_index import entity_id

        root = entity_id("buyer", "supplier", "ACME-001")
        self.assertEqual(root, entity_id("buyer", "supplier", "ACME-001"))
        self.assertNotEqual(root, entity_id("supplier", "supplier", "ACME-001"))
        self.assertNotEqual(root, entity_id("buyer", "order", "ACME-001"))

    def test_qdrant_may_return_the_indexed_iri_as_a_literal(self):
        from graph_index import match_entity

        value = "urn:yunhe:graph-entity:example"
        self.assertEqual(match_entity({"entity":{"t":"l","v":value}}), value)
        self.assertEqual(match_entity({"entity":{"t":"i","i":value}}), value)
        self.assertIsNone(match_entity({"entity":{"t":"unknown","v":value}}))
