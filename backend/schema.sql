CREATE TABLE IF NOT EXISTS companies (
    id text PRIMARY KEY,
    name text NOT NULL,
    role text NOT NULL,
    tbox_revision integer NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS app_users (
    username text PRIMARY KEY,
    display_name text NOT NULL,
    role text NOT NULL CHECK (role IN ('platform_admin', 'company_admin')),
    company_id text REFERENCES companies(id),
    password_salt bytea NOT NULL,
    password_hash bytea NOT NULL,
    failed_attempts integer NOT NULL DEFAULT 0,
    failed_at timestamptz,
    CHECK ((role = 'platform_admin') = (company_id IS NULL))
);

CREATE TABLE IF NOT EXISTS app_sessions (
    token_hash bytea PRIMARY KEY,
    username text NOT NULL REFERENCES app_users(username) ON DELETE CASCADE,
    expires_at timestamptz NOT NULL
);

CREATE TABLE IF NOT EXISTS template_candidates (
    id uuid PRIMARY KEY,
    company_type text NOT NULL CHECK (company_type IN ('buyer', 'supplier')),
    kind text NOT NULL CHECK (kind IN ('tbox', 'abox')),
    data jsonb NOT NULL,
    company_count integer NOT NULL CHECK (company_count >= 2),
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'rejected')),
    decided_by text REFERENCES app_users(username),
    decided_at timestamptz
);

CREATE TABLE IF NOT EXISTS template_releases (
    id uuid PRIMARY KEY,
    company_type text NOT NULL CHECK (company_type IN ('buyer', 'supplier')),
    version integer NOT NULL CHECK (version > 0),
    snapshot jsonb NOT NULL,
    published_by text NOT NULL REFERENCES app_users(username),
    published_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (company_type, version)
);

ALTER TABLE companies ADD COLUMN IF NOT EXISTS template_release_id uuid REFERENCES template_releases(id);

CREATE TABLE IF NOT EXISTS tbox_terms (
    company_id text NOT NULL REFERENCES companies(id),
    id uuid NOT NULL,
    kind text NOT NULL CHECK (kind IN ('class', 'relation', 'attribute')),
    label text NOT NULL,
    iri text NOT NULL,
    definition text NOT NULL,
    PRIMARY KEY (company_id, id),
    UNIQUE (company_id, iri)
);

ALTER TABLE tbox_terms
    ADD COLUMN IF NOT EXISTS aliases text[] NOT NULL DEFAULT '{}',
    ADD COLUMN IF NOT EXISTS source_class_id uuid,
    ADD COLUMN IF NOT EXISTS target_class_id uuid,
    ADD COLUMN IF NOT EXISTS owner_class_id uuid,
    ADD COLUMN IF NOT EXISTS value_type text;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                   WHERE conrelid = 'tbox_terms'::regclass AND conname = 'tbox_terms_structure_check') THEN
        ALTER TABLE tbox_terms
            ADD CONSTRAINT tbox_terms_structure_check CHECK (
                (source_class_id IS NULL AND target_class_id IS NULL AND owner_class_id IS NULL AND value_type IS NULL)
                OR (kind = 'relation' AND source_class_id IS NOT NULL AND target_class_id IS NOT NULL
                    AND owner_class_id IS NULL AND value_type IS NULL)
                OR (kind = 'attribute' AND source_class_id IS NULL AND target_class_id IS NULL
                    AND owner_class_id IS NOT NULL AND value_type IS NOT NULL AND value_type IN ('text', 'date', 'decimal'))
            ),
            ADD CONSTRAINT tbox_terms_source_class_fk FOREIGN KEY (company_id, source_class_id) REFERENCES tbox_terms(company_id, id),
            ADD CONSTRAINT tbox_terms_target_class_fk FOREIGN KEY (company_id, target_class_id) REFERENCES tbox_terms(company_id, id),
            ADD CONSTRAINT tbox_terms_owner_class_fk FOREIGN KEY (company_id, owner_class_id) REFERENCES tbox_terms(company_id, id);
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS source_documents (
    company_id text NOT NULL REFERENCES companies(id),
    id uuid NOT NULL,
    filename text NOT NULL,
    sha256 text NOT NULL,
    content bytea NOT NULL,
    tbox_revision integer NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (company_id, id),
    UNIQUE (company_id, sha256, tbox_revision)
);

