# Marstek for Home Assistant

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://github.com/hacs/integration)

A local [Home Assistant](https://www.home-assistant.io) integration for [Marstek Energy](https://de.marstekenergy.com) Venus batteries. It exposes readings and controls as entities, adds a sidebar panel with charts and a Manual schedule editor, and talks to the device over the [Marstek Device Local API](<docs/Marstek Device Local API_EN (Rev3.1.2).pdf>) (UDP, JSON) — no cloud account needed. The optional Telegram bot is the only outbound connection.

## Supported devices

- Venus E 3.0 (VNSE3-0)
- Venus A (VNSA-0)
- Venus D (VNSD-0)

Setup rejects any other device type with *This Marstek device type is not currently supported*. Support for more models, including but not limited to Venus C and Venus E mini, will be added in future releases.

![](https://raw.githubusercontent.com/MarstekEnergy/ha_marstek/feature/sidebar-panel-wip/docs/images/panel.png)

## Features

### Monitoring

- **Status**: Online/Offline, battery status (Charging, Discharging, Idle), SOC, WiFi signal, CT and Bluetooth (BLE).
- **Basic Information**: Device Model, WiFi Network, WiFi IP, CT and Bluetooth (BLE).
- **Chart**: Charge, Discharge and SOC series, plus Solar on Venus A/D. Below the plot: Battery Discharge/Charge (kWh), CT Phase A/B/C (W) and, on PV models, PV1-PV4 (W).
- **Tiles**: Grid Input (Total), Grid Output (Total), Off-grid Power, Load Energy (Total), CT Input (Total) and CT Output (Total).
- **Firmware Version**: Controller, BMS, Inverter and Bootloader.
- **Faults**: EMS, BMS, INV and MPPT (PV models), each with its error code in hex and the decoded flag names.
- **WiFi**: signal history with a per-day picker.

The main status is polled every 30 seconds. Slow-changing values (WiFi, BLE, energy counters, firmware and faults) are refreshed every fifth poll, and the device clock is read once an hour.

### Control

- Operating mode select: Auto, Manual or UPS. Selecting Manual leaves the stored time slots untouched; AI and Passive are configured in the Marstek app and are read-only here.
- Discharge depth (DOD) number, 30-88 %.
- Maximum charge power and Maximum Grid power selects. Each offers the 800 W baseline plus the model's highest tier; the full documented list is available through the service.
- Bluetooth lock and front-panel LED switches.
- Restart button for the EMS controller.
- Sync device time button, kept unless the firmware reports `Time.Get`/`Time.Set` as unsupported, plus the clock modes described below.
- Manual schedule through the `marstek.set_manual_schedule` service or the panel editor.

### Marstek panel

The integration adds a **Marstek** entry to the sidebar. It shows one device at a time, with a picker when several are configured, and works without administrator rights.

- Power and SOC chart with *Now*, *Today* and *Month* ranges. Battery charge and discharge use separate series, SOC has its own right-hand axis, and PV production is added on Venus A/D. The month range draws daily charge and discharge bars.
- Grid/Load/CT lifetime totals, decoded fault cards, and a WiFi signal history with a per-day picker.
- Device settings: work mode, DOD, maximum charge power, maximum Grid power, device time, LED and Bluetooth lock, and device restart.
- Firmware card with the versions the device reports.
- Manual schedule editor: weekday mask, time window and signed power per row, with a charge/discharge choice. The table is prefilled from the device's own readback and kept across restarts.
- Notifications settings for the Telegram bot (administrator only).

Charts read Home Assistant Recorder history, and the month range uses long-term statistics, so the Recorder integration must be enabled for them to show data.

## Firmware differences

Older firmware answers some documented methods with *method not found* (`Err.Get` on some Venus A builds, for example). The integration takes that answer as final only: entities that depend on the missing method are not created (fault sensors, clock offset, sync button), and panel rows that need `Sys.GetInfo` show *Not supported by this firmware* instead of a sheet. A timeout, a malformed reply or a missing field is never treated as "unsupported", so a weak Wi-Fi link cannot silently hide a control.

Nothing is inferred from version numbers. After a firmware update, wait 2–3 minutes for the device to come back online, then press **Restart** (it clears the stored capability verdicts and rebuilds the entity set on the next poll) or reload the integration. If a method that used to work stops answering and the device also reports a new firmware version, the integration re-reads the version and reloads the entry by itself.

`Time.Get`/`Time.Set`, `Sys.GetInfo`, `Set.MaxChargePower` and `Err.Get` are newer methods, so older firmware may not answer them.

## Prerequisites

Home Assistant **2026.10** or newer is required, which also means Python **3.14.2** or newer (Home Assistant raised that floor in 2026.10). This is the same minimum `hacs.json` declares, so HACS refuses to install on an older version, and the integration imports `homeassistant.helpers.target.TargetSelection` (added in 2026.1), so older releases fail to load it at all.

1. Your Marstek device is connected to the same LAN as Home Assistant.
2. The **local API** feature is enabled in the Marstek mobile app.
3. The device listens on UDP port `30000` by default. If you configured a custom port (the API recommends `49152`–`65535`), enter it during manual setup; automatic discovery only searches port `30000`.

## Installation

Marstek is a custom integration, not part of Home Assistant Core, so it does not appear in the *Add Integration* dialog until it is installed and Home Assistant has restarted.

1. Install the custom component with one of these methods:
   - **HACS (recommended)**: if **Marstek** is not listed in the HACS search yet, add `https://github.com/MarstekEnergy/ha_marstek` to HACS as a custom repository (category: *Integration*), then install **Marstek** from HACS.
   - **Manual**: copy `custom_components/marstek` into the `custom_components` directory of your Home Assistant configuration.
2. Restart Home Assistant.
3. Go to **Settings -> Devices & Services -> Add Integration**.
4. Search for **Marstek** and select it.
5. Choose *Search for devices on the local network* to discover devices, or *Enter device IP address* to add one manually with its UDP port.
6. Select the discovered device (or enter the address) and finish setup.

The device must expose a stable MAC address. A static IP (or DHCP reservation) is recommended for long-term reliability. After switching between WiFi and Ethernet, use **Reconfigure** on the integration entry to update the address; the entry, its entities and their history are kept.

### Updating

- **HACS**: open HACS, select **Marstek** and use *Update* (or *Redownload* from the three-dot menu), then restart Home Assistant.
- **Manual**: replace `custom_components/marstek` with the files from the new release and restart Home Assistant.

The restart is required because the Python modules are only loaded on startup. The config entry, its entities and their history are kept, so there is nothing to reconfigure; entities that a release adds appear after the restart, and ones it removes disappear. If the sidebar panel still shows the old layout, hard-refresh the page (Ctrl+Shift+R, or Cmd+Shift+R on macOS) so the browser fetches the new `panel.js`.

## Configuration

### Telegram notifications

The integration runs one Telegram bot for all Marstek devices. Polling only starts after a token is saved under **Device Settings -> Notifications** in the panel. Those settings are administrator-only at the API: reading the snapshot, saving and sending a test message are all rejected for a non-admin user, so the row is visible but has nothing to show. The token can also be removed from the same sheet.

- The bot token and an optional HTTP proxy are saved from the panel. A changed token is validated with `getMe` before anything is written; a proxy-only save does not re-check the token.
- Chats are authorized per device: a chat only receives the alerts and `/energy` chart of the device it was approved under, and chats that message the bot without approval appear in the panel as pending. With a single configured device an unbound chat is treated as belonging to it; with two or more devices such a chat gets nothing.
- Low battery alerts use one threshold (20 % by default) and a repeat interval (15 minutes by default; `0` disables repeats). The *Only when discharging* rule is on by default and can be turned off. Thresholds re-arm 2 % above the level, so a battery hovering at the threshold does not spam.
- `/energy` charts today, `/energy 11-30` or a full date (`2025-11-30`) charts that single day (not a multi-day range), `/id` prints the chat id, and `/help` lists the commands. A test message can also be sent from the panel, to the chats bound to the selected device.

The bot needs outbound HTTPS access to `api.telegram.org`; all other device communication stays local. Settings live in `.storage/marstek.telegram`, not in the config entry.

### Device clock

The device keeps its own clock, and that clock decides when its Manual time slots run and when its daily energy counters roll over. The integration reads it once an hour for the diagnostic *Device clock offset* sensor, and writes it only through the opt-in modes below or the **Sync now** button.

If the clock is off or a daylight-saving switch was missed, pick a clock mode from the Marstek panel: open the device page, tap the **Device Time** row in *Device Settings* and choose one of:

| Mode | Behaviour |
| --- | --- |
| *Off* (default) | No automatic correction; **Sync now** still writes on demand. |
| *On startup and reconnect* | Reads the clock when the integration loads (Home Assistant start, a reload, or the reload after the device was found at a new address) and writes it back when the offset is at least 60 s. |
| *Daily at 03:00* | The startup check again, plus one check a day at 03:00 Home Assistant local time, which also covers daylight-saving changes. |

`Time.Set` carries no time-zone field — its parameters are an instance id plus year, month, day, hour, minute and second — so the integration writes Home Assistant local wall-clock time, and a correction should only be enabled when Home Assistant and the device run in the same time zone. Automatic syncs skip and log an offset of at least 2 h that is within a minute of a whole number of hours, because that is usually a time-zone difference or a missed daylight-saving switch rather than drift. **Sync now** writes in that case too, because the user asked for it. The diagnostic *Device clock offset* sensor shows the current difference, positive when the device is ahead.

If the firmware does not implement `Time.Get`, the row stays in *Device Settings* but is greyed out with *Not supported*; while that verdict stands, no clock read or write is attempted.

## Services

The services and their parameters are documented in the bundled [Marstek Device Local API](<docs/Marstek Device Local API_EN (Rev3.1.2).pdf>) document.

## Security considerations

The Marstek local API is an unauthenticated local UDP protocol: a command packet carries only `id`, `method` and `params` — no token, nonce or signature. Until the device protocol or firmware documentation confirms an authentication mechanism, assume **any host that can reach the device's UDP port can send it control commands**, including mode changes and power limits.

- Do not port-forward the device's UDP port (default `30000`) to the internet, and do not expose it through a VPN or proxy reachable by untrusted clients.
- Keep devices on an isolated network segment (IoT VLAN/SSID) where only the Home Assistant host can reach the API port.
- Home Assistant binds an ephemeral local UDP port for replies (not `30000`); the device answers the source port the request came from. If you run a firewall, allow UDP between Home Assistant and the device rather than opening a fixed port on the Home Assistant host. The client checks that a unicast reply comes from the device it asked, but that protects *responses*, not the commands a device will accept.

## Debugging

Enable debug logging for the integration and the client library:

```yaml
logger:
  logs:
    custom_components.marstek: debug
    aiomarstek: debug
```

Debug logging is **not** redacted: it records the device IP and MAC, the setup unique id, and the full UDP response payloads. Turn it off once troubleshooting is finished, and remove IP, MAC and SSID values before sharing a log. Use diagnostics (below) when you need to attach something to a bug report.

### Diagnostics

On the device page (**Settings -> Devices & Services -> *your Marstek device* -> Download diagnostics**) you can download a snapshot of the device's config entry, the cached device info, the last status the coordinator received, the capability verdicts, the polling health, the device-clock reading and the integration/library versions. Hardware and network identifiers (IP, MAC, SSID, unique id) are redacted automatically, so the downloaded file is safe to attach to a bug report.

## Known limitations

- AI and Passive mode are configured in the Marstek app and are read-only here. Manual mode can be selected, but its schedule is edited through the service or the panel.
- Venus C and Venus E mini are not supported yet; support for more models, including these, is planned.
- The Maximum charge power and Maximum Grid power selects offer only the 800 W baseline and the model's highest tier. The service accepts the full documented list (800, 1200, 1500, 2200, 2500 W) where the model supports it.
- Without `Sys.GetInfo`, the panel marks the DOD, maximum charge power and maximum Grid power rows as *Not supported by this firmware*; without `Err.Get`, fault sensors and fault cards are unavailable; without `Time.Get`/`Time.Set`, the clock row is disabled.
- The panel needs the Recorder integration. The month chart additionally needs long-term statistics, and the raw-history ranges are limited by your Recorder retention.
- The Telegram bot needs outbound HTTPS to `api.telegram.org`. A proxy can be configured in the panel.
- After enabling the local API in the Marstek app, do not control the device from the app and this integration at the same time; overlapping commands can conflict.
- A device can stop answering one UDP source port until it is power-cycled; the integration detects this and rebinds automatically, but the final recovery may need a power cycle.

## Development

The integration targets Home Assistant 2026.10 and Python 3.14. It imports `aiomarstek==0.3.2` and `icmplib==3.0.4`, and the test suite uses `pytest-homeassistant-custom-component`.

```bash
python -m pytest
python -m mypy
ruff check .
ruff format --check .
codespell custom_components tests README.md
npm run test:js
```

The panel is plain ES modules and CSS with no build step; ECharts and the date picker are vendored under `custom_components/marstek/frontend/`. The GitHub workflow runs lint, the frontend tests, pytest with coverage and mypy.

## Acknowledgements

We would like to thank [@DominusEcho](https://github.com/DominusEcho), [@uid0c0der](https://github.com/uid0c0der) and [@craimasjien](https://github.com/craimasjien) for their contributions to this integration.

## License

MIT — see [LICENSE](LICENSE).
