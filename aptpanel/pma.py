"""Run phpMyAdmin through a dedicated local PHP-FPM pool."""
from http import HTTPStatus
from mimetypes import guess_type
import os
from pathlib import Path
import re
import subprocess
from threading import Thread, Timer
from urllib.parse import quote, urlsplit

ROOT = Path("/usr/share/phpmyadmin")
PREFIX = "/phpmyadmin/"
SOCKET = Path("/run/aptpanel-pma/backend.sock")
STATIC_ROOTS = (ROOT, Path("/usr/share/javascript"), Path("/usr/share/fonts"))
SCRIPTS = {"index.php", "url.php", "js/messages.php", "show_config_errors.php"}
STATIC = {".js", ".css", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg",
          ".ico", ".woff", ".woff2", ".ttf", ".map"}


def launch():
    candidates = []
    for binary in Path("/usr/sbin").glob("php-fpm*"):
        match = re.fullmatch(r"php-fpm(\d+)\.(\d+)", binary.name)
        if match:
            version = ".".join(match.groups())
            root = Path("/etc/php") / version / "fpm"
            if (root / "php.ini").is_file():
                candidates.append((tuple(map(int, match.groups())), binary, root))
    for _, binary, root in sorted(candidates, reverse=True):
        environment = dict(os.environ, PHP_INI_SCAN_DIR=str(root / "conf.d"))
        args = [str(binary), "-c", str(root / "php.ini")]
        probe = subprocess.run([*args, "-m"], env=environment, capture_output=True, text=True, timeout=10)
        if probe.returncode == 0 and {"mysqli", "session", "mbstring"} <= set(probe.stdout.splitlines()):
            os.execve(binary, [*args, "-y", "/usr/lib/aptpanel/aptpanel-pma-fpm.conf", "-F"], environment)
    raise ValueError("请为 PHP-FPM 安装并启用 mysqli、session 和 mbstring。")


def cookie_header(value):
    name = value.split("=", 1)[0].strip()
    if not name or name.lower().startswith("__host-") or name.lower() == "aptpanel":
        return None
    pieces = [piece.strip() for piece in value.split(";")]
    attributes = [piece for piece in pieces[1:]
                  if piece.partition("=")[0].lower() not in {"domain", "path", "secure", "samesite"}]
    return "; ".join([pieces[0], *attributes, "Path=/phpmyadmin/", "Secure", "SameSite=Strict"])


def close_backend(process, deadline):
    deadline.cancel()
    if process.poll() is None:
        try:
            process.kill()
        except ProcessLookupError:
            pass
    process.stdout.close()
    process.wait()


def feed_request(process, body):
    try:
        with process.stdin as stream:
            stream.write(body)
    except BrokenPipeError:
        pass


def response_body(process, deadline):
    try:
        while chunk := process.stdout.read1(65536):
            yield chunk
    finally:
        close_backend(process, deadline)


