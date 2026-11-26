import argparse
import base64
import json
import os
import re
import unicodedata
from datetime import datetime
from uuid import UUID

from fastapi import HTTPException
from psycopg.types.json import Jsonb

from auth import database

FACT_SELECT = """
SELECT f.id, f.document_id AS "documentId", f.subject, f.subject_type, f.predicate,
       f.predicate_iri, f.predicate_kind, f.object, d.filename AS file,
       f.page, f.excerpt, f.status, f.publication_status AS "publicationStatus",
       d.tbox_revision AS "tboxRevision"
"""
FACT_FROM = """
FROM abox_facts f JOIN source_documents d
    ON f.company_id=d.company_id AND f.document_id=d.id
"""
SOURCE_FIELDS = ("id", "documentId", "file", "page", "excerpt")
KINDS = {"contract", "order"}
ROOT = "https://kb.yunhezhiyuan.example"
DEFAULT_CLASSES = {
    f"{ROOT}/buyer/ProcurementContract": "contract",
    "urn:yunhe:template:buyer:term:5505242c-39cf-538b-b1fa-a5a581c5694d": "contract",
    f"{ROOT}/supplier/PurchaseOrder": "order",
}
DEFAULT_PROPERTIES = {f"{ROOT}/supplier/orderNumber": "order", f"{ROOT}/buyer/contractNumber": "contract"}
IDENTIFIER = r"[A-Z0-9][A-Z0-9._/-]{0,95}"
TAGGED = re.compile(
    rf"(?P<kind>采购合同|合同|采购订单|订单|contract|(?:purchase\s+)?order)"
    rf"\s*(?:编号|号码|号|number|no\.?|#)?\s*[:：]?\s*(?P<value>{IDENTIFIER})",
    re.I,
)
STOP = {"what", "where", "which", "when", "was", "the", "and", "for", "from", "with", "about", "how", "many",
        "does", "tell", "show", "under", "记录", "请问", "多少", "是什么"}


def normalize_identifier(value):
    normalized = unicodedata.normalize("NFKC", value).strip().upper()
    return normalized if re.fullmatch(IDENTIFIER, normalized) else None


def infer_identifier(question):
    options = set()
    for match in TAGGED.finditer(unicodedata.normalize("NFKC", question)):
        value = normalize_identifier(match["value"].rstrip("."))
        if value and any(char.isdigit() for char in value):
            tag = match["kind"].lower()
            options.add(("contract" if ("合同" in tag or tag == "contract") else "order", value))
    return options.pop() if len(options) == 1 else None


def explicit_identifier(kind, value):
    if kind is None and value is None:
        return None
    normalized = normalize_identifier(value or "")
    if kind not in KINDS or not normalized:
        raise HTTPException(422, "请同时填写正确的合同或订单类型及编号")
    return kind, normalized


def requested_mapping(company):
    configured = json.loads(os.getenv("FACT_IDENTIFIER_MAPPINGS", "{}")).get(company, {})
    version = str(configured.get("version", "1"))
    classes, properties = configured.get("classes", {}), configured.get("properties", {})
    if version == "1" and (classes or properties):
        raise ValueError("自定义编号映射需要独立版本")
    return version, DEFAULT_CLASSES | classes, DEFAULT_PROPERTIES | properties


def lock_mapping(connection, company):
    connection.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                       ("yunhe:fact-identifier:" + company,))


def active_mapping(connection, company):
    profile = connection.execute("""
        SELECT version,classes,properties FROM fact_identifier_profiles WHERE company_id=%s AND active
    """, (company,)).fetchone()
    return ((profile["version"],profile["classes"],profile["properties"]) if profile
            else ("1",DEFAULT_CLASSES,DEFAULT_PROPERTIES))


def index_facts(connection, company, rows, profile=None):
    if profile is None:
        lock_mapping(connection, company)
        profile = active_mapping(connection, company)
    version, classes, properties = profile
    values = []
    for row in rows:
        for raw, kind in ((row["subject"], classes.get(row["subject_type"])),
                          (row["object"], properties.get(row["predicate_iri"]))):
            value = normalize_identifier(raw)
            if kind in KINDS and value:
                values.append((company, row["id"], version, kind, value))
    if values:
        with connection.cursor() as cursor:
            cursor.executemany("""
                INSERT INTO fact_identifiers(company_id,fact_id,mapping_version,kind,value_normalized)
                VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING
            """, values)


