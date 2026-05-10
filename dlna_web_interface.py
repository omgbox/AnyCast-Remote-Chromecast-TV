import os
import queue
import re
import socket
import sys
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from urllib.parse import urljoin, urlparse, parse_qs
import requests
from flask import Flask, render_template, request, jsonify, Response, stream_with_context
from chromecast_controller import ccontroller

PID_FILE = os.path.join(os.environ.get("TEMP", os.path.expanduser("~")), "dlna_remote.pid")

VERSION = "1.0.0"

app = Flask(__name__)
app.config["TEMPLATES_AUTO_RELOAD"] = True
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0

device_config = {
    "base_url": None,
    "control_url": None,
    "rendering_control_url": None,
    "connection_manager_url": None,
    "friendly_name": None,
    "uuid": None,
    "device_type": None,
}

MIME_TYPES = {
    ".mp4": "video/mp4", ".mkv": "video/x-matroska", ".webm": "video/webm",
    ".avi": "video/x-msvideo", ".mov": "video/quicktime", ".m4v": "video/mp4",
    ".flv": "video/x-flv", ".wmv": "video/x-ms-wmv", ".mpg": "video/mpeg",
    ".mpeg": "video/mpeg", ".ts": "video/mp2t", ".m3u8": "application/x-mpegURL",
    ".mp3": "audio/mpeg", ".aac": "audio/aac", ".wav": "audio/wav",
    ".flac": "audio/flac", ".ogg": "audio/ogg", ".wma": "audio/x-ms-wma",
    ".m4a": "audio/mp4", ".opus": "audio/opus",
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".gif": "image/gif",
}


def detect_content_type(url):
    """Detect MIME type from URL extension. Checks path first, then query params."""
    parsed = urlparse(url)
    ext = os.path.splitext(parsed.path)[1].lower()
    if ext in MIME_TYPES:
        return MIME_TYPES[ext]
    # Fallback: look for filename in query params (e.g. ?dn=file.mkv or ?url=magnet:...&dn=file.mkv)
    import urllib.parse
    qs = parse_qs(parsed.query)
    for values in qs.values():
        for v in values:
            # Try the raw value
            for key_ext in MIME_TYPES:
                if v.lower().endswith(key_ext):
                    return MIME_TYPES[key_ext]
            # Try URL-decoded value (handles double-encoded magnet URLs)
            try:
                decoded = urllib.parse.unquote(v)
                for key_ext in MIME_TYPES:
                    if decoded.lower().endswith(key_ext):
                        return MIME_TYPES[key_ext]
            except Exception:
                pass
            # Try searching for .ext patterns inside the value
            for key_ext in MIME_TYPES:
                if key_ext in decoded.lower():
                    return MIME_TYPES[key_ext]
    return "video/mp4"

current_url = ""

# --- Local streaming proxy for Chromecast (pre-buffered) ---

proxy_sessions = {}
proxy_sessions_lock = threading.Lock()

def get_local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except:
        return "127.0.0.1"
    finally:
        s.close()

def is_proxy_url(url):
    parsed = urlparse(url)
    if 'magnet:' in parsed.query.lower():
        return True
    if 'rsd.ovh' in parsed.netloc.lower() and 'magnet' in parsed.query.lower():
        return True
    return False

def _proxy_fetch(src_url, buf):
    """Background thread: download from rsd.ovh into a queue."""
    try:
        src = requests.get(src_url, stream=True, timeout=60)
        for chunk in src.iter_content(chunk_size=65536):
            if chunk:
                buf.put(chunk)
    except Exception:
        pass
    finally:
        buf.put(None)  # sentinel signals end

@app.route("/proxy/<session_id>")
def proxy_stream(session_id):
    with proxy_sessions_lock:
        info = proxy_sessions.get(session_id)
        if not info:
            return ("Session not found", 404)
    buf = info["buf"]
    ct = info.get("content_type", "video/mp4")

    def generate():
        while True:
            chunk = buf.get()
            if chunk is None:
                break
            yield chunk

    resp = Response(stream_with_context(generate()), status=200)
    resp.headers["Content-Type"] = ct
    resp.headers["Accept-Ranges"] = "bytes"
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Transfer-Encoding"] = "chunked"
    return resp

# --- SOAP / UPnP ---

SOAP_NS = {
    "s": "http://schemas.xmlsoap.org/soap/envelope/",
    "u": "urn:schemas-upnp-org:service:AVTransport:1",
}

