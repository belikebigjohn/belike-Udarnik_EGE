"""Server control for macOS launchd and Linux systemd; Python standard library only."""
import argparse
from collections import deque
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import plistlib
import re
import runpy
import shlex
import socket
import sqlite3
import ssl
import subprocess
import sys
import threading
import time
import urllib.request
import urllib.parse
import urllib.error
import uuid

ROOT = Path(__file__).resolve().parent
LABEL = "net.agentsofcremlin.udarnik-efir"
UNIT = "udarnik-efir.service"
REQUIRED_TABLES = {"users", "progress", "rounds"}


def read_env(path):
    """Read literal dotenv values without executing shell commands or expanding variables."""
    values = {}
    for number, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:]
        key, sep, value = line.partition("=")
        if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", key.strip()):
            raise ValueError(f"Invalid .env line {number}; expected KEY=value")
        try:
            parts = shlex.split(value, comments=True, posix=True)
        except ValueError:
            raise ValueError(f"Invalid quotes on .env line {number}") from None
        if len(parts) > 1:
            raise ValueError(f"Quote values containing spaces on .env line {number}")
        values[key.strip()] = parts[0] if parts else ""
    return values


@dataclass
class Settings:
    root: Path
    env_file: Path
    values: dict

    def path(self, key, default):
        path = Path(self.values.get(key) or default).expanduser()
        return (self.root / path).resolve()

    @property
    def db(self):
        return self.path("DATABASE_PATH", "data/progress.sqlite3")

    @property
    def backups(self):
        return self.path("BACKUP_DIR", "backups")

    @property
    def logs(self):
        return self.path("LOG_DIR", "logs")

    @property
    def port(self):
        return int(self.values.get("PORT", "8766"))

    @property
    def host(self):
        return self.values.get("HOST", "0.0.0.0")

    def validate(self):
        if not self.values.get("BOT_TOKEN"):
            raise ValueError("Set BOT_TOKEN in .env (its value is never printed)")
        url = urllib.parse.urlsplit(self.values.get("APP_URL", ""))
        if url.scheme != "https" or not url.hostname or url.username or url.password or url.path not in ("", "/") or url.query or url.fragment:
            raise ValueError("APP_URL must be an HTTPS origin, for example https://test.agentsofcremlin.netcraze.pro/")
        if self.values.get("DEV_MODE", "0") != "0":
            raise ValueError("Server mode requires DEV_MODE=0")
        if not 1 <= self.port <= 65535:
            raise ValueError("PORT must be between 1 and 65535")
        if not 0 <= int(self.values.get("REMINDER_HOUR_UTC", "12")) <= 23:
            raise ValueError("REMINDER_HOUR_UTC must be between 0 and 23")
        interval = float(self.values.get("BACKUP_INTERVAL_HOURS", "24"))
        if not math.isfinite(interval) or interval < 1:
            raise ValueError("BACKUP_INTERVAL_HOURS must be a finite number of at least 1")


def settings(env_file=None, root=ROOT):
    env_file = Path(env_file or root / ".env").expanduser().resolve()
    if not env_file.is_file():
        raise ValueError("No .env file. Run: python server.py init")
    # Explicit environment variables take precedence, as with the original app.py.
    return Settings(root, env_file, {**read_env(env_file), **os.environ})


def configure_tls(cfg):
    """Use an explicitly selected, validated CA file for both CLI and daemon."""
    if not cfg.values.get("SSL_CERT_FILE"):
        return
    path = cfg.path("SSL_CERT_FILE", "")
    try:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_verify_locations(cafile=str(path))
        if not context.cert_store_stats()["x509_ca"]:
            raise ValueError("SSL_CERT_FILE contains no CA certificates")
    except (OSError, ssl.SSLError):
        raise ValueError("SSL_CERT_FILE must point to a readable, valid PEM CA bundle; existing trust settings were not changed") from None
    # Validate first. Neither system files nor Python's global CA bundle are edited.
    cfg.values["SSL_CERT_FILE"] = str(path)
    os.environ["SSL_CERT_FILE"] = str(path)


@contextmanager
def instance_lock(database):
    """The app and restore operation share a non-blocking OS lock, never a stale PID."""
    path = Path(str(database) + ".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        if path.stat().st_size == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ValueError("This database is in use by another app/restore process; stop it first") from None
        try:
            yield
        finally:
            if os.name == "nt":
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_UN)


def private_file(path, cfg):
    path.chmod(0o600)
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        owner = cfg.root.stat()
        os.chown(path, owner.st_uid, owner.st_gid)


