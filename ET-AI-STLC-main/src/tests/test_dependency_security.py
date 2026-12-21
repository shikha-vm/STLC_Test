"""Public API checks for patched optional authentication dependencies."""

import base64
import hashlib
import hmac
import json

import pytest


def test_rsa_tokens_work_and_mutated_public_keys_cannot_be_hmac_secrets():
    import jwt
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    public = key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    legitimate = jwt.encode({"sub": "fixture"}, private, algorithm="RS256")
    assert jwt.decode(legitimate, public, algorithms=["RS256"]) == {"sub": "fixture"}

    mutated = public.replace(b"-----END PUBLIC KEY-----", b"\t-----END PUBLIC KEY-----")
    # The crypto loader accepts this formatting, so it must still be classified
    # as an asymmetric key rather than usable as an HMAC secret.
    serialization.load_pem_public_key(mutated)

    def encode(value):
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=")

    signing_input = encode({"alg": "HS256", "typ": "JWT"}) + b"." + encode(
        {"sub": "forged"}
    )
    signature = hmac.new(mutated, signing_input, hashlib.sha256).digest()
    forged = signing_input + b"." + base64.urlsafe_b64encode(signature).rstrip(b"=")
    with pytest.raises(jwt.InvalidKeyError):
        jwt.decode(forged, mutated, algorithms=["RS256", "HS256"])
