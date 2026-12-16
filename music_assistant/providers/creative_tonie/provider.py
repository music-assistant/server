"""
The Creative Tonie plugin provider.

The app shows the Creative Tonies of the account in a view of its own: the library on the
left, a draft of the chapters of a tonie on the right. Every change (add, delete, rename, move)
only changes the draft; saving it uploads the new tracks and then sets the chapters in the
Tonie Cloud. Only tracks of the user's own files are uploaded (the same rule audio analysis
follows): audio of a streaming service is never written to disk. Changes of a draft or of a save are announced as PROVIDER_EVENT ({"event":
"updated", "tonie": <key>}), so every open view refetches.
"""

from __future__ import annotations

import asyncio
import secrets
import shutil
import tempfile
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from aiohttp import ClientError
from music_assistant_models.auth import Scope
from music_assistant_models.enums import ContentType, ImageType, MediaType, ProviderType
from music_assistant_models.errors import (
    InvalidDataError,
    LoginFailed,
    MediaNotFoundError,
    MusicAssistantError,
    ProviderUnavailableError,
)
from music_assistant_models.media_items import AudioFormat, BrowseFolder, MediaItemImage, Track

from music_assistant.constants import CONF_PASSWORD, CONF_USERNAME, FILESYSTEM_PROVIDER_DOMAINS
from music_assistant.controllers.webserver.helpers.auth_middleware import get_current_user
from music_assistant.helpers.audio import pcm_container_bit_depth
from music_assistant.helpers.ffmpeg import get_ffmpeg_stream
from music_assistant.helpers.provider_access import playback_sources_for
from music_assistant.models.music_provider import MusicProvider
from music_assistant.models.plugin import PluginProvider

from .constants import MAX_TEMPO, MAX_TITLE_LENGTH, OWNER, UPLOAD_BIT_RATE
from .tonie_cloud import Chapter, CreativeTonie, TonieAuthError, TonieCloud, TonieCloudError

if TYPE_CHECKING:
    from music_assistant_models.media_items import MediaItemType, ProviderMapping

THUMB_SIZE = 160
# how often, and how many times at most, the tonies are reloaded while the cloud converts
CONVERTING_CHECK_INTERVAL = 15
CONVERTING_CHECKS = 120
TONIE_IMAGE_SIZE = 256
# the exported MP3 is written in blocks of this size, not chunk by chunk
WRITE_BLOCK_SIZE = 1024 * 1024


@dataclass
class Draft:
    """The chapters a Creative Tonie should have, as the user edits them before saving."""

    entries: list[dict[str, Any]] = field(default_factory=list)
    version: int = 0
    dirty: bool = False
    # how much faster the new tracks are played, to fit them on the tonie
    tempo: float = 1.0
    # the chapters of the cloud the draft has seen; saving refuses a tonie with others
    known_ids: set[str] = field(default_factory=set)
    # who added each new entry (by entry key): it is exported from that user's music sources
    added_by: dict[str, str | None] = field(default_factory=dict)


@dataclass
class SaveJob:
    """Saving the draft of one Creative Tonie."""

    tonie_key: str
    entries: list[dict[str, Any]]
    known_ids: frozenset[str] = frozenset()
    added_by: dict[str, str | None] = field(default_factory=dict)
    # the uploaded file of each new entry, which its chapter will have (by entry key)
    files: dict[str, str] = field(default_factory=dict)
    # the new entries already appended to the tonie, with their chapter (by entry key)
    appended: dict[str, Chapter] = field(default_factory=dict)
    tempo: float = 1.0
    state: str = "queued"  # queued, running, done, failed
    step: str = ""
    done: int = 0
    total: int = 0
    error: str | None = None
    finished: float | None = None

    def to_dict(self) -> dict[str, Any]:
        """Return the job for the app."""
        return {
            "state": self.state,
            "step": self.step,
            "done": self.done,
            "total": self.total,
            "error": self.error,
        }


class DraftConflictError(InvalidDataError):
    """The app edited an outdated draft."""