def backfill(company):
    wanted = requested_mapping(company)
    with database() as connection:
        lock_mapping(connection, company)
        connection.execute("""
            INSERT INTO fact_identifier_profiles(company_id,version,classes,properties) VALUES (%s,%s,%s,%s)
            ON CONFLICT(company_id,version) DO NOTHING
        """, (company,wanted[0],Jsonb(wanted[1]),Jsonb(wanted[2])))
        definition = connection.execute("""
            SELECT classes,properties FROM fact_identifier_profiles WHERE (company_id,version)=(%s,%s)
        """, (company,wanted[0])).fetchone()
        if (definition["classes"],definition["properties"]) != wanted[1:]:
            raise ValueError("编号映射内容改变时必须使用新版本")
    after = UUID(int=0)
    total = 0
    while True:
        with database() as connection:
            rows = connection.execute("""
                SELECT id,subject,subject_type,predicate_iri,object FROM abox_facts
                WHERE company_id=%s AND status='approved' AND publication_status='published' AND id>%s
                ORDER BY id LIMIT 500
            """, (company, after)).fetchall()
            if not rows:
                break
            current = active_mapping(connection, company)
            if current[0] == wanted[0] and current != wanted:
                raise ValueError("编号映射内容改变时必须使用新版本")
            index_facts(connection, company, rows, wanted)
        after = rows[-1]["id"]
        total += len(rows)
    with database() as connection:
        lock_mapping(connection, company)
        current = active_mapping(connection, company)
        if current[0] == wanted[0] and current != wanted:
            raise ValueError("编号映射内容改变时必须使用新版本")
        # Catch concurrent publishers under the lock before exposing the new mapping.
        if current[0] != wanted[0]:
            with connection.cursor(name="active_identifier_backfill") as cursor:
                cursor.execute("""
                    SELECT id,subject,subject_type,predicate_iri,object FROM abox_facts
                    WHERE company_id=%s AND status='approved' AND publication_status='published'
                """, (company,))
                while rows := cursor.fetchmany(500):
                    index_facts(connection, company, rows, wanted)
        connection.execute("UPDATE fact_identifier_profiles SET active=false WHERE company_id=%s AND active", (company,))
        connection.execute("UPDATE fact_identifier_profiles SET active=true WHERE (company_id,version)=(%s,%s)", (company,wanted[0]))
    return total


def keyword_patterns(text):
    tokens = re.findall(r"[\u3400-\u9fff]+|[\w][\w./-]*", unicodedata.normalize("NFKC", text).lower())
    items = list(dict.fromkeys(word for word in tokens if len(word) >= 2 and word not in STOP))[:8]
    return ["%" + item.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%" for item in items]


def encode_cursor(row):
    data = json.dumps([row["rank"], row["matched_at"].isoformat(), str(row["id"])], separators=(",", ":"))
    return base64.urlsafe_b64encode(data.encode()).decode().rstrip("=")


def decode_cursor(cursor):
    try:
        score, timestamp, ident = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        date = datetime.fromisoformat(timestamp)
        if date.tzinfo is None or type(score) is not int or not 0 <= score <= 8:
            raise ValueError
        return score, date, UUID(ident)
    except (ValueError, TypeError, UnicodeError) as error:
        raise HTTPException(422, "无效的搜索分页位置") from error


def retrieve(company, identifier, q="", *, cursor=None, limit=25):
    patterns = keyword_patterns(q)
    # Exact identifiers narrow the entire historical scope before ranking or limiting.
    score = """(SELECT count(*) FROM unnest(%s::text[]) AS p(pattern)
          WHERE lower(concat_ws(' ',f.subject,f.predicate,f.object,f.excerpt,d.filename)) LIKE p.pattern)"""
    sql = f"""
        WITH matches AS (
            {FACT_SELECT}, {score} AS rank, coalesce(f.published_at,d.created_at) AS matched_at
            {FACT_FROM}
            WHERE f.company_id=%s AND f.status='approved' AND f.publication_status='published'
    """
    args = [patterns, company]
    if identifier:
        sql += """
              AND EXISTS (
                SELECT 1 FROM fact_identifiers i JOIN abox_facts a
                    ON (a.company_id,a.id)=(i.company_id,i.fact_id)
                WHERE i.company_id=f.company_id AND i.kind=%s AND i.value_normalized=%s
                  AND i.mapping_version=COALESCE((SELECT version FROM fact_identifier_profiles WHERE company_id=f.company_id AND active),'1')
                  AND a.status='approved' AND a.publication_status='published'
                  AND (a.document_id,a.subject_type,a.subject)=(f.document_id,f.subject_type,f.subject)
              )
        """
        args.extend(identifier)
    sql += ") SELECT * FROM matches WHERE true"
    if q.strip() and not identifier:
        sql += " AND rank>0"
    if cursor:
        rank, at, ident = decode_cursor(cursor)
        sql += " AND (rank,matched_at,id)<(%s,%s,%s)"
        args.extend((rank, at, ident))
    sql += " ORDER BY rank DESC,matched_at DESC,id DESC LIMIT %s"
    args.append(limit)
    with database() as connection:
        return connection.execute(sql, args).fetchall()


def verified_facts(api, rows):
    facts = api.read_facts({str(row["id"]) for row in rows})
    return {
        str(row["id"]): row for row in rows
        if facts.get(str(row["id"])) == {key: row[key] for key in ("subject", "predicate", "object", "excerpt")}
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="为已发布事实回填业务编号")
    parser.add_argument("--company", required=True)
    args = parser.parse_args()
    print(f"{args.company}: {backfill(args.company)} published facts scanned")
