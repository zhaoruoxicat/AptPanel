"""Install administrator-supplied certificates into the panel's private state."""
import hashlib
import ipaddress
import json
import os
import re
from pathlib import Path
import shutil
import ssl
import subprocess
import tempfile

from .siteconfig import DOMAIN


def install_panel_certificate(state, config, cert, key, domain, group):
    domain = domain.lower()
    if len(domain) > 253 or not DOMAIN.fullmatch(domain):
        raise ValueError("Enter a valid DNS name.")
    stage_certificate(state, config, cert, key, domain, group)
    config.pop("ip_certificate", None)
    config.pop("domain_certificate", None)


def stage_certificate(state, config, cert, key, host, group, *, ip=False):
    subprocess.run(["openssl", "x509", "-in", cert, "-noout", "-checkend", "0"],
                   stdout=subprocess.DEVNULL, check=True)
    output = subprocess.check_output(
        ["openssl", "x509", "-in", cert, "-noout", "-checkip" if ip else "-checkhost", host], text=True
    )
    if " does match certificate" not in output:
        raise ValueError("证书与指定的访问地址不匹配。")
    if not ip:
        from .sitecert import check_bundle
        check_bundle(cert, key, [host])
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key, password="")
    directory = Path(tempfile.mkdtemp(prefix="tls-", dir=state))
    try:
        for source, name in ((cert, "cert.pem"), (key, "key.pem")):
            target = directory / name
            shutil.copyfile(source, target)
            os.chown(target, -1, group)
            target.chmod(0o640)
        os.chown(directory, -1, group)
        directory.chmod(0o750)
    except OSError:
        shutil.rmtree(directory)
        raise
    config.update(access_host=host, certificate_dir=directory.name)



HOOK = "/usr/bin/aptpanel deploy-ip-certificate"
ACME_SERVER = "https://acme-v02.api.letsencrypt.org/directory"
LE_LIVE = Path("/etc/letsencrypt/live")


def public_ip(value):
    try:
        address = ipaddress.ip_address(value)
    except ValueError as error:
        raise ValueError("请输入用于访问面板的公网 IP。") from error
    if not address.is_global or address.is_multicast or getattr(address, "scope_id", None):
        raise ValueError("免费 IP 证书需要可公网访问的 IP。")
    return address


def certbot_client(*, webroot=False):
    minimum = (5, 4) if webroot else (5, 3)
    for path, timer in (("/snap/bin/certbot", "snap.certbot.renew.timer"),
                        ("/usr/bin/certbot", "certbot.timer")):
        if not Path(path).is_file():
            continue
        result = subprocess.run([path, "--version"], text=True, capture_output=True, check=True)
        version = re.search(r"certbot (\d+)\.(\d+)", result.stdout + result.stderr)
        if version and tuple(map(int, version.groups())) >= minimum:
            return path, timer
    raise ValueError(f"需要 Certbot {minimum[0]}.{minimum[1]} 或更新版本，且安装方式须提供 systemd 续签定时器。")


def issue_ip_certificate(state, config, value, email, group, *, webroot=None):
    address = public_ip(value)
    challenge = ["--standalone"]
    if webroot is not None:
        if not webroot.is_absolute() or not webroot.is_dir():
            raise ValueError("请指定现有 Web 服务用于公网 IP 请求的绝对网站根目录。")
        challenge = ["--webroot", "--webroot-path", str(webroot.resolve())]
    client, timer = certbot_client(webroot=webroot is not None)
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email) or email.startswith("-"):
        raise ValueError("请输入有效的联系邮箱。")
    if timer == "certbot.timer":
        subprocess.run(["systemctl", "enable", "--now", timer], check=True)
    subprocess.run(["systemctl", "is-active", "--quiet", timer], check=True)
    # The name is stable for one IP and safe in Certbot's lineage path.
    name = "aptpanel-ip-" + address.packed.hex()
    subprocess.run([
        client, "certonly", "--non-interactive", "--agree-tos", "--email", email,
        "--server", ACME_SERVER, *challenge, "--ip-address", str(address),
        "--preferred-profile", "shortlived", "--cert-name", name,
        "--keep-until-expiring", "--deploy-hook", HOOK,
    ], check=True)
    # Reconfigure also saves the deploy hook on a lineage reused by certonly.
    subprocess.run([client, "reconfigure", "--non-interactive", "--cert-name", name,
                    *challenge, "--preferred-profile", "shortlived", "--deploy-hook", HOOK], check=True)
    activate_ip_certificate(state, config, LE_LIVE / name, str(address), group)


