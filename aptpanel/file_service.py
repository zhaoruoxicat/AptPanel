"""Provision and launch the fixed Copyparty file volume."""
import grp
import hashlib
import os
from pathlib import Path
import pwd
import re
import subprocess
import tempfile

VERSION = "1.20.26"
PROGRAM = Path("/var/lib/aptpanel-copyparty/copyparty-sfx.py")
DOCUMENT_ROOT = Path("/var/www")
VOLUME = Path("/srv/aptpanel-files-www")
RUNTIME = Path("/run/aptpanel-files")


def install(source, expected):
    if not re.fullmatch(r"[0-9a-fA-F]{64}", expected):
        raise ValueError("请输入已从可信发行渠道核对的 SHA-256。")
    with source.open("rb") as stream:
        data = stream.read(32 * 1024 * 1024 + 1)
    if len(data) > 32 * 1024 * 1024 or hashlib.sha256(data).hexdigest() != expected.lower():
        raise ValueError("Copyparty 发行文件与提供的 SHA-256 不匹配。")
    DOCUMENT_ROOT.mkdir(mode=0o755, exist_ok=True)
    PROGRAM.parent.mkdir(mode=0o755, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=PROGRAM.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fchmod(stream.fileno(), 0o644)
            os.replace(temp, PROGRAM)
        finally:
            temp.unlink(missing_ok=True)
    subprocess.run(["systemctl", "enable", "--now", "aptpanel-files.service"], check=True)
    subprocess.run(["systemctl", "restart", "aptpanel-files.service"], check=True)


def launch():
    user = pwd.getpwnam("aptpanel-files")
    group = grp.getgrnam("aptpanel-backend")
    if DOCUMENT_ROOT.resolve() != DOCUMENT_ROOT or not DOCUMENT_ROOT.is_dir():
        raise ValueError("/var/www 必须是实际目录。")
    subprocess.run(["/usr/bin/mount", "-o", "remount,bind,nosymfollow,nosuid,nodev,noexec", str(VOLUME)], check=True)
    # The systemd bind is non-recursive and the mount namespace is made a slave
    # so nested mounts cannot be included at launch. Privatize the volume to
    # prevent future mount propagation as well.
    subprocess.run(["/usr/bin/mount", "--make-private", str(VOLUME)], check=True)
    mounts = [line.split() for line in Path("/proc/self/mountinfo").read_text().splitlines()]
    volume = next((parts for parts in mounts if parts[4] == str(VOLUME)), None)
    if (volume is None or "nosymfollow" not in volume[5].split(",")
            or any(parts[4].startswith(str(VOLUME) + "/") for parts in mounts)
            or any(parts[4] == "/var/www" and parts[3] != "/" for parts in mounts)):
        raise ValueError("Copyparty 文件卷含嵌套挂载。")
    os.chown(RUNTIME, user.pw_uid, group.gr_gid)
    os.chmod(RUNTIME, 0o2750)
    indexed = Path("/var/lib/aptpanel-files")
    os.chown(indexed, user.pw_uid, user.pw_gid)
    os.chmod(indexed, 0o700)
    identity = ["/usr/bin/setpriv", "--reuid", str(user.pw_uid), "--regid", str(user.pw_gid),
                "--groups", str(group.gr_gid), "--no-new-privs", "--bounding-set=-all", "--"]
    command = ["/usr/bin/python3", str(PROGRAM)]
    version = subprocess.run([*identity, *command, "--versionb"], check=True,
                             capture_output=True, text=True, timeout=15)
    if version.stdout.strip() != VERSION:
        raise ValueError(f"Copyparty 必须为受支持的 {VERSION} 版本。")
    os.execv(identity[0], [*identity, *command, "-i", f"unix:660:aptpanel-backend:{RUNTIME / 'backend.sock'}",
                         "--rp-loc=/files", "--rproxy", "1", "--no-dav", "--no-logues", "--no-readme",
                         "--xvol", "--xdev", "--no-robots", "-v",
                         f"{VOLUME}:/:rwmd:c,nohtml:c,hist=/var/lib/aptpanel-files"])