class CreativeTonieProvider(PluginProvider):
    """Manages the Creative Tonies of one mytonies account."""

    cloud: TonieCloud
    _tonies: dict[str, CreativeTonie]
    _drafts: dict[str, Draft]
    _jobs: dict[str, SaveJob]
    _queue: asyncio.Queue[SaveJob]
    _active: str | None = None
    _worker: asyncio.Task[None] | None = None
    _converting_watch: asyncio.Task[None] | None = None

    async def handle_async_init(self) -> None:
        """Log in and load the Creative Tonies."""
        self.cloud = TonieCloud(
            self.mass.http_session,
            str(self.get_setup_value(CONF_USERNAME)),
            str(self.get_setup_value(CONF_PASSWORD)),
        )
        self._tonies = {}
        self._drafts = {}
        self._jobs = {}
        self._queue = asyncio.Queue()
        # while the cloud converts a new chapter it reports it (and the tonie) as empty: the
        # length it will have, by chapter id, until the cloud knows it
        self._expected_seconds: dict[str, float] = {}
        # counts the changes of a save to the cloud, so a reload from before is not taken
        self._cloud_writes = 0
        # the largest capacity seen per tonie, as present + remaining dips while converting
        self._capacity: dict[str, float] = {}
        self._unregister: list[Callable[[], None]] = []
        await self._refresh_tonies()

    async def loaded_in_mass(self) -> None:
        """Register the commands of the view and start the worker that saves the drafts."""
        for command, handler in (
            ("creative_tonie/tonies", self.get_tonies),
            ("creative_tonie/draft", self.get_draft),
            ("creative_tonie/draft/update", self.update_draft),
            ("creative_tonie/draft/add", self.add_to_draft),
            ("creative_tonie/draft/discard", self.discard_draft),
            ("creative_tonie/save", self.save_draft),
        ):
            # the tonies are part of the user's music, and saving uploads it: what adding
            # to the library takes
            self._unregister.append(
                self.mass.register_api_command(command, handler, required_scope=Scope.LIBRARY_WRITE)
            )
        self._worker = self.mass.create_task(self._run_jobs())
        self._watch_converting()

    async def unload(self, is_removed: bool = False) -> None:
        """Unregister the commands and stop the worker; a running save is cancelled."""
        for unregister in self._unregister:
            unregister()
        self._unregister.clear()
        for task in (self._worker, self._converting_watch):
            if task:
                task.cancel()
        await super().unload(is_removed)

    # --- commands ---

    async def get_tonies(self, refresh: bool = False) -> dict[str, Any]:
        """
        Return the Creative Tonies of the account and the last used one.

        With them come the music sources whose tracks the calling user can add: their own
        files.

        :param refresh: Load them from the Tonie Cloud again.
        """
        if refresh or not self._tonies:
            await self._refresh_tonies()
        allowed = playback_sources_for(self.mass, get_current_user()).usable
        sources = [
            provider.instance_id
            for provider in self.mass.get_providers(ProviderType.MUSIC)
            if provider.domain in FILESYSTEM_PROVIDER_DOMAINS
            and (allowed is None or provider.instance_id in allowed)
        ]
        return {
            "active": self._active,
            "tonies": [self._tonie_dict(t) for t in self._tonies.values()],
            "sources": sources,
        }

    async def get_draft(self, tonie_key: str) -> dict[str, Any]:
        """
        Return the draft of a Creative Tonie, and remember it as the last used one.

        :param tonie_key: The key of the tonie ("household/id").
        """
        self._tonie(tonie_key)
        self._active = tonie_key
        return self._draft_dict(tonie_key)

    async def update_draft(
        self,
        tonie_key: str,
        version: int,
        entries: list[dict[str, Any]],
        tempo: float | None = None,
    ) -> dict[str, Any]:
        """
        Take the draft as the app edited it: order, titles, removed entries and tempo.

        :param tonie_key: The key of the tonie.
        :param version: The version of the draft the edit is based on.
        :param entries: The entries of the draft (key and title), in their new order.
        :param tempo: How much faster the new tracks are played (1.0 to 1.15), unchanged
            when left out. The pitch stays the same.
        """
        tonie = self._tonie(tonie_key)
        self._refuse_while_saving(tonie)
        draft = self._sync_draft(tonie)
        if version != draft.version:
            raise DraftConflictError("The draft changed in the meantime")
        current = {e["key"]: e for e in draft.entries}
        result = []
        for raw in entries:
            # only known entries are taken, each once; of those only the title can be changed
            if not isinstance(raw, dict) or (entry := current.pop(raw.get("key"), None)) is None:
                continue
            title = str(raw.get("title") or entry["title"]).strip()[:MAX_TITLE_LENGTH]
            result.append({**entry, "title": title or entry["title"]})
        if tempo is not None:
            if not 1.0 <= tempo <= MAX_TEMPO:
                raise InvalidDataError(f"The tempo must be between 1.0 and {MAX_TEMPO}")
            draft.tempo = round(tempo, 2)
        draft.entries = result
        draft.dirty = result != [self._chapter_entry(c) for c in tonie.chapters]
        draft.version += 1
        self._signal(tonie_key)
        return self._draft_dict(tonie_key)

    async def add_to_draft(self, uris: list[str], tonie_key: str | None = None) -> dict[str, Any]:
        """
        Add the tracks of albums, playlists, artists or tracks to the draft of a tonie.

        Only tracks of the user's own files are added, from the music sources the calling user
        may use; the result counts the tracks that were left out because they only come from a
        streaming service.

        :param uris: The media items whose tracks are added.
        :param tonie_key: The tonie, the last used one when left out.
        """
        if tonie_key is None:
            if not self._tonies:
                await self._refresh_tonies()
            if self._active is None:
                raise InvalidDataError(
                    "This account has no Creative Tonie",
                    translation_key="no_tonies",
                    translation_owner=OWNER,
                )
            tonie_key = self._active
        draft = self._sync_draft(self._tonie(tonie_key))
        user = get_current_user()
        allowed = playback_sources_for(self.mass, user).usable
        new_entries = []
        skipped = 0
        for uri in uris:
            item = await self.mass.music.get_item_by_uri(uri)
            tracks = await self._resolve_tracks(item)
            own = []
            for track in tracks:
                # a playlist or an artist can have many tracks
                await asyncio.sleep(0)
                if self._own_file_mappings(track, allowed):
                    own.append(self._new_entry(track))
            skipped += len(tracks) - len(own)
            if tracks and not own:
                raise InvalidDataError(
                    f"{item.name} is not in your own files",
                    translation_key="no_own_files",
                    translation_args=[item.name],
                    translation_owner=OWNER,
                )
            if not own:
                raise InvalidDataError(
                    f"{item.name} has no playable tracks",
                    translation_key="no_tracks",
                    translation_args=[item.name],
                    translation_owner=OWNER,
                )
            new_entries += own
        # the draft may have been discarded (a new one made) while the tracks were looked up
        draft = self._sync_draft(self._tonie(tonie_key))
        draft.entries += new_entries
        draft.added_by.update({e["key"]: user.user_id if user else None for e in new_entries})
        draft.dirty = True
        draft.version += 1
        self._active = tonie_key
        self._signal(tonie_key)
        return {**self._draft_dict(tonie_key), "added": len(new_entries), "skipped": skipped}

    async def discard_draft(self, tonie_key: str) -> dict[str, Any]:
        """
        Drop the changes of a draft and load the chapters of the tonie again.

        :param tonie_key: The key of the tonie.
        """
        self._refuse_while_saving(self._tonie(tonie_key))
        self._drafts.pop(tonie_key, None)
        await self._refresh_tonies()
        self._signal(tonie_key)
        return self._draft_dict(tonie_key)

    async def save_draft(self, tonie_key: str) -> dict[str, Any]:
        """
        Queue the draft of a tonie to be saved to the Tonie Cloud.

        :param tonie_key: The key of the tonie.
        """
        tonie = self._tonie(tonie_key)
        self._refuse_while_saving(tonie)
        draft = self._sync_draft(tonie)
        seconds = self._draft_seconds(draft)
        capacity = self._capacity_seconds(tonie)
        if seconds > capacity:
            raise InvalidDataError(
                f"{tonie.name}: {round(seconds / 60)} min do not fit into "
                f"{round(capacity / 60)} min",
                translation_key="too_long",
                translation_args=[tonie.name, round(seconds / 60), round(capacity / 60)],
                translation_owner=OWNER,
            )
        max_chapters = tonie.chapters_present + tonie.chapters_remaining
        if len(draft.entries) > max_chapters:
            raise InvalidDataError(
                f"{tonie.name}: {len(draft.entries)} chapters, at most {max_chapters}",
                translation_key="too_many_chapters",
                translation_args=[tonie.name, len(draft.entries), max_chapters],
                translation_owner=OWNER,
            )
        job = SaveJob(
            tonie_key=tonie_key,
            entries=[dict(e) for e in draft.entries],
            known_ids=frozenset(draft.known_ids),
            added_by={e["key"]: draft.added_by.get(e["key"]) for e in draft.entries},
            tempo=draft.tempo,
        )
        job.total = sum(1 for e in job.entries if e["type"] == "new")
        self._jobs[tonie_key] = job
        self._queue.put_nowait(job)
        self._signal(tonie_key)
        return self._draft_dict(tonie_key)

    # --- tonies and drafts ---

    async def _refresh_tonies(self) -> list[CreativeTonie]:
        """Load the Creative Tonies from the cloud and bring clean drafts up to date."""
        writes = self._cloud_writes
        try:
            tonies = await self.cloud.get_creative_tonies()
        except TonieAuthError as err:
            raise LoginFailed(str(err)) from err
        except (TonieCloudError, ClientError, TimeoutError) as err:
            raise ProviderUnavailableError(
                str(err), translation_key="cloud_unreachable", translation_owner=OWNER
            ) from err
        if writes != self._cloud_writes:
            # a save changed a tonie while loading: the answer may be from before; the
            # save reloads afterwards
            return list(self._tonies.values())
        self._tonies = {t.key: t for t in tonies}
        for tonie in tonies:
            self._sync_draft(tonie)
        if self._active not in self._tonies:
            self._active = tonies[0].key if tonies else None
        return tonies

    def _sync_draft(self, tonie: CreativeTonie) -> Draft:
        """Return the draft of a tonie, rebuilt from the cloud unless the user changed it."""
        draft = self._drafts.setdefault(tonie.key, Draft())
        chapters = {c.id: c for c in tonie.chapters}
        if not draft.dirty:
            new_entries = [self._chapter_entry(c) for c in tonie.chapters]
            draft.known_ids = set(chapters)
            if _layout(new_entries) != _layout(draft.entries):
                draft.version += 1
            draft.entries = new_entries
            return draft
        # a changed draft keeps its order; only the facts of the cloud are updated, and
        # chapters added elsewhere (mytonies app) come at the end. Only that changes the
        # version: the length or conversion of a chapter does not refuse an edit of the app.
        changed = False
        kept = []
        for entry in draft.entries:
            if entry["type"] == "chapter":
                chapter = chapters.get(entry["id"])
                if chapter is None:
                    # deleted elsewhere (mytonies app)
                    changed = True
                    continue
                facts = {
                    "seconds": self._chapter_seconds(chapter),
                    "transcoding": chapter.transcoding,
                }
                if (entry["seconds"], entry["transcoding"]) != tuple(facts.values()):
                    kept.append({**entry, **facts})
                    continue
            kept.append(entry)
        for chapter in tonie.chapters:
            if chapter.id not in draft.known_ids:
                kept.append(self._chapter_entry(chapter))
                draft.known_ids.add(chapter.id)
                changed = True
        if changed:
            draft.version += 1
        draft.entries = kept
        return draft

    def _tonie(self, key: str) -> CreativeTonie:
        if (tonie := self._tonies.get(key)) is None:
            msg = f"Unknown Creative Tonie {key}"
            raise MediaNotFoundError(msg)
        return tonie

    def _refuse_while_saving(self, tonie: CreativeTonie) -> None:
        """Raise while a save of the tonie is queued or running: it saves a copy of the draft."""
        if (job := self._jobs.get(tonie.key)) and job.state in ("queued", "running"):
            raise InvalidDataError(
                f"{tonie.name} is being saved",
                translation_key="saving",
                translation_args=[tonie.name],
                translation_owner=OWNER,
            )

    def _tonie_dict(self, tonie: CreativeTonie) -> dict[str, Any]:
        job = self._jobs.get(tonie.key)
        image = None
        if tonie.image_url:
            image = self.mass.metadata.get_image_url(
                MediaItemImage(
                    type=ImageType.THUMB,
                    path=tonie.image_url,
                    provider="http",
                    remotely_accessible=True,
                ),
                size=TONIE_IMAGE_SIZE,
            )
        return {
            "key": tonie.key,
            "name": tonie.name,
            "image": image,
            "seconds_present": self._present_seconds(tonie),
            "seconds_max": self._capacity_seconds(tonie),
            # the part of seconds_present the cloud is still converting
            "seconds_converting": sum(
                self._chapter_seconds(c) for c in tonie.chapters if c.transcoding
            ),
            "chapters_max": tonie.chapters_present + tonie.chapters_remaining,
            "transcoding": tonie.transcoding,
            "dirty": self._drafts.get(tonie.key, Draft()).dirty,
            "job": job.to_dict() if job else None,
        }

    def _draft_dict(self, key: str) -> dict[str, Any]:
        tonie = self._tonie(key)
        draft = self._sync_draft(tonie)
        job = self._jobs.get(key)
        return {
            "tonie": key,
            "version": draft.version,
            "dirty": draft.dirty,
            "tempo": draft.tempo,
            "max_tempo": MAX_TEMPO,
            "entries": draft.entries,
            "job": job.to_dict() if job else None,
        }

    def _draft_seconds(self, draft: Draft) -> float:
        """Return how long the draft plays once saved, with the new tracks at its tempo."""
        return sum(
            float(e["seconds"]) / draft.tempo if e["type"] == "new" else float(e["seconds"])
            for e in draft.entries
        )

    def _chapter_seconds(self, chapter: Chapter) -> float:
        """Return the length of a chapter, the expected one while the cloud converts it."""
        if chapter.seconds > 0:
            if not chapter.transcoding:
                self._expected_seconds.pop(chapter.id, None)
            return chapter.seconds
        return self._expected_seconds.get(chapter.id, 0.0)

    def _present_seconds(self, tonie: CreativeTonie) -> float:
        """Return how long the chapters of a tonie play, counting those being converted."""
        chapters = sum(self._chapter_seconds(c) for c in tonie.chapters)
        # the chapters are up to date right after a change, the total of the cloud only a
        # while later; it is only needed for a chapter converting at an unknown length (one
        # uploaded with the mytonies app)
        unknown = any(c.transcoding and not self._chapter_seconds(c) for c in tonie.chapters)
        return max(chapters, tonie.seconds_present) if unknown else chapters

    def _capacity_seconds(self, tonie: CreativeTonie) -> float:
        """Return how much a tonie holds, in seconds."""
        capacity = max(
            self._capacity.get(tonie.key, 0.0), tonie.seconds_present + tonie.seconds_remaining
        )
        self._capacity[tonie.key] = capacity
        return capacity

    def _chapter_entry(self, chapter: Chapter) -> dict[str, Any]:
        return {
            "key": "c" + chapter.id,
            "type": "chapter",
            "id": chapter.id,
            "title": chapter.title,
            "sub": "",
            "seconds": self._chapter_seconds(chapter),
            "image": None,
            "transcoding": chapter.transcoding,
        }

    def _new_entry(self, track: Track) -> dict[str, Any]:
        image = None
        if track.image is not None:
            image = self.mass.metadata.get_image_url(track.image, size=THUMB_SIZE)
        return {
            "key": "n" + secrets.token_hex(6),
            "type": "new",
            "uri": track.uri,
            "title": track.name[:MAX_TITLE_LENGTH],
            "sub": track.artist_str,
            "seconds": track.duration or 0,
            "image": image,
            "transcoding": False,
        }

    async def _resolve_tracks(self, item: MediaItemType | BrowseFolder) -> list[Track]:
        """Return the available tracks of an album, playlist, artist or track."""
        if isinstance(item, BrowseFolder):
            return []
        tracks = await self.mass.player_queues.get_tracks_for_playback(item)
        return [t for t in tracks if t.available]

    def _own_file_mappings(self, track: Track, allowed: list[str] | None) -> list[ProviderMapping]:
        """
        Return the mappings of a track on the user's own files.

        :param track: The track.
        :param allowed: The music sources the user may use, None for all of them.
        """
        return [
            m
            for m in track.provider_mappings
            if m.available
            and m.provider_domain in FILESYSTEM_PROVIDER_DOMAINS
            and (allowed is None or m.provider_instance in allowed)
        ]

    async def _usable_sources(self, user_id: str | None) -> list[str] | None:
        """Return the music sources a user may use (None for all), the home's for no user."""
        if user_id is None:
            return playback_sources_for(self.mass, None).usable
        if (user := await self.mass.webserver.auth.get_user(user_id)) is None:
            # removed or disabled since adding the track
            return []
        return playback_sources_for(self.mass, user).usable

    def _signal(self, tonie_key: str) -> None:
        """Tell the open views that a draft or a save of a tonie changed."""
        self.signal_provider_event({"event": "updated", "tonie": tonie_key})

    # --- saving ---

    async def _run_jobs(self) -> None:
        """Run the queued saves, one at a time."""
        while True:
            job = await self._queue.get()
            job.state = "running"
            self._signal(job.tonie_key)
            later: list[dict[str, Any]] = []
            try:
                saved = await self._save(job)
            except asyncio.CancelledError:
                # the plugin unloads: no reload and no conversion watch after this
                job.state, job.error = "failed", "cancelled"
                job.finished = time.time()
                raise
            except Exception as err:
                self.logger.exception("Saving %s failed", job.tonie_key)
                job.state, job.error = "failed", str(err) or type(err).__name__
            else:
                job.state = "done"
                # the draft is on the tonie now: it is rebuilt from the saved chapters (the
                # reload below may fail), keeping only what was added while saving
                self._tonies[job.tonie_key] = saved
                if (draft := self._drafts.get(job.tonie_key)) is not None:
                    job_keys = {e["key"] for e in job.entries}
                    # only tracks: chapters a reload brought in meanwhile come with the reload
                    later = [
                        e for e in draft.entries if e["type"] == "new" and e["key"] not in job_keys
                    ]
                    draft.entries, draft.dirty = [], False
                    draft.added_by = {e["key"]: draft.added_by.get(e["key"]) for e in later}
                    draft.version += 1
                    if not later:
                        draft.tempo = 1.0
                    self._sync_draft(saved)
            job.finished = time.time()
            job.step = ""
            try:
                await self._refresh_tonies()
            except MusicAssistantError as err:
                self.logger.warning("Could not reload the tonies: %s", err)
            except Exception:
                # the worker keeps running whatever the reload ran into
                self.logger.exception("Could not reload the tonies")
            if job.state == "failed":
                self._take_in_appended(job)
            if later and (draft := self._drafts.get(job.tonie_key)) is not None:
                draft.entries = [*draft.entries, *later]
                draft.dirty = True
                draft.version += 1
            self._signal(job.tonie_key)
            self._watch_converting()

    def _take_in_appended(self, job: SaveJob) -> None:
        """
        Turn the tracks a failed save did append into chapters of the draft.

        Saving again then keeps them instead of uploading them a second time. A track whose
        append went through without being noted (the reload after it failed) is found by its
        uploaded file in the tonies reloaded after the save.

        :param job: The failed save.
        """
        if (tonie := self._tonies.get(job.tonie_key)) is not None:
            by_file = {c.file: c for c in tonie.chapters if c.file}
            seconds = {e["key"]: e["seconds"] for e in job.entries if e["type"] == "new"}
            for key, file_id in job.files.items():
                if key not in job.appended and (chapter := by_file.get(file_id)) is not None:
                    job.appended[key] = chapter
                    self._expected_seconds[chapter.id] = seconds[key] / job.tempo
        if not job.appended or (draft := self._drafts.get(job.tonie_key)) is None:
            return
        ids = {chapter.id for chapter in job.appended.values()}
        entries = []
        for entry in draft.entries:
            if entry["type"] == "chapter" and entry["id"] in ids:
                # brought in by a reload while saving; the track's entry takes its place
                continue
            if (chapter := job.appended.get(entry["key"])) is not None:
                entries.append({**self._chapter_entry(chapter), "title": entry["title"]})
            else:
                entries.append(entry)
        draft.entries = entries
        draft.known_ids |= ids
        draft.version += 1

    def _watch_converting(self) -> None:
        """Follow the cloud while it converts new chapters, unless that runs already."""
        if self._converting_watch is None or self._converting_watch.done():
            self._converting_watch = self.mass.create_task(self._follow_converting())

    async def _follow_converting(self) -> None:
        """Reload the tonies until the cloud has converted every chapter, and tell the views."""
        for _ in range(CONVERTING_CHECKS):
            if not any(
                t.transcoding or any(c.transcoding for c in t.chapters)
                for t in self._tonies.values()
            ):
                return
            await asyncio.sleep(CONVERTING_CHECK_INTERVAL)
            try:
                await self._refresh_tonies()
            except MusicAssistantError as err:
                self.logger.debug("Could not reload the tonies: %s", err)
                continue
            except Exception:
                self.logger.exception("Could not reload the tonies")
                continue
            for key in self._tonies:
                self._signal(key)

    async def _save(self, job: SaveJob) -> CreativeTonie:
        """
        Make the chapters of the tonie match the saved draft, and return the tonie as saved.

        1. convert and upload the new tracks (the tonie does not change yet)
        2. set the kept chapters (deletes, renames, order) - this frees the space
        3. append the new chapters, finding each by its id
        4. put everything in the order of the draft
        """
        entries = job.entries
        new_entries = [e for e in entries if e["type"] == "new"]
        await self._current_tonie(job)
        tmp = Path(await asyncio.to_thread(tempfile.mkdtemp, dir=self.mass.cache_path))
        try:
            for index, entry in enumerate(new_entries):
                job.step = entry["title"]
                self._signal(job.tonie_key)
                path = tmp / f"{index:03d}.mp3"
                track = await self.mass.music.get_item_by_uri(entry["uri"])
                if not isinstance(track, Track):
                    msg = f"{entry['title']} is no track"
                    raise MusicAssistantError(msg)
                allowed = await self._usable_sources(job.added_by.get(entry["key"]))
                await self._export_track(track, path, job.tempo, allowed)
                job.files[entry["key"]] = await self.cloud.upload_file(path, "audio/mpeg")
                await asyncio.to_thread(path.unlink)
                job.done = index + 1
        finally:
            await asyncio.to_thread(shutil.rmtree, tmp, ignore_errors=True)

        job.step = "chapters"
        self._signal(job.tonie_key)
        tonie = await self._current_tonie(job)
        chapters = {c.id: c for c in tonie.chapters}
        kept = [
            {**chapters[e["id"]].raw, "title": e["title"]}
            for e in entries
            if e["type"] == "chapter"
        ]
        if kept != [c.raw for c in tonie.chapters]:
            await self._write(self.cloud.set_chapters(tonie, kept))
        if not new_entries:
            return replace(tonie, chapters=[Chapter.from_dict(c) for c in kept])
        present = {c["id"] for c in kept}
        for entry in new_entries:
            await self._write(
                self.cloud.add_chapter(tonie, job.files[entry["key"]], entry["title"])
            )
            tonie = await self.cloud.get_creative_tonie(job.tonie_key)
            self._record_appended(job, entry, tonie, present)
        # the new chapters were appended: put them where the draft has them
        # each chapter as the last reload has it, not as it was right after its append
        by_id = {c.id: c for c in tonie.chapters}
        wanted = [
            by_id[e["id"] if e["type"] == "chapter" else job.appended[e["key"]].id] for e in entries
        ]
        if [c.id for c in wanted] != [c.id for c in tonie.chapters]:
            await self._write(self.cloud.set_chapters(tonie, [c.raw for c in wanted]))
        return replace(tonie, chapters=wanted)

    def _record_appended(
        self, job: SaveJob, entry: dict[str, Any], tonie: CreativeTonie, present: set[str]
    ) -> None:
        """
        Note the chapter a new entry became, and stop when another chapter came with it.

        Setting the chapters afterwards would delete a chapter added elsewhere (the mytonies
        app) in the meantime.

        :param job: The save.
        :param entry: The new entry just appended.
        :param tonie: The tonie right after the append.
        :param present: The ids of the chapters the tonie had before; the new one is added.
        """
        added = [c for c in tonie.chapters if c.id not in present]
        # ours has the uploaded file; failing that, the title tells it from one from elsewhere
        mine = [c for c in added if c.file == job.files[entry["key"]]]
        if not mine:
            mine = [c for c in added if c.title == entry["title"]] if len(added) > 1 else added
        if len(mine) == 1:
            job.appended[entry["key"]] = mine[0]
            present.add(mine[0].id)
            self._expected_seconds[mine[0].id] = entry["seconds"] / job.tempo
        if len(added) != 1:
            msg = f"Changed elsewhere in the meantime (while adding {entry['title']}), save again"
            raise MusicAssistantError(msg)

    async def _write(self, change: Awaitable[None]) -> None:
        """Change a tonie in the cloud; a reload that overlaps it is not taken in."""
        self._cloud_writes += 1
        try:
            await change
        finally:
            self._cloud_writes += 1

    async def _current_tonie(self, job: SaveJob) -> CreativeTonie:
        """
        Return the tonie as the cloud has it now, if it still fits the saved draft.

        Setting the chapters replaces all of them, so a chapter the draft has not seen (added
        in the mytonies app in the meantime) would be deleted, and one deleted there can not
        be kept: the save stops instead.

        :param job: The save.
        """
        tonie = await self.cloud.get_creative_tonie(job.tonie_key)
        ids = {c.id for c in tonie.chapters}
        missing = [e["title"] for e in job.entries if e["type"] == "chapter" and e["id"] not in ids]
        unseen = [c.title for c in tonie.chapters if c.id not in job.known_ids]
        if missing or unseen:
            changes = [f"missing: {', '.join(missing)}"] if missing else []
            changes += [f"new: {', '.join(unseen)}"] if unseen else []
            msg = f"Changed elsewhere in the meantime ({'; '.join(changes)}), save again"
            raise MusicAssistantError(msg)
        return tonie

    async def _export_track(
        self, track: Track, target: Path, tempo: float, allowed: list[str] | None
    ) -> None:
        """
        Write a track of the user's own files as MP3 file, played `tempo` times as fast.

        :param track: The track.
        :param target: The MP3 file to write.
        :param tempo: How much faster the track is played.
        :param allowed: The music sources the user who added the track may use, None for all.
        """
        candidates = self.mass.streams.audio.get_stream_candidates(
            self._own_file_mappings(track, allowed), allowed
        )
        if not candidates:
            msg = f"{track.name} is not in your own files"
            raise MusicAssistantError(msg)
        last_error: Exception | None = None
        for mapping, provider in candidates:
            if not isinstance(provider, MusicProvider):
                continue
            try:
                streamdetails = await provider.get_stream_details(mapping.item_id, MediaType.TRACK)
            except MusicAssistantError as err:
                last_error = err
                continue
            src = streamdetails.audio_format
            pcm_format = AudioFormat(
                content_type=ContentType.from_bit_depth(src.bit_depth),
                sample_rate=src.sample_rate,
                bit_depth=pcm_container_bit_depth(src.bit_depth),
                channels=src.channels,
            )
            file = await asyncio.to_thread(target.open, "wb")
            buffer = bytearray()
            try:
                async for chunk in get_ffmpeg_stream(
                    audio_input=self.mass.streams.audio.get_media_stream(
                        streamdetails=streamdetails, pcm_format=pcm_format
                    ),
                    input_format=pcm_format,
                    output_format=AudioFormat(content_type=ContentType.MP3),
                    filter_params=[f"atempo={tempo}"] if tempo != 1.0 else None,
                    extra_output_args=["-b:a", UPLOAD_BIT_RATE, "-ar", "44100"],
                ):
                    buffer += chunk
                    if len(buffer) >= WRITE_BLOCK_SIZE:
                        await asyncio.to_thread(file.write, bytes(buffer))
                        buffer.clear()
                if buffer:
                    await asyncio.to_thread(file.write, bytes(buffer))
            finally:
                await asyncio.to_thread(file.close)
            if (await asyncio.to_thread(target.stat)).st_size == 0:
                last_error = MusicAssistantError(f"{track.name}: no audio from {provider.name}")
                continue
            return
        msg = f"Could not read {track.name}: {last_error}"
        raise MusicAssistantError(msg)


def _layout(entries: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """Return what the user edits of the entries of a draft: their order and titles."""
    return [(e["key"], e["title"]) for e in entries]
