from resurgam_api.auth.bcrypt_secrets import BCRYPT_MAX_BYTES, SecretTooLongError, check_secret, hash_secret
from resurgam_api.errors import ResurgamApiError


def hash_password(password: str) -> str:
    """Raises `ResurgamApiError` 422 `password_too_long` above bcrypt's
    72-byte limit (UTF-8; fewer characters with umlauts or emoji)."""
    try:
        return hash_secret(password)
    except SecretTooLongError:
        raise ResurgamApiError(
            code="password_too_long",
            message=f"The password is too long: at most {BCRYPT_MAX_BYTES} bytes (UTF-8) are allowed.",
            status_code=422,
        ) from None


def verify_password(password: str, password_hash: str) -> bool:
    return check_secret(password, password_hash)