def activate_ip_certificate(state, previous, lineage, address, group):
    from .cli import write_private

    config = previous.copy()
    stage_certificate(state, config, lineage / "fullchain.pem", lineage / "privkey.pem",
                      address, group, ip=True)
    config["ip_certificate"] = lineage.name
    config.pop("domain_certificate", None)
    path = state / "config.json"
    started = False
    try:
        write_private(state, path, json.dumps(config).encode())
        started = True
        subprocess.run(["systemctl", "try-restart", "aptpanel.service"], check=True)
    except (OSError, subprocess.SubprocessError):
        if started:
            write_private(state, path, json.dumps(previous).encode())
            subprocess.run(["systemctl", "try-restart", "aptpanel.service"], check=False)
        shutil.rmtree(state / config["certificate_dir"])
        raise
    if previous.get("ip_certificate") and re.fullmatch(r"tls-[a-z0-9_]+", previous["certificate_dir"]):
        shutil.rmtree(state / previous["certificate_dir"], ignore_errors=True)


def deploy_ip_certificate(state, config, group):
    name = config.get("ip_certificate")
    if not name:
        return
    lineage = LE_LIVE / name
    if os.environ.get("RENEWED_LINEAGE") != str(lineage):
        return
    address = public_ip(config["access_host"])
    if name != "aptpanel-ip-" + address.packed.hex():
        raise ValueError("续签证书与当前面板 IP 不匹配。")
    activate_ip_certificate(state, config, lineage, str(address), group)


def renew_ip_certificate(state, config, group):
    address = public_ip(config["access_host"])
    name = "aptpanel-ip-" + address.packed.hex()
    if config.get("ip_certificate") != name:
        raise ValueError("当前证书未由 AptPanel 的 Certbot 续签流程管理。")
    client, _ = certbot_client()
    subprocess.run([client, "renew", "--non-interactive", "--cert-name", name], check=True)

    # Confirm deployment even if Certbot reports success after a hook failure.
    from .cli import load

    current = load(state)
    if current.get("ip_certificate") != name:
        return
    lineage = LE_LIVE / name
    installed = state / current["certificate_dir"] / "cert.pem"
    if installed.read_bytes() != (lineage / "fullchain.pem").read_bytes():
        activate_ip_certificate(state, current, lineage, str(address), group)


def checked_domains(value):
    domains = list(dict.fromkeys(value.lower().split()))
    if not 1 <= len(domains) <= 20 or any(len(item) > 253 or not DOMAIN.fullmatch(item) for item in domains):
        raise ValueError("请输入有效域名，多个域名用空格分隔。")
    return domains


def domain_client():
    for path, timer in (("/usr/bin/certbot", "certbot.timer"),
                        ("/snap/bin/certbot", "snap.certbot.renew.timer")):
        if Path(path).is_file():
            return path, timer
    raise ValueError("请先通过系统软件包安装 Certbot。")


def enable_timer(timer):
    if timer == "certbot.timer":
        subprocess.run(["systemctl", "enable", "--now", timer], check=True)
    subprocess.run(["systemctl", "is-active", "--quiet", timer], check=True)


