"""Tests for which Cast players get FLAC as an HLS stream, and which as a plain one."""

from __future__ import annotations

from dataclasses import replace
from functools import partial
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from music_assistant_models.enums import ContentType, MediaType, PlaybackState
from music_assistant_models.player import PlayerMedia
from pychromecast.const import CAST_TYPE_AUDIO, CAST_TYPE_GROUP

from music_assistant.constants import CONF_SAMPLE_RATES
from music_assistant.models.player_protocol import Delivery
from music_assistant.providers.chromecast.constants import MASS_APP_ID
from music_assistant.providers.chromecast.player import ChromecastPlayer
from music_assistant.providers.chromecast.provider import ChromecastProvider
from tests.providers.chromecast.test_hls import _player
from tests.providers.chromecast.test_media_status_updates import _media_status

GOOGLE = "Google Inc."
SAMSUNG = "Samsung"
LG = "LG Electronics"

HLS_ONLY = (Delivery.HLS,)
# no FLAC goes out as a file, so a player that takes files gets it as a stream
PLAIN = (Delivery.FILE, Delivery.STREAM)

MEDIA = PlayerMedia(uri="library://track/1", media_type=MediaType.TRACK, duration=198)


@pytest.mark.parametrize(
    ("manufacturer", "deliveries", "flac_pairs"),
    [
        (GOOGLE, HLS_ONLY, [(44100, 16), (48000, 16)]),
        (SAMSUNG, HLS_ONLY, [(44100, 16), (48000, 24)]),
        ("Samsung Electronics Co., Ltd.", HLS_ONLY, [(44100, 16), (48000, 24)]),
        (LG, PLAIN, [(44100, 16), (48000, 24), (96000, 24)]),
        ("Unknown manufacturer", PLAIN, [(44100, 16), (48000, 24), (96000, 24)]),
    ],
)
def test_only_a_receiver_known_to_play_it_gets_flac_as_hls(
    manufacturer: str, deliveries: tuple[Delivery, ...], flac_pairs: list[tuple[int, int]]
) -> None:
    """Any other receiver gets a plain stream, in the bit depths and rates of its setting."""
    player = _player("Speaker", CAST_TYPE_AUDIO, manufacturer)
    _select_rates(player, ["44100||16", "48000||24", "96000||24"])

    assert player.deliveries_for(ContentType.FLAC) == deliveries
    assert player.get_supported_sample_rates(ContentType.FLAC) == flac_pairs


@pytest.mark.parametrize("model_name", ["Chromecast Audio", "Google Nest Hub"])
@pytest.mark.parametrize(
    ("selected", "deliveries", "flac_pairs"),
    [
        (["44100||16", "48000||16"], HLS_ONLY, [(44100, 16), (48000, 16)]),
        (["44100||16"], HLS_ONLY, [(44100, 16)]),
        (["44100||16", "48000||24"], PLAIN, [(44100, 16), (48000, 24)]),
        (["44100||16", "96000||16"], PLAIN, [(44100, 16), (96000, 16)]),
        (["48000||16", "192000||24"], PLAIN, [(48000, 16), (192000, 24)]),
    ],
)
def test_a_model_known_to_play_it_gets_hires_flac_as_a_plain_stream(
    model_name: str,
    selected: list[str],
    deliveries: tuple[Delivery, ...],
    flac_pairs: list[tuple[int, int]],
) -> None:
    """A pair above 16 bit or 48 kHz makes it a plain stream, in the pairs that are selected."""
    player = _player(model_name, CAST_TYPE_AUDIO, GOOGLE)
    _select_rates(player, selected)

    assert player.deliveries_for(ContentType.FLAC) == deliveries
    assert player.get_supported_sample_rates(ContentType.FLAC) == flac_pairs


@pytest.mark.parametrize("is_stereo_pair", [False, True])
def test_a_group_of_a_model_that_streams_hires_flac_keeps_hls(is_stereo_pair: bool) -> None:
    """Neither the setting of a group nor that of its members makes it a plain stream."""
    member = _player("Chromecast Audio", CAST_TYPE_AUDIO, GOOGLE)
    group = _group([member])
    group.cast_info.model_name = "Chromecast Audio"
    group.cast_info.is_multichannel_group = is_stereo_pair
    for player in (member, group):
        _select_rates(player, ["48000||16", "96000||24"])

    assert group.deliveries_for(ContentType.FLAC) == HLS_ONLY
    assert group.get_supported_sample_rates(ContentType.FLAC) == [(48000, 16)]


