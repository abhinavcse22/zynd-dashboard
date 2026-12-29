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
from .exports import csv_bytes, excel_bytes, export_rows, explorer_rows, filter_rows, pilot_report, substack_csv_bytes
from .privacy import research_rows
from .queries import FAMILIES, build_queries
from .store import Store
from .tracking import import_legacy_rows, import_tracking_rows, index_legacy_sheets
from .worker import default_config, requeue_missing_contacts
from .settings import get_settings, open_store, secret_inventory, SettingsError, with_deployment_context
from .runtime import launch_worker, recover_started_jobs
from .postgres_store import PersistenceError


@st.cache_data(ttl=30, show_spinner=False)
def _cached_runs(backend, db_key, _store):
    return _store.rows('SELECT id,state,created_at FROM runs ORDER BY id DESC')


@st.cache_data(ttl=30, show_spinner=False)
def _cached_master_stats(backend, db_key, _store):
    return _store.master_stats()


@st.cache_data(ttl=30, show_spinner=False)
def _cached_explorer_rows(backend, db_key, run_id, minimum, include_projects, _store):
    return explorer_rows(_store, run_id, minimum, include_projects=include_projects)


def _clear_read_caches():
    _cached_runs.clear()
    _cached_master_stats.clear()
    _cached_explorer_rows.clear()


@st.fragment(run_every=5)
def live_stats(db_path, run_id, backend='sqlite'):
    try:
        settings = get_settings(st.secrets)
        store = open_store(settings, local_path=db_path, backend=backend)
    except (SettingsError, PersistenceError):
        st.error('Persistent growth storage is unavailable. Discovery is stopped safely; no local fallback is used.')
        return
    stats = store.stats(run_id)
    cols = st.columns(4)
    for col, label, value in zip(cols, ['Unique candidates', 'Profiles enriched', 'Qualified (25+)', 'API requests'],
                                 [stats['candidates'], stats['enriched'], stats['qualified'], stats['request_count']]):
        col.metric(label, f'{value:,}' if isinstance(value, int) else value)
    target = json.loads(stats['config'])['target_profiles']
    st.progress(min(1., stats['enriched']/target), text=f"{stats['state']} · target {target:,} profiles")
    st.caption(f"Tasks: {stats['tasks']} · duplicate appearances: {stats['duplicate_count']} · heartbeat: {stats['heartbeat'] or 'not started'}")
    if stats['last_error']:
        st.warning(stats['last_error'])


