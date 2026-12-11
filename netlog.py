"""
netlog.py -- what the tcp / udp game server did on the network, for the page's Learn panels.

with mqtt the scoreboard reads mosquitto's own log. with tcp and udp there is no broker, so the game server writes
its own: connections opening, logins, every message and who it went to, packets lost (udp), blocked messages,
connections dropped. every 0.3 s the batch goes to the scoreboard on the topic rps/net/log (only the 'web' login may
read it). like the broker log it holds topics and sizes, never a message's content, so it can't give a move away.
"""
import json
import threading
import time
from collections import deque

LOG_TOPIC = 'rps/net/log'
CHUNK = 3500                 # bytes per batch (the hub's limit is 4 KB)
FLUSH_EVERY = 0.3


class NetLog:
    def __init__(self, transport, publish, clock=lambda: time.strftime('%H:%M:%S')):
        self.transport, self.publish, self.clock = transport, publish, clock
        self.buf = deque(maxlen=300)
        self.lock = threading.Lock()

    def event(self, kind, **info):
        """record one thing that happened. topics under rps/net are the log itself: never logged (no feedback loop)"""
        if str(info.get('topic', '')).startswith('rps/net'):
            return
        item = {'kind': kind, 'at': self.clock()}
        for k, v in info.items():
            if isinstance(v, (str, int, float, bool)) or v is None:
                item[k] = v if not isinstance(v, str) else v[:100]
            elif isinstance(v, (list, tuple)):
                item[k] = [str(x)[:40] for x in v][:16]
        with self.lock:
            self.buf.append(item)

    def flush(self):
        with self.lock:
            items, self.buf = list(self.buf), deque(maxlen=300)
        batch, size = [], 0
        for it in items:
            n = len(json.dumps(it))
            if batch and size + n > CHUNK:
                self._send(batch)
                batch, size = [], 0
            batch.append(it)
            size += n
        if batch:
            self._send(batch)
        return len(items)

    def _send(self, batch):
        self.publish(LOG_TOPIC, json.dumps({'transport': self.transport, 'events': batch}, separators=(',', ':')))

    def run_forever(self):
        while True:
            time.sleep(FLUSH_EVERY)
            try:
                self.flush()
            except Exception:
                pass   # learn mode must never stop the game server
