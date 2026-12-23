"""Non-reversible identifiers for comparing Horizon database environments."""
import hashlib
import os
from urllib.parse import urlsplit


def fingerprint(source):
    if source.startswith(("postgres://", "postgresql://")):
        parsed = urlsplit(source)
        safe = (parsed.hostname or "") + "/" + parsed.path.lstrip("/")
    else:
        safe = os.path.abspath(source)
    return hashlib.sha256(safe.encode()).hexdigest()[:12]

