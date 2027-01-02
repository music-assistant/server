"""Constants for the AirPlay provider."""

from __future__ import annotations

from dataclasses import replace
from enum import IntEnum, StrEnum
from typing import Final

from music_assistant_models.enums import ContentType, PlayerFeature
from music_assistant_models.media_items import AudioFormat

from music_assistant.constants import CONF_ENTRY_SYNC_ADJUST
from music_assistant.controllers.streams.constants import SEEK_WAIT_THRESHOLD
from music_assistant.helpers.announcements import (
    ANNOUNCEMENT_DUCK_DB,
    ANNOUNCEMENT_DUCK_LEAD_S,
    ANNOUNCEMENT_DUCK_TAIL_S,
    ANNOUNCEMENT_VOLUME_BUMP_DELAY_MS,
    ANNOUNCEMENT_VOLUME_RESTORE_PAD_MS,
)

DOMAIN = "airplay"


class StreamingProtocol(IntEnum):
    """AirPlay streaming protocol versions."""

    RAOP = 1  # AirPlay 1 (RAOP)
    AIRPLAY2 = 2  # AirPlay 2


class AirPlayRemoteCommand(StrEnum):
    """Commands received from an AirPlay receiver."""

    PLAY = "play"
    PAUSE = "pause"
    PLAY_PAUSE = "play_pause"
    STOP = "stop"
    NEXT = "next"
    PREVIOUS = "previous"
    SEEK = "seek"
    SKIP = "skip"
    SHUFFLE = "shuffle"
    REPEAT = "repeat"


class ClockReadiness(StrEnum):
    """
    How a receiver's clock readiness resolved for an anchor decision.

    Only PROJECTED carries an instant; the rest all mean "anchor on the lead
    alone", but for very different reasons - one is a device that will not play
    at all, and treating them alike hides it.
    """

    # The binary projected when the receiver's clock becomes usable.
    PROJECTED = "projected"
    # NTP timing: there is no receiver clock to wait for.
    NOT_APPLICABLE = "not_applicable"
    # The receiver never answered our PTP clock and will render silence.
    STALLED = "stalled"
    # Nothing arrived within the wait: a slow device (retryable) or a receiver
    # whose readiness went unreported.
    UNREPORTED = "unreported"


# Storage-only marker (no config entry) set when the device rejected the stored
# password, so the player keeps asking for setup across restarts until a working
# password is entered.
CONF_PASSWORD_INVALID: Final[str] = "password_invalid"  # noqa: S105 - config key
# Provider marker that the stored password verdicts were reviewed once. Releases
# that could not tell a password challenge apart from a refused handshake or
# pairing attempt wrote the key above for both, so what they left behind is no
# evidence about a password and is dropped a single time; a device that really
# challenges marks itself again on its next connect.
CONF_PASSWORD_MARKERS_REVIEWED: Final[str] = "password_markers_reviewed_v2"  # noqa: S105 - config key
CONF_IGNORE_VOLUME: Final[str] = "ignore_volume"
CONF_ENCRYPTION: Final[str] = "encryption"
# Advanced per-device streaming mode: pins the protocol/timing lane for
# receivers whose automatic route misbehaves. Options are offered per device
# capability; Automatic is the default and the setting is only ever written by
# the user — a failing automatic route is reported, never switched away from.
CONF_STREAMING_MODE: Final[str] = "streaming_mode"
# Per-device 24-bit toggle, only offered for devices that advertise 24-bit
# support. Defaults per device family (see default_hires_enabled).
CONF_ENABLE_HIRES: Final[str] = "enable_hires"
# Provider marker that the compatibility-mode pins were reset once. Earlier
# releases switched a player here themselves when its native control channel
# failed (usually a network dropout), pinning it to a lane many devices reject
# outright, so those machine-written values are returned to Automatic a single
# time; a deliberate choice can simply be made again.
CONF_COMPAT_PINS_REVIEWED: Final[str] = "compat_pins_reviewed"
STREAMING_MODE_AUTO: Final[str] = "auto"
STREAMING_MODE_AP2_PTP: Final[str] = "ap2_ptp"
STREAMING_MODE_AP2_NTP: Final[str] = "ap2_ntp"
STREAMING_MODE_AP2_COMPAT: Final[str] = "ap2_compat"
STREAMING_MODE_RAOP: Final[str] = "raop"
# A level on the even AirPlay scale, fractional for a receiver with a scale of its own.
CONF_STORED_VOLUME: Final[str] = "stored_volume"
# Player option of an Apple TV with HomePods as its speakers, stored on its protocol (absent
# is off): play on the HomePods only, without a session to the Apple TV.
CONF_HOMEPODS_ONLY: Final[str] = "homepods_only"
CONF_COMPANION_CREDENTIALS: Final[str] = "companion_credentials"
CONF_MRP_CREDENTIALS: Final[str] = "mrp_credentials"
CONF_NATIVE_MRP_CREDENTIALS: Final[str] = "native_mrp_credentials"

