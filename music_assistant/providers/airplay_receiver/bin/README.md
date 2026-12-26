# shairport-sync

The AirPlay Receiver runs [shairport-sync](https://github.com/mikebrady/shairport-sync) 5.8.2
or newer, built with the `blockaudio` backend and metadata support, and finds it on the system
`PATH`.
`shairport-sync.conf` in this directory is the configuration template for each receiver.

## AirPlay 2

The receivers run as classic AirPlay unless the "Receive AirPlay 2" setting is on. That needs:

- a shairport-sync built with `--with-airplay-2` and `--with-metadata`, as the Docker image has.
  `shairport-sync -V` then lists `AirPlay2` and `smi11`, the version of the clock interface Music
  Assistant serves, and `shairport-sync -h` lists `metadata` as an mDNS backend.
- a `cliairplay` that knows `--nqptp-compat`. The PTP clock daemon of the AirPlay provider
  stands in for nqptp, which must not run on the same host: only one of them can use UDP
  ports 319, 320 and 9000.

When one of these is missing, the log says which one and the receivers stay classic AirPlay.

## Docker

The base image (`Dockerfile.base`, `shairport-builder` stage) builds shairport-sync from
source against the image's own FFmpeg. The version and commit are pinned there.

## Audio

The `blockaudio` backend writes blocks of audio that carry their play time and their format
(`block_audio.py` reads them). shairport-sync keeps the rate and depth the client sends: 44.1 kHz
16-bit for classic AirPlay and AirPlay 2 realtime audio, up to 48 kHz 24-bit for AirPlay 2
buffered audio. A stream keeps the format it opened with, so the receiver starts its playback
again when the client switches to another one.

shairport-sync hands audio over 1.5 seconds before its play time, or less with a large lip sync
correction. A player that follows the play times gets it right away. Any other player plays audio
as it arrives, so the receiver holds it until 1 second before its play time. That way a lip sync
correction shifts the sound by its full length on both.

## Local development

Install a package that is 5.8.2 or newer and has the `blockaudio` backend. Otherwise build it
from source with the `./configure` flags of the `shairport-builder` stage in `Dockerfile.base`,
then `make install`.

`shairport-sync --version` must report 5.8.2 or newer and list `blockaudio` and `metadata`.