CREATE TABLE IF NOT EXISTS abox_facts (
    company_id text NOT NULL,
    id uuid NOT NULL,
    document_id uuid NOT NULL,
    subject text NOT NULL,
    subject_type text NOT NULL,
    predicate text NOT NULL,
    predicate_iri text NOT NULL,
    predicate_kind text NOT NULL CHECK (predicate_kind IN ('relation', 'attribute')),
    object text NOT NULL,
    page integer NOT NULL CHECK (page > 0),
    excerpt text NOT NULL,
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved')),
    publication_status text NOT NULL DEFAULT 'unpublished'
        CHECK (publication_status IN ('unpublished', 'published', 'failed')),
    approved_at timestamptz,
    published_at timestamptz,
    PRIMARY KEY (company_id, id),
    FOREIGN KEY (company_id, document_id) REFERENCES source_documents(company_id, id),
    CHECK (status = 'approved' OR publication_status = 'unpublished')
);

CREATE TABLE IF NOT EXISTS document_jobs (
    company_id text NOT NULL REFERENCES companies(id),
    id uuid NOT NULL,
    filename text NOT NULL,
    sha256 text NOT NULL,
    content bytea,
    tbox_revision integer NOT NULL,
    terms jsonb NOT NULL,
    status text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','running','succeeded','failed')),
    attempt integer NOT NULL DEFAULT 1 CHECK (attempt > 0),
    created_at timestamptz NOT NULL DEFAULT now(),
    started_at timestamptz,
    finished_at timestamptz,
    error text,
    result jsonb,
    document_id uuid,
    PRIMARY KEY (company_id,id),
    FOREIGN KEY (company_id,document_id) REFERENCES source_documents(company_id,id),
    CHECK ((status = 'succeeded') = (document_id IS NOT NULL AND result IS NOT NULL)),
    CHECK ((status = 'succeeded') = (content IS NULL))
);

CREATE INDEX IF NOT EXISTS document_jobs_queue ON document_jobs(created_at,id) WHERE status='queued';
CREATE INDEX IF NOT EXISTS document_jobs_company_date ON document_jobs(company_id,created_at DESC,id);
ALTER TABLE document_jobs ADD COLUMN IF NOT EXISTS extraction_started_at timestamptz;
ALTER TABLE document_jobs ADD COLUMN IF NOT EXISTS purpose text NOT NULL DEFAULT 'abox'
    CHECK (purpose IN ('abox','tbox'));
ALTER TABLE document_jobs DROP CONSTRAINT IF EXISTS document_jobs_company_id_sha256_tbox_revision_key;
CREATE UNIQUE INDEX IF NOT EXISTS document_jobs_company_purpose_revision
    ON document_jobs(company_id,sha256,tbox_revision,purpose);

CREATE TABLE IF NOT EXISTS tbox_document_batches (
    company_id text NOT NULL REFERENCES companies(id),
    id uuid NOT NULL,
    job_ids uuid[] NOT NULL DEFAULT '{}',
    selected_jobs uuid[] NOT NULL DEFAULT '{}',
    status text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','queued','running','succeeded','failed')),
    tbox_revision integer,
    terms jsonb,
    attempt integer NOT NULL DEFAULT 0,
    started_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    error text,
    PRIMARY KEY (company_id,id)
);

CREATE INDEX IF NOT EXISTS tbox_document_batches_queue ON tbox_document_batches(created_at,id) WHERE status='queued';

CREATE TABLE IF NOT EXISTS tbox_document_candidates (
    company_id text NOT NULL,
    batch_id uuid NOT NULL,
    id uuid NOT NULL,
    kind text NOT NULL CHECK (kind IN ('class','relation','attribute')),
    label text NOT NULL,
    definition text NOT NULL,
    structure jsonb NOT NULL,
    evidence jsonb NOT NULL,
    similar_iris text[] NOT NULL,
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','approved','merged','rejected')),
    version integer NOT NULL DEFAULT 1,
    merged_id uuid,
    merged_iri text,
    decided_by text REFERENCES app_users(username),
    decided_at timestamptz,
    PRIMARY KEY (company_id,batch_id,id),
    FOREIGN KEY (company_id,batch_id) REFERENCES tbox_document_batches(company_id,id)
);

CREATE TABLE IF NOT EXISTS document_chunks (
    company_id text NOT NULL,
    document_id uuid NOT NULL,
    page integer NOT NULL CHECK (page>0),
    position integer NOT NULL CHECK (position>0),
    id uuid NOT NULL,
    text text NOT NULL,
    indexed_generation integer,
    PRIMARY KEY (company_id,document_id,page,position),
    UNIQUE (company_id,id),
    FOREIGN KEY (company_id,document_id) REFERENCES source_documents(company_id,id)
);