# Bundle id of the Music Assistant tvOS dashboard app, launched over Companion on
# eligible Apple TVs (see tvos/docs/launch-contract.md).
TVOS_APP_BUNDLE_ID: Final[str] = "io.music-assistant.tvos"
# Bundle id of the Music Assistant iOS app, which an iPhone opens when its Control
# Center card for a receiver that plays our stream is tapped.
IOS_APP_BUNDLE_ID: Final[str] = "io.music-assistant.mobile-client"

AIRPLAY_DISCOVERY_TYPE: Final[str] = "_airplay._tcp.local."
COMPANION_DISCOVERY_TYPE: Final[str] = "_companion-link._tcp.local."
MRP_DISCOVERY_TYPE: Final[str] = "_mediaremotetv._tcp.local."
RAOP_DISCOVERY_TYPE: Final[str] = "_raop._tcp.local."
DACP_DISCOVERY_TYPE: Final[str] = "_dacp._tcp.local."

# Fallback ports for the two streaming services above, for when discovery has none.
AIRPLAY_DEFAULT_PORT: Final[int] = 7000
RAOP_DEFAULT_PORT: Final[int] = 5000

# Floor for the anchor of a late joiner whose binary reports no readiness
# projection ([STATUS] clock_ready), and the one that anchor rests on. A joiner
# cannot honour an instant in the past, and without a projection there is no
# device evidence at all, so this carries the anchor the whole way: the
# command's trip to the binary, the binary's own 250 ms floor, and the receiver
# seating the anchor. The value is field-proven, not derived from those.
# It is NOT headroom for the binary's post-commit clock verification, which
# arms only when the receiver has still not probed by the time it reads the
# START, and only for an anchor that clears the receiver queue depth plus
# 500 ms - past ~2 s of effective depth, an anchor this close leaves no room.
AIRPLAY_LATE_JOIN_MIN_HEADROOM_MS: Final[int] = 2500
# Floor for the anchor of a late joiner whose binary reported a readiness
# projection; the projection plus AIRPLAY_CLOCK_READY_LEAD_MS governs the anchor
# otherwise. It covers the join's two waits for the session lock before the joiner
# is primed (one feed round each, up to ~0.4 s, see AIRPLAY_FEED_SLICE_MS) and the
# ~0.55 s of audio a receiver needs ahead of its anchor to start on it.
AIRPLAY_LATE_JOIN_PROJECTED_HEADROOM_MS: Final[int] = 1300
# How long a group start, a join or the Sendspin bridge waits for the binary's
# first receiver-clock projection ([STATUS] clock_ready with state=probing|
# ready). The binary emits its first line right after [STATUS] connected and
# refreshes it about every 250 ms, and the projection exists from the receiver's
# first probe (~1078 ms after connect on a cold device), so this only has to
# cover a slower device before giving up and anchoring on the lead alone.
# Independent of the binary's own stall report (state=stalled), which is a
# slower, higher-confidence diagnosis of a receiver that never answers at all: a
# wait that times out here has simply run out of planning time and falls back,
# while a stall says the speaker will not play. Keep them apart - tightening the
# stall report to meet this deadline would trade the margin that keeps it free
# of false alarms.
AIRPLAY_CLOCK_READY_TIMEOUT_MS: Final[int] = 2500
# Lead added on top of a reported readiness instant, wherever one is waited for.
# The binary refuses to place an anchor inside its own 250 ms floor, measured
# from when IT reads the START command rather than when the server sends it (the
# same trap as AIRPLAY_START_LEAD_MS), so the lead carries that floor plus 250 ms
# for the command reaching the binary and for the convergence error of a
# projection made from the receiver's very first probe.
AIRPLAY_CLOCK_READY_LEAD_MS: Final[int] = 500
# Default receiver buffer depth per device family: (manufacturer wildcard,
# model wildcard, firmware wildcard) -> depth in ms, matched case-insensitively
# in order, first match wins; unmatched devices stay on Automatic (the binary's
# stock depth). The table is EMPTY since the buffered (type 103) stream became
# the auto-route for the receivers that used to need a deepened queue: the
# LinkPlay pipelines that starved on the realtime stream (WiiM at 1750 ms,
# Edifier MS50A silent below 2500 ms) manage their own buffer on the buffered
# stream and play fine on Automatic. The per-player depth setting remains as
# an advanced override; extend the table only for devices that starve on the
# route they actually take.
AIRPLAY_BUFFER_DEPTH_DEFAULTS: Final[tuple[tuple[str, str, str, int], ...]] = ()
# Per-player override of the splice receiver-queue depth in ms (0 = automatic).
CONF_BUFFER_DEPTH: Final[str] = "buffer_depth"
# The receiver-queue depths in ms that CONF_BUFFER_DEPTH offers besides Automatic.
AIRPLAY_BUFFER_DEPTHS_MS: Final[tuple[int, ...]] = (500, 750, 1000, 1500, 1750, 2000, 2500, 3000)
# The depth the binary queues on Automatic for a device whose family has no default of its own
# (cliairplay's AP2_SPLICE_PACING_MS).
AIRPLAY_AUTOMATIC_BUFFER_DEPTH_MS: Final[int] = 600
# How long a plain (non-join) START waits for the binary's [STATUS] started ack.
# A strict buffered receiver can reject its anchor until its clock is seated;
# cliairplay then makes up to 12 attempts, 500 ms apart. Cover that 5.5-second
# retry span plus control-response and status-delivery margin.
AIRPLAY_START_ACK_TIMEOUT_MS: Final[int] = 7000
# How long a forced stop waits for the binary to confirm STOP ([STATUS] stopped)
# before it kills the process. The binary first releases the receiver (RTSP
# TEARDOWN), which some receivers need to free their output (squeezelite-esp32);
# that normally takes milliseconds.
AIRPLAY_STOP_ACK_TIMEOUT: Final[float] = 2.0
# A join can additionally withhold its ack while receiver-clock verification
# settles. Keep its independently named bound aligned with the buffered retry
# span too; command failures still answer either wait immediately.
AIRPLAY_JOIN_START_ACK_TIMEOUT_MS: Final[int] = 7000
# Seconds the binary keeps a parked session beyond the pause timeout: its own end of a
# park is only a safety net, the stop at the pause timeout comes first.
AIRPLAY_STANDBY_TIMEOUT_MARGIN: Final[int] = 90
# How far the content a corrected anchor actually cut may fall short of the cut
# it asked for before the reported media position is re-based and the shortfall
# reported. The binary derives the cut it took from the bytes it discarded, so a
# few ms of byte quantization is expected and correcting for it would only
# jitter the base; anything larger means the cut really did end early (the input
# ran out inside it, or a teardown settled it) and the position is over-advanced
# by that much for the rest of the anchor.
AIRPLAY_CONTENT_CUT_TOLERANCE_MS: Final[int] = 20
# Anchor leads for a readiness-confirmed START (cold and warm alike), solo and
# group: the session only anchors after the binary confirmed the connection
# ([STATUS] connected) and the new audio flowing ([STATUS] audio), so a lead no
# longer guesses at setup or transcoder spin-up time. Both cover the receiver
# re-anchor (accepted down to ~150 ms in the flush-ladder measurements) plus
# the command's trip down the pipe; the group one also covers fanning the
# shared instant out to every member. The pipe margin is what keeps them
# workable: the binary rejects any instant inside its own 250 ms floor,
# measured from when IT reads the command, and corrects a miss to that floor
# plus another full lead — so a lead sitting exactly on the floor misses by the
# delivery time every time and turns a start into a group-wide re-anchor ladder.
AIRPLAY_START_LEAD_MS: Final[int] = 400
AIRPLAY_GROUP_START_LEAD_MS: Final[int] = 500
# Cold GROUP starts anchor further out: a receiver on a brand-new session
# still acquires its PTP slave lock (~1.7-2.3 s measured on Sonos) and cannot
# render at an anchor inside that window - it starts late and the group opens
# audibly out of sync. Warm re-anchors reuse a locked clock and keep the
# short leads above; solo cold starts have no sync partner to miss.
AIRPLAY_COLD_GROUP_START_LEAD_MS: Final[int] = 2500
# How far out a cold group whose members all stream buffered first anchors, so
# every receiver has accepted an anchor before any audio leaves. A strict
# receiver can reject anchors for the whole 5.5-second retry span of
# AIRPLAY_START_ACK_TIMEOUT_MS, and audio leaves up to one send window before
# the anchor (3 s at the deepest CONF_BUFFER_DEPTH), so this clears both with
# 500 ms to spare. A re-START after audio has left never puts it back: that
# member skips what it was already sent and plays ahead of the others.
AIRPLAY_ANCHOR_SEAT_LEAD_MS: Final[int] = 9000

