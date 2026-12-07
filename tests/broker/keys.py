"""Generates the test signing key, the static JWKS served to EMQX, and the API key bootstrap file.

Run by run.sh before the stack starts (EMQX fetches the JWKS at boot). Idempotent. The tests load the
same private key through load_key().
"""
import base64
import json
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

STATE = Path(__file__).parent / "state"
KID = "broker-test-1"
API_KEY, API_SECRET = "ocr-broker-test", "ocr-broker-test-secret"


def _b64(n: int) -> str:
    return base64.urlsafe_b64encode(n.to_bytes(32, "big")).rstrip(b"=").decode()


def jwk_for(private_key: ec.EllipticCurvePrivateKey, kid: str) -> dict:
    nums = private_key.public_key().public_numbers()
    return {"kty": "EC", "crv": "P-256", "alg": "ES256", "use": "sig", "kid": kid, "x": _b64(nums.x), "y": _b64(nums.y)}


def load_key() -> ec.EllipticCurvePrivateKey:
    return serialization.load_pem_private_key((STATE / "key.pem").read_bytes(), password=None)


def generate() -> None:
    (STATE / "www" / ".well-known").mkdir(parents=True, exist_ok=True)
    key = ec.generate_private_key(ec.SECP256R1())
    (STATE / "key.pem").write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    (STATE / "www" / ".well-known" / "jwks.json").write_text(json.dumps({"keys": [jwk_for(key, KID)]}))
    boot = STATE / "api_key.bootstrap"
    boot.write_text(f"{API_KEY}:{API_SECRET}:administrator\n")
    boot.chmod(0o644)  # read by the emqx user inside the container


if __name__ == "__main__":
    generate()
