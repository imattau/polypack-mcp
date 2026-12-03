"""Human-steer signing.

Agents share the human's Unix user, so this is a speed bump, not a security
boundary: it stops an agent from forging a steer by accident or by a naive
prompt injection, because the key is never offered to agents. Real attribution
needs per-client tokens in polypack-mcp.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
from pathlib import Path

DEFAULT_KEY_PATH = Path(os.environ.get("POLYPACK_BOARD_KEY", "~/.config/polypack-board/human.key")).expanduser()


def load_key(path: Path = DEFAULT_KEY_PATH, create: bool = False) -> bytes | None:
    path = Path(path).expanduser()
    if path.exists():
        return bytes.fromhex(path.read_text().strip())
    if not create:
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    key = secrets.token_bytes(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(key.hex())
    return key


def sign(key: bytes, task_id: str, action: str, text: str, ts: float) -> str:
    message = "\x1f".join([task_id, action, text, repr(float(ts))]).encode()
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def verify(key: bytes | None, task_id: str, text: str, metadata: dict) -> bool:
    if key is None or metadata.get("author") != "human":
        return False
    sig, ts = metadata.get("sig"), metadata.get("ts")
    if not isinstance(sig, str) or not isinstance(ts, (int, float)):
        return False
    expected = sign(key, task_id, str(metadata.get("action", "steer")), text, ts)
    return hmac.compare_digest(sig, expected)
