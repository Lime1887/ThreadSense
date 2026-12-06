# Real Thread data via OTBR (Raspberry Pi guide)

The feed source does not open Thread/Matter connections itself (for Matter
devices already in Home Assistant, the `matter_thread_diagnostics` source
reads their diagnostics directly; see [SETUP §3a](SETUP.md)). On a Raspberry Pi
running OTBR (OpenThread Border Router) the neighbor diagnostics are available
through `ot-ctl`. `tools/otbr_neighbor_feed.py` converts them into the feed
contract that the `thread_neighbor_feed` source polls.

## What data is exported

| OTBR command | Fields used | Notes |
| --- | --- | --- |
| `ot-ctl neighbor table` | `Avg RSSI`, `Last RSSI`, `Age`, `Extended MAC` | Direct neighbors of this node only |
| `ot-ctl router table` | `LQ In`, `LQ Out`, `Path Cost` | Merged into matching neighbor rows (best effort) |

Neighbor MACs are replaced by `sha256(observer_id:mac)` before export, so raw
EUI-64 addresses never leave the OTBR host. Rows without any RSSI value are
dropped; the feed reports `insufficient_thread_diagnostics` when nothing
measured remains.

## Run on the OTBR host

Prerequisite: `python3` (3.9+) on the same host that can execute `ot-ctl`.

### Native ot-br-posix

```bash
python3 tools/otbr_neighbor_feed.py --observer-id otbr \
    --serve 8080 --host <lan-ip> --token-env THREADSENSE_FEED_TOKEN
```

`--host` defaults to `127.0.0.1`, which only serves clients on the OTBR host
itself. To let Home Assistant (or any other LAN host) poll the feed, set
`--host` to the OTBR host's LAN address explicitly and protect it with
`--token`/`--token-env`. The token travels as an `Authorization: Bearer`
header — enter the same value as the *Feed access token* option in
ThreadSense; never put it into the URL. `--token-env VAR` reads the secret
from an environment variable so it stays off the process command line.
Payloads are cached for `--cache-seconds` (default 5) so polls cannot spawn
`ot-ctl` faster than that; `0` disables caching.

By default the exporter also advertises itself via mDNS as
`_threadsense._tcp` — Home Assistant then discovers it automatically and
prefills the feed source and URL in the setup flow (no manual URL entry;
the token is still entered manually). Advertisement needs either
`pip install zeroconf` on the OTBR host or `avahi-daemon`
(`avahi-publish-service` fallback); disable with `--no-advertise`.

### OTBR in Docker

Point `--otctl` at the container's CLI:

```bash
python3 tools/otbr_neighbor_feed.py --observer-id otbr \
    --otctl "docker exec otbr-posix ot-ctl" \
    --serve 8080 --host <lan-ip> --token-env THREADSENSE_FEED_TOKEN
```

### Offline check

```bash
ot-ctl neighbor table > /tmp/neighbor.txt
ot-ctl router table > /tmp/router.txt
python3 tools/otbr_neighbor_feed.py --observer-id otbr \
    --table-file /tmp/neighbor.txt --router-table-file /tmp/router.txt
```

## Keep it running (systemd)

`tools/threadsense-otbr-feed.service` is an example unit with the feed bound
to a dedicated unprivileged user (`DynamicUser=yes`), `NoNewPrivileges`,
`ProtectSystem=strict`, `ProtectHome`, `PrivateTmp` and the token supplied
via `EnvironmentFile` (`/etc/threadsense/feed.env`, mode 600). Adjust the
paths, the `--otctl` command, the `--host` address and the observer id,
then:

```bash
sudo cp tools/threadsense-otbr-feed.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now threadsense-otbr-feed
curl http://localhost:8080/feed.json
```

## Configure ThreadSense

**Automatic (recommended):** with mDNS advertisement enabled, ThreadSense
appears as a discovered integration — open **Settings → Devices & services**
and confirm the ThreadSense card; source and feed URL are prefilled.

**Manual fallback:**

1. **Settings → Devices & services → ThreadSense → Configure** (or during setup)
2. Data source: **Thread neighbor feed**
3. Diagnostics feed URL: `http://<otbr-host>:8080/feed.json`
4. Feed access token: the same value passed to the exporter via `--token`/
   `--token-env` (leave empty when the exporter runs without `--token`)
5. Link to room mapping, e.g. `otbr = living_room`
5. Capture an **empty baseline** per room (button on the ThreadSense device)
   while the room is actually empty, then optionally capture an occupied
   reference.

## Coverage honesty

- One OTBR exports **one observer**: the border router's own neighbor table.
  That is real Thread data, but it is a single-node view of the mesh — it can
  support network-level change detection, not reliable per-room separation.
- For per-room sensors you need several observers. Each exporter instance
  serves exactly one node, while ThreadSense polls a single feed URL — so
  combine the per-host `/feed.json` outputs into one `{"nodes": [...]}`
  payload with a tiny aggregator (or extend the tool later). Only hosts that
  actually run OpenThread expose `ot-ctl`; Matter-only Thread devices are read through
  the Thread Network Diagnostics cluster by the `matter_thread_diagnostics`
  source instead (only devices that implement the cluster).
- RSSI/LQI neighbor diagnostics are coarse link-health summaries designed for
  network troubleshooting. Whether they correlate with room presence on your
  specific network is unvalidated — treat outputs as experimental until
  calibrated and evaluated on-site.
