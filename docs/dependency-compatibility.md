# Python 3.14 dependency compatibility — 14 December 2026

The fix is prepared and tested locally. It has not been pushed or deployed, and
no production database migration or discovery job was run.

## Revision comparison and root cause

GitHub `main` was inspected at `9785af4acb343af3d6701373540deabab0ffa887`
(`Create README.md`). It is ten commits ahead of the original `f394ff6` baseline,
while local `ad9b7be` adds the Growth Engine on that baseline. The remote commits
add `api.py`, `README.md` and dependency edits. Their Flask/Gunicorn dependencies
are retained. The Cloud log supplied by the owner reports Python 3.14 and
Streamlit 1.32.0, matching the remote dependency file. The actual Cloud build SHA
was not visible; remote HEAD is verified, exact Cloud SHA is not independently
verified. Preserve these remote commits when reconciling before push; never force-push.

Published Streamlit 1.32.0 metadata constrains Pillow <11, NumPy <2, pandas <3 and
protobuf <5. Pillow 10.4 has no CPython 3.14 Linux wheel: a binary-only download
failed in the clean Linux test. Building that old release from source triggers
its zlib/header requirement and does not establish Python 3.14 compatibility.
Adding zlib headers or forcing an incompatible Pillow above Streamlit's limit
would not resolve the dependency graph properly.

The fix retains the existing Cloud Python 3.14 runtime and pins Streamlit 1.58.0,
Pillow 12.2.0 and pandas 3.0.3, versions already exercised by the local dashboard.
All other direct requirements are retained and pinned to the successfully tested
resolution. No SDK functionality is removed or rewritten. Twikit uses immutable
commit `c3b7220866f8582009fe2d1155b6fe92192a2711` instead of mutable `main`.
The Google SDK chain uses google-api-core 2.25.2, protobuf 5.29.6 and grpcio-status
1.71.2 from the existing working environment to avoid excessive backtracking.

## Complete direct dependency audit

The Linux constraints file pins 137 resolved packages, including all transitive
requirements. Its platform marker targets Linux/Python 3.14; this is not a claim
that every other Python/platform combination has been tested. Only the existing
tomli compatibility fallback remains conditional and inactive on Python 3.14.

| Direct dependency | Tested requirement |
| --- | --- |
| streamlit | `streamlit==1.58.0` |
| Pillow | `Pillow==12.2.0` |
| pandas | `pandas==3.0.3` |
| python-dateutil | `python-dateutil==2.9.0.post0` |
| markdown | `markdown==3.10.2` |
| plotly | `plotly==6.8.0` |
| requests | `requests==2.34.2` |
| google-api-python-client | `google-api-python-client==2.197.0` |
| gspread | `gspread==6.2.1` |
| oauth2client | `oauth2client==4.1.3` |
| python-dotenv | `python-dotenv==1.2.4` |
| supabase | `supabase==2.34.1` |
| beautifulsoup4 | `beautifulsoup4==4.14.3` |
| feedparser | `feedparser==6.0.12` |
| ddgs | `ddgs==9.16.1` |
| googlesearch-python | `googlesearch-python==1.3.0` |
| google-generativeai | `google-generativeai==0.8.6` |
| anthropic | `anthropic==2.20.0` |
| groq | `groq==1.4.0` |
| selenium | `selenium==4.18.1` |
| selenium-stealth | `selenium-stealth==1.0.6` |
| webdriver-manager | `webdriver-manager==4.0.1` |
| PyGithub | `PyGithub==2.9.1` |
| telethon | `telethon==1.43.2` |
| twikit | commit `c3b7220866f8582009fe2d1155b6fe92192a2711` |
| httpcore | `httpcore==1.0.9` |
| httpx | `httpx==0.28.1` |
| openpyxl | `openpyxl==3.1.5` |
| psycopg | `psycopg[binary]==3.3.10` |
| tomli | `tomli>=2; python_version < "3.11"` |
| Flask | `Flask==3.0.0` |
| gunicorn | `gunicorn==21.2.0` |

`packages.txt` retains Chromium and chromium-driver as a matching distribution
pair and adds Git plus CA certificates explicitly for the retained VCS dependency. No zlib development
headers, compiler toolchain or paid browser service was added. Pure Python wheels
may be built for legacy helpers/Twikit; native Pillow, NumPy, pandas, PyArrow and
Psycopg use binary distributions in the tested install. Authentication, Sheets,
CRM, email, Telegram, GitHub, search and Supabase libraries remain present.

The legacy google-generativeai package is deprecated upstream. It remains for
compatibility rather than silently replacing its API; the current engines mostly
call their LLM provider through requests. Provider API availability cannot be
proved through offline dependency tests. No live authenticated integration was
called. The newer remote API references `zynd_lead_harvester`, which is absent
from the fetched repository tree; this pre-existing API issue is outside the
Streamlit dependency fix and must not be mistaken for a tested API deployment.