CREATE TABLE IF NOT EXISTS document_search_state (
    company_id text NOT NULL,
    document_id uuid NOT NULL,
    status text NOT NULL CHECK (status IN ('private','indexing','searchable','index_failed')),
    generation integer NOT NULL DEFAULT 1,
    authorized_by text REFERENCES app_users(username),
    claimed_at timestamptz,
    updated_at timestamptz NOT NULL DEFAULT now(),
    error text,
    PRIMARY KEY (company_id,document_id),
    FOREIGN KEY (company_id,document_id) REFERENCES source_documents(company_id,id)
);

CREATE TABLE IF NOT EXISTS fact_identifiers (
    company_id text NOT NULL,
    fact_id uuid NOT NULL,
    mapping_version text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('contract','order')),
    value_normalized text NOT NULL,
    PRIMARY KEY (company_id,mapping_version,kind,value_normalized,fact_id),
    FOREIGN KEY (company_id,fact_id) REFERENCES abox_facts(company_id,id)
);
CREATE TABLE IF NOT EXISTS fact_identifier_profiles (
    company_id text NOT NULL REFERENCES companies(id),
    version text NOT NULL,
    classes jsonb NOT NULL,
    properties jsonb NOT NULL,
    active boolean NOT NULL DEFAULT false,
    PRIMARY KEY(company_id,version)
);
CREATE UNIQUE INDEX IF NOT EXISTS fact_identifier_active ON fact_identifier_profiles(company_id) WHERE active;
CREATE INDEX IF NOT EXISTS formal_facts_scope ON abox_facts(company_id,document_id,subject_type,subject)
    WHERE status='approved' AND publication_status='published';

CREATE TABLE IF NOT EXISTS tbox_imports (
    company_id text NOT NULL REFERENCES companies(id),
    id uuid NOT NULL,
    filename text NOT NULL,
    sha256 text NOT NULL,
    base_revision integer NOT NULL,
    status text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','applied')),
    changes jsonb NOT NULL,
    warnings jsonb NOT NULL,
    selected jsonb,
    applied_revision integer,
    applied_by text REFERENCES app_users(username),
    created_at timestamptz NOT NULL DEFAULT now(),
    applied_at timestamptz,
    PRIMARY KEY (company_id,id)
);

CREATE TABLE IF NOT EXISTS graph_fact_endpoints (
    company_id text NOT NULL,
    fact_id uuid NOT NULL,
    source_type text NOT NULL,
    source_key text NOT NULL,
    source_label text NOT NULL,
    target_type text NOT NULL,
    target_key text NOT NULL,
    target_label text NOT NULL,
    fixture_signature text NOT NULL,
    PRIMARY KEY (company_id,fact_id),
    FOREIGN KEY (company_id,fact_id) REFERENCES abox_facts(company_id,id)
);

CREATE TABLE IF NOT EXISTS graph_index_queue (
    company_id text PRIMARY KEY REFERENCES companies(id),
    requested_at timestamptz NOT NULL DEFAULT now(),
    claimed_at timestamptz,
    revision integer NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS graph_index_runs (
    company_id text NOT NULL REFERENCES companies(id),
    id uuid NOT NULL,
    collection text NOT NULL,
    source_sha256 text NOT NULL,
    status text NOT NULL DEFAULT 'building' CHECK (status IN ('building','ready','failed')),
    active boolean NOT NULL DEFAULT false CHECK (NOT active OR status='ready'),
    nodes jsonb NOT NULL DEFAULT '[]',
    evidence jsonb NOT NULL DEFAULT '[]',
    node_count integer NOT NULL DEFAULT 0,
    edge_count integer NOT NULL DEFAULT 0,
    error text,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (company_id,id)
);
ALTER TABLE graph_index_runs ADD COLUMN IF NOT EXISTS evidence jsonb NOT NULL DEFAULT '[]';
CREATE UNIQUE INDEX IF NOT EXISTS graph_active_version ON graph_index_runs(company_id) WHERE active;

CREATE TABLE IF NOT EXISTS graph_agent_audit (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    company_id text NOT NULL REFERENCES companies(id),
    username text NOT NULL REFERENCES app_users(username),
    question_sha256 text NOT NULL,
    tools jsonb NOT NULL,
    version uuid,
    fact_ids jsonb NOT NULL,
    refused boolean NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (company_id,version) REFERENCES graph_index_runs(company_id,id)
);
