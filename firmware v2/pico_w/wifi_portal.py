"""Wi-Fi STA connector and 'PicoVault-Setup' AP captive portal for Pico W."""

import os
import socket
import time

try:
    import uasyncio as asyncio
except ImportError:
    import asyncio

try:
    import ujson as json
except ImportError:
    import json

import config


def load_secrets(path=config.SECRETS_FILE):
    """Load secrets.json from Flash, returning None if missing or malformed."""
    try:
        f = open(path, "r")
        try:
            data = json.loads(f.read())
        finally:
            f.close()
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    if not str(data.get("wifi_ssid") or "").strip() or not str(data.get("emqx_host") or "").strip():
        return None
    return data


def save_secrets(data, path=config.SECRETS_FILE):
    """Atomically persist secrets.json to Flash."""
    tmp_path = path + ".tmp"
    raw = json.dumps(data)
    f = open(tmp_path, "w")
    try:
        f.write(raw)
        if hasattr(f, "flush"):
            f.flush()
    finally:
        f.close()

    if hasattr(os, "replace"):
        os.replace(tmp_path, path)
    else:
        try:
            os.rename(tmp_path, path)
        except OSError:
            try:
                os.remove(path)
            except OSError:
                pass
            os.rename(tmp_path, path)


def _url_decode(s):
    s = s.replace("+", " ")
    out = bytearray()
    i = 0
    raw = s.encode("utf-8")
    while i < len(raw):
        if raw[i] == 37 and i + 2 < len(raw):  # '%'
            try:
                out.append(int(raw[i + 1:i + 3].decode("ascii"), 16))
                i += 3
                continue
            except Exception:
                pass
        out.append(raw[i])
        i += 1
    return out.decode("utf-8")


def parse_form_urlencoded(body_str):
    result = {}
    for pair in body_str.split("&"):
        if "=" not in pair:
            continue
        k, v = pair.split("=", 1)
        result[_url_decode(k)] = _url_decode(v).strip()
    return result


async def connect_wifi(ssid, password, timeout_s=config.WIFI_CONNECT_TIMEOUT_S, oled=None):
    """Connect Pico W CYW43 WLAN in STA mode."""
    import network

    wlan = network.WLAN(network.STA_IF)
    wlan.active(True)
    if wlan.isconnected():
        return True, wlan

    wlan.connect(ssid, password)
    deadline = time.time() + timeout_s
    dots = 0
    while time.time() < deadline:
        if wlan.isconnected():
            return True, wlan
        dots = (dots + 1) % 4
        if oled is not None:
            oled.show_lines(("PicoVault Boot", "WiFi Connecting", ssid[:16], "." * (dots + 1)))
        await asyncio.sleep(0.5)

    return wlan.isconnected(), wlan