## Clean Linux verification

- Official Python image index digest:
  `sha256:b295aff0442bf828c71e01c8e6f4eab2076635fd84acc31099132efda6baffb7`.
  Python 3.14.11, Debian 12 Bookworm, Linux amd64. The owner confirmed Cloud's
  minor version 3.14; its exact patch, OS image and CPU configuration were not
  exposed, so this matches the interpreter family/architecture, not a byte-for-byte
  clone of Cloud's private build image.
- Installed the full final requirements/constraints in a fresh virtual environment:
  pip installation and `pip check` passed. Installed the same files with uv
  0.13.15 into another fresh virtual environment: 137 packages checked compatible.
- 47 standard tests passed on the final dependency set: authentication,
  configuration, discovery, scoring, tracking, CSV/Excel and dashboard controls.
- 12 PostgreSQL contract tests passed against an isolated PostgreSQL 17 container:
  identity deduplication, transaction rollback, worker leases/fencing, cooldowns,
  recovery, migration receipts and isolation from legacy tables.
- 24 dependency modules and all 31 real root engine modules imported with external
  calls blocked. All nine existing dashboard views rendered with actual engine
  imports and mocked external services. No discovery, sends or writes were triggered.
- The actual frozen pilot was migrated again in isolated Linux PostgreSQL and
  verified for counts, canonical hashes, idempotence and CSV/Excel generation.
  Read the private `final-pilot-result.json` receipt for actual results.
- Chromium/driver 156.0.8078.149 passed an offline Selenium test on native Linux
  aarch64. Browser execution on the amd64 emulator failed because its CPU lacks
  SSE3; that is a test-host limitation. Browser runtime on real Cloud hardware
  remains a post-deployment smoke check. Python packages/tests passed on amd64.

The original root engines, original pilot SQLite files, `.DS_Store` change and
existing Twitter deletion were preserved. Private logs/receipts are in
`.growth/dependency-audit/`, excluded from Git. `.dockerignore` prevents credentials,
pilot data, exports and local environments from entering the build context.

Reproduce the source-only installation and offline tests with the dedicated
verification Dockerfile (this builds a test image, not another deployed app):

```sh
docker build --platform linux/amd64 -f tests/dependencies.Dockerfile -t zynd-dependency-check .
```

On a native Linux CPU, additionally run the verification image with
`python scripts/check-dependency-runtime.py --browser-only`. No production secrets
are needed for either check. Existing production Sheets/CRM and authenticated
provider actions require separately authorized post-deployment verification.

## Existing Supabase target and release gates

Use only project **zynd-os-vault**, reference **erdnucxrrodkecridyxo**, Tokyo
**ap-northeast-1**, Free plan. Owner reported status **Starting up**; wait for Ready
before connection checks. The authenticated local CLI could not see this project,
so its current readiness and pooler host remain unverified.

The definitive direct owner endpoint format is
`postgresql://postgres:ENCODED_PASSWORD@db.erdnucxrrodkecridyxo.supabase.co:5432/postgres?sslmode=require`.
Prefer the existing project's **Connect → Session pooler** for Cloud IPv4 networking:

```text
postgresql://zynd_growth_app.erdnucxrrodkecridyxo:ENCODED_ROLE_PASSWORD@HOST_FROM_CONNECT:5432/postgres?sslmode=require
```

Copy the pooler host exactly; its `aws-0`/`aws-1` prefix cannot be inferred from the
region alone. An owner must provision the restricted runtime login privately.
Keep existing Streamlit secrets unchanged and merge only `[growth]` settings as
specified in [the owner checklist](production-migration-checklist.md). No actual
DSN or API key belongs in source, chat, terminal arguments or this report.

Local dependency commit `698e538` was reconciled with all ten fetched GitHub
commits. Their API/README additions were retained; the only merge conflict was
resolved using the exact requirements file tested above. No force-push is needed
against that fetched revision.

Before pushing: recheck that remote history has not advanced, review the complete diff and
secret/data exclusions, verify the Cloud settings privately, and obtain push
approval. Before production DDL/import: obtain migration approval, take the
existing-project backup and validate the empty growth schema. The prepared import
preserves 850 candidates, 600 enriched and 328 qualified with per-table hashes and
no duplicate reimport. Do not start or auto-resume the completed pilot.

After approved deployment, verify authentication, original views, growth counts,
remote persistence across reboot, stopped pilot state and filtered CSV/Excel.
Do not start bulk discovery or test campaign sends during the smoke check.

References: [Pillow Python support](https://pillow.readthedocs.io/en/stable/installation/python-support.html),
[Streamlit 1.32 metadata](https://pypi.org/pypi/streamlit/1.32.0/json),
[Streamlit supported Python versions](https://docs.streamlit.io/get-started/installation/command-line),
[Supabase connection options](https://supabase.com/docs/guides/database/connecting-to-postgres).
