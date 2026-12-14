"""Create the Mac's signing key for the Mini App relay.

    uv run scripts/webapp_keys.py      # adds WEBAPP_SIGNING_KEY to .env if it is missing

Prints the public key, which goes into the Vercel project as AGENT_PUBLIC_KEY. The private
key stays in .env and is never printed. Running it again prints the same public key.
"""

from __future__ import annotations

import base64
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat

from football_predictor.config import ROOT, Secrets
from football_predictor.webapp.relay import load_key, public_key_b64


def ensure_key(env: Path = ROOT / ".env") -> tuple[str, bool]:
    """(public key, created?). Appends WEBAPP_SIGNING_KEY to `env` if it has none."""
    secret = Secrets(_env_file=env).webapp_signing_key
    if secret is not None:
        return public_key_b64(load_key(secret.get_secret_value())), False
    key = Ed25519PrivateKey.generate()
    raw = key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    text = env.read_text(encoding="utf-8") if env.exists() else ""
    lines = [ln for ln in text.splitlines() if not ln.startswith("WEBAPP_SIGNING_KEY=")]
    lines.append(f"WEBAPP_SIGNING_KEY={base64.b64encode(raw).decode()}")
    env.write_text("\n".join(lines) + "\n", encoding="utf-8")
    env.chmod(0o600)
    return public_key_b64(key), True


def main() -> None:
    public, created = ensure_key()
    if created:
        print("Додано WEBAPP_SIGNING_KEY у .env (приватний ключ, нікому не показуйте).")
    print("Додайте у Vercel (Settings → Environment Variables):")
    print(f"AGENT_PUBLIC_KEY={public}")


if __name__ == "__main__":
    main()
