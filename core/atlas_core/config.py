"""Load and schema-validate canonical configuration."""
from __future__ import annotations

import json
import os
import urllib.parse
from functools import lru_cache
from pathlib import Path
from typing import Any

import jsonschema

from . import platforms, workers
from .fsutil import read_json, read_yaml, sha256_file
from .paths import AtlasPaths, canonical, resolve_user_path

SCHEMA_FILES = {
    "agent-profile": "agent-profile.schema.json",
    "mcp-registry": "mcp-registry.schema.json",
    "tools-registry": "tools-registry.schema.json",
    "providers": "providers.schema.json",
    "policy": "policy.schema.json",
    "projects": "projects.schema.json",
    "harness-adapter": "harness-adapter.schema.json",
    "schedule": "schedule.schema.json",
    "commands": "commands.schema.json",
    "scheduler": "scheduler.schema.json",
}


class ConfigError(ValueError):
    pass


@lru_cache(maxsize=32)
def _schema(schema_dir: str, name: str) -> dict:
    return json.loads((Path(schema_dir) / SCHEMA_FILES[name]).read_text(encoding="utf-8"))


def schema_errors(paths: AtlasPaths, name: str, data: Any) -> list[str]:
    v = jsonschema.Draft202012Validator(_schema(str(paths.schemas), name))
    out = []
    for e in sorted(v.iter_errors(data), key=lambda e: list(e.absolute_path)):
        loc = "/".join(str(p) for p in e.absolute_path) or "(root)"
        out.append(f"{loc}: {e.message}")
    return out


def load_validated(paths: AtlasPaths, name: str, file: Path, default: Any) -> Any:
    data = read_yaml(file, default)
    errs = schema_errors(paths, name, data)
    if errs:
        raise ConfigError(f"{file}: " + "; ".join(errs[:5]))
    return data


_LOWER_IS_STRICTER = ("max_timeout_seconds", "max_delegation_depth", "max_concurrency", "approval_expiry_minutes")


def policy_loosenings(base: dict, own: dict) -> list[str]:
    """Settings in a home's policy that permit more than the shipped limits."""
    out = [k for k in _LOWER_IS_STRICTER if own.get(k) is not None and own[k] > base[k]]
    if own.get("allow_unsandboxed_cloud_runs") and not base["allow_unsandboxed_cloud_runs"]:
        out.append("allow_unsandboxed_cloud_runs")
    cm, bm = own.get("code_mode") or {}, base["code_mode"]
    out += [f"code_mode.{k}" for k, v in cm.items() if (v and not bm[k] if isinstance(v, bool) else v > bm.get(k, 0))]
    for group, key in (("results", "retention_hours"), ("results", "compact_bytes"), ("logs", "retention_days"), ("delivery", "max_bytes")):
        if (own.get(group) or {}).get(key, 0) > base[group][key]:
            out.append(f"{group}.{key}")
    if set((own.get("delivery") or {}).get("private_to_providers") or []) - set(base["delivery"]["private_to_providers"]):
        out.append("delivery.private_to_providers")
    if (own.get("delivery") or {}).get("shared_skills") == "live" != base["delivery"]["shared_skills"]:
        out.append("delivery.shared_skills")
    return out


def policy_approval_file(paths: AtlasPaths) -> Path:
    return paths.state / "policy_approval.json"


def policy(paths: AtlasPaths) -> dict:
    """Shipped limits tightened by the home's policy. A looser value counts only if the owner approved
    this exact file; otherwise the shipped value stays and the key is listed under `ignored`."""
    base = load_validated(paths, "policy", paths.defaults / "policy.yaml", None)
    f = paths.config / "policy.yaml"
    own = load_validated(paths, "policy", f, {"schema_version": 1})
    loose = policy_loosenings(base, own)
    if loose and (read_json(policy_approval_file(paths), {}) or {}).get("sha256") == sha256_file(f):
        loose = []
    sections = [k for k, v in base.items() if isinstance(v, dict)]          # these are merged key by key, the rest replaced
    p = {**base, **{k: v for k, v in own.items() if k not in loose and k not in sections}}
    for k in sections:
        p[k] = {**base[k], **{kk: v for kk, v in (own.get(k) or {}).items() if f"{k}.{kk}" not in loose}}
    p["protected_paths"] = list(dict.fromkeys([*base["protected_paths"], *(own.get("protected_paths") or [])]))
    p["ignored"] = loose
    return p


def local_endpoint(url: Any) -> tuple[str, int] | None:
    """(host, port) if the address is plainly this machine, else None."""
    try:
        u = urllib.parse.urlsplit(url if isinstance(url, str) else "")
        port = u.port
    except ValueError:
        return None
    if u.scheme not in ("http", "https") or u.hostname not in ("127.0.0.1", "localhost", "::1") or u.username or u.password:
        return None
    return "127.0.0.1", port or (443 if u.scheme == "https" else 80)


