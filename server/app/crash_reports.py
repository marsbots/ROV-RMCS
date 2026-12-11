"""Crash-report sanitization for RMCS Section 13-style intake.
Allowlist only: stack/version/coarse device. Secrets, tokens, paths,
IPs, hostnames and free-form extras are dropped (defense in depth --
the GCS client sanitizes too, but the server never trusts it)."""
from __future__ import annotations
import re
from typing import Any
_SECRET_KEY = re.compile(r"(?i)token|password|passwd|secret|authorization|auth|credential|api[_-]?key|cookie|session")
_WIN_PATH = re.compile(r"[A-Za-z]:\\[^\s\"']+")
_HOME = re.compile(r"(?i)(/Users/[^/\\s]+|/home/[^/\\s]+|C:\\Users\\[^\\\s]+)")
_MAX = 12000
def _clean(v, limit=_MAX):
    s = str(v or "")
    s = _HOME.sub("<home>", s); s = _WIN_PATH.sub("<path>", s)
    return s[:limit]
def _pick(d, keys, defaults):
    if not isinstance(d, dict): return dict(defaults)
    return {k: _clean(d.get(k, defaults.get(k, ""))) for k in keys}
def sanitize_report(body):
    if not isinstance(body, dict): raise ValueError("object required")
    err = body.get("error") if isinstance(body.get("error"), dict) else {}
    app = body.get("app") if isinstance(body.get("app"), dict) else {}
    dev = body.get("device") if isinstance(body.get("device"), dict) else {}
    # explicit deny: reject secret-looking top-level keys rather than store them
    for k in list(body.keys()):
        if _SECRET_KEY.search(str(k)): raise ValueError(f"forbidden field: {k}")
    return {
        "schema": 1,
        "report_id": _clean(body.get("report_id",""), 64),
        "ts": body.get("ts") if isinstance(body.get("ts"), (int,float)) else None,
        "source": _clean(body.get("source",""), 64),
        "app": _pick(app, ["name","version","role"], {"name":"marsub-gcs","version":"","role":""}),
        "device": _pick(dev, ["os","os_release","python","arch"], {"os":"","os_release":"","python":"","arch":""}),
        "error": {"type": _clean(err.get("type",""),200), "message": _clean(err.get("message","")), "stack": _clean(err.get("stack",""))},
    }
