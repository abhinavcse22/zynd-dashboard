import streamlit as st
import pandas as pd
import urllib.parse
import gspread
from oauth2client.service_account import ServiceAccountCredentials
import plotly.express as px
import math 
import requests
import hmac
from zynd_growth.settings import get_settings, SettingsError, with_deployment_context

# --- SETTINGS & THEME ---
st.set_page_config(page_title="Zynd · Workspace", page_icon="⚡", layout="wide", initial_sidebar_state="expanded")

from html import escape

# The theme owns colors. Local rules handle spacing and the custom worksheet grid.
st.markdown('''
<style>
[data-testid="stMainBlockContainer"] {padding:4rem 3.5% 3rem;max-width:1580px}
[data-testid="stSidebar"] {border-right:1px solid #8892a429}
[data-testid="stSidebarUserContent"] {padding:1.5rem 1rem}
[data-testid="stSidebar"] [data-testid="stVerticalBlock"] {gap:.32rem}
[data-testid="stSidebar"] button p {font-size:.9rem;font-weight:500}
[data-testid="stSidebar"] [data-testid="stButton"] button {justify-content:flex-start;border:0;background:transparent;color:inherit;min-height:2.2rem}
[data-testid="stSidebar"] [data-testid="stButton"] button:hover {background:#7962df12}
[data-testid="stSidebar"] [data-testid="stButton"] button[kind="primary"] {background:#7962df23;color:var(--st-primary-color,#6049c8)}
.zy-brand {display:flex;align-items:center;gap:.6rem;font-size:1.4rem;font-weight:700;letter-spacing:-.05em;margin:.4rem 0 1.15rem}
.zy-brand span {display:grid;place-items:center;background:#5944bc;color:white;border-radius:9px;width:32px;height:32px;font-size:21px;font-style:italic}
.zy-group {margin:1.2rem .6rem .35rem;font-size:.69rem;text-transform:uppercase;letter-spacing:.105em;font-weight:650;opacity:.7}
.st-key-login_panel {max-width:410px;margin:10vh auto 0;padding:1.8rem!important}
h1,h2,h3,h4 {letter-spacing:-.025em;line-height:1.28!important}
[data-testid="stMain"] h2 {font-size:1.65rem}
[data-testid="stMain"] h3 {font-size:1.14rem}
[data-testid="stMain"] h4 {font-size:1rem}
[data-testid="stMetric"] {border:1px solid #8c97ae40;padding:14px 18px;border-radius:10px;height:100%}
[data-testid="stMetricValue"] {font-size:1.65rem;font-weight:600;letter-spacing:-.035em;font-variant-numeric:tabular-nums}
[data-testid="stMain"] hr {margin:.5rem 0}
[data-testid="stMain"] [role="tablist"] {gap:1.25rem;overflow-x:auto}
[data-testid="stMain"] [role="tab"] {white-space:nowrap}
.zy-grid {overflow:auto;border:1px solid #8c97ae40;border-radius:10px;max-height:65vh}
.zy-grid table {border-collapse:separate;border-spacing:0;width:100%;font-size:13px;line-height:1.5}
.zy-grid :is(th,td) {padding:11px 14px;text-align:left;vertical-align:top;border:0;border-bottom:1px solid #8c97ae30;min-width:105px;max-width:360px;overflow-wrap:anywhere}
.zy-grid th {white-space:nowrap;position:sticky;top:0;background:var(--secondary-background-color,#f6f7fa);color:var(--text-color,#242735);font-size:12px;font-weight:600}
.zy-grid tbody tr:hover {background:#7962df0b}
.zy-grid a {white-space:nowrap;font-weight:550;text-decoration:none}
.zy-grid details {min-width:220px}
.zy-grid summary {cursor:pointer;font-weight:500}
.zy-grid details[open] summary {margin-bottom:6px;opacity:.7}
.zy-grid .zy-state {display:inline-block;border-radius:5px;background:#7962df16;padding:2px 7px;font-size:12px}
@media(max-width:760px){[data-testid="stMainBlockContainer"]{padding:3.8rem 1rem 2rem}.st-key-login_panel{margin-top:4vh;padding:1rem!important}[data-testid="stMain"] h2{font-size:1.38rem}}
</style>
''', unsafe_allow_html=True)


def wordmark():
    st.markdown('<div class="zy-brand"><span>Z</span>Zynd</div>', unsafe_allow_html=True)


def field_label(name):
    words = str(name).replace('_', ' ').split()
    acronyms = {'github': 'GitHub', 'url': 'URL', 'id': 'ID', 'ai': 'AI', 'crm': 'CRM'}
    return ' '.join(acronyms.get(w.lower(), w[:1].upper() + w[1:]) for w in words)


def grid_value(column, value):
    text = str(value)
    safe = escape(text).replace('\n', '<br>')
    if text.startswith(('https://', 'http://')):
        label = escape(field_label(column))
        return f'<a href="{escape(text, quote=True)}" target="_blank" rel="noopener noreferrer">{label} ↗</a>'
    if len(text) > 120 or text.count('\n') > 2:
        preview = escape(' '.join(text.split())[:85])
        return f'<details><summary>{preview}…</summary>{safe}</details>'
    if 'status' in str(column).lower() and text.strip():
        return f'<span class="zy-state">{safe}</span>'
    return safe


# Resume only jobs explicitly started previously; newly created runs never auto-start.
try:
    from zynd_growth.runtime import recover_started_jobs
    recover_started_jobs(with_deployment_context(get_settings(st.secrets), st.context.url))
except Exception:
    # Growth database outages must not block the existing authenticated dashboard.
    pass

# ==========================================
# 🔒 SECURE LOGIN GATEWAY
# ==========================================
def check_password():
    try:
        passwords = [value for value in get_settings(st.secrets).get("passwords", {}).values()
                     if isinstance(value, str) and value]
    except SettingsError as exc:
        st.error(str(exc))
        return False
    if not passwords:
        st.error("Workspace authentication is not configured locally. Add your password to the ignored .streamlit/secrets.toml file or set ZYND_DASHBOARD_PASSWORD. Access remains locked.")
        return False
    def password_entered():
        entered = st.session_state.get("password", "")
        if any(hmac.compare_digest(entered.encode(), value.encode()) for value in passwords):
            st.session_state["password_correct"] = True
            del st.session_state["password"]
        else:
            st.session_state["password_correct"] = False

    if st.session_state.get("password_correct", False):
        return True

    with st.container(key="login_panel", border=True):
        wordmark()
        st.subheader("Sign in to your workspace")
        st.caption("Enter your workspace password and press Enter.")
        st.text_input("Workspace Password", type="password", on_change=password_entered, key="password")

        if "password_correct" in st.session_state and not st.session_state["password_correct"]:
            st.error("🔒 Incorrect password. Please try again.")
    return False

if not check_password():
    st.stop()

def trigger_local_worker(tunnel_url, auth_token, ct0, max_dms):
    """Sends the authenticated execution payload to your local Mac worker."""
    try:
        endpoint = f"{tunnel_url.rstrip('/')}/dispatch"

        # 🛑 SECURITY FIX: Pull the signature from the encrypted vault
        try:
            local_signature = st.secrets["security"]["local_node_secret"]
        except KeyError:
            st.error("❌ Security Error: 'local_node_secret' not found in Streamlit Secrets.")
            return

        headers = {
            "X-Zynd-Signature": local_signature,
            "Content-Type": "application/json"
        }

        payload = {
            "max_dms": max_dms,
            "sheet_tab": "Twitter Leads",
            "auth_token": auth_token,
            "ct0": ct0
        }

        # We use a 12-second timeout to prevent the UI from hanging
        response = requests.post(endpoint, json=payload, headers=headers, timeout=12)

        if response.status_code == 200:
            st.success("🔥 Campaign accepted by Local Node! SQLite job ID registered.")
        elif response.status_code == 403:
            st.error("❌ Handshake Refused: The security signature did not match your Mac Worker.")
        else:
            st.error(f"❌ Tunnel routing error (Status {response.status_code}): {response.text}")

    except requests.exceptions.Timeout:
        st.error("❌ Request timed out. Ensure your Mac is awake and the ngrok/lhr tunnel is running.")
    except Exception as e:
        st.error(f"❌ Tunnel routing interface unreachable: {str(e)}")