def check_database(path):
    if not path.is_file():
        raise ValueError("Database file does not exist")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=20)) as conn:
        if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("Database integrity check failed")
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not REQUIRED_TABLES <= tables:
            raise ValueError("This file is not an Udarny Efir progress database")


def copy_database(source, target):
    """SQLite online backup includes committed WAL data, unlike a raw file copy."""
    if target.exists() or source.resolve() == target.resolve():
        raise ValueError("Backup destination must be a new file")
    source_conn = sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True, timeout=20)
    try:
        # Restrict access from the first byte, even when the parent already exists.
        descriptor = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(descriptor)
        dest_conn = sqlite3.connect(target)
        try:
            source_conn.backup(dest_conn, pages=128, sleep=.05)
            # A snapshot is one portable file, never dependent on separate WAL files.
            dest_conn.execute("PRAGMA journal_mode=DELETE")
        finally:
            dest_conn.close()
    finally:
        source_conn.close()
    check_database(target)


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def backup(cfg, reason="manual"):
    if not cfg.db.is_file():
        raise ValueError("No database yet; start the app once before creating a backup")
    cfg.backups.mkdir(parents=True, exist_ok=True, mode=0o700)
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        owner = cfg.root.stat()
        os.chown(cfg.backups, owner.st_uid, owner.st_gid)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    path = cfg.backups / f"progress-{stamp}-{reason}.sqlite3"
    try:
        copy_database(cfg.db, path)
        private_file(path, cfg)
        info = path.with_suffix(".json")
        info.write_text(json.dumps({"created_at": stamp, "reason": reason, "sha256": sha256(path), "bytes": path.stat().st_size}, indent=2) + "\n", encoding="utf-8")
        private_file(info, cfg)
    except Exception:
        path.unlink(missing_ok=True)
        raise
    print(f"Backup: {path}", flush=True)
    return path


def health(url):
    request = urllib.request.Request(url.rstrip("/") + "/healthz", headers={"User-Agent": "Udarny-Efir-doctor"})
    try:
        with urllib.request.urlopen(request, timeout=8) as response:
            final_url = response.geturl() if hasattr(response, "geturl") else url
            if urllib.parse.urlsplit(url).scheme == "https" and urllib.parse.urlsplit(final_url).scheme != "https":
                raise ValueError("HTTPS redirected to plain HTTP; fix the router/proxy HTTPS configuration")
            try:
                body = json.loads(response.read(4096))
            except (ValueError, UnicodeError):
                raise ValueError("HTTP response is not health JSON; the domain may lead to a router login/error page") from None
    except urllib.error.HTTPError as exc:
        hint = " Check the KeenDNS internal HTTP port, server LAN IP and firewall." if exc.code in (502, 503, 504) else " Check the domain routing and /healthz endpoint."
        code = exc.code
        exc.close()
        raise ValueError(f"HTTP {code} from server/proxy.{hint}") from None
    except urllib.error.URLError as exc:
        reason = exc.reason
        if isinstance(reason, ssl.SSLCertVerificationError):
            raise ValueError("TLS certificate verification failed: " + reason.verify_message + ". Check the domain certificate and Python CA certificates; do not disable TLS verification.") from None
        if isinstance(reason, ssl.SSLError):
            raise ValueError("TLS handshake failed; check the public HTTPS port and certificate configuration") from None
        if isinstance(reason, socket.gaierror):
            raise ValueError("DNS lookup failed; check APP_URL, the KeenDNS name and DNS on this machine") from None
        if isinstance(reason, ConnectionRefusedError):
            raise ValueError("Connection refused; check the destination port and whether the HTTP/HTTPS listener is running") from None
        if isinstance(reason, TimeoutError):
            raise ValueError("Connection timed out; check router forwarding, firewall and server reachability") from None
        raise ValueError(f"Network connection failed ({type(reason).__name__}); run curl -v against APP_URL/healthz for details") from None
    except TimeoutError:
        raise ValueError("Response timed out; check router forwarding, firewall and server reachability") from None
    return isinstance(body, dict) and body.get("service") == "udarnik-efir" and body.get("status") == "ok" and body.get("database") == "ok"


def local_url(cfg):
    host = "127.0.0.1" if cfg.host in ("0.0.0.0", "127.0.0.1", "localhost") else cfg.host
    return f"http://{host}:{cfg.port}"


