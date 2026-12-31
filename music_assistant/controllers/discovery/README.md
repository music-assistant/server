# Discovery Controller Architecture

This core controller owns network discovery in Music Assistant:

- the shared `AsyncZeroconf` instance (`aiozc`), on every local network; it lives for the whole
  server run, so consumers may hold on to it
- mDNS/Zeroconf browsing for provider-declared `mdns_discovery` subscriptions, on the network(s)
  of the players (`player_aiozc`)
- SSDP/UPnP search cycles for provider-declared `upnp_discovery` subscriptions, on every network
  the streams controller reaches players on (`streams.get_source_ips()`)
- Music Assistant server advertisement on `_mass._tcp.local.`, on host name
  `musicassistant.local.` unless another host already answers for it, otherwise (and always on
  dev builds) on a per-server `musicassistant-<server id prefix>.local.`

## Finding players and being found

Players are searched on the network where the players are, and the server is announced on the networks where its clients are. Most homes have one network for both, but a server can be on more of them, so the two are apart:

- `aiozc` announces the server, its services (the AirPlay remote control, the Snapcast server, AirPlay receivers) and resolves `.local` names. It is on every local network.
- `player_aiozc` finds players and other devices. It is the same instance until the user picks one network in the settings of the streams controller (`bind_ip`): then it is an instance of its own that hears only that network. On Linux that needs `IP_MULTICAST_ALL` off, because a multicast socket otherwise gets the packets of every network that another socket of the host joined the group on.

`follow_player_network()` applies a change of that setting while the server runs. A provider that holds on to `player_aiozc` sets `reload_on_streams_network_change`, because another instance can take over. A player on a network that is no longer searched stays until its provider notices that it is gone or loads again.

## Responsibilities

- Build a single shared Zeroconf browser from all provider manifests.
- Periodically run SSDP discovery for active providers and fan out results through provider callbacks.
- Replay cached mDNS results when a provider loads so providers do not need to wait for the next announcement. A service not heard in the last 30 seconds is asked on the network first and only replayed when its device answers, because a device that stops a service without a goodbye stays in the cache until its TTL runs out.
- Ask a device at its own address whether it still offers an mDNS service (`async_confirm_mdns_service()`), for a provider that wants to know before it drops a device whose record is gone. A device that restarts its network (some do when they renew their DHCP lease) says goodbye and is back a few seconds later, so it is asked for 5 seconds, and announcing the service again counts as an answer. The answer goes into the cache, so the browser reports a service it had removed as added again. The device answers a question from a port of our own with a TTL of 10 s, but zeroconf keeps the pointer record the browser follows for at least 1125 s.
- Register and unregister the Music Assistant server's own Zeroconf service.

## Provider Integration

Providers opt into discovery in `manifest.json`:

- `mdns_discovery`: list of Zeroconf service types. A type that devices of more than one provider announce can have a pattern for the service name in front of it, with `*` and `?` as wildcards: Sonos speakers on S1 and S2 firmware share `_sonos._tcp.local.`, where `sonos` listens to `*@*._sonos._tcp.local.` (`RINCON_<id>@<room>`) and `sonos_s1` to `Sonos-????????????._sonos._tcp.local.` (`Sonos-<MAC address>`). Only a service that matches is handed to the provider, and only then does the Marketplace suggest the provider as found on the network.
- `upnp_discovery`: list of SSDP search targets

Providers then implement the matching callbacks in their provider class:

- `on_mdns_service_state_change(...)`
- `on_upnp_service_discovered(...)`

The changes of one provider are handed over one at a time. A provider that wants to ask a device before it is told that a service is gone does so in `confirm_mdns_service_removed(...)`: that runs per service and outside this order, so a device that stays silent holds up no other one. Newer changes of the same device can therefore be handed over before its removal; `get_mdns_service_names()` tells the provider whether the device is on the network by then.

Player providers can still keep `discover_players()` for provider-specific discovery paths that are not covered by shared network discovery, such as manual IP configuration or controller-side refresh logic.
