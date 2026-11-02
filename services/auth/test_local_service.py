import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
import local_secrets
import local_service


class LocalServiceTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows DPAPI")
    def test_credentials_are_protected_and_restore_for_current_user(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "secrets.dpapi"
            values = {"password": "a-test-password-not-for-production"}
            local_secrets.save(path, values)
            self.assertNotIn(values["password"].encode(), path.read_bytes())
            self.assertEqual(local_secrets.load(path), values)

    def test_worker_environment_cannot_inherit_production_or_proxy_settings(self):
        config = {"db_port": 5432, "origin": "http://127.0.0.1:8765", "instance": "test", "app_dir": "."}
        with patch.dict(os.environ, {"AUTH_ENV": "production", "AUTH_TRUST_PROXY": "1", "PGHOST": "remote"}):
            env = local_service.child_env(config, {"app_password": "test", "django_secret": "test"})
        self.assertEqual(env["AUTH_ENV"], "local")
        self.assertNotIn("AUTH_TRUST_PROXY", env)
        self.assertNotIn("PGHOST", env)
        self.assertIn("@127.0.0.1:5432/", env["AUTH_DATABASE_URL"])




    def test_health_cannot_mistake_reference_or_another_instance_for_this_service(self):
        config = {"origin": "http://127.0.0.1:8765", "instance": "owned"}
        import httpx
        with patch("local_service.httpx.get", return_value=httpx.Response(200, json={"data": {
                "service": "codepulse-auth", "states": 0}})):
            self.assertFalse(local_service.health(config))
        with patch("local_service.httpx.get", return_value=httpx.Response(200, json={"data": {
                "storage": "postgresql", "mode": "local", "instance": "another"}})):
            self.assertFalse(local_service.health(config))

    @unittest.skipUnless(os.name == "nt", "Windows locking")
    def test_supervisor_excludes_duplicate_start(self):
        with tempfile.TemporaryDirectory() as folder:
            with local_service.supervisor_lock(Path(folder)):
                with self.assertRaisesRegex(RuntimeError, "already running"):
                    with local_service.supervisor_lock(Path(folder)):
                        self.fail("duplicate supervisor entered")


if __name__ == "__main__":
    unittest.main()
