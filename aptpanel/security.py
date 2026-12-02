import hashlib
import hmac
import secrets


def password_hash(password, salt):
    return hashlib.scrypt(
        password.encode(), salt=salt, n=2**17, r=8, p=1, maxmem=160 * 1024**2
    ).hex()


def password_record(password):
    salt = secrets.token_bytes(16)
    return {"salt": salt.hex(), "digest": password_hash(password, salt)}


def password_matches(password, record):
    actual = password_hash(password, bytes.fromhex(record["salt"]))
    return hmac.compare_digest(actual, record["digest"])