# How long a start waits for the source to hand over its first audio before it
# judges the members on what they never received. A seek may land up to
# SEEK_WAIT_THRESHOLD seconds ahead of what the source has produced, and the
# wait has to outlast the producer covering that; the margin covers its own
# spin-up. It is a backstop rather than a budget: this runs under the player
# lock, so a producer that neither delivers nor gives up would otherwise hold
# every command for the player behind it.
AIRPLAY_FEED_START_TIMEOUT: Final[float] = SEEK_WAIT_THRESHOLD + 5
# Hard cap on how long the stdin EOF withheld for a predicted replacement stream
# is held. What normally releases that wait is the queue itself: it clears the
# transition on any failure between rotating its stream session and the
# play_media that carries the replacement (an item that fails to load, a
# provider error), and that is the signal no replacement is coming. This only
# covers a transition that neither completes nor clears. It sits past the load
# that carries a replacement - the queue's buffer prepare (BUFFER_READY_TIMEOUT,
# 15s) plus the provider source slot its producer may wait out first - so a slow
# but real seek is never cut short into a cold restart.
AIRPLAY_REPLACEMENT_EOF_TIMEOUT: Final[float] = 35.0
# How often the queue is asked whether it is still loading that replacement.
# It only bounds how quickly a cleared transition is noticed, so it trades no
# accuracy for a poll this cheap (one dict lookup).
AIRPLAY_REPLACEMENT_POLL_INTERVAL: Final[float] = 1.0
# Margin added on top of a member's reported warm lead (the splice-timeline
# queue depth; that timeline is the default for every native AirPlay 2 session)
# when anchoring a warm re-start: covers the command round-trips between the
# flush acks and the shared START so every member's skip target lands beyond
# its queued audio.
AIRPLAY_SPLICE_LEAD_MARGIN_MS: Final[int] = 150