SOAP_HEADERS = {
    "Content-Type": 'text/xml; charset="utf-8"',
}


def _soap(action, body):
    if not device_config["control_url"]:
        return 0, "No device configured"
    h = {**SOAP_HEADERS, "SOAPAction": f'"urn:schemas-upnp-org:service:AVTransport:1#{action}"'}
    try:
        r = requests.post(device_config["control_url"], data=body, headers=h, timeout=5)
        return r.status_code, r.text
    except requests.RequestException as e:
        return 0, str(e)


def _soap_rc(action, body):
    url = device_config.get("rendering_control_url")
    if not url:
        return 0, "No rendering control URL"
    h = {**SOAP_HEADERS, "SOAPAction": f'"urn:schemas-upnp-org:service:RenderingControl:1#{action}"'}
    try:
        r = requests.post(url, data=body, headers=h, timeout=5)
        return r.status_code, r.text
    except requests.RequestException as e:
        return 0, str(e)


def _time_to_sec(t):
    parts = list(map(int, t.split(":")))
    if len(parts) == 3:
        return parts[0] * 3600 + parts[1] * 60 + parts[2]
    if len(parts) == 2:
        return parts[0] * 60 + parts[1]
    return 0


def set_uri(url):
    body = f"""<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">
  <s:Body>
    <u:SetAVTransportURI xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">
      <InstanceID>0</InstanceID>
      <CurrentURI>{url}</CurrentURI>
      <CurrentURIMetaData></CurrentURIMetaData>
    </u:SetAVTransportURI>
  </s:Body>
</s:Envelope>"""
    return _soap("SetAVTransportURI", body)


def send_play():
    body = """<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">
  <s:Body>
    <u:Play xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">
      <InstanceID>0</InstanceID>
      <Speed>1</Speed>
    </u:Play>
  </s:Body>
</s:Envelope>"""
    return _soap("Play", body)


def send_pause():
    body = """<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">
  <s:Body>
    <u:Pause xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">
      <InstanceID>0</InstanceID>
    </u:Pause>
  </s:Body>
</s:Envelope>"""
    return _soap("Pause", body)


def send_stop():
    body = """<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">
  <s:Body>
    <u:Stop xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">
      <InstanceID>0</InstanceID>
    </u:Stop>
  </s:Body>
</s:Envelope>"""
    return _soap("Stop", body)


def send_seek(target):
    body = f"""<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">
  <s:Body>
    <u:Seek xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">
      <InstanceID>0</InstanceID>
      <Unit>REL_TIME</Unit>
      <Target>{target}</Target>
    </u:Seek>
  </s:Body>
</s:Envelope>"""
    return _soap("Seek", body)


def get_position():
    req_body = """<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">
  <s:Body>
    <u:GetPositionInfo xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">
      <InstanceID>0</InstanceID>
    </u:GetPositionInfo>
  </s:Body>
</s:Envelope>"""
    code, resp_text = _soap("GetPositionInfo", req_body)
    if code != 200:
        return "00:00:00", "00:00:00"
    try:
        root = ET.fromstring(resp_text)
        body_el = root.find(".//s:Body", SOAP_NS)
        if body_el is None:
            return "00:00:00", "00:00:00"
        resp = body_el.find("u:GetPositionInfoResponse", SOAP_NS)
        if resp is None:
            return "00:00:00", "00:00:00"
        dur_el = resp.find("TrackDuration")
        pos_el = resp.find("RelTime")
        dur = dur_el.text if dur_el is not None and dur_el.text else "00:00:00"
        pos = pos_el.text if pos_el is not None and pos_el.text else "00:00:00"
        return dur, pos
    except ET.ParseError:
        return "00:00:00", "00:00:00"


def get_transport_state():
    req_body = """<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">
  <s:Body>
    <u:GetTransportInfo xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">
      <InstanceID>0</InstanceID>
    </u:GetTransportInfo>
  </s:Body>
</s:Envelope>"""
    code, resp_text = _soap("GetTransportInfo", req_body)
    if code != 200:
        return "UNKNOWN"
    try:
        root = ET.fromstring(resp_text)
        body_el = root.find(".//s:Body", SOAP_NS)
        if body_el is None:
            return "UNKNOWN"
        resp = body_el.find("u:GetTransportInfoResponse", SOAP_NS)
        if resp is None:
            return "UNKNOWN"
        state_el = resp.find("CurrentTransportState")
        if state_el is not None and state_el.text:
            return state_el.text
    except ET.ParseError:
        pass
    return "UNKNOWN"


