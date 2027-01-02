"""Tests for Atlas release discovery, version normalization and channel selection."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from atlas_core import upgrade_versions as uv


def _rel(
    tag: str,
    *,
    prerelease: bool = False,
    draft: bool = False,
    published_at: str | None = "2027-01-02T00:00:00Z",
    body: str = "Release notes.",
    assets: list[dict] | None = None,
    target_commitish: str = "16753901a945aeb7289551f8d8a8be4411a27bcb",
    tarball_url: str | None = None,
) -> dict:
    return {
        "tag_name": tag,
        "name": f"Atlas {tag}",
        "draft": draft,
        "prerelease": prerelease,
        "published_at": published_at,
        "body": body,
        "target_commitish": target_commitish,
        "html_url": f"https://github.com/BillyMRX1/atlas/releases/tag/{tag}",
        "tarball_url": tarball_url or f"https://api.github.com/repos/BillyMRX1/atlas/tarball/{tag}",
        "assets": assets if assets is not None else [
            {
                "name": "SHA256SUMS",
                "browser_download_url": f"https://github.com/BillyMRX1/atlas/releases/download/{tag}/SHA256SUMS",
                "size": 120,
            }
        ],
    }


def _fake_fetcher(pages: list[tuple[int, dict[str, str], bytes]]):
    calls: list[tuple[str, dict[str, str]]] = []
    idx = {"i": 0}

    def fetch(url: str, headers: dict[str, str], timeout: int):
        calls.append((url, headers))
        item = pages[idx["i"]]
        idx["i"] += 1
        return item

    return fetch, calls


def test_version_normalization_tag_and_pep440_equal():
    assert uv.parse_version("v0.5.0-alpha.3") == uv.parse_version("0.5.0a3")
    assert uv.normalize_version("v0.5.0-alpha.3") == "0.5.0a3"
    assert uv.parse_version("v0.5.0-alpha.3").canonical_tag == "v0.5.0-alpha.3"
    assert uv.parse_version("v0.5.0-beta.2") == uv.parse_version("0.5.0b2")
    assert uv.parse_version("v0.5.0-rc.1") == uv.parse_version("0.5.0rc1")
    assert uv.parse_version("v0.5.0") == uv.parse_version("0.5.0")


def test_version_ordering_alpha9_vs_alpha10_and_prerelease_vs_stable():
    order = [
        "0.5.0a1.dev0",
        "v0.5.0-alpha.1",
        "v0.5.0-alpha.2",
        "0.5.0a4.dev0",
        "v0.5.0-alpha.9",
        "v0.5.0-alpha.10",
        "v0.5.0-beta.1",
        "v0.5.0-rc.1",
        "v0.5.0",
        "v0.5.1-alpha.1",
        "v0.6.0",
        "v1.0.0",
    ]
    parsed = [uv.parse_version(v) for v in order]
    assert parsed == sorted(parsed)
    assert uv.parse_version("v0.5.0-alpha.9") < uv.parse_version("v0.5.0-alpha.10")
    assert uv.parse_version("0.5.0a10") < uv.parse_version("0.5.0")


@pytest.mark.parametrize("bad", ["", "main", "latest", "foo-bar", "v0.5.0-alpha.3a3", "0.5"])
def test_invalid_versions_rejected(bad):
    with pytest.raises(uv.DiscoveryError) as exc:
        uv.parse_version(bad)
    assert exc.value.code == "invalid_version"


def test_discovery_filters_drafts_dev_and_arbitrary_tags():
    payload = [
        _rel("v0.5.0-alpha.3", prerelease=True),
        _rel("v0.5.0-alpha.4", prerelease=True, draft=True),
        _rel("v0.5.0-alpha.4.dev0", prerelease=True),
        _rel("notes-2027-01-02", prerelease=False),
        _rel("v0.5.0-alpha.2", prerelease=True, published_at=None),
    ]
    fetch, calls = _fake_fetcher([(200, {}, json.dumps(payload).encode("utf-8"))])
    res = uv.discover_releases(fetcher=fetch)
    assert [r["tag_name"] for r in res["releases"]] == ["v0.5.0-alpha.3"]
    assert res["pages_fetched"] == 1
    assert "authorization" not in {k.lower() for k in calls[0][1]}


def test_discovery_never_sends_github_tokens_from_env(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_" + "a" * 36)
    monkeypatch.setenv("GH_TOKEN", "ghp_" + "b" * 36)
    fetch, calls = _fake_fetcher([(200, {}, b"[]")])
    uv.discover_releases(fetcher=fetch)
    headers_lower = {k.lower() for k in calls[0][1]}
    assert "authorization" not in headers_lower
    assert "x-github-token" not in headers_lower


def test_discovery_pagination_follows_trusted_next_link_and_blocks_foreign_link():
    p1 = [_rel("v0.5.0-alpha.3", prerelease=True)]
    p2 = [_rel("v0.5.0-alpha.2", prerelease=True)]
    link_next = '<https://api.github.com/repos/BillyMRX1/atlas/releases?per_page=100&page=2>; rel="next"'
    fetch, _ = _fake_fetcher([
        (200, {"link": link_next}, json.dumps(p1).encode("utf-8")),
        (200, {}, json.dumps(p2).encode("utf-8")),
    ])
    res = uv.discover_releases(fetcher=fetch)
    assert res["pages_fetched"] == 2
    assert [r["version"] for r in res["releases"]] == ["0.5.0a3", "0.5.0a2"]

    evil_link = '<https://evil.example/repos/BillyMRX1/atlas/releases?page=2>; rel="next"'
    fetch_evil, _ = _fake_fetcher([(200, {"link": evil_link}, json.dumps(p1).encode("utf-8"))])
    with pytest.raises(uv.DiscoveryError) as exc:
        uv.discover_releases(fetcher=fetch_evil)
    assert exc.value.code == "untrusted_origin"


def test_discovery_handles_rate_limit_offline_malformed_and_stale_cache(tmp_path: Path):
    cache = tmp_path / "release-cache.json"
    p = [_rel("v0.5.0-alpha.3", prerelease=True)]
    fetch_ok, _ = _fake_fetcher([(200, {}, json.dumps(p).encode("utf-8"))])
    uv.discover_releases(fetcher=fetch_ok, cache_path=cache, now_fn=lambda: 1000.0)

    fetch_rl, _ = _fake_fetcher([(429, {"x-ratelimit-remaining": "0", "retry-after": "60"}, b"{}")])
    with pytest.raises(uv.DiscoveryError) as exc:
        uv.discover_releases(fetcher=fetch_rl, cache_path=cache)
    assert exc.value.code == "rate_limited"

    # With stale cache fallback enabled
    fetch_rl2, _ = _fake_fetcher([(429, {"x-ratelimit-remaining": "0", "retry-after": "60"}, b"{}")])
    cached = uv.discover_releases(
        fetcher=fetch_rl2, cache_path=cache, cache_ttl_s=60, use_cache_on_error=True, now_fn=lambda: 2000.0
    )
    assert cached["cached"] is True
    assert cached["stale"] is True
    assert cached["releases"][0]["version"] == "0.5.0a3"

    # Offline error
    def offline(url, headers, timeout):
        raise uv.DiscoveryError("network down", code="network_unavailable")

    with pytest.raises(uv.DiscoveryError) as exc:
        uv.discover_releases(fetcher=offline)
    assert exc.value.code == "network_unavailable"

    # Malformed JSON & non-list payload
    for bad_body in (b"{not json", b'{"message": "oops"}'):
        fetch_bad, _ = _fake_fetcher([(200, {}, bad_body)])
        with pytest.raises(uv.DiscoveryError) as exc:
            uv.discover_releases(fetcher=fetch_bad)
        assert exc.value.code == "malformed_metadata"


def test_discovery_rejects_untrusted_repo_and_asset_origin():
    with pytest.raises(uv.DiscoveryError) as exc:
        uv.discover_releases(repo="attacker/atlas")
    assert exc.value.code == "untrusted_origin"

    bad_asset = _rel("v0.5.0-alpha.3", prerelease=True, assets=[
        {"name": "atlas_core-0.5.0a3.tar.gz", "browser_download_url": "https://evil.example/a.tar.gz"}
    ])
    fetch, _ = _fake_fetcher([(200, {}, json.dumps([bad_asset]).encode("utf-8"))])
    with pytest.raises(uv.DiscoveryError) as exc:
        uv.discover_releases(fetcher=fetch)
    assert exc.value.code == "untrusted_origin"


def test_channel_selection_stable_vs_preview_and_policies():
    fetch_pre, _ = _fake_fetcher([(200, {}, json.dumps([
        _rel("v0.5.0-alpha.3", prerelease=True),
        _rel("v0.5.0-alpha.2", prerelease=True),
    ]).encode("utf-8"))])
    pre_rels = uv.discover_releases(fetcher=fetch_pre)["releases"]

    # Stable channel when no stable release exists
    s_none = uv.select_release(pre_rels, "0.5.0a1", channel="stable")
    assert s_none["status"] == "no_eligible_release"
    assert s_none["selected"] is None

    # Preview channel picks alpha.3
    p_hit = uv.select_release(pre_rels, "0.5.0a1", channel="preview")
    assert p_hit["status"] == "update_available"
    assert p_hit["selected"]["version"] == "0.5.0a3"

    # Up to date (normalized tag == PEP 440)
    assert uv.select_release(pre_rels, "0.5.0a3", channel="preview")["status"] == "up_to_date"
    assert uv.select_release(pre_rels, "0.5.0a3", channel="preview", target_version="v0.5.0-alpha.3")["status"] == "up_to_date"

    # Downgrade refused
    assert uv.select_release(pre_rels, "0.5.0a3", channel="preview", target_version="0.5.0a2")["status"] == "downgrade_refused"

    # Unpublished version not found
    assert uv.select_release(pre_rels, "0.5.0a1", channel="preview", target_version="0.5.0a99")["status"] == "not_found"

    # Failed release suppressed unless retry_failed
    suppressed = uv.select_release(pre_rels, "0.5.0a1", channel="preview", failed_versions={"0.5.0a3"})
    assert suppressed["status"] == "blocked_failed_release"
    retried = uv.select_release(pre_rels, "0.5.0a1", channel="preview", failed_versions={"0.5.0a3"}, retry_failed=True)
    assert retried["status"] == "update_available"

    # Stable release + major upgrade gating + breaking migration gating
    fetch_mix, _ = _fake_fetcher([(200, {}, json.dumps([
        _rel("v1.0.0", prerelease=False, body="Major release"),
        _rel("v0.5.0", prerelease=False, body="Contains breaking change in config"),
    ]).encode("utf-8"))])
    mix_rels = uv.discover_releases(fetcher=fetch_mix)["releases"]
    assert uv.select_release(mix_rels, "0.5.0a3", channel="stable")["status"] == "blocked_major"
    assert uv.select_release(mix_rels, "0.5.0a3", channel="stable", allow_major=True)["status"] == "update_available"
    stable_only = [r for r in mix_rels if r["version"] == "0.5.0"]
    assert uv.select_release(stable_only, "0.5.0a3", channel="stable", unattended=True)["status"] == "blocked_breaking_migration"


def test_resolve_tag_commit_dereferences_annotated_tag_and_rejects_bad_origin():
    tag_sha = "9abf39d1986453fbaa60e684ce8dce3efc107478"
    commit_sha = "16753901a945aeb7289551f8d8a8be4411a27bcb"

    def annotated_fetch(url: str, headers: dict[str, str], timeout: int):
        if url.endswith("/git/ref/tags/v0.5.0-alpha.3"):
            return 200, {}, json.dumps({"object": {"type": "tag", "sha": tag_sha}}).encode()
        if url.endswith(f"/git/tags/{tag_sha}"):
            return 200, {}, json.dumps({"object": {"type": "commit", "sha": commit_sha}}).encode()
        raise AssertionError(f"unexpected url: {url}")

    assert uv.resolve_tag_commit("v0.5.0-alpha.3", fetcher=annotated_fetch) == commit_sha

    with pytest.raises(uv.DiscoveryError) as exc:
        uv.resolve_tag_commit("v0.5.0-alpha.3", repo="attacker/atlas", fetcher=annotated_fetch)
    assert exc.value.code == "untrusted_origin"

    def bad_redirect():
        handler = uv._TrustedApiRedirectHandler(uv._api_validator)
        with pytest.raises(uv.DiscoveryError) as exc:
            handler.redirect_request(None, None, 302, "Found", {}, "https://evil.example/api")
        assert exc.value.code == "untrusted_origin"

    bad_redirect()


def test_default_fetcher_refuses_untrusted_api_url():
    with pytest.raises(uv.DiscoveryError) as exc:
        uv.default_fetcher("https://evil.example/repos/BillyMRX1/atlas/releases", {}, 5)
    assert exc.value.code == "untrusted_origin"