def _html_escape(val):
    return (
        str(val or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _render_portal_html(existing=None):
    ex = existing or {}
    return (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>PicoVault Setup</title>"
        "<style>"
        "body{font-family:system-ui,sans-serif;background:#0f172a;color:#f8fafc;margin:0;padding:18px;}"
        ".card{max-width:420px;margin:0 auto;background:#1e293b;padding:20px;border-radius:12px;border:1px solid #334155;}"
        "h1{font-size:20px;margin:0 0 8px;color:#38bdf8;}p{font-size:13px;color:#94a3b8;margin:0 0 16px;}"
        "label{display:block;font-size:12px;margin:10px 0 4px;color:#cbd5e1;}"
        "input{width:100%;box-sizing:border-box;padding:10px;border-radius:8px;border:1px solid #475569;background:#0f172a;color:#fff;font-size:14px;}"
        "button{width:100%;margin-top:16px;padding:12px;border:0;border-radius:8px;background:#0284c7;color:#fff;font-weight:700;font-size:15px;cursor:pointer;}"
        "</style></head><body><div class='card'>"
        "<h1>PicoVault Wi-Fi & EMQX Setup</h1>"
        "<p>Configure network and broker credentials for this kiosk.</p>"
        "<form method='POST' action='/save'>"
        "<label>Wi-Fi SSID</label><input name='wifi_ssid' required value='" + _html_escape(ex.get("wifi_ssid")) + "'>"
        "<label>Wi-Fi Password</label><input name='wifi_password' type='password' value='" + _html_escape(ex.get("wifi_password")) + "'>"
        "<label>EMQX Host</label><input name='emqx_host' required value='" + _html_escape(ex.get("emqx_host")) + "'>"
        "<label>EMQX TLS Port</label><input name='emqx_port' type='number' value='" + _html_escape(ex.get("emqx_port", 8883)) + "'>"
        "<label>EMQX Username</label><input name='emqx_username' value='" + _html_escape(ex.get("emqx_username")) + "'>"
        "<label>EMQX Password</label><input name='emqx_password' type='password' value='" + _html_escape(ex.get("emqx_password")) + "'>"
        "<label>Kiosk ID</label><input name='kiosk_id' required value='" + _html_escape(ex.get("kiosk_id", config.DEFAULT_KIOSK_ID)) + "'>"
        "<button type='submit'>Save & Reboot Kiosk</button>"
        "</form></div></body></html>"
    )


async def _dns_captive_task(ap_ip=config.AP_IP):
    """Minimal UDP port 53 responder mapping all domains to 192.168.4.1."""
    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    udp.setblocking(False)
    try:
        udp.bind(("0.0.0.0", 53))
    except Exception:
        udp.close()
        return

    ip_bytes = bytes([int(x) for x in ap_ip.split(".")])
    try:
        while True:
            try:
                data, addr = udp.recvfrom(512)
                if len(data) >= 12:
                    # Transaction ID + standard response flags + 1 question + 1 answer
                    resp = bytearray()
                    resp.extend(data[:2])
                    resp.extend(b"\x81\x80")
                    resp.extend(data[4:6])
                    resp.extend(data[4:6])
                    resp.extend(b"\x00\x00\x00\x00")
                    # Question section starts at offset 12
                    idx = 12
                    while idx < len(data) and data[idx] != 0:
                        idx += data[idx] + 1
                    idx += 5  # null label + qtype(2) + qclass(2)
                    if idx <= len(data):
                        resp.extend(data[12:idx])
                        # Pointer to query name (0xC00C), Type A (1), Class IN (1), TTL 60s, RDLEN 4
                        resp.extend(b"\xC0\x0C\x00\x01\x00\x01\x00\x00\x00\x3C\x00\x04")
                        resp.extend(ip_bytes)
                        udp.sendto(bytes(resp), addr)
            except OSError:
                await asyncio.sleep(0.05)
    finally:
        udp.close()


async def start_setup_portal(oled=None, secrets_path=config.SECRETS_FILE):
    """Launch SoftAP 'PicoVault-Setup' captive portal and reboot once saved."""
    import machine
    import network

    sta = network.WLAN(network.STA_IF)
    sta.active(False)

    ap = network.WLAN(network.AP_IF)
    ap.active(True)
    try:
        ap.config(essid=config.AP_SSID, security=0)
    except Exception:
        ap.config(essid=config.AP_SSID)
    try:
        ap.ifconfig((config.AP_IP, "255.255.255.0", config.AP_IP, config.AP_IP))
    except Exception:
        pass

    ip = ap.ifconfig()[0]
    if oled is not None:
        oled.show_lines(("SETUP PORTAL", "Connect Wi-Fi:", config.AP_SSID, "Open browser:", ip))

    existing = load_secrets(secrets_path)
    saved_flag = {"done": False}

    async def handle_http(reader, writer):
        try:
            req_line = await reader.readline()
            if not req_line:
                return
            parts = req_line.decode("utf-8", "ignore").split()
            method = parts[0] if len(parts) > 0 else "GET"
            path = parts[1] if len(parts) > 1 else "/"

            content_len = 0
            while True:
                hdr = await reader.readline()
                if not hdr or hdr == b"\r\n":
                    break
                h_str = hdr.decode("utf-8", "ignore")
                if h_str.lower().startswith("content-length:"):
                    try:
                        content_len = int(h_str.split(":", 1)[1].strip())
                    except Exception:
                        content_len = 0

            if method == "POST" and path == "/save" and 0 < content_len <= 2048:
                body = await reader.readexactly(content_len) if hasattr(reader, "readexactly") else await reader.read(content_len)
                form = parse_form_urlencoded(body.decode("utf-8", "ignore"))
                if form.get("wifi_ssid") and form.get("emqx_host"):
                    new_secrets = {
                        "wifi_ssid": form["wifi_ssid"],
                        "wifi_password": form.get("wifi_password", ""),
                        "emqx_host": form["emqx_host"],
                        "emqx_port": int(form.get("emqx_port") or 8883),
                        "emqx_username": form.get("emqx_username", ""),
                        "emqx_password": form.get("emqx_password", ""),
                        "kiosk_id": form.get("kiosk_id") or config.DEFAULT_KIOSK_ID,
                    }
                    save_secrets(new_secrets, secrets_path)
                    saved_flag["done"] = True
                    msg = (
                        "HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nConnection: close\r\n\r\n"
                        "<html><body style='font-family:sans-serif;background:#0f172a;color:#fff;padding:24px;'>"
                        "<h2>Saved!</h2><p>PicoVault is rebooting and connecting to Wi-Fi...</p></body></html>"
                    )
                    writer.write(msg.encode("utf-8"))
                    await writer.drain()
                    return

            if path in ("/generate_204", "/hotspot-detect.html", "/ncsi.txt", "/connecttest.txt"):
                resp = "HTTP/1.1 302 Found\r\nLocation: http://%s/\r\nConnection: close\r\n\r\n" % ip
                writer.write(resp.encode("utf-8"))
                await writer.drain()
                return

            html = _render_portal_html(existing)
            writer.write(("HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nConnection: close\r\n\r\n" + html).encode("utf-8"))
            await writer.drain()
        except Exception:
            pass
        finally:
            try:
                writer.close()
                if hasattr(writer, "wait_closed"):
                    await writer.wait_closed()
            except Exception:
                pass

    dns_task = asyncio.create_task(_dns_captive_task(ip))
    server = await asyncio.start_server(handle_http, "0.0.0.0", 80)
    try:
        while not saved_flag["done"]:
            await asyncio.sleep(0.25)
        if oled is not None:
            oled.show_lines(("Secrets Saved!", "Rebooting...", "", ""))
        await asyncio.sleep(1.5)
        machine.reset()
    finally:
        dns_task.cancel()
        server.close()
