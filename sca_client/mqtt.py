"""Minimal MQTT 3.1.1 client, QoS 0, anonymous, TLS. Enough for pub/sub."""

import socket
import ssl
import struct
import threading
import traceback

from .util import log
from .state import BridgeError


def _mqtt_len(n):
    out = bytearray()
    while True:
        b = n % 128
        n //= 128
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _mqtt_str(s):
    b = s.encode("utf-8")
    return struct.pack(">H", len(b)) + b


class RelayMqtt:
    """Minimal MQTT 3.1.1 client, QoS 0, anonymous, TLS. Enough for pub/sub."""

    def __init__(self, host, port, client_id, on_message):
        self.on_message = on_message
        raw = socket.create_connection((host, port), timeout=15)
        ctx = ssl.create_default_context()
        self.s = ctx.wrap_socket(raw, server_hostname=host)
        self.s.settimeout(None)  # blocking reads; close() unblocks the reader
        self.lock = threading.Lock()
        self._pid = 1
        self._stop = threading.Event()
        payload = _mqtt_str(client_id)
        vh = _mqtt_str("MQTT") + b"\x04\x02\x00\x3c"
        pkt = b"\x10" + _mqtt_len(len(vh) + len(payload)) + vh + payload
        self._send_raw(pkt)
        typ, body = self._recv_packet()
        if typ != 0x20 or len(body) < 2 or body[1] != 0:
            raise BridgeError("MQTT connect refused (type=%s body=%s)" % (typ, body.hex()))
        threading.Thread(target=self._reader, daemon=True).start()
        threading.Thread(target=self._pinger, daemon=True).start()

    def _send_raw(self, data):
        with self.lock:
            self.s.sendall(data)

    def _recv_exact(self, n):
        buf = bytearray()
        while len(buf) < n:
            chunk = self.s.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("mqtt connection closed")
            buf += chunk
        return bytes(buf)

    def _recv_packet(self):
        hdr = self._recv_exact(1)[0]
        mult = 1
        length = 0
        while True:
            b = self._recv_exact(1)[0]
            length += (b & 0x7F) * mult
            mult *= 128
            if not b & 0x80:
                break
        body = self._recv_exact(length) if length else b""
        return hdr & 0xF0, body

    def subscribe(self, topic):
        self._pid += 1
        payload = struct.pack(">H", self._pid) + _mqtt_str(topic) + b"\x00"
        self._send_raw(b"\x82" + _mqtt_len(len(payload)) + payload)

    def publish(self, topic, data):
        if isinstance(data, str):
            data = data.encode("utf-8")
        payload = _mqtt_str(topic) + data
        self._send_raw(b"\x30" + _mqtt_len(len(payload)) + payload)

    def _reader(self):
        try:
            while not self._stop.is_set():
                typ, body = self._recv_packet()
                if typ == 0x30:
                    tlen = struct.unpack(">H", body[:2])[0]
                    topic = body[2:2 + tlen].decode("utf-8", "replace")
                    try:
                        self.on_message(topic, body[2 + tlen:])
                    except Exception:
                        # One bad message must never kill the reader thread.
                        log("relay handler error:\n" + traceback.format_exc())
        except Exception as e:
            if not self._stop.is_set():
                log("mqtt reader stopped: %s" % e)

    def _pinger(self):
        while not self._stop.wait(25):
            try:
                self._send_raw(b"\xc0\x00")
            except Exception:
                break

    def close(self):
        self._stop.set()
        try:
            self._send_raw(b"\xe0\x00")
        except Exception:
            pass
        try:
            self.s.close()
        except Exception:
            pass
