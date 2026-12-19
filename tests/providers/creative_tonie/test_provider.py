"""Tests for the Creative Tonie provider: drafts, the own-files rule and saving."""

from __future__ import annotations

import asyncio
import copy
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from music_assistant_models.errors import InvalidDataError
from music_assistant_models.media_items import Track

from music_assistant.helpers.provider_access import PlaybackSources
from music_assistant.providers.creative_tonie import provider as provider_module
from music_assistant.providers.creative_tonie.provider import (
    CreativeTonieProvider,
    DraftConflictError,
    SaveJob,
)
from music_assistant.providers.creative_tonie.tonie_cloud import CreativeTonie, TonieCloudError

KEY = "h1/t1"


@pytest.fixture(autouse=True)
def usable_sources(monkeypatch: pytest.MonkeyPatch) -> dict[str | None, list[str] | None]:
    """Return the music sources each user id may use (missing: all), and patch them in."""
    usable: dict[str | None, list[str] | None] = {}

    def sources_for(_mass: Any, user: Any) -> PlaybackSources:
        return PlaybackSources(usable.get(user.user_id if user else None), [])

    monkeypatch.setattr(provider_module, "playback_sources_for", sources_for)
    monkeypatch.setattr(provider_module, "get_current_user", lambda: None)
    return usable


def _act_as(monkeypatch: pytest.MonkeyPatch, user_id: str) -> None:
    """Make the commands run as the given user."""
    monkeypatch.setattr(
        provider_module, "get_current_user", lambda: SimpleNamespace(user_id=user_id)
    )


def _chapter(
    chapter_id: str, title: str, seconds: float, transcoding: bool = False
) -> dict[str, Any]:
    return {
        "id": chapter_id,
        "title": title,
        "file": f"file-{chapter_id}",
        "seconds": seconds,
        "transcoding": transcoding,
    }


def _tonie_raw(chapters: list[dict[str, Any]], max_seconds: float = 5400) -> dict[str, Any]:
    present = sum(c["seconds"] for c in chapters)
    return {
        "id": "t1",
        "householdId": "h1",
        "name": "Lion",
        "imageUrl": None,
        "secondsPresent": present,
        "secondsRemaining": max_seconds - present,
        "chaptersPresent": len(chapters),
        "chaptersRemaining": 99 - len(chapters),
        "transcoding": any(c["transcoding"] for c in chapters),
        "chapters": chapters,
    }


class FakeCloud:
    """Holds one tonie in memory and records what the provider did to it."""

    def __init__(self, chapters: list[dict[str, Any]], max_seconds: float = 5400) -> None:
        """Start with the given chapters."""
        self.raw = _tonie_raw(chapters, max_seconds)
        self.max_seconds = max_seconds
        self.calls: list[tuple[Any, ...]] = []
        self._next_id = 100

    def tonie(self) -> CreativeTonie:
        """Return the tonie as the cloud would send it now."""
        return CreativeTonie.from_dict(copy.deepcopy(self.raw))

    async def get_creative_tonies(self) -> list[CreativeTonie]:
        """Return the only tonie."""
        return [self.tonie()]

    async def get_creative_tonie(self, key: str) -> CreativeTonie:
        """Return the tonie."""
        assert key == KEY
        return self.tonie()

    async def upload_file(self, path: Path, content_type: str) -> str:
        """Accept a file."""
        self.calls.append(("upload", path.name))
        return f"upload-{path.name}"

    async def set_chapters(self, tonie: CreativeTonie, chapters: list[dict[str, Any]]) -> None:
        """Replace the chapters."""
        self.calls.append(("set", [c["title"] for c in chapters]))
        self.raw = _tonie_raw(copy.deepcopy(chapters), self.max_seconds)

    async def add_chapter(self, tonie: CreativeTonie, file_id: str, title: str) -> None:
        """Append a chapter that is still being converted, as the cloud does."""
        self.calls.append(("add", title))
        self._next_id += 1
        chapter = {**_chapter(f"c{self._next_id}", title, 0, True), "file": file_id}
        chapters = [*self.raw["chapters"], chapter]
        self.raw = _tonie_raw(chapters, self.max_seconds)


def _mapping(domain: str) -> SimpleNamespace:
    return SimpleNamespace(available=True, provider_domain=domain, provider_instance=domain)


def _track(name: str, seconds: float, *domains: str) -> SimpleNamespace:
    return SimpleNamespace(
        uri=f"library://track/{name}",
        name=name,
        artist_str="Artist",
        duration=seconds,
        image=None,
        available=True,
        provider_mappings=[_mapping(d) for d in domains],
    )


