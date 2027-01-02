"""Release discovery, version normalization and selection for Atlas upgrades.

Uses the official public GitHub Releases API without requiring an account or API
token, and NEVER reads GITHUB_TOKEN, GH_TOKEN or coding-harness credentials.
Standard library only.
"""
from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from . import __version__
from .fsutil import read_json, write_json

TRUSTED_REPO = "BillyMRX1/atlas"
ALLOWED_API_HOSTS = frozenset({"api.github.com"})
ALLOWED_DOWNLOAD_HOSTS = frozenset({
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "codeload.github.com",
})
CHANNELS = ("stable", "preview")
API_VERSION = "2022-11-28"
DEFAULT_TIMEOUT = 15
DEFAULT_MAX_PAGES = 10
DEFAULT_CACHE_TTL_S = 300

_STAGE_TO_RANK = {"alpha": 0, "a": 0, "beta": 1, "b": 1, "rc": 2, "final": 3}
_RANK_TO_PEP440 = {0: "a", 1: "b", 2: "rc", 3: ""}
_RANK_TO_TAG = {0: "alpha", 1: "beta", 2: "rc", 3: ""}
_RANK_TO_KIND = {0: "alpha", 1: "beta", 2: "rc", 3: "stable"}

# Matches:
#   v0.5.0-alpha.3, 0.5.0-beta.1, v1.2.3-rc.2, v1.2.3
#   0.5.0a3, 0.5.0b2, 0.5.0rc1, 0.5.0a4.dev0, 0.5.0.dev3
_TAG_RE = re.compile(
    r"^v?(?P<major>0|[1-9]\d*)\.(?P<minor>0|[1-9]\d*)\.(?P<patch>0|[1-9]\d*)"
    r"(?:-(?P<tstage>alpha|beta|rc)\.(?P<tnum>0|[1-9]\d*))?"
    r"(?:(?P<pstage>a|b|rc)(?P<pnum>0|[1-9]\d*))?"
    r"(?:\.dev(?P<dev>0|[1-9]\d*))?$"
)

_LINK_NEXT_RE = re.compile(r'<([^>]+)>\s*;\s*rel="next"')
_BREAKING_MARKER_RE = re.compile(
    r"\b(?:breaking[- ]change|incompatible migration|home_schema\s*(?:->|to)\s*\d+)\b",
    re.IGNORECASE,
)


