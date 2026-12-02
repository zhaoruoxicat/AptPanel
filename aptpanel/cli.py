import argparse
import getpass
import grp
import ipaddress
import json
import os
import pwd
from pathlib import Path
import socket
import subprocess
import tempfile
from urllib.parse import urlsplit

from . import __version__
from .security import password_record


MANAGED = Path("/var/lib/aptpanel")


def state_group(state):
    if state != MANAGED:
        return os.getegid()
    if os.geteuid() != 0:
        raise ValueError("Run this command with sudo.")
    return grp.getgrnam("aptpanel").gr_gid


def check_port(address, port):
    if not 1024 <= port <= 65535:
        raise ValueError("Use a port between 1024 and 65535 for the unprivileged service.")
    ip = ipaddress.ip_address(address)
    if ip.is_multicast or getattr(ip, "scope_id", None):
        raise ValueError("Use a local unicast IP without a scope identifier.")
    with socket.socket(socket.AF_INET6 if ip.version == 6 else socket.AF_INET) as probe:
        probe.bind((str(ip), port))
    return ip


def administrator_username(value):
    name = value.strip()
    if not 1 <= len(name) <= 64 or any(not char.isprintable() for char in name):
        raise ValueError("Enter a valid administrator username.")
    return name


def get_password():
    password = getpass.getpass("Password: ")
    if not 12 <= len(password) <= 256:
        raise ValueError("Use a password between 12 and 256 characters.")
    if password != getpass.getpass("Confirm password: "):
        raise ValueError("Passwords differ.")
    return password


def write_private(state, path, contents):
    group = state_group(state)
    fd, temp = tempfile.mkstemp(dir=state)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(contents)
            os.fchown(stream.fileno(), -1, group)
            os.fchmod(stream.fileno(), 0o640)
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def initialize(state, address, port, access_ip=None, *, domain=None, email=None, webroot=None, enable_totp=False):
    group = state_group(state)
    ip = check_port(address, port)
    public = ipaddress.ip_address(access_ip) if access_ip else ip
    if public.is_unspecified or public.is_multicast or getattr(public, "scope_id", None):
        raise ValueError("Enter the specific IP used by the browser with --access-ip.")

    state.mkdir(mode=0o750, parents=True, exist_ok=True)
    config_path = state / "config.json"
    if config_path.exists():
        raise ValueError("AptPanel is already initialized.")
    authdir = state / "auth"
    authdir.mkdir(mode=0o700, exist_ok=True)
    if state == MANAGED:
        os.chown(authdir, pwd.getpwnam("aptpanel").pw_uid, group)

    username = administrator_username(input("Administrator username: "))
    password = get_password()

    with tempfile.TemporaryDirectory(prefix=".setup-", dir=state) as staged:
        staged = Path(staged)
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:3072", "-nodes",
             "-days", "90", "-subj", "/CN=AptPanel",
             "-addext", f"subjectAltName=IP:{public}",
             "-keyout", staged / "key.pem", "-out", staged / "cert.pem"],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        config = {
            "username": username, "password": password_record(password),
            "address": str(ip), "access_host": str(public), "port": port,
            "certificate_dir": staged.name + "-tls",
        }
        recovery = []
        if enable_totp:
            from .totp import enroll
            config["totp"], recovery = enroll(state)
        config_file = staged / "config.json"
        config_file.write_text(json.dumps(config), encoding="utf-8")
        tls_dir = state / config["certificate_dir"]
        tls_dir.mkdir(mode=0o750)
        try:
            for name in ("cert.pem", "key.pem", "config.json"):
                path = staged / name
                os.chown(path, -1, group)
                path.chmod(0o640)
                if name != "config.json":
                    path.rename(tls_dir / name)
            os.chown(tls_dir, -1, group)
            tls_dir.chmod(0o750)
            os.link(config_file, config_path)
        except OSError:
            for path in tls_dir.iterdir():
                path.unlink()
            tls_dir.rmdir()
            raise

    if domain:
        from .certificates import panel_domain
        try:
            panel_domain(state, config, domain, email or "", group, webroot)
            config = load(state)
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            print(f"域名证书签发或部署失败，面板使用 IP 自签名证书。{error}")
    print(url(config))
    if not config.get("domain_certificate"):
        print("The self-signed certificate requires explicit trust in your browser.")
    if recovery:
        print("Record these one-time recovery codes:", *recovery, sep="\n")
    print("请检查服务器防火墙和云安全组是否允许从管理网络访问此端口。")
    if state == MANAGED:
        subprocess.run(["systemctl", "enable", "--now", "aptpanel.service"], check=True)