def _item(uri: str) -> MagicMock:
    """Stand in for the media item of a uri."""
    item = MagicMock(spec=Track)
    item.name = uri.rsplit("/", 1)[-1]
    item.uri = uri
    return item


async def _provider(
    cloud: FakeCloud, tracks: list[SimpleNamespace] | None = None, cache: Path | None = None
) -> Any:
    """Build a provider without the base __init__, logged in to the fake cloud."""
    prov = CreativeTonieProvider.__new__(CreativeTonieProvider)
    prov.mass = MagicMock()
    prov.mass.cache_path = str(cache)
    prov.mass.music.get_item_by_uri = AsyncMock(side_effect=_item)
    prov.mass.player_queues.get_tracks_for_playback = AsyncMock(return_value=tracks or [])
    prov.mass.webserver.auth.get_user = AsyncMock(
        side_effect=lambda uid: SimpleNamespace(user_id=uid)
    )
    prov.logger = MagicMock()
    prov.get_setup_value = MagicMock(return_value="x")  # type: ignore[method-assign]
    prov.signal_provider_event = MagicMock()  # type: ignore[method-assign, misc]
    with patch.object(provider_module, "TonieCloud", return_value=cloud):
        await prov.handle_async_init()
    return prov


def _fake_export() -> AsyncMock:
    """Stand in for the ffmpeg export: write a small file where the MP3 should go."""
    return AsyncMock(side_effect=lambda _track, path, _tempo, _allowed: path.write_bytes(b"mp3"))


async def _save(prov: Any) -> SaveJob:
    """Run the save of the tonie in place of the worker."""
    await prov.save_draft(KEY)
    job: SaveJob = prov._queue.get_nowait()
    await prov._save(job)
    return job


async def _work(prov: Any) -> SaveJob:
    """Let the worker run the queued save, and return it once the worker is done with it."""
    job: SaveJob = prov._jobs[KEY]
    # the worker starts the conversion watch as the last step of each save
    finished = asyncio.Event()
    with patch.object(prov, "_watch_converting", side_effect=finished.set):
        worker = asyncio.create_task(prov._run_jobs())
        try:
            await asyncio.wait_for(finished.wait(), 10)
        finally:
            worker.cancel()
    return job


def _add_chapter_elsewhere(cloud: FakeCloud, chapter_id: str, title: str) -> None:
    """Add a chapter to the tonie the way the mytonies app would."""
    chapters = [*cloud.raw["chapters"], _chapter(chapter_id, title, 50)]
    cloud.raw = _tonie_raw(chapters, cloud.max_seconds)


async def test_draft_follows_the_chapters_of_the_tonie() -> None:
    """A clean draft lists the chapters the cloud reports."""
    prov = await _provider(
        FakeCloud([_chapter("c1", "Lullaby", 100), _chapter("c2", "Story", 200)])
    )

    draft = await prov.get_draft(KEY)

    assert [e["title"] for e in draft["entries"]] == ["Lullaby", "Story"]
    assert draft["dirty"] is False
    tonies = await prov.get_tonies()
    assert tonies["active"] == KEY
    assert tonies["tonies"][0]["seconds_present"] == 300
    assert tonies["tonies"][0]["seconds_max"] == 5400


async def test_update_reorders_renames_and_removes() -> None:
    """The app sends the entries in their new order; left out ones are removed."""
    prov = await _provider(
        FakeCloud([_chapter("c1", "Lullaby", 100), _chapter("c2", "Story", 200)])
    )
    draft = await prov.get_draft(KEY)

    draft = await prov.update_draft(
        KEY, draft["version"], [{"key": "cc2", "title": "  Bedtime story  "}]
    )

    assert [(e["id"], e["title"]) for e in draft["entries"]] == [("c2", "Bedtime story")]
    assert draft["dirty"] is True
    prov.signal_provider_event.assert_called_with({"event": "updated", "tonie": KEY})


async def test_update_on_an_old_version_is_refused() -> None:
    """Two open views can not overwrite each other."""
    prov = await _provider(FakeCloud([_chapter("c1", "Lullaby", 100)]))
    draft = await prov.get_draft(KEY)
    await prov.update_draft(KEY, draft["version"], [])

    with pytest.raises(DraftConflictError):
        await prov.update_draft(KEY, draft["version"], [])


