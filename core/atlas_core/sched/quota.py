"""Quota readings from the OpenUsage helper: parsing, running the helper, and pool evaluation."""
from __future__ import annotations

import fnmatch
import json
import math
import os
import selectors
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timezone

HELPER = "/Applications/OpenUsage.app/Contents/Helpers/openusage"
_SCHEMA = "openusage.limits.v2"
_MAX_OUTPUT = 1_000_000

DEFAULT_POOLS = {
    "claude": [{"models": ["*sonnet*"], "pools": ["session", "weekly", "sonnet"]},
               {"models": ["*fable*"], "pools": ["session", "weekly", "fable"]},
               {"models": ["*"], "pools": ["session", "weekly"]}],
    "codex": [{"models": ["*spark*"], "pools": ["spark", "sparkWeekly"]},
              {"models": ["*"], "pools": ["session", "weekly"]}],
    "antigravity": [{"models": ["gemini*"], "pools": ["geminiSession", "geminiWeekly"]},
                    {"models": ["*"], "pools": ["nonGeminiSession", "nonGeminiWeekly"]}],
}


class QuotaError(ValueError):
    """Raised when OpenUsage helper output cannot be parsed."""


@dataclass(frozen=True)
class Reading:
    """One pool's remaining quota for one account at one moment."""

    provider: str
    account_ref: str
    pool: str
    remaining: float | None
    resets_at: int | None
    fetched_at: int | None
    expires_at: int | None
    status: str


def _ts(value: object, field: str) -> int | None:
    """Parse an ISO timestamp into unix seconds; None stays None, anything else raises."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise QuotaError(f"'{field}' must be a string timestamp")
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise QuotaError(f"'{field}' is not a valid timestamp") from None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return int(stamp.timestamp())


def _remaining(res: dict) -> float | None:
    """The remaining value as a float when it is a real number in 0..100, else None."""
    value = res.get("remaining")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if math.isnan(number) or not 0.0 <= number <= 100.0:
        return None
    return number


def parse(raw: str, now: int) -> list[Reading]:
    """Turn OpenUsage helper JSON into readings; non-consumption resources are ignored."""
    if not isinstance(raw, str):
        raise QuotaError("helper output must be text")
    try:
        doc = json.loads(raw)
    except ValueError:
        raise QuotaError("helper output is not valid JSON") from None
    if not isinstance(doc, dict) or doc.get("schema") != _SCHEMA:
        raise QuotaError(f"unexpected schema, expected '{_SCHEMA}'")
    providers = doc.get("providers")
    if not isinstance(providers, dict):
        raise QuotaError("missing 'providers' object")
    out: list[Reading] = []
    for ref, account in providers.items():
        if not isinstance(ref, str) or "@" not in ref or not isinstance(account, dict):
            raise QuotaError("provider entry has a wrong shape")
        resources = account.get("resources")
        if not isinstance(resources, dict):
            raise QuotaError("provider entry is missing 'resources'")
        stale_flag = account.get("stale") is True
        fetched_at = _ts(account.get("fetchedAt"), "fetchedAt")
        expires_at = _ts(account.get("expiresAt"), "expiresAt")
        provider = ref.split("@", 1)[0]
        for pool, res in resources.items():
            if not isinstance(res, dict) or res.get("kind") != "consumption":
                continue
            resets_at = _ts(res.get("resetsAt"), "resetsAt")
            remaining = _remaining(res)
            stale = (stale_flag or expires_at is None or expires_at <= now
                     or (resets_at is not None and resets_at <= now))
            if stale:
                status = "stale"
            elif remaining is None or res.get("unit") != "percent" or res.get("limit") != 100:
                status, remaining = "unknown", None
            else:
                status = "fresh"
            out.append(Reading(provider, ref, str(pool), remaining, resets_at,
                               fetched_at, expires_at, status))
    return out


class OpenUsage:
    """Reads quota by running the OpenUsage helper in a minimal environment."""

    def __init__(self, helper: str = HELPER, timeout: float = 10.0) -> None:
        self._helper = helper
        self._timeout = timeout

    def _drain(self, stream) -> tuple[bytes | None, str | None]:
        """Read the helper's stdout up to the output limit within the timeout, or name the problem."""
        deadline = time.monotonic() + self._timeout
        chunks: list[bytes] = []
        total = 0
        try:
            with selectors.DefaultSelector() as sel:
                sel.register(stream, selectors.EVENT_READ)
                while total <= _MAX_OUTPUT:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        return None, "helper timed out"
                    if not sel.select(left):
                        continue
                    chunk = os.read(stream.fileno(), _MAX_OUTPUT + 1 - total)
                    if not chunk:
                        return b"".join(chunks), None
                    chunks.append(chunk)
                    total += len(chunk)
                return None, "helper output is too large"
        except OSError:
            return None, "helper could not be read"

    def read(self, now: int) -> tuple[list[Reading], str | None]:
        """Run the helper without a shell and parse its output; ([], reason) when anything fails."""
        env = {"HOME": os.environ.get("HOME", ""), "PATH": "/usr/bin:/bin"}
        try:
            proc = subprocess.Popen([self._helper], stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env)
        except OSError:
            return [], "helper is not available"
        problem: str | None = None
        data: bytes | None = None
        try:
            data, problem = self._drain(proc.stdout)
            if problem is None:
                try:
                    proc.wait(timeout=self._timeout)
                except subprocess.TimeoutExpired:
                    problem = "helper timed out"
                if problem is None and proc.returncode != 0:
                    problem = f"helper exited with code {proc.returncode}"
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            proc.stdout.close()
        if problem is not None:
            return [], problem
        try:
            return parse(data.decode("utf-8"), now), None
        except (QuotaError, UnicodeDecodeError):
            return [], "helper output could not be parsed"


