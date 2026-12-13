"""The new section is imported only when selected in the existing dashboard."""
import csv
import io
import json
import os
import subprocess
import sys
from pathlib import Path
import streamlit as st
from .config import DEFAULT_DB, ROOT, event_config, load_token
from .exports import csv_bytes, excel_bytes, export_rows, pilot_report
from .queries import FAMILIES, build_queries
from .store import Store
from .tracking import import_legacy_rows, import_tracking_rows, index_legacy_sheets
from .worker import default_config
from .settings import get_settings, open_store, secret_inventory, SettingsError, with_deployment_context
from .runtime import launch_worker, recover_started_jobs
from .postgres_store import PersistenceError


@st.fragment(run_every=5)
def live_stats(db_path, run_id, backend='sqlite'):
    try:
        settings = get_settings(st.secrets)
        store = open_store(settings, local_path=db_path, backend=backend)
        if backend == 'postgres':
            recover_started_jobs(settings)
    except (SettingsError, PersistenceError):
        st.error('Persistent growth storage is unavailable. Discovery is stopped safely; no local fallback is used.')
        return
    stats = store.stats(run_id)
    cols = st.columns(4)
    for col, label, value in zip(cols, ['Unique candidates', 'Profiles enriched', 'Qualified (25+)', 'API requests'],
                                 [stats['candidates'], stats['enriched'], stats['qualified'], stats['request_count']]):
        col.metric(label, value)
    target = json.loads(stats['config'])['target_profiles']
    st.progress(min(1., stats['enriched']/target), text=f"{stats['state']} · target {target:,} profiles")
    st.caption(f"Tasks: {stats['tasks']} · duplicate appearances: {stats['duplicate_count']} · heartbeat: {stats['heartbeat'] or 'not started'}")
    if stats['last_error']:
        st.warning(stats['last_error'])


