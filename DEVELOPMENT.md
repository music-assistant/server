# Developing Music Assistant

The guide for contributors is on the contributors site:
https://contributors.music-assistant.io

## Where to find what

- [How the project is organized](https://contributors.music-assistant.io/start/how-the-project-is-organized/): who is behind Music Assistant, the roles you can take on and how the project decides what gets built.
- [Set up your environment](https://contributors.music-assistant.io/server/set-up/): what to install, `scripts/setup.sh`, VS Code and the shared models.
- [Run and debug](https://contributors.music-assistant.io/server/run-and-debug/): start the server, keep its data apart, read its log and databases.
- [Test your change](https://contributors.music-assistant.io/server/test/): the tests and checks, a test on a real device, the end-to-end test lab, the development image in Docker, and a provider from another folder.
- [Code conventions](https://contributors.music-assistant.io/server/conventions/): what a review checks.
- [Build a provider](https://contributors.music-assistant.io/providers/): the provider types, [the manifest](https://contributors.music-assistant.io/providers/manifest/), the [rules for providers that stream](https://contributors.music-assistant.io/providers/streaming-rules/) and how to [cache and throttle your requests](https://contributors.music-assistant.io/providers/caching-and-throttling/).
- [Pull requests and reviews](https://contributors.music-assistant.io/start/pull-requests/): from the first commit to the merge.
- [Releases](https://contributors.music-assistant.io/releases/): channels, release notes and backports.
- [Architecture](https://contributors.music-assistant.io/architecture/): how the parts fit together.

## In this repository

- [AGENTS.md](AGENTS.md) holds the rules for code style, stored data and branches. It is written for AI assistants and holds for people too.
- The `README.md` in the folder of a controller or provider explains its design, such as the [players controller](music_assistant/controllers/players/README.md), which also holds the contract for player providers.
- The demo providers in `music_assistant/providers/_demo_*` are annotated starting points for a new provider.

## Surround playback

A player that takes more than stereo lists those channel counts on each lossless
`PlayableFormat`. The counts the server stores are 2, 4, 6 and 8. Six is 5.1 and
eight is 7.1. Four is quad: front left, front right, back left, back right.

Once surround output is chosen, the server sends one fixed format in FLAC and
WAVE order. A stereo or mono source is placed on the front pair, unless the
upmix level is all speakers: left speakers then copy front left, right speakers
copy front right, the centre is an optional average of the two, and the
subwoofer is either silent or that average through a low-pass. A source with
more than two channels is not upmixed. The first demo player, `demo_0`, lists
those counts.

A grouped player still plays the layout it is set to. A stereo source uses that
player's upmix settings. A 5.1 source plays as 5.1. The shared stream takes the
widest member. A stereo member of that group receives the downmix.

On a stream wider than stereo, balance, stereo width and crossfeed are skipped.
Convolution on that stream uses one mono impulse response per named speaker.
Equalizer bands, high/low-pass, delay and bass management can target each
speaker in the layout. Gain, tone controls, compressor and limiter run on every
channel.

To change this guide, open a pull request on [the contributors site](https://github.com/music-assistant/contributors.music-assistant.io).
