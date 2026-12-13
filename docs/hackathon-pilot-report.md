# Zynd Hackathon Growth Engine — implementation and pilot report

Implemented locally in the existing Streamlit dashboard. The bounded discovery pilot is complete and stopped; no bulk run is active. The result is **600 enriched profiles and 328 qualified developers**, rather than 600 qualified leads. Production Sheets/CRM, campaigns, email and newsletter delivery were not changed.

## Actual pilot results

Run 1 began **12 Dec 2026 03:02:09 IST** and stopped **12 Dec 2026 03:55:29 IST**.

| Measure | Actual result |
|---|---:|
| Unique candidate identities stored | 850 |
| Successfully enriched profiles | 600 |
| Qualified developers, score 25+ | 328 |
| Qualification rate among enriched profiles | 54.7% |
| P1 / P2 / P3 | 0 / 182 / 146 |
| Enriched but unqualified | 272 |
| Profiles with published email | 190 |
| Qualified profiles with published email | 115 |
| Distinct published email addresses | 193 |
| Website/portfolio profiles | 240 |
| LinkedIn profiles | 78 |
| Full names published | 459 |
| Nonempty location fields | 294 |
| Company/college fields | 203 |
| Nonempty bios | 295 |
| Inferred recent hackathon project/submission evidence | 7 |
| Hackathon mentions requiring stronger verification | 64 |
| Student/college self-description signals | 13 |
| Duplicate stored numeric GitHub IDs | 0 |
| API calls logged | 2,352 |
| Cache hits | 111 |
| Active processing | 46.2 minutes |
| End-to-end elapsed time, including pauses/refinement | 53.3 minutes |
| Profile throughput, active / elapsed | 779 / 675 profiles/hour |
| API calls per enriched profile | 3.92 |
| Final unavailable-profile task failures | 5 |
| Saved profile tasks left pending after the pilot stop | 245 |

Five unavailable identities exhausted bounded retries; they were not counted as enriched. The remaining queue is preserved, not running. The worker released its lease at completion.

Countries are inferred only from published location text. **Unknown is not international.**

| Location classification | Enriched | Qualified |
|---|---:|---:|
| India | 41 | 24 |
| Known non-India country/region | 149 | 90 |
| Unknown, unmapped or conflicting location | 410 | 214 |

Qualified audience signals overlap and must not be summed as unique people: agents **273**, ecosystem technology **313**, GTM **99**, hackathon evidence **7**, student/college signal **10**.

The seven hackathon records indicate recent project creation, an owner/contributor relationship and a submission/event link. They are **not independently confirmed event attendance**. Student signals are self-description/company context, not verified enrollment. Public contact publication does not establish marketing permission or newsletter consent.

## Quality and deduplication

The initial score counted 562 qualifying records. Source inspection found profile READMEs and resource lists receiving project credit. Scoring version **1.1** excludes profile repositories, awesome lists, curated resource collections and automatically collected tool lists from direct-builder credit. All 600 profiles were recalculated locally; the final qualified total is **328**. No API requests were needed for recalculation.

A reproducible, uniform random sample of **40 qualified records** was reviewed against stored profile/repository context (seed `20270116`):

- **33** clear contextual matches.
- **5** broader but relevant ecosystem/platform contributors.
- **2** thin-metadata records requiring deeper implementation checks.

This is an **agent source-context review**, not independent code auditing, identity verification, employment verification or confirmation of participation intent. The 82.5% clear-context proportion and 95% plausible-context proportion are diagnostic sample findings, not a proven population accuracy or registration-conversion rate. Review details are preserved in [quality-review.json](/Users/abhinavgupta/Desktop/zynd-dashboard/.growth/pilot-report/quality-review.json) and [the review sample](/Users/abhinavgupta/Desktop/zynd-dashboard/.growth/pilot-report/review-sample.csv).

Structural checks across the final dataset found:

- SQLite integrity check: **ok**.
- Duplicate numeric IDs: **0**.
- Enriched records missing a profile URL: **0**.
- Email-bearing records missing contact-source URLs: **0**.
- Malformed/noreply email values: **0**; reserved example-domain contacts: **0**.
- Score/component-total mismatches: **0**.
- Qualified records without repository evidence: **0**.
- Profiles without observed attributable development activity: **23**; profile updates and stars were not substituted for coding activity.
- Automatically outreach-eligible records: **0**. Published-email candidates remain `review_required`.
- Registration imports, consent events and newsletter enrollment: **0**.

Deduplication has two different measured denominators:

1. **10,734 admitted raw candidate appearances**, including repeated commits and source encounters; **9,884 repeats (92.1%)**. These are not 10,734 distinct developers.
2. **1,008 distinct developer/repository/relationship associations**, excluding own-project enrichment; **158 repeated-person associations (15.7%)** beyond the 850 unique identities.

