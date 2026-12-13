# Hackathon Growth Engine

This section lives inside `app.py`. Existing navigation and workflows remain available.
The growth package does not import legacy engines because several connect to production
Sheets at import time. It adapts their repository/topic/README searches, recent-commit
contributor expansion, timestamped stargazer discovery, profile mappings and scoring
patterns behind a read-only API client and transactional SQLite or PostgreSQL store.

## Start and operate

Use the existing virtual environment:

```sh
venv/bin/streamlit run app.py
venv/bin/python -B -m unittest discover -s tests -v
```

After login, select **Hackathon Growth Engine**, create a bounded run, inspect its
query plan, then start it. Creation alone makes no API calls. A separate worker
process continues when the browser tab closes. The UI refreshes statistics every
five seconds. Pause/cancel is observed between transactional tasks; a current
request may take up to its timeout to finish.

Command-line alternatives:

```sh
venv/bin/python -B -m zynd_growth.worker --create --target 750 --max-requests 6000
venv/bin/python -B -m zynd_growth.worker --run 1
```

Credential resolution: `GITHUB_TOKEN` / `GH_TOKEN`, supplied Streamlit secrets,
`ZYND_SECRETS_FILE` (TOML path), project/user `secrets.toml`, existing GitHub CLI,
then the Git credential helper. Only one token/account is used, without rotation.
Credentials remain in memory and are never written to the database or logs.
The dashboard subprocess receives its credential in the process environment.

No email, PR, CRM-write or newsletter-enrollment API is called by this package.
The optional legacy Sheets importer uses a spreadsheets-readonly credential scope.
All imported tracking changes apply only to the growth database.

## Persistence and recovery

The default database is `.growth/discovery.sqlite3` (excluded from Git).
SQLite WAL, immediate transactions and uniqueness constraints protect identity and
task insertion. Developers use numeric GitHub IDs; aliases preserve observed names.
Evidence is stored separately for every source repository/relationship/category.

Search tasks checkpoint their downstream repository work in the same transaction
that marks the page complete. Contributor pages and profile work use the same pattern.
A process crash rolls back an unfinished transaction. Running tasks are reclaimed
after the expired 180-second worker lease when another worker starts. Only one worker
can hold an active lease across this database. Use Start/Resume or the CLI after
a reboot. A laptop that is asleep/off cannot continue processing. No operating-system
startup agent is installed automatically.

States: queued, running, paused, cancelled, pilot_complete, completed,
completed_with_errors. A pilot target stops enrichment while retaining the remaining
queue. Resuming the same target does not raise its limits automatically.
Failed tasks remain visible in SQLite. They are not silently counted as saved records.

For a consistent backup, call `Store.backup(path)`; do not copy only the main SQLite
file while a WAL writer is active. Keep backups outside Git and protect them as contact data.

## API limits and coverage

Requests have connect/read timeouts, persistent caching, ETags, bounded retries and
an explicit per-run request cap. Search requests have a shared local minute budget.
The client respects rate-limit reset/Retry-After and persists cooldowns across restarts.
Every 100 fetched response bodies it evicts expired cache entries and limits retained
response bodies to approximately 256 MiB. Structured profiles, evidence, tasks and
rate cooldowns are preserved. SQLite reuses freed pages; file size need not shrink.
Authentication failures and request-cap exhaustion pause the run. Budget counts are
conservative: an attempted request can count even if a process dies before delivery.

Repository search uses `pushed` for activity plus disjoint `created` partitions to
avoid the 1,000-result search cap. Incomplete search responses also cause partitioning.
Dense single-day queries split into Python, JavaScript, TypeScript, Jupyter Notebook
and a remainder excluding those languages, then zero/nonzero-star partitions. A
partition still above the limit is an explicit failure requiring query refinement.
Each query family and the entire run have repository caps. These caps mean the pilot
is a sample, not an exhaustive census. GitHub search ordering can change during a run;
canonical identities prevent duplicate people when pages overlap.

