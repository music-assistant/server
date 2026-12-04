"""
Announce a published server release on Discord.

Stable releases go to the announcements channel, beta and rc releases to the beta channel with
a ping for the beta testers. Nightlies are never announced. The message is built from fixed
texts and the published release notes.
"""

# ruff: noqa: T201

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from enum import StrEnum
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from scripts.release_workflow import CHANNEL_PATTERNS, ReleaseWorkflowError, validate_version


class ReleaseKind(StrEnum):
    """Kind of release, which picks the announcement text."""

    STABLE_PATCH = "stable_patch"
    STABLE_MAJOR = "stable_major"
    FIRST_BETA = "first_beta"
    BETA = "beta"
    FIRST_RC = "first_rc"
    RC = "rc"


# {version} is the full version, {line} the X.Y release line, {number} the beta or rc number
INTRO_TEXTS = {
    ReleaseKind.STABLE_PATCH: (
        "**Music Assistant {version}** is out with another round of fixes 🛠️",
    ),
    ReleaseKind.STABLE_MAJOR: ("**Music Assistant {line} is here** 🎉",),
    ReleaseKind.FIRST_BETA: (
        "**The first beta of Music Assistant {line} is out!** 🧪",
        "Time to try what's coming next. Let us know what you find!",
    ),
    ReleaseKind.BETA: ("**Music Assistant {line} beta {number} is out!** 🎉",),
    ReleaseKind.FIRST_RC: (
        "**Music Assistant {line} RC 1 is out: we're in the release candidate phase** 🐛",
        "Features are frozen, so from here on it's all about squashing as many bugs as we can "
        "before the release. Keep testing and let us know what you find!",
    ),
    ReleaseKind.RC: (
        "**Music Assistant {line} RC {number} is out** with more fixes. Keep testing! 🙏",
    ),
}
HIGHLIGHTS_TEXT = "Some things to test this round:"
MORE_HIGHLIGHTS_TEXT = "…and {count} more"
NO_HIGHLIGHTS_TEXT = "Mostly fixes this round, keep testing! 🙏"
BLOG_LINK_TEXT = "Read all about it in our release blog: {url}"
NOTES_LINK_TEXT = "Read all about it in the release notes: {url}"
DRAFT_BLOG_LINK_TEXT = "Get a sneak peek of what's coming in our draft release blog: {url}"

RELEASE_URL = "https://github.com/music-assistant/server/releases/tag/{version}"
WEBSITE_URL = "https://www.music-assistant.io"
# the beta website has the release blog post before the release, from its rc phase on
BETA_WEBSITE_URL = "https://beta.music-assistant.io"
BLOG_FEED_PATH = "/blog/rss.xml"
# Discord refuses requests without a bot-style user agent
USER_AGENT = "DiscordBot (https://github.com/music-assistant/server, 1)"
REQUEST_TIMEOUT = 15
MAX_MESSAGE_LENGTH = 2000
MAX_HIGHLIGHTS = 5
# the release notes sections a beta announcement lists as things to test
HIGHLIGHT_SECTIONS = ("🚀 New Providers", "🚀 Features and enhancements")
DISCORD_CHANNELS = {"stable": "announcements", "beta": "beta", "rc": "beta"}
WEBHOOK_ENV_VARS = {
    "announcements": "DISCORD_ANNOUNCEMENTS_WEBHOOK_URL",
    "beta": "DISCORD_BETA_WEBHOOK_URL",
}
BETA_TESTERS_ROLE_ENV_VAR = "DISCORD_BETA_TESTERS_ROLE_ID"

IMPORTANT_NOTES_PATTERN = re.compile(
    r"^## ⚠\ufe0f? Important Notes[ \t]*$(?P<text>.*?)(?=^---[ \t]*$|^## |\Z)",
    re.MULTILINE | re.DOTALL,
)
CREDIT_PATTERN = re.compile(r"\s+\(by @\S+ in \S+\)$")


class AnnouncementError(RuntimeError):
    """Report an announcement that could not be built or posted."""


@dataclass(frozen=True)
class Release:
    """Describe a published release for its announcement."""

    channel: str
    version: str
    kind: ReleaseKind
    line: str
    number: int


