"""Run auth tests against an isolated, disposable PostgreSQL container.

Requires Docker and the auth requirements. No existing database is accessed.
"""
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path


def main():
    name = "codepulse-auth-test-" + secrets.token_hex(6)
    environment = dict(os.environ, POSTGRES_PASSWORD=secrets.token_urlsafe(32))
    started = False
    try:
        subprocess.run(["docker", "run", "--rm", "--detach", "--name", name,
            "--label", "codepulse.auth.test=true", "--env", "POSTGRES_PASSWORD", "--env", "POSTGRES_USER=codepulse",
            "--env", "POSTGRES_DB=codepulse_auth", "--publish", "127.0.0.1::5432", "postgres:17"],
            env=environment, check=True, stdout=subprocess.DEVNULL, timeout=240)
        started = True
        for _ in range(60):
            ready = subprocess.run(["docker", "exec", name, "pg_isready", "-U", "codepulse", "-d", "codepulse_auth"],
                                   capture_output=True, timeout=10)
            if ready.returncode == 0:
                break
            time.sleep(1)
        else:
            raise RuntimeError("PostgreSQL did not become ready")
        published = subprocess.check_output(["docker", "port", name, "5432"], text=True).strip()
        port = published.rsplit(":", 1)[1]
        environment.update(AUTH_ENV="test", AUTH_DATABASE_URL=
            f"postgresql://codepulse:{environment['POSTGRES_PASSWORD']}@127.0.0.1:{port}/codepulse_auth")
        return subprocess.run([sys.executable, "-X", "utf8", "manage.py", "test", "auth_service", "--verbosity", "1"],
                              cwd=Path(__file__).parent, env=environment).returncode
    finally:
        if started:
            subprocess.run(["docker", "stop", "--time", "5", name], capture_output=True, timeout=30)


if __name__ == "__main__":
    raise SystemExit(main())