def providers(paths: AtlasPaths) -> dict:
    """Shipped harness facts plus the home's settings. A home cannot redefine what an integration is."""
    out = {k: dict(v) for k, v in load_validated(paths, "providers", paths.defaults / "providers.yaml", None)["providers"].items()}
    own = load_validated(paths, "providers", paths.config / "providers.yaml", {"schema_version": 1, "providers": {}})["providers"]
    for pid, entry in own.items():
        base = out.get(pid, {})
        for k in ("harness", "executor", "locality", "isolation"):
            if pid in out and k in entry and entry[k] != base.get(k):
                raise ConfigError(f"provider '{pid}': '{k}' is fixed by Atlas ({base.get(k)}) and cannot be set to {entry[k]}")
        merged = {**base, **entry}
        if lacking := [k for k in ("harness", "executor", "locality") if not merged.get(k)]:
            raise ConfigError(f"provider '{pid}': {', '.join(lacking)} must be set")
        if (executor := merged["executor"]) != "none" and executor not in workers.HARNESSES:
            raise ConfigError(f"provider '{pid}': unknown executor '{executor}'; known: {', '.join(workers.HARNESSES)}, none")
        harness = workers.facts(executor)
        want = harness.isolation
        if merged.get("isolation", "none") != want:
            raise ConfigError(f"provider '{pid}': isolation for executor '{merged.get('executor')}' is {want}")
        if harness.local_only and merged.get("locality") != "local":
            raise ConfigError(f"provider '{pid}': the {executor} executor only reaches models on this machine")
        if merged.get("locality") == "local" and merged.get("endpoint") is not None and local_endpoint(merged["endpoint"]) is None:
            raise ConfigError(f"provider '{pid}': a local provider needs an endpoint on this machine, like http://127.0.0.1:<port>/v1")
        if default := merged.get("default_model"):
            entries = [m for m in merged.get("models") or [] if m["id"] == default]
            if (merged.get("locality") != "local" or len(entries) != 1 or entries[0].get("on_demand")
                    or (merged.get("model_allowlist") is not None and default not in merged["model_allowlist"])):
                raise ConfigError("the local provider default must be a registered non-on-demand model")
        for model in merged.get("models") or []:
            if runtime := model.get("on_demand"):
                if not harness.local_only or not merged.get("model_switch_control") or not merged.get("endpoint"):
                    raise ConfigError("on-demand models need a provider whose executor reaches only local models (pi), with `model_switch_control` and `endpoint`")
                if not local_endpoint(runtime["endpoint"]) or local_endpoint(runtime["endpoint"]) == local_endpoint(merged["endpoint"]):
                    raise ConfigError("an on-demand endpoint must be loopback and distinct from the primary endpoint")
                if not Path(runtime["argv"][0]).is_absolute() or not Path(merged["model_switch_control"]).is_absolute():
                    raise ConfigError("on-demand commands must use absolute executable paths")
        out[pid] = merged
    return out


def projects(paths: AtlasPaths) -> list[dict]:
    f = paths.config / "projects.yaml"
    entries = load_validated(paths, "projects", f, {"schema_version": 1, "projects": []})["projects"]
    for e in entries:       # a relative path would mean another folder in every working directory
        if not project_path_ok(e["path"]):
            raise ConfigError(f"{f}: project '{e['id']}': the path must be absolute or begin with ~/, not {e['path']!r}")
    return entries


def project_path_ok(path: str) -> bool:
    return path == "~" or path.startswith(("~/", "~\\") if platforms.WINDOWS else "~/") or Path(path).is_absolute()     # C:\… on Windows


def usable_mcp_servers(paths: AtlasPaths) -> tuple[dict, dict[str, str]]:
    """(valid servers, {name: why not}) for the gateway: one bad entry is left out and named, never half-used."""
    data = read_yaml(paths.mcp_registry, {"schema_version": 1, "servers": {}})
    if not isinstance(data, dict) or not isinstance(data.get("servers"), dict):
        raise ConfigError(f"{paths.mcp_registry}: expected `schema_version` and `servers`")
    good, bad = {}, {}
    for name, spec in data["servers"].items():
        errs = schema_errors(paths, "mcp-registry", {**data, "servers": {name: spec}})
        if errs:
            bad[str(name)] = "; ".join(errs[:3])
        else:
            good[name] = spec
    if errs := schema_errors(paths, "mcp-registry", {**data, "servers": good}):
        raise ConfigError(f"{paths.mcp_registry}: " + "; ".join(errs[:5]))
    return good, bad


def mcp_registry(paths: AtlasPaths) -> dict:
    return load_validated(paths, "mcp-registry", paths.mcp_registry,
                          {"schema_version": 1, "servers": {}})["servers"]


def tools_registry(paths: AtlasPaths) -> dict:
    return load_validated(paths, "tools-registry", paths.tools_registry,
                          {"schema_version": 1, "tools": {}})["tools"]


def protected_paths(paths: AtlasPaths) -> list[Path]:
    return [resolve_user_path(p, paths.home) for p in policy(paths)["protected_paths"]]


def _fold(p: Path) -> str:
    # macOS volumes are case-insensitive by default: compare case-folded, normalised paths
    return os.path.normpath(os.path.abspath(str(p))).casefold().rstrip("/")


def is_protected(paths: AtlasPaths, target: Path) -> bool:
    t = _fold(Path(target))
    candidates = {t}
    try:
        candidates.add(_fold(canonical(target)))   # symlinks into protected areas
    except OSError:
        pass
    for p in protected_paths(paths):
        spellings = {_fold(p)}
        try:
            spellings.add(_fold(canonical(p)))     # the protected path may itself be a link
        except OSError:
            pass
        for c in candidates:
            if any(c == pf or c.startswith(pf + "/") for pf in spellings):
                return True
    return False


def find_model(prov: dict, name: str) -> dict | None:
    for m in prov.get("models") or []:
        if name == m["id"] or name in (m.get("aliases") or []):
            return m
    return None


def code_mode_binary() -> str | None:
    """The program that CodeMode runs its code in, or None. CodeMode is refused without it; there is no other way to run the code."""
    try:
        from pydantic_monty._binary import find_monty_binary
        return str(found) if (found := find_monty_binary()) else None
    except Exception:  # noqa: BLE001 - a helper of another project, which may fail in its own ways
        return None