def test_a_group_of_samsung_speakers_gets_flac_in_16_bit() -> None:
    """Only a single Samsung device gets FLAC over HLS in 24 bit."""
    group = _group([_player("HW-LS60D", CAST_TYPE_AUDIO, SAMSUNG) for _ in range(2)])
    _select_rates(group, ["44100||24", "48000||24"])

    assert group.deliveries_for(ContentType.FLAC) == HLS_ONLY
    assert group.get_supported_sample_rates(ContentType.FLAC) == [(44100, 16), (48000, 16)]


@pytest.mark.parametrize(
    ("brands", "deliveries"),
    [([GOOGLE, GOOGLE], HLS_ONLY), ([GOOGLE, SAMSUNG], HLS_ONLY), ([GOOGLE, LG], PLAIN)],
)
def test_a_group_gets_flac_as_hls_when_each_member_is_known_to_play_it(
    brands: list[str], deliveries: tuple[Delivery, ...]
) -> None:
    """Any member may be the one that fetches, so one of another brand makes it a plain stream."""
    group = _group([_player("Speaker", CAST_TYPE_AUDIO, brand) for brand in brands])

    assert group.deliveries_for(ContentType.FLAC) == deliveries


@pytest.mark.parametrize(
    ("model_name", "deliveries"), [("Google Nest Mini", HLS_ONLY), ("LG Music Flow H7", PLAIN)]
)
def test_a_member_without_a_player_counts_by_what_the_discovery_knows(
    model_name: str, deliveries: tuple[Delivery, ...]
) -> None:
    """A member whose own player is disabled is looked up in the devices on the network."""
    member = _player(model_name, CAST_TYPE_AUDIO, "")
    group = _group([member], with_players=False)

    assert group.deliveries_for(ContentType.FLAC) == deliveries


def test_a_member_listed_by_an_id_without_dashes_is_found() -> None:
    """A group may list its members so, while their players have an id with dashes."""
    members = [_player("Speaker", CAST_TYPE_AUDIO, brand) for brand in (GOOGLE, SAMSUNG)]
    group = _group(members)
    # the discovery knows no brand for a model that is not in the list of pychromecast
    devices = cast("Any", group.provider).browser.devices
    samsung = members[1].cast_info.uuid
    devices[samsung] = replace(devices[samsung], manufacturer=None)
    cast("Any", group.mz_controller).members = [member.cast_info.uuid.hex for member in members]

    assert group.deliveries_for(ContentType.FLAC) == HLS_ONLY


def test_a_group_with_unknown_members_gets_flac_as_a_plain_stream() -> None:
    """A member that was never seen, and one that is not listed yet, can be of any brand."""
    group = _group([_player("Speaker", CAST_TYPE_AUDIO, GOOGLE)])
    members = cast("Any", group.mz_controller).members

    members.append(str(uuid4()))
    assert group.deliveries_for(ContentType.FLAC) == PLAIN

    members.clear()
    assert group.deliveries_for(ContentType.FLAC) == PLAIN


@pytest.mark.parametrize("change", ["other_brand_joins", "members_not_listed"])
async def test_a_group_keeps_hls_until_a_new_playback(change: str) -> None:
    """The members count again for a new playback, not while it asks for the next segment."""
    group = await _playing_group()

    if change == "other_brand_joins":
        _join_lg_speaker(group)
    else:
        cast("Any", group.mz_controller).members.clear()

    assert group.deliveries_for(ContentType.FLAC) == HLS_ONLY
    group._handle_media_status(_media_status(paused=True))
    assert group.deliveries_for(ContentType.FLAC) == HLS_ONLY
    # between two tracks, and in the next one
    group._handle_media_status(_media_status())
    group._handle_media_status(_media_status(playing=True))
    assert group.deliveries_for(ContentType.FLAC) == HLS_ONLY

    group._handle_media_status(_media_status())
    await group.play_media(MEDIA)
    assert _loaded_url(group).endswith(".flac")
    assert group.deliveries_for(ContentType.FLAC) == PLAIN


async def test_a_group_keeps_hls_before_it_reports_that_it_plays() -> None:
    """An idle group may list its other speakers only once it was handed the stream."""
    group = await _started_group()
    assert group.playback_state == PlaybackState.IDLE

    _join_lg_speaker(group)
    assert group.deliveries_for(ContentType.FLAC) == HLS_ONLY

    # a late report of what it played before
    group._handle_media_status(_media_status())
    assert group.deliveries_for(ContentType.FLAC) == HLS_ONLY