# How long a group waits after the last starvation shift ([STATUS] REANCHOR) of
# any member before it compares the members' shifts. Each member recovers from a
# dry feed on its own: a realtime member shifts by about its queue depth minus
# the binary's 250 ms floor, and again every depth for as long as the feed stays
# dry, while a buffered member never shifts. At the deepest queue (3 s) those
# reports come up to 3 s apart, so this outlasts the reports of one stall.
AIRPLAY_STALL_SETTLE_SECONDS: Final[float] = 4.0
# How far apart the members' shifts may be and still play as one group. Members
# with the same queue depth shift by the same amount, give or take a few ms of
# scheduling jitter. Different depths, or a buffered member next to a realtime
# one, put them hundreds of ms apart.
AIRPLAY_STALL_SHIFT_TOLERANCE_MS: Final[int] = 30
# Minimum time between two restarts that bring a group back in sync after a
# stall. It doubles with each restart up to the cap, so a source that keeps
# stalling cannot keep restarting the group. A group that drifts apart within it
# is restarted once it has passed.
AIRPLAY_STALL_RESYNC_HOLDOFF: Final[float] = 60.0
AIRPLAY_STALL_RESYNC_MAX_HOLDOFF: Final[float] = 900.0

# Floor for the late-join PCM ring, which has to hold every sample between the
# audible position and the write head: a joiner's anchor maps onto content the
# group was already fed but has not played yet. That distance - the write-head
# lead - is the sum of every buffer between the session's byte counter and the
# speaker, and it is far larger than the binary's own ring alone:
#   ~5.7 s  the per-member ffmpeg and the pipes around it (measured 5.2 s
#           steady / 5.7 s peak at 44.1 kHz/16-bit, which is the worst case in
#           SECONDS - the same buffers hold ~4.3 s at the 32-bit hi-res carrier
#           rate, and low-delay ffmpeg flags do not shrink them)
#   ~4.0 s  the cliairplay ring: the binary's own lead (2000 ms default,
#           clamped to the device-reported window) plus its 2 s of slack
#   ~2.0 s  the receiver's own buffer
# ~11.7 s in total, against 8.9-11.0 s measured across native AirPlay 2
# sessions (Apple TV and Sonos, joining in both directions). This floor is that
# sum rounded up, and it is only a floor: the lead is measured per session and
# the ring grows to match, because a receiver that reports a wider lead window
# or buffers more deeply moves the sum with nothing to announce it.
AIRPLAY_LATE_JOIN_RING_MIN_SECONDS: Final[float] = 12.0
# Grown on top of the largest lead a session has actually shown, so a lead that
# drifts up between two joins cannot clip the oldest sample a joiner needs.
AIRPLAY_LATE_JOIN_RING_MARGIN_SECONDS: Final[float] = 2.0
# Hard bound on the ring, which is per session (one ring feeds every member) and
# costs byte_rate x seconds. Bounded in BYTES rather than seconds on purpose:
# the seconds the ring must hold are largest at the LOWEST byte rate (see the
# measurements above), so a single byte bound buys ~35 s at 44.1 kHz/16-bit -
# three times the measured lead, where the seconds are actually needed - and
# still ~16 s at the 32-bit hi-res carrier, where the pipeline holds fewer
# seconds anyway. 6 MiB per playing group is a few percent of the server's idle
# footprint.
AIRPLAY_LATE_JOIN_RING_MAX_BYTES: Final[int] = 6 * 1024 * 1024

