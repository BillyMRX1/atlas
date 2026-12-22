"""Redaction applied before anything is logged, displayed or returned."""
from __future__ import annotations

import re
import unicodedata
from typing import Any

_KEYWORDS = r"(?:api[_-]?key|apikey|token|secret|password|passwd|pwd|authorization|auth[_-]?token|access[_-]?key|private[_-]?key|client[_-]?secret|aws_secret_access_key|session[_-]?key|credential)"
# Every repetition that is followed by something else has an upper bound. Without one, long text without spaces took
# quadratic time (200 kB of dotted names: many minutes) and the job that printed it never finished.
_PATTERNS = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"),  # incl. truncated
    re.compile(r"sk-(?:ant-|proj-)?[A-Za-z0-9_\-]{16,}"),
    re.compile(r"(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{16,}"),      # Stripe
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"glpat-[A-Za-z0-9_\-]{20,}"),                         # GitLab
    re.compile(r"(?:AKIA|ASIA)[0-9A-Z]{16}"),
    re.compile(r"xox[abprse]-[A-Za-z0-9\-]{10,}"),
    re.compile(r"AIza[0-9A-Za-z_\-]{30,}"),
    re.compile(r"ya29\.[0-9A-Za-z_\-]{20,}"),                         # Google OAuth access token
    re.compile(r"hf_[A-Za-z0-9]{30,}"),                               # Hugging Face
    re.compile(r"npm_[A-Za-z0-9]{30,}"),
    re.compile(r"eyJ[A-Za-z0-9_\-]{10,1000}\.[A-Za-z0-9_\-]{10,8000}\.[A-Za-z0-9_\-]{5,}"),  # JWT
    re.compile(r"ATLAS_DUMMY_SECRET_[A-Za-z0-9]+"),                    # synthetic test secrets
    re.compile(r"(?i)\b((?:bearer|basic)\s+)[A-Za-z0-9._~+/=\-]{8,}"),
    re.compile(r"(?i)([a-z][a-z0-9+.\-]{0,30}://[^\s:/@]{1,500}:)[^\s@/]{3,2000}(?=@)"),  # user:password@ in URLs
    # key = value / key: value / "key": "value" / <key>value</key>
    re.compile(r"(?i)(" + _KEYWORDS + r"[\w.-]{0,200}[\"']?\s{0,50}[=:]\s{0,50}[\"']?)[^\s\"',;}<]{6,}"),
    re.compile(r"(?i)(<\s{0,50}[\w.-]{0,200}" + _KEYWORDS + r"[\w.-]{0,200}\s{0,50}>)[^<\s]{6,}"),
]
SECRET_KEY_NAMES = re.compile(r"(?i)(api[_-]?key|token|secret|password|passwd|credential|auth|cookie|session)")
MASK = "[REDACTED]"


def redact(text: str) -> str:
    if not text:
        return text
    out = text
    for pat in _PATTERNS:
        if pat.groups:
            out = pat.sub(lambda m: m.group(1) + MASK, out)
        else:
            out = pat.sub(MASK, out)
    return out


_KEY_BEGIN, _KEY_END = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"), re.compile(r"-----END [A-Z ]*PRIVATE KEY-----")
_KEY_BODY = re.compile(r"[ +-]?\s*[A-Za-z0-9+/=]{20,}\s*")


def redact_lines(lines: list[str]) -> tuple[list[str], int]:
    """Mask line by line, for a reader who must see every line: a mask never swallows the lines after it.
    Returns the lines and how many of them have something masked."""
    out, masked, in_key = [], 0, False
    for ln in lines:
        shown = MASK + "\n" if in_key and _KEY_BODY.fullmatch(ln) else redact(ln.rstrip("\n")) + "\n"
        in_key = (in_key or bool(_KEY_BEGIN.search(ln))) and not _KEY_END.search(ln)
        masked += shown.rstrip("\n") != ln.rstrip("\n")
        out.append(shown)
    return out, masked


def visible(text: Any) -> str:
    """Control and direction characters spelled out: raw ones could hide or rewrite what a reader sees.
    The two joiners that ordinary scripts and emoji need stay."""
    return "".join(c if c in "\n\t\u200c\u200d" or unicodedata.category(c) not in ("Cc", "Cf") else
                   f"\\x{ord(c):02x}" if ord(c) < 256 else f"\\u{ord(c):04x}" for c in str(text))


def contains_secret(text: str) -> bool:
    return redact(text) != text


def redact_obj(obj: Any) -> Any:
    """Recursively redact strings; mask values whose key name looks secret."""
    if isinstance(obj, dict):
        res = {}
        for k, v in obj.items():
            if isinstance(k, str) and SECRET_KEY_NAMES.search(k) and isinstance(v, str) and not k.endswith("_ref"):
                res[k] = MASK if v else v
            else:
                res[k] = redact_obj(v)
        return res
    if isinstance(obj, list):
        return [redact_obj(v) for v in obj]
    if isinstance(obj, str):
        return redact(obj)
    return obj