# ==========================================
# 🚀 CORE APPLICATION & CUSTOM UI
# ==========================================
SHEET_ID = '11rjC0aTk2xLc371tQT8sF2px8wObaeDX-eZQZrIq1-A'

# Secure Sync Time State Management
if 'last_sync_time' not in st.session_state:
    st.session_state['last_sync_time'] = pd.Timestamp.now().strftime('%H:%M')

def display_paginated_table(df, key_prefix, page_size=10):
    """Custom Engine to generate wrapped-text rows, clickable URLs, and Pagination."""
    if df.empty:
        st.info("No matching records. Check your filters or source data.")
        return

    # Pagination State Setup
    if f"{key_prefix}_page" not in st.session_state:
        st.session_state[f"{key_prefix}_page"] = 1

    total_pages = max(1, math.ceil(len(df) / page_size))

    # Safety catch if filters shrink the database
    if st.session_state[f"{key_prefix}_page"] > total_pages:
        st.session_state[f"{key_prefix}_page"] = total_pages

    current_page = st.session_state[f"{key_prefix}_page"]

    # Slice the Dataframe
    start_idx = (current_page - 1) * page_size
    end_idx = start_idx + page_size
    df_page = df.iloc[start_idx:end_idx]

    # Build HTML Table
    html = '<div class="zy-grid" tabindex="0" role="region" aria-label="Lead records"><table><thead><tr>'
    for col in df_page.columns:
        html += f'<th scope="col">{escape(field_label(col))}</th>'
    html += "</tr></thead><tbody>"

    # Rows
    for _, row in df_page.iterrows():
        html += '<tr>'
        for col in df_page.columns:
            html += f'<td>{grid_value(col, row[col])}</td>'
        html += "</tr>"
    html += "</tbody></table></div>"

    # Render the table
    st.markdown(html, unsafe_allow_html=True)

    # Render Pagination Controls
    col1, col2, col3, col4, col5 = st.columns([1, 1, 2, 1, 1])
    with col2:
        if st.button("Previous", key=f"{key_prefix}_prev", disabled=(current_page == 1), use_container_width=True):
            st.session_state[f"{key_prefix}_page"] -= 1
            st.rerun()
    with col3:
        st.caption(f"Page {current_page:,} of {total_pages:,} · {len(df):,} records")
    with col4:
        if st.button("Next", key=f"{key_prefix}_next", disabled=(current_page == total_pages), use_container_width=True):
            st.session_state[f"{key_prefix}_page"] += 1
            st.rerun()

@st.cache_data(ttl=300, show_spinner=False)
def load_full_database():
    """Securely loads and parses ALL database worksheets including previously hidden ones."""
    scope = ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"]
    creds = ServiceAccountCredentials.from_json_keyfile_dict(st.secrets["gcp_service_account"], scope)
    client = gspread.authorize(creds)

    def secure_load(tab_name):
        try:
            worksheet = client.open_by_key(SHEET_ID).worksheet(tab_name)
            raw_data = worksheet.get_all_values()
            if not raw_data:
                return pd.DataFrame()

            headers = raw_data[0]
            cleaned_headers = []

            for idx, h in enumerate(headers):
                h_clean = str(h).strip()
                if not h_clean:
                    cleaned_headers.append(f"Unnamed_Col_{idx}")
                elif h_clean in cleaned_headers:
                    cleaned_headers.append(f"{h_clean}_{idx}")
                else:
                    cleaned_headers.append(h_clean)

            return pd.DataFrame(raw_data[1:], columns=cleaned_headers)
        except Exception:
            return pd.DataFrame() # Return empty cleanly if tab doesn't exist yet

    # Load Core Platforms
    gh = secure_load("GitHub Leads")
    rd = secure_load("Reddit Leads")
    tw = secure_load("Twitter Leads")
    star = secure_load("github_stargazer_leads")
    fork = secure_load("Fork Sniper Leads")
    li = secure_load("LinkedIn Leads")

    # Load Newly Revealed Extensions
    tele = secure_load("Telegram Leads")
    inf = secure_load("Influencer Leads")
    issue = secure_load("Issue Leads")
    disc = secure_load("Discord Leads")
    direc = secure_load("Directory Leads")
    hack = secure_load("Hackathon Leads")
    contrib = secure_load("Contributor Leads")

    return gh, rd, tw, star, fork, tele, inf, issue, disc, direc, hack, contrib, li

def clean_database():
    """Enterprise-grade, zero-data-loss database cleaner."""
    scope = ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"]
    creds = ServiceAccountCredentials.from_json_keyfile_dict(st.secrets["gcp_service_account"], scope)
    client = gspread.authorize(creds)
    total_removed = 0
    import time

    cleaning_map = {
        "GitHub Leads": "Project URL",
        "Reddit Leads": "Post URL",
        "Twitter Leads": "Post URL",
        "github_stargazer_leads": "github_profile_url",
        "Fork Sniper Leads": "Profile URL",
        "Telegram Leads": "User ID",
        "Influencer Leads": "URL",
        "Issue Leads": "Username",
        "Discord Leads": "Username",
        "Hackathon Leads": "Repo Link",
        "Contributor Leads": "Developer"
    }

    for tab_name, unique_key in cleaning_map.items():
        try:
            worksheet = client.open_by_key(SHEET_ID).worksheet(tab_name)
            data = worksheet.get_all_records()
            if not data: continue

            df = pd.DataFrame(data)
            if unique_key not in df.columns: continue

            before_count = len(df)
            df.drop_duplicates(subset=[unique_key], keep='first', inplace=True)
            after_count = len(df)

            if before_count > after_count:
                # 🛑 THE FIX: Zero Data-Loss Overwrite
                payload = [df.columns.values.tolist()] + df.values.tolist()

                # 1. Overwrite the top rows safely (NO clear() command used)
                worksheet.update(values=payload, range_name="A1")

                # 2. Trim ONLY the excess dangling rows at the bottom
                start_row_to_delete = after_count + 2
                end_row_to_delete = before_count + 1

                if start_row_to_delete <= end_row_to_delete:
                    worksheet.delete_rows(start_row_to_delete, end_row_to_delete)

                total_removed += (before_count - after_count)
                time.sleep(1) # Pacing to protect Google API limits

        except Exception as e:
            print(f"⚠️ Clean DB Warning on {tab_name}: {e}")
            continue

    return total_removed

# --- SIDEBAR NAVIGATION ---

def choose_view(destination):
    st.session_state["workspace_view"] = destination


