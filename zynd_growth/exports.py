import csv
import io
import json


def export_rows(store, run_id):
    from collections import defaultdict
    records = store.rows('''SELECT d.*,rd.score,rd.priority,rd.assessment FROM developers d
      JOIN run_developers rd USING(github_id) WHERE rd.run_id=? ORDER BY rd.score DESC,d.username''', (run_id,))
    evidence_by_user, contacts_by_user = defaultdict(list), defaultdict(list)
    for e in store.rows('SELECT * FROM evidence WHERE run_id=?', (run_id,)):
        evidence_by_user[e['github_id']].append(e)
    repo_data = {r['github_id']: json.loads(r['data']) for r in store.rows('''SELECT r.github_id,r.data
      FROM repositories r WHERE EXISTS(SELECT 1 FROM evidence e WHERE e.repo_id=r.github_id AND e.run_id=?)''', (run_id,))}
    for c in store.rows('SELECT c.* FROM contacts c JOIN run_developers rd USING(github_id) WHERE rd.run_id=?', (run_id,)):
        contacts_by_user[c['github_id']].append(c)
    suppression_keys = {r['identifier'].lower() for r in store.rows('SELECT identifier FROM suppressions')}
    legacy_names = {r['username'].lower() for r in store.rows('SELECT username FROM legacy_identities')}
    tracking_by_user = {r['github_id']: r for r in store.rows("SELECT * FROM tracking WHERE campaign_id='zynd-gtm-2027'")}
    result = []
    for record in records:
        profile = json.loads(record['profile'] or '{}')
        assessment = json.loads(record['assessment'])
        evidence = evidence_by_user[record['github_id']]
        contacts = contacts_by_user[record['github_id']]
        repos = {e['repo_id']: repo_data[e['repo_id']] for e in evidence if e['repo_id'] in repo_data}
        suppressed = ('github:'+str(record['github_id'])) in suppression_keys or ('username:'+record['username'].lower()) in suppression_keys
        emails = [c for c in contacts if c['kind'] == 'email']
        suppressed = suppressed or any(c['value'].lower() in suppression_keys for c in emails)
        tracking = tracking_by_user.get(record['github_id'], {})
        values = {
            'github_id': record['github_id'], 'full_name': profile.get('name') or '',
            'github_username': record['username'], 'github_profile_url': profile.get('html_url', 'https://github.com/'+record['username']),
            'public_contact_email': '; '.join(sorted({c['value'] for c in emails})),
            'linkedin_url': '; '.join(sorted({c['value'] for c in contacts if c['kind'] == 'linkedin'
                                              or c['kind'] == 'website' and 'linkedin.com/in/' in c['value'].lower()})),
            'website': profile.get('blog') or '', 'location': profile.get('location') or '',
            'country': assessment.get('country', 'Unknown'), 'country_basis': assessment.get('country_basis', ''),
            'company_or_college': profile.get('company') or '', 'developer_bio': profile.get('bio') or '',
            'repository_name': '; '.join(r['full_name'] for r in repos.values()),
            'repository_url': '; '.join(r['html_url'] for r in repos.values()),
            'project_description': '\n'.join(r.get('description') or '' for r in repos.values()),
            'programming_languages': '; '.join(sorted({r['language'] for r in repos.values() if r.get('language')})),
            'technologies_used': '; '.join(sorted({t for r in repos.values() for t in r.get('topics', [])} | set(assessment.get('technologies', [])))),
            'last_active_date': assessment.get('last_active') or '',
            'discovery_source': '; '.join(sorted({e['relationship']+':'+e['category'] for e in evidence})),
            'evidence_urls': '\n'.join(sorted({e['source_url'] for e in evidence})),
            'contact_source': '\n'.join(sorted({c['source_url'] for c in emails})),
            'contact_preferences': '; '.join(sorted({c['preferences'] for c in contacts})),
            'hackathon_participation_evidence': assessment.get('hackathon_evidence', False),
            'hackathon_mention': assessment.get('hackathon_mention', False),
            'hackathon_confidence': assessment.get('hackathon_confidence', 'none'),
            'audience_category': '; '.join(assessment.get('categories', [])),
            'relevance_score': record['score'], 'priority': record['priority'],
            'score_components': json.dumps(assessment.get('components', {})),
            'score_version': assessment.get('version', ''),
            'student_evidence': assessment.get('student_evidence', False),
            'outreach_eligibility': 'suppressed' if suppressed else 'review_required' if emails and record['score'] >= 25 else 'not_ready',
            'registration_status': tracking.get('registration', 'unknown'),
            'newsletter_subscription_status': tracking.get('newsletter', 'unknown'),
            'date_discovered': record['discovered_at'], 'enriched_at': (record['enriched_at'] or '') if assessment else '',
            'existing_dataset_match': record['username'].lower() in legacy_names,
        }
        result.append(values)
    return result


