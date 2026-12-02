"""Read and replace allowlisted native configuration files."""
import hashlib
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
from threading import RLock

from .php import SAPIS, VERSION

CONFIG_LOCK = RLock()
LIMIT = 128 * 1024
SITE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,239}")
TESTS = {
    "nginx": ["/usr/sbin/nginx", "-t"],
    "apache2": ["/usr/sbin/apache2ctl", "configtest"],
}


def trusted(path):
    if path.resolve(strict=True) != path:
        raise ValueError("配置路径不能包含符号链接。")
    for entry in (path, *path.parents):
        info = entry.stat()
        if info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError("配置路径必须由 root 管理。")
    if not path.is_file():
        raise ValueError("配置路径必须是普通文件。")
    return path


def target(engine, name):
    if engine in TESTS and SITE_NAME.fullmatch(name):
        return trusted(Path("/etc") / engine / "sites-available" / name)
    if engine == "php":
        parts = name.split("/")
        if len(parts) >= 3 and VERSION.fullmatch(parts[0]) and parts[1] in SAPIS:
            relative = parts[2:]
            if relative == ["php.ini"] or (
                    parts[1] == "fpm" and (
                        relative == ["php-fpm.conf"] or
                        len(relative) == 2 and relative[0] == "pool.d"
                        and SITE_NAME.fullmatch(relative[1]) and relative[1].endswith(".conf"))):
                return trusted(Path("/etc/php").joinpath(*parts))
    raise ValueError("配置文件不在允许范围内。")


def read(path):
    with path.open("rb") as stream:
        data = stream.read(LIMIT + 1)
    if len(data) > LIMIT:
        raise ValueError("配置文件超过大小限制。")
    return data


def digest(data):
    return hashlib.sha256(data).hexdigest()


def atomic(path, contents, info):
    fd, temp = tempfile.mkstemp(prefix=".aptpanel-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchown(stream.fileno(), info.st_uid, info.st_gid)
            os.fchmod(stream.fileno(), stat.S_IMODE(info.st_mode) & 0o777)
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def validate(engine, name, run, *, reload=True):
    if engine in TESTS:
        command, unit = TESTS[engine], engine
    else:
        version, sapi, *_ = name.split("/")
        if sapi == "cli":
            command, unit = [f"/usr/bin/php{version}", "-m"], None
        elif sapi == "fpm":
            unit = f"php{version}-fpm"
            command = [f"/usr/sbin/{unit}", "-t"]
        else:
            command, unit = TESTS["apache2"], "apache2"
    result = run(command, check=False)
    output = result.stdout + result.stderr
    if result.returncode or re.search(r"conflicting server name|PHP (?:Warning|Fatal error|Parse error)", output, re.I):
        raise ValueError("配置检查失败。 " + output[-1900:])
    if reload and unit and run(["/usr/bin/systemctl", "is-active", "--quiet", unit], check=False).returncode == 0:
        run(["/usr/bin/systemctl", "reload", unit])


def save(engine, name, revision, contents, run):
    path = target(engine, name)
    previous = read(path)
    if digest(previous) != revision:
        raise ValueError("配置已被修改。请重新打开文件并合并变更。")
    newline = "\r\n" if b"\r\n" in previous and b"\n" not in previous.replace(b"\r\n", b"") else "\n"
    data = contents.replace("\r\n", "\n").replace("\n", newline).encode()
    if len(data) > LIMIT or b"\0" in data:
        raise ValueError("配置内容超出大小限制或含有空字节。")
    if data == previous:
        return "配置内容没有变化。"
    enabled = path.parent.parent / "sites-enabled" / name if engine in TESTS else None
    if enabled and os.path.lexists(enabled) and (not enabled.is_symlink() or enabled.resolve() != path):
        raise ValueError("现有启用路径指向其他配置。")
    temporary = enabled is not None and not os.path.lexists(enabled)
    from .cli import MANAGED
    backups = MANAGED / "backups"
    backups.mkdir(mode=0o700, exist_ok=True)
    info = path.stat()
    with tempfile.NamedTemporaryFile(prefix=f"{engine}-{path.name}-", dir=backups, delete=False) as backup:
        backup.write(previous)
        backup.flush()
        os.fsync(backup.fileno())
    if read(path) != previous:
        raise ValueError("配置已被修改。请重新打开文件并合并变更。")
    if temporary and engine == "apache2" and not name.endswith(".conf"):
        raise ValueError("Apache 的默认站点包含规则只读取 .conf 文件。")
    atomic(path, data, info)
    try:
        if temporary:
            os.symlink(path, enabled)
        try:
            validate(engine, name, run, reload=not temporary)
        finally:
            if temporary and enabled.is_symlink() and Path(os.readlink(enabled)) == path:
                enabled.unlink()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        if read(path) != data:
            raise ValueError("配置检查失败，同时检测到外部修改。原始备份已保留。") from error
        atomic(path, previous, info)
        if not temporary:
            try:
                validate(engine, name, run)
            except (OSError, ValueError, subprocess.SubprocessError) as recovery:
                raise ValueError("文件已恢复，原有配置重新加载失败。请检查服务器。") from recovery
        raise ValueError(f"应用失败，已恢复原配置。{error}") from error
    return "配置已验证并保存。"
