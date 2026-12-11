-- The role Metricist connects as. Read-only by privilege, not just by
-- session default: a client can turn the default off, but it still can't
-- write anything.
CREATE ROLE metricist_ro LOGIN PASSWORD :'ro_password';
ALTER ROLE metricist_ro SET default_transaction_read_only = on;
ALTER ROLE metricist_ro SET statement_timeout = '30s';

-- Temporary tables are writes too.
REVOKE TEMPORARY ON DATABASE :"DBNAME" FROM PUBLIC;
REVOKE ALL ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO metricist_ro;
GRANT SELECT ON users, signups, logins, api_requests TO metricist_ro;