@pytest.mark.parametrize("tempo", [0.9, 1.2])
async def test_tempo_out_of_range_is_refused(tempo: float) -> None:
    """The tempo stays between 1.0 and MAX_TEMPO."""
    prov = await _provider(FakeCloud([]))
    draft = await prov.get_draft(KEY)

    with pytest.raises(InvalidDataError):
        await prov.update_draft(KEY, draft["version"], [], tempo=tempo)


async def test_only_tracks_of_own_files_are_added() -> None:
    """Tracks that only come from a streaming service are left out and counted."""
    tracks = [
        _track("own", 180, "filesystem_local"),
        _track("both", 200, "spotify", "filesystem_local"),
        _track("streamed", 240, "spotify"),
    ]
    prov = await _provider(FakeCloud([]), tracks)

    result = await prov.add_to_draft(["library://album/1"], KEY)

    assert [e["title"] for e in result["entries"]] == ["own", "both"]
    assert (result["added"], result["skipped"]) == (2, 1)
    assert result["dirty"] is True


async def test_an_item_without_own_files_is_refused() -> None:
    """Adding an album that only a streaming service has fails with no_own_files."""
    prov = await _provider(FakeCloud([]), [_track("streamed", 240, "spotify")])

    with pytest.raises(InvalidDataError) as raised:
        await prov.add_to_draft(["library://album/1"], KEY)

    assert raised.value.translation_key == "no_own_files"


async def test_new_tracks_go_to_the_end() -> None:
    """Added tracks come after the chapters already on the tonie."""
    cloud = FakeCloud([_chapter("c1", "Lullaby", 100), _chapter("c2", "Story", 200)])
    prov = await _provider(cloud, [_track("own", 180, "filesystem_local")])

    result = await prov.add_to_draft(["library://track/own"], KEY)

    assert [e["title"] for e in result["entries"]] == ["Lullaby", "Story", "own"]


async def test_save_refuses_a_draft_that_does_not_fit() -> None:
    """A draft longer than the tonie holds is not saved."""
    prov = await _provider(
        FakeCloud([_chapter("c1", "Lullaby", 100)], max_seconds=300),
        [_track("long", 400, "filesystem_local")],
    )
    await prov.add_to_draft(["library://track/long"], KEY)

    with pytest.raises(InvalidDataError) as raised:
        await prov.save_draft(KEY)

    assert raised.value.translation_key == "too_long"


async def test_tempo_makes_a_draft_fit() -> None:
    """New tracks count at the tempo of the draft."""
    prov = await _provider(FakeCloud([], max_seconds=300), [_track("a", 330, "filesystem_local")])
    draft = await prov.add_to_draft(["library://track/a"], KEY)
    await prov.update_draft(KEY, draft["version"], draft["entries"], tempo=1.1)

    await prov.save_draft(KEY)

    assert prov._jobs[KEY].tempo == 1.1


async def test_save_uploads_then_sets_the_chapters_in_draft_order(tmp_path: Path) -> None:
    """New tracks are uploaded first, removals and renames come before the new chapters."""
    cloud = FakeCloud([_chapter("c1", "Lullaby", 100), _chapter("c2", "Story", 200)])
    prov = await _provider(cloud, [_track("own", 180, "filesystem_local")], tmp_path)
    draft = await prov.add_to_draft(["library://track/own"], KEY)
    _lullaby, story, own = draft["entries"]
    entries = [own, {**story, "title": "Bedtime story"}]
    await prov.update_draft(KEY, draft["version"], entries)

    with patch.object(prov, "_export_track", _fake_export()) as export:
        job = await _save(prov)

    export.assert_awaited_once()
    assert (job.done, job.total) == (1, 1)
    assert cloud.calls == [
        ("upload", "000.mp3"),
        ("set", ["Bedtime story"]),
        ("add", "own"),
        ("set", ["own", "Bedtime story"]),
    ]


async def test_new_chapters_count_while_the_cloud_converts_them(tmp_path: Path) -> None:
    """The cloud reports a new chapter as empty; the provider counts its expected length."""
    cloud = FakeCloud([])
    prov = await _provider(cloud, [_track("own", 220, "filesystem_local")], tmp_path)
    draft = await prov.add_to_draft(["library://track/own"], KEY)
    await prov.update_draft(KEY, draft["version"], draft["entries"], tempo=1.1)

    with patch.object(prov, "_export_track", _fake_export()):
        await _save(prov)
    tonie = (await prov.get_tonies(refresh=True))["tonies"][0]

    assert tonie["transcoding"] is True
    assert tonie["seconds_present"] == pytest.approx(200)
    assert tonie["seconds_converting"] == pytest.approx(200)