def parse_release(channel: str, version: str) -> Release | None:
    """
    Describe a release, or return ``None`` for a nightly, which is never announced.

    :param channel: Release channel name.
    :param version: Released version.
    """
    if channel == "nightly":
        return None
    validate_version(channel, version)
    match = CHANNEL_PATTERNS[channel].fullmatch(version)
    assert match is not None
    major, minor, patch = match["base"].split(".")
    if channel == "stable":
        number = 0
        kind = ReleaseKind.STABLE_MAJOR if int(patch) == 0 else ReleaseKind.STABLE_PATCH
    else:
        number = int(match["number"])
        first, later = (
            (ReleaseKind.FIRST_BETA, ReleaseKind.BETA)
            if channel == "beta"
            else (ReleaseKind.FIRST_RC, ReleaseKind.RC)
        )
        kind = first if number == 1 else later
    return Release(channel, version, kind, f"{major}.{minor}", number)


def important_notes(notes: str) -> str:
    """
    Return the important notes of a release, or an empty string when it has none.

    :param notes: Published release notes.
    """
    match = IMPORTANT_NOTES_PATTERN.search(notes)
    return match["text"].strip() if match else ""


def highlights(notes: str) -> list[str]:
    """
    Return the new providers and features of a release, without their contributor credits.

    :param notes: Published release notes.
    """
    found: list[str] = []
    section = ""
    for raw_line in notes.splitlines():
        line = raw_line.strip()
        if line.startswith("#"):
            section = line.lstrip("#").strip()
        elif section in HIGHLIGHT_SECTIONS and line.startswith("- "):
            found.append(CREDIT_PATTERN.sub("", line.removeprefix("- ")))
    return found


def blog_post_url(feed: str, line: str, website: str) -> str | None:
    """
    Return the link of a release line's blog post, or ``None`` when the feed has none.

    :param feed: RSS feed of the blog of a Music Assistant website.
    :param line: Release line, such as ``2.11``.
    :param website: Website the link points to, such as ``https://beta.music-assistant.io``.
    """
    slug = f"/music-assistant-{line.replace('.', '-')}/"
    title = re.compile(rf"Music Assistant {re.escape(line)}(?!\d)")
    # the feed comes from our own site
    for item in ET.fromstring(feed).iter("item"):  # noqa: S314
        link = (item.findtext("link") or "").strip()
        if slug in link or title.match((item.findtext("title") or "").strip()):
            # the beta website's feed links its posts on the main website
            return website + urlsplit(link).path
    return None


def build_announcement(
    release: Release, notes: str, *, role_id: str = "", blog_url: str | None = None
) -> str:
    """
    Build the Discord message that announces a release.

    :param release: The published release.
    :param notes: Published release notes.
    :param role_id: Discord role to ping; empty to ping nobody.
    :param blog_url: Release blog post, which a stable X.Y.0 links instead of its notes and an
        rc links as a sneak peek.
    """
    found = highlights(notes) if release.kind is ReleaseKind.BETA else []
    warning = important_notes(notes)
    render = partial(_render_announcement, release, found, role_id=role_id, blog_url=blog_url)
    shown = min(len(found), MAX_HIGHLIGHTS)
    message = render(shown, warning)
    while len(message) > MAX_MESSAGE_LENGTH and shown > 1:
        shown -= 1
        message = render(shown, warning)
    if len(message) > MAX_MESSAGE_LENGTH:
        # the full notes stay on the release the message links to
        keep = max(0, len(warning) - (len(message) - MAX_MESSAGE_LENGTH) - 1)
        message = render(shown, warning[:keep].rstrip() + "…")
    return message


def announcement_payload(message: str, role_id: str = "") -> dict[str, Any]:
    """
    Return the webhook payload that posts a message, pinging only the given role.

    :param message: Discord message to post.
    :param role_id: Discord role the message pings; empty to ping nobody.
    """
    allowed_mentions: dict[str, list[str]] = {"parse": []}
    if role_id:
        allowed_mentions["roles"] = [role_id]
    return {"content": message, "allowed_mentions": allowed_mentions}


def post_announcement(webhook_url: str, payload: dict[str, Any]) -> None:
    """
    Post a message through a Discord webhook.

    Errors never include the webhook URL, which holds its token.

    :param webhook_url: Discord webhook URL.
    :param payload: Webhook payload.
    """
    if not webhook_url.startswith("https://"):
        raise AnnouncementError("The Discord webhook URL must start with https://")
    request = urllib.request.Request(  # noqa: S310
        f"{webhook_url}?wait=true",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT):  # noqa: S310
            pass
    except urllib.error.HTTPError as err:
        raise AnnouncementError(f"Discord refused the announcement: HTTP {err.code}") from None
    except (OSError, http.client.HTTPException) as err:
        raise AnnouncementError(f"Unable to reach Discord: {type(err).__name__}") from None


