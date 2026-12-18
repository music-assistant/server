"""Defaults for the identity providers the setup flow knows."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from .constants import DEFAULT_SCOPES


@dataclass(frozen=True, kw_only=True)
class Preset:
    """What the setup flow fills in for an identity provider."""

    # name: the brand name, None when the issuer's host has to do
    name: str | None = None
    # issuer: the issuer when it is the same for everyone
    issuer: str | None = None
    issuer_example: str = "https://auth.example.com"
    scopes: str = DEFAULT_SCOPES
    # requires_https_callback: whether only https redirect URIs on a public domain are accepted
    requires_https_callback: bool = False


GENERIC_PRESET: Final = "generic"
# only Authelia and Pocket ID have a groups scope of their own; Keycloak refuses a sign-in that
# asks for a scope it does not know
PRESETS: Final[dict[str, Preset]] = {
    GENERIC_PRESET: Preset(),
    "authentik": Preset(
        name="authentik",
        issuer_example="https://authentik.example.com/application/o/music-assistant/",
    ),
    "authelia": Preset(name="Authelia", scopes=f"{DEFAULT_SCOPES} groups"),
    "keycloak": Preset(
        name="Keycloak", issuer_example="https://keycloak.example.com/realms/example"
    ),
    "pocket_id": Preset(
        name="Pocket ID",
        issuer_example="https://id.example.com",
        scopes=f"{DEFAULT_SCOPES} groups",
    ),
    "google": Preset(
        name="Google",
        issuer="https://accounts.google.com",
        issuer_example="https://accounts.google.com",
        requires_https_callback=True,
    ),
}
