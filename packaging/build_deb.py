from pathlib import Path
import shutil
import subprocess
import tempfile
from runpy import run_path

root = Path(__file__).resolve().parent.parent
version = run_path(str(root / "aptpanel" / "__init__.py"))["__version__"]
dist = root / "dist"
dist.mkdir(exist_ok=True)
with tempfile.TemporaryDirectory() as tmp:
    tree = Path(tmp)
    metadata = tree / "DEBIAN"
    metadata.mkdir()
    (metadata / "control").write_text(
        f"Package: aptpanel\nVersion: {version}\nSection: admin\nPriority: optional\n"
        "Architecture: all\nMaintainer: AptPanel Project\n"
        "Depends: python3 (>= 3.10), python3-cryptography, gunicorn, openssl, adduser, systemd, qrencode, util-linux, iproute2, debconf\n"
        "Description: Lightweight Ubuntu Server management panel\n",
        encoding="utf-8",
    )
    shutil.copyfile(root / "packaging/postinst", metadata / "postinst")
    (metadata / "postinst").chmod(0o755)
    files = {
        "packaging/aptpanel": "usr/bin/aptpanel",
        "packaging/aptpanel.service": "lib/systemd/system/aptpanel.service",
        "packaging/aptpanel-pma-fpm.conf": "usr/lib/aptpanel/aptpanel-pma-fpm.conf",
    }
    files.update({str(path.relative_to(root)): f"lib/systemd/system/{path.name}"
                  for path in (root / "packaging").glob("aptpanel-*")
                  if path.suffix in {".service", ".timer", ".socket"}})
    files.update({str(path.relative_to(root)): f"usr/lib/aptpanel/aptpanel/{path.name}"
                  for path in (root / "aptpanel").glob("*.py")})
    for source, destination in files.items():
        target = tree / destination
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(root / source, target)
        target.chmod(0o755 if destination == "usr/bin/aptpanel" else 0o644)
    tree.chmod(0o755)
    for directory in tree.rglob("*"):
        if directory.is_dir():
            directory.chmod(0o755)
    subprocess.run(
        ["dpkg-deb", "--root-owner-group", "--build", tree, dist / f"aptpanel_{version}_all.deb"],
        check=True,
    )
