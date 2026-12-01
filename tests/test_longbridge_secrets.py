import base64
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from stock_report import longbridge_secrets as renewal


class LongbridgeSecretTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        env = patch.dict("os.environ", {"GITHUB_RUN_ID": "123", "LB_ACTIONS_TOKEN": "actions-reader"}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def test_legacy_refresh_writes_matching_secret_and_feeds_current_run(self):
        legacy = {"LONGBRIDGE_APP_KEY": "key", "LONGBRIDGE_APP_SECRET": "secret",
                  "LONGBRIDGE_OAUTH_CLIENT_ID": "old-client", renewal.OAUTH_SECRET: "old-cache",
                  renewal.ACCESS_SECRET: "old-token"}
        with patch.dict("os.environ", legacy), patch.object(renewal, "api", return_value={
            "created_at": self.now.isoformat(),
        }), patch.object(renewal, "updated_at", return_value=self.now - timedelta(days=8)), \
                patch.object(renewal, "save_secret") as save, patch.object(renewal, "write_runner_value") as env, \
                patch.object(renewal.longbridge, "build_config") as build:
            build.return_value.refresh_access_token.return_value = "new-token"
            renewal.prepare("owner/repo", "writer")
            build.return_value.refresh_access_token.assert_called_once_with()
            save.assert_called_once_with("owner/repo", renewal.ACCESS_SECRET, "new-token", "writer")
            env.assert_called_once_with("GITHUB_ENV", "LONGBRIDGE_RENEWED_ACCESS_TOKEN", "new-token")

    def test_stale_run_skips_longbridge_and_never_rotates_old_token(self):
        oauth = {"LONGBRIDGE_OAUTH_CLIENT_ID": "client", renewal.OAUTH_SECRET: "old-cache"}
        with patch.dict("os.environ", oauth), patch.object(renewal, "api", return_value={
            "created_at": self.now.isoformat(),
        }), patch.object(renewal, "updated_at", return_value=self.now + timedelta(seconds=1)), \
                patch.object(renewal, "write_runner_value") as env, redirect_stdout(StringIO()):
            renewal.prepare("owner/repo", "writer")
            env.assert_called_once_with("GITHUB_ENV", "LONGBRIDGE_SKIP_STALE_CREDENTIALS", "true")
        with patch.dict("os.environ", {**oauth, "LONGBRIDGE_SKIP_STALE_CREDENTIALS": "true"}):
            self.assertFalse(renewal.longbridge.configured())

    def test_oauth_saves_only_changed_sdk_cache_and_preserves_newer_secret(self):
        initial = b'{"access_token":"old","refresh_token":"old-refresh"}'
        current = b'{"access_token":"new","refresh_token":"new-refresh"}'
        encode = base64.b64encode
        env = {"LONGBRIDGE_OAUTH_CLIENT_ID": "client", renewal.OAUTH_SECRET: encode(initial).decode(),
               "LB_OAUTH_UPDATED_AT": self.now.isoformat()}
        with TemporaryDirectory() as folder, patch.dict("os.environ", env), \
                patch.object(renewal.longbridge.Path, "home", return_value=Path(folder)), \
                patch.object(renewal, "updated_at", return_value=self.now) as updated, \
                patch.object(renewal, "save_secret") as save:
            cache = renewal.longbridge.oauth_cache_path("client")
            cache.parent.mkdir(parents=True)
            cache.write_bytes(initial)
            renewal.save_oauth("owner/repo", "writer")
            save.assert_not_called()
            cache.write_bytes(current)
            renewal.save_oauth("owner/repo", "writer")
            save.assert_called_once_with("owner/repo", renewal.OAUTH_SECRET, encode(current).decode(), "writer")
            save.reset_mock()
            updated.return_value += timedelta(seconds=1)
            with self.assertRaises(renewal.SecretMaintenanceError):
                renewal.save_oauth("owner/repo", "writer")
            save.assert_not_called()

    def test_secret_goes_to_gh_standard_input(self):
        with patch.object(renewal.subprocess, "run") as run, redirect_stdout(StringIO()) as output:
            run.return_value.returncode = 0
            renewal.save_secret("owner/repo", renewal.ACCESS_SECRET, "fake-renewed-token", "github-writer")
        args, kwargs = run.call_args
        self.assertNotIn("fake-renewed-token", args[0])
        self.assertEqual(kwargs["input"], "fake-renewed-token")
        self.assertEqual(kwargs["env"]["GH_TOKEN"], "github-writer")
        self.assertTrue(output.getvalue().startswith("::add-mask::fake-renewed-token\n"))
