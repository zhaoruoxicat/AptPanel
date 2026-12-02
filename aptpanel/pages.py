from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path
from urllib.parse import urlencode
import os
import re
import subprocess

from cryptography import x509

from .cli import url
from .dashboard import navigation
from .operations import ACTIONS, PHP_EXTENSION, call

SERVICE_ACTIONS = {"start": "启动", "stop": "停止", "restart": "重启", "reload": "重载"}
SERVICE_STATES = {"not-installed": "未安装", "active": "运行中", "inactive": "未运行", "failed": "失败",
                  "activating": "启动中", "deactivating": "停止中", "reloading": "重载中",
                  "unknown": "未知", "": "未知"}
TASK_STATES = {"idle": "空闲", "running": "安装中", "done": "已完成", "failed": "失败"}


def hidden(name, value):
    return f'<input type="hidden" name="{escape(name)}" value="{escape(value)}">'


def button(action, caption, *, disabled=False, **fields):
    values = hidden("action", action) + "".join(hidden(key, value) for key, value in fields.items())
    attr = " disabled" if disabled else ""
    return f'<form method="post">{values}<button{attr}>{escape(caption)}</button></form>'


def table(headings, rows):
    head = "".join(f"<th>{escape(name)}</th>" for name in headings)
    body = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows)
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def environment():
    data = call("environment")
    services = table(("服务", "状态", "操作"), (
        (escape(row["name"]), escape(SERVICE_STATES.get(row["state"], row["state"])),
         '<div class="actions">' + "".join(button("service", SERVICE_ACTIONS[action], verb=action, unit=row["name"],
                                                  disabled=action not in row["actions"])
                                           for action in sorted(ACTIONS)) + "</div>")
        for row in data["services"]
    ))
    packages = table(("软件包", "已安装版本", "候选版本", "操作"), (
        (escape(name), escape("未安装" if installed in {"", "(none)"} else installed),
         escape("无" if candidate in {"", "(none)"} else candidate),
         button("plan", "查看安装计划", name=name, version=candidate,
                disabled=candidate in {"", "(none)", installed} or installed not in {"", "(none)"}
                or data["task"]["state"] == "running")
         + (button("plan", "查看卸载计划", name=name, version=installed, mode="remove",
                   disabled=data["task"]["state"] == "running")
            if installed not in {"", "(none)"} and PHP_EXTENSION.fullmatch(name) else ""))
        for row in data["packages"]
        for name, installed, candidate in [(row["name"], row.get("installed", ""), row.get("candidate", ""))]
    ))
    task = data["task"]
    stack = ('<h3>环境组合</h3><form method="post">' + hidden("action", "plan")
             + '<label>组合 <select name="name"><option value="lamp">LAMP</option>'
               '<option value="lnmp">LNMP</option></select></label>'
               '<label>数据库 <select name="version"><option>mysql-server</option>'
               '<option>mariadb-server</option></select></label><button>查看安装计划</button></form>')
    return (f'<h2>运行环境</h2><p>APT 任务 · {escape(TASK_STATES.get(task["state"], task["state"]))} {escape(task["message"])}</p>'
            f"{stack}<h3>系统服务</h3>{services}<h3>APT 软件包</h3>{packages}")


def php_extensions():
    rows = call("php_extensions")
    from .php import targets
    configs = []
    for root, sapi in targets():
        files = [root / sapi / "php.ini"]
        if sapi == "fpm":
            files += sorted((root / sapi / "pool.d").glob("*.conf"))
            files.append(root / sapi / "php-fpm.conf")
        for file in files:
            if file.is_file():
                name = file.relative_to(root.parent).as_posix()
                configs.append((escape(name), edit_link("/php", "php", name)))
    config_table = "<h3>原生配置</h3>" + table(("文件", "操作"), configs)
    if not rows:
        return "<h2>PHP 扩展</h2><p>尚未找到已安装的 PHP 扩展。</p>" + config_table
    return "<h2>PHP 扩展</h2>" + table(("版本", "SAPI", "扩展", "状态", "操作"), (
        (escape(row["version"]), escape(row["sapi"]), escape(row["module"]),
         "已启用" if row["enabled"] else "已禁用",
         button("php_toggle", "禁用" if row["enabled"] else "启用",
                version=row["version"], sapi=row["sapi"], module=row["module"],
                enabled="no" if row["enabled"] else "yes"))
        for row in rows
    )) + config_table