class DiscoveryError(ValueError):
    """A release discovery or version parsing error with a structured ``code``."""

    def __init__(self, message: str, code: str = "discovery_error", details: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.details = details or {}


@dataclass(frozen=True, order=True)
class ParsedVersion:
    """Normalized Atlas version supporting exact numeric ordering across GitHub tags and PEP 440."""

    major: int
    minor: int
    patch: int
    stage_rank: int   # 0=alpha, 1=beta, 2=rc, 3=final
    stage_num: int    # 0 for final
    dev_rank: int     # 0=dev, 1=non-dev (so 0.5.0a4.dev0 < 0.5.0a4)
    dev_num: int      # dev build number or 0

    @property
    def is_prerelease(self) -> bool:
        return self.stage_rank < 3 or self.dev_rank == 0

    @property
    def is_dev(self) -> bool:
        return self.dev_rank == 0

    @property
    def kind(self) -> str:
        if self.is_dev:
            return "dev"
        return _RANK_TO_KIND[self.stage_rank]

    @property
    def canonical_python(self) -> str:
        base = f"{self.major}.{self.minor}.{self.patch}"
        if self.stage_rank < 3:
            base += f"{_RANK_TO_PEP440[self.stage_rank]}{self.stage_num}"
        if self.dev_rank == 0:
            base += f".dev{self.dev_num}"
        return base

    @property
    def canonical_tag(self) -> str:
        base = f"v{self.major}.{self.minor}.{self.patch}"
        if self.stage_rank < 3:
            base += f"-{_RANK_TO_TAG[self.stage_rank]}.{self.stage_num}"
        if self.dev_rank == 0:
            base += f".dev{self.dev_num}"
        return base

    def is_major_upgrade_from(self, current: "ParsedVersion") -> bool:
        return self.major > current.major


def parse_version(raw: str) -> ParsedVersion:
    """Parse a GitHub release tag (e.g. ``v0.5.0-alpha.3``) or Python version (``0.5.0a3``)."""
    if not isinstance(raw, str):
        raise DiscoveryError(f"version must be a string, got {type(raw).__name__}", code="invalid_version")
    s = raw.strip()
    m = _TAG_RE.fullmatch(s)
    if not m:
        raise DiscoveryError(f"unrecognized Atlas version format: {raw!r}", code="invalid_version")
    if m.group("tstage") and m.group("pstage"):
        raise DiscoveryError(f"mixed tag and Python prerelease syntax: {raw!r}", code="invalid_version")
    major, minor, patch = int(m.group("major")), int(m.group("minor")), int(m.group("patch"))
    if m.group("tstage"):
        stage_rank = _STAGE_TO_RANK[m.group("tstage")]
        stage_num = int(m.group("tnum"))
    elif m.group("pstage"):
        stage_rank = _STAGE_TO_RANK[m.group("pstage")]
        stage_num = int(m.group("pnum"))
    else:
        stage_rank, stage_num = 3, 0
    if m.group("dev") is not None:
        dev_rank, dev_num = 0, int(m.group("dev"))
    else:
        dev_rank, dev_num = 1, 0
    return ParsedVersion(major, minor, patch, stage_rank, stage_num, dev_rank, dev_num)


def normalize_version(raw: str) -> str:
    """Return canonical Python version string (e.g. ``v0.5.0-alpha.3`` -> ``0.5.0a3``)."""
    return parse_version(raw).canonical_python


def _validate_repo(repo: str) -> str:
    if not isinstance(repo, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        raise DiscoveryError(f"invalid repository identifier: {repo!r}", code="invalid_origin")
    return repo


def is_trusted_api_url(url: str, repo: str = TRUSTED_REPO) -> bool:
    """Return True only if *url* is HTTPS on api.github.com pointing at *repo*'s releases endpoint."""
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return False
    expected_prefix = f"/repos/{repo}/releases"
    return (
        parsed.scheme == "https"
        and (parsed.hostname or "").lower() in ALLOWED_API_HOSTS
        and parsed.port in (None, 443)
        and not parsed.username
        and not parsed.password
        and parsed.path.startswith(expected_prefix)
    )


def is_trusted_git_api_url(url: str, repo: str = TRUSTED_REPO) -> bool:
    """Return True only if *url* is HTTPS on api.github.com pointing at *repo*'s git refs/tags endpoint."""
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return False
    expected_prefix = f"/repos/{repo}/git/"
    return (
        parsed.scheme == "https"
        and (parsed.hostname or "").lower() in ALLOWED_API_HOSTS
        and parsed.port in (None, 443)
        and not parsed.username
        and not parsed.password
        and (parsed.path.startswith(f"{expected_prefix}ref/tags/") or parsed.path.startswith(f"{expected_prefix}tags/"))
    )


def is_trusted_download_url(url: str) -> bool:
    """Return True only if *url* is HTTPS on an official GitHub download host."""
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return False
    return (
        parsed.scheme == "https"
        and (parsed.hostname or "").lower() in ALLOWED_DOWNLOAD_HOSTS
        and parsed.port in (None, 443)
        and not parsed.username
        and not parsed.password
    )


class _TrustedApiRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Validate every HTTP redirect hop stays on the trusted GitHub API endpoint."""

    def __init__(self, validator: Callable[[str], bool]):
        self._validator = validator

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not self._validator(newurl):
            raise DiscoveryError(f"refused API redirect to untrusted location: {newurl}", code="untrusted_origin")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _api_validator(url: str, repo: str = TRUSTED_REPO) -> bool:
    return is_trusted_api_url(url, repo) or is_trusted_git_api_url(url, repo)


def default_fetcher(url: str, headers: dict[str, str], timeout: int) -> tuple[int, dict[str, str], bytes]:
    """Perform one unauthenticated HTTPS GET request (never reads env tokens or credentials)."""
    if not _api_validator(url):
        raise DiscoveryError(f"refused request to untrusted API URL: {url}", code="untrusted_origin")
    req = urllib.request.Request(url, headers=headers, method="GET")
    opener = urllib.request.build_opener(_TrustedApiRedirectHandler(_api_validator))
    try:
        with opener.open(req, timeout=timeout) as resp:
            final_url = resp.geturl()
            if not _api_validator(final_url):
                raise DiscoveryError(f"API response redirected to untrusted URL: {final_url}", code="untrusted_origin")
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, resp_headers, resp.read()
    except DiscoveryError:
        raise
    except urllib.error.HTTPError as exc:
        resp_headers = {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])}
        body = b""
        try:
            body = exc.read()
        except OSError:
            pass
        return exc.code, resp_headers, body
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise DiscoveryError(f"network error contacting release server: {exc}", code="network_unavailable") from exc


_SHA40_RE = re.compile(r"^[0-9a-fA-F]{40}$")


def resolve_tag_commit(
    tag_name: str,
    *,
    repo: str = TRUSTED_REPO,
    fetcher: Callable[[str, dict[str, str], int], tuple[int, dict[str, str], bytes]] | None = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> str:
    """Resolve a published Git tag name to its exact 40-char commit SHA via GitHub Git Refs API.

    Dereferences annotated tags to their underlying commit object instead of trusting
    ``target_commitish``.
    """
    repo = _validate_repo(repo)
    if repo != TRUSTED_REPO:
        raise DiscoveryError(f"untrusted release repository {repo!r}; expected {TRUSTED_REPO!r}", code="untrusted_origin")
    if not isinstance(tag_name, str) or not tag_name.strip():
        raise DiscoveryError("tag_name must be a non-empty string", code="invalid_tag")
    fetch = fetcher or default_fetcher
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": API_VERSION,
        "User-Agent": f"atlas/{__version__}",
    }
    quoted = urllib.parse.quote(tag_name, safe="")
    ref_url = f"https://api.github.com/repos/{repo}/git/ref/tags/{quoted}"
    if not is_trusted_git_api_url(ref_url, repo):
        raise DiscoveryError(f"untrusted tag ref URL: {ref_url}", code="untrusted_origin")
    status, _hdrs, body = fetch(ref_url, dict(headers), timeout)
    if status >= 400:
        raise DiscoveryError(f"could not resolve tag {tag_name!r} to commit (HTTP {status})", code="tag_resolution_failed")
    try:
        ref_data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise DiscoveryError(f"malformed JSON resolving tag {tag_name!r}: {exc}", code="malformed_metadata") from exc
    obj = ref_data.get("object") if isinstance(ref_data, dict) else None
    if not isinstance(obj, dict):
        raise DiscoveryError(f"malformed tag reference object for {tag_name!r}", code="malformed_metadata")
    obj_type = obj.get("type")
    obj_sha = obj.get("sha")
    if not isinstance(obj_sha, str) or not _SHA40_RE.fullmatch(obj_sha):
        raise DiscoveryError(f"invalid SHA returned for tag {tag_name!r}", code="invalid_identity")
    if obj_type == "commit":
        return obj_sha.lower()
    if obj_type == "tag":
        tag_url = f"https://api.github.com/repos/{repo}/git/tags/{obj_sha.lower()}"
        if not is_trusted_git_api_url(tag_url, repo):
            raise DiscoveryError(f"untrusted tag object URL: {tag_url}", code="untrusted_origin")
        t_status, _thdrs, t_body = fetch(tag_url, dict(headers), timeout)
        if t_status >= 400:
            raise DiscoveryError(f"could not dereference annotated tag {tag_name!r} (HTTP {t_status})", code="tag_resolution_failed")
        try:
            tag_data = json.loads(t_body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise DiscoveryError(f"malformed JSON dereferencing tag {tag_name!r}: {exc}", code="malformed_metadata") from exc
        target = tag_data.get("object") if isinstance(tag_data, dict) else None
        if not isinstance(target, dict) or target.get("type") != "commit":
            raise DiscoveryError(f"annotated tag {tag_name!r} does not point to a commit", code="invalid_identity")
        commit_sha = target.get("sha")
        if not isinstance(commit_sha, str) or not _SHA40_RE.fullmatch(commit_sha):
            raise DiscoveryError(f"invalid commit SHA for annotated tag {tag_name!r}", code="invalid_identity")
        return commit_sha.lower()
    raise DiscoveryError(f"unexpected Git object type {obj_type!r} for tag {tag_name!r}", code="invalid_identity")


def _parse_next_link(link_header: str | None) -> str | None:
    if not link_header:
        return None
    m = _LINK_NEXT_RE.search(link_header)
    return m.group(1) if m else None


def _normalize_release(raw: Any, repo: str) -> dict[str, Any] | None:
    """Validate and normalize one GitHub Release JSON object. Returns None for drafts/non-releases."""
    if not isinstance(raw, dict):
        raise DiscoveryError("malformed release entry (expected object)", code="malformed_metadata")
    if raw.get("draft") is True:
        return None
    tag = raw.get("tag_name")
    if not isinstance(tag, str) or not tag.strip():
        return None
    try:
        parsed = parse_version(tag)
    except DiscoveryError:
        return None
    if parsed.is_dev:
        return None
    published_at = raw.get("published_at")
    if not isinstance(published_at, str) or not published_at:
        return None
    gh_prerelease = bool(raw.get("prerelease", False))
    kind = parsed.kind
    # Treat a GitHub release flagged prerelease=true as prerelease even if tag lacked suffix
    effective_prerelease = parsed.is_prerelease or gh_prerelease
    if effective_prerelease and kind == "stable":
        kind = "rc"

    assets_raw = raw.get("assets")
    if assets_raw is None:
        assets_raw = []
    if not isinstance(assets_raw, list):
        raise DiscoveryError(f"malformed assets list for release {tag}", code="malformed_metadata")
    assets: dict[str, dict[str, Any]] = {}
    for item in assets_raw:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        url = item.get("browser_download_url")
        if not isinstance(name, str) or not name or not isinstance(url, str):
            continue
        if not is_trusted_download_url(url):
            raise DiscoveryError(f"untrusted asset download URL for {tag}: {name}", code="untrusted_origin")
        assets[name] = {
            "name": name,
            "url": url,
            "size": int(item["size"]) if isinstance(item.get("size"), int) else None,
            "content_type": str(item.get("content_type") or ""),
            "digest": str(item.get("digest") or "") if item.get("digest") else None,
        }

    tarball_url = raw.get("tarball_url")
    if tarball_url is not None and (not isinstance(tarball_url, str) or not is_trusted_download_url(tarball_url)):
        tarball_url = None
    body = raw.get("body") if isinstance(raw.get("body"), str) else ""
    html_url = raw.get("html_url") if isinstance(raw.get("html_url"), str) else f"https://github.com/{repo}/releases/tag/{tag}"
    target_commitish = raw.get("target_commitish") if isinstance(raw.get("target_commitish"), str) else None
    breaking = bool(_BREAKING_MARKER_RE.search(body))

    return {
        "repo": repo,
        "tag_name": tag,
        "version": parsed.canonical_python,
        "canonical_tag": parsed.canonical_tag,
        "kind": kind,
        "prerelease": effective_prerelease,
        "published_at": published_at,
        "target_commitish": target_commitish,
        "html_url": html_url,
        "tarball_url": tarball_url,
        "assets": assets,
        "has_sha256sums": "SHA256SUMS" in assets,
        "has_attestation_bundle": any(n.endswith((".sigstore.json", ".intoto.jsonl", ".bundle")) for n in assets),
        "breaking_migration": breaking,
        "name": str(raw.get("name") or tag),
    }


def _save_cache(cache_path: Path | None, data: dict[str, Any]) -> None:
    if cache_path is None:
        return
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        write_json(cache_path, data)
    except OSError:
        pass


def _load_cache(cache_path: Path | None) -> dict[str, Any] | None:
    if cache_path is None or not cache_path.is_file():
        return None
    data = read_json(cache_path)
    if not isinstance(data, dict) or not isinstance(data.get("releases"), list):
        return None
    return data


def discover_releases(
    repo: str = TRUSTED_REPO,
    *,
    fetcher: Callable[[str, dict[str, str], int], tuple[int, dict[str, str], bytes]] | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    cache_path: Path | None = None,
    cache_ttl_s: int = DEFAULT_CACHE_TTL_S,
    max_pages: int = DEFAULT_MAX_PAGES,
    use_cache_on_error: bool = False,
    now_fn: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Fetch and normalize published releases from the official GitHub Releases API."""
    repo = _validate_repo(repo)
    if repo != TRUSTED_REPO:
        raise DiscoveryError(f"untrusted release repository {repo!r}; expected {TRUSTED_REPO!r}", code="untrusted_origin")
    fetch = fetcher or default_fetcher
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": API_VERSION,
        "User-Agent": f"atlas/{__version__}",
    }
    url: str | None = f"https://api.github.com/repos/{repo}/releases?per_page=100"
    releases: list[dict[str, Any]] = []
    seen_tags: set[str] = set()
    pages_fetched = 0

    try:
        while url is not None:
            if pages_fetched >= max_pages:
                break
            if not is_trusted_api_url(url, repo):
                raise DiscoveryError(f"refused pagination link outside trusted endpoint: {url}", code="untrusted_origin")
            status, resp_headers, body = fetch(url, dict(headers), timeout)
            pages_fetched += 1
            if status in (403, 429):
                remaining = resp_headers.get("x-ratelimit-remaining")
                reset = resp_headers.get("x-ratelimit-reset")
                retry_after = resp_headers.get("retry-after")
                if status == 429 or remaining == "0" or retry_after:
                    raise DiscoveryError(
                        "GitHub API rate limit reached; try again later",
                        code="rate_limited",
                        details={"status": status, "reset": reset, "retry_after": retry_after},
                    )
                raise DiscoveryError(f"GitHub API refused request (HTTP {status})", code="http_error", details={"status": status})
            if status >= 400:
                raise DiscoveryError(f"GitHub API returned HTTP {status}", code="http_error", details={"status": status})
            try:
                payload = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise DiscoveryError(f"malformed JSON from GitHub Releases API: {exc}", code="malformed_metadata") from exc
            if not isinstance(payload, list):
                raise DiscoveryError("malformed GitHub Releases payload (expected JSON array)", code="malformed_metadata")
            for item in payload:
                norm = _normalize_release(item, repo)
                if norm is not None and norm["tag_name"] not in seen_tags:
                    seen_tags.add(norm["tag_name"])
                    releases.append(norm)
            url = _parse_next_link(resp_headers.get("link"))
    except DiscoveryError as exc:
        if use_cache_on_error:
            cached = _load_cache(cache_path)
            if cached is not None:
                checked_at = float(cached.get("checked_at") or 0)
                age_s = max(0.0, now_fn() - checked_at)
                return {
                    **cached,
                    "cached": True,
                    "stale": age_s > cache_ttl_s,
                    "cache_age_s": round(age_s, 1),
                    "warning": f"{exc} (using cached release list)",
                }
        raise

    releases.sort(key=lambda r: parse_version(r["version"]), reverse=True)
    result = {
        "repo": repo,
        "checked_at": now_fn(),
        "pages_fetched": pages_fetched,
        "cached": False,
        "stale": False,
        "releases": releases,
    }
    _save_cache(cache_path, result)
    return result


def select_release(
    releases: list[dict[str, Any]],
    current_version: str,
    *,
    channel: str = "stable",
    target_version: str | None = None,
    allow_major: bool = False,
    failed_versions: set[str] | frozenset[str] = frozenset(),
    retry_failed: bool = False,
    unattended: bool = False,
) -> dict[str, Any]:
    """Select an eligible release according to channel, version ordering, major/migration and retry rules."""
    if channel not in CHANNELS:
        raise DiscoveryError(f"unknown release channel {channel!r}; expected one of {CHANNELS}", code="invalid_channel")
    current = parse_version(current_version)
    normalized_failed = set()
    for fv in failed_versions:
        try:
            normalized_failed.add(normalize_version(fv))
        except DiscoveryError:
            continue

    def eligible_for_channel(rel: dict[str, Any]) -> bool:
        if channel == "stable":
            return not rel.get("prerelease", False) and rel.get("kind") == "stable"
        return rel.get("kind") in ("stable", "alpha", "beta", "rc")

    if target_version is not None:
        wanted = parse_version(target_version)
        if wanted < current:
            return {
                "status": "downgrade_refused",
                "selected": None,
                "current_version": current.canonical_python,
                "channel": channel,
                "reason": f"requested version {wanted.canonical_python} is older than installed {current.canonical_python}; use --rollback instead",
                "candidates_considered": 0,
            }
        if wanted == current:
            return {
                "status": "up_to_date",
                "selected": None,
                "current_version": current.canonical_python,
                "channel": channel,
                "reason": f"already running version {current.canonical_python}",
                "candidates_considered": 0,
            }
        match = next(
            (r for r in releases if parse_version(r["version"]) == wanted),
            None,
        )
        if match is None:
            return {
                "status": "not_found",
                "selected": None,
                "current_version": current.canonical_python,
                "channel": channel,
                "reason": f"no published release found matching {wanted.canonical_python} ({wanted.canonical_tag})",
                "candidates_considered": len(releases),
            }
        if unattended and match.get("prerelease") and channel == "stable":
            return {
                "status": "no_eligible_release",
                "selected": None,
                "current_version": current.canonical_python,
                "channel": channel,
                "reason": f"{match['tag_name']} is a prerelease and cannot be selected on the stable channel",
                "candidates_considered": 1,
            }
        candidates = [match]
    else:
        candidates = [r for r in releases if eligible_for_channel(r)]
        if not candidates:
            return {
                "status": "no_eligible_release",
                "selected": None,
                "current_version": current.canonical_python,
                "channel": channel,
                "reason": f"no published {channel} release is currently available"
                          + (" (only prereleases exist; use --channel preview to inspect them)" if channel == "stable" and releases else ""),
                "candidates_considered": 0,
            }
        candidates.sort(key=lambda r: parse_version(r["version"]), reverse=True)

    newest = candidates[0]
    newest_ver = parse_version(newest["version"])
    if newest_ver <= current:
        return {
            "status": "up_to_date",
            "selected": None,
            "current_version": current.canonical_python,
            "channel": channel,
            "reason": f"up to date ({current.canonical_python}; newest {channel} is {newest_ver.canonical_python})",
            "candidates_considered": len(candidates),
        }

    # Pick the newest candidate that passes policy checks, or report why the newest is blocked.
    if newest_ver.is_major_upgrade_from(current) and not allow_major:
        return {
            "status": "blocked_major",
            "selected": newest,
            "current_version": current.canonical_python,
            "channel": channel,
            "reason": f"major version upgrade ({current.canonical_python} -> {newest_ver.canonical_python}) requires explicit owner approval (--allow-major)",
            "candidates_considered": len(candidates),
        }

    if unattended and newest.get("breaking_migration"):
        return {
            "status": "blocked_breaking_migration",
            "selected": newest,
            "current_version": current.canonical_python,
            "channel": channel,
            "reason": f"{newest['tag_name']} notes a breaking change or incompatible migration and requires explicit approval",
            "candidates_considered": len(candidates),
        }

    if not retry_failed and newest_ver.canonical_python in normalized_failed:
        return {
            "status": "blocked_failed_release",
            "selected": newest,
            "current_version": current.canonical_python,
            "channel": channel,
            "reason": f"{newest['tag_name']} previously failed health checks and is suppressed (pass --retry-failed to retry explicitly)",
            "candidates_considered": len(candidates),
        }

    return {
        "status": "update_available",
        "selected": newest,
        "current_version": current.canonical_python,
        "channel": channel,
        "reason": f"update available: {current.canonical_python} -> {newest_ver.canonical_python} ({newest['tag_name']})",
        "candidates_considered": len(candidates),
    }