def telegram_connection_error(error):
    """Classify transport failures without printing exceptions containing bot URLs."""
    reason = error.reason if isinstance(error, urllib.error.URLError) else error
    if isinstance(reason, ssl.SSLCertVerificationError):
        detail = getattr(reason, "verify_message", None) or "untrusted certificate chain"
        return f"Telegram TLS certificate verification failed: {detail}. Check Python CA certificates; keep TLS verification enabled."
    if isinstance(reason, ssl.SSLError):
        return "Telegram TLS handshake failed; check network/proxy reachability and Python SSL configuration"
    if isinstance(reason, socket.gaierror):
        return "Telegram DNS lookup failed: cannot resolve api.telegram.org on this machine"
    if isinstance(reason, TimeoutError):
        return "Telegram connection/response timed out; check access to api.telegram.org:443 and proxy/firewall settings"
    if isinstance(reason, ConnectionRefusedError):
        return "Telegram connection refused; check access to api.telegram.org:443 and proxy/firewall settings"
    if isinstance(reason, OSError) and reason.errno:
        return f"Telegram network failed with OS error {reason.errno}; check network and proxy/firewall settings"
    return f"Telegram network failed ({type(reason).__name__}); test https://api.telegram.org/ with curl -v (no token)"


def bot_identity(cfg):
    """Read getMe metadata without exposing a token-bearing URL in diagnostics."""
    token = cfg.values.get("BOT_TOKEN", "")
    if not token:
        raise ValueError("Set BOT_TOKEN in .env")
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise ValueError("BOT_TOKEN has an invalid format; copy the token from BotFather without spaces")
    request = urllib.request.Request(f"https://api.telegram.org/bot{token}/getMe", headers={"User-Agent": "Udarny-Efir-doctor"})
    try:
        with urllib.request.urlopen(request, timeout=12) as response:
            try:
                data = json.loads(response.read(16384))
            except (ValueError, UnicodeError):
                raise ValueError("Telegram getMe response is not JSON; check whether a network proxy or filter is replacing the response") from None
    except urllib.error.HTTPError as exc:
        code = exc.code
        exc.close()
        raise ValueError(f"Telegram getMe returned HTTP {code}; check BOT_TOKEN in .env (do not share the token)") from None
    except OSError as exc:
        raise ValueError(telegram_connection_error(exc)) from None
    result = data.get("result") if isinstance(data, dict) else None
    if not isinstance(result, dict) or result.get("is_bot") is not True or not isinstance(result.get("id"), int) or not isinstance(result.get("username"), str) or not re.fullmatch(r"[A-Za-z0-9_]+", result["username"]):
        raise ValueError("Telegram getMe did not return valid bot metadata")
    return {"id": result["id"], "username": result["username"]}


def call(args, check=True):
    result = subprocess.run(args, text=True, capture_output=True)
    if check and result.returncode:
        raise ValueError(f"{args[0]} failed: {(result.stderr or result.stdout).strip()}")
    return result


def service_document(cfg, system, username, python=None):
    args = [str(python or sys.executable), "-u", str(cfg.root / "server.py"), "--env", str(cfg.env_file), "run"]
    if system == "Darwin":
        return plistlib.dumps({"Label": LABEL, "ProgramArguments": args, "WorkingDirectory": str(cfg.root), "UserName": username,
            "RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 10, "ExitTimeOut": 30, "Umask": 0o077,
            "StandardOutPath": str(cfg.logs / "server.log"), "StandardErrorPath": str(cfg.logs / "error.log")})
    def quote(value):
        if "\n" in value or "\r" in value:
            raise ValueError("Newlines are not supported in service paths")
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$") + '"'
    return ("[Unit]\nDescription=Udarny Efir bot and Mini App\nAfter=network-online.target\nWants=network-online.target\n\n[Service]\nType=simple\n"
        f"User={username}\nWorkingDirectory={quote(str(cfg.root))}\nExecStart={' '.join(map(quote, args))}\n"
        "Restart=on-failure\nRestartSec=10\nTimeoutStopSec=30\nUMask=0077\nEnvironment=PYTHONUNBUFFERED=1\n\n[Install]\nWantedBy=multi-user.target\n").encode()


