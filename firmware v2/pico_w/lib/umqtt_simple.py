"""MicroPython MQTT v3.1.1 client with TLS SNI, LWT, QoS=0 publish, and safe non-blocking polling."""

import errno
import socket
import ssl
import struct

try:
    import uasyncio as asyncio
except ImportError:
    import asyncio

try:
    import uselect as select
except ImportError:
    try:
        import select
    except ImportError:
        select = None


# Idle socket errno values across RP2040 mbedTLS and desktop sockets
_IDLE_ERRNOS = set()
for _name in ("EAGAIN", "EWOULDBLOCK", "ETIMEDOUT", "EINPROGRESS"):
    _val = getattr(errno, _name, None)
    if _val is not None:
        _IDLE_ERRNOS.add(_val)
# Standard POSIX & mbedTLS idle codes (RP2040 uses -110 ETIMEDOUT, -26880 WANT_READ)
_IDLE_ERRNOS.update({11, 110, -11, -110, -26880, 10035})

_SSL_WANT_READ = getattr(ssl, "SSLWantReadError", None)


class MQTTException(Exception):
    pass


def _is_idle_socket_error(exc):
    if _SSL_WANT_READ is not None and isinstance(exc, _SSL_WANT_READ):
        return True
    if not isinstance(exc, OSError):
        return False
    code = exc.args[0] if exc.args else None
    if isinstance(code, int) and code in _IDLE_ERRNOS:
        return True
    msg = str(exc).lower()
    return (
        "want_read" in msg
        or "timed out" in msg
        or "eagain" in msg
        or "etimedout" in msg
        or "-26880" in msg
    )


def _encode_varlen(length):
    out = bytearray()
    while True:
        byte = length % 128
        length //= 128
        if length > 0:
            byte |= 0x80
        out.append(byte)
        if length == 0:
            break
    return bytes(out)


def _pack_str(data):
    if isinstance(data, str):
        data = data.encode("utf-8")
    return struct.pack("!H", len(data)) + data