async def test_a_changed_draft_drops_chapters_deleted_elsewhere() -> None:
    """A chapter removed in the mytonies app disappears from a changed draft too."""
    cloud = FakeCloud([_chapter("c1", "Lullaby", 100), _chapter("c2", "Story", 200)])
    prov = await _provider(cloud, [_track("own", 180, "filesystem_local")])
    await prov.add_to_draft(["library://track/own"], KEY)
    cloud.raw = _tonie_raw([_chapter("c2", "Story", 200)])

    await prov.get_tonies(refresh=True)
    draft = await prov.get_draft(KEY)

    assert [e["title"] for e in draft["entries"]] == ["Story", "own"]
    assert draft["dirty"] is True


async def test_a_chapter_added_elsewhere_joins_a_changed_draft() -> None:
    """A chapter added in the mytonies app comes at the end of a draft with changes."""
    cloud = FakeCloud([_chapter("c1", "Lullaby", 100)])
    prov = await _provider(cloud)
    draft = await prov.get_draft(KEY)
    await prov.update_draft(KEY, draft["version"], [{**draft["entries"][0], "title": "Sleep"}])

    _add_chapter_elsewhere(cloud, "c9", "From the app")
    await prov.get_tonies(refresh=True)
    draft = await prov.get_draft(KEY)

    assert [e["title"] for e in draft["entries"]] == ["Sleep", "From the app"]
    assert draft["dirty"] is True


async def test_save_stops_when_the_tonie_has_a_chapter_the_draft_never_saw(
    tmp_path: Path,
) -> None:
    """Saving would delete a chapter added after the draft was saved, so it stops instead."""
    cloud = FakeCloud([_chapter("c1", "Lullaby", 100)])
    prov = await _provider(cloud, [_track("own", 180, "filesystem_local")], tmp_path)
    await prov.add_to_draft(["library://track/own"], KEY)
    await prov.save_draft(KEY)
    _add_chapter_elsewhere(cloud, "c9", "From the app")

    with patch.object(prov, "_export_track", _fake_export()) as export:
        job = await _work(prov)

    assert job.state == "failed"
    assert job.error is not None
    assert "From the app" in job.error
    export.assert_not_awaited()
    assert cloud.calls == []
    draft = await prov.get_draft(KEY)
    assert [(e["type"], e["title"]) for e in draft["entries"]] == [
        ("chapter", "Lullaby"),
        ("new", "own"),
        ("chapter", "From the app"),
    ]


async def test_worker_keeps_tracks_added_while_saving(tmp_path: Path) -> None:
    """After a save the draft is the tonie again, plus what was added in the meantime."""
    cloud = FakeCloud([_chapter("c1", "Lullaby", 100)])
    prov = await _provider(cloud, [_track("own", 180, "filesystem_local")], tmp_path)
    await prov.add_to_draft(["library://track/own"], KEY)
    await prov.save_draft(KEY)

    async def export_and_add(_track: Any, path: Path, _tempo: float, _allowed: Any) -> None:
        path.write_bytes(b"mp3")
        await prov.add_to_draft(["library://track/own"], KEY)

    with patch.object(prov, "_export_track", AsyncMock(side_effect=export_and_add)):
        job = await _work(prov)

    assert job.state == "done"
    draft = await prov.get_draft(KEY)
    assert [(e["type"], e["title"]) for e in draft["entries"]] == [
        ("chapter", "Lullaby"),
        ("chapter", "own"),
        ("new", "own"),
    ]
    assert draft["dirty"] is True


async def test_worker_keeps_the_draft_when_saving_fails(tmp_path: Path) -> None:
    """A failed save leaves the tonie and the draft as they were."""
    cloud = FakeCloud([_chapter("c1", "Lullaby", 100)])
    prov = await _provider(cloud, [_track("own", 180, "filesystem_local")], tmp_path)
    await prov.add_to_draft(["library://track/own"], KEY)
    await prov.save_draft(KEY)

    failing = AsyncMock(side_effect=RuntimeError("ffmpeg failed"))
    with patch.object(prov, "_export_track", failing):
        job = await _work(prov)

    assert (job.state, job.error) == ("failed", "ffmpeg failed")
    assert cloud.calls == []
    draft = await prov.get_draft(KEY)
    assert [e["type"] for e in draft["entries"]] == ["chapter", "new"]
    assert draft["dirty"] is True