def sites():
    rows = []
    for server, folder in (("Nginx", "/etc/nginx"), ("Apache", "/etc/apache2")):
        root = Path(folder)
        for path in sorted((root / "sites-available").glob("*")):
            if path.is_file():
                enabled = (root / "sites-enabled" / path.name).exists()
                toggle = button("change_site", "禁用" if enabled else "启用",
                                engine=root.name, name=path.name, enabled="no" if enabled else "yes")
                query = escape(urlencode({"engine": root.name, "name": path.name}))
                actions = (edit_link("/sites", root.name, path.name) + toggle
                           + f'<a href="/sites?delete=1&amp;{query}">删除配置</a>')
                try:
                    with path.open(encoding="utf-8", errors="replace") as source:
                        content = source.read(131072)
                except OSError:
                    content = ""
                domains = re.findall(r"(?im)^\s*(?:server_name|ServerName|ServerAlias)\s+([^;#\r\n]+)", content)
                roots = re.findall(r"(?im)^\s*(?:root|DocumentRoot)\s+([^;#\r\n]+)", content)
                rows.append((server, escape(path.name), escape(" · ".join(dict.fromkeys(domains))),
                             escape(" · ".join(dict.fromkeys(roots))), "已启用" if enabled else "已禁用",
                             actions if not path.is_symlink() else ""))
    return ("<h2>网站管理</h2>" + table(("Web 服务器", "配置文件", "域名", "根目录", "状态", "操作"), rows)
            + '<h3>创建网站</h3><form method="post">'
            + hidden("action", "create_site")
            + '<label>Web 服务器 <select name="engine"><option>nginx</option><option>apache2</option></select></label>'
              '<label>域名 <input name="domains" required placeholder="example.com www.example.com"></label>'
              '<label>/var/www 下的现有目录 <input name="folder" required placeholder="/var/www/example.com"></label><small>可填写完整路径或相对路径，例如 example.com/public。</small>'
              '<label>PHP-FPM 版本 <input name="php" placeholder="留空则创建静态网站"></label>'
              '<button>创建并启用</button></form>')


def databases():
    password = ('<label>密码 <input type="password" name="password" autocomplete="new-password" '
                'minlength="12" maxlength="128" placeholder="留空则生成随机密码"></label>')
    data = call("databases")
    engine = escape(data["engine"] + " " + data["version"])
    return (f"<h2>数据库</h2><p>{engine}</p>" + table(("数据库", "直接授权账号"), (
        (escape(name), escape(", ".join(users))) for name, users in data["accounts"].items()
    )) + '<h3>创建数据库和本地账号</h3><form method="post">'
        + hidden("action", "create_database")
        + '<label>数据库名 <input name="database" required></label>'
          '<label>用户名 <input name="user" required></label>' + password + '<button>创建</button></form>'
        + '<h3>重置本地账号密码</h3><form method="post">' + hidden("action", "reset_database_password")
        + '<label>用户名 <input name="user" required></label>' + password + '<button>设置新密码</button></form>')


def certificate_details(path, managed):
    try:
        certificate = x509.load_pem_x509_certificate(path.read_bytes())
    except (OSError, ValueError):
        return "<p>当前证书状态：无法读取证书。</p>"

    if hasattr(certificate, "not_valid_before_utc"):
        starts, expires = certificate.not_valid_before_utc, certificate.not_valid_after_utc
    else:
        starts = certificate.not_valid_before.replace(tzinfo=timezone.utc)
        expires = certificate.not_valid_after.replace(tzinfo=timezone.utc)
    now = datetime.now(timezone.utc)
    if now < starts:
        status = "尚未生效"
    elif now >= expires:
        status = "已过期"
    elif expires - now <= timedelta(days=2):
        status = "即将到期"
    else:
        status = "有效"

    kind = "Let’s Encrypt 公网 IP 证书" if managed else "手动管理"
    if not managed and certificate.subject == certificate.issuer:
        kind = "自颁发证书"
    return (f"<dl><dt>当前状态</dt><dd>{status}</dd><dt>证书类型</dt><dd>{kind}</dd>"
            f"<dt>签发者</dt><dd>{escape(certificate.issuer.rfc4514_string())}</dd>"
            f"<dt>生效时间</dt><dd>{starts:%Y-%m-%d %H:%M:%S} UTC</dd>"
            f"<dt>到期时间</dt><dd>{expires:%Y-%m-%d %H:%M:%S} UTC</dd></dl>")


