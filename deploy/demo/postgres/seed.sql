-- Deterministic synthetic data: one session, one seed, and every random
-- value drawn in a fixed order. Times are offsets from the anchor (midnight
-- UTC on the seed day, or DEMO_ANCHOR), so the data always ends "today".

SET max_parallel_workers_per_gather = 0;
SET TIME ZONE 'UTC';
SELECT setseed(0.42);

INSERT INTO meta.seed (anchor, seed)
VALUES (coalesce(nullif(:'anchor', ''), to_char(now(), 'YYYY-MM-DD'))::date, 0.42);

SELECT anchor AS t0 FROM meta.seed \gset

-- Day 07 generates Prometheus data for the same windows.
INSERT INTO meta.incidents (name, starts_at, ends_at, description) VALUES
    ('sso_outage', :'t0'::timestamptz - interval '40 days' + interval '13 hours',
     :'t0'::timestamptz - interval '40 days' + interval '16 hours',
     'SSO logins in eu-west mostly fail with idp_error'),
    ('api_errors', :'t0'::timestamptz - interval '3 days' + interval '9 hours',
     :'t0'::timestamptz - interval '3 days' + interval '10 hours 30 minutes',
     'The api service returns many 5xx and runs about 6x slower');

-- 2,000 users, one per 2.4-hour slot over the 200 days before the anchor,
-- so about 800 exist when the 120-day window opens.
INSERT INTO users (id, created_at, email, plan, region)
WITH u AS MATERIALIZED (
    SELECT i, random() AS r_time, random() AS r_plan, random() AS r_region
    FROM generate_series(1, 2000) AS i
)
SELECT
    i,
    :'t0'::timestamptz - interval '200 days'
        + (i - 1 + r_time) * interval '200 days' / 2000,
    'user' || i || '@example.com',
    CASE WHEN r_plan < 0.70 THEN 'free'
         WHEN r_plan < 0.95 THEN 'pro'
         ELSE 'enterprise' END,
    CASE WHEN r_region < 0.35 THEN 'us-east'
         WHEN r_region < 0.55 THEN 'us-west'
         WHEN r_region < 0.85 THEN 'eu-west'
         ELSE 'ap-south' END
FROM u
ORDER BY i;

-- A completed signup a few minutes before each user created in the window,
-- plus 400 abandoned ones.
INSERT INTO signups (occurred_at, user_id, source, completed)
WITH s AS MATERIALIZED (
    SELECT created_at - (1 + random() * 29) * interval '1 minute' AS at,
           id AS user_id, random() AS r_source
    FROM users
    WHERE created_at >= :'t0'::timestamptz - interval '120 days'
    UNION ALL
    SELECT :'t0'::timestamptz - interval '120 days'
               + random() * interval '120 days',
           NULL, random()
    FROM generate_series(1, 400)
)
SELECT at, user_id,
       CASE WHEN r_source < 0.50 THEN 'organic'
            WHEN r_source < 0.70 THEN 'referral'
            WHEN r_source < 0.90 THEN 'ads'
            ELSE 'partner' END,
       user_id IS NOT NULL
FROM s
ORDER BY at, user_id NULLS LAST;

-- Hourly traffic shape: a daily peak near 15:00 UTC, quieter weekends and
-- 50% growth across the window, with some noise per hour.
CREATE TEMP TABLE hours AS
WITH h AS MATERIALIZED (
    SELECT n, :'t0'::timestamptz - interval '120 days' + n * interval '1 hour' AS ts,
           random() AS r_logins, random() AS r_requests
    FROM generate_series(0, 120 * 24 - 1) AS n
),
shaped AS (
    SELECT *,
           (0.35 + 0.65 * (0.5 - 0.5 * cos(2 * pi() * (extract(hour FROM ts) - 3) / 24)))
               * CASE WHEN extract(isodow FROM ts) >= 6 THEN 0.6 ELSE 1 END
               * (1 + 0.5 * n / (120 * 24.0)) AS shape
    FROM h
)
SELECT n, ts,
       round(150 * shape * (0.85 + 0.3 * r_logins))::int AS login_count,
       round(160 * shape * (0.85 + 0.3 * r_requests))::int AS request_count