class Service:
    def __init__(self, cfg):
        self.cfg = cfg
        self.system = platform.system()
        if self.system not in ("Darwin", "Linux"):
            raise ValueError("Service commands require macOS or Linux; run/backup/doctor work on other systems")
        self.path = Path("/Library/LaunchDaemons") / (LABEL + ".plist") if self.system == "Darwin" else Path("/etc/systemd/system") / UNIT

    def loaded(self):
        if self.system == "Darwin":
            return call(["launchctl", "print", "system/" + LABEL], check=False).returncode == 0
        return self.running()

    def running(self):
        if self.system == "Darwin":
            result = call(["launchctl", "print", "system/" + LABEL], check=False)
            return result.returncode == 0 and bool(re.search(r"\bpid = \d+", result.stdout))
        return call(["systemctl", "is-active", "--quiet", UNIT], check=False).returncode == 0

    def install(self):
        if os.geteuid() != 0:
            raise ValueError("Run install/start/stop/restart with sudo")
        import pwd
        owner = pwd.getpwuid(self.cfg.root.stat().st_uid)
        if owner.pw_uid == 0:
            raise ValueError("Clone the project as an ordinary user, not root; the service must not run as root")
        self.cfg.validate()
        if self.loaded():
            raise ValueError("Service is already loaded; stop it before reinstalling")
        for folder in (self.cfg.logs, self.cfg.backups):
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chown(folder, owner.pw_uid, owner.pw_gid)
        self.path.write_bytes(service_document(self.cfg, self.system, owner.pw_name))
        self.path.chmod(0o644)
        if self.system == "Darwin":
            os.chown(self.path, 0, 0)
        else:
            call(["systemctl", "daemon-reload"])
            call(["systemctl", "enable", UNIT])
        print(f"Installed {self.path}. Start it with: sudo {sys.executable} server.py start")

    def start(self):
        self.cfg.validate()
        if not self.path.is_file():
            raise ValueError("Install the service first: sudo .venv/bin/python server.py install")
        if self.system == "Darwin":
            if self.loaded():
                call(["launchctl", "kickstart", "system/" + LABEL])
            else:
                call(["launchctl", "enable", "system/" + LABEL])
                call(["launchctl", "bootstrap", "system", str(self.path)])
        else:
            call(["systemctl", "start", UNIT])
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                if self.running() and health(local_url(self.cfg)):
                    print(f"Running; local HTTP and database OK on port {self.cfg.port}")
                    return
            except (OSError, ValueError):
                pass
            time.sleep(.5)
        raise ValueError("Service did not become healthy. Run server.py logs; no success is claimed")

    def stop(self):
        if self.system == "Darwin":
            if self.loaded():
                call(["launchctl", "bootout", "system/" + LABEL])
        else:
            call(["systemctl", "stop", UNIT])
        deadline = time.monotonic() + 30
        while self.running() and time.monotonic() < deadline:
            time.sleep(.25)
        if self.running():
            raise ValueError("Service is still running; database has not been replaced")
        print("Stopped. Progress database is preserved.")


def restore(cfg, source, service):
    source = source.expanduser().resolve()
    if source == cfg.db:
        raise ValueError("Choose a backup file, not the live database")
    check_database(source)
    manifest = source.with_suffix(".json")
    if manifest.is_file():
        info = json.loads(manifest.read_text(encoding="utf-8"))
        if not isinstance(info, dict) or info.get("sha256") != sha256(source):
            raise ValueError("Backup SHA-256 does not match its manifest")
    cfg.db.parent.mkdir(parents=True, exist_ok=True)
    staged = cfg.db.parent / (".restore-" + uuid.uuid4().hex + ".sqlite3")
    try:
        # Fully prepare the selected snapshot before interrupting the live app.
        copy_database(source, staged)
        was_running = service.running()
        service.stop()
        with instance_lock(cfg.db):
            private_file(Path(str(cfg.db) + ".lock"), cfg)
            # Capture the last committed answer after shutdown, not a few seconds earlier.
            safety = backup(cfg, "before-restore") if cfg.db.exists() else None
            if cfg.db.exists():
                conn = sqlite3.connect(cfg.db, timeout=20)
                try:
                    if conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] != 0:
                        raise ValueError("Database still has active clients; restore cancelled")
                finally:
                    conn.close()
            for suffix in ("-wal", "-shm"):
                Path(str(cfg.db) + suffix).unlink(missing_ok=True)
            private_file(staged, cfg)
            os.replace(staged, cfg.db)
    finally:
        staged.unlink(missing_ok=True)
    print(f"Restored {source}. Safety copy: {safety or 'no previous database'}")
    if was_running:
        service.start()


def update(cfg, service):
    cfg.validate()
    import pwd
    owner = pwd.getpwuid(cfg.root.stat().st_uid)
    git = ["git", "-C", str(cfg.root)]
    if os.geteuid() == 0 and owner.pw_uid != 0:
        git = ["sudo", "-H", "-u", owner.pw_name, *git]
    if call([*git, "status", "--porcelain", "--untracked-files=no"]).stdout.strip():
        raise ValueError("Tracked files have local changes; update cancelled")
    if call([*git, "branch", "--show-current"]).stdout.strip() != "main":
        raise ValueError("Automatic update expects branch main")
    backup(cfg, "before-update")
    was_running = service.running()
    service.stop()
    # Pull as the repository owner, so sudo does not leave root-owned Git files.
    call([*git, "pull", "--ff-only", "origin", "main"])
    print("Code updated; .env, database, backups and logs are preserved.")
    if was_running:
        service.start()


