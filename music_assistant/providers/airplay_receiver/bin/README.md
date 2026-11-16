# shairport-sync

The AirPlay Receiver runs [shairport-sync](https://github.com/mikebrady/shairport-sync) 5.6.3
or newer, built with the pipe backend and metadata support, and finds it on the system `PATH`.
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
source against the image's own FFmpeg. The version and commit are pinned there. It also builds
the `blockaudio` output (new in 5.8.2), whose blocks of audio carry their play times
(`block_audio.py` reads them).

## Local development

- **macOS:** `brew install shairport-sync`
- **Linux:** install your distribution's package if it is 5.6.3 or newer. Otherwise build it
  from source with the `./configure` flags of the
  `shairport-builder` stage in `Dockerfile.base`, then `make install`.

`shairport-sync --version` must report 5.6.3 or newer and list `pipe` and `metadata`.