# --- RenderingControl (volume) ---

def get_volume():
    body = """<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">
  <s:Body>
    <u:GetVolume xmlns:u="urn:schemas-upnp-org:service:RenderingControl:1">
      <InstanceID>0</InstanceID>
      <Channel>Master</Channel>
    </u:GetVolume>
  </s:Body>
</s:Envelope>"""
    code, text = _soap_rc("GetVolume", body)
    if code != 200:
        return None
    try:
        root = ET.fromstring(text)
        ns = {"s": "http://schemas.xmlsoap.org/soap/envelope/",
              "u": "urn:schemas-upnp-org:service:RenderingControl:1"}
        body_el = root.find(".//s:Body", ns)
        if body_el is None:
            return None
        resp = body_el.find("u:GetVolumeResponse", ns)
        if resp is None:
            return None
        vol_el = resp.find("CurrentVolume")
        return int(vol_el.text) if vol_el is not None and vol_el.text else None
    except (ET.ParseError, ValueError):
        return None


def set_volume(level):
    level = max(0, min(100, int(level)))
    body = f"""<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">
  <s:Body>
    <u:SetVolume xmlns:u="urn:schemas-upnp-org:service:RenderingControl:1">
      <InstanceID>0</InstanceID>
      <Channel>Master</Channel>
      <DesiredVolume>{level}</DesiredVolume>
    </u:SetVolume>
  </s:Body>
</s:Envelope>"""
    return _soap_rc("SetVolume", body)


def get_mute():
    body = """<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">
  <s:Body>
    <u:GetMute xmlns:u="urn:schemas-upnp-org:service:RenderingControl:1">
      <InstanceID>0</InstanceID>
      <Channel>Master</Channel>
    </u:GetMute>
  </s:Body>
</s:Envelope>"""
    code, text = _soap_rc("GetMute", body)
    if code != 200:
        return None
    try:
        root = ET.fromstring(text)
        ns = {"s": "http://schemas.xmlsoap.org/soap/envelope/",
              "u": "urn:schemas-upnp-org:service:RenderingControl:1"}
        body_el = root.find(".//s:Body", ns)
        if body_el is None:
            return None
        resp = body_el.find("u:GetMuteResponse", ns)
        if resp is None:
            return None
        mute_el = resp.find("CurrentMute")
        if mute_el is not None and mute_el.text:
            return mute_el.text == "1"
        return None
    except (ET.ParseError, ValueError):
        return None


def set_mute(muted):
    val = "1" if muted else "0"
    body = f"""<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">
  <s:Body>
    <u:SetMute xmlns:u="urn:schemas-upnp-org:service:RenderingControl:1">
      <InstanceID>0</InstanceID>
      <Channel>Master</Channel>
      <DesiredMute>{val}</DesiredMute>
    </u:SetMute>
  </s:Body>
</s:Envelope>"""
    return _soap_rc("SetMute", body)


# --- ConnectionManager (codec info) ---

CM_NS = {
    "s": "http://schemas.xmlsoap.org/soap/envelope/",
    "u": "urn:schemas-upnp-org:service:ConnectionManager:1",
}


def _soap_cm(action, body):
    url = device_config.get("connection_manager_url")
    if not url:
        return 0, "No connection manager URL"
    h = {**SOAP_HEADERS, "SOAPAction": f'"urn:schemas-upnp-org:service:ConnectionManager:1#{action}"'}
    try:
        r = requests.post(url, data=body, headers=h, timeout=5)
        return r.status_code, r.text
    except requests.RequestException as e:
        return 0, str(e)


def get_protocol_info():
    body = """<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">
  <s:Body>
    <u:GetProtocolInfo xmlns:u="urn:schemas-upnp-org:service:ConnectionManager:1" />
  </s:Body>
</s:Envelope>"""
    code, text = _soap_cm("GetProtocolInfo", body)
    if code != 200:
        return None
    try:
        root = ET.fromstring(text)
        body_el = root.find(".//s:Body", CM_NS)
        if body_el is None:
            return None
        resp = body_el.find("u:GetProtocolInfoResponse", CM_NS)
        if resp is None:
            return None
        src = resp.find("Source")
        sink = resp.find("Sink")
        return {
            "source": src.text if src is not None and src.text else "",
            "sink": sink.text if sink is not None and sink.text else "",
        }
    except ET.ParseError:
        return None