def render_growth_engine():
    st.header('Hackathon Growth Engine')
    event = event_config()
    st.write(f"{event['dates']} · {event['format']} · {event['prize_pool']} · Free registration")
    st.link_button('Hackathon registration', event['registration'])
    settings = with_deployment_context(get_settings(st.secrets), st.context.url)
    with st.expander('Configuration readiness (no secret values)'):
        st.json(secret_inventory(settings))
    try:
        store = open_store(settings, local_path=DEFAULT_DB)
    except (SettingsError, PersistenceError) as exc:
        st.error(str(exc))
        st.info('Use the existing Supabase Postgres database after applying the reviewed growth-only migration. Configure [growth].backend, deployment and database_url. Existing Supabase URL/API-key secrets alone are insufficient.')
        return
    st.caption('Storage: '+('persistent Supabase/Postgres' if store.backend == 'postgres' else 'local SQLite')+'. No messages or production Sheets/CRM writes are sent by discovery.')
    with st.expander('Create a bounded discovery run', expanded=not bool(store.rows('SELECT id FROM runs LIMIT 1'))):
        with st.form('growth_create'):
            categories = st.multiselect('Audience categories', list(FAMILIES), default=list(FAMILIES))
            technologies = st.text_input('Additional technologies (comma separated)', '')
            cols = st.columns(3)
            target = cols[0].number_input('Unique profile target', 10, 50000, 750, step=50)
            days = cols[1].selectbox('Activity window (days)', [30, 90, 180], index=2)
            budget = cols[2].number_input('Maximum API requests', 100, 500000, 6000, step=100)
            repos = st.number_input('Repositories per query family', 1, 1000, 10)
            st.caption('India is ranked first in the explorer; unknown locations are retained. Counts do not imply outreach permission.')
            create = st.form_submit_button('Create run (does not start collection)')
        if create:
            if not categories:
                st.error('Select at least one audience.')
            else:
                config = default_config(target_profiles=int(target), max_candidates=max(int(target), int(target*1.35)),
                                        max_requests=int(budget), activity_days=days, repositories_per_query=int(repos),
                                        max_repositories=max(240, int(repos)*len(build_queries(categories))))
                run_id = store.create_run(config, build_queries(categories, days, technologies.split(',')))
                st.success(f'Created run {run_id}. Start it below.')
    runs = store.rows('SELECT id,state,created_at FROM runs ORDER BY id DESC')
    if not runs:
        st.info('Create a run to preview its queries and start discovery.')
        return
    run_id = st.selectbox('Discovery run', [r['id'] for r in runs], format_func=lambda n: f'Run {n}')
    run = store.run(run_id)
    with st.expander('Query plan and limits'):
        st.json(json.loads(run['config']))
        st.dataframe(store.rows("SELECT task_key,payload,state FROM tasks WHERE run_id=? AND kind='search' ORDER BY id LIMIT 100", (run_id,)), hide_index=True)
    c1, c2, c3 = st.columns(3)
    if c1.button('Start / Resume', key='growth_resume'):
        try:
            started = launch_worker(store, run_id, settings)
            st.info('Worker started independently of this tab.' if started else 'Worker already active; wait for pause acknowledgement before resuming.')
        except Exception as exc:
            st.error(str(exc) if isinstance(exc, RuntimeError) else 'Worker could not start; check local configuration.')
    if c2.button('Pause', key='growth_pause'):
        store.set_state(run_id, 'paused')
        st.info('Pause requested; the current request finishes and unfinished work remains resumable.')
    if c3.button('Cancel', key='growth_cancel'):
        store.set_state(run_id, 'cancelled')
        st.info('Run cancelled; saved records remain available.')
    live_stats(str(store.path) if store.path else None, run_id, store.backend)
    st.subheader('Developer explorer')
    cols = st.columns(3)
    minimum = cols[0].selectbox('Minimum relevance', [0, 25, 50, 75], index=1)
    location = cols[1].selectbox('Location', ['All', 'India', 'Known international', 'Unknown'])
    audience = cols[2].selectbox('Audience', ['All']+list(FAMILIES))
    rows = store.rows('''SELECT d.username,json_extract(d.profile,'$.name') name,
      json_extract(d.profile,'$.html_url') profile_url,rd.score,rd.priority,
      json_extract(rd.assessment,'$.country') country,
      json_extract(rd.assessment,'$.categories') categories,
      json_extract(rd.assessment,'$.last_active') last_active
      FROM run_developers rd JOIN developers d USING(github_id)
      WHERE rd.run_id=? AND rd.score>=?
      AND (?='All' OR (?='India' AND json_extract(rd.assessment,'$.country')='India')
        OR (?='Known international' AND json_extract(rd.assessment,'$.country') NOT IN ('India','Unknown'))
        OR (?='Unknown' AND json_extract(rd.assessment,'$.country')='Unknown'))
      AND (?='All' OR EXISTS(SELECT 1 FROM json_each(rd.assessment,'$.categories') WHERE value=?))
      ORDER BY (json_extract(rd.assessment,'$.country')='India') DESC,rd.score DESC,d.username LIMIT 200''',
                      (run_id, minimum, location, location, location, location, audience, audience))
    st.dataframe(rows, hide_index=True, width='stretch')
    st.caption('Showing up to 200 records. Exports include the selected filters across the full run.')
    if st.button('Prepare filtered CSV / Excel exports and report'):
        all_rows = export_rows(store, run_id)
        filtered = [r for r in all_rows if r['relevance_score'] >= minimum
                    and (location == 'All' or location == r['country'] or location == 'Known international' and r['country'] not in ('India', 'Unknown'))
                    and (audience == 'All' or audience in r['audience_category'].split('; '))]
        st.session_state['growth_export'] = (run_id, minimum, location, audience, csv_bytes(filtered), excel_bytes(filtered), pilot_report(store, run_id))
    prepared = st.session_state.get('growth_export')
    if prepared and prepared[:4] == (run_id, minimum, location, audience):
        st.download_button('Download CSV', prepared[4], f'zynd-growth-{run_id}.csv', 'text/csv')
        st.download_button('Download Excel', prepared[5], f'zynd-growth-{run_id}.xlsx', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        st.json(prepared[6])
    with st.expander('Read-only legacy dataset import / local registration tracking'):
        st.caption('Import existing CSV exports to identify overlap. Registration and consent imports change only this local discovery database.')
        legacy = st.file_uploader('Existing dataset CSV', type='csv', key='growth_legacy_file')
        if legacy and st.button('Index legacy identities locally'):
            rows = list(csv.DictReader(io.StringIO(legacy.getvalue().decode('utf-8-sig'))))
            st.success(f"Indexed {import_legacy_rows(store, rows, legacy.name)} identities.")
        spreadsheet_id = st.text_input('Existing spreadsheet ID (optional, read-only indexing)')
        if spreadsheet_id and st.button('Read legacy Sheets identities into local index'):
            try:
                st.json(index_legacy_sheets(store, st.secrets, spreadsheet_id))
            except Exception:
                st.error('Read-only import failed. Check the spreadsheet ID and service-account access; no production records were changed.')
        tracking = st.file_uploader('Registration / explicit consent CSV', type='csv', key='growth_tracking_file')
        st.caption('Required: github_username, registration_status. Newsletter changes additionally require consent_source_url, consent_wording and consent_timestamp.')
        if tracking and st.button('Import tracking into local SQLite'):
            try:
                count = import_tracking_rows(store, list(csv.DictReader(io.StringIO(tracking.getvalue().decode('utf-8-sig')))))
                st.success(f'Updated {count} matched records locally. No newsletter enrollment was sent.')
            except ValueError as exc:
                st.error(str(exc))
