"""Inspect and toggle installed PHP extensions for an explicit SAPI."""
from pathlib import Path
import re
import subprocess

ROOT = Path("/etc/php")
VERSION = re.compile(r"[0-9]+\.[0-9]+")
MODULE = re.compile(r"[A-Za-z0-9_-]+")
SAPIS = ("fpm", "cli", "apache2")


def targets():
    for root in sorted(ROOT.glob("*")):
        if not VERSION.fullmatch(root.name):
            continue
        for sapi in SAPIS:
            if (root / sapi / "php.ini").is_file() and (root / sapi / "conf.d").is_dir():
                yield root, sapi


def active_links(root, sapi, module):
    destination = root / "mods-available" / (module + ".ini")
    directory = root / sapi / "conf.d"
    return [path for path in directory.glob(f"*-{module}.ini")
            if path.is_symlink() and path.resolve() == destination]


def extensions():
    rows = []
    for root, sapi in targets():
        for module in sorted((root / "mods-available").glob("*.ini")):
            if MODULE.fullmatch(module.stem) and module.is_file() and not module.is_symlink():
                rows.append({"version": root.name, "sapi": sapi, "module": module.stem,
                             "enabled": bool(active_links(root, sapi, module.stem))})
    return rows


def toggle(version, sapi, module, enable, run):
    if not VERSION.fullmatch(version) or sapi not in SAPIS or not MODULE.fullmatch(module):
        raise ValueError("PHP 版本、SAPI 或扩展名称无效。")
    root = ROOT / version
    source = root / "mods-available" / (module + ".ini")
    if (root, sapi) not in list(targets()) or not source.is_file() or source.is_symlink():
        raise ValueError("找不到该 PHP 版本、SAPI 或扩展。")
    if bool(active_links(root, sapi, module)) == enable:
        return "扩展已处于所选状态。"

    args = ["-v", version, "-s", sapi, module]
    commands = ("/usr/sbin/phpenmod", "/usr/sbin/phpdismod")
    if not enable:
        commands = commands[::-1]

    try:
        run([commands[0], *args])
        if bool(active_links(root, sapi, module)) != enable:
            raise ValueError("PHP 未应用扩展更改。")
        if sapi == "fpm":
            run([f"/usr/sbin/php-fpm{version}", "-t"])
            unit = f"php{version}-fpm.service"
        elif sapi == "apache2":
            run(["/usr/sbin/apache2ctl", "configtest"])
            unit = "apache2.service"
        else:
            run([f"/usr/bin/php{version}", "-m"])
            unit = None
        if unit and run(["/usr/bin/systemctl", "is-active", "--quiet", unit], check=False).returncode == 0:
            run(["/usr/bin/systemctl", "reload", unit])
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        try:
            run([commands[1], *args])
            if bool(active_links(root, sapi, module)) == enable:
                raise ValueError("PHP 未恢复原有扩展状态。")
        except (OSError, ValueError, subprocess.SubprocessError) as rollback:
            raise ValueError("扩展更改和回滚均失败，请在服务器上检查 PHP 配置。") from rollback
        raise ValueError("扩展更改失败，已恢复原有状态。") from error
    return "已更新 PHP 扩展配置。"