Repeated evidence enriches a single canonical developer keyed by numeric GitHub ID. The database does not merge people by name or shared email.

## What the pilot learned

The infrastructure worked, but the present audience mix should **not be scaled unchanged**. Only 41 enriched profiles map to India, seven have the stricter hackathon evidence, and none meet P1. Most qualified profiles are framework/infrastructure contributors. Sparse public location fields also limit geographic targeting.

Large repositories concentrate the sample. The following are source relationships, not exclusive audience buckets; some people appear in more than one row, and resource-list discovery alone does not supply project credit:

| Contributor discovery source | Qualified developers associated |
|---|---:|
| `temporalio/sdk-typescript` | 36 |
| `Arize-ai/phoenix` | 32 |
| `Automattic/jetpack-production` | 32 |
| `kairichard/awesome-nocode-lowcode` | 25 |
| `comet-ml/opik` | 23 |
| `temporalio/samples-typescript` | 19 |
| `triggerdotdev/trigger.dev` | 15 |
| `ottosulin/awesome-ai-security` | 14 |

Before bulk expansion, increase India/college/event-project sourcing, expand actual event submission-to-GitHub relationships, and cap dominant repository/community contributions per cohort. Keep the relevance threshold and contact-source requirements. Do not increase totals by treating keyword mentions, stars, location guesses or missing contact preferences as stronger evidence.

## Implementation delivered

The existing application now has **Hackathon Growth Engine** navigation, while retaining its original landing view and all existing sections. The new section includes audience/technology/activity-window configuration, query previews and caps, independent worker launch, live counters/progress, pause/resume/cancel, filtered developer exploration, CSV/Excel export, local registration/consent imports and legacy identity indexing.

The package adapts the existing repository/topic/README, hackathon, recent-commit contributor, timestamped stargazer, profile-field and scoring patterns. It does not call the legacy top-level writers: several connect to production Sheets at import time. Existing engine modules are unchanged. A worker CLI is part of this application, not a second web application.

Technical implementation:

- SQLite WAL and transactional checkpoints; numeric identity uniqueness and username aliases.
- Durable tasks, expiring 180-second worker leases, stale-task recovery and idempotent downstream insertion.
- Search pagination, disjoint creation-date partitions, language/remainder and zero/nonzero-star splits for dense single-day searches.
- Per-family and global caps, with newest date partitions visited first.
- Public profile/repository data, source URLs, commit attribution/activity dates and publication-context contacts.
- No commit-email mining; new commit-response caches retain attribution/dates without commit-author contact metadata.
- Paced read-only API calls, response timeouts, persistent rate cooldowns, bounded failures, caching and conditional requests. One credential/account is used; no token rotation.
- Approximately 256 MiB response-body cache target checked every 100 fetched bodies; identities, evidence and checkpoints are preserved during eviction.
- Explainable, versioned scores; country/student ranking signals do not inflate technical relevance.
- Independent discovery, registration and newsletter states. Registration import cannot imply consent, and newsletter changes require explicit source/wording/timestamp.
- Formula-safe CSV/Excel; long Excel values are preserved in an additional worksheet rather than silently truncated.

The live pilot tested pause/resume with the real queue. Thirty-eight automated tests pass, including hard process-exit rollback, stale-lease recovery, deduplication, query partitions/pagination, rate-limit persistence, cache eviction, contact provenance, consent separation, report snapshots and dashboard rendering. External production integrations were mocked for UI regression tests; SMTP and production-write paths were not exercised.

Test environment: Python **3.14.3**, Streamlit **1.58.0**, openpyxl **3.1.5**. Existing environment packages were sufficient; no paid service or credits were purchased.

## API and storage measurements

The pilot stayed below its 6,000-call cap. Response counts were **2,014 HTTP 200** and **338 HTTP 404**, with **no 401, 403, 429 or 5xx GitHub responses**. Of the 404s, 323 were optional README lookups; other 404s were profile/other endpoints. Missing optional READMEs do not count as failed enrichment. Five public-profile tasks ultimately failed.

Pilot tuning was recorded in run configuration: overly broad hackathon/student README queries were tightened with the hackathon topic; single-day search overflow was extended to language and star partitions; affected search tasks were retried. Historical attempts remain in usage totals. The one preliminary credential-validation call is outside the discovery-run counter.

The final SQLite snapshot is **166.6 MiB**, including **146.8 MiB** of response bodies. It contains **317 repository records** (including own-project enrichment) and **10,733 evidence rows**. Initial query repository tasks were sampled across agents 38, ecosystem 24, GTM 32, hackathon 36 and students 22; these category entries can overlap repositories.

