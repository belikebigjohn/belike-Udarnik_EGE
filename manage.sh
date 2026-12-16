#!/usr/bin/env bash
# Ubuntu 24.04 deployment only; application sources are never rewritten.
set -Eeuo pipefail
umask 077
ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
SELF="$ROOT/manage.sh"
PY="$ROOT/.venv/bin/python"
UNIT=udarnik-efir.service

help() {
    cat <<'HELP'
Usage: sudo bash manage.sh COMMAND
  install  Install Ubuntu dependencies, venv, systemd service and daily timer;
           enable boot startup and start the bot. Existing .env/data are kept.
  start    Start and verify local HTTP/database health.
  stop     Stop, then save an integrity-checked backup; keep boot startup.
  restart  Stop, back up final committed data, then start and verify health.
  status   Show service and backup timer state (nonzero if bot is inactive).
  logs     Follow service and backup logs; Ctrl+C leaves the bot running.
  backup   Online SQLite backup with integrity check and SHA-256 metadata.
  help     Show this help (also the default without arguments).

Before install: clone as an ordinary user into a permanent directory,
create .env from .env.example and configure BOT_TOKEN / APP_URL / PORT.
Never run another poller with the same token, including on the old Mac.
See docs/UBUNTU_SERVER.md for migration, HTTPS, recovery and limitations.
HELP
}
fail() { printf 'Error: %s\n' "$*" >&2; exit 1; }
command=${1:-help}
[[ $# -le 1 ]] || { help >&2; exit 2; }
case "$command" in
    help|-h|--help) help; exit 0 ;;
    install|start|stop|restart|status|logs|backup|__run|__backup|__poststop) ;;
    *) help >&2; exit 2 ;;
esac

# Private systemd entry points use the same literal dotenv parser as server.py.
# No shell sourcing of secrets; failures never print exception URLs or tokens.
internal() {
    [[ -x "$PY" ]] || fail 'Virtual environment missing; run install.'
    exec "$PY" - "$ROOT" "$1" <<'PYTHON'
import fcntl
import os
from pathlib import Path
import signal
import sys
import threading

root, mode = Path(sys.argv[1]), sys.argv[2]
sys.path.insert(0, str(root))
import server

try:
    cfg = server.settings(root=root)
    if mode == '__run':
        cfg.validate()
        server.configure_tls(cfg)
        if os.geteuid() == 0:
            raise ValueError('The bot must run as an ordinary user')
        # SIGTERM from systemd becomes the application's existing clean exit path.
        def terminate(*_):
            raise KeyboardInterrupt
        signal.signal(signal.SIGTERM, terminate)
        def thread_failed(args):
            # Startup API failures otherwise leave HTTP alive with a dead bot thread.
            # Do not log the exception: urllib exceptions can contain the bot token.
            print('Worker terminated unexpectedly; requesting service restart.', flush=True)
            os.kill(os.getpid(), signal.SIGTERM)
        threading.excepthook = thread_failed
        server.run(cfg)
    else:
        if not cfg.db.is_file() and mode == '__poststop':
            print('No database was created; nothing to back up.', flush=True)
        else:
            cfg.backups.mkdir(parents=True, exist_ok=True, mode=0o700)
            with (cfg.backups / '.manage-backup.lock').open('a+b') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                server.backup(cfg, 'after-stop' if mode == '__poststop' else 'managed')
except KeyboardInterrupt:
    pass
except Exception as exc:
    print(f'Deployment operation failed ({type(exc).__name__}); check configuration, permissions and disk space.', file=sys.stderr)
    sys.exit(1)
PYTHON
}
case "$command" in __run|__backup|__poststop) internal "$command" ;; esac

[[ $(uname -s) == Linux ]] || fail 'This script requires Ubuntu Server 24.04 LTS.'
[[ $EUID -eq 0 ]] || fail "Use: sudo bash manage.sh $command"
command -v systemctl >/dev/null || fail 'systemd is required.'
[[ -d /run/systemd/system ]] || fail 'Boot Ubuntu with systemd before using this script.'
cd -- "$ROOT"
owner=$(stat -c %u "$ROOT")
[[ $owner != 0 ]] || fail 'Clone the repository as an ordinary user, not root.'
username=$(getent passwd "$owner" | cut -d: -f1)
[[ -n $username ]] || fail 'Repository owner has no local user account.'
as_owner() { runuser -u "$username" -- "$@"; }
control() { systemctl "$@"; }

# Serialize public mutations across concurrent terminal sessions.
case "$command" in
    install|start|stop|restart|backup)
        install -d -m 0700 /run/udarnik-efir-manage
        exec 9>/run/udarnik-efir-manage/control.lock
        flock -n 9 || fail 'Another management operation is running.' ;;
esac

check_installed() {
    [[ -f /etc/systemd/system/$UNIT && -x "$PY" ]] || fail 'Run install first.'
    # Refuse to control a service installed from another checkout / server.py.
    grep -Fqx "# Managed by $SELF" "/etc/systemd/system/$UNIT" ||
        fail 'Service belongs to another installation. See migration instructions.'
}
verify() {
    local attempt pid previous='' stable=0
    for attempt in {1..30}; do
        pid=$(control show "$UNIT" -p MainPID --value)
        if control is-active --quiet "$UNIT" && as_owner "$PY" server.py doctor >/dev/null 2>&1; then
            if [[ $pid != 0 && $pid == "$previous" ]]; then
                stable=$((stable + 1))
                if [[ $stable -ge 3 ]]; then
                    printf 'Running: local HTTP and database are healthy.\n'
                    return 0
                fi
            else
                stable=0
            fi
            previous=$pid
        else
            stable=0
            previous=''
        fi
        sleep 1
    done
    fail 'Local health check failed. Run: sudo bash manage.sh logs'
}
stop_bot() {
    local result
    result=$(control show "$UNIT" -p ActiveState --value)
    if [[ $result == inactive || $result == failed ]]; then
        # A previous failed post-stop backup must not silently count as success.
        as_owner /bin/bash "$SELF" __poststop
    else
        control stop "$UNIT"
        [[ $(control show "$UNIT" -p Result --value) == success ]] ||
            fail 'Stop or final backup failed; service remains stopped. Check logs before restarting.'
    fi
    printf 'Stopped; backup checked. Boot startup remains enabled.\n'
}

