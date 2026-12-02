"""Fixed operations for the local privileged service."""
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import socket
import socketserver
import struct
import subprocess
from threading import Lock, Thread

SOCKET = "/run/aptpanel-ops.sock"
PACKAGES = {"nginx", "apache2", "mysql-server", "mariadb-server", "phpmyadmin", "certbot", "php-fpm", "php-cli", "php", "python3-certbot-nginx", "python3-certbot-apache"}
PHP = re.compile(r"(?:php[0-9]+\.[0-9]+-(?:fpm|cli|mysql|curl|gd|intl|mbstring|xml|zip|opcache|bcmath|sqlite3|imagick|redis)|libapache2-mod-php[0-9]+\.[0-9]+)")
PHP_EXTENSION = re.compile(r"php[0-9]+\.[0-9]+-(?:mysql|curl|gd|intl|mbstring|xml|zip|opcache|bcmath|sqlite3|imagick|redis)")
STACKS = {"lamp": "apache2", "lnmp": "nginx"}
DATABASES = {"mysql-server", "mariadb-server"}
NAME = re.compile(r"[a-z][a-z0-9_]{0,31}")
ACTIONS = {"start", "stop", "restart", "reload"}
SERVICES = {"nginx", "apache2", "mysql", "mariadb"}
ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C", "LC_ALL": "C",
       "DEBIAN_FRONTEND": "noninteractive"}
task_lock = Lock()
task = {"state": "idle", "message": ""}
certificate_task = {"state": "idle", "message": ""}
certificate_lock = Lock()


def start_certificate_job(work):
    with certificate_lock:
        if certificate_task["state"] == "running":
            raise ValueError("已有证书任务正在运行。")
        certificate_task.update(state="running", message="")

    def worker():
        try:
            message = work()
            state = "done"
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            state, message = "failed", str(error)[:2000]
        with certificate_lock:
            certificate_task.update(state=state, message=message)

    Thread(target=worker, daemon=True).start()
    return "证书任务已启动，请刷新页面查看结果。"



def run(args, *, timeout=20, check=True, data=None):
    return subprocess.run(args, input=data, capture_output=True, text=True,
                          env=ENV, timeout=timeout, check=check)


def allowed_package(name):
    return name in PACKAGES or PHP.fullmatch(name) is not None


def packages():
    matching = run(["/usr/bin/apt-cache", "pkgnames"]).stdout.splitlines()
    names = sorted(PACKAGES | {name for name in matching if allowed_package(name)})
    output = run(["/usr/bin/apt-cache", "policy", *names]).stdout
    rows = {}
    name = None
    for line in output.splitlines():
        if line and not line[0].isspace() and line.endswith(":"):
            name = line[:-1]
            rows[name] = {"name": name}
        elif name and line.lstrip().startswith(("Installed:", "Candidate:")):
            key, _, value = line.strip().partition(":")
            rows[name][key.lower()] = value.strip()
    return list(rows.values())


def services():
    units = SERVICES.copy()
    output = run(["/usr/bin/systemctl", "list-unit-files", "--type=service", "--no-legend",
                  "php*-fpm.service"], check=False).stdout
    for line in output.splitlines():
        unit = line.split()[0].removesuffix(".service")
        if re.fullmatch(r"php[0-9]+\.[0-9]+-fpm", unit):
            units.add(unit)
    return sorted(units)


def service_status(unit):
    output = run(["/usr/bin/systemctl", "show", "--property=LoadState,ActiveState,CanReload",
                  unit + ".service"], check=False).stdout
    values = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
    load = values.get("LoadState")
    state = values.get("ActiveState", "unknown")
    actions = []
    if load == "loaded":
        if state in {"inactive", "failed"}:
            actions.append("start")
        elif state == "active":
            actions.extend(("stop", "restart"))
            if values.get("CanReload") == "yes":
                actions.append("reload")
    return {"name": unit, "state": "not-installed" if load == "not-found" else state,
            "actions": actions}


def status(package_rows):
    units = set(services())
    units.update(row["name"] for row in package_rows if re.fullmatch(r"php[0-9]+\.[0-9]+-fpm", row["name"]))
    return [service_status(unit) for unit in sorted(units)]