def run(cfg):
    cfg.validate()
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        raise ValueError("Do not run the application as root; install the service to run it as the repository owner")
    os.chdir(cfg.root)
    os.environ.update(cfg.values)
    os.environ.update(PORT=str(cfg.port), HOST=cfg.host, DATABASE_PATH=str(cfg.db), DEV_MODE="0")
    def automatic_backups():
        # Initial copy after startup, then daily by default. No automatic deletion.
        time.sleep(60)
        while True:
            try:
                backup(cfg, "auto")
            except Exception as exc:
                print(f"Automatic backup failed: {type(exc).__name__}; run server.py backup", flush=True)
            time.sleep(float(cfg.values.get("BACKUP_INTERVAL_HOURS", "24")) * 3600)
    threading.Thread(target=automatic_backups, daemon=True).start()
    runpy.run_path(str(cfg.root / "app.py"), run_name="__main__")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env", type=Path, help="Path to .env (default: project/.env)")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("init", "install", "run", "start", "stop", "restart", "status", "backup", "save", "update"):
        sub.add_parser(name)
    sub.add_parser("restore").add_argument("file", type=Path)
    sub.add_parser("logs").add_argument("--follow", action="store_true")
    doctor = sub.add_parser("doctor")
    checks = doctor.add_mutually_exclusive_group()
    checks.add_argument("--public", action="store_true")
    checks.add_argument("--bot", action="store_true", help="Show configured bot username and ID, never its token")
    args = parser.parse_args(argv)
    try:
        if args.command == "init":
            path = (args.env or ROOT / ".env").expanduser().resolve()
            if path.exists():
                print("Existing .env preserved; edit it locally.")
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("x", encoding="utf-8") as handle:
                    handle.write((ROOT / ".env.example").read_text(encoding="utf-8"))
                path.chmod(0o600)
                print("Created .env. Set BOT_TOKEN before installation.")
            return 0
        cfg = settings(args.env)
        if args.command in ("run", "start", "restart", "update", "doctor"):
            configure_tls(cfg)
        if args.command in ("backup", "save"):
            backup(cfg)
        elif args.command == "run":
            run(cfg)
        elif args.command == "doctor":
            cfg.validate()
            if args.bot:
                identity = bot_identity(cfg)
                print(f"Configured bot: @{identity['username']} (ID {identity['id']}). Open the Mini App from this exact bot.")
                print("Token source: " + ("BOT_TOKEN environment override" if "BOT_TOKEN" in os.environ else str(cfg.env_file)))
            else:
                url = cfg.values["APP_URL"] if args.public else local_url(cfg)
                if not health(url):
                    raise ValueError("Health response is not a healthy Udarny Efir database")
                print(f"OK: {'public HTTPS (certificate verified)' if args.public else 'local HTTP'}, Udarny Efir, SQLite")
        elif args.command == "logs":
            if platform.system() == "Linux":
                command = ["journalctl", "-u", UNIT, "--no-pager", "-n", "100"] + (["-f"] if args.follow else [])
                subprocess.run(command, check=True)
            else:
                files = [p for p in (cfg.logs / "server.log", cfg.logs / "error.log") if p.is_file()]
                if not files:
                    print("No log files yet.")
                elif args.follow:
                    subprocess.run(["tail", "-n", "100", "-f", *map(str, files)], check=True)
                else:
                    for path in files:
                        print(f"--- {path.name} ---")
                        with path.open(encoding="utf-8", errors="replace") as handle:
                            print("".join(deque(handle, maxlen=100)))
        else:
            service = Service(cfg)
            if args.command == "install":
                service.install()
            elif args.command == "start":
                service.start()
            elif args.command == "stop":
                service.stop()
            elif args.command == "restart":
                cfg.validate()
                if cfg.db.exists():
                    backup(cfg, "before-restart")
                service.stop()
                service.start()
            elif args.command == "status":
                print(f"Service: {'running' if service.running() else 'stopped'}; DB: {cfg.db}")
                return 0 if service.running() else 1
            elif args.command == "restore":
                restore(cfg, args.file, service)
            elif args.command == "update":
                update(cfg, service)
        return 0
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
        # HTTP exceptions can carry URLs; never print arbitrary exceptions/tokens.
        if isinstance(exc, ValueError) and not isinstance(exc, json.JSONDecodeError):
            print(f"Error: {exc}", file=sys.stderr)
        else:
            print(f"Operation failed ({type(exc).__name__}); check configuration, permissions and server.py logs", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
