import hashlib
import hmac


def sign(body: bytes, secret: str) -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def verify_signature(body: bytes, signature: str | None, secret: str) -> bool:
    """Check the provider's HMAC-SHA256 signature over the raw request body.

    compare_digest takes the same time whether the first or last character differs,
    so an attacker can't guess a valid signature byte by byte.
    """
    if not signature:
        return False
    return hmac.compare_digest(sign(body, secret), signature)
