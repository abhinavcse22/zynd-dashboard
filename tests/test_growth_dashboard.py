"""Render regression checks; all legacy integration calls are mocked."""
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch
import gspread
from oauth2client.service_account import ServiceAccountCredentials
from streamlit.testing.v1 import AppTest
from zynd_growth import dashboard
from zynd_growth.config import ROOT
from zynd_growth.store import Store


class EmptySheet:
    def get_all_values(self):
        return []

    def get_all_records(self):
        return []


class EmptyBook:
    def worksheet(self, _name):
        return EmptySheet()


class EmptyClient:
    def open_by_key(self, _key):
        return EmptyBook()


def app_for_view(view):
    source = (ROOT/'app.py').read_text()
    source = source.replace('if menu != "🚀 Hackathon Growth Engine":',
                            f'menu={view!r}\n\nif menu != "🚀 Hackathon Growth Engine":', 1)
    app = AppTest.from_string(source, default_timeout=30)
    app.session_state['password_correct'] = True
    app.secrets['gcp_service_account'] = {'test': True}
    app.secrets['github'] = {'tokens': ['test-only-token']}
    app.secrets['passwords'] = {'test': 'test-only-password'}
    return app


class DashboardTest(unittest.TestCase):
    def test_growth_creation_never_calls_production_or_github(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(dashboard, 'DEFAULT_DB', Path(directory)/'ui.db'), \
             patch.object(gspread, 'authorize') as authorize, \
             patch('requests.sessions.Session.request', side_effect=AssertionError('No network during run creation')):
            app = app_for_view('🚀 Hackathon Growth Engine')
            app.secrets['growth'] = {'backend': 'sqlite', 'deployment': 'local'}
            app = app.run()
            self.assertFalse(app.exception)
            next(b for b in app.button if b.label == 'Create run (does not start collection)').click().run()
            self.assertFalse(app.exception)
            authorize.assert_not_called()
            run = Store(Path(directory)/'ui.db').run(1)
            self.assertEqual(run['request_count'], 0)
            self.assertIsNone(run['worker_owner'])

    def test_all_existing_views_render(self):
        engine_names = ['zynd_leads', 'zynd_master_scraper', 'zynd_daily_engine',
                        'zynd_twitter_engine', 'zynd_stargazer_engine', 'zynd_auto_pr',
                        'zynd_github_sniper', 'zynd_linkedin_engine']
        stubs = {name: types.ModuleType(name) for name in engine_names}
        analytics = types.ModuleType('zynd_analytics')
        analytics.render_pipeline_overview = lambda: None
        stubs['zynd_analytics'] = analytics
        views = ['📈 Campaign Dashboard', '📈 Pipeline Overview', '💻 GitHub Builders',
                 '💬 Reddit Intent', '🐦 Twitter Sniper', '💬 Communities & Comms',
                 '🌐 Web & Influencers', '⚙️ Control Room', '📚 System Documentation']
        with patch.dict(sys.modules, stubs), patch.object(gspread, 'authorize', return_value=EmptyClient()), \
             patch.object(ServiceAccountCredentials, 'from_json_keyfile_dict', return_value=object()):
            for view in views:
                with self.subTest(view=view):
                    app = app_for_view(view).run()
                    self.assertFalse(app.exception, [e.message for e in app.exception])