def install(name, version, mode="install"):
    if mode == "remove":
        if not PHP_EXTENSION.fullmatch(name):
            raise ValueError("仅支持卸载列出的 PHP 扩展软件包。")
        policy = run(["/usr/bin/apt-cache", "policy", name]).stdout
        if f"  Installed: {version}" not in policy.splitlines() or version == "(none)":
            raise ValueError("已安装版本发生变化，请刷新。")
        args = ["/usr/bin/apt-get", "remove", name]
    else:
        if name in STACKS:
            if version not in DATABASES:
                raise ValueError("请选择 MySQL 或 MariaDB。")
            names = [STACKS[name], "php-fpm", version]
        else:
            if not allowed_package(name) or not re.fullmatch(r"[A-Za-z0-9.+:~\-]{1,128}", version):
                raise ValueError("软件包名或版本无效。")
            names = [name]
        selected = []
        conflicts = {"nginx": "apache2", "apache2": "nginx",
                     "mysql-server": "mariadb-server", "mariadb-server": "mysql-server"}
        for package in names:
            current = run(["/usr/bin/apt-cache", "policy", package]).stdout
            info = dict(line.strip().split(": ", 1) for line in current.splitlines()
                        if line.lstrip().startswith(("Installed: ", "Candidate: ")))
            if info.get("Installed") not in {None, "(none)"}:
                if name not in STACKS:
                    raise ValueError("已安装此软件包。")
                continue
            candidate = info.get("Candidate")
            if not candidate or candidate == "(none)" or (name not in STACKS and version != candidate):
                raise ValueError(f"{package} 的 APT 候选版本不可用或已变化。")
            other = conflicts.get(package)
            if other:
                installed = run(["/usr/bin/dpkg-query", "-W", "-f=${db:Status-Status}", other], check=False)
                if installed.stdout == "installed":
                    raise ValueError(f"已安装 {other}，请先在服务器上处理组件冲突。")
                ports = {"3306"} if package in DATABASES else {"80", "443"}
                listeners = run(["/usr/bin/ss", "-H", "-ltn"]).stdout
                used = {line.split()[3].rsplit(":", 1)[-1] for line in listeners.splitlines() if len(line.split()) >= 4}
                if used & ports:
                    raise ValueError("所需 TCP 端口已占用。请先检查现有服务。")
            selected.append(f"{package}={candidate}")
        if not selected:
            raise ValueError("所选组合的组件均已安装。")
        if name == "phpmyadmin":
            selected.extend(("php-fpm", "php-mysql", "php-mbstring", "libfcgi-bin"))
        args = ["/usr/bin/apt-get", "--no-install-recommends", "--no-remove", "install", *selected]
    simulation = run([*args[:1], "--simulate", *args[1:]], check=False)
    if simulation.returncode:
        raise ValueError("APT 无法生成计划。 " + simulation.stderr[-1200:])
    plan = simulation.stdout
    removed = {line.split()[1].split(":")[0] for line in plan.splitlines()
               if line.startswith(("Remv ", "Purg "))}
    if removed != ({name} if mode == "remove" else set()):
        raise ValueError("APT 计划会变更其他软件包的移除状态。")
    changed = sorted({line.split()[1] for line in plan.splitlines() if line.startswith("Inst ")})
    if changed:
        plan += "\n" + run(["/usr/bin/apt-cache", "policy", *changed]).stdout
    return args, plan


def start_install(name, version, mode, revision):
    args, plan = install(name, version, mode)
    if hashlib.sha256(plan.encode()).hexdigest() != revision:
        raise ValueError("APT 计划已变化，请重新查看并确认。")
    with task_lock:
        if task["state"] == "running":
            raise ValueError("已有安装任务正在运行。")
        task.update(state="running", message=name)

    def worker():
        try:
            if name == "phpmyadmin":
                run(["/usr/bin/debconf-set-selections"], data=(
                    "phpmyadmin phpmyadmin/reconfigure-webserver multiselect\n"
                    "phpmyadmin phpmyadmin/dbconfig-install boolean false\n"))
            php = Path("/usr/bin/php")
            previous_php = php.resolve(strict=True) if php.exists() else None
            result = run([args[0], "-y", "-o", "DPkg::Lock::Timeout=60", "-o",
                          "Dpkg::Options::=--force-confold", *args[1:]],
                         timeout=900, check=False)
            if previous_php and previous_php.is_file() and php.resolve() != previous_php:
                run(["/usr/bin/update-alternatives", "--set", "php", str(previous_php)])
            message = result.stderr[-3000:] if result.returncode else f"APT 已完成 {name} 的操作。"
            if not result.returncode and name == "phpmyadmin":
                pma = run(["/usr/bin/systemctl", "enable", "--now", "aptpanel-pma.service"], check=False)
                if pma.returncode:
                    message += " 专用 PHP-FPM 服务启动失败，请检查 aptpanel-pma.service。"
                    with task_lock:
                        task.update(state="failed", message=message)
                    return
            state = "failed" if result.returncode else "done"
        except (OSError, subprocess.SubprocessError):
            state, message = "failed", "APT 或安装前配置执行失败，请在服务器上检查 APT 和 dpkg。"
        with task_lock:
            task.update(state=state, message=message)

    Thread(target=worker, daemon=True).start()
    return dict(task)