sections = {
    "Workspace": [
        ("📈 Campaign Dashboard", "Overview", "dashboard"),
        ("📈 Pipeline Overview", "Pipeline", "view_kanban"),
        ("Outreach", "Outreach", "mail"),
        ("Content", "Content studio", "edit_note"),
    ],
    "Discovery": [
        ("🚀 Hackathon Growth Engine", "Hackathon runs", "travel_explore"),
        ("💻 GitHub Builders", "GitHub", "code"),
        ("💬 Reddit Intent", "Reddit", "forum"),
        ("🐦 Twitter Sniper", "X / Twitter", "alternate_email"),
        ("💬 Communities & Comms", "Communities", "groups"),
        ("🌐 Web & Influencers", "Web & creators", "language"),
    ],
    "Manage": [
        ("⚙️ Control Room", "Operations", "tune"),
        ("📚 System Documentation", "Help", "help_outline"),
    ],
}
menu = st.session_state.get("workspace_view", "📈 Campaign Dashboard")
with st.sidebar:
    wordmark()
    for section, destinations in sections.items():
        st.markdown(f'<div class="zy-group">{section}</div>', unsafe_allow_html=True)
        for destination, label, glyph in destinations:
            st.button(label, icon=f":material/{glyph}:", key=f"nav_{glyph}",
                      type="primary" if destination == menu else "secondary",
                      width="stretch", on_click=choose_view, args=(destination,))
    st.divider()
    with st.expander("Database tools"):
        st.caption("Both actions write data. The diagnostic adds a test record.")

        if st.button("Write diagnostic record"):
            st.write("Checking secrets...")
            if "supabase" not in st.secrets:
                st.error("❌ 'supabase' section not found in Streamlit Secrets. Check your TOML formatting.")
            else:
                st.success("✅ Secrets found!")
                try:
                    from supabase import create_client
                    url = st.secrets["supabase"]["url"]
                    key = st.secrets["supabase"]["key"]
                    client = create_client(url, key)
                    st.success("✅ Supabase Client initialized!")


                    test_payload = {"source_tab": "diagnostic_test", "post_url": "https://test.com/123", "raw_data": ["test"]}
                    client.table("zynd_master_leads").upsert(test_payload, on_conflict="post_url").execute()
                    st.success("🔥 SUCCESS! Data successfully written to Supabase Vault.")
                except ImportError:
                    st.error("❌ ImportError: The 'supabase' package is not installed in the Streamlit container.")
                except Exception as e:
                    st.error(f"❌ Connection/Write Error: {e}")

        if st.button("Sync legacy records"):
            st.write("Starting legacy data migration...")
            from zynd_db_manager import safe_append_rows, get_db_connection, SHEET_ID

            client = get_db_connection()

            sync_map = {
                "Reddit Leads": 5,          
                "Twitter Leads": 4,         
                "github_stargazer_leads": 2,
                "Fork Sniper Leads": 3      
            }

            total_synced = 0
            for tab, url_idx in sync_map.items():
                try:
                    st.write(f"Syncing {tab}...")
                    worksheet = client.open_by_key(SHEET_ID).worksheet(tab)
                    data = worksheet.get_all_values()

                    if len(data) > 1:

                        safe_append_rows(tab, data[1:], unique_url_index=url_idx)
                        total_synced += len(data[1:])
                        st.success(f"✅ Synced {len(data[1:])} leads from {tab}.")
                except Exception as e:
                    st.error(f"❌ Error syncing {tab}: {e}")

            st.info(f"Sync finished · {total_synced:,} rows reported. Review any errors above.")
    st.caption(f"Session refresh · {st.session_state['last_sync_time']}")
    if st.button("Refresh data", icon=":material/refresh:", width="stretch"):
        st.cache_data.clear()
        st.session_state['last_sync_time'] = pd.Timestamp.now().strftime('%H:%M')
        st.rerun()
    if st.button("Sign out", type="secondary", use_container_width=True):
        st.session_state["password_correct"] = False
        st.rerun()

if menu != "🚀 Hackathon Growth Engine":
    legacy_settings = get_settings(st.secrets)
    if not legacy_settings.get("gcp_service_account") or not legacy_settings.get("github", {}).get("tokens"):
        st.info("This existing view needs the Google service-account and GitHub secrets from your normal deployment. The Hackathon Growth Engine is available from Navigation with its local or persistent storage configuration.")
        st.stop()
    # --- IMPORT ENGINES ---
    import zynd_leads
    import zynd_master_scraper
    import zynd_daily_engine
    import zynd_twitter_engine
    import zynd_stargazer_engine
    import zynd_twitter_sniper
    import zynd_auto_pr
    import zynd_github_sniper
    import zynd_linkedin_engine

    # Unpack all 12 databases safely
    df_gh, df_rd, df_tw, df_star, df_fork, df_tele, df_inf, df_issue, df_disc, df_dir, df_hack, df_contrib, df_li = load_full_database()

    # Safe conversions for metric generation logic
    if not df_rd.empty and 'Lead Score (1-10)' in df_rd.columns:
        df_rd['Lead Score (1-10)'] = pd.to_numeric(df_rd['Lead Score (1-10)'], errors='coerce')
        critical_pains = len(df_rd[df_rd['Lead Score (1-10)'] >= 9])
    else:
        critical_pains = 0

    if not df_star.empty and 'lead_bucket' in df_star.columns:
        hot_stars = len(df_star[df_star['lead_bucket'] == 'Hot lead'])
    else:
        hot_stars = 0


# ==========================================
# 📈 TAB: CAMPAIGN DASHBOARD
# ==========================================
if menu == "🚀 Hackathon Growth Engine":
    from zynd_growth.dashboard import render_growth_engine
    render_growth_engine()

elif menu == "📈 Campaign Dashboard":
    st.header("Overview")
    campaign, sources = st.tabs(["Campaign", "Source summary"])
    with sources:
        st.subheader("Discovery summary")
        st.caption("Five sources · GitHub builders, Reddit, X, stargazers and forks.")
        m1, m2, m3, m4 = st.columns(4)
        total_leads = len(df_gh) + len(df_rd) + len(df_tw) + len(df_star) + len(df_fork)
        m1.metric("Total Lead Pool", f"{total_leads:,}")
        m2.metric("Hot Stargazer Leads", f"{hot_stars:,}")
        m3.metric("Critical Pain Points", f"{critical_pains:,}")
        m4.metric("Active forks", f"{len(df_fork):,}")
        col_left, col_right = st.columns([2, 1])
        with col_left:
            st.subheader("Reddit activity")
            if not df_rd.empty: 
                display_paginated_table(df_rd.head(25), "pipeline_rd", page_size=5)
            else: 
                st.write("No recent activity found.")
        with col_right:
            st.subheader("Four-source distribution")
            chart_data = pd.DataFrame({'Source': ['GitHub', 'Reddit', 'Twitter', 'Forks'], 'Count': [len(df_gh), len(df_rd), len(df_tw), len(df_fork)]})
            st.bar_chart(chart_data.set_index('Source'))
    with campaign:
        st.caption("Master CRM · All worksheet rows. Status changes include opt-outs and do not necessarily indicate interest.")

        with st.spinner("Loading campaign data…"):
            try:
                scope = ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"]
                creds = ServiceAccountCredentials.from_json_keyfile_dict(st.secrets["gcp_service_account"], scope)
                gclient = gspread.authorize(creds)
                sheet = gclient.open_by_key('11rjC0aTk2xLc371tQT8sF2px8wObaeDX-eZQZrIq1-A')

                crm_data = pd.DataFrame(sheet.worksheet("Master CRM").get_all_records())

                if not crm_data.empty:
                    valid_statuses = ["Not Contacted", "Message 1 Sent", "Follow-Up 1 Sent", "Replied - Interested", "Replied - Pass", "DO NOT CONTACT 🛑"]
                    if 'Status' in crm_data.columns:
                        crm_data['Clean_Status'] = crm_data['Status'].apply(lambda x: x if x in valid_statuses else "Not Contacted")
                    else:
                        crm_data['Clean_Status'] = "Not Contacted"

                    def clean_source(src):
                        src = str(src).lower()
                        if 'reddit' in src or 'pain point' in src or 'deep engine' in src: return 'Reddit'
                        if 'github' in src or 'stargazer' in src or 'fork' in src: return 'GitHub'
                        if 'twitter' in src or 'x.com' in src or 'ghost search' in src: return 'Twitter'
                        if 'telegram' in src or 'discord' in src or 'slack' in src: return 'Communities'
                        if 'directory' in src or 'hackathon' in src: return 'Web OSINT'
                        return 'Other OSINT'

                    if 'Source' in crm_data.columns:
                        crm_data['Clean_Source'] = crm_data['Source'].apply(clean_source)
                    else:
                        crm_data['Clean_Source'] = "Unknown"

                    col1, col2, col3 = st.columns(3)

                    total_extracted = len(crm_data)
                    contacted = len(crm_data[crm_data['Clean_Status'] != 'Not Contacted'])
                    engagement_rate = round((contacted / total_extracted) * 100, 1) if total_extracted > 0 else 0

                    with col1:
                        st.metric("CRM records", f"{total_extracted:,}")
                    with col2:
                        st.metric("Beyond initial status", f"{contacted:,}")
                    with col3:
                        st.metric("Share of records", f"{engagement_rate}%")

                    st.divider()

                    chart_col1, chart_col2 = st.columns(2)

                    with chart_col1:
                        st.markdown("#### Leads by source")
                        source_counts = crm_data['Clean_Source'].value_counts().reset_index()
                        source_counts.columns = ['Source', 'Count']

                        fig_source = px.pie(
                            source_counts, values='Count', names='Source', hole=0.5,
                            template="plotly_white",
                            color_discrete_sequence=["#5944bc", "#29877e", "#c48c37", "#7487bd", "#9a79ae", "#52717d"]
                        )
                        fig_source.update_traces(textposition='inside', textinfo='percent', showlegend=True)
                        fig_source.update_layout(height=320, margin=dict(t=10,b=20,l=10,r=10), legend=dict(orientation='h', y=-0.04), uniformtext_minsize=11, uniformtext_mode='hide')
                        st.plotly_chart(fig_source, use_container_width=True)

                    with chart_col2:
                        st.markdown("#### CRM status")
                        status_counts = crm_data['Clean_Status'].value_counts().reset_index()
                        status_counts.columns = ['Status', 'Count']

                        fig_status = px.bar(
                            status_counts, y='Status', x='Count', orientation='h', text='Count',
                            template="plotly_white",
                            color_discrete_sequence=["#6653c1"]
                        )
                        fig_status.update_layout(
                            xaxis_title='Records', yaxis_title='', height=320,
                            showlegend=False, margin=dict(t=20, b=20, l=20, r=20),
                            paper_bgcolor="rgba(0,0,0,0)",
                            yaxis=dict(automargin=True, autorange='reversed')
                        )
                        st.plotly_chart(fig_status, use_container_width=True)
                else:
                    st.info("No records in the Master CRM worksheet yet.")

            except Exception as e:
                st.error(f"Setup Notice: Check Google Sheets formatting. Details: {e}")

    # ==========================================
    # 📈 TAB: PIPELINE OVERVIEW
    # ==========================================