def _parse_protocol_string(raw):
    entries = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        segments = part.split(":")
        entry = {
            "protocol": segments[0] if len(segments) > 0 else "",
            "network": segments[1] if len(segments) > 1 else "",
            "content_type": segments[2] if len(segments) > 2 and segments[2] else "*",
            "details": ":".join(segments[3:]) if len(segments) > 3 else "",
        }
        entries.append(entry)
    return entries


# --- Device discovery ---

def _parse_ssdp_headers(text):
    headers = {}
    for line in text.split("\r\n")[1:]:
        if ":" in line:
            key, _, val = line.partition(":")
            headers[key.strip().upper()] = val.strip()
    return headers


def _fetch_device_desc(base_url):
    try:
        r = requests.get(base_url, timeout=3)
        if r.status_code != 200:
            return None
        root = ET.fromstring(r.text)
        ns = {"d": "urn:schemas-upnp-org:device-1-0"}
        dev = root.find(".//d:device", ns)
        if dev is None:
            return None
        fn = dev.find("d:friendlyName", ns)
        udn = dev.find("d:UDN", ns)
        friendly_name = fn.text if fn is not None and fn.text else "Unknown"
        uuid = ""
        if udn is not None and udn.text:
            m = re.search(r"uuid:(.+)", udn.text)
            if m:
                uuid = m.group(1)
        control_url = None
        svcs = dev.find("d:serviceList", ns)
        if svcs is not None:
            for svc in svcs.findall("d:service", ns):
                st = svc.find("d:serviceType", ns)
                if st is not None and st.text and "AVTransport" in st.text:
                    cu = svc.find("d:controlURL", ns)
                    if cu is not None and cu.text:
                        control_url = urljoin(base_url, cu.text)
        return {
            "friendly_name": friendly_name,
            "uuid": uuid,
            "control_url": control_url,
        }
    except Exception:
        return None


def discover_devices():
    msg = (
        "M-SEARCH * HTTP/1.1\r\n"
        "HOST: 239.255.255.250:1900\r\n"
        "MAN: \"ssdp:discover\"\r\n"
        "MX: 3\r\n"
        "ST: ssdp:all\r\n"
        "\r\n"
    ).encode()

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.settimeout(4)
    try:
        sock.sendto(msg, ("239.255.255.250", 1900))
    except OSError:
        sock.close()
        return []
    raw = []
    try:
        while True:
            data, addr = sock.recvfrom(2048)
            raw.append((data, addr))
    except socket.timeout:
        pass
    finally:
        sock.close()

    candidates = {}
    for data, addr in raw:
        text = data.decode(errors="replace")
        hdrs = _parse_ssdp_headers(text)
        st = hdrs.get("ST", "")
        server = hdrs.get("SERVER", "")
        location = hdrs.get("LOCATION", "")
        usn = hdrs.get("USN", "")

        uuid_match = re.search(r"uuid:([a-f0-9\-]+)", usn, re.I)
        if not uuid_match:
            continue
        uuid = uuid_match.group(1)

        if uuid not in candidates:
            candidates[uuid] = {}

        if location and not candidates[uuid].get("location"):
            candidates[uuid]["location"] = location.rstrip("/")
            m = re.match(r"https?://([^:/]+)(?::(\d+))?", location)
            if m:
                candidates[uuid]["ip"] = m.group(1)
                candidates[uuid]["port"] = int(m.group(2)) if m.group(2) else 80

        if "MediaRenderer" in st:
            candidates[uuid]["is_media_renderer"] = True
        if "Intel MicroStack" in server:
            candidates[uuid]["is_anycast"] = True

    results = []
    for uuid, info in candidates.items():
        if not info.get("is_media_renderer") or not info.get("is_anycast"):
            continue
        location = info.get("location")
        if not location:
            continue
        desc = _fetch_device_desc(location)
        if desc is None:
            continue
        results.append({
            "uuid": uuid,
            "ip": info.get("ip", ""),
            "port": info.get("port", ""),
            "friendly_name": desc["friendly_name"],
            "base_url": location,
            "control_url": desc["control_url"],
        })
    return results