Recent date partitions are visited first. Per-family counters include overlapping
repository appearances so duplicate-heavy query families cannot accidentally consume
an unbounded partition tree merely because their repositories already exist.

The pilot samples up to two 100-commit pages per repository, ten recently pushed
owned repositories per profile, at most one relevant own-project README, and bounded
recent stargazer pages. Scaled runs should tune these caps based on measured yield.
Stargazer traversal uses the real star count rather than the legacy 40k ceiling;
API pagination failures are recorded, not treated as complete coverage.

## Scores, contacts and geography

Scores total 100: recent hackathon project/submission 30, agents 25, GTM 20,
attributable recent commits 15, ecosystem technology 10. README-only agent/GTM
mentions receive reduced points. Forks, archived/private repositories and stale
repository work cannot provide direct-builder credit. A star alone supplies no
developer credit. P1 >=75, P2 >=50, P3 >=25; lower scores stay unqualified.

Hackathon evidence requires a submission/event URL and recent project creation with
an owner/contributor relationship. This remains an inference, not organizer verification.
Repository push/profile update dates do not become personal activity dates. Empty
personal activity means no attributable activity was observed, not an inactive person.
Profile READMEs, curated lists, awesome lists and automatically collected resource
collections do not supply direct project credit.
Programming languages are the union of primary repository languages; this pilot does
not fetch every repository's language breakdown. Technologies include repository topics and evidence-linked technology keyword signals.

Contacts come from public profile fields, profile bio, and explicit contact/mailto
lines in the developer's profile README. Commit emails are excluded, including from
new commit-response cache entries. Portfolio URLs are recorded but arbitrary websites
are not crawled. Contact-source URLs and unknown or restrictive preferences are retained.
Published contact does not establish newsletter consent; qualified email records are
`review_required`, never automatically eligible for sending.

Country mapping uses explicit countries and a limited documented city list. Unknown
or unmapped locations remain Unknown and must not be counted as international.
India is ranked first in the explorer without excluding international/unknown candidates.
Student indicators are self-description/company text, not demographic inference.

## Existing datasets and tracking

Upload legacy CSVs or explicitly invoke read-only Sheets indexing. Identifiers from
these sources share the canonical username/alias index for overlap reporting; repeated
discoveries enrich the same numeric identity rather than creating another developer.
Until an import is performed, no claim can be made about overlap with production Sheets.

Tracking CSVs require `github_username` and `registration_status` (unknown, requested,
pending_approval, approved, registered, cancelled or attended). Names alone are never
matched. A newsletter status change additionally requires `consent_source_url`,
`consent_wording`, and `consent_timestamp`. Imports record local consent events; they
never subscribe somebody to a delivery platform. Registration imports cannot imply consent.

## Exports and deployment

The explorer displays up to 200 matching rows. Explicit export preparation creates
CSV and Excel snapshots with the same filters. Formula-leading external text is
escaped. Contacts, evidence, score components and tracking states are included.
The pilot report contains aggregate counts, errors, throughput and a simple scale
projection; it is not a guarantee of future yield.

Generate a consistent report/export snapshot with:

```sh
venv/bin/python -B -m zynd_growth.report --run 1 --output .growth/pilot-report
```

A local worker and local dashboard share SQLite. A hosted Streamlit deployment needs
persistent storage and a co-located worker. Do not put the live SQLite file on an
unreliable network filesystem or assume ephemeral cloud disks survive redeployment.
The PostgreSQL adapter now supports the existing Community Cloud app. See
[the tested deployment runbook](streamlit-cloud-deployment.md) for configuration,
pilot migration and approved-job recovery. Cloud jobs resume on application wake;
they cannot compute while the Cloud instance is asleep.

Existing unrelated engine defects are not changed by this addition. In particular,
the existing email sender, master Sheets/Supabase sync and fork duplicate-write paths
must not be used as part of this discovery pilot.