elif menu == "📈 Pipeline Overview":
    st.header("Pipeline")
    summary, follow, assign, history = st.tabs(["Stargazers", "Follow-ups", "Assignments", "Outreach log"])
    with summary:
        from zynd_analytics import render_pipeline_overview
        render_pipeline_overview()
    with follow:
        st.caption("Check for due and overdue follow-ups.")
        if st.button("Check follow-ups", use_container_width=True):
            with st.spinner("Scanning cross-channel database..."):
                import zynd_pipeline_manager
                due_leads = zynd_pipeline_manager.get_followup_radar()
                if due_leads:
                    st.warning(f"{len(due_leads):,} leads are due for follow-up.")
                    st.dataframe(due_leads, use_container_width=True)
                else:
                    st.success("✅ Inbox Zero! No follow-ups due today.")
        st.markdown("### Inbox replies")
        st.caption("Check for replies and update CRM records.")

        if st.button("Sweep Inbox & Update CRM"):
            status_text = st.empty()


            try:
                imap_user = st.secrets["imap"]["email"]
                imap_pass = st.secrets["imap"]["password"]
            except KeyError:
                status_text.error("❌ Security Error: IMAP credentials not found in Streamlit Secrets.")
                st.stop()

            from zynd_inbound_listener import run_cloud_inbound_sweep
            run_cloud_inbound_sweep(imap_user, imap_pass, status_text)
    with assign:
        st.caption("Save opt-outs and distribute unassigned leads across the team.")
        if st.button("Assign leads in rotation", use_container_width=True):
            with st.spinner("Routing leads & checking DNC firewall..."):
                import zynd_pipeline_manager
                dnc_count = zynd_pipeline_manager.enforce_dnc_list()
                if dnc_count > 0:
                    st.warning(f"🛑 Moved {dnc_count} opted-out developers to the DNC Vault.")

                assigned_count = zynd_pipeline_manager.auto_assign_leads()
                st.success(f"✅ Auto-assigned {assigned_count} fresh leads across the team.")

        st.markdown("### Update a lead")
        with st.container(border=True):
            crm_col1, crm_col2 = st.columns(2)
            with crm_col1:
                db_target = st.selectbox("Source worksheet", ["Telegram Leads", "Reddit Leads", "Twitter Leads", "Fork Sniper Leads", "Influencer Leads"])
                lead_target = st.text_input("Username or profile URL")
            with crm_col2:
                assignee = st.selectbox("Assigned to", ["Unassigned", "Abhinav", "Co-Founder"])
                lead_status = st.selectbox("Pipeline Stage", ["Not Contacted", "Message 1 Sent", "Follow-Up 1 Sent", "Replied - Interested", "DO NOT CONTACT 🛑"])
                follow_up = st.date_input("Follow-up date")
            if st.button("Update Lead Status", type="primary", use_container_width=True):
                if lead_target:
                    with st.spinner("Updating master database mapping..."):
                        import zynd_crm_engine
                        col_index_map = {"Telegram Leads": 1, "Reddit Leads": 0, "Twitter Leads": 0, "Fork Sniper Leads": 0, "Influencer Leads": 1}
                        success, msg = zynd_crm_engine.update_lead_status(db_target, col_index_map[db_target], lead_target, assignee, lead_status, str(follow_up))
                        if success: 
                            st.success(msg)
                            st.cache_data.clear()
                        else: 
                            st.error(msg)

    with history:
        st.markdown("### Log outreach")
        st.caption("Append a communication to your outreach history.")

        with st.container(border=True):
            hist_col1, hist_col2, hist_col3 = st.columns(3)
            with hist_col1:
                hist_lead = st.text_input("Lead Identifier (Handle/URL)", key="hist_lead")
                hist_owner = st.selectbox("Owner", ["Abhinav", "Co-Founder"], key="hist_owner")
            with hist_col2:
                hist_platform = st.selectbox("Platform", ["Twitter / X", "GitHub PR", "GitHub Issue", "Email", "LinkedIn", "Telegram", "Discord"])
                hist_type = st.selectbox("Message Type", ["Initial Pitch", "Follow-up 1 (Value Add)", "Follow-up 2 (Breakup)", "Custom Reply"])
            with hist_col3:
                hist_notes = st.text_area("Notes / Message Snippet", height=110)

            if st.button("Log Outreach Event", type="primary", use_container_width=True):
                if hist_lead:
                    with st.spinner("Appending event to permanent ledger..."):
                        import zynd_outreach_history
                        success, msg = zynd_outreach_history.log_outreach_event(
                            hist_lead, hist_owner, hist_platform, hist_type, hist_notes
                        )
                        if success: st.success(msg)
                        else: st.error(msg)
                else:
                    st.warning("A Lead Identifier is required to log an event.")
