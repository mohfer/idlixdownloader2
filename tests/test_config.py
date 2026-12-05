#!/usr/bin/env python3
"""Tests for .env loading and the IDLIX login/session cache."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from idlixdownloader2 import auth, config
from idlixdownloader2.resolver import IDLIX_HOST, ORIGIN


class TestConfigLoader(unittest.TestCase):
    def setUp(self):
        self._saved = {
            key: os.environ.get(key)
            for key in ("FOO_TEST", "QUOTED_TEST", "SHELL_TEST")
        }
        self.addCleanup(self._restore)

    def _restore(self):
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def test_env_file_sets_missing_keys_and_keeps_shell_values(self):
        tmp = tempfile.mkdtemp()
        Path(tmp, ".env").write_text(
            'FOO_TEST={"a": 1}\nQUOTED_TEST="hello world"\nSHELL_TEST=from-file\n'
        )
        os.environ["SHELL_TEST"] = "from-shell"
        os.environ.pop("FOO_TEST", None)
        os.environ.pop("QUOTED_TEST", None)
        old_cwd = os.getcwd()
        os.chdir(tmp)
        try:
            config._loaded = False
            config.init()
        finally:
            os.chdir(old_cwd)
        self.assertEqual(os.environ.get("FOO_TEST"), '{"a": 1}')
        self.assertEqual(os.environ.get("QUOTED_TEST"), "hello world")
        self.assertEqual(os.environ.get("SHELL_TEST"), "from-shell")


class TestAuthCache(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        patcher = patch.dict(
            os.environ, {"IDLIXDOWNLOADER_CONFIG_DIR": self.tmp}, clear=False
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_cache_written_after_login_and_reused_next_run(self):
        scraper = Mock()
        user = {"username": "tester", "plan": {"quality": "1080p"}}
        scraper.post.return_value = Mock(status_code=200)
        scraper.get.return_value = Mock(status_code=200, json=lambda: {"user": user})
        cookie = Mock()
        cookie.name, cookie.value = "access_token", "abc"
        cookie.domain, cookie.path = ".idlixku.com", "/api"
        scraper.cookies = [cookie]

        ok, got, error = auth.login_cached(scraper, "me@example.com", "pw")
        self.assertTrue(ok)
        self.assertEqual(got, user)
        self.assertIsNone(error)

        cache = json.loads(Path(self.tmp, "auth.json").read_text())
        self.assertEqual(cache["host"], IDLIX_HOST)
        self.assertEqual(cache["identifier"], "me@example.com")
        self.assertEqual(cache["cookies"][0]["domain"], ".idlixku.com")

        # A second session restores the cookie and renews the access token
        # instead of logging in again (a login would burn a device slot).
        fresh = Mock()
        fresh.cookies = Mock()
        fresh.post.return_value = Mock(status_code=200)
        fresh.get.return_value = Mock(
            status_code=200, json=lambda: {"user": user}
        )
        ok2, got2, _ = auth.login_cached(fresh, "me@example.com", "pw")
        self.assertTrue(ok2)
        fresh.cookies.set.assert_called_once()
        self.assertIn("/auth/refresh", fresh.post.call_args[0][0])
        self.assertNotIn("/auth/login", fresh.post.call_args[0][0])

    def test_device_limit_returns_api_error(self):
        scraper = Mock()
        scraper.post.return_value = Mock(
            status_code=409,
            json=lambda: {"error": "This account has reached its active sign-in limit."},
        )
        ok, user, error = auth.login_cached(scraper, "me@example.com", "pw")
        self.assertFalse(ok)
        self.assertIsNone(user)
        self.assertIn("sign-in limit", error)


if __name__ == "__main__":
    unittest.main()