async def test_worker_finishes_a_save_when_the_reload_fails(tmp_path: Path) -> None:
    """A save that went through stays done when the tonies can not be reloaded after it."""
    cloud = FakeCloud([_chapter("c1", "Lullaby", 100)])
    prov = await _provider(cloud, [_track("own", 180, "filesystem_local")], tmp_path)
    await prov.add_to_draft(["library://track/own"], KEY)
    await prov.save_draft(KEY)
    cloud.get_creative_tonies = AsyncMock(  # type: ignore[method-assign]
        side_effect=TonieCloudError("down")
    )

    with patch.object(prov, "_export_track", _fake_export()):
        job = await _work(prov)

    assert job.state == "done"
    assert ("add", "own") in cloud.calls
    prov.logger.warning.assert_called_once()
    # the draft is the tonie as saved, so the next save neither uploads nor deletes anything
    draft = await prov.get_draft(KEY)
    assert [(e["type"], e["title"]) for e in draft["entries"]] == [
        ("chapter", "Lullaby"),
        ("chapter", "own"),
    ]
    assert draft["dirty"] is False
    assert prov._drafts[KEY].known_ids == {c["id"] for c in cloud.raw["chapters"]}


async def test_unloading_cancels_a_save_without_work_after_it(tmp_path: Path) -> None:
    """A save cancelled by unloading neither reloads the tonies nor starts a watch."""
    cloud = FakeCloud([_chapter("c1", "Lullaby", 100)])
    prov = await _provider(cloud, [_track("own", 180, "filesystem_local")], tmp_path)
    await prov.add_to_draft(["library://track/own"], KEY)
    await prov.save_draft(KEY)
    exporting = asyncio.Event()

    async def export_forever(_track: Any, _path: Path, _tempo: float, _allowed: Any) -> None:
        exporting.set()
        await asyncio.Event().wait()

    reload = AsyncMock(wraps=cloud.get_creative_tonies)
    cloud.get_creative_tonies = reload  # type: ignore[method-assign]
    with patch.object(prov, "_export_track", AsyncMock(side_effect=export_forever)):
        worker = asyncio.create_task(prov._run_jobs())
        await asyncio.wait_for(exporting.wait(), 1)
        prov.mass.create_task.reset_mock()
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker

    job = prov._jobs[KEY]
    assert (job.state, job.error) == ("failed", "cancelled")
    reload.assert_not_awaited()
    prov.mass.create_task.assert_not_called()
    assert cloud.calls == []


async def test_tracks_only_on_sources_the_user_may_not_use_are_left_out(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    usable_sources: dict[str | None, list[str] | None],
) -> None:
    """A track on another user's private source is left out; saving uses the adder's sources."""
    usable_sources["anna"] = ["filesystem_local"]
    _act_as(monkeypatch, "anna")
    cloud = FakeCloud([])
    tracks = [
        _track("shared", 180, "filesystem_local", "filesystem_smb"),
        _track("private", 180, "filesystem_smb"),
    ]
    prov = await _provider(cloud, tracks, tmp_path)

    draft = await prov.add_to_draft(["library://playlist/mixed"], KEY)
    assert [e["title"] for e in draft["entries"]] == ["shared"]
    assert draft["skipped"] == 1

    with patch.object(prov, "_export_track", _fake_export()) as export:
        await _save(prov)
    export.assert_awaited_once()
    assert export.await_args_list[0].args[3] == ["filesystem_local"]


async def test_the_tonies_come_with_the_own_file_sources_of_the_user(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    usable_sources: dict[str | None, list[str] | None],
) -> None:
    """The library of the view lists only the sources whose tracks the user can add."""
    prov = await _provider(FakeCloud([]), cache=tmp_path)
    prov.mass.get_providers = MagicMock(
        return_value=[
            SimpleNamespace(instance_id="mine", domain="filesystem_local"),
            SimpleNamespace(instance_id="theirs", domain="filesystem_local"),
            SimpleNamespace(instance_id="spotify", domain="spotify"),
        ]
    )
    assert (await prov.get_tonies())["sources"] == ["mine", "theirs"]

    usable_sources["user"] = ["mine", "spotify"]
    _act_as(monkeypatch, "user")
    assert (await prov.get_tonies())["sources"] == ["mine"]