elif menu == "💻 GitHub Builders":
    st.header("GitHub")
    gh_tab1, gh_tab2, gh_tab3, gh_tab4, gh_tab5 = st.tabs(["Stargazers", "Forks", "Issues", "Contributors", "Builders"])
    with gh_tab1:
        with st.expander("Find stargazers"):
            st.caption("Review developers who starred selected repositories.")
            target_repos_input = st.text_area("Target Repos (one per line)", value="langchain-ai/langchain\ncrewaiinc/crewai")
            col_s1, col_s2, col_s3, col_s4 = st.columns(4)
            max_repos = col_s1.number_input("Max Repos", 1, 50, 5)
            max_stars = col_s2.number_input("Stars per repository", 10, 1000, 100, step=10)
            min_score = col_s3.number_input("Minimum score", 0, 10, 3)
            dry_run = col_s4.toggle("Dry Run Mode", value=False)
            if st.button("Find stargazers", type="primary", use_container_width=True):
                repos_list = [r.strip() for r in target_repos_input.split('\n') if r.strip()]
                with st.spinner("Scanning stargazer nodes..."):
                    try:
                        count = zynd_stargazer_engine.run_stargazer_radar(repos_list, max_repos, max_stars, min_score, dry_run)
                        st.success(f"Radar complete! Processed array size: {count}")
                        st.cache_data.clear()
                    except Exception as e: st.error(f"Engine Error: {e}")
        if df_star.empty or 'lead_score' not in df_star.columns:
            st.info("No stargazer results available. Check the search settings above.")
        else:
            with st.expander("Filter results"):
                col1, col2, col3, col4 = st.columns(4)
                f_repo = col1.multiselect("Source Repo", df_star['source_repo'].dropna().unique())
                f_bucket = col2.multiselect("Lead Bucket", df_star['lead_bucket'].dropna().unique())
                f_has_repo = col3.selectbox("Has AI Agent Repo?", ["All", "Yes", "No"])
                f_outreach = col4.selectbox("Outreach Status", ["All"] + list(df_star['outreach_status'].dropna().unique()))

            filtered_star = df_star.copy()
            if f_repo: filtered_star = filtered_star[filtered_star['source_repo'].isin(f_repo)]
            if f_bucket: filtered_star = filtered_star[filtered_star['lead_bucket'].isin(f_bucket)]
            if f_has_repo != "All": filtered_star = filtered_star[filtered_star['has_ai_agent_repo'] == f_has_repo]
            if f_outreach != "All": filtered_star = filtered_star[filtered_star['outreach_status'] == f_outreach]

            st.divider()
            st.subheader("Matching profiles")
            display_cols = ['github_profile_url', 'source_repo', 'matched_keywords', 'lead_score', 'suggested_outreach_action', 'outreach_status']
            existing_cols = [col for col in display_cols if col in filtered_star.columns]

            final_view_df = filtered_star.sort_values(by='lead_score', ascending=False)[existing_cols] if 'lead_score' in filtered_star.columns else filtered_star
            display_paginated_table(final_view_df, "gh_star_tbl")

            st.download_button(label="Export Filtered Leads to CSV", data=filtered_star.to_csv(index=False).encode('utf-8'), file_name='zynd_stargazer_leads.csv', mime='text/csv', type="primary")

    with gh_tab2:
        with st.expander("Find forks"):
            st.caption("Find developers who forked a specific repository.")
            target_fork = st.text_input("Repository to check for forks", placeholder="crewAIInc/crewAI")
            if st.button("Find forks", use_container_width=True):
                if target_fork:
                    with st.spinner("Extracting parameters..."):
                        try:
                            leads_data, saved_count = zynd_github_sniper.run_fork_sniper(target_fork)
                            st.success(f"Completed! {saved_count} profiles appended to ledger.")
                            st.dataframe(leads_data, use_container_width=True)
                        except Exception as e: st.error(str(e))
                else: st.warning("Target parameter empty.")

        st.caption("Developers who forked the selected repositories.")
        display_paginated_table(df_fork, "gh_fork_tbl")
        if not df_fork.empty:
            st.download_button(label="Export Fork Leads to CSV", data=df_fork.to_csv(index=False).encode('utf-8'), file_name='zynd_fork_leads.csv', mime='text/csv')

    with gh_tab3:
        with st.expander("Find issue authors"):
            st.caption("Review reported issues from a repository.")
            target_repo_issue = st.text_input("Repository with issues", placeholder="langchain-ai/langchain")
            issue_depth = st.number_input("Scan Row Depth", 10, 100, 20)
            if st.button("Find issue authors", use_container_width=True):
                if target_repo_issue:
                    with st.spinner("Sifting issues..."):
                        import zynd_issue_sniper
                        leads, count = zynd_issue_sniper.snipe_repo_issues(target_repo_issue, issue_depth)
                        if count > 0: st.success(f"Pulled {count} issue contributors."); st.dataframe(leads, use_container_width=True)
                        else: st.warning("No new signals found.")
        st.caption("Review reported issues and technical questions.")
        display_paginated_table(df_issue, "gh_issue_tbl")
        if not df_issue.empty:
            st.download_button(label="Export Issue Leads to CSV", data=df_issue.to_csv(index=False).encode('utf-8'), file_name='zynd_issue_leads.csv', mime='text/csv')

    with gh_tab4:
        with st.expander("Find contributors"):
            st.caption("Find contributors with merged changes.")
            target_contrib_repo = st.text_input("Contributor repository", placeholder="microsoft/autogen")
            if st.button("Find contributors", use_container_width=True):
                if target_contrib_repo:
                    with st.spinner("Mapping core developers..."):
                        import zynd_contributor_finder
                        leads, count = zynd_contributor_finder.hunt_contributors(target_contrib_repo)
                        if count > 0: st.success(f"Harvested {count} contributors."); st.dataframe(leads, use_container_width=True)
                        else: st.warning("No modifications made.")

        st.caption("Developers with merged contributions.")
        display_paginated_table(df_contrib, "gh_contrib_tbl")
        if not df_contrib.empty:
            st.download_button(label="Export Contributor Leads", data=df_contrib.to_csv(index=False).encode('utf-8'), file_name='zynd_contributor_leads.csv', mime='text/csv')

    with gh_tab5:
        with st.expander("Find builders"):
            st.caption("Find GitHub profiles using your configured keywords.")
            if st.button("Search GitHub", width='stretch', key="btn_gh_harv"):
                with st.spinner("Executing..."):
                    try:
                        zynd_leads.harvest_leads()
                        st.success("GitHub Pipeline Updated!")
                        st.cache_data.clear()
                    except Exception as e: st.error(str(e))
        q_col1, q_col2 = st.columns([3, 1])
        with q_col2: min_gh = st.slider("Min Lead Score", 1, 10, 7, key="gh_slider")
        filtered_gh = df_gh[df_gh['Lead Score (1-10)'].astype(float, errors='ignore') >= min_gh] if not df_gh.empty and 'Lead Score (1-10)' in df_gh.columns else df_gh

        st.caption(f"{len(filtered_gh):,} matching profiles")
        display_paginated_table(filtered_gh, "gh_std_tbl")

        col_export, col_osint = st.columns(2)
        with col_export:
            if not filtered_gh.empty:
                st.download_button(label="Export GitHub Leads", data=filtered_gh.to_csv(index=False).encode('utf-8'), file_name='zynd_github_leads.csv', mime='text/csv')
        with col_osint:
            if st.button("Enrich database", type="secondary"):
                with st.spinner("Executing Database Enricher..."):
                    import zynd_master_scraper
                    zynd_master_scraper.enrich_database()
                    st.success("OSINT Enrichment Complete. Data updated in background.")

# ==========================================
# 💬 TAB: REDDIT INTENT
# ==========================================
elif menu == "💬 Reddit Intent":
    st.header("Reddit")
    with st.expander("Search Reddit"):
        st.caption("Find relevant discussions on Reddit.")
        if st.button("Find discussions", use_container_width=True, key="btn_red_rad"):
            with st.spinner("Executing..."):
                try:
                    zynd_daily_engine.run_reddit_scraper()
                    st.success("Reddit Updated!")
                    st.cache_data.clear()
                except Exception as e: st.error(str(e))
    st.caption(f"{len(df_rd):,} records")
    display_paginated_table(df_rd, "rd_tbl")
    if not df_rd.empty:
        st.download_button(label="Export Reddit Leads to CSV", data=df_rd.to_csv(index=False).encode('utf-8'), file_name='zynd_reddit_leads.csv', mime='text/csv')

# ==========================================
# 🐦 TAB: TWITTER SNIPER
# ==========================================
elif menu == "🐦 Twitter Sniper":
    st.header("X / Twitter")
    with st.expander("Search X"):
        st.caption("Search indexed posts on X.")
        if st.button("Find posts", use_container_width=True, key="btn_tw_auto"):
            with st.spinner("Bypassing API and scraping Twitter..."):
                try:
                    new_count = zynd_twitter_engine.run_twitter_scraper()
                    if new_count and new_count > 0:
                        st.success(f"Twitter Updated! Extracted {new_count} new users & posts.")
                        st.cache_data.clear()
                    else: st.info("Scan complete. No new unique signals caught.")
                except Exception as e: st.error(f"Engine Error: {str(e)}")


    st.caption(f"{len(df_tw):,} records · Check imported column alignment before using scores.")
    display_paginated_table(df_tw, "tw_tbl")

    if not df_tw.empty:
        st.download_button(label="Export Twitter Leads to CSV", data=df_tw.to_csv(index=False).encode('utf-8'), file_name='zynd_twitter_leads.csv', mime='text/csv')

    st.divider()
    st.subheader("Search shortcuts")
    try:
        urls = zynd_twitter_sniper.get_sniper_urls()
        c1, c2, c3 = st.columns(3)
        c1.link_button("Build in Public Radar", urls["build_in_public"])
        c2.link_button("Pain Point Radar", urls["pain_points"])
        c3.link_button("Competitor Radar", urls["competitor_poaching"])
    except:
        st.error("Could not load Twitter sniper URLs. Make sure zynd_twitter_sniper.py is in your repo.")