# Delays (seconds) between automatic re-join attempts for a group member whose
# cliairplay process died unexpectedly mid-session (e.g. the device rode out a
# network blackout longer than the binary's own keepalive tolerance). A device
# recovering from a network dropout typically needs tens of seconds to come
# back, so the ladder stretches to a few minutes; every attempt re-validates
# that the group still plays and the player was not repurposed meanwhile, and
# the whole schedule is abandoned as soon as either no longer holds. A device that
# is away for longer announces itself on the network once it is back, which is what
# a member of a group player waits for after the last delay.
AIRPLAY_REJOIN_ATTEMPT_DELAYS: Final[tuple[int, ...]] = (5, 15, 30, 60, 120)
# Seconds before the one new attempt of a player that plays alone and had its connection
# reset during a start. A Samsung speaker that drops the sender it was playing takes the
# new connection down with it, and accepted another one 0.3 s later (measured).
AIRPLAY_RECONNECT_DELAY: Final[float] = 0.5
# Seconds before the one re-add of the Apple TV of a set that left the session of its
# speakers: a session opened 5 s after the Apple TV reset one stayed up (measured).
AIRPLAY_SILENT_MEMBER_REJOIN_DELAY: Final[int] = 5
# A speaker of a set that sets up resets the session of the Apple TV of the set, which then
# reports another sender took over (measured, about 1 s after that SETUP). For this long after
# a speaker joined, that report is taken for the reset, not for another sender.
AIRPLAY_SILENT_MEMBER_RESET_WINDOW: Final[float] = 10.0
# How long the Apple TV of a set waits for all its speakers to play before it joins those
# that do (it needs their timeline), and how often it looks.
AIRPLAY_SILENT_MEMBER_JOIN_TIMEOUT: Final[float] = 10.0
AIRPLAY_SILENT_MEMBER_JOIN_POLL_INTERVAL: Final[float] = 0.25
# Longest the session waits on the Apple TV of a set (a flush, a START, or an audio write once
# it was started) before it plays on without it.
AIRPLAY_SILENT_MEMBER_TIMEOUT: Final[float] = 5.0
# Longest piece of a source chunk the feed writes to the members in one round. A round holds
# the session lock until every member took its piece, which goes at playback speed, so a late
# joiner (or any other user of that lock) waits for about this long.
AIRPLAY_FEED_SLICE_MS: Final[int] = 200
# How long a member that plays may keep the others of its group waiting for its audio write,
# counted from the first of them taking theirs, before it is taken out to re-join. It stays
# under the 4 s the binary's input ring holds at the hi-res rate, so the others never run dry,
# and well over the one feed slice an ordinary write waits for.
AIRPLAY_MEMBER_WRITE_GRACE: Final[float] = 3.0
# Steps in which that wait is counted: a stalled event loop holds up every write alike, so a
# step that ran late does not count.
AIRPLAY_MEMBER_WRITE_GRACE_STEP: Final[float] = 0.25
# The same wait when the members play a live source: they then have less than 1.5 s of audio,
# mostly about half a second, so a member that stops reading silences the others much sooner.
AIRPLAY_LIVE_MEMBER_WRITE_GRACE: Final[float] = 0.2
# How far ahead of the audible position a live source is fed, for one member, for a group and
# with a member that streams buffered, which needs its audio sooner.
AIRPLAY_LIVE_SOLO_LEAD_MS: Final[int] = 400
AIRPLAY_LIVE_LEAD_MS: Final[int] = 500
AIRPLAY_LIVE_LEAD_BUFFERED_MS: Final[int] = 700
# How little of that may be left before silence brings it back, without and with such a member.
AIRPLAY_LIVE_MIN_RESERVE_MS: Final[int] = 250
AIRPLAY_LIVE_MIN_RESERVE_BUFFERED_MS: Final[int] = 500