async def test_an_item_only_on_another_users_source_is_refused(
    monkeypatch: pytest.MonkeyPatch, usable_sources: dict[str | None, list[str] | None]
) -> None:
    """An item whose own-file tracks are all on sources the user may not use is refused."""
    usable_sources["anna"] = ["filesystem_local"]
    _act_as(monkeypatch, "anna")
    prov = await _provider(FakeCloud([]), [_track("private", 180, "filesystem_smb")])

    with pytest.raises(InvalidDataError) as raised:
        await prov.add_to_draft(["library://track/private"], KEY)

    assert raised.value.translation_key == "no_own_files"


async def test_the_draft_can_only_grow_while_saving(tmp_path: Path) -> None:
    """Edits and discarding wait for the save, as it saves a copy; adding tracks works."""
    cloud = FakeCloud([_chapter("c1", "Lullaby", 100)])
    prov = await _provider(cloud, [_track("own", 180, "filesystem_local")], tmp_path)
    draft = await prov.add_to_draft(["library://track/own"], KEY)
    await prov.save_draft(KEY)

    for refused in (
        prov.update_draft(KEY, draft["version"], draft["entries"][::-1]),
        prov.discard_draft(KEY),
        prov.save_draft(KEY),
    ):
        with pytest.raises(InvalidDataError) as raised:
            await refused
        assert raised.value.translation_key == "saving"
    draft = await prov.add_to_draft(["library://track/own"], KEY)
    assert draft["added"] == 1


def _append_hook(cloud: FakeCloud, after: Any) -> None:
    """Run `after(count)` behind each append of the fake cloud (count starts at 1)."""
    add = cloud.add_chapter
    count = 0

    async def add_and_more(tonie: CreativeTonie, file_id: str, title: str) -> None:
        nonlocal count
        count += 1
        await add(tonie, file_id, title)
        await after(count)

    cloud.add_chapter = add_and_more  # type: ignore[method-assign]


async def test_a_chapter_added_elsewhere_while_appending_stops_the_save(tmp_path: Path) -> None:
    """The save stops instead of deleting it, and a second save uploads only what is left."""
    cloud = FakeCloud([_chapter("c1", "Lullaby", 100)])
    tracks = [_track("one", 180, "filesystem_local"), _track("two", 180, "filesystem_local")]
    prov = await _provider(cloud, tracks, tmp_path)
    await prov.add_to_draft(["library://album/both"], KEY)
    await prov.save_draft(KEY)

    async def from_the_app(count: int) -> None:
        if count == 1:
            _add_chapter_elsewhere(cloud, "c9", "From the app")

    _append_hook(cloud, from_the_app)
    with patch.object(prov, "_export_track", _fake_export()):
        job = await _work(prov)

    assert job.state == "failed"
    assert [c["title"] for c in cloud.raw["chapters"]] == ["Lullaby", "one", "From the app"]
    draft = await prov.get_draft(KEY)
    assert [(e["type"], e["title"]) for e in draft["entries"]] == [
        ("chapter", "Lullaby"),
        ("chapter", "one"),
        ("new", "two"),
        ("chapter", "From the app"),
    ]

    cloud.calls.clear()
    await prov.save_draft(KEY)
    with patch.object(prov, "_export_track", _fake_export()):
        job = await _work(prov)
    assert job.state == "done"
    assert [c for c in cloud.calls if c[0] == "upload"] == [("upload", "000.mp3")]
    assert [c["title"] for c in cloud.raw["chapters"]] == [
        "Lullaby",
        "one",
        "two",
        "From the app",
    ]


async def test_a_failed_append_keeps_the_appended_tracks_as_chapters(tmp_path: Path) -> None:
    """Tracks appended before the failure are chapters of the draft, not uploaded again."""
    cloud = FakeCloud([])
    tracks = [_track("one", 180, "filesystem_local"), _track("two", 180, "filesystem_local")]
    prov = await _provider(cloud, tracks, tmp_path)
    await prov.add_to_draft(["library://album/both"], KEY)
    await prov.save_draft(KEY)
    add = cloud.add_chapter

    async def fail_second(tonie: CreativeTonie, file_id: str, title: str) -> None:
        if title == "two":
            raise TonieCloudError("down")
        await add(tonie, file_id, title)

    cloud.add_chapter = fail_second  # type: ignore[method-assign]
    with patch.object(prov, "_export_track", _fake_export()):
        job = await _work(prov)

    assert job.state == "failed"
    draft = await prov.get_draft(KEY)
    assert [(e["type"], e["title"]) for e in draft["entries"]] == [
        ("chapter", "one"),
        ("new", "two"),
    ]


