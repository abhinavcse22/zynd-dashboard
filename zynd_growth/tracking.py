"""Explicit local imports only; newsletter consent is separate from registration."""
import re
from .config import utcnow


def import_legacy_rows(store, rows, source):
    count = 0
    with store.transaction() as db:
        for row in rows:
            username = next((str(row.get(k) or '').strip() for k in
                             ('github_username', 'Username', 'Builder Name', 'Developer') if row.get(k)), '')
            if not username:
                text = ' '.join(str(v) for v in row.values())
                found = re.search(r'https?://github\.com/([A-Za-z0-9-]+)(?:[/\s]|$)', text)
                username = found.group(1) if found else ''
            if re.fullmatch(r'[A-Za-z0-9-]{1,39}', username):
                count += db.execute('INSERT OR IGNORE INTO legacy_identities VALUES(?,?)', (username, source)).rowcount
                status = str(row.get('Status') or row.get('outreach_status') or '').lower()
                if any(t in status for t in ('do not contact', 'not interested', 'unsubscribe', 'bounce')):
                    db.execute('INSERT OR REPLACE INTO suppressions VALUES(?,?,?)',
                               ('username:'+username, 'Legacy suppression: '+source, utcnow()))
                    for key in ('Email', 'public_email'):
                        if row.get(key):
                            db.execute('INSERT OR REPLACE INTO suppressions VALUES(?,?,?)',
                                       (row[key], 'Legacy suppression: '+source, utcnow()))
    return count


def index_legacy_sheets(store, secret_config, spreadsheet_id):
    """Read-only credential scope and reads only. Never invoke legacy dual writers."""
    import gspread
    from google.oauth2.service_account import Credentials
    creds = Credentials.from_service_account_info(dict(secret_config['gcp_service_account']),
               scopes=['https://www.googleapis.com/auth/spreadsheets.readonly'])
    book = gspread.authorize(creds).open_by_key(spreadsheet_id)
    allowed = {'GitHub Leads', 'Fork Sniper Leads', 'github_stargazer_leads',
               'Issue Leads', 'Contributor Leads', 'Hackathon Leads'}
    result = {}
    for sheet in book.worksheets():
        if sheet.title in allowed:
            result[sheet.title] = import_legacy_rows(store, sheet.get_all_records(), 'Sheets:'+sheet.title)
    return result


def import_tracking_rows(store, rows, campaign='zynd-gtm-2027'):
    allowed = {'unknown', 'requested', 'pending_approval', 'approved', 'registered', 'cancelled', 'attended'}
    count = 0
    with store.transaction() as db:
        for row in rows:
            # Never match by a person's name. Require an explicitly supplied GitHub identity.
            user = db.execute('SELECT github_id FROM developers WHERE username=?', (row.get('github_username', ''),)).fetchone()
            if not user:
                continue
            existing = db.execute('SELECT registration FROM tracking WHERE github_id=? AND campaign_id=?',
                                  (user['github_id'], campaign)).fetchone()
            registration = row.get('registration_status') or (existing['registration'] if existing else 'unknown')
            if registration not in allowed:
                raise ValueError('Invalid registration status')
            newsletter = row.get('newsletter_subscription_status', 'unknown')
            if newsletter not in ('unknown', 'subscribed', 'unsubscribed'):
                raise ValueError('Invalid newsletter status')
            if newsletter != 'unknown' and not all(row.get(k) for k in ('consent_source_url', 'consent_wording', 'consent_timestamp')):
                raise ValueError('Newsletter changes require consent source, wording and timestamp')
            db.execute('INSERT INTO tracking(github_id,campaign_id,registration) VALUES(?,?,?) '
                       'ON CONFLICT(github_id,campaign_id) DO UPDATE SET registration=excluded.registration',
                       (user['github_id'], campaign, registration))
            if newsletter != 'unknown':
                db.execute('UPDATE tracking SET newsletter=? WHERE github_id=? AND campaign_id=?', (newsletter, user['github_id'], campaign))
                db.execute('INSERT INTO consent_events(github_id,campaign_id,scope,state,source_url,wording,observed_at) VALUES(?,?,?,?,?,?,?)',
                           (user['github_id'], campaign, 'newsletter', newsletter, row['consent_source_url'],
                            row['consent_wording'], row['consent_timestamp']))
            count += 1
    return count