async def test_a_new_playback_on_a_playing_group_counts_its_members_again() -> None:
    """Other music gets a new url, which a speaker that joined meanwhile can play."""
    group = await _playing_group()
    cast("Any", group.mz_controller).members.append(str(uuid4()))

    await group.play_media(MEDIA)

    assert _loaded_url(group).endswith(".flac")
    assert group.deliveries_for(ContentType.FLAC) == PLAIN


async def test_a_group_can_go_to_hls_with_the_next_track() -> None:
    """A group whose members were not listed at its start keeps HLS from its first HLS track on."""
    group = await _playing_group(members_listed=False)
    assert _loaded_url(group).endswith(".flac")
    members = cast("Any", group.mz_controller).members
    members += [device.hex for device in cast("Any", group.provider).browser.devices]

    await group.enqueue_next_media(MEDIA)
    members.clear()

    assert group.deliveries_for(ContentType.FLAC) == HLS_ONLY


def test_a_stereo_pair_gets_flac_as_hls() -> None:
    """A stereo pair, which lists no members, gets FLAC as its speakers do."""
    pair = _player("Google Cast Group", CAST_TYPE_GROUP, GOOGLE)
    pair.cast_info.is_multichannel_group = True

    assert pair.deliveries_for(ContentType.FLAC) == HLS_ONLY


def test_a_cast_player_needs_short_segments() -> None:
    """A Cast player asks for the segments that a Chromecast Audio has room for."""
    assert _player("Chromecast Audio", CAST_TYPE_AUDIO, GOOGLE).needs_short_hls_segments is True


def _select_rates(player: ChromecastPlayer, pairs: list[str]) -> None:
    """
    Set the sample rates setting of a player.

    :param player: The player.
    :param pairs: The selected pairs, each as the setting stores it.
    """
    player._config = MagicMock()
    player._config.get_value = {CONF_SAMPLE_RATES: pairs}.get


async def _playing_group(members_listed: bool = True) -> ChromecastPlayer:
    """
    Return a group of two Google speakers that plays a track it was handed in FLAC.

    :param members_listed: Whether the group listed its members before it started.
    """
    group = await _started_group(members_listed)
    group._handle_media_status(_media_status(playing=True, content_id=_loaded_url(group)))
    return group


async def _started_group(members_listed: bool = True) -> ChromecastPlayer:
    """
    Return a group of two Google speakers that was handed a track in FLAC and reported nothing yet.

    :param members_listed: Whether the group listed its members before it started.
    """
    group = _group([_player("Speaker", CAST_TYPE_AUDIO, GOOGLE) for _ in range(2)])
    if not members_listed:
        cast("Any", group.mz_controller).members.clear()
    group.cc = MagicMock(app_id=MASS_APP_ID)
    group._launch_app = AsyncMock()  # type: ignore[method-assign]

    async def _resolve(_protocol_id: str, _media: PlayerMedia) -> str:
        as_hls = group.deliveries_for(ContentType.FLAC) == HLS_ONLY
        return "http://mass/single/track.flac" + ("/index.m3u8" if as_hls else "")

    streams = cast("Any", group.provider).mass.streams
    streams.base_url = "http://mass"
    streams.resolve_stream_url = _resolve
    await group.play_media(MEDIA)
    return group


def _join_lg_speaker(group: ChromecastPlayer) -> None:
    """
    Add a speaker of another brand to the members a group lists.

    :param group: The player of the group.
    """
    lg = _player("LG Music Flow H7", CAST_TYPE_AUDIO, LG)
    cast("Any", group.provider).browser.devices[lg.cast_info.uuid] = lg.cast_info.to_cast_info()
    cast("Any", group.mz_controller).members.append(lg.protocol_id)


def _loaded_url(player: ChromecastPlayer) -> str:
    """
    Return the url a player was last told to load.

    :param player: The player.
    """
    load = cast("Any", player.cc).media_controller.send_message.call_args.kwargs["data"]
    return str(load["media"]["contentId"])


def _group(members: list[ChromecastPlayer], with_players: bool = True) -> ChromecastPlayer:
    """
    Build the player of a Cast group, which reports Google as its brand as every group does.

    :param members: The players of its members.
    :param with_players: Whether the provider has these players, or only discovered the devices.
    """
    group = _player("Google Cast Group", CAST_TYPE_GROUP, GOOGLE)
    group.mz_controller = MagicMock(members=[member.protocol_id for member in members])
    provider = cast("Any", group.provider)
    players = {member.protocol_id: member for member in members} if with_players else {}
    provider.get_protocol = players.get
    provider.browser.devices = {
        member.cast_info.uuid: member.cast_info.to_cast_info() for member in members
    }
    provider.get_cast_info = partial(ChromecastProvider.get_cast_info, provider)
    return group
