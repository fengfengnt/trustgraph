MAX_TERM_LABEL = 80
MAX_TERM_DEFINITION = 1000


def read_terms(connection, company):
    return connection.execute("""
        SELECT t.id::text,t.kind,t.label,t.iri,t.definition,t.aliases,t.value_type AS "valueType",
               t.source_class_id::text AS "sourceClassId",t.target_class_id::text AS "targetClassId",
               t.owner_class_id::text AS "ownerClassId",s.iri AS "sourceClassIri",
               g.iri AS "targetClassIri",o.iri AS "ownerClassIri"
        FROM tbox_terms t
        LEFT JOIN tbox_terms s ON (s.company_id,s.id)=(t.company_id,t.source_class_id)
        LEFT JOIN tbox_terms g ON (g.company_id,g.id)=(t.company_id,t.target_class_id)
        LEFT JOIN tbox_terms o ON (o.company_id,o.id)=(t.company_id,t.owner_class_id)
        WHERE t.company_id=%s ORDER BY t.iri
    """, (company,)).fetchall()


def term_iri(term_id):
    return f"urn:yunhe:term:{term_id}"


def read_abox_terms(connection, company):
    fields = ("kind", "label", "iri", "definition", "aliases", "sourceClassIri",
              "targetClassIri", "ownerClassIri", "valueType")
    return [{key: term[key] for key in fields if term[key] is not None and (key != "aliases" or term[key])}
            for term in read_terms(connection, company)]


def write_term(connection, company, term_id, kind, label, iri, definition, fields):
    connection.execute("""
        INSERT INTO tbox_terms(company_id,id,kind,label,iri,definition,source_class_id,target_class_id,owner_class_id,value_type)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT (company_id,id) DO UPDATE SET label=excluded.label,definition=excluded.definition,
            source_class_id=excluded.source_class_id,target_class_id=excluded.target_class_id,
            owner_class_id=excluded.owner_class_id,value_type=excluded.value_type
    """, (company, term_id, kind, label, iri, definition, *fields))
    return advance_revision(connection, company)


def advance_revision(connection, company):
    return connection.execute(
        "UPDATE companies SET tbox_revision=tbox_revision+1 WHERE id=%s RETURNING tbox_revision", (company,)
    ).fetchone()
