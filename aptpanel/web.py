import json
import os
from pathlib import Path
import secrets
from http.cookies import CookieError, SimpleCookie
from threading import Lock
from time import monotonic
from urllib.parse import parse_qs

from .cli import load, url
from .dashboard import STYLE, SCRIPT, overview
from .metrics import sample
from .pages import page
from .security import password_matches

state = Path(os.environ["APTPANEL_STATE_DIR"])
config = load(state)
origin = url(config)
sessions = {}
session_lock = Lock()
login_lock = Lock()
next_login = 0.0
session_lifetime = 8 * 3600
cookie_flags = "Path=/; Secure; HttpOnly; SameSite=Strict"
totp_field = '<label>身份验证器验证码或恢复码 <input name="otp" autocomplete="one-time-code" required></label>' if config.get("totp") else ""
login_form = """<h1>AptPanel</h1><form method="post" action="/login">
<label>用户名 <input name="username" autocomplete="username" required></label>
<label>密码 <input name="password" type="password" autocomplete="current-password" required></label>
""" + totp_field + "<button>登录</button></form>"


def respond(start_response, status, body="", extra=(), content_type="text/html; charset=utf-8"):
    headers = [
        ("Content-Type", content_type),
        ("Cache-Control", "no-store"),
        ("Content-Security-Policy", "default-src 'none'; style-src 'self'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"),
        ("X-Content-Type-Options", "nosniff"),
    ]
    start_response(status, headers + list(extra))
    if content_type != "text/html; charset=utf-8":
        return [body if isinstance(body, bytes) else body.encode()]
    if not body:
        return [b""]
    return [('<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
             '<meta name="viewport" content="width=device-width, initial-scale=1">'
             '<title>AptPanel</title><link rel="stylesheet" href="/style.css">' + body + "</html>").encode()]


def current_session(environ):
    try:
        cookie = SimpleCookie(environ.get("HTTP_COOKIE", ""))
    except CookieError:
        return ""
    item = cookie.get("__Host-aptpanel")
    return item.value if item else ""


def login(environ, start_response, old_token):
    global next_login
    if environ.get("CONTENT_TYPE", "").partition(";")[0] != "application/x-www-form-urlencoded":
        return respond(start_response, "415 Unsupported Media Type")
    try:
        size = int(environ.get("CONTENT_LENGTH") or 0)
        if not 0 < size <= 8192:
            raise ValueError()
        fields = parse_qs(environ["wsgi.input"].read(size).decode("ascii"), max_num_fields=3)
        username, = fields["username"]
        password, = fields["password"]
        otp, = fields.get("otp", [""])
        if len(username) > 64 or len(password) > 256 or len(otp) > 32:
            raise ValueError()
    except (ValueError, KeyError):
        return respond(start_response, "400 Bad Request")

    if not login_lock.acquire(blocking=False):
        return respond(start_response, "429 Too Many Requests", extra=(("Retry-After", "2"),))
    try:
        if monotonic() < next_login:
            return respond(start_response, "429 Too Many Requests", extra=(("Retry-After", "2"),))
        valid = password_matches(password, config["password"])
        if valid and username == config["username"] and config.get("totp"):
            from .totp import verify
            valid = verify(state, config["totp"], otp.strip())
        if not valid or username != config["username"]:
            next_login = monotonic() + 2
            return respond(start_response, "401 Unauthorized", "<p>用户名、密码或验证码不正确。</p>" + login_form)
    finally:
        login_lock.release()

    token = secrets.token_urlsafe(32)
    with session_lock:
        now = monotonic()
        for key, expires in list(sessions.items()):
            if expires <= now:
                del sessions[key]
        sessions.pop(old_token, None)
        if len(sessions) >= 128:
            del sessions[next(iter(sessions))]
        sessions[token] = now + session_lifetime
    return respond(start_response, "303 See Other", extra=(
        ("Location", "/"),
        ("Set-Cookie", f"__Host-aptpanel={token}; {cookie_flags}"),
    ))


def application(environ, start_response):
    route = environ["REQUEST_METHOD"], environ["PATH_INFO"]
    token = current_session(environ)
    if route in {("POST", "/login"), ("POST", "/logout")}:
        if environ.get("HTTP_ORIGIN") != origin:
            return respond(start_response, "403 Forbidden")
        if route[1] == "/login":
            return login(environ, start_response, token)
        with session_lock:
            sessions.pop(token, None)
        return respond(start_response, "303 See Other", extra=(
            ("Location", "/"),
            ("Set-Cookie", f"__Host-aptpanel=; Max-Age=0; {cookie_flags}"),
        ))
    if route == ("GET", "/style.css"):
        return respond(start_response, "200 OK", STYLE, content_type="text/css")
    with session_lock:
        authenticated = sessions.get(token, 0) > monotonic()
    if route == ("GET", "/"):
        return respond(start_response, "200 OK", overview(config["username"]) if authenticated else login_form)
    if not authenticated:
        return respond(start_response, "401 Unauthorized")
    if route[1] in {"/files", "/phpmyadmin"} and route[0] == "GET":
        return respond(start_response, "303 See Other", extra=(("Location", route[1] + "/"),))
    if route[1].startswith("/files/"):
        from .file_proxy import proxy
        return proxy(environ, start_response, respond, origin, config["username"])
    if route[1].startswith("/phpmyadmin/"):
        from .pma import application as phpmyadmin
        return phpmyadmin(environ, start_response, respond, origin, "__Host-aptpanel")
    if route == ("GET", "/overview.js"):
        return respond(start_response, "200 OK", SCRIPT, content_type="text/javascript")
    if route == ("GET", "/api/metrics"):
        try:
            return respond(start_response, "200 OK", json.dumps(sample()), content_type="application/json")
        except (OSError, ValueError, KeyError):
            return respond(start_response, "503 Service Unavailable")
    if route[1] in {"/environment", "/php", "/sites", "/databases", "/certificates", "/settings"}:
        fields = None
        if route[0] == "POST":
            if environ.get("HTTP_ORIGIN") != origin:
                return respond(start_response, "403 Forbidden")
            if environ.get("CONTENT_TYPE", "").partition(";")[0] != "application/x-www-form-urlencoded":
                return respond(start_response, "415 Unsupported Media Type")
            try:
                size = int(environ.get("CONTENT_LENGTH") or 0)
                if not 0 < size <= 600_000:
                    raise ValueError()
                values = parse_qs(environ["wsgi.input"].read(size).decode("ascii"),
                                  max_num_fields=10, keep_blank_values=True)
                if any(len(value) != 1 for value in values.values()):
                    raise ValueError()
                fields = {key: value[0] for key, value in values.items()}
            except ValueError:
                return respond(start_response, "400 Bad Request")
        elif route[0] != "GET":
            return respond(start_response, "405 Method Not Allowed")
        try:
            query = {key: value[0] for key, value in
                     parse_qs(environ.get("QUERY_STRING", ""), max_num_fields=6).items()}
        except ValueError:
            return respond(start_response, "400 Bad Request")
        return respond(start_response, "200 OK", page(route[1], config, fields, query if fields is None else None))
    return respond(start_response, "404 Not Found")
