import os
import unittest
from tempfile import TemporaryDirectory
from pathlib import Path
from unittest.mock import patch

from integrations.openclaw import launch


class GatewayLaunchTest(unittest.TestCase):
    def test_independent_environment_excludes_backend_secrets(self):
        config = dict.fromkeys(launch.PROVIDER, "fixture")
        config["POSTGRES_PASSWORD"] = "private"
        with patch.dict(os.environ, AUTH_SECRET_KEY="private"), patch.object(launch, "owner_provider") as load:
            env = launch.gateway_env(config, Path("/tmp/test"))
            load.assert_not_called()
        self.assertNotIn("POSTGRES_PASSWORD", env)
        self.assertNotIn("AUTH_SECRET_KEY", env)

    def test_owner_mode_forbids_partial_override_or_missing_credentials(self):
        config = {"AIWS_OPENCLAW_USE_OWNER_PROVIDER": "true"}
        with patch.object(launch, "owner_provider", return_value=("base", "model", None)) as load:
            for key in launch.PROVIDER:
                with self.assertRaises(ValueError):
                    launch.gateway_env({**config, key: "override"}, Path("/tmp/test"))
            load.assert_not_called()
            with self.assertRaises(ValueError):
                launch.gateway_env(config, Path("/tmp/test"))
            load.return_value = ("https://example.org/v1", "model", "test")
            env = launch.gateway_env(config, Path("/tmp/test"))
            self.assertEqual(env["AIWS_OPENCLAW_MODEL"], "model")
            self.assertNotIn("AIWS_OPENCLAW_USE_OWNER_PROVIDER", env)

    def test_read_only_single_owner_and_decryption(self):
        from app.services.secret_service import SecretService

        with patch.dict(os.environ, AIWS_PERSONAL_USER_ID="fixture"), patch("psycopg.connect") as connect:
            db = connect.return_value.__enter__.return_value
            db.execute.return_value.fetchone.return_value = None
            with self.assertRaises(ValueError):
                launch.owner_provider()
            self.assertTrue(db.read_only)
            self.assertEqual(db.execute.call_args.args[1], ("fixture",))
            self.assertIn("openai-compatible", db.execute.call_args.args[0])
            db.execute.return_value.fetchone.return_value = ("base", "model", SecretService().encrypt("test"))
            self.assertEqual(launch.owner_provider(), ("base", "model", "test"))

    def test_private_temporary_directory(self):
        state = Path("/state")
        self.assertEqual(launch.temporary_directory({}, state), "/state/tmp")
        with TemporaryDirectory() as directory:
            path = Path(directory).resolve()
            config = {"AIWS_OPENCLAW_TMPDIR": str(path)}
            env = launch.gateway_env({**config, **dict.fromkeys(launch.PROVIDER, "test")}, state)
            self.assertEqual((env["TMPDIR"], env["XDG_CACHE_HOME"]), (str(path), str(path)))
            with patch.object(launch.os, "getuid", return_value=-1), self.assertRaises(ValueError):
                launch.temporary_directory(config, state)
            link = path / "link"
            link.symlink_to(path)
            for invalid in (str(link), "relative", ""):
                with self.assertRaises(ValueError):
                    launch.temporary_directory({"AIWS_OPENCLAW_TMPDIR": invalid}, state)
            path.chmod(0o750)
            with self.assertRaises(ValueError):
                launch.temporary_directory(config, state)