def certificates(config, fields):
    managed = bool(config.get("ip_certificate"))
    cert = Path(os.environ["APTPANEL_STATE_DIR"]) / config["certificate_dir"] / "cert.pem"
    body = f"<h2>面板 TLS 证书</h2><p>{escape(url(config))}</p>" + certificate_details(cert, managed)
    if not managed:
        if config.get("domain_certificate"):
            return body + "<p>域名证书由 Certbot 定时续期。</p>"
        return (body + "<p>手动续签适用于 Certbot 管理的公网 IP 证书。</p>"
                + button("renew_certificate", "手动续签", disabled=True)
                + "<h3>免费公网 IP 证书</h3><p>使用 Certbot 5.3 或更新版本申请。"
                  "签发与续签时，公网 TCP 80 必须能到达本机且端口可用。</p>"
                  "<pre>aptpanel issue-ip-certificate --email you@example.com</pre>"
                  "<p>如果现有 Web 服务占用 80 端口，请使用 Certbot 5.4 或更新版本，"
                  "并用 --webroot 指定公网 IP 对应的 HTTP 站点根目录。</p>")

    body += "<p>自动续签由 Certbot 定时执行。手动续签会检查证书，并在进入续签窗口时申请新证书。</p>"
    try:
        action = "renew_certificate" if fields and fields.get("action") == "renew_certificate" else "renewal_status"
        state = call(action)
    except (OSError, ValueError) as error:
        return (body + f"<p>无法获取或启动续签任务。{escape(str(error))}</p>"
                + button("renew_certificate", "手动续签", disabled=True))
    messages = {
        "idle": "尚未执行手动续签。",
        "running": "正在执行续签检查。",
        "checked": "最近一次续签检查已完成。若已续签，上方会显示新的到期时间。",
        "failed": "最近一次续签检查失败。请在服务器上查看 aptpanel-renew.service 日志。",
    }
    return (body + f"<p>{messages.get(state, '续签状态未知。')}</p>"
            + button("renew_certificate", "手动续签", disabled=state not in {"idle", "checked", "failed"})
            + '<p><a href="/certificates">刷新证书状态</a></p>')


def edit_link(path, engine, name):
    query = urlencode({"edit": "1", "engine": engine, "name": name})
    return f'<a href="{path}?{escape(query)}">编辑原生配置</a>'


def editor(engine, name, data=None):
    if data is None:
        data = call("read_config", engine=engine, name=name)
    return (f"<h2>{escape(name)}</h2><form method='post'>" + hidden("action", "save_config")
            + hidden("engine", engine) + hidden("name", name) + hidden("revision", data["revision"])
            + f'<label>配置原文 <textarea name="contents" rows="25" cols="90">\n{escape(data["contents"])}</textarea></label>'
              "<button>验证并保存</button></form>")


def site_certificate_page():
    data = call("cert_inventory")
    rows = ((escape(path), escape(domains), escape(expires),
             "Certbot" if managed else "手动管理") for path, domains, expires, managed in data["rows"])
    timers = " · ".join(f"{name} {state or '未知'}" for name, state in data["timers"].items())
    task = data["task"]
    running = task["state"] == "running"
    common = ('<label>Web 服务器 <select name="engine"><option>nginx</option><option>apache2</option></select></label>'
              '<label>站点配置文件名 <input name="site" required></label>'
              '<label>域名 <input name="domains" required placeholder="example.com www.example.com"></label>')
    return ("<h2>站点证书</h2>" + table(("目录", "SAN", "到期时间", "管理方式"), rows)
            + f'<p>{escape(timers)}</p><p>{escape("任务执行中" if running else task["message"])}</p>'
            + button("cert_dry_run", "模拟续期", disabled=running)
            + '<h3>申请免费证书</h3><p>需要 Certbot 和对应的 Nginx 或 Apache 插件。域名必须已指向此站点。提交即同意 ACME 服务条款。</p>'
            + '<form method="post">' + hidden("action", "cert_issue") + common
            + '<label>ACME 邮箱 <input name="email" type="email" required></label>'
            + ('<button disabled>' if running else '<button>') + '申请并部署</button></form>'
            + '<h3>导入 PEM 证书</h3><form method="post">' + hidden("action", "cert_upload") + common
            + '<label>证书 <textarea name="cert" rows="5" required></textarea></label>'
              '<label>私钥 <textarea name="key" rows="5" required></textarea></label>'
              '<label>中间证书链 <textarea name="chain" rows="5"></textarea></label>'
              '<button>导入并部署</button></form>')


def settings(config):
    totp = "已启用" if config.get("totp") else "未启用"
    return (f'<h2>面板设置</h2><dl><dt>访问地址</dt><dd>{escape(url(config))}</dd>'
            f'<dt>管理员</dt><dd>{escape(config["username"])}</dd><dt>TOTP</dt><dd>{totp}</dd></dl>'
            '<p>通过服务器本地 CLI 管理面板凭据和端口。</p>'
            '<pre>aptpanel change-port PORT\naptpanel change-username\naptpanel reset-password\n'
            'aptpanel enable-2fa\naptpanel reset-2fa</pre>'
            '<p><a href="/certificates">查看 HTTPS 证书状态</a></p>')