# How far ahead of the audible position the binary sends audio to the receiver,
# which is audio that can no longer be changed (AirPlayStream.delivery_lead_ms).
# A native realtime stream reports it as its warm lead. The RAOP routes send
# their playback lead ahead, the standard AirPlay buffer when they reported
# none, plus what libraop adds to it. A buffered stream fills the buffer its
# receiver reported up to a margin, and without a reported one that standard
# buffer up to the margin, or the receiver queue depth it was started with when
# that is deeper.
AIRPLAY_STANDARD_BUFFER_MS: Final[int] = 2000
AIRPLAY_RAOP_SEND_AHEAD_MS: Final[int] = 250
AIRPLAY_BUFFERED_PACING_MARGIN_MS: Final[int] = 250
# How long the binary gets to answer a command that takes back written audio.
# One that does not know the command ignores it, so the wait is what detects that.
AIRPLAY_REPLACE_ANSWER_TIMEOUT: Final[float] = 2.0

# Shared audible instant for a native announcement over a live stream: now +
# the largest member span + this margin. A member can only mix the clip into
# audio it has not delivered yet, and its span (the delivery lead of its
# stream) is how far its delivery head runs ahead of the audible position - so
# the earliest instant EVERY member can honor lies one max-span out. The margin
# covers fanning the command out over the pipes and the per-member arm
# processing, so one shared instant stays feasible for all members.
AIRPLAY_ANNOUNCE_AT_MARGIN_MS: Final[int] = 300
# Music gain (dB) under the clip while it plays; the binary ramps the duck in
# and out itself. <= -60 mutes the music entirely.
AIRPLAY_ANNOUNCE_DUCK_DB: Final[int] = ANNOUNCEMENT_DUCK_DB
# Silence prepended to every announcement clip. The binary holds the music duck
# for the whole clip file, so this is a window in which the music is already
# ducked and the announcement has not started yet.
AIRPLAY_ANNOUNCE_DUCK_LEAD_S: Final[float] = ANNOUNCEMENT_DUCK_LEAD_S
# Silence appended to every announcement clip, so the volume restore has a
# cushion to land in. The binary holds the duck for the whole clip, so the
# restore lands while the music is still ducked instead of racing the duck's
# 200 ms tail ramp.
AIRPLAY_ANNOUNCE_DUCK_TAIL_S: Final[float] = ANNOUNCEMENT_DUCK_TAIL_S
# On top of the lead to the commanded instant: how long to wait for a member's
# announce_started before treating that member as not announcing. An outdated
# binary silently ignores the unknown command, so this bounded wait is also what
# detects that, and the announcement then fails instead of playing nowhere.
AIRPLAY_ANNOUNCE_STARTED_TIMEOUT_MS: Final[int] = 3000
# On top of the clip's audible end: how long to wait for announce_done. The
# wait stays bounded because a queue that ends mid-clip emits its eof, which
# ends the status stream while the clip still plays out over the drain.
AIRPLAY_ANNOUNCE_DONE_TIMEOUT_MS: Final[int] = 5000
# Pad after the clip's audible end before the pre-announcement volume is
# restored: covers the jitter between the acked instant and true audibility.
AIRPLAY_ANNOUNCE_VOLUME_RESTORE_PAD_MS: Final[int] = ANNOUNCEMENT_VOLUME_RESTORE_PAD_MS
# Where inside the ducked lead-in the announcement volume is raised.
AIRPLAY_ANNOUNCE_VOLUME_BUMP_DELAY_MS: Final[int] = ANNOUNCEMENT_VOLUME_BUMP_DELAY_MS
# The AirPlay volume parameter is linear dB: 0..100 maps onto -30..0 dB on
# every flow (libraop raopcl_float_volume, reused verbatim by the native AP2
# SET_PARAMETER path), so one volume point is exactly 0.3 dB of output. This
# makes the announcement volume bump's effect on the music bed computable, and
# the duck is deepened by the same amount to keep the music's perceived level
# at the configured duck depth.
AIRPLAY_VOLUME_DB_PER_POINT: Final[float] = 0.3