class Fixture:
    """Stands in for OpenUsage with fixed readings for tests."""

    def __init__(self, readings: list[Reading], problem: str | None = None) -> None:
        self._readings = readings
        self._problem = problem

    def read(self, now: int) -> tuple[list[Reading], str | None]:
        """Return the fixed readings, or the fixed problem when there is one."""
        return list(self._readings), self._problem


def pools_for(mapping: dict, provider: str, model: str) -> tuple[str, ...] | None:
    """The pools of the first model pattern that matches, lower-cased; None when nothing matches."""
    low = model.lower()
    for rule in mapping.get(provider) or []:
        for pattern in rule.get("models") or []:
            if fnmatch.fnmatchcase(low, pattern.lower()):
                return tuple(rule.get("pools") or ())
    return None


def evaluate(readings: list[Reading], *, provider: str, model: str, min_remaining: dict[str, float],
             accounts: dict[str, str] = {}, mapping: dict = DEFAULT_POOLS) -> dict:
    """Decide ok, low or unknown for one model from the readings and the pool rules."""
    def unknown(detail: str) -> dict:
        return {"state": "unknown", "detail": detail, "resets_at": None}

    refs = {r.account_ref for r in readings if r.provider == provider}
    account = accounts.get(provider)
    if account is None:
        if not refs:
            return unknown("no quota account")
        if len(refs) > 1:
            return unknown("several quota accounts")
        account = next(iter(refs))
    by_pool = {r.pool: r for r in readings if r.account_ref == account and r.provider == provider}
    mapped = pools_for(mapping, provider, model)
    if mapped is None:
        return unknown(f"no pools mapped for model '{model}'")
    thresholds = dict(min_remaining)
    checks = list(mapped) + [p for p in thresholds if p not in mapped]
    lows: list[tuple[str, float, float | None, int | None]] = []
    unknowns: list[str] = []
    for pool in checks:
        reading = by_pool.get(pool)
        if reading is None:
            if pool in thresholds or pool in mapped[:2]:
                unknowns.append(f"{pool} has no reading")
            continue
        if reading.status != "fresh":
            unknowns.append(f"{pool} quota is {reading.status}")
            continue
        rem = reading.remaining
        if rem is None:
            unknowns.append(f"{pool} has no amount")
            continue
        if pool in thresholds:
            if rem < thresholds[pool]:
                lows.append((pool, rem, thresholds[pool], reading.resets_at))
        elif rem <= 0:
            lows.append((pool, rem, None, reading.resets_at))
    if lows:
        resets = [item[3] for item in lows]
        detail = "; ".join(f"{pool} {rem:g}% left" + (f", {thr:g}% needed" if thr is not None else "")
                           for pool, rem, thr, _ in lows)
        return {"state": "low", "detail": detail,
                "resets_at": max(resets) if all(r is not None for r in resets) else None}
    if unknowns:
        return unknown("; ".join(unknowns))
    return {"state": "ok", "detail": "all pools at or above their thresholds", "resets_at": None}