def page(path, config, fields=None, query=None):
    body = ""
    try:
        if query and "edit" in query and path in {"/sites", "/php"}:
            engine, name = query["engine"], query["name"]
            if (engine == "php") != (path == "/php"):
                raise ValueError("配置页面不匹配。")
            return navigation(config["username"]) + editor(engine, name)
        if query and "delete" in query and path == "/sites":
            engine, name = query["engine"], query["name"]
            return (navigation(config["username"]) + f'<h2>删除 {escape(name)}</h2>'
                    '<p>只删除并备份站点配置。网站文件、数据库和证书会保留。</p><form method="post">'
                    + hidden("action", "delete_site") + hidden("engine", engine) + hidden("name", name)
                    + '<label>输入完整文件名以确认 <input name="confirm" required></label>'
                      '<button>删除配置</button></form>')
        if fields:
            action = fields["action"]
            if action == "save_config" and path in {"/sites", "/php"}:
                engine, name = fields["engine"], fields["name"]
                if (engine == "php") != (path == "/php"):
                    raise ValueError("配置页面不匹配。")
                try:
                    message = call(action, engine=engine, name=name, revision=fields["revision"],
                                   contents=fields["contents"])
                    form = editor(engine, name)
                except (OSError, ValueError) as error:
                    message = str(error)
                    form = editor(engine, name, fields)
                    form += '<p>' + edit_link(path, engine, name) + '以查看当前版本。</p>'
                return navigation(config["username"]) + f"<p>{escape(message)}</p>" + form
            if path == "/sites" and action == "delete_site":
                message = call(action, engine=fields["engine"], name=fields["name"], confirm=fields["confirm"])
                body = f"<p>{escape(message)}</p>"
            if path == "/certificates" and action in {"cert_issue", "cert_upload", "cert_dry_run"}:
                keys = {"cert_issue": ("engine", "site", "domains", "email"),
                        "cert_upload": ("engine", "site", "domains", "cert", "key", "chain"),
                        "cert_dry_run": ()}
                message = call(action, **{key: fields[key] for key in keys[action]})
                body = f"<p>{escape(message)}</p>"
            if path == "/environment":
                if action == "plan":
                    name, version = fields["name"], fields["version"]
                    mode = fields.get("mode", "install")
                    plan = call("plan", name=name, version=version, mode=mode)
                    note = ("卸载会影响此版本使用该扩展的所有 SAPI。"
                            if mode == "remove" else
                            "请核对候选版本和 APT 源。第三方源由本机配置，请确认其签名和信任范围。")
                    body = (f"<h2>APT 计划</h2><p>{note}</p><pre>" + escape(plan["plan"]) + "</pre>"
                            + button("install", "确认执行", name=name, version=version, mode=mode,
                                     revision=plan["revision"]))
                    return navigation(config["username"]) + body
                if action == "install":
                    call("install", name=fields["name"], version=fields["version"],
                         mode=fields["mode"], revision=fields["revision"])
                if action == "service":
                    body = "<p>" + escape(call("service", unit=fields["unit"], verb=fields["verb"])) + "</p>"
            elif path == "/php" and action == "php_toggle":
                outcome = call("php_toggle", version=fields["version"], sapi=fields["sapi"],
                               module=fields["module"], enabled=fields["enabled"])
                body = f"<p>{escape(outcome)}</p>"
            elif path == "/sites" and action == "create_site":
                body = "<p>" + escape(call("create_site", engine=fields["engine"], domains=fields["domains"],
                                            folder=fields["folder"], php=fields.get("php", ""))) + "</p>"
            elif path == "/sites" and action == "change_site":
                outcome = call("change_site", engine=fields["engine"], name=fields["name"], enabled=fields["enabled"])
                body = f"<p>{escape(outcome)}</p>"
            elif path == "/databases" and action == "pma_enable":
                body = f"<p>{escape(call(action))}</p>"
            elif path == "/databases" and action in {"create_database", "reset_database_password"}:
                params = {"user": fields["user"], "password": fields.get("password", "")}
                if action == "create_database":
                    params["database"] = fields["database"]
                password = call(action, **params)
                body = f"<p>新密码仅显示一次，请立即复制。 <code>{escape(password)}</code></p>"
                return navigation(config["username"]) + body
        if path == "/environment":
            body += environment()
        elif path == "/php":
            body += php_extensions()
        elif path == "/sites":
            body += sites()
        elif path == "/databases":
            body += '<p><a href="/phpmyadmin/">打开本机 phpMyAdmin</a></p>'
            body += button("pma_enable", "启用本机 phpMyAdmin")
            if config.get("phpmyadmin_url"):
                body += '<p><a rel="noreferrer" href="' + escape(config["phpmyadmin_url"]) + '">打开 phpMyAdmin</a></p>'
            body += databases()
        elif path == "/certificates":
            body += certificates(config, fields) + site_certificate_page()
        elif path == "/settings":
            body += settings(config)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        body += f"<p>操作失败。 {escape(str(error))}</p>"
    return navigation(config["username"]) + body
