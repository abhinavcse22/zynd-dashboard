"""Offline compatibility smoke checks; never invokes discovery or production APIs."""
import importlib
import argparse
import json
import platform
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def browser_smoke():
    from selenium import webdriver
    from selenium.webdriver.chrome.service import Service
    options = webdriver.ChromeOptions()
    options.binary_location = '/usr/bin/chromium'
    for flag in ('--headless=new', '--no-sandbox', '--disable-dev-shm-usage', '--no-proxy-server'):
        options.add_argument(flag)
    with webdriver.Chrome(service=Service('/usr/bin/chromedriver'), options=options) as driver:
        driver.get('data:text/html,<title>Zynd offline test</title><p id="result">ready</p>')
        assert driver.title == 'Zynd offline test'
        assert driver.execute_script('return document.getElementById("result").textContent') == 'ready'
        return driver.capabilities['browserVersion']


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--skip-browser', action='store_true', help='Skip Chromium on hosts unable to emulate its sandbox/runtime')
    parser.add_argument('--browser-only', action='store_true', help='Test distribution Chromium/driver separately')
    args = parser.parse_args()
    if args.browser_only:
        print(json.dumps({'system': platform.system(), 'architecture': platform.machine(),
                          'chromium_version': browser_smoke(), 'browser_smoke': 'passed', 'production_calls': 0}))
        return
    import gspread
    import streamlit as st
    from oauth2client.service_account import ServiceAccountCredentials

    class Sheet:
        def get_all_values(self):
            return []

        def get_all_records(self):
            return []

    class Book:
        def worksheet(self, name):
            return Sheet()

    class Client:
        def open_by_key(self, key):
            return Book()

    fake = {'gcp_service_account': {'test': True}, 'github': {'tokens': ['test-only-token']},
            'telegram': {'api_id': 1, 'api_hash': 'test-only-hash', 'session_string': ''},
            'youtube': {'api_key': 'test-only-key'}, 'passwords': {'test': 'test-only-password'}}
    dependencies = ['PIL.Image', 'pandas', 'plotly.express', 'googleapiclient.discovery',
                    'gspread', 'oauth2client', 'supabase', 'bs4', 'feedparser', 'ddgs',
                    'googlesearch', 'google.generativeai', 'anthropic', 'groq',
                    'selenium', 'selenium_stealth', 'webdriver_manager', 'github',
                    'telethon.sync', 'twikit', 'openpyxl', 'psycopg', 'flask', 'gunicorn']
    roots = sorted(p.stem for p in ROOT.glob('zynd_*.py'))
    # Import real engine modules while making any accidental external call fail.
    with patch.object(st, 'secrets', fake), \
         patch.object(ServiceAccountCredentials, 'from_json_keyfile_dict', return_value=object()), \
         patch.object(gspread, 'authorize', return_value=Client()), \
         patch('requests.sessions.Session.request', side_effect=AssertionError('Offline import check')), \
         patch('socket.socket.connect', side_effect=AssertionError('Offline import check')):
        for name in dependencies + roots:
            importlib.import_module(name)
        from anthropic import Anthropic
        from groq import Groq
        Anthropic(api_key='test-only-key').close()
        Groq(api_key='test-only-key').close()
        from supabase import create_client
        client = create_client('https://example.supabase.co', 'test-only-key')
        client.table('zynd_master_leads').upsert([{'post_url': 'https://example.invalid/test'}], on_conflict='post_url')
        from streamlit.testing.v1 import AppTest
        views = ['📈 Campaign Dashboard', '📈 Pipeline Overview', '💻 GitHub Builders',
                 '💬 Reddit Intent', '🐦 Twitter Sniper', '💬 Communities & Comms',
                 '🌐 Web & Influencers', '⚙️ Control Room', '📚 System Documentation']
        for view in views:
            source = (ROOT/'app.py').read_text().replace('if menu != "🚀 Hackathon Growth Engine":',
                f'menu={view!r}\n\nif menu != "🚀 Hackathon Growth Engine":', 1)
            app = AppTest.from_string(source, default_timeout=60)
            app.session_state['password_correct'] = True
            for key, value in fake.items():
                app.secrets[key] = value
            app.run()
            assert not app.exception, [e.message for e in app.exception]
            assert len(app.radio) > 0, 'Authenticated navigation did not render'

    if args.skip_browser:
        print(json.dumps({'python': platform.python_version(), 'system': platform.system(),
                          'architecture': platform.machine(), 'dependency_imports': len(dependencies),
                          'real_engine_imports': len(roots), 'browser_smoke': 'skipped explicitly',
                          'real_engine_dashboard_views': len(views),
                          'production_calls': 0}, indent=2))
        return

    # Use the installed distribution pair, never download a browser or driver.
    browser = browser_smoke()

    print(json.dumps({'python': platform.python_version(), 'system': platform.system(),
                      'architecture': platform.machine(), 'dependency_imports': len(dependencies),
                      'real_engine_imports': len(roots), 'chromium_version': browser,
                      'browser_smoke': 'passed', 'production_calls': 0}, indent=2))


if __name__ == '__main__':
    main()
