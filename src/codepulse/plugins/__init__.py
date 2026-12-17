"""CodePulse unified Agent plugin system (manifest, store, installer, marketplace)."""
from __future__ import annotations

from codepulse.plugins.installer import (
    PluginInstallError,
    inspect_archive_bytes,
    inspect_zip_file,
    install_from_bytes,
    install_from_directory,
    install_from_url,
    install_from_zip,
)
from codepulse.plugins.manifest import (
    PluginInspection,
    PluginManifest,
    PluginManifestError,
    ThemeSpec,
    inspect_plugin_dir,
    load_manifest,
    parse_manifest_dict,
    parse_theme_file,
)
from codepulse.plugins.marketplace import (
    BUILTIN_MARKETPLACE_ENTRIES,
    DEFAULT_MARKETPLACE_URL_ENV,
    MarketplaceEntry,
    build_starter_zip,
    configured_registry_urls,
    fetch_all_registries,
    fetch_marketplace_index,
    install_marketplace_entry,
    is_newer_version,
    parse_marketplace_json,
    parse_version,
)
from codepulse.plugins.store import InstalledPlugin, PluginStore, default_plugins_dir

__all__ = [
    "BUILTIN_MARKETPLACE_ENTRIES",
    "DEFAULT_MARKETPLACE_URL_ENV",
    "InstalledPlugin",
    "MarketplaceEntry",
    "PluginInspection",
    "PluginInstallError",
    "PluginManifest",
    "PluginManifestError",
    "PluginStore",
    "ThemeSpec",
    "build_starter_zip",
    "configured_registry_urls",
    "default_plugins_dir",
    "fetch_all_registries",
    "fetch_marketplace_index",
    "inspect_archive_bytes",
    "inspect_plugin_dir",
    "inspect_zip_file",
    "install_from_bytes",
    "install_from_directory",
    "install_from_url",
    "install_from_zip",
    "install_marketplace_entry",
    "is_newer_version",
    "load_manifest",
    "parse_manifest_dict",
    "parse_marketplace_json",
    "parse_theme_file",
    "parse_version",
]