def host_port(address, port):
    host = f"[{address}]" if ":" in address else address
    return f"{host}:{port}"


def url(config):
    return "https://" + host_port(config.get("access_host", config["address"]), config["port"])


def load(state):
    return json.loads((state / "config.json").read_text(encoding="utf-8"))


def main():
    parser = argparse.ArgumentParser(prog="aptpanel")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--state-dir", type=Path, default=Path("/var/lib/aptpanel"))
    commands = parser.add_subparsers(dest="command")
    init = commands.add_parser("init")
    init.add_argument("--address", required=True, help="Local IP for binding and TLS SAN")
    init.add_argument("--port", type=int, default=8443)
    init.add_argument("--access-ip", help="Browser-facing IP when it differs from the bind IP")
    init.add_argument("--domain")
    init.add_argument("--email")
    init.add_argument("--webroot", type=Path)
    init.add_argument("--enable-2fa", action="store_true")
    domain = commands.add_parser("issue-domain-certificate")
    domain.add_argument("domain")
    domain.add_argument("--email", required=True)
    domain.add_argument("--webroot", type=Path)
    commands.add_parser("deploy-domain-certificate")
    commands.add_parser("deploy-site-certificate")
    commands.add_parser("rotate-self-signed")
    files = commands.add_parser("install-copyparty")
    files.add_argument("release", type=Path)
    files.add_argument("--sha256", required=True)
    commands.add_parser("serve-files")
    commands.add_parser("serve-phpmyadmin")
    fallback = commands.add_parser("use-self-signed")
    fallback.add_argument("access_ip")
    port_command = commands.add_parser("change-port")
    port_command.add_argument("port", type=int)
    issue = commands.add_parser("issue-ip-certificate", help="申请并自动续签免费 IP 证书")
    issue.add_argument("--email", required=True)
    issue.add_argument("--webroot", type=Path, help="使用现有 HTTP 服务验证时的网站根目录")
    issue.add_argument("--ip", help="默认使用面板当前的访问 IP")
    commands.add_parser("renew-ip-certificate", help="检查并续签面板公网 IP 证书")
    commands.add_parser("deploy-ip-certificate", help="Certbot 续签部署钩子")
    certificate = commands.add_parser("set-certificate")
    certificate.add_argument("domain")
    certificate.add_argument("certificate", type=Path)
    certificate.add_argument("private_key", type=Path)
    username = commands.add_parser("change-username", help="Change the administrator login name")
    username.add_argument("username", nargs="?", help="New username. Prompts if omitted.")
    commands.add_parser("show-username", help="Show the current administrator login name")
    phpmyadmin = commands.add_parser("set-phpmyadmin-url")
    phpmyadmin.add_argument("url")
    for command in ("reset-password", "enable-2fa", "reset-2fa"):
        commands.add_parser(command)
    for command in ("serve", "show-url", "operations", "status", "start", "stop", "restart"):
        commands.add_parser(command)

    args = parser.parse_args()
    state = args.state_dir.resolve()
    try:
        if args.command == "init":
            initialize(state, args.address, args.port, args.access_ip, domain=args.domain,
                       email=args.email, webroot=args.webroot, enable_totp=args.enable_2fa)
        elif args.command == "serve-phpmyadmin":
            if os.geteuid() != pwd.getpwnam("aptpanel-pma").pw_uid:
                raise ValueError("请通过 aptpanel-pma.service 启动。")
            from .pma import launch
            launch()
        elif args.command in {"install-copyparty", "serve-files"}:
            if state != MANAGED:
                raise ValueError("请使用系统安装的 AptPanel。")
            state_group(state)
            from . import file_service
            if args.command == "install-copyparty":
                file_service.install(args.release, args.sha256)
            else:
                file_service.launch()
        elif args.command == "deploy-site-certificate":
            state_group(state)
            from .operations import run
            from .sitecert import renewal_hook
            renewal_hook(run)
        elif args.command in {"issue-domain-certificate", "deploy-domain-certificate",
                              "use-self-signed", "rotate-self-signed"}:
            from .certificates import LE_LIVE, activate_domain, domain_lineage, panel_domain, self_signed
            group = state_group(state)
            config = load(state)
            if args.command == "issue-domain-certificate":
                panel_domain(state, config, args.domain, args.email, group, args.webroot)
                print(url(load(state)))
            elif args.command == "deploy-domain-certificate":
                name = config.get("domain_certificate")
                lineage = LE_LIVE / domain_lineage(config["access_host"])
                if name == lineage.name and os.environ.get("RENEWED_LINEAGE") == str(lineage):
                    activate_domain(state, config, lineage, config["access_host"], group)
            elif args.command == "use-self-signed":
                self_signed(state, config, group, address=args.access_ip, force=True)
                print(url(load(state)))
            else:
                try:
                    ipaddress.ip_address(config["access_host"])
                except ValueError:
                    return 0
                self_signed(state, config, group)
        elif args.command in {
            "change-port", "change-username", "reset-password", "enable-2fa",
            "reset-2fa", "set-phpmyadmin-url", "set-certificate",
        }:
            group = state_group(state)
            config = load(state)
            recovery = []
            if args.command == "change-port":
                check_port(config["address"], args.port)
                config["port"] = args.port
            elif args.command == "change-username":
                value = args.username if args.username is not None else input("New administrator username: ")
                config["username"] = administrator_username(value)
            elif args.command == "reset-password":
                config["password"] = password_record(get_password())
            elif args.command == "enable-2fa":
                from .totp import enroll
                if config.get("totp"):
                    raise ValueError("Two-factor authentication is already active.")
                config["totp"], recovery = enroll(state)
            elif args.command == "reset-2fa":
                config.pop("totp", None)
            elif args.command == "set-certificate":
                from .certificates import apply_panel_certificate, install_panel_certificate
                previous = config.copy()
                install_panel_certificate(state, config, args.certificate, args.private_key, args.domain, group)
                apply_panel_certificate(state, previous, config)
                print(url(config))
                return 0
            elif args.command == "set-phpmyadmin-url":
                target = urlsplit(args.url)
                if target.scheme != "https" or not target.hostname or target.username or target.password:
                    raise ValueError("Provide an HTTPS URL without embedded credentials.")
                config["phpmyadmin_url"] = args.url
            write_private(state, state / "config.json", json.dumps(config).encode())
            if recovery:
                print("Record these one-time recovery codes:", *recovery, sep="\n")
            if state == MANAGED:
                subprocess.run(["systemctl", "try-restart", "aptpanel.service"], check=True)
            if args.command == "change-username":
                print(f"Administrator username: {config['username']}")
            else:
                print(url(config))
        elif args.command in {"issue-ip-certificate", "deploy-ip-certificate", "renew-ip-certificate"}:
            if state != MANAGED:
                raise ValueError("请在已安装的系统服务上执行此命令。")
            group = state_group(state)
            config = load(state)
            from .certificates import deploy_ip_certificate, issue_ip_certificate, renew_ip_certificate
            if args.command == "deploy-ip-certificate":
                deploy_ip_certificate(state, config, group)
            elif args.command == "renew-ip-certificate":
                renew_ip_certificate(state, config, group)
            else:
                issue_ip_certificate(state, config, args.ip or config.get("access_host", config["address"]),
                                     args.email, group, webroot=args.webroot)
                print(url(load(state)))
        elif args.command == "show-username":
            print(load(state)["username"])
        elif args.command == "show-url":
            print(url(load(state)))
        elif args.command == "operations":
            from .operations import serve
            serve()
        elif args.command == "serve":
            if os.geteuid() == 0:
                raise ValueError("Run the HTTPS service as an unprivileged user.")
            config = load(state)
            tls = state / config["certificate_dir"]
            os.environ["APTPANEL_STATE_DIR"] = str(state)
            bind = host_port(config["address"], config["port"])
            os.execvp("gunicorn", [
                "gunicorn", "--workers", "1", "--threads", "4", "--timeout", "15",
                "--chdir", str(Path(__file__).resolve().parent.parent), "--bind", bind, "--certfile", str(tls / "cert.pem"),
                "--keyfile", str(tls / "key.pem"), "aptpanel.web:application",
            ])
        elif args.command == "status":
            try:
                return subprocess.run(
                    ["systemctl", "--no-pager", "--lines=0", "status", "aptpanel.service"],
                    timeout=5,
                ).returncode
            except subprocess.TimeoutExpired:
                parser.exit(124, "aptpanel: systemctl status did not finish within 5 seconds.\n")
        elif args.command:
            return subprocess.run(["systemctl", args.command, "aptpanel.service"]).returncode
        else:
            parser.print_help()
    except KeyboardInterrupt:
        parser.exit(130, "aptpanel: interrupted.\n")
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"aptpanel: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
