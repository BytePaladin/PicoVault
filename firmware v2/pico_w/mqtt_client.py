"""Async MQTTS bridge with SNI (:8883), LWT ('offline'), QoS=0 publishes, and auto-reconnect."""

import gc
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
from lib.umqtt_simple import MQTTClient


class PicoMqttBridge:
    """Connects KioskStateMachine to EMQX Cloud Serverless over MQTTS."""

    def __init__(self, secrets, state_machine, cam_uart=None, on_command_applied=None):
        self.kiosk_id = str(secrets.get("kiosk_id") or config.DEFAULT_KIOSK_ID)
        self.prefix = "smartlocker/" + self.kiosk_id
        self.host = str(secrets["emqx_host"]).strip()
        self.port = int(secrets.get("emqx_port") or 8883)
        self.username = secrets.get("emqx_username") or None
        self.password = secrets.get("emqx_password") or None
        self.sm = state_machine
        self.cam_uart = cam_uart
        self.on_command_applied = on_command_applied

        self.client_id = "pico-w-%s" % self.kiosk_id
        self.client = None
        self.connected = False
        self._last_ping_s = 0.0
        self._backoff_s = 2

    def _create_client(self):
        gc.collect()
        client = MQTTClient(
            client_id=self.client_id,
            server=self.host,
            port=self.port,
            user=self.username,
            password=self.password,
            keepalive=config.MQTT_KEEPALIVE_S,
            ssl=True,
            ssl_params={"server_hostname": self.host},
        )
        client.set_last_will(self.prefix + "/status", "offline", retain=True, qos=0)
        client.set_callback(self._on_message)
        return client

    def connect(self):
        """Establish TLS MQTTS session, subscribe to /cmd, and publish 'online' + retained state."""
        client = self._create_client()
        client.connect(clean_session=True)
        self.client = client
        client.subscribe(self.prefix + "/cmd", qos=0)
        client.publish(self.prefix + "/status", "online", retain=True, qos=0)
        self.connected = True
        self._backoff_s = 2
        self._last_ping_s = time.monotonic() if hasattr(time, "monotonic") else time.time()
        self.publish_state()
        return True

    def disconnect(self):
        if self.client is not None:
            try:
                if self.connected:
                    self.client.publish(self.prefix + "/status", "offline", retain=True, qos=0)
            except Exception:
                pass
            self.client.disconnect()
        self.connected = False
        self.client = None

    def _on_message(self, topic, msg_bytes):
        try:
            payload = json.loads(msg_bytes.decode("utf-8"))
        except Exception:
            return
        result = self.sm.handle_command(payload)
        self.emit_result(result)
        if self.on_command_applied is not None:
            self.on_command_applied(payload, result)

    def publish_state(self):
        if not self.connected or self.client is None:
            return
        body = json.dumps(self.sm.to_public_state())
        self.client.publish(self.prefix + "/state", body, retain=True, qos=0)

    def publish_event(self, ev):
        if not self.connected or self.client is None:
            return
        self.client.publish(self.prefix + "/events", json.dumps(ev), retain=False, qos=0)

    def publish_media(self, media_msg):
        if not self.connected or self.client is None:
            return
        if not media_msg.get("url"):
            return
        self.client.publish(self.prefix + "/media", json.dumps(media_msg), retain=False, qos=0)

    def publish_response(self, client_id, resp):
        if not self.connected or self.client is None or not client_id or not resp:
            return
        topic = "%s/resp/%s" % (self.prefix, client_id)
        self.client.publish(topic, json.dumps(resp), retain=False, qos=0)

    async def _send_camera_delayed(self, req, delay_ms):
        """Wait for SG90 servo PWM detach before triggering ESP32-S3 capture to prevent 5V rail brownout."""
        try:
            await asyncio.sleep(delay_ms / 1000.0)
            if self.cam_uart is not None:
                self.cam_uart.send_json(req)
        except Exception:
            pass

    def _dispatch_camera_request(self, req, delay_camera_ms=0):
        if self.cam_uart is None:
            return
        if delay_camera_ms and delay_camera_ms > 0:
            try:
                asyncio.create_task(self._send_camera_delayed(req, delay_camera_ms))
                return
            except Exception:
                pass
        try:
            self.cam_uart.send_json(req)
        except Exception:
            pass

    def emit_result(self, result, delay_camera_ms=0):
        """Dispatch response, events, media, UART camera requests, and retained state."""
        if not result:
            return

        for req in result.get("camera_requests", []):
            self._dispatch_camera_request(req, delay_camera_ms=delay_camera_ms)

        try:
            client_id = result.get("client_id")
            resp = result.get("response")
            if client_id and resp:
                self.publish_response(client_id, resp)

            for ev in result.get("events", []):
                self.publish_event(ev)

            for media_msg in result.get("media", []):
                self.publish_media(media_msg)

            if result.get("state_changed"):
                self.publish_state()
        except Exception:
            self.mark_disconnected()

    def poll_once(self, now_s=None):
        """Check incoming MQTT messages and send keepalive ping when needed."""
        if not self.connected or self.client is None:
            return False

        now = now_s if now_s is not None else (time.monotonic() if hasattr(time, "monotonic") else time.time())
        try:
            # Drain up to 4 queued broker messages without starving sensors/keypad
            for _ in range(4):
                pkt = self.client.check_msg()
                if pkt is None:
                    break
            if (now - self._last_ping_s) >= config.MQTT_PING_INTERVAL_S:
                self.client.ping()
                self._last_ping_s = now
            return True
        except Exception:
            self.mark_disconnected()
            return False

    def mark_disconnected(self):
        self.connected = False
        if self.client is not None:
            try:
                self.client.disconnect()
            except Exception:
                pass
            self.client = None

    def next_backoff_s(self):
        delay = self._backoff_s
        self._backoff_s = min(30, self._backoff_s * 2)
        return delay
