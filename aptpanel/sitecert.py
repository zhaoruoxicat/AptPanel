"""Manage protected PEM bundles and Certbot lineages for native sites."""
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import re
import shutil
import ssl
import subprocess
import tempfile

from cryptography import x509

from . import certificates as tls
from . import nativeconfig as native

CUSTOM = Path("/var/lib/aptpanel/site-certs")
ENGINE_PACKAGES = {"nginx": "--nginx", "apache2": "--apache"}
SITE_HOOK = "/usr/bin/aptpanel deploy-site-certificate"


def check_bundle(cert, key, domains):
    certificate = x509.load_pem_x509_certificate(cert.read_bytes())
    if hasattr(certificate, "not_valid_before_utc"):
        start, end = certificate.not_valid_before_utc, certificate.not_valid_after_utc
    else:
        start = certificate.not_valid_before.replace(tzinfo=timezone.utc)
        end = certificate.not_valid_after.replace(tzinfo=timezone.utc)
    if not start <= datetime.now(timezone.utc) < end:
        raise ValueError("证书尚未生效或已过期。")
    try:
        names = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName)
    except x509.ExtensionNotFound:
        raise ValueError("证书缺少 SAN。") from None
    dns = {item.lower() for item in names.value.get_values_for_type(x509.DNSName)}
    if any(name not in dns and "*." + name.partition(".")[2] not in dns for name in domains):
        raise ValueError("证书 SAN 未覆盖全部指定域名。")
    try:
        ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(cert, key, password="")
    except ssl.SSLError:
        raise ValueError("证书链或私钥无效，或证书与私钥不匹配。") from None
    return end.isoformat()


