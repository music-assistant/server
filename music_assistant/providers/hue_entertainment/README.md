# Hue Lights Sync Plugin

Syncs Philips Hue lights to music using the Entertainment API. Each entertainment area on a paired Hue bridge reacts to music in real time when joined to a playing group. Without a Hue bridge, Hue lamps on Home Assistant's ZHA (running on Ziggurat) or on Zigbee2MQTT (with the Hue entertainment extension) can be synced too (experimental).

## Architecture

```
Sendspin Server (PushStream → group visualizer/color roles → FFT/spectrum + beats + palette)
       │
       ▼ (in-process bridge roles subscribe to the group's visualizer/color roles)
Bridge visualizer + color roles (features keyed to playback timestamp)
       │
       ▼ (frame / beats / color callbacks)
AudioAnalyzer (queues by timestamp; bass beat detection, color cycling, energy pulse)   ← sendspin_lights (shared)
       │
       ▼ (30 Hz render loop drains at server-clock + Hue-latency lead → LightColor frames → LightColorCommand)
LightTarget (targets.py)   ← this provider
       │
       ├─ HueAreaTarget → EntertainmentSession → HueDtlsStreamer (DTLS 1.2 PSK + HueStream v2)   ← hue-entertainment lib
       │        ▼ (encrypted UDP port 2100)
       │  Hue Bridge → Entertainment Area Lights
       │
       └─ ZigbeeTarget → ZigbeeEntertainmentSession (websocket, Zigbee frames via a proxy lamp)   ← hue-entertainment lib
                ▼
          Ziggurat (ZHA's Zigbee stack), or the Zigbee2MQTT extension → Hue lamps
```

The bridge registers with the local Sendspin server as an **in-process external visualizer client** (`register_external_player`) — no WebSocket is involved. Its bridge visualizer and color roles subscribe directly to the playing group's visualizer/color roles and receive extracted features (spectrum, onset peaks, beat schedule, colour palette) through callbacks. Because in-process delivery follows the audio push, features arrive **ahead of the playhead** (audio is buffered seconds in advance); the analyzer queues them by playback timestamp and drains them at render time. A fixed-rate 30 Hz render loop samples the analyzer at the current server clock plus a configurable Hue-latency lead and sends one frame per tick to the light target.

On the Hue bridge backend, entertainment areas are discovered at plugin (re)load from the Hue bridge REST API. Each area gets its own in-process Sendspin client and `EntertainmentSession`. A ZHA or Zigbee2MQTT instance has one in-process Sendspin client for its chosen lamps.

## Light targets

The bridge (`bridge.py`) streams to a `LightTarget` and does not know which backend it talks to. The target owns the session: `start()` opens the stream (raising `TargetUnavailableError` when a retry will not help), `send()` queues a frame and `aclose()` restores the lights. The backend is chosen once in the setup flow and stored as `backend` in the setup data; an instance without it uses the Hue bridge.

- `HueAreaTarget`: one per entertainment area of the paired bridge. Its client id derives from the area id.
- `ZigbeeTarget`: one per plugin instance, for the Hue lamps chosen in the setup flow (stored as `"<ieee>/<zones>"`). Its client id derives from the instance id, so choosing other lamps keeps the player. The channels sit on an evenly spaced row on the x axis, the zones of a gradient lamp next to each other. Ziggurat's URL and the lamps' network addresses come from ZHA on every start, through the Home Assistant plugin's connection (`zigbee.py`). On Zigbee2MQTT the target streams to the extension's stored URL and reads the lamps' network addresses from the extension's `/devices` list on every start (`zigbee2mqtt.py`).

Music Assistant runs one Zigbee stream at a time: a start takes it over from the target that has it, which restores its lamps and stays parked until its playback stops. A lost Zigbee stream is restarted in place while music plays; the Hue bridge path does not do this.

### ZHA requirements

- The Home Assistant plugin, connected.
- ZHA running on Ziggurat. ZHA names Ziggurat by its add-on host name, which only resolves for add-ons; elsewhere Music Assistant connects to the same port (9999) on Home Assistant's host, so that port must be reachable.
- Hue lamps that support Zigbee entertainment (the Hue colour lamps), within radio range of each other: one of them relays the frames to the others.
- One streamer per lamp: while another app streams to one of the lamps, the player waits and starts once they are free.

### Zigbee2MQTT requirements

- The Hue entertainment extension (`zigbee2mqtt_extension/hue-entertainment-bridge.mjs`) loaded in Zigbee2MQTT: copy it to `<z2m data>/external_extensions/` and restart Zigbee2MQTT. It serves the subset of Ziggurat's websocket protocol the library uses (Hello, SendUnicast, ReceivedAps, DeviceJoined) on port 9999, and lists the Hue lamps with the entertainment cluster at `GET /devices`. It only sends unicasts to endpoint 11 of Philips/Signify devices. `ALLOWED_CLIENTS` at the top of the file takes IP addresses and subnets (`192.168.1.50`, `192.168.1.0/24`); other hosts are disconnected before anything they send is read, and an empty list logs a warning. Each connection is limited to 2 clients at a time, 16 sends in flight and 100 sends per second (burst 100), well above what the library uses; extra sends are confirmed as failed without going on air.
- Music Assistant able to reach that port on the machine that runs Zigbee2MQTT.
- The same lamp requirements as ZHA. Tested on a Z-Stack coordinator (Sonoff ZBDongle-P), where the extension sends the frames as raw AF data requests; other adapters go through a generic path that is not tested.

