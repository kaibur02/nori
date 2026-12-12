import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class ServiceStartupTest(unittest.TestCase):
    def serve(self, overlay, **settings):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            env = dict(os.environ, HOME=folder, XDG_STATE_HOME=str(root / 'state'),
                       XDG_RUNTIME_DIR=str(root / 'runtime'), NORI_UI=overlay, NORI_MODEL_CHECK='0', **settings)
            result = subprocess.run([sys.executable, '-m', 'nori.cli', 'serve'], env=env,
                                    capture_output=True, text=True, timeout=15)
            self.assertFalse((root / 'runtime/nori/control.sock').exists())
            return result

    def test_requires_wayland_socket_before_starting_overlay(self):
        result = self.serve('/usr/bin/true', NORI_REQUIRE_WAYLAND='1', WAYLAND_DISPLAY='missing')
        self.assertEqual(result.returncode, 1)
        self.assertIn('Wayland display socket is unavailable', result.stderr)

    def test_unexpected_overlay_exit_fails_the_service(self):
        for overlay, status in (('/usr/bin/true', 0), ('/usr/bin/false', 1)):
            with self.subTest(status=status):
                result = self.serve(overlay, NORI_REQUIRE_WAYLAND='0')
                self.assertEqual(result.returncode, 1)
                self.assertIn(f'The overlay exited unexpectedly (status {status})', result.stderr)


class ArgumentTest(unittest.TestCase):
    def test_a_value_that_starts_with_a_dash_is_not_an_option(self):
        from unittest.mock import patch
        from nori import cli
        sent = []

        async def fake(cmd, value, issued):
            sent.append((cmd, value))
            return {}

        for argv in (['approve', '-2qmbdtQfVDk0Y5YNzJddw'], ['approve', '--', '-x'], ['text', 'fix', 'app.py']):
            with patch.object(sys, 'argv', ['nori', *argv]), patch.object(cli, 'send', fake):
                self.assertEqual(cli.main(), 0)
        self.assertEqual(sent, [('approve', '-2qmbdtQfVDk0Y5YNzJddw'), ('approve', '-x'), ('text', 'fix app.py')])