# ==========================================
# 💬 TAB: COMMUNITIES & COMMS (NEW)
# ==========================================
elif menu == "💬 Communities & Comms":
    st.header("Communities")
    st.caption("Review records by community platform.")

    c_tab1, c_tab2, c_tab3 = st.tabs(["Telegram", "Discord & Slack", "LinkedIn"])

    with c_tab1:
        with st.expander("Telegram source"):
            st.caption("Use only groups where you have permission to process member records.")
            target_tg_groups = st.text_area("Target Channels (one per line)", placeholder="@crewAI")
            if st.button("Load Telegram profiles", use_container_width=True):
                if target_tg_groups:
                    with st.spinner("Syncing string arrays..."):
                        try:
                            import zynd_telegram_ghost
                            tg_leads, saved_count = zynd_telegram_ghost.run_telegram_scraper(target_tg_groups)
                            st.success(f"Success! {saved_count} profiles decrypted."); st.dataframe(tg_leads, use_container_width=True)
                        except Exception as e: st.error(f"Engine Error: {e}")
                else: st.warning("Input array empty.")

        display_paginated_table(df_tele, "tele_tbl")
        if not df_tele.empty:
            st.download_button(label="Export Telegram Leads", data=df_tele.to_csv(index=False).encode('utf-8'), file_name='zynd_telegram_leads.csv', mime='text/csv')

    with c_tab2:
        with st.expander("Community source"):
            st.caption("Use only workspaces where you have permission to process member records.")
            omni_platform = st.radio("Platform", ["Discord", "Slack"], horizontal=True)
            auth_token = st.text_input(f"{omni_platform} Handshake Token", type="password")
            target_id = st.text_input("Discord Channel URL or ID", placeholder="Paste full channel URL here...")
            if st.button(f"Load {omni_platform} profiles", use_container_width=True):
                if auth_token:
                    with st.spinner("Extracting directory rows..."):
                        import zynd_omni_scraper
                        if omni_platform == "Discord": leads, status = zynd_omni_scraper.scrape_discord_server(target_id, auth_token)
                        else: leads, status = zynd_omni_scraper.scrape_slack_workspace(auth_token)
                        if leads: st.success(f"Extracted {len(leads)} active network nodes."); st.dataframe(leads, use_container_width=True)
                        else: st.error(status)
                else: st.warning("Token matrix required.")
        display_paginated_table(df_disc, "disc_tbl")
        if not df_disc.empty:
            st.download_button(label="Export Discord Leads", data=df_disc.to_csv(index=False).encode('utf-8'), file_name='zynd_discord_leads.csv', mime='text/csv')

    with c_tab3:
        with st.expander("Search LinkedIn"):
            st.caption("Search for professional profiles.")
            if st.button("Find LinkedIn profiles", use_container_width=True, key="btn_li_auto"):
                with st.spinner("Executing non-invasive LinkedIn indexing..."):
                    try:
                        new_count = zynd_linkedin_engine.run_linkedin_scraper()
                        if new_count and new_count > 0:
                            st.success(f"LinkedIn Matrix Updated! Gathered {new_count} new leads directly to your database.")
                            st.cache_data.clear()
                        else:
                            st.info("Scan concluded safely. No newly emerged unique signals caught in this window.")
                    except Exception as e:
                        st.error(f"Engine Warning: {str(e)}")

        if 'df_li' in globals() and not df_li.empty:
            display_paginated_table(df_li, "li_tbl")
            st.download_button(
                label="Export LinkedIn Leads to CSV", 
                data=df_li.to_csv(index=False).encode('utf-8'), 
                file_name='zynd_linkedin_leads.csv', 
                mime='text/csv',
                type="primary"
            )
        else:
            st.info("No LinkedIn records available.")

# ==========================================
# 🌐 TAB: WEB & INFLUENCERS (NEW)
# ==========================================
elif menu == "🌐 Web & Influencers":
    st.header("Web & creators")
    st.caption("Explore creator channels, directories and hackathon listings.")

    w_tab1, w_tab2, w_tab3 = st.tabs(["YouTube", "Directories", "Hackathon projects"])

    with w_tab1:
        with st.expander("Find YouTube creators"):
            st.caption("Search YouTube by topic and video threshold.")
            yt_col1, yt_col2 = st.columns(2)
            youtube_niche = yt_col1.text_input("Topic", placeholder="LangChain tutorial")
            max_vids = yt_col2.number_input("Video Threshold", 10, 50, 25)
            if st.button("Find creators", use_container_width=True):
                if youtube_niche:
                    with st.spinner("Scanning YouTube distribution channels..."):
                        import zynd_creator_engine
                        creators, saved_count = zynd_creator_engine.hunt_micro_influencers(youtube_niche, max_vids)
                        if saved_count > 0: st.success(f"Logged {saved_count} channels."); st.dataframe(creators, use_container_width=True)
                        else: st.warning("Filters returned empty array layout.")
        display_paginated_table(df_inf, "inf_tbl")
        if not df_inf.empty:
            st.download_button(label="Export Influencers", data=df_inf.to_csv(index=False).encode('utf-8'), file_name='zynd_influencer_leads.csv', mime='text/csv')

    with w_tab2:
        with st.expander("Search a directory"):
            target_directory = st.text_input("Awesome List Repo", placeholder="e2b-dev/awesome-ai-agents")
            if st.button("Scan Directory", use_container_width=True):
                if target_directory:
                    with st.spinner("Parsing directory..."):
                        import zynd_directory_scanner
                        projects, status = zynd_directory_scanner.scan_awesome_directory(target_directory)
                        if isinstance(projects, list) and len(projects) > 0:
                            st.success(f"Extracted {len(projects)} directory entries.")
                            st.dataframe(projects, use_container_width=True)
                        else: st.warning(status)
        display_paginated_table(df_dir, "dir_tbl")
        if not df_dir.empty:
            st.download_button(label="Export Directory Leads", data=df_dir.to_csv(index=False).encode('utf-8'), file_name='zynd_directory_leads.csv', mime='text/csv')

    with w_tab3:
        with st.expander("Find hackathon projects"):
            hack_query = st.text_input("Hack Search Query", value="hackathon AI agent")
            num_projects = st.number_input("Scan Limit", 10, 50, 30)
            if st.button("Find projects", use_container_width=True):
                with st.spinner("Mining repos..."):
                    import zynd_hackathon_finder
                    projects, count = zynd_hackathon_finder.hunt_hackathon_projects(hack_query, num_projects)
                    if count > 0: st.success(f"Discovered {count} hackathon arrays."); st.dataframe(projects, use_container_width=True)
                    else: st.warning("No new updates.")

        display_paginated_table(df_hack, "hack_tbl")
        if not df_hack.empty:
            st.download_button(label="Export Hackathon Leads", data=df_hack.to_csv(index=False).encode('utf-8'), file_name='zynd_hackathon_leads.csv', mime='text/csv')


