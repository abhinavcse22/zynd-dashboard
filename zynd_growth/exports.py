import csv
import io
import json
from .privacy import research_rows
from .scoring import region_segment, regional_priority


def _is_master(run_id):
    return run_id is None or run_id == 'all'


def contact_channel(contacts):
    kinds = {
        str(contact['kind']).strip().lower()
        for contact in contacts
        if contact.get('kind') and (contact['value'].strip() if isinstance(contact.get('value'), str) else contact.get('value', True))
    }
    if 'email' in kinds:
        return 'email'
    return 'social_only' if kinds & {'social', 'linkedin', 'website'} else 'none'


def segment_fields(profile, score, prioritize_india):
    segment = region_segment(profile)
    priority_score, bonus = regional_priority(score, segment, prioritize_india, profile.get('location') or '')
    return {'region_segment': segment, 'priority_score': priority_score,
            'regional_priority_bonus': bonus}


def filter_rows(rows, minimum=25, location='All', audience='All', region='All',
                channel='All', ecosystem=''):
    regions = {'Delhi NCR': {'delhi_ncr'}, 'India (All)': {'delhi_ncr', 'india_other'},
               'International': {'international'}, 'Unknown': {'unknown'}}
    channels = {'Has Email': 'email', 'Social Only': 'social_only', 'No Contact': 'none'}
    keyword = ecosystem.strip().casefold()
    result = [row for row in rows if row['relevance_score'] >= minimum
              and (location == 'All' or location == row['country']
                   or location == 'Known international' and row['country'] not in ('India', 'Unknown'))
              and (audience == 'All' or audience in row['audience_category'].split('; '))
              and (region == 'All' or row['region_segment'] in regions.get(region, set()))
              and (channel == 'All' or row['contact_channel'] == channels.get(channel, channel))
              and (not keyword or keyword in ' '.join(str(row.get(key) or '') for key in
                   ('technologies_used', 'repository_name', 'project_description')).casefold())]
    return sorted(result, key=lambda row: (-row['priority_score'], -row['relevance_score'], row['github_username'].casefold()))


def explorer_rows(store, run_id, minimum=25, include_projects=False):
    """Bulk explorer projection on a single DB connection; avoids N+1 queries and unneeded low-score rows."""
    from collections import defaultdict
    master = _is_master(run_id)
    kinds = defaultdict(list)
    projects = defaultdict(list)
    with store.connect() as db:
        default_prioritize = True
        if master:
            records = store._list_master_developers(db, min_score=minimum)
            contact_rows = db.execute(
                '''SELECT DISTINCT c.github_id, LOWER(c.kind) AS kind
                   FROM contacts c
                   WHERE trim(c.value)!=''
                     AND EXISTS (SELECT 1 FROM run_developers rd WHERE rd.github_id=c.github_id AND rd.score>=?)''',
                (minimum,),
            ).fetchall()
            if include_projects:
                evidence_rows = db.execute(
                    '''SELECT DISTINCT e.github_id, r.github_id AS repo_id, r.data
                       FROM evidence e
                       JOIN repositories r ON r.github_id=e.repo_id
                       WHERE EXISTS (SELECT 1 FROM run_developers rd WHERE rd.github_id=e.github_id AND rd.score>=?)''',
                    (minimum,),
                ).fetchall()
            else:
                evidence_rows = ()
        else:
            run_row = db.execute('SELECT config FROM runs WHERE id=?', (run_id,)).fetchone()
            if not run_row:
                raise ValueError('Unknown run')
            default_prioritize = json.loads(run_row['config']).get('prioritize_india', True)
            records = [dict(r) for r in db.execute(
                '''SELECT d.github_id,d.username,d.profile,rd.score,rd.priority,rd.assessment
                   FROM developers d JOIN run_developers rd USING(github_id)
                   WHERE rd.run_id=? AND rd.score>=?''',
                (run_id, minimum),
            ).fetchall()]
            contact_rows = db.execute(
                '''SELECT DISTINCT c.github_id, LOWER(c.kind) AS kind
                   FROM contacts c
                   JOIN run_developers rd USING(github_id)
                   WHERE rd.run_id=? AND rd.score>=? AND trim(c.value)!='' ''',
                (run_id, minimum),
            ).fetchall()
            if include_projects:
                evidence_rows = db.execute(
                    '''SELECT DISTINCT e.github_id, r.github_id AS repo_id, r.data
                       FROM evidence e
                       JOIN repositories r ON r.github_id=e.repo_id
                       JOIN run_developers rd ON rd.run_id=e.run_id AND rd.github_id=e.github_id
                       WHERE e.run_id=? AND rd.score>=?''',
                    (run_id, minimum),
                ).fetchall()
            else:
                evidence_rows = ()
    for contact in contact_rows:
        kinds[contact['github_id']].append(dict(contact))
    if include_projects:
        repo_data = {}
        for row in evidence_rows:
            rid = row['repo_id']
            if rid not in repo_data:
                repo_data[rid] = json.loads(row['data'])
            projects[row['github_id']].append(repo_data[rid])
    result = []
    for row in records:
        profile, assessment = json.loads(row['profile'] or '{}'), json.loads(row['assessment'] or '{}')
        repos = projects[row['github_id']]
        prioritize = row.get('prioritize_india', default_prioritize)
        result.append({
            'github_username': row['username'], 'full_name': profile.get('name') or '',
            'github_profile_url': profile.get('html_url', 'https://github.com/'+row['username']),
            'relevance_score': row['score'], 'priority': row['priority'],
            'country': assessment.get('country', 'Unknown'),
            'audience_category': '; '.join(assessment.get('categories', [])),
            'last_active_date': assessment.get('last_active') or '',
            'technologies_used': '; '.join(sorted({topic for repo in repos for topic in repo.get('topics', [])}
                                                 | set(assessment.get('technologies', [])))),
            'repository_name': '; '.join(repo['full_name'] for repo in repos),
            'project_description': '\n'.join(repo.get('description') or '' for repo in repos),
            'contact_channel': contact_channel(kinds[row['github_id']]),
            **segment_fields(profile, row['score'], prioritize),
        })
    return result


