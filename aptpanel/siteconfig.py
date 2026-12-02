"""Generate native site configurations from structured fields."""
import os
from pathlib import Path
import re

DOMAIN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
DOCUMENT_ROOT = Path("/var/www")
FOLDER_PART = re.compile(r"[\w.-]+")


def document_root(folder):
    value = folder.strip().rstrip("/")
    if value == str(DOCUMENT_ROOT):
        raise ValueError("请选择 /var/www 下的网站子目录，例如 /var/www/example.com。")
    relative = value.removeprefix(str(DOCUMENT_ROOT) + "/")
    if value.startswith("/") and relative == value:
        raise ValueError("网站根目录须位于 /var/www 下，例如 /var/www/example.com。")
    parts = relative.split("/")
    if any(part in {".", ".."} or not FOLDER_PART.fullmatch(part) for part in parts):
        raise ValueError("目录名可使用字母、数字、中文、点、连字符和下划线，例如 example.com/public。")

    root = DOCUMENT_ROOT.joinpath(*parts)
    try:
        resolved = root.resolve(strict=True)
    except (FileNotFoundError, NotADirectoryError):
        raise ValueError(f"网站根目录不存在，请先创建 {root}。") from None
    except RuntimeError:
        raise ValueError("网站根目录路径中有循环的符号链接。") from None
    if resolved != root or not root.is_dir():
        raise ValueError("网站根目录必须是实际目录，路径中不能含有符号链接。")
    return root


def create_site(engine, names, folder, php, run):
    domains = list(dict.fromkeys(names.lower().split()))
    if not 1 <= len(domains) <= 20 or any(len(name) > 200 or not DOMAIN.fullmatch(name) for name in domains):
        raise ValueError("请输入有效域名，多个域名用空格分隔。")
    root = document_root(folder)
    if php and not re.fullmatch(r"[0-9]+\.[0-9]+", php):
        raise ValueError("请输入已安装的 PHP-FPM 版本。")
    fpm = Path(f"/run/php/php{php}-fpm.sock")
    if php and not fpm.is_socket():
        raise ValueError("请先启动所选版本的 PHP-FPM 服务。")
    if engine == "nginx":
        content = (f"server {{\n    listen 80;\n    server_name {' '.join(domains)};\n"
                   f"    root {root};\n    disable_symlinks on from=$document_root;\n    index index.php index.html;\n")
        if php:
            content += (f"    location ~ \\.php$ {{\n        try_files $uri =404;\n"
                        f"        include fastcgi.conf;\n        fastcgi_pass unix:{fpm};\n    }}\n")
        content += "    location ~* \\.(?:php[0-9]*|phtml|phar|phps)(?:/|$) { return 404; }\n"
        content += "}\n"
    elif engine == "apache2":
        content = (f"<VirtualHost *:80>\n    ServerName {domains[0]}\n"
                   f"    DocumentRoot {root}\n    <Directory {root}>\n        Options -Indexes -FollowSymLinks -SymLinksIfOwnerMatch\n"
                   "        AllowOverride None\n        Require all granted\n    </Directory>\n")
        if len(domains) > 1:
            content += f"    ServerAlias {' '.join(domains[1:])}\n"
        content += '    <FilesMatch "\\.php$">\n'
        if php:
            if "proxy_fcgi_module" not in run(["/usr/sbin/apache2ctl", "-M"]).stdout:
                raise ValueError("请先在服务器上启用 Apache 的 proxy_fcgi 模块。")
            content += f'        SetHandler "proxy:unix:{fpm}|fcgi://localhost/"\n'
        else:
            content += "        Require all denied\n"
        content += "    </FilesMatch>\n"
        content += ('    <FilesMatch "(?i)\\.(?:php[0-9]+|phtml|phar|phps)$">\n'
                    '        Require all denied\n    </FilesMatch>\n</VirtualHost>\n')
    else:
        raise ValueError("不支持此 Web 服务器。")
    base = Path("/etc") / engine
    from .nativeconfig import validate
    for path in (base / "sites-available").glob("*"):
        if path.is_file() and not path.is_symlink():
            text = path.read_text(errors="replace")
            declarations = re.findall(r"(?im)^\s*(?:server_name|ServerName|ServerAlias)\s+([^;#\r\n]+)", text)
            words = set(" ".join(declarations).lower().split())
            if words.intersection(domains):
                raise ValueError(f"已有域名出现在配置文件 {path.name} 中。")
    filename = "aptpanel-" + domains[0] + ".conf"
    available = base / "sites-available" / filename
    enabled = base / "sites-enabled" / filename
    with available.open("x", encoding="utf-8") as stream:
        stream.write(content)
    linked = False
    try:
        os.symlink(available, enabled)
        linked = True
        validate(engine, filename, run)
    except Exception:
        if linked:
            enabled.unlink()
        available.unlink()
        raise
    return f"已创建 {filename}。"



def change_site(engine, filename, enabled, run):
    tests = {"nginx": ["/usr/sbin/nginx", "-t"], "apache2": ["/usr/sbin/apache2ctl", "configtest"]}
    from .nativeconfig import target, validate
    if engine not in tests:
        raise ValueError("不支持此 Web 服务器。")
    available = target(engine, filename)
    base = available.parent.parent
    active = base / "sites-enabled" / filename
    if not available.is_file() or available.is_symlink():
        raise ValueError("网站配置文件不存在。")
    if active.is_symlink():
        if active.resolve() != available:
            raise ValueError("启用链接指向了其他配置文件。")
        if enabled:
            return "网站已启用。"
        target = os.readlink(active)
        active.unlink()
    elif active.exists() or not enabled:
        raise ValueError("当前网站无法执行此操作。")
    else:
        if engine == "apache2" and not filename.endswith(".conf"):
            raise ValueError("Apache 站点文件须以 .conf 结尾。")
        os.symlink(available, active)
    try:
        validate(engine, filename, run)
    except Exception:
        if enabled:
            active.unlink()
        else:
            os.symlink(target, active)
        raise
    return "已启用网站。" if enabled else "已禁用网站。"


def delete_site(engine, filename, confirm, run):
    from .nativeconfig import read, target
    if engine not in {"nginx", "apache2"} or filename != confirm:
        raise ValueError("请输入相同的文件名以确认删除站点配置。")
    path = target(engine, filename)
    original = read(path)
    enabled = path.parent.parent / "sites-enabled" / filename
    was_enabled = os.path.lexists(enabled)
    if was_enabled:
        change_site(engine, filename, False, run)
    try:
        if read(path) != original:
            raise ValueError("站点配置已被外部修改。")
        from .cli import MANAGED
        import tempfile
        backups = MANAGED / "backups"
        backups.mkdir(mode=0o700, exist_ok=True)
        with tempfile.NamedTemporaryFile(prefix=f"deleted-{engine}-{filename}-", dir=backups, delete=False) as backup:
            backup.write(original)
        path.unlink()
    except (OSError, ValueError):
        if was_enabled:
            change_site(engine, filename, True, run)
        raise
    return "站点配置已删除并备份，网站数据仍保留。"
