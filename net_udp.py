"""
net_udp.py -- the game's UDP connection, for when the page's Game settings say Connection: UDP.

UDP has no connection and no delivery guarantee: each message is one datagram that arrives once, or never.
  - no framing needed: a datagram keeps its edges, one datagram = one JSON object
  - no "connected" state: the server just remembers the address a login came from, and forgets it after
    SESSION_TIMEOUT seconds of silence (so clients ping when quiet)
  - anyone can put any return address on a datagram, so after login every datagram carries the session key
    the server handed out ("k"). a forged packet without the right key is thrown away
  - nothing is resent: a lost move is a lost move. (only login and subscribe are retried, the game can't start without them)

  client -> server   {"op": "login", "user", "password", "client_id", "will"}   then every datagram: {"k": key, ...}
                     {"op": "sub", "topics": [...]}  {"op": "pub", "topic", "payload", "retain"}  {"op": "ping"}  {"op": "bye"}
  server -> client   {"op": "login_ok", "k": key} | {"op": "login_fail", "why"}   {"op": "suback"}  {"op": "pong"}
                     {"op": "msg", "topic", "payload"}   {"op": "who"} (= "I don't know you": log in again)

UdpClient copies the paho calls the game uses, like TcpClient, so nothing else has to change.
"""
import json
import socket
import threading
import time
from types import SimpleNamespace

from net_tcp import ReasonCode

MAX_DGRAM = 8192         # this pc / a lan: fine. on the open internet keep datagrams under ~1200 bytes
PING_EVERY = 10          # quiet this long: ping, so the server keeps our session
SERVER_SILENT = 20       # nothing from the server for this long: assume it forgot us (restart) and log in again
TRIES, TRY_WAIT = 4, 1.0


def encode(obj):
    data = json.dumps(obj, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    if len(data) > MAX_DGRAM:
        raise ValueError('datagram too big')
    return data


def decode(data):
    obj = json.loads(data.decode('utf-8'))
    if not isinstance(obj, dict):
        raise ValueError('not a json object')
    return obj


class UdpClient:
    def __init__(self, user, client_id=None):
        self.user, self.client_id = user, client_id or 'rps-' + user
        self.password, self.will = '', None
        self.on_connect = self.on_message = self.on_disconnect = None
        self.host = self.port = None
        self.sock, self.key = None, None
        self.subs = []
        self.running, self.thread = False, None
        self.last_heard = 0.0
        self.send_lock = threading.Lock()

    def username_pw_set(self, user, password=None):
        self.user, self.password = user, password or ''

    def will_set(self, topic, payload=None, qos=0, retain=False):
        if isinstance(payload, (bytes, bytearray)):
            payload = payload.decode('utf-8', errors='replace')
        self.will = {'topic': topic, 'payload': payload if isinstance(payload, str) else ''}

    def tls_set(self, *a, **k):
        raise ValueError('TLS is only for the mqtt connection')

    # ---- "connecting" = logging in: there is no connection to open ----
    def connect(self, host, port, keepalive=60):
        self.host, self.port = host, port
        self._login()
        return 0

    def _login(self):
        if self.sock is None:
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.sock.connect((self.host, self.port))   # for udp this only sets the default address + filters replies
        hello = encode({'op': 'login', 'user': self.user, 'password': self.password, 'client_id': self.client_id, 'will': self.will})
        self.sock.settimeout(TRY_WAIT)
        for _ in range(TRIES):                          # the login datagram itself can get lost: try again
            try:
                self.sock.send(hello)
                while True:
                    reply = decode(self.sock.recv(MAX_DGRAM))
                    if reply.get('op') == 'login_ok' and isinstance(reply.get('k'), str):
                        self.key, self.last_heard = reply['k'], time.monotonic()
                        self.sock.settimeout(1.0)
                        return
                    if reply.get('op') == 'login_fail':
                        raise ConnectionRefusedError(reply.get('why', 'login refused'))
            except socket.timeout:
                continue
            except ConnectionResetError:                # windows: nobody listening on that port (yet)
                time.sleep(TRY_WAIT)
            except ValueError:
                continue
        raise ConnectionRefusedError('no answer from the udp game server')

    def _send(self, obj):
        if self.sock is None or self.key is None:
            raise OSError('not logged in')
        obj['k'] = self.key
        with self.send_lock:
            self.sock.send(encode(obj))

    def subscribe(self, topics, qos=0):
        if isinstance(topics, str):
            topics = [topics]
        names = [t[0] if isinstance(t, (tuple, list)) else t for t in topics]
        self.subs = list(dict.fromkeys(self.subs + names))
        try:
            self._send({'op': 'sub', 'topics': names})
            return 0, 1
        except (OSError, ValueError):
            return 4, None

    def publish(self, topic, payload=None, qos=0, retain=False):
        if isinstance(payload, (bytes, bytearray)):
            payload = payload.decode('utf-8', errors='replace')
        try:
            self._send({'op': 'pub', 'topic': topic, 'payload': payload if isinstance(payload, str) else '', 'retain': bool(retain)})
            return SimpleNamespace(rc=0)   # "sent" -- udp can't know if it arrived
        except (OSError, ValueError):
            return SimpleNamespace(rc=4)

    def disconnect(self):
        self.running = False
        try:
            self._send({'op': 'bye'})
        except (OSError, ValueError):
            pass
        self.key = None
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None

    # ---- the receive loop ----
    def loop_start(self):
        self.running = True
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def loop_stop(self):
        self.running = False

    def loop_forever(self):
        self.running = True
        self._loop()

    def _relogin(self):
        self.key = None
        if self.on_disconnect:
            self.on_disconnect(self, None, {}, ReasonCode(1, 'the server forgot us'), None)
        wait = 1
        while self.running:
            try:
                self._login()
                return True
            except (OSError, ConnectionRefusedError):
                time.sleep(wait)
                wait = min(10, wait * 2)
        return False

    def _loop(self):
        if self.key is None and not self._relogin():
            return
        if self.on_connect:
            self.on_connect(self, None, {}, ReasonCode(0), None)
        last_sent_ping = time.monotonic()
        while self.running:
            now = time.monotonic()
            if now - self.last_heard > SERVER_SILENT:
                if not self._relogin():
                    return
                if self.subs:
                    self.subscribe(self.subs)
                if self.on_connect:
                    self.on_connect(self, None, {}, ReasonCode(0), None)
                continue
            if now - last_sent_ping > PING_EVERY:
                try:
                    self._send({'op': 'ping'})
                except (OSError, ValueError):
                    pass
                last_sent_ping = now
            try:
                obj = decode(self.sock.recv(MAX_DGRAM))
            except socket.timeout:
                continue
            except (OSError, ValueError):
                time.sleep(0.2)          # bad datagram, or windows reporting an unreachable port: keep going
                continue
            self.last_heard = time.monotonic()
            op = obj.get('op')
            if op == 'who':              # the server restarted or timed us out
                self.last_heard = 0
            elif op == 'msg' and isinstance(obj.get('topic'), str) and isinstance(obj.get('payload'), str) and self.on_message:
                try:
                    self.on_message(self, None, SimpleNamespace(topic=obj['topic'], payload=obj['payload'].encode('utf-8'), qos=0, retain=False))
                except Exception:
                    pass