async def test_an_append_whose_reload_failed_is_found_by_its_file(tmp_path: Path) -> None:
    """A track appended right before a failed reload is a chapter of the draft afterwards."""
    cloud = FakeCloud([_chapter("c1", "Lullaby", 100)])
    tracks = [_track("one", 180, "filesystem_local"), _track("two", 180, "filesystem_local")]
    prov = await _provider(cloud, tracks, tmp_path)
    await prov.add_to_draft(["library://album/both"], KEY)
    await prov.save_draft(KEY)
    get_tonie = cloud.get_creative_tonie

    async def down_after_the_first_append(key: str) -> CreativeTonie:
        if ("add", "one") in cloud.calls and ("add", "two") not in cloud.calls:
            cloud.get_creative_tonie = get_tonie  # type: ignore[method-assign]
            raise TonieCloudError("down")
        return await get_tonie(key)

    cloud.get_creative_tonie = down_after_the_first_append  # type: ignore[method-assign]
    with patch.object(prov, "_export_track", _fake_export()):
        job = await _work(prov)

    assert job.state == "failed"
    assert [c["title"] for c in cloud.raw["chapters"]] == ["Lullaby", "one"]
    draft = await prov.get_draft(KEY)
    assert [(e["type"], e["title"]) for e in draft["entries"]] == [
        ("chapter", "Lullaby"),
        ("chapter", "one"),
        ("new", "two"),
    ]
    assert draft["entries"][1]["seconds"] == 180

    cloud.calls.clear()
    await prov.save_draft(KEY)
    with patch.object(prov, "_export_track", _fake_export()):
        job = await _work(prov)
    assert job.state == "done"
    assert [c for c in cloud.calls if c[0] in ("upload", "add")] == [
        ("upload", "000.mp3"),
        ("add", "two"),
    ]
    assert [c["title"] for c in cloud.raw["chapters"]] == ["Lullaby", "one", "two"]


async def test_an_entry_sent_twice_is_taken_once() -> None:
    """A key twice in an edit of the app does not put the track twice in the draft."""
    cloud = FakeCloud([_chapter("c1", "Lullaby", 100)])
    prov = await _provider(cloud, [_track("own", 180, "filesystem_local")])
    draft = await prov.add_to_draft(["library://track/own"], KEY)
    new = draft["entries"][1]["key"]

    draft = await prov.update_draft(
        KEY, draft["version"], [{"key": new}, {"key": "cc1"}, {"key": new}]
    )

    assert [e["key"] for e in draft["entries"]] == [new, "cc1"]


async def test_the_conversion_of_a_chapter_refuses_no_edit() -> None:
    """Only a change of the chapters themselves changes the version, not their facts."""
    cloud = FakeCloud([_chapter("c1", "Lullaby", 0, True), _chapter("c2", "Story", 200)])
    prov = await _provider(cloud)
    draft = await prov.get_draft(KEY)

    cloud.raw["chapters"][0].update(seconds=100, transcoding=False)
    await prov._refresh_tonies()
    draft = await prov.update_draft(KEY, draft["version"], draft["entries"][::-1])

    assert [e["key"] for e in draft["entries"]] == ["cc2", "cc1"]
    # and in a changed draft
    cloud.raw["chapters"][1].update(seconds=210)
    await prov._refresh_tonies()
    draft = await prov.update_draft(KEY, draft["version"], draft["entries"][::-1])
    assert [e["key"] for e in draft["entries"]] == ["cc1", "cc2"]
    assert draft["entries"][1]["seconds"] == 210


async def test_a_reload_that_overlaps_a_save_is_not_taken_in() -> None:
    """An answer of the cloud from before a change of a save does not undo it."""
    cloud = FakeCloud([_chapter("c1", "Lullaby", 100)])
    prov = await _provider(cloud)
    stale = cloud.tonie()
    load = cloud.get_creative_tonies

    async def load_while_saving() -> list[CreativeTonie]:
        await prov._write(cloud.add_chapter(stale, "file-n", "New"))
        return [stale]

    cloud.get_creative_tonies = load_while_saving  # type: ignore[method-assign]
    await prov._refresh_tonies()
    cloud.get_creative_tonies = load  # type: ignore[method-assign]

    assert prov._tonies[KEY].chapters == stale.chapters  # unchanged from before
    await prov._refresh_tonies()
    assert [c.title for c in prov._tonies[KEY].chapters] == ["Lullaby", "New"]


