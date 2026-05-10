import threading
import logging
from uuid import UUID

import pychromecast
from pychromecast import discover_chromecasts, get_chromecast_from_host, stop_discovery

log = logging.getLogger(__name__)


class ChromecastController:
    """Thread-safe wrapper around PyChromecast for use in Flask."""

    def __init__(self):
        self._lock = threading.Lock()
        self._cast = None
        self._mc = None

    def discover(self, timeout=5):
        """Discover all Chromecasts. Returns list of dicts."""
        try:
            cast_infos, browser = discover_chromecasts(timeout=timeout)
            stop_discovery(browser)
            return [
                {
                    "type": "chromecast",
                    "uuid": str(ci.uuid),
                    "friendly_name": ci.friendly_name or "Unknown",
                    "model_name": ci.model_name or "",
                    "host": ci.host,
                    "port": ci.port,
                    "cast_type": ci.cast_type or "",
                    "manufacturer": ci.manufacturer or "",
                }
                for ci in cast_infos
                if ci.cast_type
            ]
        except Exception as e:
            log.error("Chromecast discovery failed: %s", e)
            return []

    def connect(self, info, timeout=10):
        """Connect to a Chromecast. `info` is a discovery dict."""
        with self._lock:
            self._disconnect_locked()
            try:
                host_uuid = UUID(info["uuid"]) if info.get("uuid") else None
                cast = get_chromecast_from_host(
                    (
                        info["host"],
                        info["port"],
                        host_uuid,
                        info.get("model_name"),
                        info.get("friendly_name"),
                    ),
                    timeout=timeout,
                )
                cast.wait()
                self._cast = cast
                self._mc = cast.media_controller
                return True, "Connected"
            except Exception as e:
                log.error("Chromecast connect failed: %s", e)
                return False, str(e)

    def disconnect(self):
        with self._lock:
            self._disconnect_locked()

    def is_connected(self):
        with self._lock:
            return self._cast is not None

    # ---- playback ----

    def play(self, url, content_type):
        with self._lock:
            if not self._cast:
                return False, "Not connected"
            try:
                self._mc.play_media(url, content_type)
                try:
                    self._mc.block_until_active(timeout=10)
                except Exception:
                    pass  # media may still load (proxy URLs need time), don't fail
                return True, "OK"
            except Exception as e:
                return False, str(e)

    def pause(self):
        with self._lock:
            if not self._mc:
                return False, "Not connected"
            try:
                self._mc.pause()
                return True, "OK"
            except Exception as e:
                return False, str(e)

    def resume(self):
        with self._lock:
            if not self._mc:
                return False, "Not connected"
            try:
                self._mc.play()
                return True, "OK"
            except Exception as e:
                return False, str(e)

    def stop(self):
        with self._lock:
            if not self._mc:
                return False, "Not connected"
            try:
                self._mc.stop()
                return True, "OK"
            except Exception as e:
                return False, str(e)

    def seek(self, seconds):
        with self._lock:
            if not self._mc:
                return False, "Not connected"
            try:
                self._mc.seek(seconds)
                return True, "OK"
            except Exception as e:
                return False, str(e)

    # ---- volume ----

    def set_volume(self, level):
        with self._lock:
            if not self._cast:
                return False, "Not connected"
            try:
                self._cast.set_volume(level / 100.0)
                return True, "OK"
            except Exception as e:
                return False, str(e)

    def set_volume_muted(self, muted):
        with self._lock:
            if not self._cast:
                return False, "Not connected"
            try:
                self._cast.set_volume_muted(muted)
                return True, "OK"
            except Exception as e:
                return False, str(e)

    # ---- status ----

    def get_status(self):
        with self._lock:
            if not self._cast:
                return self._empty_status()
            try:
                ms = self._mc.status
                cs = self._cast.status
                ps = ms.player_state if ms else "UNKNOWN"
                state = (
                    "PLAYING" if ps == "PLAYING" else
                    "PAUSED_PLAYBACK" if ps == "PAUSED" else
                    "BUFFERING" if ps in ("BUFFERING", "LOADING") else
                    "STOPPED" if ps in ("IDLE", "UNKNOWN") else
                    ps
                )
                pos = ms.current_time if ms else 0
                dur = ms.duration if (ms and ms.duration) else 0
                url = ms.content_id or ""
                return {
                    "state": state,
                    "position": self._fmt_time(pos),
                    "duration": self._fmt_time(dur),
                    "position_sec": int(pos),
                    "duration_sec": int(dur),
                    "progress": round((pos / dur * 100) if dur > 0 else 0, 1),
                    "url": url,
                    "volume": int(cs.volume_level * 100) if cs else None,
                    "muted": cs.volume_muted if cs else None,
                }
            except Exception as e:
                log.error("Chromecast status error: %s", e)
                return self._empty_status()

    def get_device_info(self):
        with self._lock:
            if not self._cast:
                return {"connected": False}
            try:
                ci = self._cast.cast_info
                return {
                    "connected": True,
                    "friendly_name": ci.friendly_name,
                    "model_name": ci.model_name,
                    "host": ci.host,
                    "port": ci.port,
                    "cast_type": ci.cast_type,
                    "manufacturer": ci.manufacturer,
                }
            except Exception as e:
                return {"connected": True, "error": str(e)}

    # ---- helpers ----

    def _disconnect_locked(self):
        if self._cast:
            try:
                self._cast.disconnect()
            except Exception:
                pass
            self._cast = None
            self._mc = None

    @staticmethod
    def _empty_status():
        return {
            "state": "NO_DEVICE",
            "position": "0:00:00",
            "duration": "0:00:00",
            "position_sec": 0,
            "duration_sec": 0,
            "progress": 0,
            "url": "",
            "volume": None,
            "muted": None,
        }

    @staticmethod
    def _fmt_time(s):
        s = int(s)
        h = s // 3600
        m = (s % 3600) // 60
        sec = s % 60
        return f"{h}:{m:02d}:{sec:02d}"


ccontroller = ChromecastController()
