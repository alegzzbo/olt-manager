import tests  # noqa: F401

import os
import re
import unittest
from unittest.mock import patch

from flask import Flask

import auth
from routes.pages import pages_bp


_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class PagesHeaderLogoTests(unittest.TestCase):
    """Tests for clickable header brand link reloading '/' without query params."""

    def test_index_renders_clickable_olt_manager_link_to_root(self):
        """Render '/' with query args and verify OLT Manager links to clean '/'."""
        app = Flask(
            __name__,
            template_folder=os.path.join(_ROOT, 'templates'),
            static_folder=os.path.join(_ROOT, 'static'),
        )
        app.secret_key = 'test-secret'
        app.register_blueprint(pages_bp)

        @app.context_processor
        def _ver():
            return {'ver_js': '1', 'ver_css': '1'}

        client = app.test_client()
        with client.session_transaction() as sess:
            sess['user'] = 'operator'
            sess['role'] = 'operator'

        resp = client.get('/?module=diag&olt=OLT1&onu=1/1/1:1')
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        match = re.search(
            r'<a\b[^>]*class="logo"[^>]*>.*?OLT Manager\s*</a>',
            html,
            re.DOTALL,
        )
        self.assertIsNotNone(match, 'OLT Manager header logo must be rendered as an <a> link')
        self.assertRegex(match.group(0), r'href="/"')

    def test_logo_link_css_keeps_header_appearance(self):
        """Ensure .logo link style suppresses default browser underline and blue tint."""
        css_path = os.path.join(_ROOT, 'static', 'css', 'style.css')
        with open(css_path, encoding='utf-8') as f:
            css = f.read()
        self.assertRegex(css, r'\.logo\{[^}]*text-decoration:none')
        self.assertRegex(css, r'\.logo\{[^}]*color:var\(--txt\)')


class ThemeSupportTests(unittest.TestCase):
    """Verify theme definitions stay in sync across backend, HTML, JS, and CSS."""

    def test_theme_list_consistent_across_backend_html_js_css(self):
        self.assertIn('paper', auth.ALLOWED_THEMES)
        self.assertIn('graphite', auth.ALLOWED_THEMES)
        expected = list(auth.ALLOWED_THEMES)

        html_path = os.path.join(_ROOT, 'templates', 'index.html')
        with open(html_path, encoding='utf-8') as f:
            html = f.read()

        select_match = re.search(
            r'<select\b[^>]*id="btn-theme"[^>]*>(.*?)</select>',
            html,
            re.DOTALL,
        )
        self.assertIsNotNone(select_match, 'Theme <select id="btn-theme"> must exist')
        option_values = re.findall(r'<option\s+value="([^"]+)"', select_match.group(1))
        self.assertEqual(set(option_values), set(expected))

        fouc_match = re.search(
            r"<script>\s*(\(function\(\)\{.*?\}\)\(\);)\s*</script>",
            html,
            re.DOTALL,
        )
        self.assertIsNotNone(fouc_match, 'Inline FOUC-prevention script must exist')
        fouc_script = fouc_match.group(1)
        for theme in expected:
            self.assertIn(f"'{theme}'", fouc_script)
        self.assertRegex(fouc_script, r"t==='paper'\)\?'light':'dark'")

        js_path = os.path.join(_ROOT, 'static', 'js', 'main.js')
        with open(js_path, encoding='utf-8') as f:
            js = f.read()

        themes_match = re.search(r"const\s+THEMES\s*=\s*\[([^\]]+)\]", js)
        self.assertIsNotNone(themes_match, 'THEMES array must exist in main.js')
        js_themes = re.findall(r"'([^']+)'", themes_match.group(1))
        self.assertEqual(js_themes, expected)

        light_match = re.search(r"const\s+LIGHT_THEMES\s*=\s*\[([^\]]+)\]", js)
        self.assertIsNotNone(light_match, 'LIGHT_THEMES array must exist in main.js')
        js_light_themes = re.findall(r"'([^']+)'", light_match.group(1))
        self.assertIn('paper', js_light_themes)
        self.assertNotIn('graphite', js_light_themes)

        css_path = os.path.join(_ROOT, 'static', 'css', 'style.css')
        with open(css_path, encoding='utf-8') as f:
            css = f.read()

        for theme in expected:
            if theme == 'dark':
                continue
            self.assertIn(f'[data-theme="{theme}"]{{', css)
        paper_block = re.search(r'\[data-theme="paper"\]\{([^}]+)\}', css)
        self.assertIsNotNone(paper_block, '[data-theme="paper"] block must exist')
        self.assertIn('color-scheme:light', paper_block.group(1))
        graphite_block = re.search(r'\[data-theme="graphite"\]\{([^}]+)\}', css)
        self.assertIsNotNone(graphite_block, '[data-theme="graphite"] block must exist')
        self.assertIn('color-scheme:dark', graphite_block.group(1))

    def test_auth_prefs_accepts_paper_theme_and_rejects_unknown(self):
        app = Flask(__name__)
        app.secret_key = 'test-secret'
        app.register_blueprint(auth.auth_bp)

        client = app.test_client()
        with client.session_transaction() as sess:
            sess['user'] = 'operator'
            sess['role'] = 'user'

        users = {'operator': {'role': 'user', 'password': '', 'prefs': {}}}
        with patch('auth.load_users', return_value=users), \
             patch('auth.session_policy', return_value=('idle', 3600)), \
             patch('db.set_user_pref') as mock_set_pref:
            resp = client.post(
                '/api/auth/prefs',
                json={'key': 'theme', 'value': 'paper'},
                headers={'X-Requested-With': 'XMLHttpRequest'},
            )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.get_json(), {'ok': True})
            mock_set_pref.assert_called_once_with('operator', 'theme', 'paper')

            mock_set_pref.reset_mock()
            graphite_resp = client.post(
                '/api/auth/prefs',
                json={'key': 'theme', 'value': 'graphite'},
                headers={'X-Requested-With': 'XMLHttpRequest'},
            )
            self.assertEqual(graphite_resp.status_code, 200)
            self.assertEqual(graphite_resp.get_json(), {'ok': True})
            mock_set_pref.assert_called_once_with('operator', 'theme', 'graphite')

            mock_set_pref.reset_mock()
            bad_resp = client.post(
                '/api/auth/prefs',
                json={'key': 'theme', 'value': 'unknown-theme'},
                headers={'X-Requested-With': 'XMLHttpRequest'},
            )
            self.assertEqual(bad_resp.status_code, 400)
            mock_set_pref.assert_not_called()
