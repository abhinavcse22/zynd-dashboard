# Existing app: owner configuration, backup and rollback

No production migration or push has been authorized yet. Keep the existing app,
Supabase project, branch and all legacy secret sections.

## Owner configuration guide

1. Open the existing app at `https://zynd-leads.streamlit.app/`, then its Community
   Cloud management settings (or `share.streamlit.io` → app overflow menu →
   Settings → Secrets). Verify repository `abhinavcse22/zynd-dashboard`, branch
   `main`, entrypoint `app.py`. Record the current Python version without changing it.
2. Privately back up the entire current Secrets TOML to your password manager or
   an encrypted owner-controlled file. Do not replace it with the example file.
   Keep `[passwords]`, `[github].tokens`, `[gcp_service_account]`, `[supabase].url`
   and `.key`, plus every other existing integration setting unchanged.
3. Open the **same** Supabase project identified by the existing
   `[supabase].url` (`https://PROJECT_REF.supabase.co`). Click **Connect**, select
   **Session pooler**, and copy its exact host/port/project suffix. Do not guess
   the region or `aws-0`/`aws-1` prefix. Session pooling uses port 5432 and supports
   IPv4; direct database connectivity may require IPv6. Do not buy an IPv4 add-on.
4. Connection shapes (placeholders only):

   ```text
   Session pooler runtime:
   postgresql://zynd_growth_app.PROJECT_REF:URL_ENCODED_ROLE_PASSWORD@EXACT_POOLER_HOST:5432/postgres?sslmode=require

   Session pooler migration owner:
   postgresql://postgres.PROJECT_REF:URL_ENCODED_DATABASE_PASSWORD@EXACT_POOLER_HOST:5432/postgres?sslmode=require

   Direct owner (only if networking supports it):
   postgresql://postgres:URL_ENCODED_DATABASE_PASSWORD@db.PROJECT_REF.supabase.co:5432/postgres?sslmode=require
   ```

   The runtime shape assumes the owner has enabled LOGIN and set a unique password
   for `zynd_growth_app`, or provisioned a login granted that role (substitute that
   login name). The API anon/service-role key is **not** the database password.
   URL-encode special characters in the password locally. Do not reset an existing
   database password without checking its other users. Prefer a separate role.
5. After schema/import approval and verification, merge this section into the
   existing Cloud Secrets TOML, replacing the placeholder privately:

   ```toml
   [growth]
   backend = "postgres"
   deployment = "community_cloud"
   database_url = "PRIVATE_RUNTIME_CONNECTION_STRING"
   ```

   If `[growth]` already exists, edit its fields; duplicate TOML sections are
   invalid. Do not change legacy `[supabase]` URL/key to a PostgreSQL URI. Saving
   Cloud secrets may restart the app; defer Save until the coordinated rollout.
   Never paste actual credentials in chat, issues or terminal arguments.

Sources: [Supabase connection options](https://supabase.com/docs/guides/database/connecting-to-postgres),
[Cloud secret settings](https://docs.streamlit.io/deploy/streamlit-community-cloud/deploy-your-app/secrets-management).

## Before production writes

- Local immutable source: `.growth/pilot-final.sqlite3`, SHA256
  `778cc5e84713db7bab4d963f91c3b292440a997de049e6515f0d385224b05aeb`.
  A verified additional copy and migration plan are stored under
  `.growth/backups/predeployment-*/`. These paths are ignored and owner-readable.
  Copy the backup to an encrypted owner-controlled second device/storage before
  production work; this local duplicate alone does not protect against disk loss.
- Record current deployed Git revision from Cloud, not merely local HEAD.
  The local pre-engine source baseline is `f394ff6`; the live revision may differ.
  The new engine commit will be recorded separately after local commit.
- Back up Cloud secrets privately as above. Do not commit that backup.
- With owner access, inspect existing project size, schema names, role collision
  and `citext` extension placement. Confirm the new `zynd_growth` schema is absent
  or empty and no unrelated role named `zynd_growth_app` would be repurposed.
- Take a PostgreSQL logical backup with the existing owner's tools. Prefer a full
  database schema/data dump using `pg_dump --format=custom --file=PRIVATE_PATH`
  with connection parameters loaded privately via libpq service/password files
  (mode 0600), not a URI in shell arguments. Record roles separately if required.
  A dump contains private CRM/developer data: protect it and exclude it from Git.
  Use available existing backups only; do not enable paid PITR or buy services.
- Verify the dump can be listed with `pg_restore --list PRIVATE_PATH`, and restore
  it only into a disposable database to validate recovery. Listing alone does not
  verify a complete restore. Actual production backup and restore rehearsal remain
  pending credentials/access; local growth restore has already been tested.

## Approved migration sequence

1. Keep discovery stopped. Confirm no active source worker; preserve the frozen
   source and receipts. Privately supply the owner DSN through
   `ZYND_GROWTH_MIGRATION_DATABASE_URL` using a password manager/environment loader.
   Load the existing `[supabase].url` locally so project matching is checked.
2. Run `venv/bin/python -B -m zynd_growth.migration` without `--apply` to inspect
   source counts/hashes. A missing target schema must be provisioned after review.
3. After explicit production approval, run the reviewed schema command from the
   deployment runbook. Then repeat dry run against the target; it must be empty.
4. Apply the import with `--apply`. Import is one transaction. Every canonical
   table hash must match before commit; a failure rolls back imported rows.
   Source SHA receipts make an identical repeat import a no-op. A nonempty target
   without that receipt is rejected, never merged/deleted. Global GitHub IDs and
   unique aliases prevent duplicate developers across later discovery runs.
5. Verify candidates 850, enriched 600, qualified 328, state `pilot_complete`,
   null worker owner and no auto-resume flag. Pending 245 tasks stay dormant.
   Registration and consent records remain independent and empty for this pilot.
6. Verify the restricted runtime DSN with the read-only preflight, privately merge
   Cloud settings, then request push/deployment approval. No bulk run is included.

## Rollback

- **Before push:** do not push; the live application remains on its existing code.
  Retain the new local commit, pilot backups and any isolated new schema.
- **Schema/import failure:** stop the rollout and inspect sanitized receipts.
  Import data rolls back transactionally. Schema scripts run separately; some
  schema/role setup may remain if a later script fails. Leave it in place for
  review. Do not drop schemas/extensions, delete data or restore the full database
  over production automatically.
- **After push/UI failure:** pause growth jobs, retain PostgreSQL data, and obtain
  approval for a new Git revert commit limited to the engine source changes.
  Push that revert only with deployment approval; do not reset/force-push or
  include `.DS_Store` or the pre-existing Twitter deletion. Restore the prior
  Cloud secrets privately only if they caused the failure; retain all legacy keys.
- **Data recovery:** restore a backup to an isolated database first, compare
  counts/hashes, and prepare a selective recovery plan. Never overwrite legacy CRM
  data to fix growth data. Use the PostgreSQL adapter's consistent `backup(path)`
  to take further growth-only SQLite snapshots before any repair.

## Post-deployment acceptance (after push approval)

Test unauthenticated denial, wrong/correct password and logout; load each existing
view without triggering sends/writes. Verify growth shows 850/600/328, the pilot
stays stopped, source/evidence/contact fields render, and CSV/Excel counts match
selected filters. Check PostgreSQL counts with the runtime role, then reboot the
existing Cloud app and confirm the same records/checkpoints. Test discovery
Start/Pause/Resume only with a separately approved tiny request budget (not a bulk
run); before then validate controls through the passing local integration tests.
Verify no CRM writes, emails, subscriptions or new app/project were created.