# Cover art is rendered to a local JPEG for the binary to embed (the binary
# does not fetch URLs). 512px keeps the SET_PARAMETER payload small while still
# looking sharp on speaker apps and the Apple TV now-playing screen.
AIRPLAY_ARTWORK_SIZE: Final[int] = 512
# How long a track-change metadata push waits for that render, so the artwork
# can ride the SENDMETA bundle and the receiver rewrites its now-playing state
# once instead of twice (bare replace, then artwork). A render that misses the
# budget is not abandoned: it keeps running and is delivered with the
# stand-alone ARTWORK command once it completes.
AIRPLAY_ARTWORK_RENDER_TIMEOUT: Final[float] = 1.5
EXTERNAL_ARTWORK_PATH_PREFIX: Final[str] = "external_artwork"

# Per-protocol credential storage keys
CONF_RAOP_CREDENTIALS: Final[str] = "raop_credentials"
CONF_AIRPLAY_CREDENTIALS: Final[str] = "airplay_credentials"

# AirPlay serves the shared sync-adjust control as a non-advanced (always visible)
# setting: the binary handles the playback lead automatically and does not apply
# device-reported render latency, so sync_adjust is the primary way to compensate
# a device wired to a TV / AV receiver / amplifier that adds its own audio delay.
# The AirPlay-scoped strings spell out the sign; the shared entry stays advanced
# for other providers.
CONF_ENTRY_SYNC_ADJUST_AIRPLAY = replace(CONF_ENTRY_SYNC_ADJUST, advanced=False)

# Interactive setup-flow input keys (transient PIN/password form fields and the
# optional "set up now?" choice for the control pairing steps).
CONF_PAIRING_PIN: Final[str] = "pairing_pin"
# every AirPlay pairing PIN (streaming, Companion, MRP) is 4 digits
PAIRING_PIN_FORMAT: Final[str] = "####"
CONF_PAIRING_PASSWORD: Final[str] = "pairing_password"  # noqa: S105 - config key
CONF_COMPANION_PAIRING_PIN: Final[str] = "companion_pairing_pin"
CONF_MRP_PAIRING_PIN: Final[str] = "mrp_pairing_pin"
CONF_PAIR_NOW: Final[str] = "pair_now"