def application(environ, start_response, respond, origin, panel_cookie):
    method = environ["REQUEST_METHOD"]
    if method not in {"GET", "HEAD", "POST"}:
        return respond(start_response, "405 Method Not Allowed")
    if ((method == "POST" and environ.get("HTTP_ORIGIN") != origin)
            or environ.get("HTTP_SEC_FETCH_SITE") in {"cross-site", "same-site"}
            or environ.get("HTTP_SERVICE_WORKER")):
        return respond(start_response, "403 Forbidden")
    relative = environ["PATH_INFO"].removeprefix(PREFIX) or "index.php"
    if any(item in {".", "..", ""} for item in relative.split("/")) or "\\" in relative:
        return respond(start_response, "404 Not Found")
    path = ROOT / relative
    if relative not in SCRIPTS:
        resolved = path.resolve()
        if (method not in {"GET", "HEAD"} or path.suffix.lower() not in STATIC
                or resolved.suffix.lower() not in STATIC
                or not any(resolved.is_relative_to(root) for root in STATIC_ROOTS)
                or not resolved.is_file()):
            return respond(start_response, "404 Not Found")
        return respond(start_response, "200 OK", resolved.read_bytes() if method == "GET" else b"",
                       content_type=guess_type(path.name)[0] or "application/octet-stream")
    if not SOCKET.exists() or not path.is_file():
        return respond(start_response, "503 Service Unavailable", "<p>phpMyAdmin 暂不可用。请检查 aptpanel-pma.service。</p>")
    try:
        size = int(environ.get("CONTENT_LENGTH") or "0")
        if not 0 <= size <= 34 * 1024 * 1024:
            return respond(start_response, "413 Content Too Large")
    except ValueError:
        return respond(start_response, "400 Bad Request")
    parsed = urlsplit(origin)
    script = PREFIX + relative
    query = environ.get("QUERY_STRING", "")
    cookies = "; ".join(part.strip() for part in environ.get("HTTP_COOKIE", "").split(";")
                        if part.strip().split("=", 1)[0] != panel_cookie)
    env = {
        "PATH": "/usr/bin:/bin", "SCRIPT_FILENAME": str(path), "SCRIPT_NAME": script,
        "DOCUMENT_ROOT": str(ROOT), "REQUEST_METHOD": method, "QUERY_STRING": query,
        "REQUEST_URI": quote(environ["PATH_INFO"].encode("latin-1"), safe="/") + ("?" + query if query else ""),
        "CONTENT_TYPE": environ.get("CONTENT_TYPE", ""), "CONTENT_LENGTH": str(size),
        "HTTPS": "on", "REQUEST_SCHEME": "https", "SERVER_NAME": parsed.hostname or "",
        "SERVER_PORT": str(parsed.port or 443), "SERVER_PROTOCOL": "HTTP/1.1",
        "GATEWAY_INTERFACE": "CGI/1.1", "REMOTE_ADDR": environ.get("REMOTE_ADDR", ""),
        "HTTP_HOST": parsed.netloc, "HTTP_COOKIE": cookies,
        "HTTP_USER_AGENT": environ.get("HTTP_USER_AGENT", ""),
    }
    process = deadline = None
    try:
        request = environ["wsgi.input"].read(size)
        if len(request) != size:
            return respond(start_response, "400 Bad Request")
        process = subprocess.Popen(["/usr/bin/cgi-fcgi", "-bind", "-connect", str(SOCKET)], env=env,
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        deadline = Timer(65, process.kill)
        deadline.daemon = True
        deadline.start()
        Thread(target=feed_request, args=(process, request), daemon=True).start()
        lines = []
        consumed = 0
        while True:
            line = process.stdout.readline(65537 - consumed)
            consumed += len(line)
            if not line or consumed > 65536:
                raise ValueError()
            if line in {b"\r\n", b"\n"}:
                break
            lines.append(line.decode("latin-1").rstrip("\r\n"))
        headers = [("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff"),
                   ("Referrer-Policy", "same-origin"),
                   ("Content-Security-Policy", "frame-ancestors 'none'; object-src 'none'; base-uri 'none'")]
        status = "200 OK"
        for line in lines:
            name, _, value = line.partition(":")
            value = value.strip()
            if name.lower() == "status":
                code = int(value.split()[0])
                status = f"{code} {HTTPStatus(code).phrase}"
            elif name.lower() == "location":
                redirect = urlsplit(value)
                if (redirect.scheme and redirect.scheme != "https" or
                        redirect.netloc and redirect.netloc != parsed.netloc or
                        redirect.path.startswith("/") and not redirect.path.startswith(PREFIX) or
                        "\\" in value or ".." in redirect.path.split("/")):
                    raise ValueError()
                headers.append(("Location", value))
            elif name.lower() == "set-cookie":
                cookie = cookie_header(value)
                if cookie:
                    headers.append(("Set-Cookie", cookie))
            elif name.lower() in {"content-type", "content-disposition", "content-security-policy",
                                  "content-encoding", "pragma", "expires"}:
                headers.append((name, value))
    except (OSError, ValueError, subprocess.SubprocessError):
        if process is not None:
            close_backend(process, deadline)
        return respond(start_response, "502 Bad Gateway", "<p>phpMyAdmin 请求失败。</p>")
    start_response(status, headers)
    if method == "HEAD":
        close_backend(process, deadline)
        return []
    return response_body(process, deadline)