def mysql(sql):
    binary = next((path for path in ("/usr/bin/mysql", "/usr/bin/mariadb") if Path(path).is_file()), None)
    if binary is None:
        raise ValueError("请先安装 MySQL 或 MariaDB。")
    return run([binary, "--no-defaults", "--protocol=socket", "--user=root",
                "--batch", "--binary-mode", "--skip-column-names"], data=sql).stdout


def databases():
    names = mysql("SHOW DATABASES;").splitlines()
    grants = mysql("SELECT DISTINCT Db, User, Host FROM mysql.db ORDER BY Db, User, Host;")
    accounts = {name: [] for name in names}
    for line in grants.splitlines():
        parts = line.split("\t")
        if len(parts) == 3 and parts[0] in accounts:
            accounts[parts[0]].append(parts[1] + "@" + parts[2])
    version = mysql("SELECT VERSION();").strip()
    engine = "MariaDB" if "mariadb" in version.lower() else "MySQL"
    return {"accounts": accounts, "engine": engine, "version": version}


def database_password(value):
    if not value:
        value = secrets.token_urlsafe(27) + "!aA1"
    if not 12 <= len(value) <= 128 or not value.isprintable():
        raise ValueError("数据库密码须含 12–128 个可打印字符。")
    return value, "'" + value.replace("'", "''") + "'"


def create_database(database, user, value=""):
    if not NAME.fullmatch(database) or "_" in database or not NAME.fullmatch(user):
        raise ValueError("名称须以小写字母开头，长度为 1–32 个字符，可使用小写字母和数字。用户名还可使用下划线。")
    password, literal = database_password(value)
    mysql(f"CREATE DATABASE `{database}`;")
    try:
        mysql(f"SET SESSION sql_mode='NO_BACKSLASH_ESCAPES';\nCREATE USER '{user}'@'localhost' IDENTIFIED BY {literal};")
    except subprocess.CalledProcessError:
        mysql(f"DROP DATABASE `{database}`;")
        raise
    try:
        mysql(f"GRANT ALL PRIVILEGES ON `{database}`.* TO '{user}'@'localhost';")
    except subprocess.CalledProcessError:
        mysql(f"DROP USER '{user}'@'localhost'; DROP DATABASE `{database}`;")
        raise
    return password


RENEW_UNIT = "aptpanel-renew.service"


def reset_database_password(user, value=""):
    if not NAME.fullmatch(user) or user in {"root", "mysql", "mariadb", "debian_sys_maint", "phpmyadmin"}:
        raise ValueError("请选择由管理员管理的本地数据库账号。")
    password, literal = database_password(value)
    mysql(f"SET SESSION sql_mode='NO_BACKSLASH_ESCAPES';\nALTER USER '{user}'@'localhost' IDENTIFIED BY {literal};")
    return password


def renewal_status():
    output = run(["/usr/bin/systemctl", "show", "--property=ActiveState,Result,ExecMainStartTimestamp",
                  RENEW_UNIT]).stdout
    values = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
    if values.get("ActiveState") in {"active", "activating", "deactivating"}:
        return "running"
    if values.get("Result") not in {None, "success"}:
        return "failed"
    return "checked" if values.get("ExecMainStartTimestamp") else "idle"


