"""Stream HTTP to the private Copyparty UNIX socket."""
import http.client
import ipaddress
import re
import socket
from urllib.parse import parse_qs, quote, urlsplit

from . import file_service
from .dashboard import navigation

REQUEST_HEADERS = {
    "Accept", "Accept-Encoding", "If-Match", "If-Modified-Since", "If-None-Match",
    "If-Range", "Range", "User-Agent", "X-Up2k-Hash", "X-Up2k-Wark", "X-Up2k-Stat",
    "X-Up2k-Subc", "X-Up2k-Tags",
}
RESPONSE_HEADERS = {
    "content-type", "content-length", "content-encoding", "content-range",
    "content-disposition", "accept-ranges", "etag", "last-modified", "vary",
    "content-security-policy",
}


class UnixHTTP(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(50)
        self.sock.connect("/run/aptpanel-files/backend.sock")


class Body:
    def __init__(self, stream, size):
        self.stream = stream
        self.remaining = size

    def read(self, amount):
        if not self.remaining:
            return b""
        data = self.stream.read(min(self.remaining, amount))
        if not data:
            raise OSError("Incomplete request body")
        self.remaining -= len(data)
        return data


def installation_page(username):
    version = file_service.VERSION
    return (navigation(username) + '<h2>文件管理</h2><p>尚未安装 Copyparty。</p>'
            f'<p>从官方发行页下载 Copyparty {version} 的 <code>copyparty-sfx.py</code>，'
            '核对 SHA-256 后，在 AptPanel 服务器上运行以下命令。</p>'
            f'<p><a rel="noreferrer" href="https://github.com/9001/copyparty/releases/tag/v{version}">'
            f'打开 Copyparty {version} 官方发行页</a></p>'
            '<pre>sudo aptpanel install-copyparty ./copyparty-sfx.py --sha256 SHA256</pre>'
            '<p>将 <code>SHA256</code> 替换为已核对的校验值。安装完成后刷新本页即可管理 <code>/var/www/</code>。</p>'
            '<p><a href="/files/">刷新文件管理</a></p>')


def proxy(environ, start_response, respond, origin, username):
    method, path = environ["REQUEST_METHOD"], environ["PATH_INFO"]
    if method not in {"GET", "HEAD", "POST"}:
        return respond(start_response, "405 Method Not Allowed")
    if method == "POST" and environ.get("HTTP_ORIGIN") != origin:
        return respond(start_response, "403 Forbidden")
    if environ.get("HTTP_SEC_FETCH_SITE") in {"cross-site", "same-site"} or environ.get("HTTP_SERVICE_WORKER"):
        return respond(start_response, "403 Forbidden")
    # Copyparty includes file operations invoked by GET links.
    if environ.get("HTTP_ORIGIN", origin) != origin:
        return respond(start_response, "403 Forbidden")
    if any(part in {".", ".."} for part in path.split("/")) or "\\" in path:
        return respond(start_response, "400 Bad Request")
    parsed = urlsplit(origin)
    try:
        address = str(ipaddress.ip_address(environ.get("REMOTE_ADDR", "")))
    except ValueError:
        address = "127.0.0.1"
    headers = {"Host": parsed.netloc, "X-Forwarded-Host": parsed.netloc,
               "X-Forwarded-Proto": "https", "X-Forwarded-For": address}
    for name in REQUEST_HEADERS:
        value = environ.get("HTTP_" + name.upper().replace("-", "_"))
        if value:
            headers[name] = value
    if environ.get("HTTP_ORIGIN"):
        headers["Origin"] = origin
    for key in ("HTTP_DESTINATION", "HTTP_X_DESTINATION"):
        if environ.get(key):
            destination = urlsplit(environ[key])
            if (destination.netloc and destination.netloc != parsed.netloc) or not destination.path.startswith("/files/"):
                return respond(start_response, "400 Bad Request")
            headers["Destination" if key == "HTTP_DESTINATION" else "X-Destination"] = environ[key]
    try:
        size = int(environ.get("CONTENT_LENGTH") or "0")
        if size < 0:
            raise ValueError()
    except ValueError:
        return respond(start_response, "400 Bad Request")
    if method == "POST":
        if not environ.get("CONTENT_LENGTH"):
            return respond(start_response, "411 Length Required")
        headers.update({"Content-Length": str(size), "Content-Type": environ.get("CONTENT_TYPE", "")})
    query = environ.get("QUERY_STRING", "")
    try:
        keys = parse_qs(query, keep_blank_values=True, max_num_fields=50).keys()
    except ValueError:
        return respond(start_response, "400 Bad Request")
    if re.search(r"[\x00-\x20\x7f]", query):
        return respond(start_response, "400 Bad Request")
    if method != "POST" and keys & {"copy", "delete", "move", "scan", "reload", "reset", "setck", "eshare"}:
        return respond(start_response, "405 Method Not Allowed")
    landing = method == "GET" and path == "/files/" and not query
    if landing and not file_service.PROGRAM.is_file():
        return respond(start_response, "200 OK", installation_page(username))
    target = quote(path.encode("latin-1"), safe="/") + ("?" + query if query else "")
    connection = UnixHTTP("localhost")
    try:
        connection.request(method, target, Body(environ["wsgi.input"], size) if method == "POST" else None, headers)
        result = connection.getresponse()
        outgoing = [(name, value) for name, value in result.getheaders() if name.lower() in RESPONSE_HEADERS]
        location = result.getheader("Location")
        if location:
            target_url = urlsplit(location)
            if ((target_url.scheme and target_url.scheme != "https")
                    or (target_url.netloc and target_url.netloc != parsed.netloc)
                    or not target_url.path.startswith("/files/") or "\\" in location):
                connection.close()
                return respond(start_response, "502 Bad Gateway")
            outgoing.append(("Location", location))
    except (OSError, ValueError, http.client.HTTPException):
        connection.close()
        if landing:
            return respond(start_response, "503 Service Unavailable", navigation(username)
                           + '<h2>文件管理</h2><p>Copyparty 已安装，服务暂不可用。</p>'
                             '<pre>sudo systemctl status --no-pager --lines=0 aptpanel-files.service\n'
                             'sudo journalctl -u aptpanel-files.service -n 50 --no-pager</pre>'
                             '<p><a href="/files/">重试</a></p>')
        return respond(start_response, "503 Service Unavailable", "<p>Copyparty 暂不可用。请检查 aptpanel-files.service。</p>")
    outgoing.extend((
        ("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff"),
        ("Referrer-Policy", "same-origin"),
        ("Content-Security-Policy", "frame-ancestors 'none'; base-uri 'none'; object-src 'none'; worker-src 'none'"),
    ))
    start_response(f"{result.status} {result.reason}", outgoing)

    def body():
        try:
            while chunk := result.read(65536):
                yield chunk
        finally:
            connection.close()

    return body()
