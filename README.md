# Marstek for Home Assistant

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://github.com/hacs/integration)

A [Home Assistant](https://www.home-assistant.io) integration for [Marstek Energy](https://de.marstekenergy.com) devices (Venus series), communicating locally over the [Marstek Device Local API](<docs/Marstek Device Local API_EN (Rev3.1.2).pdf>).

## Supported devices

- Venus E 3.0 (VNSE3-0)
- Venus A (VNSA-0)
- Venus D (VNSD-0)


## Features

### Monitoring (sensors)

- SOC, Battery power, Battery charge/discharge status and remaining/rated capacity, Battery temperature
- Operating mode (Auto/ AI / Manual /  Passive / UPS)
- Grid power, off-grid power and CT phase powers (A/B/C)
- Charge and discharge permission flags; device connectivity status
- WiFi signal strength, SSID and IP address (diagnostic, disabled by default)
- Device clock offset from Home Assistant (diagnostic)
- Fault flags reported by the device: EMS, BMS, inverter and MPPT (only on firmware that answers `Err.Get`)
- Per-input PV power, voltage, current and state (Venus A/D)
- Lifetime energy counters (PV, grid charge/discharge, load)

### Control

- Select the operating mode: Auto, Manual or UPS.
- Set the discharge depth (DOD), 30–88 %.
- Set the maximum grid charge/discharge power version.
- Bluetooth lock switch.
- Front-panel LED switch.
- Write Home Assistant local time to the device clock.

All communication stays on your local network; no cloud account is required.

### Firmware differences

Older firmware answers some documented methods with *method not found*
(`Err.Get` on some Venus A builds, for example). The integration takes that
answer as final only: the related entities are not created, the **Device Time**
row stays visible but disabled, and the download diagnostics list the methods
under `capabilities`. A timeout, a malformed reply or a missing field is never
treated as "unsupported", so a weak Wi-Fi link cannot silently hide a control.
Nothing is inferred from version numbers; after a firmware update, reload the
integration so the entities are created again. The panel follows the same
verdicts: without `Sys.GetInfo`, Work Mode, Depth of Discharge, Maximum Charge
Power and Maximum Grid Power open a notice saying the firmware does not support
that setting instead of a sheet, because those sheets are built from readings
that method provides (the Manual schedule, DOD and power-version values). The
Notifications settings and the rest of the panel keep working.

## Prerequisites

Home Assistant **2026.10** or newer is required, which also means Python
**3.14.2** or newer (Home Assistant raised that floor in 2026.10). This is the
same minimum `hacs.json` declares, so HACS refuses to install on an older
version, and the integration imports
`homeassistant.helpers.target.TargetSelection` (added in 2026.1), so older
releases fail to load it at all.

1. Your Marstek device is connected to the same LAN as Home Assistant.
2. The **local API** feature is enabled in the Marstek mobile app.
   The default UDP port is `30000`; if you configured a custom port
   (the API recommends `49152`–`65535`), enter it during manual setup.

## Installation

### HACS (recommended)

1. Open HACS and search for **Marstek** under *Integrations*.
2. Install it and restart Home Assistant.

If **Marstek** does not show up in the HACS search yet (for example on an
older HACS data set), add this repository to HACS as a custom repository
(category: *Integration*), then install **Marstek** from there.

### Manual

Copy `custom_components/marstek` into the `custom_components`
directory of your Home Assistant configuration and restart.

## Configuration

1. Go to **Settings → Devices & Services → Add Integration**.
2. Search for **Marstek** and select it.
3. Choose *Search for devices on the local network* to discover devices,
   or *Enter device IP address* if you prefer a static IP.
4. Select the discovered device and finish setup.

The device must expose a stable MAC address. A static IP (or DHCP
reservation) is recommended for long-term reliability.

### Device clock

The device keeps its own clock, and that clock decides when its Manual time
slots run and when its daily energy counters roll over. It normally gets the
time from the cloud, so no configuration is needed.

If the device cannot reach a time source (an offline LAN) or missed a
daylight-saving switch, pick a clock mode from the Marstek panel: open the
device page, tap the **Device Time** row in *Device Settings* and choose one of:

| Mode | Behaviour |
| --- | --- |
| *Off* (default) | The integration never writes the clock. |
| *On startup and reconnect* | Reads the clock when the entry loads and writes it back when it is more than 60 s off. |
| *Daily at 03:00* | The same check every day, which also covers daylight-saving changes. |

`Time.Set` has no time-zone field: the integration writes Home Assistant local
wall-clock time, so only enable a correction when Home Assistant and the device
run in the same time zone. An offset that is a whole number of hours and at
least 2 h is treated as a time-zone difference rather than drift, logged, and
left alone by the automatic syncs. The **Sync now** button in the same sheet
always writes the clock, even in that case, and the diagnostic *Device clock
offset* sensor shows the current difference.

If the firmware does not answer `Time.Get`, the row stays in the sheet but is
greyed out with *Not supported by this firmware*; no clock read or write is
attempted.

## Services

Once a device is configured, the following services are available. Services
target entities and act on every device represented in the target, so you can
select multiple entities, areas or devices at once.

| Service | Description |
| --- | --- |
| `marstek.set_mode` | Switch the operating mode (Auto/UPS) |
| `marstek.set_dod` | Set the discharge depth (30–88) |
| `marstek.set_power_version` | Set the max charge/discharge power version |
| `marstek.set_manual_schedule` | Replace the Manual-mode time schedule |
| `marstek.set_time_sync_mode` | Choose when Home Assistant may correct the device clock |
| `marstek.reconnect` | Replace the UDP socket so the device sees a new source port |

Most actions are also available as regular entities (select, number, switch)
so they can be used in automations and dashboards.

A Marstek device can stop answering one source port while it still answers
ping and every other port; its firmware keeps the old session. Home Assistant
polls over one shared UDP socket and, after six consecutive silent polls,
replaces it with one bound to a new local port (at most three attempts per
outage, six in 24 hours). If the new port is ignored too, polling slows down
and a notification asks you to power-cycle the device. `marstek.reconnect`
runs that step immediately, for example right after the device restarted.

## Security considerations

The Marstek local API is an unauthenticated local UDP protocol: a command packet
carries only `id`, `method` and `params` — no token, nonce or signature. Until
the device protocol or firmware documentation confirms an authentication
mechanism, assume **any host that can reach the device's UDP port can send it
control commands**, including mode changes and power limits.

- Do not port-forward the device's UDP port (default `30000`) to the internet,
  and do not expose it through a VPN or proxy reachable by untrusted clients.
- Keep devices on an isolated network segment (IoT VLAN/SSID) where only the
  Home Assistant host can reach the API port.
- The client binds `0.0.0.0:30000` to receive replies, so verify the Home
  Assistant host firewall accepts UDP on that port only from the device. The
  client checks that a unicast reply comes from the device it asked, but that
  protects *responses*, not the commands a device will accept.

## Debugging

Enable debug logging for the integration and the client library:

```yaml
logger:
  logs:
    custom_components.marstek: debug
    aiomarstek: debug
```

Debug logging is **not** redacted: it records the device IP and MAC, the setup
unique id, and the full UDP response payloads. Turn it off once troubleshooting
is finished, and remove IP, MAC and SSID values before sharing a log. Use
diagnostics (below) when you need to attach something to a bug report.

### Diagnostics

On the device page (**Settings → Devices & Services → *your Marstek device*
→ Download diagnostics**) you can download a snapshot of the device's config
entry, the cached device info and the last status the coordinator received.
Hardware and network identifiers (IP, MAC, SSID) are redacted automatically,
so the downloaded file is safe to attach to a bug report.

## Known limitations

- Enabling the local API in the Marstek app may disable some built-in app features to avoid command conflicts.
- The operating mode can be set to Auto, Manual or UPS. AI and Passive mode are configured in the Marstek app and are read-only here; a Manual schedule is written through the `set_manual_schedule` service or the panel.

## Acknowledgements

We would like to thank [@DominusEcho](https://github.com/DominusEcho), [@uid0c0der](https://github.com/uid0c0der) and [@craimasjien](https://github.com/craimasjien) for their contributions to this integration.

## License

MIT — see [LICENSE](LICENSE).