def main() -> int:
    """Announce a release, or print the announcement with ``--dry-run``."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True)
    parser.add_argument("--channel", required=True)
    parser.add_argument("--notes-file", type=Path, required=True)
    parser.add_argument("--dry-run", action="store_true", help="print the message, post nothing")
    args = parser.parse_args()
    try:
        release = parse_release(args.channel, args.version)
        if release is None:
            print(f"{args.channel} releases are not announced")
            return 0
        discord_channel = DISCORD_CHANNELS[release.channel]
        notes = args.notes_file.read_text(encoding="utf-8")
        role_id = ""
        if discord_channel == "beta":
            role_id = os.environ.get(BETA_TESTERS_ROLE_ENV_VAR, "").strip()
        blog_url = None
        if release.kind is ReleaseKind.STABLE_MAJOR:
            blog_url = _fetch_blog_post_url(release.line, WEBSITE_URL) or _fetch_blog_post_url(
                release.line, BETA_WEBSITE_URL
            )
        elif release.kind in (ReleaseKind.FIRST_RC, ReleaseKind.RC):
            blog_url = _fetch_blog_post_url(release.line, BETA_WEBSITE_URL)
        message = build_announcement(release, notes, role_id=role_id, blog_url=blog_url)
        if args.dry_run:
            print(f"Discord channel: #{discord_channel}\n\n{message}")
            return 0
        post_announcement(_webhook_url(discord_channel), announcement_payload(message, role_id))
        print(f"Announced {release.version} in #{discord_channel}")
        return 0
    except (AnnouncementError, OSError, ReleaseWorkflowError) as err:
        print(f"ERROR: {err}", file=sys.stderr)
        return 1


def _render_announcement(
    release: Release,
    found: list[str],
    shown: int,
    warning: str,
    *,
    role_id: str,
    blog_url: str | None,
) -> str:
    url = RELEASE_URL.format(version=release.version)
    fields = {"version": release.version, "line": release.line, "number": release.number}
    paragraphs = [f"<@&{role_id}>"] if role_id else []
    paragraphs += [text.format(**fields) for text in INTRO_TEXTS[release.kind]]
    if release.kind is ReleaseKind.BETA and found:
        bullets = [HIGHLIGHTS_TEXT, *(f"- {highlight}" for highlight in found[:shown])]
        paragraphs.append("\n".join(bullets))
        if len(found) > shown:
            # its own paragraph, or Discord shows it as part of the last bullet
            paragraphs.append(MORE_HIGHLIGHTS_TEXT.format(count=len(found) - shown))
    elif release.kind is ReleaseKind.BETA:
        paragraphs.append(NO_HIGHLIGHTS_TEXT)
    if warning:
        paragraphs.append(f"⚠️ {warning}")
    if release.kind is ReleaseKind.STABLE_MAJOR:
        link_text = (
            BLOG_LINK_TEXT.format(url=blog_url) if blog_url else NOTES_LINK_TEXT.format(url=url)
        )
        paragraphs.append(link_text)
    else:
        if blog_url:
            paragraphs.append(DRAFT_BLOG_LINK_TEXT.format(url=blog_url))
        paragraphs.append(url)
    return "\n\n".join(paragraphs)


def _webhook_url(discord_channel: str) -> str:
    env_var = WEBHOOK_ENV_VARS[discord_channel]
    if not (webhook_url := os.environ.get(env_var, "").strip()):
        raise AnnouncementError(f"{env_var} is not set")
    return webhook_url


def _fetch_blog_post_url(line: str, website: str) -> str | None:
    feed_url = f"{website}{BLOG_FEED_PATH}"
    request = urllib.request.Request(feed_url, headers={"User-Agent": USER_AGENT})  # noqa: S310
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:  # noqa: S310
            return blog_post_url(response.read().decode(), line, website)
    except (OSError, http.client.HTTPException, ET.ParseError, ValueError) as err:
        # the message then leaves the blog post out
        print(f"Unable to read the blog feed of {website}: {type(err).__name__}", file=sys.stderr)
        return None


if __name__ == "__main__":
    sys.exit(main())
