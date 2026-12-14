# Existing Streamlit Cloud deployment — prepared locally

Prepared 13 December 2026 for https://zynd-leads.streamlit.app/.
No production schema, secrets, data, Git commit or push was changed.

Update 14 December: foundation commit `ad9b7be` is now local. The owner confirmed
Cloud Python 3.14 and an older remote Streamlit 1.32 pin. Use the tested exact
dependencies in [the compatibility report](dependency-compatibility.md), which
supersede the earlier broad dependency ranges below. Production is still unchanged.

## Verified deployment facts and remaining access

The existing repository is `abhinavcse22/zynd-dashboard`, public, default branch
`main`. Local entrypoint is `app.py`; the growth engine is a section in that app.
GitHub has no Actions workflows or deployment records for this repository.
Community Cloud manages its own GitHub integration outside those records.

The live owner's repository/branch/entrypoint settings, selected Python version,
and actual Cloud Secrets inventory remain **unverified**. Browser access was
unavailable. No secret values should be sent in chat. Check key names in the
existing app's Settings; do not create another app or change its Python runtime.

## Local authentication fix

`settings.py` handles a missing secrets file without raising
`StreamlitSecretNotFoundError`. Authentication fails closed when no password is
configured. Password comparisons use `hmac.compare_digest`.
`python -m zynd_growth.local_setup` created a unique local password in the ignored
`.streamlit/secrets.toml`, owner-readable mode 0600. Read it privately in your
editor to log in locally. Setup refuses to overwrite an existing file. This does
not change the live password or replace Cloud authentication.

Legacy pages still require their existing Google/GitHub credentials. With those
absent locally they display setup information instead of crashing. Their external
services were mocked for regression tests; live Google, CRM and email operations
were not exercised or modified.

## Storage and Cloud secrets

Keep every existing password, GitHub token, Google service-account field,
Supabase credential and campaign setting. Add only a growth section using a
private native PostgreSQL connection string obtained from the **existing**
Supabase project's Connect panel:

```toml
[growth]
backend = "postgres"
deployment = "community_cloud"
# database_url = paste the private connection string in the Cloud Secrets editor
```

This is a structural example, not a usable credential file. Do not paste the
whole example over existing Cloud secrets. Existing GitHub credentials can be
reused. Supabase API URL plus API key alone cannot authenticate the native
PostgreSQL adapter: `growth.database_url` is additionally required unless already
configured. Actual Cloud sufficiency cannot be confirmed without its key inventory.
The URL is checked against the configured legacy Supabase project reference when
that URL is available, preventing an accidental cross-project target.

Use TLS and a Supabase pooler connection compatible with Cloud networking.
Prepared statements are disabled. Prefer a dedicated database login granted the
`zynd_growth_app` role; SQL 002 creates that role with NOLOGIN so a privileged
owner must provision its login/password privately. Never put a DSN in Git,
command-line arguments or reports. The app does not apply schema DDL at startup.

The adapter uses private schema `zynd_growth`, with RLS and schema access revoked
from PUBLIC. It does not write legacy `public` CRM tables. Check existing-project
capacity and privileges before migration; no new project or paid service is
required by this implementation. Existing free-tier capacity was not verified.
The compact pilot roundtrip is 17,993,728 bytes; PostgreSQL/index overhead and
50,000-profile growth still require capacity monitoring.

## Durable jobs and recovery

Profiles, aliases, repository evidence, contacts, tasks, query checkpoints,
rate-limit cooldowns, API usage and separate registration/consent states live in
PostgreSQL. Disposable HTTP bodies stay in bounded process memory. Search logic,
GitHub ID deduplication and scoring are shared with SQLite.

Transactions, advisory locks, leases and stale-worker fencing prevent concurrent
claims and stale commits. Only an explicit authenticated Start/Resume marks a run
as approved for automatic recovery. On Cloud wake or rerun, previously approved
queued/running jobs can resume after lease expiry. Paused, cancelled, newly created
and imported `pilot_complete` jobs do not start automatically. The imported pilot
therefore makes no discovery calls merely by opening the app.

Community Cloud cannot run discovery while asleep or stopped. Checkpoints survive
because they are remote; processing resumes when the application wakes. An
always-on throughput requirement would need a separately authorized worker host.
Worker logs and generated downloads are ephemeral; durable records are not.

## Tested results

- 47 standard tests passed: core discovery, scoring, exports, all existing
  navigation views with mocked services, authentication, configuration and UI.
- 12 PostgreSQL integration tests passed on a new isolated local PostgreSQL 17
  instance: deduplication, transactions, concurrent claims, fencing, cooldowns,
  redeploy recovery, approved-only restart, migration and restricted-role access.
- Actual frozen pilot imported transactionally: **850 candidates, 600 enriched,
  328 qualified**, with all canonical per-table hashes matching. Reimport is
  idempotent. A different nonempty target is rejected rather than overwritten.
