"""Tests for the Discord announcement of a published release."""

from __future__ import annotations

import io
import json
import sys
import types
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from scripts.release_announcement import (
    BETA_WEBSITE_URL,
    HIGHLIGHTS_TEXT,
    MAX_MESSAGE_LENGTH,
    NO_HIGHLIGHTS_TEXT,
    REQUEST_TIMEOUT,
    WEBSITE_URL,
    ClaudeText,
    ReleaseKind,
    announcement_payload,
    blog_post_url,
    build_announcement,
    highlights,
    important_notes,
    main,
    parse_release,
    write_with_claude,
)
from scripts.release_workflow import ReleaseWorkflowError

ROLE_ID = "123456789012345678"
ANNOUNCEMENTS_WEBHOOK_URL = "https://discord.com/api/webhooks/1/announcements-token"
BETA_WEBHOOK_URL = "https://discord.com/api/webhooks/2/beta-token"
RELEASE_URL = "https://github.com/music-assistant/server/releases/tag/"
BLOG_PATH = "/blog/2026/12/16/music-assistant-2-11/"
BLOG_URL = f"https://www.music-assistant.io{BLOG_PATH}"
BETA_BLOG_URL = f"https://beta.music-assistant.io{BLOG_PATH}"
WEBSITE_FEED_URL = f"{WEBSITE_URL}/blog/rss.xml"
BETA_FEED_URL = f"{BETA_WEBSITE_URL}/blog/rss.xml"
POST_2_11 = f"<item><title>Music Assistant 2.11: Party time</title><link>{BLOG_URL}</link></item>\n"
# the feeds of both websites link their posts on the main website
FEED = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Music Assistant - News</title>
{POST_2_11}<item><title>Community Day 2026: Save the date!</title>
<link>https://www.music-assistant.io/blog/2026/08/13/community-day-2026-save-the-date/</link></item>
<item><title>Music Assistant 2.10: Turn up the fun</title>
<link>https://www.music-assistant.io/blog/2026/08/26/music-assistant-2-10/</link></item>
</channel></rss>
"""
NOTES = """## ⚠️ Important Notes

Back up before you update.
The add-on moves to a new slug.

---

## 📦 Beta Release