The API cache is disposable; canonical data is not. Budget approximately **5–10 GB of local disk** for a larger qualified audience, backups, caches and exports, then remeasure. Supabase/Postgres migration, cloud hosting and an operating-system startup agent were not installed. A hosted dashboard must share persistent storage with its worker; it cannot directly read this Mac's SQLite file.

## Observed projection toward 40,000–50,000 qualified developers

At the measured 54.7% qualification rate, 50,000 qualified developers would require approximately **91,500 enriched profiles**, not 50,000 raw candidates.

| Goal | Linear API estimate | Active processing | Elapsed-time estimate |
|---|---:|---:|---:|
| 40,000 qualified | ~286,830 calls | ~94 hours | ~108 hours |
| 50,000 qualified | ~358,537 calls | ~117 hours | ~136 hours |

The 50,000 estimate is roughly **17 eight-hour processing days**, or 5.6 continuous days, using this pilot's observed elapsed throughput. It assumes constant yield, overlap and API behavior. Search diversification, saturation, better evidence verification and India-first sourcing can materially change it. This estimate does **not** establish feasibility for an India-heavy or recent-hackathon-heavy audience at the same rate. A 5,000-profile targeted cohort should validate that mix before a 50,000-qualified rollout.

Incremental service spend for this pilot was **$0**. The implementation uses the existing GitHub credential, local Python/SQLite and existing installed packages. No paid AI qualification, enrichment, search credits, mail services or infrastructure were invoked.

## Preservation and production boundary

Only `app.py` and `requirements.txt` changed among pre-existing source/configuration files. New code is in `zynd_growth/`, `tests/`, `config/`, `docs/` and `.gitignore`.

The original `.DS_Store` contents match the starting checksum, and `zynd_twitter_dm.py` remains deleted. The branch remains `main`. No commit, push, pull, reset or restore was performed. Discovery data, exports and backups are under ignored `.growth/` paths.

An attempted **read-only** metadata check of the existing lead spreadsheet through the connected Google account returned **403 permission denied**. No contents were read, and no Sheets writes were attempted. Local GCP service-account secrets were also unavailable. Consequently, overlap with production Sheets is **unverified**, and the legacy identity index is empty. CSV and read-only Sheets indexing are implemented for resolving that gap before outreach/bulk expansion. Current deduplication guarantees apply to the local canonical store and imported datasets, not inaccessible production records.

No emails, DMs, PRs, newsletter enrollments, production CRM updates or campaign changes were made. Credentials remained in memory and were not placed in code, data, exports or logs.

## Files and operation

- [Runbook](/Users/abhinavgupta/Desktop/zynd-dashboard/docs/hackathon-growth-engine.md)
- [Machine-readable results](/Users/abhinavgupta/Desktop/zynd-dashboard/.growth/pilot-report/pilot-results.json)
- [All 850 candidates, CSV](/Users/abhinavgupta/Desktop/zynd-dashboard/.growth/pilot-report/developers.csv) — includes 250 without successful enrichment (245 pending and five unavailable).
- [All candidates, Excel](/Users/abhinavgupta/Desktop/zynd-dashboard/.growth/pilot-report/developers.xlsx)
- [328 qualified developers, Excel](/Users/abhinavgupta/Desktop/zynd-dashboard/.growth/pilot-report/qualified-developers.xlsx)
- [328 qualified developers, CSV](/Users/abhinavgupta/Desktop/zynd-dashboard/.growth/pilot-report/qualified-developers.csv)
- [Quality review](/Users/abhinavgupta/Desktop/zynd-dashboard/.growth/pilot-report/quality-review.json)
- [Validation details](/Users/abhinavgupta/Desktop/zynd-dashboard/.growth/pilot-report/validation.json)
- [Preservation checks](/Users/abhinavgupta/Desktop/zynd-dashboard/.growth/pilot-report/preservation.json)
- [Test output](/Users/abhinavgupta/Desktop/zynd-dashboard/.growth/pilot-report/tests.log)
- Consistent database backup: `/Users/abhinavgupta/Desktop/zynd-dashboard/.growth/pilot-final.sqlite3`.

Start the existing dashboard with its normal Streamlit password/secrets configuration and select **Hackathon Growth Engine**. The pilot data is local; this change has not been deployed to a hosted dashboard. The stopped pilot retains its limits and will not expand merely by pressing Resume.

```sh
venv/bin/streamlit run app.py
venv/bin/python -B -m unittest discover -s tests -v
venv/bin/python -B -m zynd_growth.report --run 1 --output .growth/pilot-report
```