elif menu == "Outreach":
    st.header("Outreach")
    drafts, delivery, pulls, creators = st.tabs(["Drafts & audits", "Email & messages", "Pull requests", "Sponsorships"])
    with drafts:
        with st.container(border=True):
            st.subheader("Draft a sequence")
            st.caption("Create three draft messages using a lead profile or manual input.")
            input_mode = st.radio("Source Mode", ["🗄️ Select from Database", "✍️ Manual Entry"], horizontal=True)
            lead_n, lead_intent, lead_context = "", "", ""
            if input_mode == "🗄️ Select from Database":
                db_choice = st.selectbox("Source Tab", ["Fork Sniper Leads", "Reddit Leads", "Twitter Leads", "GitHub Stargazers"])
                if db_choice == "Fork Sniper Leads" and not df_fork.empty and 'Username' in df_fork.columns:
                    lead_n = st.selectbox("Prospect Profile", df_fork['Username'].dropna().tolist())
                    if lead_n:
                        row = df_fork[df_fork['Username'] == lead_n].iloc[0]
                        lead_intent, lead_context = str(row.get('Source', 'Fork Sniper')), str(row.get('Bio', ''))
                else: st.warning("No data rows found for target component structure.")
            else:
                lead_n = st.text_input("Handle / Name", placeholder="@Hacker99")
                lead_intent = st.text_input("Context / Signal", placeholder="Complaining about framework speed")
                lead_context = st.text_area("Raw Bio Snippet", height=70)
            if st.button("Generate drafts", type="primary", use_container_width=True):
                if lead_n and lead_context:
                    with st.spinner("Drafting text array..."):
                        import zynd_ai_drafter
                        seq = zynd_ai_drafter.generate_outreach_sequence(lead_n, lead_intent, lead_context)
                        st.code(seq, language="markdown")

        with st.container(border=True):
            st.subheader("Repository audit")
            st.caption("Create a go-to-market and pricing report from a GitHub repository.")

            audit_repo = st.text_input("Target Repository", placeholder="langchain-ai/langgraph")

            if st.button("Generate Technical Audit", use_container_width=True):
                if audit_repo:
                    with st.spinner("Analyzing codebase and formulating GTM strategy..."):
                        import zynd_repo_auditor
                        success, result = zynd_repo_auditor.generate_repo_revenue_audit(audit_repo)

                        if success:
                            st.success("Audit Generated! Copy and send this to the developer.")
                            st.markdown(result)
                        else:
                            st.error(result)
                else:
                    st.warning("Please enter a repository path.")

    with delivery:
        with st.container(border=True):
            st.subheader("Email campaign")
            st.caption("Check delivery availability before use. SMTP setup alone does not confirm delivery.")

            with st.expander("Connect Your Email (SMTP)"):
                user_smtp_host = st.text_input("SMTP Host", "smtp.gmail.com")
                user_smtp_port = st.number_input("SMTP Port", value=587)
                user_smtp_user = st.text_input("Email Address")
                user_smtp_pass = st.text_input("App Password", type="password")

            email_mode = st.radio("Outreach Generation Mode", ["🧠 AI Personalized", "✍️ Custom Template"], horizontal=True)
            custom_subj = ""
            custom_msg = ""

            if email_mode == "✍️ Custom Template":
                st.info("Variables you can use: `{name}`, `{repo}`, `{bio}`")
                custom_subj = st.text_input("Subject Line", "Quick question about {repo}")
                custom_msg = st.text_area("Email Body", "Hey {name},\n\nSaw you contributing to {repo}. I'm working on Zynd...\n\nCheers,\nAbhinav", height=150)

            email_cap = st.slider("Recipient limit", 1, 50, 5, key="email_broadcast_cap")

            if st.button("Start Cloud Outreach Campaign"):
                if not user_smtp_user or not user_smtp_pass:
                    st.warning("Please connect your email credentials first.")
                else:
                    with st.spinner("Executing Cloud Campaign... Do not close this tab until finished."):
                        import zynd_email_dispatcher
                        progress_bar = st.progress(0)
                        status_text = st.empty()
                        zynd_email_dispatcher.run_cloud_email_campaign(
                            email_mode, custom_subj, custom_msg, email_cap, progress_bar, status_text
                        )
        with st.container(border=True):
           st.subheader("X messages · local connection")

           col_t1, col_t2 = st.columns(2)
           with col_t1:
                tunnel_url = st.text_input("Local Tunnel URL (lhr.life)", key="tunnel_url")
                max_dms = st.slider("Max DMs to send", 1, 20, 5, key="dm_slider")
           with col_t2:
                ui_auth = st.text_input("Auth Token", type="password", key="ui_auth")
                ui_ct0 = st.text_input("CT0", type="password", key="ui_ct0")

           if st.button("Trigger Local DM Campaign"):
                if not tunnel_url:
                  st.error("Please enter the Tunnel URL from your terminal.")
                elif not ui_auth or not ui_ct0:
                  st.error("Please enter both Auth Token and CT0.")
                else:

                  trigger_local_worker(tunnel_url, ui_auth, ui_ct0, max_dms)

    with pulls:
        with st.container(border=True):
            st.subheader("Single pull request")
            st.caption("Creates an external pull request on the specified repository.")
            target_pr_repo = st.text_input("Target repository", placeholder="username/repository-name")
            if st.button("Create pull request", type="primary", use_container_width=True, key="btn_ctrl_pr"):
                if target_pr_repo:
                    with st.spinner("Forking and writing patch vector..."):
                        success, result = zynd_auto_pr.generate_zynd_pr(target_pr_repo.strip())
                        if success: st.success("PR Deployed!"); st.markdown(f"[ View Live PR]({result})")
                        else: st.error(result)
                else: st.warning("Repository destination parameter missing.")

        with st.container(border=True):
            st.subheader("Bulk pull requests")
            st.caption("This bulk action can create multiple external pull requests.")
            keyword = st.text_input("Target Keyword", value="crewai")
            pr_limit = st.slider("Maximum pull requests", 1, 10, 5)

            if st.button("Create pull requests", use_container_width=True):
                with st.spinner(f"Scouting GitHub for '{keyword}' developers... This will take a few minutes."):
                    import zynd_auto_pr
                    results = zynd_auto_pr.autonomous_pr_campaign(target_keyword=keyword, max_deploys=pr_limit)

                    if not results:
                        st.error("Campaign finished, but no eligible targets were found or deployed.")
                    else:
                        st.success(f"Deployed {len(results)} payloads successfully!")
                        for res in results:
                            st.markdown(res)


    with creators:
        st.markdown("### Creator sponsorship")
        st.write("Manage active YouTube sponsorships, track deliverables, and measure ROI.")

        with st.container(border=True):
            inf_col1, inf_col2, inf_col3 = st.columns(3)
            with inf_col1:
                target_channel = st.text_input("YouTube Channel Name")
                inf_stage = st.selectbox("Campaign Stage", ["Initial Outreach", "Negotiating Rates", "Awaiting Draft", "Content Live 🚀", "Paid & Closed"])
            with inf_col2:
                sponsorship_cost = st.number_input("Sponsorship Cost ($)", min_value=0, value=0, step=50)
                views_tracked = st.number_input("Views Delivered", min_value=0, value=0, step=100)
            with inf_col3:
                live_link = st.text_input("Live Video URL (If published)")

            if st.button("Update Creator Campaign", type="primary", use_container_width=True):
                if target_channel:
                    with st.spinner("Logging financial and campaign metrics..."):
                        import zynd_influencer_tracker
                        success, msg = zynd_influencer_tracker.update_influencer_stage(
                            target_channel, inf_stage, sponsorship_cost, views_tracked, live_link
                        )
                        if success: st.success(msg)
                        else: st.error(msg)
                else:
                    st.warning("Please enter a target Channel Name.")


elif menu == "Content":
    st.header("Content studio")
    media_t1, media_t2, media_t3, media_t4 = st.tabs(["Market insights", "Build in public", "Git to social", "Competitor updates"])
    with media_t1:
        targets = st.text_input("Competitors", "LangChain, CrewAI", key="med_targ")
        if st.button("Generate Market-Informed Content", use_container_width=True):
            import zynd_content_engine
            content = zynd_content_engine.generate_hybrid_content(df_rd, df_tw, [t.strip() for t in targets.split(',')])
            st.code(content, language="markdown")
    with media_t2:
        mc1, mc2 = st.columns(2)
        m_name = mc1.text_input("Teammate Name")
        m_role = mc2.selectbox("Operational Role", ["Engineer", "Product Ops", "Founder"])
        m_vibe = st.selectbox("Tone Profile", ["Hacker (Direct)", "Storyteller"])
        m_work = st.text_area("Technical summary of item completed today")
        if st.button("Draft Personal Post", use_container_width=True):
            import zynd_brand_engine
            draft = zynd_brand_engine.generate_team_post(m_name, m_role, m_vibe, m_work)
            st.code(draft, language="markdown")
    with media_t3:
        my_repo = st.text_input("Target Core Update Repository", placeholder="abhinav/zynd-os")
        if st.button("Read Latest Commit & Draft Post", type="primary", use_container_width=True):
            if my_repo:
                with st.spinner("Interpreting commit syntax..."):
                    import zynd_git_social
                    data, status = zynd_git_social.fetch_latest_commit_and_post(my_repo)
                    if data: st.success("Pushed update logged!"); st.code(data['post'])
                    else: st.error(status)
    with media_t4:
        st.markdown("#### Competitor updates")
        st.caption("Check for changes in competitor positioning.")

        comp_c1, comp_c2 = st.columns(2)
        comp_name = comp_c1.text_input("Competitor Identifier", placeholder="CrewAI")
        comp_url = comp_c2.text_input("Target URL Extraction Node", placeholder="https://www.crewai.com/")

        if st.button("Check competitor updates", use_container_width=True):
            if comp_name and comp_url:
                with st.spinner(f"Intercepting {comp_name} node headers... Analysis in flight..."):
                    import zynd_competitor_radar
                    response_matrix = zynd_competitor_radar.execute_competitor_radar_sweep(comp_name, comp_url)

                    if response_matrix["status"] == "No Change":
                        st.success(response_matrix["message"])
                    elif response_matrix["status"] == "Updated":
                        st.warning(f"Positioning changes detected for {comp_name}.")
                        st.markdown("###  Auto-Generated Counter Positioning Blueprint:")
                        st.code(response_matrix["payload"], language="markdown")
                    else:
                        st.error(response_matrix["message"])
            else:
                st.warning("Ensure both target identifier and URL nodes are populated.")
