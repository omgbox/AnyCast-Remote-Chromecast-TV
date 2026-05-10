# AGENTS.md — Media Remote (AnyCast-Ubuntu)

## What this is

Flask web app + CLI scripts to send media to **Anycast DLNA dongles** and **Google Chromecast** devices. DLNA uses SOAP/UPnP over HTTP; Chromecast uses PyChromecast (persistent TCP + mDNS).

## How it works

- **DLNA**: HTTP POST with SOAP XML to AVTransport (`SetAVTransportURI` → `Play`), RenderingControl (volume), ConnectionManager (codecs)
- **Chromecast**: PyChromecast library — `play_media()` / `pause()` / `seek()` / `set_volume()` on a persistent socket client
- **Discovery**: DLNA via SSDP multicast (`M-SEARCH`); Chromecast via mDNS (`Zeroconf`). Both run in parallel on `/api/discover`

## Files

| File | Purpose |
|---|---|
| `dlna_web_interface.py` | **Flask app** — 12 API routes + dual backend dispatch (DLNA + Chromecast) |
| `chromecast_controller.py` | Thread-safe PyChromecast wrapper |
| `templates/index.html` | Single-page web UI (vanilla JS) |
| `static/style.css` | Dark theme CSS |
| `dlna_send_audio.py` | CLI: audio stream to Anycast |
| `dlna_send_video.py` | CLI: screen+audio to Anycast |
| `dlna_send_webvideo.py` | CLI: direct URL to Anycast |

## API endpoints

| Endpoint | Methods | Purpose |
|---|---|---|
| `/` | GET | Web UI |
| `/api/play` | POST | `{"url": "...", "content_type": "..."}` |
| `/api/pause` | POST | Pause |
| `/api/resume` | POST | Resume (no URI needed) |
| `/api/stop` | POST | Stop |
| `/api/seek` | POST | `{"position": "hh:mm:ss"}` |
| `/api/status` | GET | State, position, duration, progress, volume, muted |
| `/api/volume` | GET/POST | Get or set `{"level": 0-100}`, `{"muted": true/false}` |
| `/api/codecs` | GET | Formats (DLNA only — empty for Chromecast) |
| `/api/device` | GET | Current device config + type |
| `/api/discover` | GET | Merged DLNA + Chromecast discovery |
| `/api/configure` | POST | `{"device_type": "anycast"|"chromecast", ...}` |

## Key facts

- **Device type** stored in `device_config["device_type"]` — routes API calls to DLNA helpers or `ccontroller`
- **Content type** auto-detected from URL extension via `MIME_TYPES` dict (both frontend and backend); Chromecast requires it, DLNA ignores it
- **ChromecastController** uses `get_chromecast_from_host()` to connect directly (no second zeroconf scan); each discovery uses a fresh `Zeroconf()` instance closed in `finally`
- **Volume** for Chromecast maps 0-100 → 0.0-1.0; DLNA uses integer 0-100 via RenderingControl SOAP
- **Seek** for Chromecast converts hh:mm:ss → float seconds; DLNA sends SOAP Seek with `REL_TIME`
- **Discovery** runs SSDP and mDNS in parallel threads, merges results with `type` field
- **Device filter**: Chromecast discovery filters `if ci.cast_type` to exclude non-Chromecast mDNS devices
- **Frontend** shows CC/DLNA badge on device items, auto-detects MIME type on URL input, sends `content_type` only for Chromecast

## Build

```bash
pip install pyinstaller
pyinstaller --onefile --add-data "templates;templates" --add-data "static;static" --name dlna_remote dlna_web_interface.py
```

## Dependencies

`pip install requests flask pychromecast`

PyChromecast 14.x requires Python ≥ 3.11. Depends on `protobuf`, `zeroconf`, `casttube`.

## Critical context

- Chromecast `get_chromecast_from_host()` takes tuple `(host, port, UUID, model_name, friendly_name)` — avoids zeroconf lifecycle issues
- `get_chromecast_from_cast_info()` needs a live `Zeroconf()` instance — use `get_chromecast_from_host()` instead
- Anycast mDNS may advertise with `cast_type='group'` — filtered by `if ci.cast_type` but still appears as "chromecast" type in merged discovery
- Flask restart needed after backend changes; `TEMPLATES_AUTO_RELOAD` handles frontend change detection