def safe_cell(value):
    # Untrusted names/README text must not become spreadsheet formulas.
    if isinstance(value, str) and value.lstrip().startswith(('=', '+', '-', '@')):
        return "'"+value
    return value


def csv_bytes(rows):
    out = io.StringIO()
    if rows:
        writer = csv.DictWriter(out, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows({k: safe_cell(v) for k, v in row.items()} for row in rows)
    return out.getvalue().encode('utf-8-sig')


def excel_bytes(rows):
    from openpyxl import Workbook
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    workbook = Workbook(write_only=True)
    sheet = workbook.create_sheet('Developers')
    if rows:
        sheet.append(list(rows[0]))
        overflow = None
        for index, row in enumerate(rows, start=2):
            values = []
            for key, value in row.items():
                if isinstance(value, str):
                    value = ILLEGAL_CHARACTERS_RE.sub('', value)
                    if len(value) > 32000:
                        if overflow is None:
                            overflow = workbook.create_sheet('Long values')
                            overflow.append(['Developer sheet row', 'Field', 'Chunk', 'Text'])
                        for chunk, start in enumerate(range(0, len(value), 32000), start=1):
                            overflow.append([index, key, chunk, safe_cell(value[start:start+32000])])
                        value = value[:1000]+' … [Full value in Long values sheet]'
                values.append(safe_cell(value))
            sheet.append(values)
    out = io.BytesIO()
    workbook.save(out)
    return out.getvalue()


def pilot_report(store, run_id):
    rows = export_rows(store, run_id)
    enriched = [r for r in rows if r['enriched_at']]
    qualified = [r for r in enriched if r['relevance_score'] >= 25]
    stats = store.stats(run_id)
    from collections import Counter
    rate = len(enriched)/(stats['active_seconds']/3600) if stats['active_seconds'] else 0
    requests_per_profile = stats['request_count']/len(enriched) if enriched else 0
    qualification_rate = len(qualified)/len(enriched) if enriched else 0
    from datetime import datetime, timezone
    terminal = stats['state'] in ('pilot_complete', 'completed', 'completed_with_errors', 'cancelled')
    end = datetime.fromisoformat(stats['updated_at']) if terminal else datetime.now(timezone.utc)
    wall_hours = max(0, (end-datetime.fromisoformat(stats['created_at'])).total_seconds()/3600)
    return {
        'run_id': run_id, 'state': stats['state'], 'total_candidate_appearances': stats['candidate_attempts'],
        'unique_candidates': len(rows), 'enriched_profiles': len(enriched), 'unique_qualified': len(qualified),
        'published_email_profiles': sum(bool(r['public_contact_email']) for r in enriched),
        'qualified_with_published_email': sum(bool(r['public_contact_email']) for r in qualified),
        'website_profiles': sum(bool(r['website']) for r in enriched),
        'linkedin_profiles': sum(bool(r['linkedin_url']) for r in enriched),
        'countries': dict(Counter(r['country'] for r in enriched)),
        'qualified_countries': dict(Counter(r['country'] for r in qualified)),
        'hackathon_project_submission_evidence': sum(bool(r['hackathon_participation_evidence']) for r in enriched),
        'hackathon_mentions': sum(bool(r['hackathon_mention']) for r in enriched),
        'student_evidence_profiles': sum(bool(r['student_evidence']) for r in enriched),
        'priorities': dict(Counter(r['priority'] for r in enriched)),
        'audiences': dict(Counter(c for r in qualified for c in r['audience_category'].split('; ') if c)),
        'duplicate_appearances': stats['duplicate_count'],
        'duplicate_rate': stats['duplicate_count']/stats['candidate_attempts'] if stats['candidate_attempts'] else 0,
        'api_requests': stats['request_count'], 'cache_hits': stats['cache_hits'],
        'http_statuses': {str(r['status']): r['n'] for r in store.rows('SELECT status,count(*) n FROM api_log WHERE run_id=? GROUP BY status', (run_id,))},
        'active_processing_hours': stats['active_seconds']/3600,
        'wall_clock_hours': wall_hours,
        'enriched_profiles_per_wall_hour': len(enriched)/wall_hours if wall_hours else 0,
        'enriched_profiles_per_active_hour': rate,
        'requests_per_enriched_profile': requests_per_profile,
        'qualification_rate': qualification_rate,
        'projected_requests_for_50000_qualified': round(50000*requests_per_profile/qualification_rate) if qualification_rate else None,
        'projected_active_hours_for_50000_qualified': 50000/(rate*qualification_rate) if rate and qualification_rate else None,
        'projected_wall_hours_for_50000_qualified': wall_hours*50000/len(qualified) if qualified else None,
        'tasks': stats['tasks'],
        'limitations': ['Projection assumes pilot yield and overlap remain stable; saturation can increase cost.',
                       'Unknown locations are not counted as international.',
                       'Scores and participation are automated inferences, not manual code/event verification.',
                       'Published email is not newsletter consent or automatic outreach permission.'],
    }
