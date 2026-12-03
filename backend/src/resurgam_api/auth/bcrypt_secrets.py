"""bcrypt for every secret RESURGAM stores as a hash: local passwords,
recovery codes, the break-glass password and the lab-agent/appliance tokens.

bcrypt only uses the first 72 bytes of its input. bcrypt 4 cut longer input
off silently; bcrypt 5 raises `ValueError` instead -- which surfaced as an
HTTP 500 for a login with a long password and for any `/lab-agent/*` call
that carried a user session (a JWT is longer than 72 bytes) instead of the
agent's token. So:

- `check_secret` compares the first 72 bytes, exactly what bcrypt 4 did when
  it created the hashes stored so far, and never raises for bad input.
- `hash_secret` refuses longer input (`SecretTooLongError`) instead of
  storing a hash that would silently ignore the rest.
"""

import bcrypt

BCRYPT_MAX_BYTES = 72


class SecretTooLongError(ValueError):
    """The secret is longer than bcrypt can use (72 bytes in UTF-8)."""


def hash_secret(secret: str) -> str:
    data = secret.encode("utf-8")
    if len(data) > BCRYPT_MAX_BYTES:
        raise SecretTooLongError(f"longer than {BCRYPT_MAX_BYTES} bytes")
    return bcrypt.hashpw(data, bcrypt.gensalt()).decode("utf-8")


def check_secret(secret: str, secret_hash: str) -> bool:
    try:
        return bcrypt.checkpw(secret.encode("utf-8")[:BCRYPT_MAX_BYTES], secret_hash.encode("utf-8"))
    except ValueError:
        # A malformed stored hash: no match rather than a 500.
        return False