FROM shaped
ORDER BY n;

INSERT INTO logins (occurred_at, user_id, success, method, region, failure_reason)
WITH e AS MATERIALIZED (
    SELECT h.n, k, h.ts + random() * interval '1 hour' AS at,
           random() AS r_user, random() AS r_method,
           random() AS r_success, random() AS r_reason
    FROM hours AS h, generate_series(1, h.login_count) AS k
    ORDER BY h.n, k
),
p AS (
    SELECT e.*,
           -- Only users created before the login can log in.
           1 + floor(r_user * floor(
               extract(epoch FROM at - (:'t0'::timestamptz - interval '200 days'))
               / extract(epoch FROM interval '200 days' / 2000)))::bigint AS user_id,
           CASE WHEN r_method < 0.60 THEN 'password'
                WHEN r_method < 0.90 THEN 'sso'
                ELSE 'magic_link' END AS method
    FROM e
),
l AS (
    SELECT p.*, u.region,
           p.method = 'sso' AND u.region = 'eu-west'
               AND p.at >= i.starts_at AND p.at < i.ends_at AS in_incident
    FROM p
    JOIN users AS u ON u.id = p.user_id
    CROSS JOIN meta.incidents AS i
    WHERE i.name = 'sso_outage'
)
SELECT at, user_id, ok, method, region,
       CASE WHEN ok THEN NULL
            WHEN in_incident THEN 'idp_error'
            WHEN r_reason < 0.70 THEN 'bad_password'
            WHEN r_reason < 0.90 THEN 'mfa_timeout'
            ELSE 'locked' END
FROM (SELECT l.*, r_success < CASE WHEN in_incident THEN 0.2 ELSE 0.96 END AS ok
      FROM l) AS x
ORDER BY at, n, k;

INSERT INTO api_requests (occurred_at, service, endpoint, method, status, duration_ms)
WITH e AS MATERIALIZED (
    SELECT h.n, k, h.ts + random() * interval '1 hour' AS at,
           random() AS r_service, random() AS r_endpoint, random() AS r_status,
           random() AS r_code, 1 - random() AS r_norm1, random() AS r_norm2
    FROM hours AS h, generate_series(1, h.request_count) AS k
    ORDER BY h.n, k
),
s AS (
    SELECT e.*,
           CASE WHEN r_service < 0.60 THEN 'api'
                WHEN r_service < 0.85 THEN 'auth'
                ELSE 'billing' END AS service,
           at >= i.starts_at AND at < i.ends_at AS in_window
    FROM e
    CROSS JOIN meta.incidents AS i
    WHERE i.name = 'api_errors'
),
r AS (
    SELECT s.*,
           (CASE service
                WHEN 'api' THEN ARRAY['GET /v1/items', 'POST /v1/items', 'GET /v1/search']
                WHEN 'auth' THEN ARRAY['POST /login', 'POST /token']
                ELSE ARRAY['GET /invoices', 'POST /charge'] END)
               AS routes,
           in_window AND service = 'api' AS in_incident
    FROM s
),
c AS (
    SELECT r.*,
           routes[1 + floor(r_endpoint * cardinality(routes))::int] AS route
    FROM r
)
SELECT at, service,
       split_part(route, ' ', 2),
       split_part(route, ' ', 1),
       CASE WHEN r_status < CASE WHEN in_incident THEN 0.25 ELSE 0.005 END
                THEN (ARRAY[500, 502, 503])[1 + floor(r_code * 3)::int]
            WHEN r_status > 0.97
                THEN (ARRAY[400, 401, 404, 429])[1 + floor(r_code * 4)::int]
            WHEN route LIKE 'POST%' THEN 201
            ELSE 200 END,
       -- Log-normal latency around a per-service median.
       greatest(1, round(
           CASE service WHEN 'api' THEN 80 WHEN 'auth' THEN 120 ELSE 200 END
           * CASE WHEN in_incident THEN 6 ELSE 1 END
           * exp(0.5 * sqrt(-2 * ln(r_norm1)) * cos(2 * pi() * r_norm2))))::int
FROM c
ORDER BY at, n, k;

ANALYZE;