def export_rows(store, run_id):
    from collections import defaultdict
    master = _is_master(run_id)
    with store.connect() as db:
        if master:
            records = store._list_master_developers(db, min_score=0)
            evidence_rows = [dict(r) for r in db.execute('SELECT * FROM evidence').fetchall()]
            repo_rows = [dict(r) for r in db.execute(
                'SELECT r.github_id,r.data FROM repositories r WHERE EXISTS(SELECT 1 FROM evidence e WHERE e.repo_id=r.github_id)').fetchall()]
            contact_rows = [dict(r) for r in db.execute('SELECT * FROM contacts').fetchall()]
            default_prioritize = True
        else:
            run_row = db.execute('SELECT config FROM runs WHERE id=?', (run_id,)).fetchone()
            if not run_row:
                raise ValueError('Unknown run')
            default_prioritize = json.loads(run_row['config']).get('prioritize_india', True)
            records = [dict(r) for r in db.execute(
                '''SELECT d.*,rd.score,rd.priority,rd.assessment FROM developers d
                   JOIN run_developers rd USING(github_id) WHERE rd.run_id=? ORDER BY rd.score DESC,d.username''',
                (run_id,)).fetchall()]
            evidence_rows = [dict(r) for r in db.execute('SELECT * FROM evidence WHERE run_id=?', (run_id,)).fetchall()]
            repo_rows = [dict(r) for r in db.execute(
                '''SELECT r.github_id,r.data
                   FROM repositories r WHERE EXISTS(SELECT 1 FROM evidence e WHERE e.repo_id=r.github_id AND e.run_id=?)''',
                (run_id,)).fetchall()]
            contact_rows = [dict(r) for r in db.execute(
                'SELECT c.* FROM contacts c JOIN run_developers rd USING(github_id) WHERE rd.run_id=?',
                (run_id,)).fetchall()]
        suppression_keys = {r['identifier'].lower() for r in db.execute('SELECT identifier FROM suppressions').fetchall()}
        legacy_names = {r['username'].lower() for r in db.execute('SELECT username FROM legacy_identities').fetchall()}
        tracking_by_user = {r['github_id']: dict(r) for r in db.execute("SELECT * FROM tracking WHERE campaign_id='zynd-gtm-2027'").fetchall()}
    evidence_by_user, contacts_by_user = defaultdict(list), defaultdict(list)
    for e in evidence_rows:
        evidence_by_user[e['github_id']].append(e)
    repo_data = {r['github_id']: json.loads(r['data']) for r in repo_rows}
    for c in contact_rows:
        contacts_by_user[c['github_id']].append(c)
    result = []
    for record in records:
        profile = json.loads(record['profile'] or '{}')
        assessment = json.loads(record['assessment'] or '{}')
        evidence = evidence_by_user[record['github_id']]
        contacts = contacts_by_user[record['github_id']]
        repos = {e['repo_id']: repo_data[e['repo_id']] for e in evidence if e['repo_id'] in repo_data}
        suppressed = ('github:'+str(record['github_id'])) in suppression_keys or ('username:'+record['username'].lower()) in suppression_keys
        emails = [c for c in contacts if str(c['kind']).strip().lower() == 'email' and str(c.get('value') or '').strip()]
        suppressed = suppressed or any(c['value'].lower() in suppression_keys for c in emails)
        tracking = tracking_by_user.get(record['github_id'], {})
        prioritize = record.get('prioritize_india', default_prioritize)
        values = {
            'github_id': record['github_id'], 'full_name': profile.get('name') or '',
            'github_username': record['username'], 'github_profile_url': profile.get('html_url', 'https://github.com/'+record['username']),
            'public_contact_email': '; '.join(sorted({c['value'] for c in emails})),
            'linkedin_url': '; '.join(sorted({c['value'] for c in contacts if str(c['kind']).strip().lower() == 'linkedin'
                                              or str(c['kind']).strip().lower() == 'website' and 'linkedin.com/in/' in str(c['value']).lower()})),
            'website': profile.get('blog') or '', 'location': profile.get('location') or '',
            'country': assessment.get('country', 'Unknown'), 'country_basis': assessment.get('country_basis', ''),
            **segment_fields(profile, record['score'], prioritize),
            'contact_channel': contact_channel(contacts),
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


def csv_bytes(rows, include_contacts=False):
    if not include_contacts:
        rows = research_rows(rows)
    out = io.StringIO()
    if rows:
        writer = csv.DictWriter(out, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows({k: safe_cell(v) for k, v in row.items()} for row in rows)
    return out.getvalue().encode('utf-8-sig')


def substack_csv_bytes(rows):
    """Export deduplicated, Substack-safe personal emails for the filtered cohort."""
    from .worker import normalize_public_email
    best_by_email = {}
    for row in rows:
        if row.get('outreach_eligibility') == 'suppressed':
            continue
        score = int(row.get('relevance_score') or 0)
        for raw in str(row.get('public_contact_email') or '').split(';'):
            email = normalize_public_email(raw)
            if not email:
                continue
            existing = best_by_email.get(email)
            if existing is None or score > existing[0]:
                best_by_email[email] = (score, {
                    'Email': email,
                    'Name': row.get('full_name') or '',
                    'GitHub': row.get('github_username') or '',
                    'Region': row.get('region_segment') or '',
                    'Score': score,
                    'Top Stack': row.get('technologies_used') or '',
                })
    out = io.StringIO()
    fieldnames = ['Email', 'Name', 'GitHub', 'Region', 'Score', 'Top Stack']
    writer = csv.DictWriter(out, fieldnames=fieldnames)
    writer.writeheader()
    ordered = [item for _, item in sorted(best_by_email.values(), key=lambda pair: (-pair[0], pair[1]['Email']))]
    writer.writerows({k: safe_cell(v) for k, v in item.items()} for item in ordered)
    return out.getvalue().encode('utf-8-sig')


def excel_bytes(rows, include_contacts=False):
    if not include_contacts:
        rows = research_rows(rows)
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
    from collections import Counter
    if _is_master(run_id):
        rows = export_rows(store, 'all')
        enriched = [r for r in rows if r['enriched_at']]
        qualified = [r for r in enriched if r['relevance_score'] >= 25]
        stats = store.master_stats()
        return {
            'run_id': 'all', 'state': 'master_deduplicated', 'total_runs': stats['total_runs'],
            'run_states': stats['run_states'],
            'total_candidate_appearances': stats['candidate_attempts'],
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
            'api_requests': stats['request_count'], 'cache_hits': stats['cache_hits'],
            'http_statuses': {str(r['status']): r['n'] for r in store.rows('SELECT status,count(*) n FROM api_log GROUP BY status')},
            'active_processing_hours': stats['active_seconds']/3600,
        }
    rows = export_rows(store, run_id)
    enriched = [r for r in rows if r['enriched_at']]
    qualified = [r for r in enriched if r['relevance_score'] >= 25]
    stats = store.stats(run_id)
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
