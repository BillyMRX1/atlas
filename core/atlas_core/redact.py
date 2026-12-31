"""Redaction applied before anything is logged, displayed or returned."""
from __future__ import annotations

import json
import re
import unicodedata
from typing import Any

_KEYWORDS = r"(?:api[_-]?key|apikey|token|secret|password|passwd|pwd|authorization|auth[_-]?token|access[_-]?key|private[_-]?key|client[_-]?secret|aws_secret_access_key|session[_-]?key|credential)"
# Two groups: what is a credential by its shape alone, and what is one because of the word or place in front of it.
# Every repetition that is followed by something else has an upper bound. Without one, long text without spaces took
# quadratic time (200 kB of dotted names: many minutes) and the job that printed it never finished.
_SHAPES = [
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
]
_PATTERNS = [
    *_SHAPES,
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


_USER_FOLDER = re.compile(r"((?:[/\\]|\\\\)Users(?:[/\\]|\\\\)|/home/)[^/\\\s\"':;,]+")
_EMAIL = re.compile(r"[\w.+-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63}){1,5}")


def impersonal(obj: Any, folders: dict[str, str], words: list[str]) -> Any:
    """For a report that its owner may send to somebody: secrets masked, and no name of the person, computer or folders.
    `folders` maps a real folder to what stands for it, the longest first; `words` are the user and computer names."""
    if isinstance(obj, dict):
        return {k: impersonal(v, folders, words) for k, v in obj.items()}
    if isinstance(obj, list):
        return [impersonal(v, folders, words) for v in obj]
    if not isinstance(obj, str):
        return obj
    for real in sorted(folders, key=len, reverse=True):
        for form in {real, real.replace("\\", "\\\\"), real.replace("\\", "/")}:
            obj = re.sub(re.escape(form) + r"(?![\w-])", lambda _: folders[real], obj, flags=re.IGNORECASE)
    obj = _EMAIL.sub("<email>", _USER_FOLDER.sub(lambda m: m[1] + "<user>", obj))
    for w in words:
        if len(w) > 2:
            obj = re.sub(rf"(?<![\w]){re.escape(w)}(?![\w])", "<private>", obj, flags=re.IGNORECASE)
    return redact(obj)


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


_BEARER = re.compile(r"Bearer\s+[A-Za-z0-9._-]{12,}")      # `redact` also masks lower case and `basic`, which ordinary prose contains


def holds_credential(text: str) -> bool:
    """Something in the text is a credential by its shape, whatever stands around it. For records that refuse a value
    rather than mask it, where `contains_secret` would also refuse a sentence about a password."""
    return any(p.search(text) for p in (*_SHAPES, _BEARER))


def redact_values(text: str, values: list[str]) -> str:
    """`redact`, and these known secret values wherever they stand."""
    for v in values:
        if v and len(v) >= 4:
            text = text.replace(v, MASK)
    return redact(text)


def redact_like_text(obj: Any) -> Any:
    """Structured data masked exactly as `redact` masks the same data written as JSON text.

    An MCP answer carries both forms. `redact_obj` is stricter: it masks by the key's name alone, whatever the value.
    With it, the one form showed a planner its lease and the other hid it. Logs use `redact_obj`, answers this."""
    if isinstance(obj, str):
        return redact(obj)
    if isinstance(obj, dict):
        return {k: _value_after_key(k, v) if isinstance(v, str) else redact_like_text(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact_like_text(v) for v in obj]
    return obj


def _value_after_key(key: Any, value: str) -> str:
    if (masked := redact(value)) != value:
        return masked
    pair = f'"{key}": "{value}"'
    return MASK if isinstance(key, str) and redact(pair) != pair else value


def redact_log(log: str, values: list[str]) -> str:
    """Mask event by event, so that every stored event stays readable. Masking the raw text could swallow the
    backslash of an escaped quote and make the event that held the answer unreadable."""
    out, plain = [], []
    for line in log.split("\n"):
        try:
            event = json.loads(line) if line.startswith("{") else None
        except ValueError:
            event = None
        if not isinstance(event, dict):
            plain.append(line)               # plain text stays together: a private key spans several lines
            continue
        if plain:
            out.append(redact_values("\n".join(plain), values))
            plain = []
        safe = json.dumps(redact_obj(event), ensure_ascii=False, separators=(",", ":"))
        strict = redact_values(safe, values)
        try:
            json.loads(strict)
        except ValueError:                   # keep it readable; its texts are masked already, the key value is added
            strict = safe
            for v in values:
                strict = strict.replace(v, MASK) if v and len(v) >= 4 else strict
        out.append(strict)
    if plain:
        out.append(redact_values("\n".join(plain), values))
    return "\n".join(out)