case "$command" in
    install)
        # Do not execute /etc/os-release or any project configuration as shell code.
        grep -qx 'ID=ubuntu' /etc/os-release || fail 'Ubuntu is required.'
        grep -Eq '^VERSION_ID="?24\.04"?$' /etc/os-release || fail 'Ubuntu 24.04 LTS is required.'
        [[ $(dpkg --print-architecture) == amd64 ]] || fail 'AMD64 is required.'
        [[ "$ROOT" != *$'\n'* && "$ROOT" != *$'\r'* ]] || fail 'Newlines in installation paths are unsupported.'
        [[ -f server.py && -f app.py && -f requirements.txt ]] || fail 'Incomplete checkout.'
        if [[ -f /etc/systemd/system/$UNIT ]]; then
            grep -Fqx "# Managed by $SELF" "/etc/systemd/system/$UNIT" ||
                fail 'An existing service is not managed by this checkout; migrate explicitly first.'
        fi
        apt-get update
        apt-get install -y --no-install-recommends python3 python3-venv python3-pip ca-certificates util-linux
        if [[ ! -f .env ]]; then
            as_owner python3 server.py init
            fail 'Created .env. Configure it locally, then repeat install; no service has been started.'
        fi
        # Validate before interrupting a previously installed service.
        as_owner python3 - <<'PYTHON'
import server
try:
    cfg = server.settings()
    cfg.validate()
    server.configure_tls(cfg)
except Exception:
    raise SystemExit('Invalid .env or CA bundle; correct it before installation (no values printed).')
PYTHON
        if [[ -f /etc/systemd/system/$UNIT ]]; then stop_bot; fi
        if [[ ! -x "$PY" ]]; then as_owner python3 -m venv "$ROOT/.venv"; fi
        as_owner "$PY" -m pip install --disable-pip-version-check -r requirements.txt
        as_owner "$PY" -m pip check
        # Atomically generate only deployment files in /etc, never application files.
        python3 - "$ROOT" "$username" <<'PYTHON'
import os
from pathlib import Path
import subprocess
import sys
import tempfile

root, user = sys.argv[1:]
def q(value, command=False):
    value = value.replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%')
    if command:
        value = value.replace('$', '$$')
    return '"' + value + '"'
script = q(root + '/manage.sh', command=True)
common = f'User={user}\nWorkingDirectory={q(root)}\nUMask=0077\nNoNewPrivileges=true\nEnvironment=PYTHONUNBUFFERED=1\n'
units = {
    'udarnik-efir.service': f'''# Managed by {root}/manage.sh
[Unit]
Description=Udarny Efir bot and Mini App
Wants=network-online.target
After=network-online.target
StartLimitIntervalSec=0

[Service]
Type=exec
{common}ExecStart=/bin/bash {script} __run
ExecStopPost=/bin/bash {script} __poststop
Restart=always
RestartSec=20s
KillSignal=SIGTERM
KillMode=control-group
TimeoutStopSec=180s
TasksMax=128
MemoryHigh=512M
MemoryMax=1G
CPUWeight=20
StandardOutput=journal
StandardError=journal
LogRateLimitIntervalSec=30s
LogRateLimitBurst=100

[Install]
WantedBy=multi-user.target
''',
    'udarnik-efir-backup.service': f'''# Managed by {root}/manage.sh
[Unit]
Description=Integrity-checked Udarny Efir SQLite backup
After=udarnik-efir.service

[Service]
Type=oneshot
{common}ExecStart=/bin/bash {script} __backup
Nice=10
IOSchedulingClass=idle
TimeoutStartSec=30min
''',
    'udarnik-efir-backup.timer': '''[Unit]
Description=Daily Udarny Efir backup (catch up after downtime)

[Timer]
OnCalendar=daily
Persistent=true
RandomizedDelaySec=15min
Unit=udarnik-efir-backup.service

[Install]
WantedBy=timers.target
''',
}
with tempfile.TemporaryDirectory(prefix='udarnik-units-') as tmp:
    for name, text in units.items():
        Path(tmp, name).write_text(text, encoding='utf-8')
    subprocess.run(['systemd-analyze', 'verify', *[str(Path(tmp, name)) for name in units]], check=True)
    for name in units:
        target = Path('/etc/systemd/system', name)
        stage = target.with_suffix(target.suffix + '.new')
        stage.write_text(units[name], encoding='utf-8')
        stage.chmod(0o644)
        os.replace(stage, target)
PYTHON
        control daemon-reload
        control enable "$UNIT" udarnik-efir-backup.timer
        control start "$UNIT"
        verify
        control start udarnik-efir-backup.timer
        printf 'Installed. Automatic boot startup and daily backups are enabled.\n'
        ;;
    start) check_installed; control start "$UNIT"; verify ;;
    stop) check_installed; stop_bot ;;
    restart) check_installed; stop_bot; control start "$UNIT"; verify ;;
    backup) check_installed; as_owner /bin/bash "$SELF" __backup ;;
    status)
        check_installed
        control --no-pager --full status "$UNIT" udarnik-efir-backup.timer
        ;;
    logs)
        check_installed
        exec journalctl -u "$UNIT" -u udarnik-efir-backup.service -n 100 -f
        ;;
esac