def dispatch(request):
    action = request["action"]
    if action in {"renewal_status", "renew_certificate"}:
        from .cli import MANAGED, load
        if not load(MANAGED).get("ip_certificate"):
            raise ValueError("当前证书不支持 Certbot 续签。")
        state = renewal_status()
        if action == "renew_certificate" and state != "running":
            run(["/usr/bin/systemctl", "start", "--no-block", RENEW_UNIT])
            return "running"
        return state
    if action in {"cert_inventory", "cert_upload", "cert_issue", "cert_dry_run"}:
        from . import sitecert
        if action == "cert_inventory":
            return dict(sitecert.inventory(run), task=dict(certificate_task))
        if action == "cert_dry_run":
            return start_certificate_job(sitecert.dry_run)
        fields = [request[key] for key in ("engine", "site", "domains")]
        if action == "cert_issue":
            if not request["email"]:
                raise ValueError("请输入联系邮箱。")
            return start_certificate_job(lambda: sitecert.deploy(*fields, run, email=request["email"]))
        return sitecert.deploy(*fields, run, cert=request["cert"], key=request["key"],
                               chain=request["chain"])
    if action in {"read_config", "save_config"}:
        from . import nativeconfig as native
        engine, name = request["engine"], request["name"]
        if action == "read_config":
            data = native.read(native.target(engine, name))
            return {"contents": data.decode(), "revision": native.digest(data)}
        with native.CONFIG_LOCK:
            return native.save(engine, name, request["revision"], request["contents"], run)
    if action == "php_extensions":
        from .php import extensions
        return extensions()
    if action == "php_toggle":
        from .php import toggle
        if request["enabled"] not in {"yes", "no"}:
            raise ValueError("扩展状态无效。")
        return toggle(request["version"], request["sapi"], request["module"], request["enabled"] == "yes", run)
    if action == "pma_enable":
        if not Path("/usr/share/phpmyadmin/index.php").is_file() or not Path("/usr/bin/cgi-fcgi").is_file():
            raise ValueError("请通过运行环境安装 phpMyAdmin 及其专用 PHP-FPM 依赖。")
        run(["/usr/bin/systemctl", "enable", "--now", "aptpanel-pma.service"])
        return "phpMyAdmin 专用服务已启动。"
    if action == "environment":
        rows = packages()
        return {"packages": rows, "services": status(rows), "task": dict(task)}
    if action == "service":
        verb, unit = request["verb"], request["unit"]
        if verb not in ACTIONS or unit not in services():
            raise ValueError("不支持此服务操作。")
        if verb not in service_status(unit)["actions"]:
            raise ValueError("当前服务状态不支持此操作。")
        run(["/usr/bin/systemctl", verb, unit + ".service"], timeout=30)
        state = service_status(unit)["state"]
        expected = "inactive" if verb == "stop" else "active"
        if state != expected:
            raise ValueError(f"{unit} 的命令已执行，但服务状态为 {state}。")
        return f"{unit} 当前状态为 {state}。"
    if action in {"plan", "install"}:
        mode = request.get("mode", "install")
        if mode not in {"install", "remove"}:
            raise ValueError("APT 操作无效。")
        if action == "install":
            return start_install(request["name"], request["version"], mode, request["revision"])
        plan = install(request["name"], request["version"], mode)[1]
        return {"plan": plan, "revision": hashlib.sha256(plan.encode()).hexdigest()}
    if action in {"change_site", "create_site", "delete_site"}:
        from .nativeconfig import CONFIG_LOCK
        from . import siteconfig
        engine = request["engine"]
        with CONFIG_LOCK:
            if action == "create_site":
                return siteconfig.create_site(engine, request["domains"], request["folder"], request["php"], run)
            if action == "delete_site":
                return siteconfig.delete_site(engine, request["name"], request["confirm"], run)
            if request["enabled"] not in {"yes", "no"}:
                raise ValueError("站点状态无效。")
            return siteconfig.change_site(engine, request["name"], request["enabled"] == "yes", run)
    if action == "databases":
        return databases()
    if action == "reset_database_password":
        return reset_database_password(request["user"], request.get("password", ""))
    if action == "create_database":
        return create_database(request["database"], request["user"], request.get("password", ""))
    raise ValueError("未知操作。")


def call(action, **fields):
    payload = json.dumps(dict(fields, action=action)).encode() + b"\n"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(80)
        client.connect(SOCKET)
        client.sendall(payload)
        with client.makefile("rb") as stream:
            result = json.loads(stream.readline(2_000_000))
    if "error" in result:
        raise ValueError(result["error"])
    return result["value"]


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(3)
        credentials = self.request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        _, uid, _ = struct.unpack("3i", credentials)
        if uid != self.server.panel_uid:
            return
        try:
            request = json.loads(self.rfile.readline(900_000))
            result = {"value": dispatch(request)}
        except (ValueError, TypeError, KeyError, AttributeError) as error:
            result = {"error": str(error)[:300]}
        except (OSError, subprocess.SubprocessError):
            result = {"error": "系统命令执行失败，请检查服务器上的服务及软件包状态。"}
        self.wfile.write(json.dumps(result).encode() + b"\n")


def serve():
    import pwd

    if os.geteuid() != 0 or os.environ.get("LISTEN_PID") != str(os.getpid()) or os.environ.get("LISTEN_FDS") != "1":
        raise ValueError("Start the privileged service through its systemd socket.")
    with socketserver.UnixStreamServer(SOCKET, Handler, bind_and_activate=False) as server:
        server.socket.close()
        server.socket = socket.socket(fileno=3)
        server.panel_uid = pwd.getpwnam("aptpanel").pw_uid
        server.serve_forever()
