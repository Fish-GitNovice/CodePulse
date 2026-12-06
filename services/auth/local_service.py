"""Manage a per-user, loopback-only PostgreSQL + Waitress installation on Windows.

Credentials never appear in command lines, state JSON or this program's output.
The supervisor owns its children and uses a file lock rather than trusting stale PIDs.
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import logging
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import closing, contextmanager
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

import httpx

import local_secrets

SERVICE_ID = "codepulse-local-auth-v1"
DATABASE = "codepulse_auth"
APP_USER = "codepulse_app"
ADMIN_USER = "codepulse_admin"
VIEWER_USER = "codepulse_viewer"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def default_root():
    return Path.home() / ".codepulse/account/service"


def read_config(root):
    config = json.loads((root / "service.json").read_text(encoding="utf-8"))
    if config.get("service") != SERVICE_ID:
        raise RuntimeError("Not a CodePulse local service installation")
    return config


def atomic_json(path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def child_env(config, values):
    env = {key: value for key, value in os.environ.items() if not key.startswith(("AUTH_", "PG"))}
    env.update(AUTH_ENV="local", AUTH_DATABASE_URL=(
        f"postgresql://{APP_USER}:{values['app_password']}@127.0.0.1:{config['db_port']}/{DATABASE}"),
        AUTH_PUBLIC_ORIGIN=config["origin"], AUTH_SECRET_KEY=values["django_secret"],
        AUTH_INSTANCE_ID=config["instance"],
        AUTH_WEB_ROOT=str(Path(config["app_dir"]) / "web"), PYTHONUNBUFFERED="1", PYTHONUTF8="1")
    return env


def run(command, *, env=None, timeout=120, output=None):
    completed = subprocess.run([str(item) for item in command], env=env, timeout=timeout,
        stdout=output if output else subprocess.PIPE, stderr=subprocess.PIPE if output else subprocess.STDOUT,
        creationflags=NO_WINDOW)
    if completed.returncode:
        # Only commands without credential arguments are invoked here.
        detail = (completed.stderr or completed.stdout or b"See service logs").decode("utf-8", errors="replace")[-4000:]
        raise RuntimeError(f"{Path(command[0]).name} failed ({completed.returncode}): {detail}")
    return completed


def pg(root, config, *arguments, check=True):
    command = [str(Path(config["pg_bin"]) / "pg_ctl.exe"), "-D", str(root / "postgres-data"), *arguments]
    # A started Windows postgres process can inherit pg_ctl's output handle.
    # A file prevents communicate() waiting forever for that inherited pipe.
    with tempfile.TemporaryFile() as output:
        process = subprocess.run(command, stdout=output, stderr=subprocess.STDOUT,
                                 creationflags=NO_WINDOW, timeout=60)
        output.seek(0)
        detail = output.read().decode("utf-8", errors="replace")[-2000:]
    if check and process.returncode:
        raise RuntimeError("PostgreSQL control failed: " + detail)
    return process.returncode == 0


def start_database(root, config):
    if not pg(root, config, "status", check=False):
        pg(root, config, "-l", str(root / "logs/postgres.log"), "-w", "start")


def manage(config, values, *arguments, output=None):
    return run([config["python"], "-X", "utf8", Path(config["app_dir"]) / "manage.py", *arguments],
               env=child_env(config, values), output=output)


_HEALTH_CLIENT: httpx.Client | None = None


def health(config):
    global _HEALTH_CLIENT
    try:
        # 环境与存储指纹只回显给持有本实例 ID 的探活方：GET 参数带上启动器
        # 生成的随机 ID，与 Django 侧 health 的减信息门配对。
        if _HEALTH_CLIENT is None:
            _HEALTH_CLIENT = httpx.Client(trust_env=False, timeout=2)
        response = _HEALTH_CLIENT.get(
            config["origin"] + "/health",
            params={"instance": config.get("instance", "")},
        )
        data = response.json().get("data", {})
        return (response.status_code == 200 and data.get("instance") == config["instance"]
                and data.get("storage") == "postgresql" and data.get("mode") == "local")
    except (httpx.HTTPError, ValueError):
        return False


def restrict_directory(root):
    # Remove inherited access to credentials, account data, logs and backups.
    result = run(["whoami.exe", "/user", "/fo", "csv", "/nh"])
    sid = next(csv.reader(io.StringIO(result.stdout.decode(errors="replace").strip())))[1]
    run(["icacls.exe", root, "/inheritance:r", "/grant:r", f"*{sid}:(OI)(CI)F",
         "*S-1-5-18:(OI)(CI)F"])


def provision(root, config, values):
    import psycopg
    from psycopg import sql

    data = root / "postgres-data"
    if not (data / "PG_VERSION").exists():
        password_file = root / "init-password.tmp"
        try:
            password_file.write_text(values["admin_password"], encoding="utf-8")
            run([Path(config["pg_bin"]) / "initdb.exe", "-D", data, "-U", ADMIN_USER,
                 "--pwfile=" + str(password_file), "--auth-host=scram-sha-256",
                 "--auth-local=scram-sha-256", "--encoding=UTF8", "--locale=C"])
        finally:
            password_file.unlink(missing_ok=True)
        with (data / "postgresql.conf").open("a", encoding="utf-8") as stream:
            stream.write(f"\n# CodePulse: only this computer may connect.\nlisten_addresses='127.0.0.1'\n"
                         f"port={config['db_port']}\npassword_encryption='scram-sha-256'\n"
                         "logging_collector=on\nlog_directory='logs'\nlog_filename='postgres-%a.log'\n"
                         "log_rotation_age='1d'\nlog_truncate_on_rotation=on\nlog_statement='none'\n")
    start_database(root, config)
    with psycopg.connect(host="127.0.0.1", port=config["db_port"], dbname="postgres", user=ADMIN_USER,
                          password=values["admin_password"], autocommit=True) as connection:
        for role, password in [(APP_USER, values["app_password"]), (VIEWER_USER, values["viewer_password"])]:
            if not connection.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", [role]).fetchone():
                connection.execute(sql.SQL("CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD {}").format(
                    sql.Identifier(role), sql.Literal(password)))
        if not connection.execute("SELECT 1 FROM pg_database WHERE datname=%s", [DATABASE]).fetchone():
            connection.execute(sql.SQL("CREATE DATABASE {} OWNER {}").format(sql.Identifier(DATABASE), sql.Identifier(APP_USER)))
        connection.execute(sql.SQL("ALTER ROLE {} SET default_transaction_read_only=on").format(sql.Identifier(VIEWER_USER)))
    manage(config, values, "migrate", "--noinput")
    with psycopg.connect(host="127.0.0.1", port=config["db_port"], dbname=DATABASE, user=APP_USER,
                          password=values["app_password"], autocommit=True) as connection:
        connection.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(sql.Identifier(VIEWER_USER)))
        connection.execute(sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA public TO {}").format(sql.Identifier(VIEWER_USER)))
        connection.execute(sql.SQL("ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO {}").format(
            sql.Identifier(VIEWER_USER)))


def prepare(root, arguments):
    root.mkdir(parents=True, exist_ok=True)
    restrict_directory(root)
    for name in ["logs", "backups"]:
        (root / name).mkdir(exist_ok=True)
    if (root / "service.json").exists():
        config = read_config(root)
        values = local_secrets.load(root / "credentials.dpapi")
        if "sms" in values:
            values.pop("sms")
            local_secrets.save(root / "credentials.dpapi", values)
    else:
        config = {"service": SERVICE_ID, "instance": uuid.uuid4().hex, "db_port": arguments.db_port,
                  "app_port": arguments.app_port, "origin": f"http://127.0.0.1:{arguments.app_port}",
                  "python": sys.executable, "pg_bin": str(arguments.pg_bin.resolve()),
                  "app_dir": str(Path(__file__).resolve().parent)}
        values = {key: secrets.token_urlsafe(48) for key in
                  ["admin_password", "app_password", "viewer_password", "django_secret"]}
        local_secrets.save(root / "credentials.dpapi", values)
        atomic_json(root / "service.json", config)
    provision(root, config, values)
    print("PostgreSQL initialized; schema migrated.")


def import_accounts(root, source):
    config, values = read_config(root), local_secrets.load(root / "credentials.dpapi")
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = root / "backups" / f"sqlite-before-migration-{stamp}.sqlite3"
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as original:
        with closing(sqlite3.connect(backup)) as destination:
            original.backup(destination)
    # Default preview validates all rows and conflicts before the atomic import.
    preview = manage(config, values, "import_local_accounts", str(backup))
    applied = manage(config, values, "import_local_accounts", str(backup), "--apply")
    print(preview.stdout.decode("utf-8").strip())
    print(applied.stdout.decode("utf-8").strip())
    print("SQLite backup:", backup)


def backup_database(root, config, values, *, force=False):
    target = root / "backups" / ("postgres-" + datetime.now().strftime("%Y%m%d-%H%M%S" if force else "%Y%m%d") + ".dump")
    if target.exists():
        return target
    temporary = target.with_suffix(".tmp")
    env = {key: value for key, value in os.environ.items() if not key.startswith("PG")}
    env["PGPASSWORD"] = values["app_password"]
    try:
        with temporary.open("wb") as output:
            run([Path(config["pg_bin"]) / "pg_dump.exe", "-h", "127.0.0.1", "-p", str(config["db_port"]),
                 "-U", APP_USER, "-d", DATABASE, "-Fc"], env=env, output=output)
        run([Path(config["pg_bin"]) / "pg_restore.exe", "--list", temporary])
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
    for old in sorted((root / "backups").glob("postgres-*.dump"))[:-14]:
        old.unlink()
    return target


@contextmanager
def supervisor_lock(root):
    import msvcrt

    with (root / "supervisor.lock").open("a+b") as stream:
        if (root / "supervisor.lock").stat().st_size == 0:
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        try:
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise RuntimeError("The local service is already running") from None
        try:
            yield
        finally:
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)


def worker(root):
    config = read_config(root)
    os.environ.update(child_env(config, local_secrets.load(root / "credentials.dpapi")))
    from auth_service.wsgi import application
    from waitress import serve

    # max_request_body_size 需 ≥ profiles.MAX_PROFILE_BODY（4 MB），否则 512 头像会在服务层被拒。
    serve(application, listen=f"127.0.0.1:{config['app_port']}", threads=8, ident="CodePulseAuth",
          max_request_body_size=4 * 1024 * 1024, max_request_header_size=32768, channel_timeout=30)


def supervise(root):
    config, values = read_config(root), local_secrets.load(root / "credentials.dpapi")
    handler = RotatingFileHandler(root / "logs/service.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    logging.basicConfig(level=logging.INFO, handlers=[handler], format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    process = None
    with supervisor_lock(root):
        (root / "stop.request").unlink(missing_ok=True)
        atomic_json(root / "status.json", {"pid": os.getpid(), "running": True, "started": time.time()})
        last_maintenance = 0
        unhealthy = 0
        try:
            while not (root / "stop.request").exists():
                try:
                    start_database(root, config)
                    if process is None or process.poll() is not None:
                        if process is not None:
                            logging.warning("HTTP worker exited; restarting")
                        with (root / "logs/http.log").open("ab") as output:
                            process = subprocess.Popen([config["python"], "-X", "utf8", __file__, "worker", "--root", str(root)],
                                env=child_env(config, values), stdout=output, stderr=output, creationflags=NO_WINDOW)
                        logging.info("HTTP worker started")
                    if health(config):
                        unhealthy = 0
                    else:
                        unhealthy += 1
                        if unhealthy >= 3 and process.poll() is None:
                            logging.warning("HTTP worker failed health checks; restarting")
                            process.terminate()
                            process.wait(timeout=15)
                            unhealthy = 0
                    if time.time() - last_maintenance > 3600:
                        backup_database(root, config, values)
                        manage(config, values, "prune_auth")
                        last_maintenance = time.time()
                except Exception:
                    logging.exception("Service maintenance failed; retrying")
                for _ in range(5):
                    if (root / "stop.request").exists():
                        break
                    time.sleep(1)
        finally:
            if process and process.poll() is None:
                process.terminate()
                process.wait(timeout=15)
            pg(root, config, "-m", "fast", "-w", "stop", check=False)
            atomic_json(root / "status.json", {"pid": os.getpid(), "running": False, "stopped": time.time()})
            logging.info("Local service stopped")


def start(root):
    config = read_config(root)
    if health(config):
        print("Local service ready:", config["origin"])
        return
    # A previous graceful stop leaves this request behind.
    (root / "stop.request").unlink(missing_ok=True)
    pythonw = Path(config["python"]).with_name("pythonw.exe")
    with (root / "logs/launcher.log").open("ab") as output:
        subprocess.Popen([str(pythonw), __file__, "supervise", "--root", str(root)],
                         stdout=output, stderr=output, creationflags=NO_WINDOW)
    for _ in range(60):
        if health(config):
            print("Local service ready:", config["origin"])
            return
        time.sleep(1)
    raise RuntimeError("Local service did not start; see logs/service.log and logs/http.log")


def stop(root):
    config = read_config(root)
    (root / "stop.request").touch()
    for _ in range(30):
        try:
            with supervisor_lock(root):
                if health(config):
                    raise RuntimeError("HTTP service has no active supervisor; inspect service logs")
                pg(root, config, "-m", "fast", "-w", "stop", check=False)
                atomic_json(root / "status.json", {"running": False, "stopped": time.time()})
                print("Local service stopped")
                return
        except RuntimeError as error:
            if str(error) != "The local service is already running":
                raise
        state = json.loads((root / "status.json").read_text()) if (root / "status.json").exists() else {}
        if state.get("running") is False and not health(config):
            print("Local service stopped")
            return
        time.sleep(1)
    raise RuntimeError("Graceful stop timed out; inspect the service logs")


def enable_startup(root):
    import winreg

    config = read_config(root)
    command = subprocess.list2cmdline([str(Path(config["python"]).with_name("pythonw.exe")),
                                      str(Path(__file__).resolve()), "supervise", "--root", str(root)])
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run") as key:
        winreg.SetValueEx(key, "CodePulseLocalAuth", 0, winreg.REG_SZ, command)
    print("Automatic startup enabled for this Windows user")


def connection_info(root, gui):
    config = read_config(root)
    if not gui:
        print(json.dumps({"host": "127.0.0.1", "port": config["db_port"], "database": DATABASE,
                          "user": VIEWER_USER, "password": "Use the connection-info shortcut to view/copy"}, ensure_ascii=False))
        return
    values = local_secrets.load(root / "credentials.dpapi")
    env = dict(os.environ, CODEPULSE_DB_PORT=str(config["db_port"]), CODEPULSE_DB_PASSWORD=values["viewer_password"])
    run(["powershell.exe", "-NoProfile", "-STA", "-File", Path(__file__).with_name("navicat_credentials.ps1")], env=env)


def main():
    parser = argparse.ArgumentParser(description="CodePulse local account service")
    parser.add_argument("command", choices=["prepare", "import", "start", "stop", "supervise", "worker",
                                            "restart", "status", "backup", "enable-startup", "connection-info"])
    parser.add_argument("--root", type=Path, default=default_root())
    parser.add_argument("--pg-bin", type=Path)
    parser.add_argument("--db-port", type=int, default=5432)
    parser.add_argument("--app-port", type=int, default=8765)
    parser.add_argument("--source-db", type=Path)
    parser.add_argument("--gui", action="store_true")
    arguments = parser.parse_args()
    root = arguments.root.resolve()
    if arguments.command == "prepare":
        if not arguments.pg_bin or not (arguments.pg_bin / "postgres.exe").is_file():
            parser.error("prepare requires --pg-bin pointing to PostgreSQL binaries")
        prepare(root, arguments)
    elif arguments.command == "import":
        if not arguments.source_db or not arguments.source_db.is_file():
            parser.error("import requires --source-db")
        import_accounts(root, arguments.source_db)
    elif arguments.command == "status":
        config = read_config(root)
        status = {"ready": health(config), "origin": config["origin"], "database": DATABASE,
                  "db_port": config["db_port"], "root": str(root), "authentication": "username-email-password"}
        if arguments.gui:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None,
                f"服务状态：{'正常运行' if status['ready'] else '未就绪'}\n登录地址：{config['origin']}\n"
                f"数据库：PostgreSQL / {DATABASE}\n数据库端口：{config['db_port']}\n"
                f"备份位置：{root / 'backups'}\n\n登录方式：用户名或邮箱 + 密码；注册不需要验证码。", "CodePulse 账号服务", 0x40)
        else:
            print(json.dumps(status, ensure_ascii=False))
    elif arguments.command == "backup":
        config = read_config(root)
        path = backup_database(root, config, local_secrets.load(root / "credentials.dpapi"), force=True)
        if arguments.gui:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, f"数据库备份已完成：\n{path}", "CodePulse 账号服务", 0x40)
        else:
            print(path)
    elif arguments.command == "restart":
        stop(root)
        start(root)
    elif arguments.command == "connection-info":
        connection_info(root, arguments.gui)
    else:
        {"start": start, "stop": stop, "supervise": supervise, "worker": worker,
         "enable-startup": enable_startup}[arguments.command](root)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        if sys.stderr:
            print(str(error), file=sys.stderr)
        if "--gui" in sys.argv:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, str(error), "CodePulse 账号服务", 0x10)
        raise SystemExit(1)
