import base64
import getpass
import hashlib
import hmac
import json
import secrets
import sqlite3
import struct
import subprocess
import time

from urllib.parse import quote, urlencode

from cryptography.fernet import Fernet


def counter(seed, code):
    if len(code) != 6 or not code.isascii() or not code.isdigit():
        return None
    current = int(time.time()) // 30
    for step in (current, current - 1, current + 1):
        digest = hmac.digest(seed, struct.pack(">Q", step), "sha1")
        offset = digest[-1] & 15
        expected = (int.from_bytes(digest[offset:offset + 4], "big") & 0x7fffffff) % 1_000_000
        if hmac.compare_digest(f"{expected:06}", code):
            return step
    return None


def recovery_hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


def enroll(state):
    seed = secrets.token_bytes(20)
    encoded = base64.b32encode(seed).decode()
    uri = "otpauth://totp/" + quote("AptPanel:Administrator") + "?" + urlencode(
        {"secret": encoded, "issuer": "AptPanel", "algorithm": "SHA1", "digits": 6, "period": 30})
    with open("/dev/tty", "w", encoding="utf-8") as terminal:
        terminal.write("请扫描二维码绑定身份验证器。\n")
        terminal.flush()
        subprocess.run(["/usr/bin/qrencode", "-t", "UTF8"], input=uri, text=True,
                       stdout=terminal, check=True)
    first_step = counter(seed, getpass.getpass("Authenticator code: ").strip())
    if first_step is None:
        raise ValueError("The authenticator code did not match.")
    recovery = [secrets.token_hex(12) for _ in range(6)]
    key_path = state / "totp.key"
    if not key_path.exists():
        from .cli import write_private
        write_private(state, key_path, Fernet.generate_key())
    data = {"seed": encoded, "recovery": [recovery_hash(item) for item in recovery],
            "generation": secrets.token_hex(16), "first_step": first_step}
    encrypted = Fernet(key_path.read_bytes()).encrypt(json.dumps(data).encode()).decode()
    return encrypted, recovery


def verify(state, encrypted, code):
    data = json.loads(Fernet((state / "totp.key").read_bytes()).decrypt(encrypted.encode()))
    generation = data["generation"]
    step = counter(base64.b32decode(data["seed"]), code)
    if step is not None and step <= data.get("first_step", -1):
        return False
    hashed = recovery_hash(code)
    if step is None and not any(hmac.compare_digest(item, hashed) for item in data["recovery"]):
        return False
    with sqlite3.connect(state / "auth" / "totp.sqlite") as db:
        db.execute("CREATE TABLE IF NOT EXISTS used (generation TEXT, token TEXT, PRIMARY KEY (generation, token))")
        db.execute("CREATE TABLE IF NOT EXISTS counters (generation TEXT PRIMARY KEY, step INTEGER)")
        if step is None:
            result = db.execute("INSERT OR IGNORE INTO used VALUES (?, ?)", (generation, hashed))
        else:
            result = db.execute("INSERT INTO counters VALUES (?, ?) ON CONFLICT(generation) DO UPDATE "
                                "SET step = excluded.step WHERE excluded.step > counters.step", (generation, step))
        return result.rowcount == 1
