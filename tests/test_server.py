import io
from contextlib import closing
import json
from pathlib import Path
import plistlib
import sqlite3
import socket
import ssl
import tempfile
from types import SimpleNamespace
import unittest
import urllib.error
from unittest.mock import patch

import server


class FakeService:
    def __init__(self):
        self.calls = []

    def running(self):
        return True

    def stop(self):
        self.calls.append("stop")

    def start(self):
        self.calls.append("start")


class ServerTests(unittest.TestCase):
    def setUp(self):
        printer = patch("builtins.print")
        printer.start()
        self.addCleanup(printer.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cfg = server.Settings(self.root, self.root / ".env", {
            "BOT_TOKEN": "1234:test-secret-never-in-service-files",
            "APP_URL": "https://test.example/", "PORT": "8766", "DEV_MODE": "0",
        })
        self.cfg.db.parent.mkdir()
        self.conn = sqlite3.connect(self.cfg.db)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript("""
            CREATE TABLE users(id INTEGER PRIMARY KEY);
            CREATE TABLE progress(user_id INTEGER, word_id TEXT);
            CREATE TABLE rounds(id TEXT);
            CREATE TABLE learning_rewards(user_id INTEGER, xp INTEGER);
            INSERT INTO users VALUES(101);
            INSERT INTO learning_rewards VALUES(101, 70);
        """)
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_literal_env_quotes_and_no_shell_execution(self):
        path = self.root / ".env"
        path.write_text("BOT_TOKEN='abc#d=e'\nBACKUP_DIR='folder with spaces'\nPORT=8766 # comment\nLITERAL=$(echo)\n", encoding="utf-8")
        env = server.read_env(path)
        self.assertEqual(env["BOT_TOKEN"], "abc#d=e")
        self.assertEqual(env["BACKUP_DIR"], "folder with spaces")
        self.assertEqual(env["PORT"], "8766")
        self.assertEqual(env["LITERAL"], "$(echo)")

    def test_explicit_ca_file_is_validated_and_applied_for_cli_and_daemon(self):
        roots = ssl.create_default_context().get_ca_certs(binary_form=True)
        if not roots:
            self.skipTest("No platform root certificates available for a PEM fixture")
        pem = self.root / "ca.pem"
        pem.write_text(ssl.DER_cert_to_PEM_cert(roots[0]), encoding="ascii")
        self.cfg.values["SSL_CERT_FILE"] = "ca.pem"
        with patch.dict("os.environ"):
            server.configure_tls(self.cfg)
            self.assertEqual(server.os.environ["SSL_CERT_FILE"], str(pem.resolve()))
            self.assertEqual(self.cfg.values["SSL_CERT_FILE"], str(pem.resolve()))
            context = ssl.create_default_context()
            self.assertTrue(context.check_hostname)
            self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)

    def test_invalid_ca_file_does_not_replace_existing_environment(self):
        pem = self.root / "broken.pem"
        pem.write_text("not a PEM bundle", encoding="ascii")
        self.cfg.values["SSL_CERT_FILE"] = "broken.pem"
        with patch.dict("os.environ", {"SSL_CERT_FILE": "unchanged-existing-value"}):
            with self.assertRaisesRegex(ValueError, "valid PEM"):
                server.configure_tls(self.cfg)
            self.assertEqual(server.os.environ["SSL_CERT_FILE"], "unchanged-existing-value")

    def test_bad_ca_configuration_does_not_block_stop(self):
        service = FakeService()
        self.cfg.values["SSL_CERT_FILE"] = "missing.pem"
        with patch("server.settings", return_value=self.cfg), patch("server.Service", return_value=service):
            self.assertEqual(server.main(["stop"]), 0)
        self.assertEqual(service.calls, ["stop"])

    def test_backup_copies_committed_wal_and_every_table(self):
        self.conn.execute("INSERT INTO learning_rewards VALUES(102, 90)")
        self.conn.commit()
        self.assertTrue(Path(str(self.cfg.db) + "-wal").is_file())
        path = server.backup(self.cfg)
        with closing(sqlite3.connect(path)) as restored:
            self.assertEqual(restored.execute("SELECT SUM(xp) FROM learning_rewards").fetchone()[0], 160)
        info = json.loads(path.with_suffix(".json").read_text())
        self.assertEqual(info["sha256"], server.sha256(path))

    def test_restore_keeps_safety_copy_and_all_progress(self):
        path = server.backup(self.cfg)
        self.conn.execute("INSERT INTO users VALUES(202)")
        self.conn.commit()
        self.conn.close()
        service = FakeService()
        server.restore(self.cfg, path, service)
        self.assertEqual(service.calls, ["stop", "start"])
        with closing(sqlite3.connect(self.cfg.db)) as restored:
            self.assertEqual(restored.execute("SELECT COUNT(*) FROM users").fetchone()[0], 1)
            self.assertEqual(restored.execute("SELECT SUM(xp) FROM learning_rewards").fetchone()[0], 70)
        safety = next(self.cfg.backups.glob("*before-restore.sqlite3"))
        with closing(sqlite3.connect(safety)) as previous:
            self.assertEqual(previous.execute("SELECT COUNT(*) FROM users").fetchone()[0], 2)

    def test_corrupt_or_unrelated_backup_never_stops_service(self):
        service = FakeService()
        broken = self.root / "broken.sqlite3"
        broken.write_bytes(b"not a database")
        with self.assertRaises((ValueError, sqlite3.Error)):
            server.restore(self.cfg, broken, service)
        self.assertEqual(service.calls, [])
        unrelated = self.root / "other.sqlite3"
        sqlite3.connect(unrelated).close()
        with self.assertRaises(ValueError):
            server.restore(self.cfg, unrelated, service)
        self.assertEqual(service.calls, [])

    def test_modified_backup_rejected_before_stopping(self):
        path = server.backup(self.cfg)
        with closing(sqlite3.connect(path)) as modified:
            modified.execute("INSERT INTO users VALUES(303)")
            modified.commit()
        service = FakeService()
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            server.restore(self.cfg, path, service)
        self.assertEqual(service.calls, [])

    def test_duplicate_database_process_is_rejected(self):
        with server.instance_lock(self.cfg.db):
            with self.assertRaises(ValueError):
                with server.instance_lock(self.cfg.db):
                    self.fail("A second writer obtained the instance lock")
        with server.instance_lock(self.cfg.db):
            pass

    def test_service_files_do_not_embed_tokens(self):
        data = server.service_document(self.cfg, "Darwin", "ivan", python="/a path/python3")
        plist = plistlib.loads(data)
        self.assertEqual(plist["UserName"], "ivan")
        self.assertTrue(plist["KeepAlive"])
        self.assertEqual(plist["ProgramArguments"][0], "/a path/python3")
        self.assertEqual(plist["ProgramArguments"][-1], "run")
        self.assertNotIn(self.cfg.values["BOT_TOKEN"].encode(), data)
        unit = server.service_document(self.cfg, "Linux", "ubuntu", python="/a path/python3")
        self.assertIn(b'ExecStart="/a path/python3"', unit)
        self.assertIn(b"User=ubuntu", unit)
        self.assertIn(b"Restart=on-failure", unit)
        self.assertNotIn(self.cfg.values["BOT_TOKEN"].encode(), unit)

    def test_development_or_insecure_public_config_rejected(self):
        self.cfg.validate()
        for key, value in (("DEV_MODE", "1"), ("APP_URL", "http://test.example/"), ("APP_URL", "https://test.example/subpath/"), ("PORT", "70000"), ("BACKUP_INTERVAL_HOURS", "0")):
            old = self.cfg.values.get(key)
            self.cfg.values[key] = value
            with self.assertRaises(ValueError):
                self.cfg.validate()
            if old is None:
                self.cfg.values.pop(key)
            else:
                self.cfg.values[key] = old

    def test_health_requires_database_and_correct_service_identity(self):
        for payload, expected in (({"service": "udarnik-efir", "status": "ok", "database": "ok"}, True), ({"status": "ok"}, False), ([], False), ({"service": "udarnik-efir", "status": "ok", "database": "unavailable"}, False)):
            with patch("server.urllib.request.urlopen", return_value=io.BytesIO(json.dumps(payload).encode())):
                self.assertEqual(server.health("https://test.example/"), expected)
        with patch("server.urllib.request.urlopen", return_value=io.BytesIO(b"<html>Router login</html>")):
            with self.assertRaises(ValueError):
                server.health("https://test.example/")

    def test_dirty_update_does_not_stop_or_change_database(self):
        service = FakeService()
        owner = SimpleNamespace(pw_name="ivan", pw_uid=1000)
        with patch.dict("sys.modules", {"pwd": SimpleNamespace(getpwuid=lambda _: owner)}), patch("server.os.geteuid", return_value=1000, create=True), patch("server.call", return_value=SimpleNamespace(stdout=" M README.md")):
            with self.assertRaisesRegex(ValueError, "local changes"):
                server.update(self.cfg, service)
        self.assertEqual(service.calls, [])
        self.assertFalse(self.cfg.backups.exists())

    def test_bot_identity_only_returns_bot_id_and_username(self):
        payload = {"ok": True, "result": {"id": 1234, "is_bot": True, "username": "vanyastestbot", "first_name": "Test"}}
        with patch("server.urllib.request.urlopen", return_value=io.BytesIO(json.dumps(payload).encode())):
            identity = server.bot_identity(self.cfg)
        self.assertEqual(identity, {"id": 1234, "username": "vanyastestbot"})
        self.assertNotIn(self.cfg.values["BOT_TOKEN"], json.dumps(identity))

    def test_bot_identity_errors_do_not_expose_token_url(self):
        token = self.cfg.values["BOT_TOKEN"]
        error = urllib.error.HTTPError("https://api.telegram.org/bot" + token + "/getMe", 401, "Unauthorized", {}, None)
        with patch("server.urllib.request.urlopen", side_effect=error):
            with self.assertRaisesRegex(ValueError, "HTTP 401") as raised:
                server.bot_identity(self.cfg)
        self.assertNotIn(token, str(raised.exception))

    def test_bot_identity_distinguishes_tls_dns_timeouts_and_non_json(self):
        certificate = ssl.SSLCertVerificationError(1, "certificate verify failed")
        certificate.verify_message = "unable to get local issuer certificate"
        cases = [(certificate, "Python CA certificates"), (socket.gaierror(-2, "Name not known"), "DNS lookup failed"), (TimeoutError(), "timed out"), (ConnectionRefusedError(), "connection refused")]
        for reason, message in cases:
            with self.subTest(message=message), patch("server.urllib.request.urlopen", side_effect=urllib.error.URLError(reason)):
                with self.assertRaisesRegex(ValueError, message) as raised:
                    server.bot_identity(self.cfg)
                self.assertNotIn(self.cfg.values["BOT_TOKEN"], str(raised.exception))
        with patch("server.urllib.request.urlopen", return_value=io.BytesIO(b"<html>Network filter</html>")):
            with self.assertRaisesRegex(ValueError, "not JSON"):
                server.bot_identity(self.cfg)

    def test_health_errors_distinguish_proxy_dns_tls_and_timeout(self):
        certificate = ssl.SSLCertVerificationError(1, "certificate verify failed")
        certificate.verify_message = "unable to get local issuer certificate"
        failures = [
            (urllib.error.HTTPError("https://test.example/healthz", 502, "Bad Gateway", {}, None), "HTTP 502"),
            (urllib.error.URLError(socket.gaierror(-2, "Name not known")), "DNS lookup failed"),
            (urllib.error.URLError(certificate), "Python CA certificates"),
            (urllib.error.URLError(ConnectionRefusedError()), "Connection refused"),
            (urllib.error.URLError(TimeoutError()), "Connection timed out"),
            (TimeoutError(), "Response timed out"),
        ]
        for error, message in failures:
            with self.subTest(message=message), patch("server.urllib.request.urlopen", side_effect=error):
                with self.assertRaisesRegex(ValueError, message):
                    server.health("https://test.example/")

    def test_public_health_rejects_redirect_to_plain_http(self):
        class Redirect(io.BytesIO):
            def geturl(self):
                return "http://test.example/healthz"
        response = Redirect(b'{"service":"udarnik-efir","status":"ok","database":"ok"}')
        with patch("server.urllib.request.urlopen", return_value=response):
            with self.assertRaisesRegex(ValueError, "plain HTTP"):
                server.health("https://test.example/")

    def test_failed_pull_leaves_backup_and_never_claims_restart(self):
        service = FakeService()
        owner = SimpleNamespace(pw_name="ivan", pw_uid=1000)
        responses = [SimpleNamespace(stdout=""), SimpleNamespace(stdout="main\n"), ValueError("git pull failed")]
        with patch.dict("sys.modules", {"pwd": SimpleNamespace(getpwuid=lambda _: owner)}), patch("server.os.geteuid", return_value=1000, create=True), patch("server.call", side_effect=responses):
            with self.assertRaisesRegex(ValueError, "pull failed"):
                server.update(self.cfg, service)
        self.assertEqual(service.calls, ["stop"])
        saved = next(self.cfg.backups.glob("*before-update.sqlite3"))
        server.check_database(saved)


if __name__ == "__main__":
    unittest.main()