def issue_domains(name, domains, email, challenge, hook, *, timeout=360):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+\-]*@[A-Za-z0-9.-]+\.[A-Za-z0-9-]+", email):
        raise ValueError("请输入有效的联系邮箱。")
    for domain in domains:
        import socket
        try:
            socket.getaddrinfo(domain, 80, type=socket.SOCK_STREAM)
        except OSError:
            raise ValueError(f"{domain} 无法解析，请检查 DNS。") from None
    client, timer = domain_client()
    enable_timer(timer)
    command = [client, "certonly", "--non-interactive", "--agree-tos", "--email", email,
               "--server", ACME_SERVER, *challenge, "--cert-name", name, "--deploy-hook", hook]
    for domain in domains:
        command.extend(("-d", domain))
    result = subprocess.run(command, text=True, capture_output=True, timeout=timeout)
    if result.returncode:
        raise ValueError("Certbot 签发失败，请检查 DNS、验证方式和 TCP 80。 " + result.stderr[-1200:])
    return LE_LIVE / name


def domain_lineage(domain):
    return "aptpanel-domain-" + hashlib.sha256(domain.encode()).hexdigest()[:32]


def panel_domain(state, config, domain, email, group, webroot=None):
    domains = checked_domains(domain)
    if len(domains) != 1:
        raise ValueError("面板访问地址须为单个域名。")
    domain = domains[0]
    challenge = ["--standalone"]
    if webroot is not None:
        if not webroot.is_absolute() or not webroot.is_dir():
            raise ValueError("请输入处理 ACME 验证的绝对目录。")
        challenge = ["--webroot", "--webroot-path", str(webroot.resolve())]
    lineage = issue_domains(domain_lineage(domain), domains, email, challenge,
                            "/usr/bin/aptpanel deploy-domain-certificate")
    activate_domain(state, config, lineage, domain, group)


def activate_domain(state, previous, lineage, domain, group):
    config = previous.copy()
    stage_certificate(state, config, lineage / "fullchain.pem", lineage / "privkey.pem", domain, group)
    config.pop("ip_certificate", None)
    config["domain_certificate"] = lineage.name
    apply_panel_certificate(state, previous, config)


def apply_panel_certificate(state, previous, config):
    from .cli import MANAGED, write_private

    path = state / "config.json"
    written = False
    try:
        write_private(state, path, json.dumps(config).encode())
        written = True
        if state == MANAGED:
            subprocess.run(["systemctl", "try-restart", "aptpanel.service"], check=True)
    except (OSError, subprocess.SubprocessError):
        if written:
            write_private(state, path, json.dumps(previous).encode())
            if state == MANAGED:
                subprocess.run(["systemctl", "try-restart", "aptpanel.service"], check=False)
        shutil.rmtree(state / config["certificate_dir"])
        raise
    old = previous["certificate_dir"]
    if old != config["certificate_dir"] and re.fullmatch(r"(?:tls-[a-z0-9_]+|\.setup-[a-z0-9_]+-tls)", old):
        shutil.rmtree(state / old, ignore_errors=True)


def self_signed(state, previous, group, *, address=None, force=False):
    from datetime import datetime, timedelta, timezone

    config = previous.copy()
    host = address or previous["access_host"]
    ipaddress.ip_address(host)
    cert = state / previous["certificate_dir"] / "cert.pem"
    if not force:
        if previous.get("ip_certificate") or previous.get("domain_certificate"):
            return
        from cryptography import x509
        current = x509.load_pem_x509_certificate(cert.read_bytes())
        if current.issuer != current.subject:
            return
        expiry = (current.not_valid_after_utc if hasattr(current, "not_valid_after_utc")
                  else current.not_valid_after.replace(tzinfo=timezone.utc))
        if expiry > datetime.now(timezone.utc) + timedelta(days=14):
            return
    with tempfile.TemporaryDirectory(dir=state) as folder:
        cert, key = Path(folder) / "cert.pem", Path(folder) / "key.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:3072", "-nodes",
                        "-days", "90", "-subj", "/CN=AptPanel", "-addext", f"subjectAltName=IP:{host}",
                        "-keyout", key, "-out", cert], check=True, capture_output=True)
        stage_certificate(state, config, cert, key, host, group, ip=True)
    config.pop("domain_certificate", None)
    config.pop("ip_certificate", None)
    apply_panel_certificate(state, previous, config)
