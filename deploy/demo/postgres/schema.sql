-- Synthetic demo app database. Every value is generated; see DATA.md.

-- Seed metadata for tests and tooling. Not granted to the read-only role.
CREATE SCHEMA meta;

CREATE TABLE meta.seed (
    anchor timestamptz NOT NULL,
    seed double precision NOT NULL
);

CREATE TABLE meta.incidents (
    name text PRIMARY KEY,
    starts_at timestamptz NOT NULL,
    ends_at timestamptz NOT NULL,
    description text NOT NULL
);

CREATE TABLE users (
    id bigint PRIMARY KEY,
    created_at timestamptz NOT NULL,
    email text NOT NULL UNIQUE,
    plan text NOT NULL CHECK (plan IN ('free', 'pro', 'enterprise')),
    region text NOT NULL
        CHECK (region IN ('us-east', 'us-west', 'eu-west', 'ap-south'))
);

CREATE TABLE signups (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    occurred_at timestamptz NOT NULL,
    user_id bigint REFERENCES users (id),
    source text NOT NULL
        CHECK (source IN ('organic', 'referral', 'ads', 'partner')),
    completed boolean NOT NULL,
    CHECK (completed = (user_id IS NOT NULL))
);

CREATE TABLE logins (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    occurred_at timestamptz NOT NULL,
    user_id bigint NOT NULL REFERENCES users (id),
    success boolean NOT NULL,
    method text NOT NULL CHECK (method IN ('password', 'sso', 'magic_link')),
    region text NOT NULL,
    failure_reason text,
    CHECK (success = (failure_reason IS NULL))
);

CREATE TABLE api_requests (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    occurred_at timestamptz NOT NULL,
    service text NOT NULL CHECK (service IN ('api', 'auth', 'billing')),
    endpoint text NOT NULL,
    method text NOT NULL CHECK (method IN ('GET', 'POST')),
    status smallint NOT NULL,
    duration_ms integer NOT NULL CHECK (duration_ms > 0)
);

CREATE INDEX ON users (created_at);
CREATE INDEX ON signups (occurred_at);
CREATE INDEX ON logins (occurred_at);
CREATE INDEX ON api_requests (occurred_at);