async def test_tracks_added_while_the_draft_is_discarded_are_kept(tmp_path: Path) -> None:
    """Tracks looked up while the draft is discarded land in the new draft."""
    cloud = FakeCloud([_chapter("c1", "Lullaby", 100)])
    prov = await _provider(cloud, [_track("own", 180, "filesystem_local")], tmp_path)
    lookup = prov.mass.player_queues.get_tracks_for_playback

    async def discard_meanwhile(*args: Any, **kwargs: Any) -> Any:
        await prov.discard_draft(KEY)
        return await lookup(*args, **kwargs)

    prov.mass.player_queues.get_tracks_for_playback = discard_meanwhile
    draft = await prov.add_to_draft(["library://album/own"], KEY)

    assert draft["added"] == 1
    assert [e["type"] for e in (await prov.get_draft(KEY))["entries"]] == ["chapter", "new"]


async def test_the_saved_chapters_are_the_ones_of_the_last_reload(tmp_path: Path) -> None:
    """The order is set with each chapter as the cloud has it last, not right after its append."""
    cloud = FakeCloud([_chapter("c1", "Lullaby", 100)])
    tracks = [_track("one", 180, "filesystem_local"), _track("two", 180, "filesystem_local")]
    prov = await _provider(cloud, tracks, tmp_path)
    draft = await prov.add_to_draft(["library://album/both"], KEY)
    # the new tracks before the chapter: the order is set after the appends
    await prov.update_draft(KEY, draft["version"], [*draft["entries"][1:], draft["entries"][0]])
    await prov.save_draft(KEY)

    async def converted(_count: int) -> None:
        # the cloud converts each appended chapter by the next reload
        for chapter in cloud.raw["chapters"][:-1]:
            chapter["transcoding"] = False

    _append_hook(cloud, converted)
    with patch.object(prov, "_export_track", _fake_export()):
        job = await _work(prov)

    assert job.state == "done"
    assert [c["title"] for c in cloud.raw["chapters"]] == ["one", "two", "Lullaby"]
    assert cloud.raw["chapters"][0]["transcoding"] is False


async def test_the_worker_keeps_running_after_an_unexpected_reload_error(tmp_path: Path) -> None:
    """Whatever the reload after a save runs into, the next save still runs."""
    cloud = FakeCloud([_chapter("c1", "Lullaby", 100)])
    prov = await _provider(cloud, [_track("own", 180, "filesystem_local")], tmp_path)
    await prov.add_to_draft(["library://track/own"], KEY)
    await prov.save_draft(KEY)
    cloud.get_creative_tonies = AsyncMock(  # type: ignore[method-assign]
        side_effect=RuntimeError("odd answer")
    )
    done = [asyncio.Event(), asyncio.Event()]

    def watched() -> None:
        # the worker starts the conversion watch as the last step of each save
        next(event for event in done if not event.is_set()).set()

    with (
        patch.object(prov, "_export_track", _fake_export()),
        patch.object(prov, "_watch_converting", side_effect=watched),
    ):
        worker = asyncio.create_task(prov._run_jobs())
        try:
            await asyncio.wait_for(done[0].wait(), 10)
            await prov.add_to_draft(["library://track/own"], KEY)
            await prov.save_draft(KEY)
            await asyncio.wait_for(done[1].wait(), 10)
        finally:
            worker.cancel()

    assert prov._jobs[KEY].state == "done"
    prov.logger.exception.assert_called()


async def test_chapters_reloaded_while_appending_are_not_doubled(tmp_path: Path) -> None:
    """A reload during the appends (the conversion watch) leaves no chapter twice."""
    cloud = FakeCloud([_chapter("c1", "Lullaby", 100)])
    tracks = [_track("one", 180, "filesystem_local"), _track("two", 180, "filesystem_local")]
    prov = await _provider(cloud, tracks, tmp_path)
    await prov.add_to_draft(["library://album/both"], KEY)
    await prov.save_draft(KEY)

    async def reload(_count: int) -> None:
        await prov._refresh_tonies()

    _append_hook(cloud, reload)
    with patch.object(prov, "_export_track", _fake_export()):
        job = await _work(prov)

    assert job.state == "done"
    draft = await prov.get_draft(KEY)
    assert [(e["type"], e["title"]) for e in draft["entries"]] == [
        ("chapter", "Lullaby"),
        ("chapter", "one"),
        ("chapter", "two"),
    ]
    assert draft["dirty"] is False