# --- Flask routes ---

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/device")
def api_device():
    dt = device_config.get("device_type")
    if dt == "chromecast":
        ci = ccontroller.get_device_info()
        return jsonify({
            "configured": ci["connected"],
            "device_type": "chromecast",
            "base_url": device_config["base_url"],
            "friendly_name": ci.get("friendly_name"),
            "uuid": device_config["uuid"],
            "host": ci.get("host"),
            "cast": ci,
        })
    return jsonify({
        "configured": device_config["base_url"] is not None,
        "device_type": device_config.get("device_type", "anycast"),
        "base_url": device_config["base_url"],
        "friendly_name": device_config["friendly_name"],
        "uuid": device_config["uuid"],
    })


@app.route("/api/codecs")
def api_codecs():
    if device_config.get("device_type") == "chromecast":
        return jsonify({"sink": [], "source": "", "raw": "", "message": "Codec listing not available for Chromecast"})
    if not device_config.get("connection_manager_url"):
        return jsonify({"sink": [], "source": "", "raw": ""})
    info = get_protocol_info()
    if info is None:
        return jsonify({"sink": [], "source": "", "raw": ""})
    parsed = _parse_protocol_string(info["sink"])
    return jsonify({
        "sink": parsed,
        "source": info["source"],
        "raw": info["sink"],
    })


@app.route("/api/discover")
def api_discover():
    results = {"devices": []}
    errors = []

    # Parallel scan: DLNA (SSDP) + Chromecast (mDNS)
    def scan_dlna():
        try:
            return discover_devices()
        except Exception as e:
            errors.append(f"DLNA: {e}")
            return []

    def scan_cc():
        try:
            return ccontroller.discover(timeout=5)
        except Exception as e:
            errors.append(f"Chromecast: {e}")
            return []

    threads = []
    dlna_result, cc_result = [], []

    def run_dlna():
        nonlocal dlna_result
        dlna_result = scan_dlna()

    def run_cc():
        nonlocal cc_result
        cc_result = scan_cc()

    t1 = threading.Thread(target=run_dlna)
    t2 = threading.Thread(target=run_cc)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    for d in dlna_result:
        d["type"] = "anycast"
        results["devices"].append(d)
    for d in cc_result:
        d["type"] = "chromecast"
        results["devices"].append(d)

    if errors:
        results["errors"] = errors
    return jsonify(results)


@app.route("/api/configure", methods=["POST"])
def api_configure():
    global current_url
    data = request.get_json(silent=True)
    if not data:
        return jsonify({"success": False, "error": "No data"}), 400

    device_type = data.get("device_type", "anycast")

    if device_type == "chromecast":
        uuid = data.get("uuid", "")
        host = data.get("host", "")
        if not uuid and not host:
            return jsonify({"success": False, "error": "Missing uuid or host"}), 400
        info = {
            "uuid": uuid,
            "host": host,
            "port": data.get("port", 8009),
            "model_name": data.get("model_name", ""),
            "friendly_name": data.get("friendly_name", "Chromecast"),
        }
        ok, msg = ccontroller.connect(info)
        if not ok:
            return jsonify({"success": False, "error": msg}), 502
        device_config["device_type"] = "chromecast"
        device_config["base_url"] = f"http://{host}:{data.get('port', 8009)}"
        device_config["control_url"] = None
        device_config["rendering_control_url"] = None
        device_config["connection_manager_url"] = None
        device_config["friendly_name"] = data.get("friendly_name", "Chromecast")
        device_config["uuid"] = uuid
        current_url = ""
        return jsonify({"success": True, "device": {
            "configured": True,
            "device_type": "chromecast",
            "friendly_name": data.get("friendly_name", "Chromecast"),
            "uuid": uuid,
            "host": host,
        }})

    # DLNA / Anycast
    base_url = data.get("base_url", "").rstrip("/")
    control_url = data.get("control_url", "")
    friendly_name = data.get("friendly_name", "Unknown")
    uuid = data.get("uuid", "")
    if not base_url or not control_url:
        return jsonify({"success": False, "error": "Missing base_url or control_url"}), 400
    ccontroller.disconnect()
    device_config["device_type"] = "anycast"
    device_config["base_url"] = base_url
    device_config["control_url"] = control_url
    device_config["rendering_control_url"] = f"{base_url}/RenderingControl/control"
    device_config["connection_manager_url"] = f"{base_url}/ConnectionManager/control"
    device_config["friendly_name"] = friendly_name
    device_config["uuid"] = uuid
    current_url = ""
    return jsonify({"success": True, "device": {
        "configured": True,
        "device_type": "anycast",
        "base_url": base_url,
        "friendly_name": friendly_name,
        "uuid": uuid,
    }})


