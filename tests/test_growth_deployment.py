import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from streamlit.errors import StreamlitSecretNotFoundError
from streamlit.testing.v1 import AppTest
from zynd_growth import settings, local_setup, dashboard
from zynd_growth.settings import get_settings, open_store, SettingsError, secret_inventory, with_deployment_context
from zynd_growth.settings import validate_supabase_target
from zynd_growth.postgres_store import PersistenceError, translate
from zynd_growth.config import ROOT


class MissingSecrets:
    def to_dict(self):
        raise StreamlitSecretNotFoundError('No secrets file')


class DeploymentTests(unittest.TestCase):
    def test_missing_streamlit_secrets_return_safe_empty_configuration(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(settings,'ROOT',Path(directory)), \
             patch('zynd_growth.settings.Path.home',return_value=Path(directory)),patch.dict(os.environ,{},clear=True):
            self.assertEqual(get_settings(MissingSecrets()),{})

    def test_cloud_context_cannot_silently_use_local_sqlite(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'must-not-exist.sqlite3'
            config=with_deployment_context({},'https://zynd-leads.streamlit.app/')
            with self.assertRaises(SettingsError):open_store(config,local_path=path)
            self.assertFalse(path.exists())

    def test_supabase_api_key_is_not_treated_as_database_credential(self):
        config={'growth':{'backend':'postgres'},'supabase':{'url':'https://example.supabase.co','key':'fake-api-key'}}
        with self.assertRaises(SettingsError):open_store(config)
        self.assertFalse(secret_inventory(config)['growth_database_connection'])

    def test_database_failures_never_display_connection_secret_or_fallback(self):
        config={'growth':{'backend':'postgres','database_url':'postgresql://user:must-not-leak@invalid.example/postgres'}}
        with tempfile.TemporaryDirectory() as directory,patch('psycopg.connect',side_effect=RuntimeError('must-not-leak')):
            path=Path(directory)/'no-fallback.sqlite3'
            with self.assertRaises(PersistenceError) as caught:open_store(config,local_path=path)
            self.assertNotIn('must-not-leak',str(caught.exception))
            self.assertFalse(path.exists())
        self.assertNotIn('must-not-leak',json.dumps(secret_inventory(config)))

    def test_local_setup_is_private_and_never_overwrites_existing_secrets(self):
        with tempfile.TemporaryDirectory() as directory,patch.object(local_setup,'ROOT',Path(directory)),patch('builtins.print'):
            local_setup.main();path=Path(directory)/'.streamlit/secrets.toml'
            before=path.read_bytes()
            self.assertEqual(stat.S_IMODE(path.stat().st_mode),0o600)
            local_setup.main()
            self.assertEqual(before,path.read_bytes())

    def test_authentication_remains_locked_without_configuration(self):
        with patch('zynd_growth.settings.get_settings',return_value={}):
            app=AppTest.from_file(str(ROOT/'app.py'),default_timeout=30).run()
            self.assertFalse(app.exception)
            self.assertTrue(any('authentication is not configured' in error.value for error in app.error))
            self.assertFalse(app.radio)

    def test_wrong_and_correct_password_with_no_auth_bypass(self):
        source=(ROOT/'app.py').read_text().replace('if menu != "🚀 Hackathon Growth Engine":',
                         'menu="🚀 Hackathon Growth Engine"\n\nif menu != "🚀 Hackathon Growth Engine":',1)
        with tempfile.TemporaryDirectory() as directory,patch.object(dashboard,'DEFAULT_DB',Path(directory)/'ui.db'), \
             patch('requests.sessions.Session.request',side_effect=AssertionError('No network in auth test')):
            app=AppTest.from_string(source,default_timeout=30)
            app.secrets['passwords']={'test':'valid-test-password'}
            app.run()
            app.text_input[0].input('wrong-test-password').run()
            self.assertFalse(app.session_state['password_correct'])
            app.text_input[0].input('valid-test-password').run()
            self.assertTrue(app.session_state['password_correct'])
            self.assertFalse(app.exception)
            self.assertTrue(any('Hackathon Growth Engine' in header.value for header in app.header))

    def test_sql_parameters_preserve_literals_and_percent_patterns(self):
        converted=translate("SELECT '?' literal FROM tasks WHERE task_key=? AND task_key LIKE '0:%'")
        self.assertIn("'?'",converted)
        self.assertIn('task_key=%s',converted)
        self.assertIn("'0:%%'",converted)

    def test_connection_is_bound_to_the_existing_supabase_project(self):
        config={'supabase':{'url':'https://existingproject.supabase.co'}}
        validate_supabase_target(config,'postgresql://user:fake@db.existingproject.supabase.co/postgres')
        validate_supabase_target(config,'postgresql://role.existingproject:fake@aws-0-region.pooler.supabase.com:6543/postgres')
        with self.assertRaises(SettingsError):
            validate_supabase_target(config,'postgresql://role.otherproject:fake@aws-0-region.pooler.supabase.com:6543/postgres')


if __name__=='__main__':unittest.main()
