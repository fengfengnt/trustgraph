\getenv manual_password ONTOLOGY_MANUAL_DB_PASSWORD
\getenv auto_password ONTOLOGY_AUTO_DB_PASSWORD

BEGIN;
CREATE ROLE ontology_manual LOGIN PASSWORD :'manual_password';
CREATE ROLE ontology_auto LOGIN PASSWORD :'auto_password';
COMMIT;

CREATE DATABASE ontology_manual TEMPLATE template0;
REVOKE CONNECT ON DATABASE ontology_manual FROM PUBLIC;
GRANT CONNECT ON DATABASE ontology_manual TO ontology_manual;
\connect ontology_manual
GRANT USAGE, CREATE ON SCHEMA public TO ontology_manual;

CREATE DATABASE ontology_auto TEMPLATE template0;
REVOKE CONNECT ON DATABASE ontology_auto FROM PUBLIC;
GRANT CONNECT ON DATABASE ontology_auto TO ontology_auto;
\connect ontology_auto
GRANT USAGE, CREATE ON SCHEMA public TO ontology_auto;
