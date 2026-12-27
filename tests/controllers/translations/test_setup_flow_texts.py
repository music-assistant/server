"""Tests that every setup flow step of a provider tells the user what to do."""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

import pytest

import music_assistant
from music_assistant.controllers.translations import SOURCE_FILE

PROVIDERS_PATH = Path(music_assistant.__file__).parent / "providers"

# session method -> position of its step_id argument and the step id it uses without one
FORM_METHODS: dict[str, tuple[int, str | None]] = {
    "form": (1, "user"),
    "external": (1, "auth"),
    "external_until": (2, "auth"),
}
PROGRESS_METHODS: dict[str, tuple[int, str | None]] = {
    "progress": (0, None),
    "progress_until": (1, None),
}

# steps that explain themselves with an alert in the form
EXPLAINED_IN_FORM = {("filesystem_local", "overlap")}


def _literals(node: ast.expr) -> set[str]:
    """Return the texts an expression can evaluate to, as far as they are written out."""
    if isinstance(node, ast.IfExp):
        return _literals(node.body) | _literals(node.orelse)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    return set()


def _assigned_step_ids(tree: ast.AST) -> set[str]:
    """Return the step ids that are written to a ``step_id`` variable or parameter."""
    step_ids: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.keyword) and node.arg == "step_id":
            step_ids |= _literals(node.value)
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if isinstance(target, ast.Tuple) and isinstance(node.value, ast.Tuple):
                pairs = list(zip(target.elts, node.value.elts, strict=True))
            else:
                pairs = [(target, node.value)]
            for name, value in pairs:
                if isinstance(name, ast.Name) and name.id == "step_id":
                    step_ids |= _literals(value)
    return step_ids


def _find_steps(source: str) -> tuple[set[str], set[str]]:
    """Return the ids of the form (or external) steps and of the progress steps in a module."""
    tree = ast.parse(source)
    form_steps: set[str] = set()
    progress_steps: set[str] = set()
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and ast.unparse(node.func.value).endswith("session")
        ):
            continue
        for methods, steps in ((FORM_METHODS, form_steps), (PROGRESS_METHODS, progress_steps)):
            if node.func.attr not in methods:
                continue
            position, default = methods[node.func.attr]
            step_id = next((kw.value for kw in node.keywords if kw.arg == "step_id"), None)
            if step_id is None and len(node.args) > position:
                step_id = node.args[position]
            if step_id is not None:
                steps.update(_literals(step_id))
            elif default is not None:
                steps.add(default)
    if form_steps or progress_steps:
        form_steps |= _assigned_step_ids(tree) - progress_steps
    return form_steps, progress_steps


def _provider_modules(provider_path: Path) -> list[str]:
    """Return the source of a provider's modules, and of the shared code it builds on."""
    sources = [path.read_text() for path in provider_path.rglob("*.py")]
    # a folder without a manifest holds the code that several providers share
    shared = {
        name
        for source in sources
        for name in re.findall(r"music_assistant\.providers\.(\w+)", source)
        if not (PROVIDERS_PATH / name / "manifest.json").exists()
    }
    for name in shared:
        sources += [path.read_text() for path in (PROVIDERS_PATH / name).rglob("*.py")]
    return [source for source in sources if "SetupSession" in source]


def _provider_domains() -> list[str]:
    """Return the domains of all providers, except the demo templates."""
    return sorted(
        path.parent.name
        for path in PROVIDERS_PATH.glob("*/manifest.json")
        if not path.parent.name.startswith("_")
    )


def test_steps_are_found() -> None:
    """The scan sees literal, default and variable step ids, and keeps progress steps apart."""
    form_steps, progress_steps = _find_steps(
        """
async def run_setup(session):
    await session.form([])
    await session.external(url)
    step_id = "input" if has_input else "output"
    await session.form([], step_id=step_id)
    step_id, key = ("pin", "code")
    await _sign_in(session, step_id="sign_in")
    session.progress("loading")
    await session.progress_until(work, step_id="scanning")
"""
    )

    assert form_steps == {"user", "auth", "input", "output", "pin", "sign_in"}
    assert progress_steps == {"loading", "scanning"}


@pytest.mark.parametrize("domain", _provider_domains())
def test_every_step_is_explained(domain: str) -> None:
    """Every step has a title and tells the user what to do or what is going on."""
    texts: dict[str, str] = json.loads(Path(SOURCE_FILE).read_text())
    missing: list[str] = []
    for source in _provider_modules(PROVIDERS_PATH / domain):
        form_steps, progress_steps = _find_steps(source)
        for step_id in form_steps | progress_steps:
            prefix = f"provider.{domain}.setup_flow.{step_id}"
            explanations = [f"{prefix}.description"]
            if step_id in progress_steps:
                explanations.append(f"{prefix}.progress_text")
            if not texts.get(f"{prefix}.title"):
                missing.append(f"{step_id}.title")
            if (domain, step_id) not in EXPLAINED_IN_FORM and not any(
                texts.get(key) for key in explanations
            ):
                missing.append(f"{step_id}.description")

    assert not missing, f"add these to setup_flow in strings.json of {domain}: {sorted(missing)}"
