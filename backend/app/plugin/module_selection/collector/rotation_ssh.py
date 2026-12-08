"""Armbian-side transport for a Collector private credential file."""

import hashlib
import json
import re
import subprocess
from pathlib import Path

from app.plugin.module_selection.collection.credential_receiver import MAX_BYTES, validate


class SshCredentialFile:
    def __init__(self, target: str, key: Path, known_hosts: Path, port: int = 22):
        if not re.fullmatch(r"[A-Za-z0-9_-]+@[A-Za-z0-9][A-Za-z0-9.-]*", target) or not 1 <= port <= 65535:
            raise ValueError("Invalid Collector SSH target")
        for path in (key, known_hosts):
            if not path.is_absolute() or not path.is_file() or path.is_symlink():
                raise ValueError("Expected a dedicated key and pinned host-key file")
        self.command = [
            "ssh", "-F", "/dev/null", "-T", "-p", str(port), "-i", str(key),
            "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none",
            "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={known_hosts}",
            "-o", "GlobalKnownHostsFile=/dev/null", "-o", "ClearAllForwardings=yes",
            "-o", "ConnectTimeout=5", "-o", "ServerAliveInterval=3", "-o", "ServerAliveCountMax=2",
            target, "selection-credential-v1",
        ]

    def request(self, message: dict) -> dict:
        data = json.dumps(message, separators=(",", ":")).encode()
        if len(data) > MAX_BYTES:
            raise ValueError("Credential request too large")
        p = subprocess.run(self.command, input=data, capture_output=True, timeout=15, check=False)
        if p.returncode or len(p.stdout) > MAX_BYTES:
            raise RuntimeError("Collector SSH credential delivery failed")
        return json.loads(p.stdout)

    def read(self) -> dict:
        return validate(self.request({"action": "read"}))

    def replace(self, previous: dict, value: dict) -> None:
        result = self.request({
            "action": "replace",
            "expected_sha256": hashlib.sha256(previous["api_key"].encode()).hexdigest(),
            "credentials": value,
        })
        if result != {"updated": True}:
            raise RuntimeError("Collector credential replacement was not acknowledged")