## Effect Modes

| Mode | Description |
|------|-------------|
| **Smooth** (default) | Spectrum-driven brightness with a slowly drifting palette. |
| **Ambient** | Colour cycling only, no brightness modulation — relaxing, smooth transitions. |
| **Flashing** | Brightness pulse on every beat, stronger on downbeats. |
| **Energetic** | Large brightness swings on hits plus fast palette rotation. |
| **Party** | Ignores the album colours: vivid random colours, a different one per light, changing every few beats. |

## Hue streaming layer

The Hue bridge REST API (pairing, area discovery, entertainment start/stop) and the
pure-Python DTLS 1.2 PSK + HueStream v2 streaming live in the standalone
[`hue-entertainment`](https://github.com/music-assistant/hue-entertainment) library
(published on PyPI, pinned in `manifest.json`). This provider drives it through the
library's `EntertainmentSession` facade, which opens the stream on demand, runs the
blocking DTLS handshake in an executor, and enforces the bridge's single-active-stream
constraint.

Only the Sendspin-specific glue lives here: the visualizer client wiring (`bridge.py`) and
the light targets (`targets.py`, `zigbee.py`, `zigbee2mqtt.py`). The audio-to-color analyzer is shared with the
other Sendspin light plugins in `sendspin_lights/analyzer.py`; this provider only caps its
palette (`PALETTE_CEILING`) to stay inside the Hue gamut.

## File Structure

```
hue_entertainment/
├── __init__.py                Provider entry point
├── setup_flow.py              Backend choice, bridge pairing, Zigbee lamp choice
├── provider.py                mDNS discovery, lifecycle management
├── bridge.py                  Sendspin visualizer client → analyzer → LightTarget
├── targets.py                 Hue bridge area and Zigbee lamp targets
├── zigbee.py                  ZHA lookups through the Home Assistant plugin
├── zigbee2mqtt.py             Zigbee2MQTT extension lookups (lamp list over HTTP)
├── zigbee2mqtt_extension/     The Zigbee2MQTT external extension that stands in for Ziggurat
├── constants.py               MA config keys + Sendspin spectrum request config
└── manifest.json              Plugin manifest (requires hue-entertainment)
```

The Hue REST API, DTLS streamer, `EntertainmentSession`, `ZigbeeEntertainmentSession` and
data models (`EntertainmentArea`, `LightChannel`, `LightColorCommand`, `ZigbeeLight`) are
imported from the `hue-entertainment` library.

## Configuration

The setup flow asks for the backend (`backend`: `hue_bridge`, `zha` or `zigbee2mqtt`), then pairs the Hue bridge (`bridge_host`, auto-discovered via mDNS, plus the credentials it returns) or takes the Zigbee lamps (`zigbee_lights`) and an optional player name (`zigbee_name`). Zigbee2MQTT first asks for the extension's address (`z2m_url`, stored as a `ws://host:port` URL). These are stored as setup data. The settings:

| Key | Type | Default | Description |
|-----|------|---------|-------------|
| `brightness` | Integer | 100 | Overall light brightness (0-100) |
| `color_mode` | String | smooth | Visualization mode (smooth / ambient / flashing / energetic / party) |
| `hue_latency_ms` | Integer | 20 | Lead time lights render ahead of the playhead (0-3000) |

## Quick Setup

1. In Music Assistant, go to Settings → Plugins → Add a plugin → Hue Lights Sync
2. Choose the backend: Hue Bridge, or ZHA via Ziggurat (greyed out unless the Home Assistant plugin is connected and ZHA runs on Ziggurat)
3. Hue Bridge: create an Entertainment Area in the Philips Hue app first. Enter the bridge IP (filled in when mDNS found it), press the link button on the bridge and continue within 30 seconds. Each entertainment area appears as a Light player
4. ZHA: tick the Hue lamps (only lamps that support Zigbee entertainment are listed) and optionally a name. The lamps appear together as one Light player
5. Zigbee2MQTT: enter the address of the machine that runs Zigbee2MQTT with the extension loaded, then choose the lamps as for ZHA
6. Join a Hue light player to any playing group — the lights start reacting to music

## Status

Working and tested on Hue Bridge V2, Hue Bridge Pro and Hue lamps in ZHA via Ziggurat. The current implementation provides a solid foundation with four effect modes and bass-driven beat detection. There is room for future improvements:

- More precise beat detection using the MA audio analyzer controller
- Genre/mood-aware effects using track metadata
- Additional effect modes (strobe, rainbow, color wash)
- Per-light position-aware effects using entertainment area spatial data
- Cover art color extraction for mood-matched lighting

## Known Limitations

- Beat detection uses bass energy spikes from the visualizer spectrum data — works well for beat-heavy music, less precise for acoustic/vocal tracks.
- Entertainment areas are discovered at plugin (re)load — adding a new area in the Hue app requires reloading the plugin.
- The Hue bridge only allows one entertainment area active at a time.
