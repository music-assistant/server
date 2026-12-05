"""
Generate the English source file that Lokalise syncs against.

Concatenates every ``strings.json`` authoring file (music_assistant/strings.json + each
per-provider/per-controller strings.json) into one flat, fully-qualified ``key -> English``
JSON at ``music_assistant/translations/en.json``. ``lokalise-upload.yml`` pushes that file to
Lokalise; ``lokalise-download.yml`` pulls the translated languages back into translations/.

A string value may reference another (typically shared ``common.``) string with the Home
Assistant style token ``[%key:owner::path::to::key%]`` (``::`` separates the dotted key
segments). Such a reference declares that an owner reuses a shared string: the target is
validated to exist and the referencing key is omitted from the generated source, so Lokalise
translates the shared string once. Each reference is written to
``music_assistant/controllers/translations/references.json``, which the server follows at runtime.

A duplicated key inside an authoring file would silently lose strings (JSON parsers keep only
the last value), so the build fails loudly on duplicate keys at any nesting depth.

Standalone (no ``music_assistant`` imports) so it runs under any music-assistant-models version
and without the full server import chain.

Usage:
    uv run -m scripts.build_translations            # (re)generate en.json and references.json
    uv run -m scripts.build_translations --check    # verify both are up to date (CI/pre-commit)
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

import orjson

# ruff: noqa: T201

# repo paths (this file lives at <repo>/scripts/build_translations.py)
_REPO_ROOT = str(Path(__file__).resolve().parents[1])
PACKAGE_ROOT = os.path.join(_REPO_ROOT, "music_assistant")
PROVIDERS_PATH = os.path.join(PACKAGE_ROOT, "providers")
CONTROLLERS_PATH = os.path.join(PACKAGE_ROOT, "controllers")
TRANSLATIONS_PATH = os.path.join(PACKAGE_ROOT, "translations")
# the shared/common source strings file (subkeys: settings, media, ...) at the package root
ROOT_STRINGS_FILE = os.path.join(PACKAGE_ROOT, "strings.json")

SOURCE_LANGUAGE = "en"
SOURCE_FILE = os.path.join(TRANSLATIONS_PATH, f"{SOURCE_LANGUAGE}.json")
# referencing key -> the key whose text it reuses, read by the TranslationController
REFERENCES_FILE = os.path.join(CONTROLLERS_PATH, "translations", "references.json")
COMMON_PREFIX = "common."
# Home Assistant style reference token: [%key:owner::path::to::key%] -> owner.path.to.key
REFERENCE_PATTERN = re.compile(r"^\[%key:(.+)%\]$")


def build_translations_source() -> dict[str, str]:
    """Assemble the flat English source from all authoring strings.json files."""
    return _resolve_references(_load_authoring_strings())[0]


def build_translation_references() -> dict[str, str]:
    """Return every referencing key of the authoring files, mapped to the key it reuses."""
    return _resolve_references(_load_authoring_strings())[1]


def _load_authoring_strings() -> dict[str, str]:
    """Return the flattened strings of all authoring files, references still in place."""
    raw: dict[str, str] = {}
    duplicates: list[str] = []
    for prefix, path in _collect_source_files():
        with open(path, "rb") as file:
            content = file.read()
        # orjson below silently keeps the last value when an object repeats a key, which
        # would drop strings from the generated source; detect duplicates loudly instead.
        rel_path = os.path.relpath(path, _REPO_ROOT)
        try:
            duplicates.extend(
                f"{rel_path}: {key_path}" for key_path in _find_duplicate_keys(content)
            )
            data = orjson.loads(content)
        except (json.JSONDecodeError, UnicodeDecodeError) as err:
            raise ValueError(f"{rel_path}: {err}") from err
        _flatten_into(data, prefix, raw)
    if duplicates:
        raise ValueError("Duplicate strings.json key(s):\n  " + "\n  ".join(sorted(duplicates)))
    return raw


def _collect_source_files() -> list[tuple[str, str]]:
    """Discover all English source strings.json files as (key prefix, path) pairs."""
    source_files: list[tuple[str, str]] = []
    # shared/common strings at the package root
    if Path(ROOT_STRINGS_FILE).is_file():
        source_files.append((COMMON_PREFIX, ROOT_STRINGS_FILE))
    # per-provider strings (sibling of manifest.json); skip template/test providers (their
    # strings must not reach Lokalise as translator noise)
    for entry in _iter_subdirs(PROVIDERS_PATH):
        if entry.startswith("_") or entry == "test":
            continue
        path = os.path.join(PROVIDERS_PATH, entry, "strings.json")
        if Path(path).is_file():
            source_files.append((f"provider.{entry}.", path))
    # per-package-controller strings
    for entry in _iter_subdirs(CONTROLLERS_PATH):
        path = os.path.join(CONTROLLERS_PATH, entry, "strings.json")
        if Path(path).is_file():
            source_files.append((f"core.{entry}.", path))
    return source_files


def _iter_subdirs(path: str) -> list[str]:
    """Return non-hidden subdirectory names of a path (empty if it does not exist)."""
    if not Path(path).is_dir():
        return []
    return [
        entry
        for entry in os.listdir(path)  # noqa: PTH208
        if not entry.startswith(".") and Path(os.path.join(path, entry)).is_dir()
    ]


class _RawJsonObject(list[tuple[str, Any]]):
    """A JSON object kept as its raw key/value pairs, so duplicate keys stay observable."""


def _find_duplicate_keys(content: bytes) -> list[str]:
    """
    Return the dotted key path of every duplicated object key in a JSON document.

    :param content: The raw JSON document to inspect.
    """
    duplicates: list[str] = []

    def _walk(node: Any, path: str) -> None:
        if isinstance(node, _RawJsonObject):
            seen: set[str] = set()
            for key, value in node:
                key_path = f"{path}.{key}" if path else key
                if key in seen:
                    duplicates.append(key_path)
                seen.add(key)
                _walk(value, key_path)
        elif isinstance(node, list):
            for index, value in enumerate(node):
                _walk(value, f"{path}[{index}]")

    _walk(json.loads(content, object_pairs_hook=_RawJsonObject), "")
    return duplicates


def _flatten_into(data: dict[str, Any], prefix: str, out: dict[str, str]) -> None:
    """Flatten a nested strings dict into dotted, prefixed keys with string leaves."""
    for key, value in data.items():
        full_key = f"{prefix}{key}"
        if isinstance(value, dict):
            _flatten_into(value, f"{full_key}.", out)
        elif isinstance(value, str):
            out[full_key] = value


def _resolve_references(raw: dict[str, str]) -> tuple[dict[str, str], dict[str, str]]:
    """
    Split the reference-valued keys off after validating each points at a concrete string.

    A reference value ``[%key:owner::path::to::key%]`` declares that this key reuses a shared
    string defined elsewhere; the referenced key stays the single translatable source, so the
    referencing key is left out of the generated catalog. Returns that catalog and a map of each
    referencing key to the key it reuses.

    :param raw: The flattened catalog, still containing any reference-valued keys.
    :raises ValueError: When a reference points at a key that is not a concrete string.
    """
    concrete: dict[str, str] = {}
    references: dict[str, str] = {}
    for key, value in raw.items():
        if match := REFERENCE_PATTERN.match(value):
            references[key] = match.group(1).replace("::", ".")
        else:
            concrete[key] = value
    unresolved = [
        f"{key} -> {target}" for key, target in references.items() if target not in concrete
    ]
    if unresolved:
        raise ValueError(
            "Unresolved translation reference target(s): " + ", ".join(sorted(unresolved))
        )
    return concrete, references


def _render(catalog: dict[str, str]) -> bytes:
    """Render the catalog as deterministic, sorted, indented JSON."""
    return orjson.dumps(
        dict(sorted(catalog.items())),
        option=orjson.OPT_INDENT_2 | orjson.OPT_APPEND_NEWLINE,
    )


def main() -> int:
    """Generate (or, with --check, validate) the Lokalise source file and the reference map."""
    try:
        source, references = _resolve_references(_load_authoring_strings())
    except ValueError as err:
        print(str(err), file=sys.stderr)
        return 1
    outputs = {SOURCE_FILE: _render(source), REFERENCES_FILE: _render(references)}
    if "--check" in sys.argv[1:]:
        for path, rendered in outputs.items():
            existing = Path(path).read_bytes() if Path(path).is_file() else b""
            if existing != rendered:
                print(
                    f"{path} is out of date. "
                    "Run `uv run -m scripts.build_translations` and commit the result.",
                    file=sys.stderr,
                )
                return 1
        return 0
    for path, rendered in outputs.items():
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_bytes(rendered)
    print(f"Wrote {len(source)} source strings to {SOURCE_FILE}")
    print(f"Wrote {len(references)} references to {REFERENCES_FILE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
