"""Fixed-command SSH receiver for one Collector credential file."""

import hashlib
import json
import os
import re
import sys
from pathlib import Path
from uuid import uuid4

MAX_BYTES = 4096


def validate(value):
    if (
        not isinstance(value, dict) or value.get("auth_type") != "machine"
        or not isinstance(value.get("api_url"), str)
        or not re.fullmatch(r"selw_[A-Za-z0-9_-]{43,128}", value.get("api_key", ""))
    ):
        raise ValueError("Invalid machine credentials")
    return value


def respond(path: Path, data: dict) -> dict:
    if not path.is_absolute() or path.is_symlink() or path.stat().st_size > MAX_BYTES:
        raise ValueError("Invalid credential file")
    current = validate(json.loads(path.read_text(encoding="utf-8")))
    if data == {"action": "read"}:
        return current
    if not isinstance(data, dict) or set(data) != {"action", "expected_sha256", "credentials"} or data["action"] != "replace":
        raise ValueError("Unsupported operation")
    digest = hashlib.sha256(current["api_key"].encode()).hexdigest()
    if data["expected_sha256"] != digest:
        raise ValueError("Credential changed before replacement")
    new = validate(data["credentials"])
    if {k: v for k, v in new.items() if k != "api_key"} != {k: v for k, v in current.items() if k != "api_key"}:
        raise ValueError("Only the machine key may change")
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.pending")
    try:
        with os.fdopen(os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w", encoding="utf-8") as out:
            json.dump(new, out)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return {"updated": True}


def main() -> None:
    import fcntl

    try:
        if len(sys.argv) != 2 or os.environ.get("SSH_ORIGINAL_COMMAND") != "selection-credential-v1":
            raise ValueError("Fixed command required")
        request = sys.stdin.buffer.read(MAX_BYTES + 1)
        if len(request) > MAX_BYTES:
            raise ValueError("Request too large")
        path = Path(sys.argv[1])
        if not path.is_absolute():
            raise ValueError("Expected an absolute credential path")
        lock = path.with_name(f".{path.name}.rotation.lock")
        with os.fdopen(os.open(lock, os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR, 0o600), "r+") as file:
            fcntl.flock(file, fcntl.LOCK_EX)
            value = respond(path, json.loads(request))
        sys.stdout.write(json.dumps(value, separators=(",", ":")) + "\n")
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        sys.stderr.write("Collector credential request rejected\n")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