_Changes since [2.12.0b3](https://github.com/music-assistant/server/releases/tag/2.12.0b3)_

### ⚠ Breaking Changes

- Retire the local audio provider (by @chrisuthe in #5965)

### 🚀 New Providers

- Add LIFX Lights Sync plugin provider (by @sonic1200 in #7947)

### 🚀 Features and enhancements

- Show a WiiM stereo pair as one player (by @marcelveldt in #7988)
- Add share links (beta) for tracks (by @dmoo500 in #7172)

### 🐛 Bugfixes

- Fix HEOS groups after a reconnect (by @MarvinSchenkel in #7994)

### 🎨 Frontend Changes

- Add a Live sources page (by @marcelveldt in [#3295](https://github.com/music-assistant/frontend/pull/3295))

## :bow: Thanks to our contributors

Special thanks to the following contributors who helped with this release:

@MarvinSchenkel, @chrisuthe, @dmoo500, @marcelveldt, @sonic1200
"""
FIXES_ONLY_NOTES = """## 📦 Beta Release

### 🐛 Bugfixes

- Fix HEOS groups after a reconnect (by @MarvinSchenkel in #7994)
"""
FEED_WITHOUT_2_11 = FEED.replace(POST_2_11, "")
WARNING = "⚠️ Back up before you update.\nThe add-on moves to a new slug."
SNEAK_PEEK = f"Get a sneak peek of what's coming in our [draft release blog](<{BETA_BLOG_URL}>)"


class AnthropicError(Exception):
    """Stand in for the base error of the anthropic SDK."""


class APIStatusError(AnthropicError):
    """Stand in for the SDK's error for an HTTP error answer."""

    def __init__(self, status_code: int) -> None:
        """Fail with an HTTP status."""
        super().__init__(f"HTTP {status_code}")
        self.status_code = status_code


class APITimeoutError(AnthropicError):
    """Stand in for the SDK's timeout error."""


class FakeClaude:
    """Stand in for an anthropic client: record each request and give the scripted answer."""

    def __init__(self) -> None:
        """Answer with an empty JSON object until a test sets another answer."""
        self.requests: list[dict[str, Any]] = []
        self.answer: str | Exception = "{}"
        self.stop_reason = "end_turn"
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **request: Any) -> SimpleNamespace:
        self.requests.append(request)
        if isinstance(self.answer, Exception):
            raise self.answer
        content = [
            SimpleNamespace(type="thinking", thinking=""),
            SimpleNamespace(type="text", text=self.answer),
        ]
        return SimpleNamespace(stop_reason=self.stop_reason, content=content)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep Discord settings and Claude credentials of the developer out of the tests."""
    for name in (
        "DISCORD_ANNOUNCEMENTS_WEBHOOK_URL",
        "DISCORD_BETA_WEBHOOK_URL",
        "DISCORD_BETA_TESTERS_ROLE_ID",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_FEDERATION_RULE_ID",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def claude(monkeypatch: pytest.MonkeyPatch) -> FakeClaude:
    """Stand in for the anthropic SDK, with Claude credentials set."""
    fake = FakeClaude()
    module = types.ModuleType("anthropic")
    module.__dict__.update(
        Anthropic=lambda: fake, AnthropicError=AnthropicError, APIStatusError=APIStatusError
    )
    monkeypatch.setitem(sys.modules, "anthropic", module)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    return fake


@pytest.fixture
def feeds() -> dict[str, str]:
    """Blog feeds by URL; a feed left out cannot be reached."""
    return {WEBSITE_FEED_URL: FEED, BETA_FEED_URL: FEED}


@pytest.fixture
def sent_requests(
    monkeypatch: pytest.MonkeyPatch, feeds: dict[str, str]
) -> list[urllib.request.Request]:
    """Answer every request without network: blog feeds from ``feeds``, anything else as Discord."""
    sent: list[urllib.request.Request] = []

    def urlopen(request: urllib.request.Request, timeout: float) -> io.BytesIO:
        assert timeout == REQUEST_TIMEOUT
        sent.append(request)
        if request.full_url in feeds:
            return io.BytesIO(feeds[request.full_url].encode())
        if request.full_url.endswith("/blog/rss.xml"):
            raise urllib.error.URLError("unreachable")
        return io.BytesIO(b"{}")

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    return sent


@pytest.mark.parametrize(
    ("channel", "version", "kind", "line", "number"),
    [
        ("stable", "2.10.16", ReleaseKind.STABLE_PATCH, "2.10", 0),
        ("stable", "2.11.0", ReleaseKind.STABLE_MAJOR, "2.11", 0),
        ("beta", "2.12.0b1", ReleaseKind.FIRST_BETA, "2.12", 1),
        ("beta", "2.12.0b4", ReleaseKind.BETA, "2.12", 4),
        ("beta", "2.12.0b10", ReleaseKind.BETA, "2.12", 10),
        ("rc", "2.11.0rc1", ReleaseKind.FIRST_RC, "2.11", 1),
        ("rc", "2.11.0rc3", ReleaseKind.RC, "2.11", 3),
    ],
)
def test_release_kind_follows_channel_and_version(
    channel: str, version: str, kind: ReleaseKind, line: str, number: int
) -> None:
    """Every announced version form gets its own kind, release line and number."""
    release = parse_release(channel, version)

    assert release is not None
    assert (release.kind, release.line, release.number) == (kind, line, number)


def test_nightly_is_never_announced() -> None:
    """A nightly has no announcement."""
    assert parse_release("nightly", "2.12.0.dev2026120404") is None


@pytest.mark.parametrize(
    ("channel", "version"),
    [("stable", "2.11.0b1"), ("beta", "2.11.0rc1"), ("rc", "2.11.0"), ("dev", "2.11.0")],
)
def test_version_must_match_its_channel(channel: str, version: str) -> None:
    """A version that its channel would not release is refused."""
    with pytest.raises(ReleaseWorkflowError):
        parse_release(channel, version)


@pytest.mark.parametrize(
    ("channel", "version", "role_id", "blog_url", "expected"),
    [
        (
            "stable",
            "2.10.16",
            "",
            None,
            "**Music Assistant 2.10.16** is out with another round of fixes 🛠️\n\n"
            f"{WARNING}\n\n{RELEASE_URL}2.10.16",
        ),
        (
            "stable",
            "2.11.0",
            "",
            BLOG_URL,
            f"**Music Assistant 2.11 is here** 🎉\n\n{WARNING}\n\n"
            f"Read all about it in our release blog: {BLOG_URL}",
        ),
        (
            "stable",
            "2.11.0",
            "",
            None,
            f"**Music Assistant 2.11 is here** 🎉\n\n{WARNING}\n\n"
            f"Read all about it in the release notes: {RELEASE_URL}2.11.0",
        ),
        (
            "beta",
            "2.12.0b1",
            ROLE_ID,
            None,
            f"<@&{ROLE_ID}>\n\n**The first beta of Music Assistant 2.12 is out!** 🧪\n\n"
            "Time to try what's coming next. Let us know what you find!\n\n"
            f"{WARNING}\n\n{RELEASE_URL}2.12.0b1",
        ),
        (
            "beta",
            "2.12.0b4",
            ROLE_ID,
            None,
            f"<@&{ROLE_ID}>\n\n**Music Assistant 2.12 beta 4 is out!** 🎉\n\n"
            "Some things to test this round:\n"
            "- Add LIFX Lights Sync plugin provider\n"
            "- Show a WiiM stereo pair as one player\n"
            "- Add share links (beta) for tracks\n\n"
            f"{WARNING}\n\n{RELEASE_URL}2.12.0b4",
        ),
        (
            "rc",
            "2.11.0rc1",
            ROLE_ID,
            None,
            f"<@&{ROLE_ID}>\n\n"
            "**Music Assistant 2.11 RC 1 is out: we're in the release candidate phase** 🐛\n\n"
            "Features are frozen, so from here on it's all about squashing as many bugs as we "
            "can before the release. Keep testing and let us know what you find!\n\n"
            f"{WARNING}\n\n{RELEASE_URL}2.11.0rc1",
        ),
        (
            "rc",
            "2.11.0rc3",
            ROLE_ID,
            None,
            f"<@&{ROLE_ID}>\n\n"
            "**Music Assistant 2.11 RC 3 is out** with more fixes. Keep testing! 🙏\n\n"
            f"{WARNING}\n\n{RELEASE_URL}2.11.0rc3",
        ),
    ],
)
def test_announcement_text(
    channel: str, version: str, role_id: str, blog_url: str | None, expected: str
) -> None:
    """Each release kind has its own text, with the important notes before the link."""
    release = parse_release(channel, version)
    assert release is not None

    assert build_announcement(release, NOTES, role_id=role_id, blog_url=blog_url) == expected


@pytest.mark.parametrize("version", ["2.11.0rc1", "2.11.0rc3"])
def test_rc_links_the_draft_blog_before_the_release(version: str) -> None:
    """Every rc links the draft release blog as a sneak peek, right before the release link."""
    release = parse_release("rc", version)
    assert release is not None

    paragraphs = build_announcement(release, NOTES, blog_url=BETA_BLOG_URL).split("\n\n")

    assert paragraphs[-2:] == [SNEAK_PEEK, f"{RELEASE_URL}{version}"]


def test_announcement_without_role_pings_nobody() -> None:
    """Without a beta testers role the ping line is left out."""
    release = parse_release("rc", "2.11.0rc3")
    assert release is not None

    assert build_announcement(release, NOTES) == (
        "**Music Assistant 2.11 RC 3 is out** with more fixes. Keep testing! 🙏\n\n"
        f"{WARNING}\n\n{RELEASE_URL}2.11.0rc3"
    )


def test_highlights_are_new_providers_then_features_without_credits() -> None:
    """Breaking changes, bug fixes and the mixed frontend list are no highlights."""
    assert highlights(NOTES) == [
        "Add LIFX Lights Sync plugin provider",
        "Show a WiiM stereo pair as one player",
        "Add share links (beta) for tracks",
    ]


@pytest.mark.parametrize(("count", "more_line"), [(5, None), (8, "…and 3 more")])
def test_beta_lists_at_most_five_highlights(count: int, more_line: str | None) -> None:
    """A beta lists five highlights and counts the ones it leaves out in their own paragraph."""
    features = "\n".join(f"- Feature {index} (by @dev in #{index})" for index in range(count))
    notes = f"### 🚀 Features and enhancements\n\n{features}\n"
    release = parse_release("beta", "2.12.0b4")
    assert release is not None

    paragraphs = build_announcement(release, notes).split("\n\n")

    bullets = "\n".join(f"- Feature {index}" for index in range(5))
    assert paragraphs[1:-1] == [
        f"Some things to test this round:\n{bullets}",
        *([more_line] if more_line else []),
    ]


def test_beta_without_highlights_says_it_is_mostly_fixes() -> None:
    """A beta without new providers or features has no list of things to test."""
    release = parse_release("beta", "2.12.0b4")
    assert release is not None

    assert build_announcement(release, FIXES_ONLY_NOTES) == (
        "**Music Assistant 2.12 beta 4 is out!** 🎉\n\n"
        f"Mostly fixes this round, keep testing! 🙏\n\n{RELEASE_URL}2.12.0b4"
    )


@pytest.mark.parametrize(
    ("notes", "expected"),
    [
        (NOTES, "Back up before you update.\nThe add-on moves to a new slug."),
        (FIXES_ONLY_NOTES, ""),
        ("## ⚠️ Important Notes\n\nRead this.\n\n## 📦 Stable Release\n", "Read this."),
    ],
)
def test_important_notes(notes: str, expected: str) -> None:
    """The important notes end at their separator or at the next section."""
    assert important_notes(notes) == expected


@pytest.mark.parametrize(
    ("feed", "line", "website", "expected"),
    [
        (FEED, "2.11", WEBSITE_URL, BLOG_URL),
        (FEED, "2.11", BETA_WEBSITE_URL, BETA_BLOG_URL),
        (
            FEED,
            "2.10",
            WEBSITE_URL,
            "https://www.music-assistant.io/blog/2026/08/26/music-assistant-2-10/",
        ),
        # matched by title when the link has another slug
        (
            FEED.replace("music-assistant-2-11/", "party-time/"),
            "2.11",
            WEBSITE_URL,
            "https://www.music-assistant.io/blog/2026/12/16/party-time/",
        ),
        # 2.1 never matches the 2.10 post
        (FEED, "2.1", WEBSITE_URL, None),
        (FEED, "2.12", WEBSITE_URL, None),
    ],
)
def test_blog_post_url(feed: str, line: str, website: str, expected: str | None) -> None:
    """The blog post of a release line is found by its link or title, on the given website."""
    assert blog_post_url(feed, line, website) == expected


def test_long_announcement_drops_highlights_before_notes() -> None:
    """A message over the Discord limit lists fewer highlights and keeps the notes whole."""
    features = "\n".join(f"- Feature {index} (by @dev in #{index})" for index in range(8))
    highlights_only = f"### 🚀 New Providers\n\n{features}\n"
    release = parse_release("beta", "2.12.0b4")
    assert release is not None
    full_length = len(build_announcement(release, highlights_only, role_id=ROLE_ID))
    # the notes paragraph adds "⚠️ " and a blank line; overflow the limit by a few characters
    long_notes = "x" * (MAX_MESSAGE_LENGTH - full_length - len("⚠️ \n\n") + 5)
    notes = f"## ⚠️ Important Notes\n\n{long_notes}\n\n---\n\n{highlights_only}"

    message = build_announcement(release, notes, role_id=ROLE_ID)

    assert len(message) <= MAX_MESSAGE_LENGTH
    assert f"- Feature 3\n\n…and 4 more\n\n⚠️ {long_notes}\n\n" in message
    assert message.endswith(f"{RELEASE_URL}2.12.0b4")


def test_announcement_shortens_notes_that_do_not_fit() -> None:
    """Important notes too long for Discord are cut, and the release link stays."""
    notes = "## ⚠️ Important Notes\n\n" + "Read this. " * 300 + "\n\n---\n"
    release = parse_release("stable", "2.10.16")
    assert release is not None

    message = build_announcement(release, notes)

    assert len(message) <= MAX_MESSAGE_LENGTH
    assert f"…\n\n{RELEASE_URL}2.10.16" in message


@pytest.mark.parametrize(
    ("role_id", "allowed_mentions"),
    [(ROLE_ID, {"parse": [], "roles": [ROLE_ID]}), ("", {"parse": []})],
)
def test_payload_only_allows_the_ping_of_its_role(
    role_id: str, allowed_mentions: dict[str, list[str]]
) -> None:
    """Discord resolves no mention in the message other than the pinged role."""
    assert announcement_payload("Hello @everyone", role_id) == {
        "content": "Hello @everyone",
        "allowed_mentions": allowed_mentions,
    }


def test_beta_is_posted_to_the_beta_webhook_with_a_ping(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    sent_requests: list[urllib.request.Request],
) -> None:
    """A beta goes to the beta channel and pings the beta testers."""
    monkeypatch.setenv("DISCORD_ANNOUNCEMENTS_WEBHOOK_URL", ANNOUNCEMENTS_WEBHOOK_URL)
    monkeypatch.setenv("DISCORD_BETA_WEBHOOK_URL", BETA_WEBHOOK_URL)
    monkeypatch.setenv("DISCORD_BETA_TESTERS_ROLE_ID", ROLE_ID)

    assert _run(monkeypatch, tmp_path, "--version", "2.12.0b4", "--channel", "beta") == 0

    (request,) = sent_requests
    assert request.full_url == f"{BETA_WEBHOOK_URL}?wait=true"
    assert request.get_method() == "POST"
    assert request.get_header("User-agent", "").startswith("DiscordBot (")
    assert request.get_header("Content-type") == "application/json"
    assert isinstance(request.data, bytes)
    payload = json.loads(request.data)
    assert payload["content"].startswith(f"<@&{ROLE_ID}>\n\n**Music Assistant 2.12 beta 4")
    assert payload["allowed_mentions"] == {"parse": [], "roles": [ROLE_ID]}


def test_stable_is_posted_to_the_announcements_webhook_without_a_ping(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    sent_requests: list[urllib.request.Request],
) -> None:
    """A stable release goes to the announcements channel and never pings the beta testers."""
    monkeypatch.setenv("DISCORD_ANNOUNCEMENTS_WEBHOOK_URL", ANNOUNCEMENTS_WEBHOOK_URL)
    monkeypatch.setenv("DISCORD_BETA_WEBHOOK_URL", BETA_WEBHOOK_URL)
    monkeypatch.setenv("DISCORD_BETA_TESTERS_ROLE_ID", ROLE_ID)

    assert _run(monkeypatch, tmp_path, "--version", "2.10.16", "--channel", "stable") == 0

    (request,) = sent_requests
    assert request.full_url == f"{ANNOUNCEMENTS_WEBHOOK_URL}?wait=true"
    assert isinstance(request.data, bytes)
    payload = json.loads(request.data)
    assert "<@&" not in payload["content"]
    assert payload["allowed_mentions"] == {"parse": []}


def test_nightly_posts_nothing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    sent_requests: list[urllib.request.Request],
) -> None:
    """A nightly run ends without an announcement, also without webhooks."""
    version = "2.12.0.dev2026120404"

    assert _run(monkeypatch, tmp_path, "--version", version, "--channel", "nightly") == 0
    assert sent_requests == []


def test_dry_run_prints_the_announcement_and_posts_nothing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    sent_requests: list[urllib.request.Request],
) -> None:
    """A dry run needs no webhook and shows where the message would go."""
    args = ("--version", "2.11.0rc3", "--channel", "rc", "--dry-run")

    assert _run(monkeypatch, tmp_path, *args) == 0

    assert [request.full_url for request in sent_requests] == [BETA_FEED_URL]
    assert capsys.readouterr().out == (
        "Discord channel: #beta\n\n"
        "**Music Assistant 2.11 RC 3 is out** with more fixes. Keep testing! 🙏\n\n"
        f"{WARNING}\n\n{SNEAK_PEEK}\n\n{RELEASE_URL}2.11.0rc3\n"
    )


@pytest.mark.parametrize("version", ["2.11.0rc1", "2.11.0rc3"])
@pytest.mark.parametrize("beta_feed", [FEED_WITHOUT_2_11, None])
def test_rc_without_draft_blog_post_leaves_the_sneak_peek_out(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    feeds: dict[str, str],
    sent_requests: list[urllib.request.Request],
    version: str,
    beta_feed: str | None,
) -> None:
    """An rc links no draft blog when the beta website has no post or cannot be reached."""
    del feeds[BETA_FEED_URL]
    if beta_feed is not None:
        feeds[BETA_FEED_URL] = beta_feed

    assert _run(monkeypatch, tmp_path, "--version", version, "--channel", "rc", "--dry-run") == 0

    assert [request.full_url for request in sent_requests] == [BETA_FEED_URL]
    output = capsys.readouterr().out
    assert "sneak peek" not in output
    assert output.endswith(f"{WARNING}\n\n{RELEASE_URL}{version}\n")


def test_stable_major_links_the_release_blog(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    sent_requests: list[urllib.request.Request],
) -> None:
    """A stable X.Y.0 release links its blog post from the blog feed."""
    args = ("--version", "2.11.0", "--channel", "stable", "--dry-run")

    assert _run(monkeypatch, tmp_path, *args) == 0

    assert [request.full_url for request in sent_requests] == [WEBSITE_FEED_URL]
    assert capsys.readouterr().out.endswith(f"Read all about it in our release blog: {BLOG_URL}\n")


@pytest.mark.parametrize("website_feed", [FEED_WITHOUT_2_11, None])
def test_stable_major_links_the_beta_blog_until_the_website_has_the_post(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    feeds: dict[str, str],
    sent_requests: list[urllib.request.Request],
    website_feed: str | None,
) -> None:
    """A stable X.Y.0 links the beta website's post when the main website lacks it."""
    del feeds[WEBSITE_FEED_URL]
    if website_feed is not None:
        feeds[WEBSITE_FEED_URL] = website_feed
    args = ("--version", "2.11.0", "--channel", "stable", "--dry-run")

    assert _run(monkeypatch, tmp_path, *args) == 0

    assert [request.full_url for request in sent_requests] == [WEBSITE_FEED_URL, BETA_FEED_URL]
    assert capsys.readouterr().out.endswith(
        f"Read all about it in our release blog: {BETA_BLOG_URL}\n"
    )


@pytest.mark.parametrize(
    "error", [urllib.error.URLError("timed out"), TimeoutError(), ValueError("bad feed")]
)
def test_stable_major_links_the_notes_when_the_blog_feed_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    error: Exception,
) -> None:
    """A blog feed that cannot be read never stops the announcement."""

    def urlopen(*_args: object, **_kwargs: object) -> io.BytesIO:
        raise error

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    args = ("--version", "2.11.0", "--channel", "stable", "--dry-run")

    assert _run(monkeypatch, tmp_path, *args) == 0

    assert capsys.readouterr().out.endswith(
        f"Read all about it in the release notes: {RELEASE_URL}2.11.0\n"
    )


def test_missing_webhook_fails_with_its_name(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    sent_requests: list[urllib.request.Request],
) -> None:
    """A release whose channel has no webhook fails and names the missing setting."""
    monkeypatch.setenv("DISCORD_ANNOUNCEMENTS_WEBHOOK_URL", ANNOUNCEMENTS_WEBHOOK_URL)

    assert _run(monkeypatch, tmp_path, "--version", "2.12.0b4", "--channel", "beta") == 1

    assert sent_requests == []
    assert "DISCORD_BETA_WEBHOOK_URL is not set" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("error", "reported"),
    [
        (
            urllib.error.HTTPError(
                f"{BETA_WEBHOOK_URL}?wait=true", 400, "Bad Request", Message(), None
            ),
            "HTTP 400",
        ),
        (urllib.error.URLError(f"unreachable {BETA_WEBHOOK_URL}"), "URLError"),
        (TimeoutError(), "TimeoutError"),
    ],
)
def test_failed_post_never_reveals_the_webhook(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    error: Exception,
    reported: str,
) -> None:
    """A failed post reports why without the webhook URL, which holds its token."""

    def urlopen(*_args: object, **_kwargs: object) -> io.BytesIO:
        raise error

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setenv("DISCORD_BETA_WEBHOOK_URL", BETA_WEBHOOK_URL)

    assert _run(monkeypatch, tmp_path, "--version", "2.12.0b4", "--channel", "beta") == 1

    output = capsys.readouterr()
    assert reported in output.err
    assert "beta-token" not in output.out + output.err


def test_claude_picks_the_beta_highlights(claude: FakeClaude) -> None:
    """Claude picks the highlights from the new providers, features and frontend changes."""
    picked = ["**Share links**: share a track", "**Live sources**: play a speaker's input"]
    claude.answer = json.dumps({"highlights": picked})
    release = parse_release("beta", "2.12.0b4")
    assert release is not None

    claude_text = write_with_claude(release, NOTES)

    assert claude_text == ClaudeText(highlights=tuple(picked), more_highlights=True)
    (request,) = claude.requests
    assert request["model"] == "claude-opus-5-5"
    assert request["betas"] == ["server-side-fallback-2026-07-01"]
    assert request["fallbacks"] == "default"
    assert request["output_config"]["effort"] == "low"
    assert request["output_config"]["format"]["schema"]["additionalProperties"] is False
    prompt = request["messages"][0]["content"]
    assert "<changes>\n🚀 New Providers:\n- Add LIFX Lights Sync plugin provider\n" in prompt
    assert "\n🎨 Frontend Changes:\n- Add a Live sources page\n</changes>" in prompt
    assert "Fix HEOS groups" not in prompt
    assert "Retire the local audio provider" not in prompt
    assert "@" not in prompt
    paragraphs = build_announcement(release, NOTES, claude_text=claude_text).split("\n\n")
    assert paragraphs[1:3] == [
        f"Some things to test this round:\n- {picked[0]}\n- {picked[1]}",
        "…and more",
    ]


def test_claude_highlights_of_every_change_need_no_more_line(claude: FakeClaude) -> None:
    """When Claude names as many highlights as there are changes, nothing more is left."""
    claude.answer = json.dumps({"highlights": [f"**Change {index}**: new" for index in range(4)]})
    release = parse_release("beta", "2.12.0b4")
    assert release is not None

    claude_text = write_with_claude(release, NOTES)

    assert claude_text is not None
    assert not claude_text.more_highlights
    assert "…and" not in build_announcement(release, NOTES, claude_text=claude_text)


@pytest.mark.parametrize(
    ("channel", "version", "title"),
    [
        ("stable", "2.10.16", "**Music Assistant 2.10.16** is out with another round of fixes 🛠️"),
        (
            "rc",
            "2.11.0rc3",
            "**Music Assistant 2.11 RC 3 is out** with more fixes. Keep testing! 🙏",
        ),
    ],
)
def test_claude_writes_the_summary(
    claude: FakeClaude, channel: str, version: str, title: str
) -> None:
    """Claude sums up a stable patch or later rc in a paragraph after the title."""
    summary = "HEOS groups stay in sync after a reconnect."
    claude.answer = json.dumps({"summary": summary})
    release = parse_release(channel, version)
    assert release is not None

    claude_text = write_with_claude(release, NOTES)

    assert claude_text == ClaudeText(summary=summary)
    assert (
        "\n🐛 Bugfixes:\n- Fix HEOS groups after a reconnect\n"
        in (claude.requests[0]["messages"][0]["content"])
    )
    assert build_announcement(release, NOTES, claude_text=claude_text) == (
        f"{title}\n\n{summary}\n\n{WARNING}\n\n{RELEASE_URL}{version}"
    )


@pytest.mark.parametrize(
    ("channel", "version", "notes"),
    [
        ("beta", "2.12.0b1", NOTES),
        ("rc", "2.11.0rc1", NOTES),
        ("stable", "2.11.0", NOTES),
        # nothing for Claude to pick from
        ("beta", "2.12.0b4", FIXES_ONLY_NOTES),
    ],
)
def test_claude_is_not_asked_without_a_text_to_write(
    claude: FakeClaude, channel: str, version: str, notes: str
) -> None:
    """A first beta, a first rc and a stable X.Y.0 keep their fixed texts without asking Claude."""
    release = parse_release(channel, version)
    assert release is not None

    assert write_with_claude(release, notes) is None
    assert claude.requests == []


def test_claude_finds_nothing_worth_testing(claude: FakeClaude) -> None:
    """An empty pick says the beta is mostly fixes instead of listing the skipped features."""
    claude.answer = json.dumps({"highlights": []})
    release = parse_release("beta", "2.12.0b4")
    assert release is not None

    claude_text = write_with_claude(release, NOTES)

    assert claude_text == ClaudeText(more_highlights=True)
    message = build_announcement(release, NOTES, claude_text=claude_text)
    assert NO_HIGHLIGHTS_TEXT in message
    assert HIGHLIGHTS_TEXT not in message
    assert "…and" not in message


@pytest.mark.parametrize(
    ("answer", "problem"),
    [
        ({"highlights": ["**A**: a"] * 6}, "has 6 texts"),
        ({"highlights": ["  "]}, "has an empty text"),
        ({"highlights": [3]}, "has no text"),
        ({"other": ["**A**: a"]}, "has no text"),
        ({"highlights": ["x" * 151]}, "has a text over 150 characters"),
        ({"highlights": ["**Docs**: see HTTPS://example.com"]}, "holds 'http'"),
        ({"highlights": ["**Docs**: see www.example.com"]}, "holds 'www.'"),
        ({"highlights": ["**Thanks**: to @everyone"]}, "holds '@'"),
        ({"highlights": ["**Bold**: <b>new</b>"]}, "holds '<'"),
        ({"highlights": ["**Arrow**: A -> B"]}, "holds '>'"),
        ({"highlights": ["**Two**: lines\nhere"]}, "holds '\\n'"),
    ],
)
def test_unusable_highlights_fall_back_to_the_fixed_text(
    claude: FakeClaude, capsys: pytest.CaptureFixture[str], answer: object, problem: str
) -> None:
    """Highlights that break a rule are replaced by the fixed text, which says why."""
    claude.answer = json.dumps(answer)
    release = parse_release("beta", "2.12.0b4")
    assert release is not None

    assert write_with_claude(release, NOTES) is None
    assert capsys.readouterr().err == f"Using the fixed text: Claude's highlights {problem}\n"


def test_long_summary_falls_back_to_the_fixed_text(
    claude: FakeClaude, capsys: pytest.CaptureFixture[str]
) -> None:
    """A summary over 300 characters is left out."""
    claude.answer = json.dumps({"summary": "x" * 301})
    release = parse_release("stable", "2.10.16")
    assert release is not None

    assert write_with_claude(release, NOTES) is None
    assert "Claude's summary has a text over 300 characters" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("answer", "stop_reason", "reason"),
    [
        ('{"summary": "Fixes."}', "refusal", "Claude stopped with refusal"),
        ('{"summary": "Fix', "max_tokens", "Claude stopped with max_tokens"),
        ("not json", "end_turn", "Claude's answer is no JSON object"),
        ('["Fixes."]', "end_turn", "Claude's answer is no JSON object"),
        (APIStatusError(529), "end_turn", "Claude answered HTTP 529"),
        (APITimeoutError(), "end_turn", "Claude failed: APITimeoutError"),
    ],
)
def test_failed_claude_answer_falls_back_to_the_fixed_text(
    claude: FakeClaude,
    capsys: pytest.CaptureFixture[str],
    answer: str | Exception,
    stop_reason: str,
    reason: str,
) -> None:
    """A refusal, a cut-off answer, invalid JSON or an SDK error leaves the fixed text."""
    claude.answer = answer
    claude.stop_reason = stop_reason
    release = parse_release("rc", "2.11.0rc3")
    assert release is not None

    assert write_with_claude(release, NOTES) is None
    assert capsys.readouterr().err == f"Using the fixed text: {reason}\n"


def test_claude_is_not_asked_without_credentials(
    monkeypatch: pytest.MonkeyPatch, claude: FakeClaude, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without an API key or a federation rule, Claude is never asked."""
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    release = parse_release("beta", "2.12.0b4")
    assert release is not None

    assert write_with_claude(release, NOTES) is None
    assert claude.requests == []
    assert capsys.readouterr().err == "Using the fixed text: no Claude credentials\n"


def test_claude_is_asked_with_workload_identity_federation(
    monkeypatch: pytest.MonkeyPatch, claude: FakeClaude
) -> None:
    """A federation rule counts as Claude credentials; the SDK finds the rest of it itself."""
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    monkeypatch.setenv("ANTHROPIC_FEDERATION_RULE_ID", "fdrl_test")
    claude.answer = json.dumps({"summary": "HEOS groups stay in sync."})
    release = parse_release("rc", "2.11.0rc3")
    assert release is not None

    assert write_with_claude(release, NOTES) == ClaudeText(summary="HEOS groups stay in sync.")


def test_claude_without_the_sdk_falls_back_to_the_fixed_text(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without the anthropic package the fixed texts are used."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setitem(sys.modules, "anthropic", None)
    release = parse_release("beta", "2.12.0b4")
    assert release is not None

    assert write_with_claude(release, NOTES) is None
    assert capsys.readouterr().err == (
        "Using the fixed text: the anthropic package is not installed\n"
    )


def test_dry_run_uses_what_claude_wrote(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    claude: FakeClaude,
    sent_requests: list[urllib.request.Request],
) -> None:
    """The announcement carries Claude's highlights when Claude answers."""
    claude.answer = json.dumps({"highlights": ["**Share links**: share a track"]})
    args = ("--version", "2.12.0b4", "--channel", "beta", "--dry-run")

    assert _run(monkeypatch, tmp_path, *args) == 0

    assert sent_requests == []
    assert (
        "Some things to test this round:\n- **Share links**: share a track\n\n…and more\n\n"
        in capsys.readouterr().out
    )


def _run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *args: str) -> int:
    notes_file = tmp_path / "notes.md"
    notes_file.write_text(NOTES, encoding="utf-8")
    argv = ["release_announcement.py", *args, "--notes-file", str(notes_file)]
    monkeypatch.setattr("sys.argv", argv)
    return main()
