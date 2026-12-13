-- Optional least-privilege runtime role. Set its LOGIN/password securely outside Git.
BEGIN;
DO $$ BEGIN
 IF NOT EXISTS(SELECT 1 FROM pg_roles WHERE rolname='zynd_growth_app') THEN
  CREATE ROLE zynd_growth_app NOLOGIN;
 END IF;
END $$;
GRANT USAGE ON SCHEMA zynd_growth TO zynd_growth_app;
GRANT SELECT,INSERT,UPDATE,DELETE ON ALL TABLES IN SCHEMA zynd_growth TO zynd_growth_app;
GRANT USAGE,SELECT ON ALL SEQUENCES IN SCHEMA zynd_growth TO zynd_growth_app;
GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA zynd_growth TO zynd_growth_app;
DO $$ DECLARE t record; BEGIN
 FOR t IN SELECT tablename FROM pg_tables WHERE schemaname='zynd_growth' LOOP
  IF NOT EXISTS(SELECT 1 FROM pg_policies WHERE schemaname='zynd_growth'
                AND tablename=t.tablename AND policyname='growth_app_access') THEN
   EXECUTE format('CREATE POLICY growth_app_access ON zynd_growth.%I TO zynd_growth_app USING (true) WITH CHECK (true)',t.tablename);
  END IF;
 END LOOP;
END $$;
COMMIT;
