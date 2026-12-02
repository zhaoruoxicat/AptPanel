from http.cookies import SimpleCookie
from contextlib import redirect_stderr
from io import BytesIO, StringIO
import importlib
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from aptpanel import cli, file_proxy, nativeconfig, operations, pma, sitecert
from aptpanel.security import password_record


class ConfigTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        available = self.root / "sites-available"
        available.mkdir()
        enabled = self.root / "sites-enabled"
        enabled.mkdir()
        self.file = available / "example.conf"
        self.link = enabled / self.file.name
        self.file.write_text("original\n")
        self.revision = nativeconfig.digest(self.file.read_bytes())
        for mock in (patch.object(nativeconfig, "target", return_value=self.file),
                     patch.object(cli, "MANAGED", self.root)):
            mock.start()
            self.addCleanup(mock.stop)

    def test_disabled_site_validated_without_reload(self):
        def validate(engine, name, run, *, reload):
            self.assertFalse(reload)
            self.assertEqual(self.link.resolve(), self.file)
            self.assertEqual(self.file.read_bytes(), b"new\n")

        with patch.object(nativeconfig, "validate", side_effect=validate):
            nativeconfig.save("nginx", self.file.name, self.revision, "new\r\n", None)
        self.assertFalse(os.path.lexists(self.link))
        self.assertEqual(self.file.read_text(), "new\n")
        self.assertEqual(next((self.root / "backups").iterdir()).read_text(), "original\n")

    def test_stale_edit_rejected(self):
        self.file.write_text("ssh edit\n")
        with self.assertRaisesRegex(ValueError, "已被修改"):
            nativeconfig.save("nginx", self.file.name, self.revision, "new", None)
        self.assertEqual(self.file.read_text(), "ssh edit\n")

    def test_reload_failure_rolls_back(self):
        self.link.symlink_to(self.file)
        with patch.object(nativeconfig, "validate",
                          side_effect=[subprocess.CalledProcessError(1, "systemctl"), None]) as check:
            with self.assertRaisesRegex(ValueError, "已恢复原配置"):
                nativeconfig.save("nginx", self.file.name, self.revision, "new", None)
        self.assertEqual(check.call_count, 2)
        self.assertEqual(self.file.read_text(), "original\n")

    def test_traversal_and_php_scope_rejected(self):
        with patch.object(nativeconfig, "target", wraps=self.real_target):
            for engine, filename in (("nginx", "../nginx.conf"), ("php", "8.3/fpm/pool.d/../secret.conf"),
                                     ("php", "8.3/cgi/php.ini")):
                with self.assertRaises(ValueError):
                    nativeconfig.target(engine, filename)

    real_target = staticmethod(nativeconfig.target)


class CertificateTests(unittest.TestCase):
    def test_pem_permissions_and_san(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            cert, key = root / "cert.pem", root / "key.pem"
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                            "-subj", "/CN=example.test", "-addext", "subjectAltName=DNS:example.test",
                            "-keyout", key, "-out", cert], check=True, capture_output=True)
            with patch.object(sitecert, "CUSTOM", root / "private"):
                issued = sitecert.custom_bundle(cert.read_text(), key.read_text(), "", ["example.test"])
                self.assertEqual((issued / "privkey.pem").stat().st_mode & 0o777, 0o600)
                with self.assertRaisesRegex(ValueError, "SAN"):
                    sitecert.custom_bundle(cert.read_text(), key.read_text(), "", ["wrong.test"])
                self.assertEqual(list((root / "private").iterdir()), [issued])


class DatabaseTests(unittest.TestCase):
    def test_custom_password_is_encoded_as_a_single_sql_literal(self):
        password = "custom#pass'word\\long"
        with patch.object(operations, "mysql") as mysql:
            self.assertEqual(operations.reset_database_password("test_user", password), password)
        command = mysql.call_args.args[0]
        self.assertIn("NO_BACKSLASH_ESCAPES", command)
        self.assertIn("IDENTIFIED BY 'custom#pass''word\\long';", command)
        with self.assertRaises(ValueError):
            operations.database_password("password\nwith a newline")


class AptTests(unittest.TestCase):
    def test_rejects_changed_plan(self):
        with patch.object(operations, "install", return_value=(["apt-get"], "new plan")):
            with self.assertRaisesRegex(ValueError, "计划已变化"):
                operations.start_install("nginx", "1", "install", "stale")


class CliStatusTests(unittest.TestCase):
    def test_status_skips_journal_and_preserves_service_exit_code(self):
        with patch("sys.argv", ["aptpanel", "status"]), patch.object(cli.subprocess, "run") as run:
            run.return_value.returncode = 3
            self.assertEqual(cli.main(), 3)
            run.assert_called_once_with(
                ["systemctl", "--no-pager", "--lines=0", "status", "aptpanel.service"],
                timeout=5,
            )

    def test_status_timeout_and_interrupt_are_reported_without_traceback(self):
        for error, exit_code, message in (
            (subprocess.TimeoutExpired("systemctl", 5), 124, "did not finish"),
            (KeyboardInterrupt(), 130, "interrupted"),
        ):
            with self.subTest(exit_code=exit_code), patch("sys.argv", ["aptpanel", "status"]), \
                    patch.object(cli.subprocess, "run", side_effect=error), redirect_stderr(StringIO()) as output:
                with self.assertRaises(SystemExit) as result:
                    cli.main()
                self.assertEqual(result.exception.code, exit_code)
                self.assertIn(message, output.getvalue())
                self.assertNotIn("Traceback", output.getvalue())


class WebTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        root = Path(directory.name)
        (root / "config.json").write_text(json.dumps({
            "username": "admin", "password": password_record("test password"),
            "address": "127.0.0.1", "access_host": "127.0.0.1", "port": 8443,
        }))
        with patch.dict(os.environ, {"APTPANEL_STATE_DIR": directory.name}):
            cls.web = importlib.import_module("aptpanel.web")

    def request(self, method, path, *, cookie="", origin=None, data=None, query="", extra=None):
        body = urlencode(data or {}).encode()
        environ = {
            "REQUEST_METHOD": method, "PATH_INFO": path, "QUERY_STRING": query,
            "HTTP_COOKIE": cookie, "wsgi.input": BytesIO(body),
            "CONTENT_LENGTH": str(len(body)), "CONTENT_TYPE": "application/x-www-form-urlencoded",
        }
        if origin is not None:
            environ["HTTP_ORIGIN"] = origin
        environ.update(extra or {})
        response = []
        content = b"".join(self.web.application(environ, lambda status, headers: response.extend((status, headers))))
        return response[0], dict(response[1]), content

    def test_session_csrf_and_proxy_boundaries(self):
        for path in ("/files/", "/files/sample", "/phpmyadmin/", "/phpmyadmin/index.php", "/api/metrics"):
            self.assertEqual(self.request("GET", path)[0], "401 Unauthorized")
        status, headers, _ = self.request("POST", "/login", origin=self.web.origin,
                                          data={"username": "admin", "password": "test password"})
        self.assertEqual(status, "303 See Other")
        cookies = SimpleCookie(headers["Set-Cookie"])
        key = "__Host-aptpanel"
        cookie = key + "=" + cookies[key].value
        self.assertEqual(self.request("POST", "/files/", cookie=cookie, origin="https://wrong.test")[0], "403 Forbidden")
        self.assertEqual(self.request("GET", "/files/../x", cookie=cookie)[0], "400 Bad Request")
        self.assertEqual(self.request("GET", "/files/x", cookie=cookie, query="delete")[0], "405 Method Not Allowed")
        self.assertEqual(self.request("POST", "/phpmyadmin/", cookie=cookie, origin="https://wrong.test")[0], "403 Forbidden")
        with patch.object(file_proxy, "UnixHTTP") as module:
            connection = module.return_value
            result = connection.getresponse.return_value
            result.status, result.reason = 200, "OK"
            result.getheaders.return_value = [("Content-Type", "text/plain"), ("Set-Cookie", "bad=yes")]
            result.getheader.return_value = None
            result.read.side_effect = [b"download", b""]
            status, headers, body = self.request("GET", "/files/example", cookie=cookie,
                                                 extra={"HTTP_X_FORWARDED_USER": "forged"})
            self.assertEqual((status, body), ("200 OK", b"download"))
            self.assertNotIn("Set-Cookie", headers)
            self.assertNotIn("X-Forwarded-User", connection.request.call_args.args[3])
            self.assertNotIn("Cookie", connection.request.call_args.args[3])
        self.assertEqual(self.request("POST", "/logout", cookie=cookie, origin=self.web.origin)[0], "303 See Other")
        self.assertEqual(self.request("GET", "/files/", cookie=cookie)[0], "401 Unauthorized")

    def test_phpmyadmin_proxy_uses_scoped_cookies(self):
        self.assertIsNone(pma.cookie_header("__Host-aptpanel=forged; Path=/"))
        self.assertEqual(pma.cookie_header("phpMyAdmin=token; Path=/; Domain=example.test; HttpOnly"),
                         "phpMyAdmin=token; HttpOnly; Path=/phpmyadmin/; Secure; SameSite=Strict")

    def test_file_management_landing_follows_installation_state(self):
        _, headers, _ = self.request("POST", "/login", origin=self.web.origin,
                                     data={"username": "admin", "password": "test password"})
        key = "__Host-aptpanel"
        cookie = key + "=" + SimpleCookie(headers["Set-Cookie"])[key].value
        with TemporaryDirectory() as folder, patch.object(file_proxy, "UnixHTTP") as backend:
            program = Path(folder) / "copyparty-sfx.py"
            with patch.object(file_proxy.file_service, "PROGRAM", program):
                status, _, body = self.request("GET", "/files/", cookie=cookie)
                self.assertEqual(status, "200 OK")
                self.assertIn("尚未安装 Copyparty", body.decode())
                self.assertIn("sudo aptpanel install-copyparty", body.decode())
                backend.assert_not_called()

                program.touch()
                connection = backend.return_value
                connection.request.side_effect = ConnectionRefusedError
                status, _, body = self.request("GET", "/files/", cookie=cookie)
                self.assertEqual(status, "503 Service Unavailable")
                self.assertIn("Copyparty 已安装", body.decode())

                connection.request.side_effect = None
                result = connection.getresponse.return_value
                result.status, result.reason = 200, "OK"
                result.getheaders.return_value = [("Content-Type", "text/html")]
                result.getheader.return_value = None
                result.read.side_effect = [b"Copyparty backend", b""]
                status, _, body = self.request("GET", "/files/", cookie=cookie)
                self.assertEqual((status, body), ("200 OK", b"Copyparty backend"))


if __name__ == "__main__":
    unittest.main()