FALLBACK_VOLUME: Final[int] = 20
AIRPLAY_VOLUME_MUTE: Final[float] = -144.0
# How long a volume we sent ourselves keeps the device's own volume reports from
# being acted on. A receiver echoes every level it is given back over DACP, and
# an echo that arrives after the next level was already sent would otherwise be
# read as the user turning the knob and written straight back to the device.
AIRPLAY_VOLUME_ECHO_GRACE_S: Final[float] = 2.0
# Providers of the own protocol of devices that can set a level of their own when an
# AirPlay session starts without one (a WiiM Mini jumps to 60%, a Bose SoundTouch to
# 100%, a generic LinkPlay speaker such as an Edifier MS50A to the level it had when it
# last left AirPlay, which is 100% after a power cut). While that protocol owns the
# volume, a session to such a device starts at its level. The value is how far below the
# whole percent that level is sent, in volume points: on a WiiM or an Edifier a whole
# percent is the border between two of its levels, of which it takes the higher one for
# most levels, and a quarter point lower is inside the level itself. Only devices whose
# AirPlay scale has the steps of their own scale are listed: one with another scale needs
# its level converted first. Any other device gets no start volume and keeps the level it
# has. The wiim provider counts with both its native WiiM devices and the generic LinkPlay
# devices it only controls.
AIRPLAY_NATIVE_START_VOLUME_PROVIDERS: Final[dict[str, float]] = {
    "wiim": 0.25,
    "bose_soundtouch": 0.0,
}
# How long a session start waits for the native start protocol to read the level of its
# device afresh (see AirPlayPlayer.refresh_native_start_volume) before it starts at the
# level already known.
AIRPLAY_NATIVE_VOLUME_REFRESH_TIMEOUT_S: Final[float] = 1.0
# How long before a session reads its native start level a volume command given through
# Music Assistant still counts as newer than that level. The command is recorded when it is
# given, but can wait behind another one before it reaches the device and its protocol.
AIRPLAY_QUEUED_VOLUME_COMMAND_S: Final[float] = 2.0

AIRPLAY_PCM_FORMAT = AudioFormat(
    content_type=ContentType.from_bit_depth(16), sample_rate=44100, bit_depth=16
)
# 24-bit ALAC sample rates (AirPlay 2 flow only) by their bit in the audioFormat
# bit space, shared with the receiver's /info format tables. Receivers understate
# the stream they list them for - the Apple TV lists them for its buffered stream
# only, yet renders them fine on the realtime stream - so a format listed on
# either stream counts. At 24-bit the cliairplay binary expects raw s32le on
# stdin and truncates to 24-bit ALAC internally.
AIRPLAY_HIRES_FORMATS: Final[dict[int, int]] = {1 << 19: 44100, 1 << 21: 48000}
AIRPLAY_HIRES_AUDIO_FORMATS: Final[int] = sum(AIRPLAY_HIRES_FORMATS)
AIRPLAY_HIRES_SAMPLE_RATES: Final[list[tuple[int, int]]] = [
    (sample_rate, 24) for sample_rate in AIRPLAY_HIRES_FORMATS.values()
]
# audioFormat bit of AAC-LC at 44.1 kHz, the rate of AIRPLAY_PCM_FORMAT, and the bit rate
# (kbit/s) the cliairplay binary encodes it at.
AIRPLAY_AAC_FORMAT: Final[int] = 1 << 22
AIRPLAY_AAC_BIT_RATE: Final[int] = 256

BASE_PLAYER_FEATURES: Final[set[PlayerFeature]] = {
    PlayerFeature.PLAY_MEDIA,
    PlayerFeature.PLAY_ANNOUNCEMENT,
    PlayerFeature.SET_MEMBERS,
    PlayerFeature.MULTI_DEVICE_DSP,
    PlayerFeature.VOLUME_SET,
    PlayerFeature.VOLUME_MUTE,
    PlayerFeature.SMOOTH_VOLUME,
}


PIN_REQUIRED = 0x8
PASSWORD_BIT = 0x80
LEGACY_PAIRING_BIT = 0x200

# Provider setting: opt-in for the shared PTP daemon's per-packet timing trace
# (Announce/Sync/Follow_Up) when verbose logging is active. Off by default —
# the trace floods the log and only matters for clock-sync debugging.
CONF_VERBOSE_PTP_LOGGING: Final[str] = "verbose_ptp_logging"

# The cliairplay binary tags no log levels on its output, so a genuine problem is
# recognised by keyword and promoted to a warning that stays visible at normal levels.
CLI_PROBLEM_MARKERS: Final[tuple[str, ...]] = ("error", "cannot", "failed", "unable")
# Bound on how many of those promoted lines the shared PTP daemon may produce per
# window before the rest are counted instead of logged. The markers above are
# deliberately broad, and "error" is ordinary vocabulary in clock telemetry
# (offset error, path delay error), so with the daemon's per-packet trace running
# at ~10 lines/s a single matching line would otherwise fill the log at WARNING.
# A burst still gets through, which is what a real one-shot daemon failure is.
PTP_DAEMON_WARN_BURST: Final[int] = 5
PTP_DAEMON_WARN_WINDOW: Final[float] = 60.0