def render_growth_engine():
    st.header('Hackathon Growth Engine')
    event = event_config()
    st.caption(f"{event['dates']} · {event['format']} · {event['prize_pool']} · Free registration")
    st.link_button('Hackathon registration', event['registration'])
    settings = with_deployment_context(get_settings(st.secrets), st.context.url)
    with st.expander('Connection checks'):
        st.json(secret_inventory(settings))
    try:
        store = open_store(settings, local_path=DEFAULT_DB)
    except (SettingsError, PersistenceError) as exc:
        st.error(str(exc))
        st.info('Use the existing Supabase Postgres database after applying the reviewed growth-only migration. Configure [growth].backend, deployment and database_url. Existing Supabase URL/API-key secrets alone are insufficient.')
        return
    st.caption('Storage: '+('persistent Supabase/Postgres' if store.backend == 'postgres' else 'local SQLite')+'. No messages or production Sheets/CRM writes are sent by discovery.')
    db_cache_key = str(store.path) if store.path else getattr(store, '_dsn', 'postgres')
    runs = _cached_runs(store.backend, db_cache_key, store)
    with st.expander('New discovery run', expanded=not bool(runs)):
        presets = {'Pilot (750 profiles)': (750, 1050, 6000),
                   'Growth (2,000 profiles)': (2000, 3000, 15000),
                   'Scale (10,000 profiles)': (10000, 15000, 60000)}
        preset = st.selectbox('Run size preset', list(presets))
        profile_default, candidate_default, request_default = presets[preset]
        with st.form('growth_create'):
            categories = st.multiselect('Audience categories', list(FAMILIES), default=list(FAMILIES))
            technologies = st.text_input('Additional technologies (comma separated)', '')
            cols = st.columns(4)
            target = cols[0].number_input('Unique profile target', 10, 150000, profile_default, step=50, key='growth_target_'+preset)
            days = cols[1].selectbox('Activity window (days)', [30, 90, 180], index=2)
            budget = cols[2].number_input('Maximum API requests', 100, 600000, request_default, step=100, key='growth_requests_'+preset)
            candidates = cols[3].number_input('Maximum candidates', 10, 250000, candidate_default, step=50, key='growth_candidates_'+preset)
            cols_cfg = st.columns(3)
            repos = cols_cfg[0].number_input('Repositories per query family', 1, 100, 15)
            per_repo = cols_cfg[1].number_input('Maximum candidates per repository', 1, 500, 40)
            user_pages = cols_cfg[2].number_input('User search pages per query', 1, 10, 6)
            include_seed_repos = st.checkbox('Include flagship AI Agent & GTM target repos', value=True)
            prioritize_india = st.checkbox('Prioritize India in research ranking', value=True)
            st.caption('India is ranked first in the explorer; unknown locations are retained. Counts do not imply outreach permission.')
            create = st.form_submit_button('Create run (does not start collection)')
        if create:
            if not categories:
                st.error('Select at least one audience.')
            elif candidates < target:
                st.error('Maximum candidates must be at least the profile target.')
            else:
                queries = build_queries(categories, days, technologies.split(','),
                                        include_seed_repos=include_seed_repos)
                repo_query_count = len([q for q in queries if q.get('kind', 'search') == 'search'])
                seed_count = len([q for q in queries if q.get('kind') == 'repository'])
                config = default_config(target_profiles=int(target), max_candidates=int(candidates),
                                        max_requests=int(budget), activity_days=days, repositories_per_query=int(repos),
                                        max_repositories=max(240, int(repos)*repo_query_count + seed_count),
                                        max_candidates_per_repo=int(per_repo),
                                        user_search_pages=int(user_pages),
                                        prioritize_india=prioritize_india)
                run_id = store.create_run(config, queries)
                _clear_read_caches()
                runs = _cached_runs(store.backend, db_cache_key, store)
                st.success(f'Created run {run_id}. Start it below.')
    if not runs:
        st.info('Create a run to preview its queries and start discovery.')
        return
    run_options = ['all'] + [r['id'] for r in runs]
    run_id = st.selectbox('Discovery run', run_options,
                          format_func=lambda n: 'All Runs (Master Deduplicated)' if n == 'all' else f'Run {n}')
    is_master = run_id == 'all'
    if is_master:
        mstats = _cached_master_stats(store.backend, db_cache_key, store)
        cols = st.columns(4)
        for col, label, value in zip(cols, ['Unique candidates', 'Profiles enriched', 'Qualified (25+)', 'Profiles with email'],
                                     [mstats['candidates'], mstats['enriched'], mstats['qualified'], mstats['email_profiles']]):
            col.metric(label, f'{value:,}' if isinstance(value, int) else value)
        states = " · ".join(f"{count} {str(state).replace('_', ' ')}"
                            for state, count in mstats['run_states'].items())
        st.caption(f"Across {mstats['total_runs']} runs · {mstats['qualified_with_email']:,} qualified with email · {mstats['request_count']:,} API requests")
        if states:
            st.caption(states)
        run_config_key = 'all'
    else:
        run = store.run(run_id)
        run_config_key = run['config']
        if run['state'] in ('paused', 'pilot_complete', 'completed', 'completed_with_errors'):
            with st.expander('Raise existing run limits (does not start workers)'):
                config = json.loads(run['config'])
                with st.form(f'growth_limits_{run_id}'):
                    cols = st.columns(3)
                    raised_target = cols[0].number_input('New profile target', config['target_profiles'],
                        max(150000, config['target_profiles']), config['target_profiles'])
                    raised_candidates = cols[1].number_input('New candidate limit', config['max_candidates'],
                        max(250000, config['max_candidates']), config['max_candidates'])
                    raised_requests = cols[2].number_input('New API request limit', config['max_requests'],
                        max(600000, config['max_requests']), config['max_requests'])
                    save_limits = st.form_submit_button('Save raised limits')
                st.caption('Limits only increase. Saved pending work is preserved; Start / Resume remains a separate action. Existing query plans and repository caps are unchanged.')
                if save_limits:
                    try:
                        store.update_run_limits(run_id, target_profiles=int(raised_target),
                            max_candidates=int(raised_candidates), max_requests=int(raised_requests))
                        run = store.run(run_id)
                        run_config_key = run['config']
                        _clear_read_caches()
                        st.success('Limits saved. No worker was started.')
                    except ValueError as exc:
                        st.error(str(exc))
        with st.expander('Query plan and limits'):
            st.json(json.loads(run['config']))
            st.dataframe(store.rows("SELECT kind,task_key,payload,state FROM tasks WHERE run_id=? AND kind IN ('search','user_search','repository') ORDER BY id LIMIT 100", (run_id,)), hide_index=True)
        c1, c2, c3 = st.columns(3)
        if c1.button('Start / Resume', key='growth_resume'):
            try:
                started = launch_worker(store, run_id, settings)
                _clear_read_caches()
                st.info('Worker started independently of this tab.' if started else 'Worker already active; wait for pause acknowledgement before resuming.')
            except Exception as exc:
                st.error(str(exc) if isinstance(exc, RuntimeError) else 'Worker could not start; check local configuration.')
        if c2.button('Pause', key='growth_pause'):
            store.set_state(run_id, 'paused')
            _clear_read_caches()
            st.info('Pause requested; the current request finishes and unfinished work remains resumable.')
        if c3.button('Cancel', key='growth_cancel'):
            store.set_state(run_id, 'cancelled')
            _clear_read_caches()
            st.info('Run cancelled; saved records remain available.')
        if st.button('Re-enrich Missing Contacts for Qualified Leads', key='growth_reenrich_contacts'):
            requeued = requeue_missing_contacts(store, run_id, min_score=25)
            _clear_read_caches()
            if requeued:
                st.success(f'Re-queued {requeued} qualified developer profile(s) missing an email contact (attempts reset to 0). Click Start / Resume to run enrichment.')
            else:
                st.info('No qualified enriched developers are missing an email contact in this run.')
        live_stats(str(store.path) if store.path else None, run_id, store.backend)
    st.subheader('Developer explorer')
    cols = st.columns(3)
    minimum = cols[0].selectbox('Minimum relevance', [0, 25, 50, 75], index=1)
    location = cols[1].selectbox('Location', ['All', 'India', 'Known international', 'Unknown'])
    audience = cols[2].selectbox('Audience', ['All']+list(FAMILIES))
    cols = st.columns(3)
    region = cols[0].selectbox('Region', ['All', 'Delhi NCR', 'India (All)', 'International', 'Unknown'])
    channel = cols[1].selectbox('Contact Channel', ['All', 'Has Email', 'Social Only', 'No Contact'])
    ecosystem = cols[2].text_input('Ecosystem keyword search', '')
    filters = dict(minimum=minimum, location=location, audience=audience,
                   region=region, channel=channel, ecosystem=ecosystem)
    rows = filter_rows(
        _cached_explorer_rows(store.backend, db_cache_key, run_id, minimum, bool(ecosystem.strip()), store),
        **filters,
    )
    display_columns = ('github_username', 'full_name', 'github_profile_url', 'relevance_score',
                       'priority', 'priority_score', 'region_segment', 'contact_channel',
                       'country', 'audience_category', 'last_active_date')
    st.dataframe(research_rows([{key: row[key] for key in display_columns} for row in rows[:200]]),
                 hide_index=True, width='stretch',
                 column_config={
                     'github_username': 'Username', 'full_name': 'Name',
                     'github_profile_url': st.column_config.LinkColumn('GitHub', display_text='Profile ↗'),
                     'relevance_score': 'Relevance', 'priority': 'Priority',
                     'priority_score': 'Priority score', 'region_segment': 'Region',
                     'contact_channel': 'Channel', 'country': 'Country',
                     'audience_category': 'Audience', 'last_active_date': 'Last active',
                 })
    st.caption('Region is inferred from published profile context. Regional ranking adds Delhi NCR +10 / other India +5 when enabled, capped at 100; technical qualification is unchanged. Social Only includes public websites. Has Email describes research metadata, not verification or consent.')
    st.caption(f'Matching developers: {len(rows):,} (showing up to 200). Exports include the selected filters across the full selection.')
    export_modes = ['Sanitized Research Export']
    is_authenticated = bool(st.session_state.get('password_correct', False))
    if is_authenticated:
        export_modes.append('Full Outreach Export (Include Public Contacts)')
    export_mode = st.radio('Operator Export Mode', export_modes, index=0, horizontal=True,
                           key='growth_operator_export_mode')
    include_contacts = is_authenticated and export_mode == 'Full Outreach Export (Include Public Contacts)'
    if st.button('Prepare filtered CSV / Excel exports and report'):
        all_rows = export_rows(store, run_id)
        filtered = filter_rows(all_rows, **filters)
        st.session_state['growth_research_export_v4'] = (run_id, minimum, location, audience, region, channel, ecosystem,
            export_mode, run_config_key,
            csv_bytes(filtered, include_contacts=include_contacts),
            excel_bytes(filtered, include_contacts=include_contacts),
            pilot_report(store, run_id),
            substack_csv_bytes(filtered) if include_contacts else b'')
    if include_contacts:
        st.caption('Full Outreach Export includes published contact emails, sources, LinkedIn URLs, and websites with formula-injection escaping active. Suppressed rows remain flagged in outreach_eligibility; newsletter enrollment still requires verified opt-in.')
    else:
        st.caption('Research exports withhold email and phone contacts. Newsletter enrollment requires a separate verified opt-in.')
    prepared = st.session_state.get('growth_research_export_v4')
    if prepared and prepared[:9] == (run_id, minimum, location, audience, region, channel, ecosystem, export_mode, run_config_key):
        prefix = 'zynd-outreach' if include_contacts else 'zynd-growth'
        st.download_button('Download CSV', prepared[9], f'{prefix}-{run_id}.csv', 'text/csv')
        st.download_button('Download Excel', prepared[10], f'{prefix}-{run_id}.xlsx', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        if include_contacts and len(prepared) > 12:
            st.download_button('Download Substack-Ready CSV (Clean Personal Emails)', prepared[12],
                               f'zynd-substack-{run_id}.csv', 'text/csv')
        st.json(prepared[11])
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