def custom_bundle(cert, key, chain, domains):
    CUSTOM.mkdir(mode=0o700, exist_ok=True)
    folder = Path(tempfile.mkdtemp(prefix="site-", dir=CUSTOM))
    try:
        for name, value in (("fullchain.pem", cert.strip() + "\n" + chain.strip() + "\n"),
                            ("privkey.pem", key)):
            with os.fdopen(os.open(folder / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as stream:
                stream.write(value)
        check_bundle(folder / "fullchain.pem", folder / "privkey.pem", domains)
    except Exception:
        shutil.rmtree(folder)
        raise
    return folder


def lineage_name(engine, site):
    return "aptpanel-site-" + engine + "-" + hashlib.sha256(site.encode()).hexdigest()[:24]


def site_text(engine, site, domains):
    if engine not in ENGINE_PACKAGES:
        raise ValueError("请选择支持的 Web 服务器。")
    original = native.read(native.target(engine, site))
    text = original.decode()
    if engine == "nginx":
        directives = re.findall(r"(?m)^\s*server_name\s+([^;]+);", text)
    else:
        directives = re.findall(r"(?im)^\s*Server(?:Name|Alias)\s+([^\r\n#]+)", text)
    configured = set(" ".join(directives).lower().split())
    if not set(domains) <= configured:
        raise ValueError("指定域名需要先写入该站点的 ServerName、ServerAlias 或 server_name。")
    return original, text


def attach(engine, site, original, text, folder, run):
    cert, key = folder / "fullchain.pem", folder / "privkey.pem"
    instructions = f"证书路径 {cert}，私钥路径 {key}。请在原生配置中添加 HTTPS。"
    if not site.startswith("aptpanel-"):
        return instructions
    managed = r"(?:/var/lib/aptpanel/site-certs/site-[a-z0-9_]+|/etc/letsencrypt/live/aptpanel-site-(?:nginx|apache2)-[a-f0-9]{24})"
    if engine == "nginx":
        certificate = r"(?m)^(\s*ssl_certificate\s+)" + managed + r"/fullchain\.pem;"
        private_key = r"(?m)^(\s*ssl_certificate_key\s+)" + managed + r"/privkey\.pem;"
        if len(re.findall(certificate, text)) == len(re.findall(private_key, text)) == 1:
            updated = re.sub(certificate, lambda m: f"{m[1]}{cert};", text)
            updated = re.sub(private_key, lambda m: f"{m[1]}{key};", updated)
            return native.save(engine, site, native.digest(original), updated, run)
        marker = "    listen 80;\n"
        if text.count(marker) != 1 or re.search(r"\b(?:ssl_certificate|443)\b", text) or text.count("server {") != 1:
            return instructions
        replacement = marker + f"    listen 443 ssl;\n    ssl_certificate {cert};\n    ssl_certificate_key {key};\n"
    else:
        certificate = r"(?im)^(\s*SSLCertificateFile\s+)" + managed + r"/fullchain\.pem$"
        private_key = r"(?im)^(\s*SSLCertificateKeyFile\s+)" + managed + r"/privkey\.pem$"
        if len(re.findall(certificate, text)) == len(re.findall(private_key, text)) == 1:
            updated = re.sub(certificate, lambda m: f"{m[1]}{cert}", text)
            updated = re.sub(private_key, lambda m: f"{m[1]}{key}", updated)
            return native.save(engine, site, native.digest(original), updated, run)
        marker = "<VirtualHost *:80>\n"
        if text.count(marker) != 1 or len(re.findall(r"<VirtualHost\b", text, re.I)) != 1:
            return instructions
        native.validate(engine, site, run, reload=False)
        modules = run(["/usr/sbin/apache2ctl", "-M"]).stdout
        if "ssl_module" not in modules:
            return "请先通过 a2enmod ssl 启用 Apache SSL 模块。" + instructions
        ssl_block = text.replace(marker, "<VirtualHost *:443>\n"
                                 f"    SSLEngine on\n    SSLCertificateFile {cert}\n"
                                 f"    SSLCertificateKeyFile {key}\n", 1)
        updated = text + "\n" + ssl_block
        return native.save(engine, site, native.digest(original), updated, run)
    updated = text.replace(marker, replacement, 1)
    return native.save(engine, site, native.digest(original), updated, run)


def deploy(engine, site, names, run, *, cert="", key="", chain="", email=""):
    domains = tls.checked_domains(names)
    original, content = site_text(engine, site, domains)
    if email:
        folder = tls.issue_domains(lineage_name(engine, site), domains, email,
                                   [ENGINE_PACKAGES[engine]], SITE_HOOK)
        check_bundle(folder / "fullchain.pem", folder / "privkey.pem", domains)
    else:
        folder = custom_bundle(cert, key, chain, domains)
    try:
        with native.CONFIG_LOCK:
            result = attach(engine, site, original, content, folder, run)
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        return f"证书已保存，站点配置应用失败。{error} 证书位于 {folder}。"
    return f"{result} 到期时间 {check_bundle(folder / 'fullchain.pem', folder / 'privkey.pem', domains)}。"


def renewal_hook(run):
    lineage = Path(os.environ.get("RENEWED_LINEAGE", "/"))
    match = re.fullmatch(r"aptpanel-site-(nginx|apache2)-[a-f0-9]{24}", lineage.name)
    if lineage.parent != tls.LE_LIVE or not match:
        return
    native.validate(match[1], "", run)


def dry_run():
    client, _ = tls.domain_client()
    result = subprocess.run([client, "renew", "--dry-run", "--non-interactive"],
                            text=True, capture_output=True, timeout=600)
    if result.returncode:
        raise ValueError("模拟续期失败。 " + result.stderr[-1500:])
    return "Certbot 模拟续期已完成。"


def inventory(run):
    rows = []
    for root in (CUSTOM, tls.LE_LIVE):
        for directory in sorted(root.glob("site-*" if root == CUSTOM else "aptpanel-*")):
            try:
                cert = x509.load_pem_x509_certificate((directory / "fullchain.pem").read_bytes())
                end = cert.not_valid_after_utc if hasattr(cert, "not_valid_after_utc") else cert.not_valid_after.replace(tzinfo=timezone.utc)
                san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
                hosts = [str(item.value) for item in san]
                rows.append([str(directory), ", ".join(hosts), end.isoformat(), root == tls.LE_LIVE])
            except (OSError, ValueError, x509.ExtensionNotFound):
                continue
    timers = {timer: run(["/usr/bin/systemctl", "is-active", timer], check=False).stdout.strip()
              for timer in ("certbot.timer", "snap.certbot.renew.timer")}
    return {"rows": rows, "timers": timers}