@app.route("/api/play", methods=["POST"])
def api_play():
    global current_url
    data = request.get_json(silent=True)
    url = (data or {}).get("url", "").strip()
    if not url:
        return jsonify({"success": False, "error": "No URL provided"}), 400

    dt = device_config.get("device_type")

    if dt == "chromecast":
        content_type = detect_content_type(url)
        current_url = url

        play_url = url
        if is_proxy_url(url):
            session_id = str(uuid.uuid4())
            buf = queue.Queue(maxsize=200)
            t = threading.Thread(target=_proxy_fetch, args=(url, buf), daemon=True)
            t.start()
            with proxy_sessions_lock:
                proxy_sessions[session_id] = {"buf": buf, "content_type": content_type, "created": time.time()}
            local_ip = get_local_ip()
            play_url = f"http://{local_ip}:5500/proxy/{session_id}"

        ok, msg = ccontroller.play(play_url, content_type)
        if not ok:
            return jsonify({"success": False, "error": f"Chromecast play failed: {msg}"}), 502
        return jsonify({"success": True, "status": "playing"})

    # DLNA / Anycast
    if not device_config["control_url"]:
        return jsonify({"success": False, "error": "No device configured. Scan and select a device first."}), 400
    current_url = url
    code, msg = set_uri(url)
    if code != 200:
        return jsonify({"success": False, "error": f"SetAVTransportURI failed ({code}): {msg[:200]}"}), 502
    time.sleep(0.3)
    code2, msg2 = send_play()
    if code2 != 200:
        return jsonify({"success": False, "error": f"Play failed ({code2}): {msg2[:200]}"}), 502
    return jsonify({"success": True, "status": "playing"})


@app.route("/api/resume", methods=["POST"])
def api_resume():
    dt = device_config.get("device_type")
    if dt == "chromecast":
        ok, msg = ccontroller.resume()
        if not ok:
            return jsonify({"success": False, "error": f"Resume failed: {msg}"}), 502
        return jsonify({"success": True, "status": "playing"})
    if not device_config["control_url"]:
        return jsonify({"success": False, "error": "No device configured"}), 400
    code, msg = send_play()
    if code != 200:
        return jsonify({"success": False, "error": f"Resume failed ({code}): {msg[:200]}"}), 502
    return jsonify({"success": True, "status": "playing"})


@app.route("/api/pause", methods=["POST"])
def api_pause():
    if device_config.get("device_type") == "chromecast":
        ok, msg = ccontroller.pause()
        if not ok:
            return jsonify({"success": False, "error": f"Pause failed: {msg}"}), 502
        return jsonify({"success": True, "status": "paused"})
    code, msg = send_pause()
    if code != 200:
        return jsonify({"success": False, "error": f"Pause failed ({code}): {msg[:200]}"}), 502
    return jsonify({"success": True, "status": "paused"})


@app.route("/api/stop", methods=["POST"])
def api_stop():
    if device_config.get("device_type") == "chromecast":
        ok, msg = ccontroller.stop()
        if not ok:
            return jsonify({"success": False, "error": f"Stop failed: {msg}"}), 502
        return jsonify({"success": True, "status": "stopped"})
    code, msg = send_stop()
    if code != 200:
        return jsonify({"success": False, "error": f"Stop failed ({code}): {msg[:200]}"}), 502
    return jsonify({"success": True, "status": "stopped"})


@app.route("/api/seek", methods=["POST"])
def api_seek():
    data = request.get_json(silent=True)
    target = (data or {}).get("position", "00:00:00")
    if not re.match(r"^\d{2}:\d{2}:\d{2}$", target):
        return jsonify({"success": False, "error": "Invalid time format"}), 400
    parts = target.split(":")
    h, m, s = int(parts[0]), int(parts[1]), int(parts[2])
    if m > 59 or s > 59:
        return jsonify({"success": False, "error": "Minutes and seconds must be 0-59"}), 400
    seconds = h * 3600 + m * 60 + s
    if device_config.get("device_type") == "chromecast":
        ok, msg = ccontroller.seek(seconds)
        if not ok:
            return jsonify({"success": False, "error": f"Seek failed: {msg}"}), 502
        return jsonify({"success": True})
    code, msg = send_seek(target)
    if code != 200:
        return jsonify({"success": False, "error": f"Seek failed ({code}): {msg[:200]}"}), 502
    return jsonify({"success": True})


