# Media Remote

Flask web app + CLI scripts to stream media to **Anycast DLNA dongles** and **Google Chromecast** devices.

## Web Interface

```
pip install requests flask pychromecast
python dlna_web_interface.py
```

Open `http://127.0.0.1:5500`. Features:

- **Scan** — discovers both DLNA + Chromecast devices on your LAN simultaneously
- **Play/Pause/Stop/Resume**
- **Seek** — drag bar or +/-10s buttons
- **Volume** — slider (0–100) + mute toggle
- **Codecs** — view supported formats (DLNA only)
- **Content-type auto-detection** — reads MIME from URL extension
- **Device type badges** — CC (Chromecast) / DLNA (Anycast)

## Standalone .exe (no Python needed)

```
dist/dlna_remote.exe
```

Double-click or run from terminal, then open `http://127.0.0.1:5500`.

## CLI Scripts

| Script | Purpose |
|---|---|
| `dlna_send_webvideo.py` | Sends any media URL directly to an Anycast dongle |
| `dlna_send_audio.py` | Plays an audio stream via ffmpeg |
| `dlna_send_video.py` | Plays a screen+audio stream via ffmpeg |

## Quick Start (CLI)

1. Edit `device_base_url` and `image_url` in the script to match your dongle's IP.
2. For streaming scripts, run ffmpeg first, then the Python script in another terminal.

### Windows

```
pip install requests
python dlna_send_webvideo.py
```

## Dependencies

```bash
pip install requests flask pychromecast
```

For the standalone build:

```bash
pip install pyinstaller
pyinstaller --onefile --add-data "templates;templates" --add-data "static;static" --name dlna_remote dlna_web_interface.py
```

## How It Works

- **Anycast**: SOAP/UPnP over HTTP POST to AVTransport, RenderingControl, ConnectionManager services
- **Chromecast**: Persistent TCP socket via PyChromecast library (mDNS discovery)
- **Web UI**: Flask backend + vanilla JS frontend, polls `/api/status` every 2s

All device configuration happens at runtime via discovery — no hardcoded IPs needed.
