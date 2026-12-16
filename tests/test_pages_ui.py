import tests  # noqa: F401

import os
import re
import unittest

from flask import Flask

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