- Preserved 317 repositories, 10,733 evidence rows, 637 contact-source rows,
  1,506 task rows, 8 query-progress rows and 2,352 API-log rows. Contact rows are
  source records, not a count of email addresses. Only disposable HTTP cache
  bodies are excluded; cooldown records are retained.
- Restarting the database preserved 850/600/328 and task states: done 1,256,
  failed 5, pending 245; run remains `pilot_complete`.
- Existing `app.py` rendered the imported PostgreSQL pilot with zero exceptions
  and both CSV/Excel downloads, while outbound HTTP was prohibited in the test.

Private receipts are under `.growth/cloud-preflight/`: `release-check.json`,
`pilot-postgres-import.json`, `postgres-restart.json`, `postgres-ui.json` and the
consistent PostgreSQL-to-SQLite roundtrip snapshot. These contain developer data
or operational details and must not be committed. Original pilot databases remain
unchanged. Tests verify compatibility; they do not certify production credentials
or actual Cloud network connectivity.

## Controlled rollout on the existing app

1. Owner verifies the existing Cloud app points to this repository, `main`,
   `app.py`; retain its runtime and current secrets. Confirm target Supabase
   project, capacity, TLS/pooler connection and migration privileges privately.
2. Review and approve production schema/import separately. With the owner DSN
   available only through `ZYND_GROWTH_MIGRATION_DATABASE_URL`, run
   `venv/bin/python -B -m zynd_growth.migration --apply-schema --apply`.
   This applies `migrations/growth/001_postgres.sql` and `002_application_role.sql`
   only. Provision the runtime login privately, then retain only that restricted
   connection in Cloud. SQL 001 may create the `citext` extension if absent.
3. Use the immutable `.growth/pilot-final.sqlite3`. Run
   `venv/bin/python -B -m zynd_growth.migration` for the dry run, then the same
   command with `--apply` only after reviewing its target-empty check and hashes.
   It copies all canonical records in one transaction and refuses an active
   source worker. The schema owner connection is needed for identity sequences.
   Do not upload SQLite/contact exports into the public repository.
4. Verify counts **850/600/328**, hashes and `pilot_complete` before switching
   the existing app. Add the growth settings to its existing Secrets configuration.
   Secrets changes can restart the live app; coordinate this with rollout approval.
5. Review the source manifest below. Obtain explicit approval before committing
   or pushing. Push can redeploy the existing app automatically; retain its URL.
   Dependencies add Psycopg and require Streamlit >=1.49,<2; Python <3.11 uses
   `tomli`. No Python-version replacement or new app is part of this rollout.
6. Run `venv/bin/python -B -m zynd_growth.preflight --check-database` privately
   with the runtime connection configured. After approved deployment, log in and
   inspect the original navigation, pilot counts, filtered CSV/Excel and paused
   job state. Test a separately approved bounded job before scaling. Existing
   campaign sends and CRM writes are not part of smoke testing.

Do not delete remote data to roll back UI code. Pause new discovery, retain the
growth schema and migration receipts, and review any source rollback explicitly.

## Exact source changes for eventual commit review

Modified tracked files: `app.py`, `requirements.txt`.
New files include the complete approved foundation plus deployment support:

- `.gitignore`, `.streamlit/secrets.toml.example`
- `config/countries.json`, `config/hackathon_growth.json`
- `zynd_growth/__init__.py`, `config.py`, `dashboard.py`, `exports.py`,
  `github_client.py`, `queries.py`, `report.py`, `scoring.py`, `store.py`,
  `tracking.py`, `worker.py`, `settings.py`, `local_setup.py`, `postgres_store.py`,
  `runtime.py`, `migration.py`, `preflight.py` (all under `zynd_growth/`)
- `migrations/growth/001_postgres.sql`, `migrations/growth/002_application_role.sql`
- `scripts/growth-read-deployment.py`, `scripts/growth-local-postgres.py`,
  `scripts/growth-pg-integration.py`
- `tests/test_growth.py`, `tests/test_growth_dashboard.py`,
  `tests/test_growth_deployment.py`, `tests/pg_growth_contract.py`
- `docs/hackathon-growth-engine.md`, `docs/hackathon-pilot-report.md`,
  `docs/streamlit-cloud-deployment.md`

Do **not** stage `.DS_Store` or the existing deletion of `zynd_twitter_dm.py`.
Exclude `.growth/`, actual secrets, environments, credentials and pilot exports.
No unrelated root engine was changed.

References: [Cloud secrets management](https://docs.streamlit.io/deploy/streamlit-community-cloud/deploy-your-app/secrets-management),
[updating the existing app](https://docs.streamlit.io/deploy/streamlit-community-cloud/manage-your-app),
[Supabase connections and poolers](https://supabase.com/docs/guides/database/connecting-to-postgres).
