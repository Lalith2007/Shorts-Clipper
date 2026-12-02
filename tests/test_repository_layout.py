import subprocess
import sys
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.api.app import app
from backend.editing.branding import LOGO, SETTINGS
from backend.paths import REPO_ROOT
from backend.publishing.youtube_publisher_job import invoke_publisher_cli


class RepositoryLayoutTests(unittest.TestCase):
    def test_setup_endpoints_serve_the_public_guides(self):
        # Do not tear down the shared app lifespan; that sets its stopping flag.
        client = TestClient(app, base_url='http://127.0.0.1:8000', client=('127.0.0.1', 54321))
        self.addCleanup(client.close)
        headers = {'Origin': 'http://127.0.0.1:5173'}
        for feature, filename in [('youtube-publisher', 'youtube-publisher.md'),
                                  ('youtube-growth', 'youtube-growth.md')]:
            with self.subTest(feature=feature):
                route = f'/api/{feature}/setup'
                response = client.get(route, headers=headers)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.text, (REPO_ROOT / 'docs' / filename).read_text(encoding='utf-8'))
                self.assertEqual(client.get(route).status_code, 403)

    def test_branding_paths_stay_at_the_repository_root(self):
        self.assertEqual(LOGO, REPO_ROOT / 'branding-assets' / 'logo.png')
        self.assertEqual(SETTINGS, REPO_ROOT / 'generated' / '.branding' / 'settings.json')

    def test_publisher_handoff_runs_from_the_root_and_is_prepare_only(self):
        with patch('backend.publishing.youtube_publisher_job.subprocess.run',
                   return_value=subprocess.CompletedProcess([], 0)) as run:
            self.assertTrue(invoke_publisher_cli({'folder': '/fixture/pack'}))
        self.assertEqual(run.call_args.args[0], [sys.executable, '-m', 'backend.publishing.youtube_auto_publish',
                                               '--path', '/fixture/pack', '--prepare-only'])
        self.assertEqual(run.call_args.kwargs['cwd'], REPO_ROOT)
