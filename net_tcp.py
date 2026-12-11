"""
net_tcp.py -- the game's TCP connection, for when the page's Game settings say Connection: TCP.

the wire: one JSON object per line ("newline framing"). TCP is a byte stream with no message edges, so the newline
is what tells the receiver where one message ends and the next begins.

  client -> server   {"op": "login", "user": "alice", "password": "...", "client_id": "rps-alice", "will": {"topic", "payload"}}
                     {"op": "sub", "topics": ["rps/round", ...]}
                     {"op": "pub", "topic": "rps/moves/alice", "payload": "{...}", "retain": false}
                     {"op": "ping"}   (when quiet, so the server knows we're alive)      {"op": "bye"}
  server -> client   {"op": "login_ok"} | {"op": "login_fail", "why": "..."}
                     {"op": "msg", "topic": "...", "payload": "..."}        {"op": "pong"}

TcpClient copies the bits of the paho mqtt client the game uses (connect, subscribe, publish, will_set, on_connect,
on_message, loop_forever...), so bots, the scoreboard and cheater.py run unchanged on either connection.
"""
import json
import socket
import threading
import time
from types import SimpleNamespace

MAX_LINE = 8192          # longest line either side accepts
PING_EVERY = 20          # seconds of quiet before the client pings
LOGIN_WAIT = 5


def encode(obj):
    return (json.dumps(obj, separators=(',', ':'), ensure_ascii=False) + '\n').encode('utf-8')


class LineReader:
    """turns a byte stream into lines. TCP may deliver half a line or three lines in one recv: this handles both"""

    def __init__(self, sock, max_line=MAX_LINE):
        self.sock, self.max_line, self.buf = sock, max_line, b''

    def read(self):
        """-> one decoded JSON object (dict), None at end of stream. raises ValueError on a bad or oversized line,
        socket.timeout when nothing arrived in time"""
        while b'\n' not in self.buf:
            if len(self.buf) > self.max_line:
                raise ValueError('line too long')
            chunk = self.sock.recv(4096)
            if not chunk:
                return None
            self.buf += chunk
        line, self.buf = self.buf.split(b'\n', 1)
        if len(line) > self.max_line:
            raise ValueError('line too long')
        obj = json.loads(line.decode('utf-8'))
        if not isinstance(obj, dict):
            raise ValueError('not a json object')
        return obj


class ReasonCode:
    """paho-style result: 0 = ok. compares equal to an int like paho's ReasonCode does"""

    def __init__(self, value, why=''):
        self.value, self.why = value, why

    @property
    def is_failure(self):
        return self.value != 0

    def __eq__(self, other):
        return self.value == (other.value if isinstance(other, ReasonCode) else other)

    def __ne__(self, other):
        return not self == other

    def __hash__(self):
        return hash(self.value)

    def __str__(self):
        return 'Success' if self.value == 0 else (self.why or 'refused')


class TcpClient:
    def __init__(self, user, client_id=None):
        self.user, self.client_id = user, client_id or 'rps-' + user
        self.password, self.will = '', None
        self.on_connect = self.on_message = self.on_disconnect = None
        self.host = self.port = None
        self.sock, self.reader = None, None
        self.send_lock = threading.Lock()
        self.running, self.thread = False, None
        self.connected_once = False

    # ---- paho-style setup ----
    def username_pw_set(self, user, password=None):
        self.user, self.password = user, password or ''

    def will_set(self, topic, payload=None, qos=0, retain=False):
        if isinstance(payload, (bytes, bytearray)):
            payload = payload.decode('utf-8', errors='replace')
        self.will = {'topic': topic, 'payload': payload if isinstance(payload, str) else ''}

    def tls_set(self, *a, **k):
        raise ValueError('TLS is only for the mqtt connection')

    # ---- connection ----
    def connect(self, host, port, keepalive=60):
        """open the connection and log in now (like paho, a dead server raises here)"""
        self.host, self.port = host, port
        self._open()
        return 0

    def _open(self):
        sock = socket.create_connection((self.host, self.port), timeout=LOGIN_WAIT)
        try:
            sock.sendall(encode({'op': 'login', 'user': self.user, 'password': self.password,
                                 'client_id': self.client_id, 'will': self.will}))
            reader = LineReader(sock)
            reply = reader.read()
            if not reply or reply.get('op') != 'login_ok':
                raise ConnectionRefusedError((reply or {}).get('why', 'the server closed the connection'))
        except Exception:
            sock.close()
            raise
        sock.settimeout(PING_EVERY)
        self.sock, self.reader = sock, reader

    def _send(self, obj):
        sock = self.sock
        if sock is None:
            raise OSError('not connected')
        with self.send_lock:
            sock.sendall(encode(obj))

    def subscribe(self, topics, qos=0):
        if isinstance(topics, str):
            topics = [topics]
        names = [t[0] if isinstance(t, (tuple, list)) else t for t in topics]
        try:
            self._send({'op': 'sub', 'topics': names})
            return 0, 1
        except OSError:
            return 4, None   # paho: MQTT_ERR_NO_CONN

    def publish(self, topic, payload=None, qos=0, retain=False):
        if isinstance(payload, (bytes, bytearray)):
            payload = payload.decode('utf-8', errors='replace')
        try:
            self._send({'op': 'pub', 'topic': topic, 'payload': payload if isinstance(payload, str) else '', 'retain': bool(retain)})
            return SimpleNamespace(rc=0)
        except OSError:
            return SimpleNamespace(rc=4)

    def disconnect(self):
        self.running = False
        try:
            self._send({'op': 'bye'})   # a clean goodbye: the server will NOT send our last will
        except OSError:
            pass
        self._close()

    def _close(self):
        sock, self.sock = self.sock, None
        if sock:
            try:
                sock.close()
            except OSError:
                pass

    # ---- the network loop ----
    def loop_start(self):
        self.running = True
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def loop_stop(self):
        self.running = False

    def loop_forever(self):
        self.running = True
        self._loop()

    def _loop(self):
        wait = 1
        while self.running:
            if self.sock is None:
                try:
                    self._open()
                    wait = 1
                except OSError:
                    time.sleep(wait)
                    wait = min(10, wait * 2)   # back off: 1, 2, 4, 8, 10 s
                    continue
            if self.on_connect:
                self.on_connect(self, None, {}, ReasonCode(0), None)
            reason = 'connection closed'
            try:
                while self.running:
                    try:
                        obj = self.reader.read()
                    except socket.timeout:
                        self._send({'op': 'ping'})   # quiet for a while: keepalive
                        continue
                    if obj is None:
                        break
                    if obj.get('op') == 'msg' and isinstance(obj.get('topic'), str) and isinstance(obj.get('payload'), str):
                        if self.on_message:
                            msg = SimpleNamespace(topic=obj['topic'], payload=obj['payload'].encode('utf-8'), qos=1, retain=False)
                            try:
                                self.on_message(self, None, msg)
                            except Exception:
                                pass   # one bad message must not end the connection
            except (OSError, ValueError) as exc:
                reason = str(exc) or exc.__class__.__name__
            self._close()
            if self.on_disconnect and self.running:
                self.on_disconnect(self, None, {}, ReasonCode(1, reason), None)
            if self.running:
                time.sleep(wait)
                wait = min(10, wait * 2)
