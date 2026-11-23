CREATE TABLE IF NOT EXISTS test_env_identity_lane (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    lane text NOT NULL CHECK (lane IN ('manual', 'auto', 'empty')),
    origin text NOT NULL
);

CREATE TABLE IF NOT EXISTS test_env_company_identity (
    company_id text PRIMARY KEY REFERENCES companies(id),
    workspace text NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS test_env_user_identity (
    username text PRIMARY KEY REFERENCES app_users(username)
);