elif menu == "⚙️ Control Room":
    st.header("Operations")
    st.caption("Workspace-wide tools · For diagnostics and legacy sync, open Database tools in the sidebar.")
    with st.expander("Batch enrichment"):
        st.caption("Also available under GitHub → Builders. This action clears cached data afterward.")
        st.caption("Enrich missing contact fields across existing records.")
        if st.button("Enrich and refresh", use_container_width=True, key="btn_turbo_scr"):
            with st.spinner("Executing..."):
                try:
                    zynd_master_scraper.enrich_database()
                    st.success("Enrichment Complete!")
                    st.cache_data.clear()
                except Exception as e: st.error(str(e))
    with st.expander("Intent scoring"):
        st.write("Scan all leads and assign a 0-100 score based on competitor mentions and high-value actions (forking, complaining).")
        if st.button("Calculate Competitor Intent Scores", use_container_width=True):
            with st.spinner("Aggregating cross-platform interactions..."):
                import zynd_intent_scorer
                scored_count = zynd_intent_scorer.run_global_intent_scoring()
                if scored_count > 0:
                    st.success(f"Scoring Complete! Assigned weighted priority to {scored_count} fresh leads.")
                    st.cache_data.clear()
                else:
                    st.info("All leads have already been scored.")

    with st.expander("Remove duplicate records"):
        st.caption("This operation rewrites worksheet data and removes duplicate records.")
        if st.button("Remove duplicate records", use_container_width=True):
            with st.spinner("Scanning database records for duplicates..."):
                removed_count = clean_database()
                if removed_count > 0:
                    st.success(f"Sweep complete! Purged {removed_count} duplicate records from the ecosystem.")
                    st.cache_data.clear()
                else:
                    st.info("Database is clean. No duplicate records found.")

elif menu == "📚 System Documentation":
    st.header("Help")
    with st.expander("Workspace tips"):
        st.markdown("Review Reddit discussions and GitHub stars for new signals. Check delivery eligibility before using exported audiences. Use Database tools for a write test if needed.")
    st.caption("Find a workflow and review its steps.")
    doc_t1, doc_t2, doc_t3 = st.tabs(["Discovery", "Pipeline & data", "Outreach & content"])

    # --- PHASE 1: LEAD HARVESTING ---
    with doc_t1:
        st.subheader("Phase 1: Finding High-Intent Builders")
        st.write("These tools scrape the web for developers building AI agents, Web3 infrastructure, or complaining about competitors.")

        with st.expander("1. GitHub Stargazer Radar (High Intent)", expanded=True):
            st.markdown("""
            **What it does:** Scans competitors (like LangChain or CrewAI), pulls all users who recently "starred" their repo, evaluates their bio for keywords, and scores them 1-10. Enforces a strict 180-day activity wall.

            **How to use it:**
            1. Open **GitHub → Stargazers**.
            2. Enter target repos (e.g., `langchain-ai/langchain`).
            3. Set your cut-off score (recommend 5+).
            4. Click **Find stargazers**.
            5. Review the results in **GitHub → Stargazers**.
            """)

        with st.expander("2. GitHub Fork Sniper"):
            st.markdown("""
            **What it does:** Finds users who actively clicked "Fork" on a competitor's repo to build their own custom version locally. Runs a deep OSINT check to find hidden commit emails.

            **How to use it:**
            1. Open **GitHub → Forks**.
            2. Enter the target blueprint (e.g., `crewAIInc/crewAI`).
            3. Click **Find forks**.
            4. Review the results in **GitHub → Forks**.
            """)

        with st.expander("3. Reddit & Twitter Intent Radars"):
            st.markdown("""
            **What it does:** Monitors social feeds for specific pain points (e.g., "CrewAI is stuck", "LangGraph error"). 

            **How to use it:**
            1. Open **Reddit or X / Twitter**.
            2. Click **Find discussions** or **Find posts**.
            3. View Reddit results in: **`Reddit`** tab.
            4. View Twitter results in: **`X / Twitter`** tab.
            """)

        with st.expander("4. The Creator Engine (YouTube)"):
            st.markdown("""
            **What it does:** Finds technical micro-influencers (500 to 100k subs) making tutorials about your competitors, allowing you to sponsor them or get them to feature Zynd.

            **How to use it:**
            1. Open **Web & creators → YouTube**.
            2. Enter a niche query (e.g., `LangChain tutorial`).
            3. Click **Find creators**. 
            4. Review the results in **Web & creators → YouTube**.
            """)

    # --- PHASE 2: CRM & ENRICHMENT ---
    with doc_t2:
        st.subheader("Phase 2: Data Maturation & Team Assignment")
        st.write("Tools to find missing emails, distribute leads to the team, and track your funnel.")

        with st.expander("1. Master OSINT Enricher (Email Finder)", expanded=True):
            st.markdown("""
            **What it does:** Deploys a 5-thread worker swarm to re-scan your database. If a lead doesn't have an email, it hacks their public GitHub commit logs to extract the hidden email address.

            **How to use it:**
            1. Open **Operations → Batch enrichment**.
            2. Click **Enrich and refresh**. It will run in the background and update Google Sheets automatically.
            """)

        with st.expander("2. Automated CRM Router (Round-Robin)"):
            st.markdown("""
            **What it does:** Enforces your "Do Not Contact" (DNC) list, then takes all fresh, unassigned leads and splits them evenly between you and your Co-Founder.

            **How to use it:**
            1. Open **Pipeline → Assignments**.
            2. Scroll down to **🗄️ Automated CRM Router**.
            3. Click **Assign leads in rotation**.
            """)

        with st.expander("3. Database Integrity Engine"):
            st.markdown("""
            **What it does:** Sweeps every single tab in your Google Sheets database and deletes any accidental duplicate records to keep your CRM clean and fast.

            **How to use it:**
            1. Open **Operations → Remove duplicate records**.
            2. Scroll down to **🧹 Database Integrity Engine**.
            3. Click **Remove duplicate records 🧹**.
            """)

        with st.expander("4. Outreach History Ledger"):
            st.markdown("""
            **What it does:** An immutable log of every DM, PR, or Email sent. Prevents you and your Co-Founder from accidentally messaging the same developer twice.

            **How to use it:**
            1. Open **Pipeline → Outreach log**.
            2. Scroll down to **Outreach History Ledger**.
            3. Input the lead identifier, platform, and paste the message sent, then click **Log Outreach Event**.
            """)

    # --- PHASE 3: AI PAYLOADS ---
    with doc_t3:
        st.subheader("Phase 3: Automated Outbound & Marketing")
        st.write("Deploy AI agents to write code, submit PRs, and generate social content.")

        with st.expander("1. Autonomous Auto-PR Campaigner", expanded=True):
            st.markdown("""
            **What it does:** Searches GitHub for new AI agents, automatically forks their repo, writes a `zynd_wrapper.py` monetization patch, and submits a Pull Request to the builder while you sleep.

            **How to use it:**
            1. Open **Outreach → Pull requests**.
            2. Enter a target keyword (e.g., `ai-agent`).
            3. Set the PR limit (Keep this low, 5-10 max per day, to avoid GitHub bans).
            4. Click **Create pull requests**.
            """)

        with st.expander("2. Pro AI Drafter (Cold Outreach)"):
            st.markdown("""
            **What it does:** Reads a developer's bio, their recent complaints, and their tech stack, then generates a highly technical 3-step outreach sequence (Initial, Value Add, Breakup).

            **How to use it:**
            1. Open **Outreach → Drafts & audits**.
            2. Look for **Pro AI Drafter**.
            3. Select a lead directly from the database dropdown, or manually paste their bio.
            4. Click **Generate drafts**.
            """)

        with st.expander("3. Competitor Infiltration Matrix"):
            st.markdown("""
            **What it does:** Scrapes a competitor's live website (e.g., crewai.com). If it detects a new feature launch or text change, it commands OpenRouter to instantly write a counter-positioning social media post.

            **How to use it:**
            1. Open **Content studio → Competitor updates**.
            2. Select the **⚔️ Competitor Radar** tab.
            3. Input the competitor name and URL.
            4. Click **Check competitor updates**.
            """)