@app.route("/api/volume", methods=["GET", "POST"])
def api_volume():
    dt = device_config.get("device_type")

    if dt == "chromecast":
        if request.method == "GET":
            vol_data = ccontroller.get_status()
            return jsonify({"volume": vol_data.get("volume"), "muted": vol_data.get("muted")})
        data = request.get_json(silent=True)
        if not data:
            return jsonify({"success": False, "error": "No data"}), 400
        if "level" in data:
            level = data["level"]
            if not isinstance(level, int) or level < 0 or level > 100:
                return jsonify({"success": False, "error": "Volume must be 0-100"}), 400
            ok, msg = ccontroller.set_volume(level)
            if not ok:
                return jsonify({"success": False, "error": f"SetVolume failed: {msg}"}), 502
        if "muted" in data:
            ok, msg = ccontroller.set_volume_muted(bool(data["muted"]))
            if not ok:
                return jsonify({"success": False, "error": f"SetMute failed: {msg}"}), 502
        return jsonify({"success": True})

    # DLNA / Anycast
    if request.method == "GET":
        vol = get_volume()
        mute = get_mute()
        return jsonify({"volume": vol, "muted": mute})
    data = request.get_json(silent=True)
    if not data:
        return jsonify({"success": False, "error": "No data"}), 400
    if "level" in data:
        level = data["level"]
        if not isinstance(level, int) or level < 0 or level > 100:
            return jsonify({"success": False, "error": "Volume must be 0-100"}), 400
        code, msg = set_volume(level)
        if code != 200:
            return jsonify({"success": False, "error": f"SetVolume failed ({code}): {msg[:200]}"}), 502
    if "muted" in data:
        code, msg = set_mute(bool(data["muted"]))
        if code != 200:
            return jsonify({"success": False, "error": f"SetMute failed ({code}): {msg[:200]}"}), 502
    return jsonify({"success": True})


@app.route("/api/version")
def api_version():
    return jsonify({"version": VERSION})

@app.route("/api/status")
def api_status():
    if device_config.get("device_type") == "chromecast":
        return jsonify(ccontroller.get_status())
    if not device_config["control_url"]:
        return jsonify({"state": "NO_DEVICE", "duration": "00:00:00", "position": "00:00:00", "duration_sec": 0, "position_sec": 0, "progress": 0, "url": "", "volume": None, "muted": None})
    dur, pos = get_position()
    state = get_transport_state()
    dur_sec = _time_to_sec(dur)
    pos_sec = _time_to_sec(pos)
    pct = (pos_sec / dur_sec * 100) if dur_sec > 0 else 0
    vol, mute = None, None
    if device_config.get("rendering_control_url"):
        vol = get_volume()
        mute = get_mute()
    return jsonify({
        "state": state,
        "duration": dur,
        "position": pos,
        "duration_sec": dur_sec,
        "position_sec": pos_sec,
        "progress": round(pct, 1),
        "url": current_url,
        "volume": vol,
        "muted": mute,
    })


if __name__ == "__main__":
    # Single-instance guard: kill stale process if PID file exists
    if os.path.exists(PID_FILE):
        try:
            with open(PID_FILE) as f:
                old_pid = int(f.read().strip())
            try:
                os.kill(old_pid, 9)
            except (OSError, PermissionError):
                pass
        except (ValueError, OSError):
            pass
    with open(PID_FILE, "w") as f:
        f.write(str(os.getpid()))

    # Start proxy session cleanup thread
    def _cleanup_loop():
        while True:
            time.sleep(120)
            cutoff = time.time() - 600
            with proxy_sessions_lock:
                stale = [k for k, v in proxy_sessions.items() if v.get("created", 0) < cutoff]
                for k in stale:
                    del proxy_sessions[k]

    threading.Thread(target=_cleanup_loop, daemon=True).start()

    try:
        app.run(host="0.0.0.0", port=5500, debug=False)
    finally:
        try:
            os.remove(PID_FILE)
        except OSError:
            pass