class MQTTClient:
    def __init__(
        self,
        client_id,
        server,
        port=0,
        user=None,
        password=None,
        keepalive=30,
        ssl=False,
        ssl_params=None,
    ):
        if port == 0:
            port = 8883 if ssl else 1883
        self.client_id = client_id if isinstance(client_id, bytes) else str(client_id).encode("utf-8")
        self.server = server
        self.port = port
        self.user = user
        self.pswd = password
        self.keepalive = keepalive
        self.ssl = ssl
        self.ssl_params = dict(ssl_params) if ssl_params else {}
        self.sock = None
        self.pid = 0
        self.cb = None
        self.lw_topic = None
        self.lw_msg = None
        self.lw_qos = 0
        self.lw_retain = False

    def _new_pid(self):
        self.pid = (self.pid % 65535) + 1
        return self.pid

    def set_callback(self, f):
        self.cb = f

    def set_last_will(self, topic, msg, retain=False, qos=0):
        assert 0 <= qos <= 1
        assert topic
        self.lw_topic = topic.encode("utf-8") if isinstance(topic, str) else topic
        self.lw_msg = msg.encode("utf-8") if isinstance(msg, str) else msg
        self.lw_qos = qos
        self.lw_retain = retain

    def _wrap_tls(self, raw_sock):
        params = dict(self.ssl_params)
        server_hostname = params.pop("server_hostname", self.server)

        if hasattr(ssl, "SSLContext"):
            proto = getattr(ssl, "PROTOCOL_TLS_CLIENT", None)
            ctx = ssl.SSLContext(proto) if proto is not None else ssl.SSLContext()
            cert_reqs = params.pop("cert_reqs", None)
            ca_certs = params.pop("ca_certs", None) or params.pop("cadata", None)
            if ca_certs:
                if hasattr(ctx, "load_verify_locations"):
                    try:
                        ctx.load_verify_locations(cafile=ca_certs)
                    except OSError:
                        ctx.load_verify_locations(cadata=ca_certs)
            elif cert_reqs is None:
                # RP2040 MicroPython rarely ships a system CA store unless supplied
                if hasattr(ctx, "check_hostname"):
                    ctx.check_hostname = False
                if hasattr(ssl, "CERT_NONE"):
                    ctx.verify_mode = ssl.CERT_NONE
            if cert_reqs is not None:
                ctx.verify_mode = cert_reqs
            return ctx.wrap_socket(raw_sock, server_hostname=server_hostname)

        return ssl.wrap_socket(raw_sock, server_hostname=server_hostname, **params)

    def _build_connect_packet(self, clean_session=True):
        # MQTT 3.1.1 CONNECT variable header: Protocol Name "MQTT", Level 4
        var_hdr = bytearray(b"\x00\x04MQTT\x04")
        flags = 0x02 if clean_session else 0x00
        payload = bytearray(_pack_str(self.client_id))

        if self.lw_topic is not None:
            flags |= 0x04
            flags |= (self.lw_qos & 0x03) << 3
            if self.lw_retain:
                flags |= 0x20
            payload.extend(_pack_str(self.lw_topic))
            payload.extend(_pack_str(self.lw_msg or b""))

        if self.user is not None:
            flags |= 0x80
            payload.extend(_pack_str(self.user))
            if self.pswd is not None:
                flags |= 0x40
                payload.extend(_pack_str(self.pswd))

        var_hdr.append(flags)
        var_hdr.extend(struct.pack("!H", self.keepalive))
        body = bytes(var_hdr) + bytes(payload)
        return b"\x10" + _encode_varlen(len(body)) + body

    def _write_all(self, data):
        view = memoryview(data)
        sent_total = 0
        while sent_total < len(data):
            n = self.sock.write(view[sent_total:]) if hasattr(self.sock, "write") else self.sock.send(view[sent_total:])
            if n is None:
                continue
            if n == 0:
                raise MQTTException("Socket closed while writing")
            sent_total += n

    def _read_exact(self, n):
        buf = bytearray()
        while len(buf) < n:
            chunk = self.sock.read(n - len(buf)) if hasattr(self.sock, "read") else self.sock.recv(n - len(buf))
            if chunk is None:
                raise OSError(errno.EAGAIN if hasattr(errno, "EAGAIN") else 11)
            if len(chunk) == 0:
                raise MQTTException("Broker closed connection")
            buf.extend(chunk)
        return bytes(buf)

    def _read_varlen(self):
        mult = 1
        val = 0
        for _ in range(4):
            b = self._read_exact(1)[0]
            val += (b & 0x7F) * mult
            if (b & 0x80) == 0:
                return val
            mult *= 128
        raise MQTTException("Malformed MQTT remaining length")

    def _has_readable_data(self):
        if self.sock is None:
            return False
        if select is None:
            return True
        try:
            rlist, _, _ = select.select([self.sock], [], [], 0)
            return bool(rlist)
        except Exception:
            return True

    def connect(self, clean_session=True):
        addr_info = socket.getaddrinfo(self.server, self.port, 0, socket.SOCK_STREAM)[0]
        raw_sock = socket.socket(addr_info[0], addr_info[1], addr_info[2])
        raw_sock.settimeout(10)
        try:
            raw_sock.connect(addr_info[-1])
            if self.ssl:
                self.sock = self._wrap_tls(raw_sock)
            else:
                self.sock = raw_sock
            if hasattr(self.sock, "settimeout"):
                self.sock.settimeout(10)

            pkt = self._build_connect_packet(clean_session=clean_session)
            self._write_all(pkt)

            resp = self._read_exact(4)
            if resp[0] != 0x20 or resp[1] != 0x02:
                raise MQTTException("Unexpected CONNACK: %r" % (resp,))
            if resp[3] != 0:
                raise MQTTException("MQTT connect rejected, return code=%d" % resp[3])
            return bool(resp[2] & 0x01)
        except Exception:
            try:
                if self.sock is not None:
                    self.sock.close()
                else:
                    raw_sock.close()
            except Exception:
                pass
            self.sock = None
            raise

    def disconnect(self):
        if self.sock is None:
            return
        try:
            self._write_all(b"\xE0\x00")
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass
        self.sock = None

    def ping(self):
        if self.sock is None:
            raise MQTTException("Not connected")
        self._write_all(b"\xC0\x00")

    def publish(self, topic, msg, retain=False, qos=0):
        if self.sock is None:
            raise MQTTException("Not connected")
        if qos not in (0, 1):
            raise ValueError("Only QoS 0 or 1 supported")

        topic_b = topic.encode("utf-8") if isinstance(topic, str) else topic
        msg_b = msg.encode("utf-8") if isinstance(msg, str) else msg

        hdr_byte = 0x30 | ((qos & 0x03) << 1) | (0x01 if retain else 0x00)
        var_hdr = bytearray(_pack_str(topic_b))
        pid = None
        if qos == 1:
            pid = self._new_pid()
            var_hdr.extend(struct.pack("!H", pid))

        body = bytes(var_hdr) + msg_b
        pkt = bytes([hdr_byte]) + _encode_varlen(len(body)) + body
        self._write_all(pkt)

        if qos == 1:
            while True:
                op = self.wait_msg()
                if op == pid:
                    return

    def subscribe(self, topic, qos=0):
        if self.sock is None:
            raise MQTTException("Not connected")
        assert self.cb is not None, "Subscribe callback not set"
        topic_b = topic.encode("utf-8") if isinstance(topic, str) else topic
        pid = self._new_pid()
        payload = struct.pack("!H", pid) + _pack_str(topic_b) + bytes([qos & 0x03])
        self._write_all(b"\x82" + _encode_varlen(len(payload)) + payload)

        while True:
            op = self.wait_msg()
            if op == pid:
                return

    def wait_msg(self):
        if self.sock is None:
            raise MQTTException("Not connected")
        if hasattr(self.sock, "setblocking"):
            self.sock.setblocking(True)
        if hasattr(self.sock, "settimeout"):
            self.sock.settimeout(10)

        first = self._read_exact(1)[0]
        return self._handle_packet_after_header(first)

    def check_msg(self):
        """Non-blocking check for incoming MQTT packets.

        Cleanly returns None when the TLS or TCP socket is simply idle
        (EAGAIN / ETIMEDOUT / MBEDTLS_ERR_SSL_WANT_READ) so idle polls never
        cause false reconnects on RP2040.
        """
        if self.sock is None:
            raise MQTTException("Not connected")

        # Note: TLS records may already be buffered inside mbedTLS even when
        # select() sees nothing pending on the underlying socket, so we still
        # attempt a non-blocking 1-byte peek and handle idle errors gracefully.
        if hasattr(self.sock, "settimeout"):
            self.sock.settimeout(0)
        elif hasattr(self.sock, "setblocking"):
            self.sock.setblocking(False)

        try:
            first_bytes = self._read_exact(1)
        except Exception as exc:
            if _is_idle_socket_error(exc):
                return None
            raise

        # Once the first header byte arrives, give the remaining packet bytes a
        # short blocking timeout so fragmented TLS frames finish reliably.
        if hasattr(self.sock, "settimeout"):
            self.sock.settimeout(5)
        elif hasattr(self.sock, "setblocking"):
            self.sock.setblocking(True)

        return self._handle_packet_after_header(first_bytes[0])

    def _handle_packet_after_header(self, first):
        rem_len = self._read_varlen()
        pkt_type = first & 0xF0

        if pkt_type == 0xD0:  # PINGRESP
            if rem_len:
                self._read_exact(rem_len)
            return None

        if pkt_type == 0x40:  # PUBACK
            data = self._read_exact(rem_len)
            return struct.unpack("!H", data[:2])[0]

        if pkt_type == 0x90:  # SUBACK
            data = self._read_exact(rem_len)
            pid = struct.unpack("!H", data[:2])[0]
            if len(data) >= 3 and data[2] == 0x80:
                raise MQTTException("Subscription denied by broker")
            return pid

        if pkt_type == 0x30:  # PUBLISH
            qos = (first >> 1) & 0x03
            data = self._read_exact(rem_len)
            tlen = struct.unpack("!H", data[:2])[0]
            idx = 2
            topic = bytes(data[idx:idx + tlen])
            idx += tlen
            pid = None
            if qos > 0:
                pid = struct.unpack("!H", data[idx:idx + 2])[0]
                idx += 2
            msg = bytes(data[idx:])
            if self.cb is not None:
                self.cb(topic, msg)
            if qos == 1 and pid is not None:
                self._write_all(b"\x40\x02" + struct.pack("!H", pid))
            return pid

        if rem_len:
            self._read_exact(rem_len)
        return None
