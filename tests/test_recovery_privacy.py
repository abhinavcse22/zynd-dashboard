"""Focused recovery safeguards; no production imports, credentials or network."""
import ast
import csv
import io
from pathlib import Path
import unittest
from openpyxl import load_workbook
from zynd_growth.exports import csv_bytes, excel_bytes

ROOT = Path(__file__).resolve().parents[1]


class RecoveryPrivacyTests(unittest.TestCase):
    def test_research_downloads_cannot_become_subscriber_lists(self):
        rows = [{'github_id': 123, 'public_contact_email': 'builder@example.org',
                 'Phone Number': '+911234567890',
                 'developer_bio': 'Contact builder@example.org',
                 'website': 'mailto:builder%40example.org',
                 'newsletter_subscription_status': 'subscribed',
                 'project_description': '=DANGEROUS()', 'relevance_score': 50}]
        csv_rows = list(csv.DictReader(io.StringIO(csv_bytes(rows).decode('utf-8-sig'))))
        book = load_workbook(io.BytesIO(excel_bytes(rows)), read_only=True)
        values = list(book['Developers'].values)
        excel_row = dict(zip(values[0], values[1]))
        for exported in (csv_rows[0], excel_row):
            self.assertFalse(exported['public_contact_email'])
            self.assertFalse(exported['Phone Number'])
            self.assertNotIn('builder@example.org', str(exported))
            self.assertNotIn('builder%40example.org', str(exported))
            self.assertEqual(exported['project_description'], "'=DANGEROUS()")
            self.assertEqual(str(exported['github_id']), '123')
        self.assertEqual(rows[0]['public_contact_email'], 'builder@example.org')
        book.close()

    def isolated_function(self, file, name):
        # Extract only the function so legacy module-level Sheets access cannot run.
        tree = ast.parse((ROOT / file).read_text())
        func = next(node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name)
        namespace = {}
        exec(compile(ast.Module(body=[func], type_ignores=[]), file, 'exec'), namespace)
        return namespace[name]

    def test_commit_contact_mining_returns_without_api_or_secrets(self):
        self.assertIsNone(self.isolated_function('zynd_master_scraper.py', 'get_commit_email')('user', {}))
        self.assertEqual(self.isolated_function('zynd_github_sniper.py', 'extract_hidden_email')('user')[0], '')
        self.assertEqual(self.isolated_function('zynd_stargazer_engine.py', 'get_hidden_email')('user', [], {}, []), '')

    def test_legacy_delivery_fails_before_io(self):
        calls = [('zynd_email_dispatcher.py', 'run_cloud_email_campaign', ('', '', '', 1, None, None))]
        for file, name, args in calls:
            with self.subTest(name=name), self.assertRaises(RuntimeError):
                self.isolated_function(file, name)(*args)

    def test_legacy_downloads_use_sanitized_serialization(self):
        source = (ROOT/'app.py').read_text()
        self.assertNotIn('.to_csv(', source)
        self.assertNotIn('.to_excel(', source)
        tree = ast.parse(source)
        downloads = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
                     and isinstance(node.func, ast.Attribute) and node.func.attr == 'download_button']
        self.assertGreater(len(downloads), 0)
        for call in downloads:
            data = next(kw.value for kw in call.keywords if kw.arg == 'data')
            self.assertIsInstance(data, ast.Call)
            self.assertEqual(data.func.id, 'research_csv')


if __name__ == '__main__':
    unittest.main()
