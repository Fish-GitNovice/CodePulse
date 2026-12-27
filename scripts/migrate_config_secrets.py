"""Inspect CodePulse config files. Add --apply to seal supported credentials in place."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from codepulse import config, config_secrets, config_trust


def opened(path, data):
    result = dict(data)
    if "providers" in data:
        result["providers"] = [config_secrets.open_provider(path, row) for row in data["providers"]]
    if "mcp_servers" in data:
        result["mcp_servers"] = {
            name: config_secrets.open_server(path, name, row) for name, row in data["mcp_servers"].items()
        }
    return result


def counts(data):
    fields = config._plaintext_secret_fields(data)
    return {
        group: sum(s.startswith(group) for s in fields)
        for group in ("providers", "mcp_servers", "image_generation", "video_generation")
    }


def migrate(root: Path, apply: bool):
    root = root.resolve()
    paths = {
        "user": config.user_config_path(),
        "project": config.project_config_path(root),
        "project_mcp": root / ".codepulse.yaml",
    }
    paths = {k: v for k, v in paths.items() if v.is_file()}
    data = {k: config._read_config_mapping(p) for k, p in paths.items()}
    summary = {"apply": apply, "before": {k: counts(d) for k, d in data.items()}}
    if not apply:
        return summary

    def runtime():
        providers = config.load_effective(root).providers if any(d.get("providers") for d in data.values()) else []
        servers = config.load_mcp_servers(
            root, user_config=config.user_config_path(), include_disabled=True, include_plugins=False
        )
        return providers, servers

    original = runtime()
    for k, p in paths.items():
        if p.is_symlink() or p.stat().st_nlink > 1:
            raise config.ConfigError("配置路径需要为普通文件。")
        secured = config_secrets.protect_config(p, data[k])
        if (
            config._plaintext_secret_fields(secured)
            or opened(p, secured) != opened(p, data[k])
            or k == "project"
            and config_trust.fingerprint(secured) != config_trust.fingerprint(data[k])
        ):
            raise config.ConfigError("预检失败，请复核配置。")
    summary["changed"] = [k for k, p in paths.items() if config_secrets.migrate(p)]
    final = {k: config._read_config_mapping(p) for k, p in paths.items()}
    summary["after"] = {k: counts(d) for k, d in final.items()}
    summary["all_fields_equal"] = all(opened(p, data[k]) == opened(p, final[k]) for k, p in paths.items())
    summary["runtime_equal"] = runtime() == original
    summary["providers"], summary["servers"] = map(len, original)
    if not summary["all_fields_equal"] or not summary["runtime_equal"]:
        raise config.ConfigError("回读与原始配置不一致，请检查配置版本。")
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="seal existing secrets for this user and workspace")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    args = parser.parse_args()
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            result = migrate(args.root, args.apply)
    except Exception as exc:
        sys.exit(
            f"Migration stopped ({type(exc).__name__}). Verify the user key store, routing trust and config files."
        )
    print(json.dumps(result))
