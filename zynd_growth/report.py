"""Write consistent local aggregate report and CSV/Excel snapshots."""
import argparse
import json
import tempfile
import re
from pathlib import Path
from .config import DEFAULT_DB, utcnow
from .store import Store
from .exports import export_rows, csv_bytes, excel_bytes, pilot_report


def write_report(store, run_id, output):
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as directory:
        snapshot = Path(directory)/'snapshot.sqlite3'
        store.backup(snapshot)
        view = Store(snapshot)
        rows = export_rows(view, run_id)
        qualified = [r for r in rows if r['relevance_score'] >= 25 and r['enriched_at']]
        report = pilot_report(view, run_id)
        report['generated_at'] = utcnow()
        report['run_config'] = json.loads(view.run(run_id)['config'])
        report['query_category_counts'] = {r['category']: r['n'] for r in view.rows("SELECT json_extract(payload,'$.category') category,count(*) n FROM tasks WHERE run_id=? AND kind='repository' GROUP BY category", (run_id,))}
        report['task_failures'] = view.rows("SELECT kind,error,count(*) n FROM tasks WHERE run_id=? AND state='failed' GROUP BY kind,error", (run_id,))
        report['integrity_check'] = view.rows('PRAGMA integrity_check')[0]['integrity_check']
        report['legacy_identity_index_size'] = view.rows('SELECT count(*) n FROM legacy_identities')[0]['n']
        report['tracking_rows'] = view.rows('SELECT count(*) n FROM tracking')[0]['n']
        report['consent_events'] = view.rows('SELECT count(*) n FROM consent_events')[0]['n']
        report['duplicate_numeric_ids'] = view.rows('SELECT count(*) n FROM (SELECT github_id FROM developers GROUP BY github_id HAVING count(*)>1)')[0]['n']
        report['sqlite_snapshot_bytes'] = snapshot.stat().st_size
        report['cache_body_bytes'] = view.rows('SELECT coalesce(sum(length(body)),0) n FROM cache')[0]['n']
        report['evidence_rows'] = view.rows('SELECT count(*) n FROM evidence WHERE run_id=?', (run_id,))[0]['n']
        report['repository_count'] = view.rows('SELECT count(*) n FROM repositories')[0]['n']
        enriched = [r for r in rows if r['enriched_at']]
        report['quality_checks'] = {
            'enriched_missing_profile_url': sum(not r['github_profile_url'] for r in enriched),
            'published_email_without_source': sum(bool(r['public_contact_email']) and not r['contact_source'] for r in enriched),
            'invalid_or_noreply_email_values': sum(1 for r in enriched for email in r['public_contact_email'].split('; ')
                if email and ('noreply' in email.lower() or not re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+', email))),
            'score_component_mismatches': sum(sum(json.loads(r['score_components']).values()) != r['relevance_score'] for r in enriched),
            'qualified_without_repository_evidence': sum(not r['evidence_urls'] for r in qualified),
            'profiles_without_attributable_activity': sum(not r['last_active_date'] for r in enriched),
            'profiles_with_unknown_country': sum(r['country'] == 'Unknown' for r in enriched),
            'suppressed_profiles': sum(r['outreach_eligibility'] == 'suppressed' for r in enriched),
            'automatically_outreach_eligible_profiles': sum(r['outreach_eligibility'] == 'eligible' for r in enriched),
        }
        (output/'developers.csv').write_bytes(csv_bytes(rows))
        (output/'developers.xlsx').write_bytes(excel_bytes(rows))
        qualified = [r for r in rows if r['relevance_score'] >= 25 and r['enriched_at']]
        (output/'qualified-developers.csv').write_bytes(csv_bytes(qualified))
        (output/'qualified-developers.xlsx').write_bytes(excel_bytes(qualified))
        (output/'pilot-results.json').write_text(json.dumps(report, indent=2)+'\n')
        return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', default=str(DEFAULT_DB))
    parser.add_argument('--run', required=True, type=int)
    parser.add_argument('--output', default='.growth/pilot-report')
    args = parser.parse_args()
    result = write_report(Store(args.db), args.run, args.output)
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
