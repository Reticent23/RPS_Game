"""
learn.py -- the data behind the page's Learn switch. two sources, both read-only:

  1. the game's own mqtt messages (the scoreboard subscribes as 'web'): when each round is announced, when each
     player's move reaches the broker, when the result comes back, and each bot's reason for its pick
  2. the broker's log (broker/broker.log, debug level): every packet the broker handled, its QoS 1 acks, keepalive
     pings, connects, and every publish the ACL blocked

the one rule: nothing here may help a player cheat. move values are never stored, and a bot's reason (which gives
its move away) is held back until that round's result is out. the log never contains payloads, only topics and sizes.
"""
import os
import re
import threading
import time
from collections import deque

MAX_WHY = 160
try:
    from config import LEARN_MIN_ROUND as MIN_ROUND
except ImportError:
    MIN_ROUND = 3.0
FEED_SIZE, FLOW_SIZE, BLOCKED_SIZE = 60, 60, 12
NAME = r'[A-Za-z0-9_.-]{1,40}'
TOPIC = r"[^']{1,100}"

# broker log lines we use (mosquitto 2.x, log_timestamp_format %H:%M:%S)
RE_PUBLISH = re.compile(rf"^(?P<at>\d\d:\d\d:\d\d): (?P<what>Received|Sending|Denied) PUBLISH (?:from|to) (?P<client>{NAME}) "
                        rf"\(d\d, q(?P<qos>[012]), r(?P<retain>[01]), m(?P<mid>\d+), '(?P<topic>{TOPIC})', \.\.\. \((?P<size>\d+) bytes\)\)")
RE_PUBACK_OUT = re.compile(rf"^(?P<at>\d\d:\d\d:\d\d): Sending PUBACK to (?P<client>{NAME}) \(m(?P<mid>\d+), rc(?P<rc>\d+)\)")
RE_PING = re.compile(rf"^(?P<at>\d\d:\d\d:\d\d): Received PINGREQ from (?P<client>{NAME})")
RE_CONNECT = re.compile(rf"^(?P<at>\d\d:\d\d:\d\d): New client connected from (?P<addr>[0-9a-fA-F.:\[\]]{{1,60}}) as (?P<client>{NAME}) "
                        rf"\(p(?P<proto>\d), c\d, k(?P<keep>\d+)(?:, u'(?P<user>{NAME})')?\)")
RE_DISCONNECT = re.compile(rf"^(?P<at>\d\d:\d\d:\d\d): Client (?P<client>{NAME})(?: \[[^\]]{{1,60}}\])? (?P<how>disconnected|closed its connection)")


def blocked_reason(client, topic):
    """plain words for why the ACL said no"""
    user = client[4:] if client.startswith('rps-') else client
    parts = topic.split('/')
    if len(parts) == 3 and parts[0] == 'rps' and parts[1] in ('join', 'moves', 'leave', 'why') and parts[2] != user:
        return f'{user} may only publish under her own name, not as {parts[2]}' if user == 'mallory' else \
            f'{user} may only publish under its own name, not as {parts[2]}'
    if topic in ('rps/round', 'rps/results', 'rps/state'):
        return f'only the game server may publish {topic}'
    if topic.startswith('rps/admin/'):
        return 'only the scoreboard may change the game settings'
    return 'the broker ACL has no rule letting this login publish here'


class Learn:
    def __init__(self, now=time.perf_counter):   # perf_counter: windows' monotonic clock only ticks every ~15 ms
        self.now = now
        self.lock = threading.Lock()
        self.seq = 0
        self.flow = deque(maxlen=FLOW_SIZE)       # what the arena animates: round out, moves in, result out
        self.feed = deque(maxlen=FEED_SIZE)       # broker log, newest first
        self.blocked = deque(maxlen=BLOCKED_SIZE)
        self.round = None                         # {'round', 'seconds', 't0', 'arrivals': {name: ms}}
        self.timing = None                        # the last finished round's breakdown
        self.why_pending = {}                     # round -> {name: reason}, held until that round's result
        self.reasons = None                       # {'round', 'why': {name: reason}} for the last finished round
        self.log_seen = False
        self.pace = 'normal'                      # from rps/state: at 'learn' pace the referee holds rounds open a while

    def _next(self):
        self.seq += 1
        return self.seq

    def _ping(self, at, client):
        """keepalive pings come from every client all the time: back-to-back pings share one feed line"""
        top = self.feed[0] if self.feed else None
        if top and top['kind'] == 'ping':
            if client not in top['clients'] and len(top['clients']) < 16:
                top['clients'].append(client)
            top['at'] = at
            return
        self.feed.appendleft({'seq': self._next(), 'at': at, 'kind': 'ping', 'client': client, 'clients': [client]})

    def _flow(self, kind, name, topic):
        self.flow.append({'seq': self._next(), 'kind': kind, 'name': name, 'topic': topic})

    # ---- 1. the game's mqtt messages ----
    def on_message(self, topic, data):
        """topic = mqtt topic, data = the decoded json object (or None). move values are read past, never kept"""
        if not isinstance(topic, str):
            return
        parts = topic.split('/')
        with self.lock:
            t = self.now()
            if topic == 'rps/round' and isinstance(data, dict) and isinstance(data.get('round'), int):
                secs = data.get('seconds') if isinstance(data.get('seconds'), (int, float)) else 0
                self.round = {'round': data['round'], 'seconds': secs, 't0': t, 'arrivals': {}}
                self._flow('round', '', topic)
                for r in [r for r in self.why_pending if r < data['round'] - 1]:
                    del self.why_pending[r]       # reasons for rounds that never got a result
            elif len(parts) == 3 and parts[0] == 'rps' and parts[1] == 'moves':
                r = self.round
                if r and isinstance(data, dict) and data.get('round') == r['round'] and parts[2] not in r['arrivals'] \
                        and len(r['arrivals']) < 64:
                    r['arrivals'][parts[2][:40]] = round((t - r['t0']) * 1000)
                    self._flow('move', parts[2][:40], topic)
            elif len(parts) == 3 and parts[0] == 'rps' and parts[1] == 'why':
                # only for the round in progress, at most 64 players: held until that round's result
                if isinstance(data, dict) and isinstance(data.get('why'), str) and self.round \
                        and data.get('round') == self.round['round'] and not self.round.get('done'):
                    held = self.why_pending.setdefault(data['round'], {})
                    if len(held) < 64:
                        held[parts[2][:40]] = data['why'][:MAX_WHY]
                elif isinstance(data, dict) and isinstance(data.get('why'), str) and self.reasons \
                        and data.get('round') == self.reasons['round'] and len(self.reasons['why']) < 64:
                    # arrived just after the result: that round is over, so it can be shown right away
                    self.reasons['why'][parts[2][:40]] = data['why'][:MAX_WHY]
            elif topic == 'rps/state' and isinstance(data, dict):
                self.pace = 'learn' if data.get('pace') == 'learn' else 'normal'
            elif topic == 'rps/results' and isinstance(data, dict) and isinstance(data.get('round'), int):
                n = data['round']
                r = self.round
                if r and r['round'] == n:
                    result_ms = round((t - r['t0']) * 1000)
                    moves = sorted(r['arrivals'].items(), key=lambda kv: kv[1])
                    last = moves[-1][1] if moves else 0
                    # teaching pace: the referee keeps the round open until min_round, even if everyone already moved.
                    # that wait is shown on its own ('held'), so 'decide' stays the referee's real work + the result trip
                    floor = round(min(MIN_ROUND, r['seconds'] or MIN_ROUND) * 1000) if self.pace == 'learn' else 0
                    held = max(0, min(floor, result_ms) - last)
                    self.timing = {'round': n, 'seconds': r['seconds'], 'moves': [{'name': k, 'ms': v} for k, v in moves],
                                   'result_ms': result_ms, 'last_move_ms': last, 'held_ms': held,
                                   'decide_ms': max(0, result_ms - last - held),
                                   # the referee closes a round early once everyone moved; otherwise it waits for the clock
                                   'waited_for_clock': bool(r['seconds']) and result_ms >= r['seconds'] * 1000 - 250}
                    r['done'] = True
                self.reasons = {'round': n, 'why': self.why_pending.pop(n, {})}   # released only now
                self._flow('result', '', topic)

    # ---- 2b. tcp / udp: the game server's own network log (rps/net/log, see netlog.py) ----
    def on_net_log(self, data):
        """data = {'transport', 'events': [...]}. turned into the same feed / blocked / flow entries as the broker log"""
        if not isinstance(data, dict) or not isinstance(data.get('events'), list):
            return
        with self.lock:
            self.log_seen = True
            for ev in data['events'][:300]:
                if not isinstance(ev, dict):
                    continue
                kind, at = ev.get('kind'), str(ev.get('at', ''))[:8]
                user, topic = str(ev.get('user', ''))[:40], str(ev.get('topic', ''))[:100]
                size = ev.get('size') if isinstance(ev.get('size'), int) else 0
                if kind == 'publish':
                    to = [str(x)[:40] for x in ev.get('to', []) if isinstance(x, str)][:16] if isinstance(ev.get('to'), list) else []
                    self.feed.appendleft({'seq': self._next(), 'at': at, 'kind': 'in', 'client': user, 'topic': topic, 'qos': None,
                                          'size': size, 'mid': 0, 'acked': None, 'to': len(to), 'to_names': to, 'will': ev.get('will') is True})
                elif kind in ('denied', 'spoof'):
                    why = str(ev.get('why', ''))[:120] if kind == 'spoof' else blocked_reason(user, topic)
                    e = {'seq': self._next(), 'at': at, 'kind': 'denied', 'client': user or str(ev.get('addr', '?'))[:40],
                         'topic': topic, 'qos': None, 'size': size, 'why': why, 'spoof': kind == 'spoof'}
                    self.feed.appendleft(e)
                    self.blocked.appendleft(e)
                elif kind == 'lost':
                    out = ev.get('dir') == 'out'
                    self.feed.appendleft({'seq': self._next(), 'at': at, 'kind': 'lost', 'client': user, 'topic': topic,
                                          'size': size, 'out': out})
                    self._flow('lost_out' if out else 'lost_in', user, topic)
                elif kind == 'ping':
                    self._ping(at, user)
                elif kind in ('conn', 'login', 'login_refused', 'gone', 'loss'):
                    e = {'seq': self._next(), 'at': at, 'kind': kind, 'client': user or str(ev.get('addr', ''))[:40]}
                    if kind == 'gone':
                        e.update(why=str(ev.get('why', ''))[:60], clean=ev.get('clean') is True)
                    if kind == 'loss':
                        e['pct'] = ev.get('pct') if isinstance(ev.get('pct'), int) else 0
                    if kind in ('conn', 'login', 'login_refused'):
                        e['addr'] = str(ev.get('addr', ''))[:40]
                    self.feed.appendleft(e)

    # ---- 2. the broker's log ----
    def on_log_line(self, line):
        if not isinstance(line, str) or len(line) > 400:
            return
        with self.lock:
            self.log_seen = True
            m = RE_PUBLISH.match(line)
            if m:
                what, client, top = m['what'], m['client'], m['topic']
                if what == 'Received':
                    self.feed.appendleft({'seq': self._next(), 'at': m['at'], 'kind': 'in', 'client': client, 'topic': top,
                                          'qos': int(m['qos']), 'size': int(m['size']), 'mid': int(m['mid']), 'acked': False, 'to': 0,
                                          'to_names': []})
                elif what == 'Sending':
                    # the broker passing a message on to one subscriber: count it on the publish it came from
                    for e in self.feed:
                        if e['kind'] == 'in' and e['topic'] == top:
                            e['to'] += 1
                            if len(e['to_names']) < 16 and client not in e['to_names']:
                                e['to_names'].append(client)   # who it went to, so the page can name them
                            break
                else:
                    e = {'seq': self._next(), 'at': m['at'], 'kind': 'denied', 'client': client, 'topic': top,
                         'qos': int(m['qos']), 'size': int(m['size']), 'why': blocked_reason(client, top)}
                    self.feed.appendleft(e)
                    self.blocked.appendleft(e)
                return
            m = RE_PUBACK_OUT.match(line)
            if m:
                # QoS 1: the broker confirms it got the message. tick it on that client's publish
                for e in self.feed:
                    if e['kind'] == 'in' and e['client'] == m['client'] and e['mid'] == int(m['mid']):
                        e['acked'] = m['rc'] == '0'
                        break
                return
            m = RE_PING.match(line)
            if m:
                self._ping(m['at'], m['client'])
                return
            m = RE_CONNECT.match(line)
            if m:
                self.feed.appendleft({'seq': self._next(), 'at': m['at'], 'kind': 'connect', 'client': m['client'],
                                      'user': m['user'] or '', 'keep': int(m['keep']), 'proto': int(m['proto'])})
                return
            m = RE_DISCONNECT.match(line)
            if m:
                self.feed.appendleft({'seq': self._next(), 'at': m['at'], 'kind': 'disconnect', 'client': m['client']})

    def snapshot(self):
        with self.lock:
            r = self.round
            live = None
            if r and not r.get('done'):
                # who has moved so far this round and when: names and times only, never the move
                live = {'round': r['round'], 'moves': [{'name': k, 'ms': v} for k, v in sorted(r['arrivals'].items(), key=lambda kv: kv[1])]}
            return {'flow': list(self.flow), 'feed': list(self.feed)[:30], 'blocked': list(self.blocked)[:6],
                    'timing': self.timing, 'live': live, 'reasons': self.reasons, 'log_ok': self.log_seen}


class LogTail:
    """follows a growing text file (like tail -f) and hands each new line to on_line. survives the file being
    missing, wiped or recreated. starts at the end so an old log isn't replayed"""

    def __init__(self, path, on_line, every=0.25, max_read=262144):
        self.path, self.on_line, self.every, self.max_read = path, on_line, every, max_read
        self.pos, self.rest = None, ''

    def poll(self):
        try:
            size = os.path.getsize(self.path)
        except OSError:
            return 0
        if self.pos is None:
            self.pos = size                      # first look: skip what's already there
        if size < self.pos:
            self.pos, self.rest = 0, ''           # wiped (a new game started): read from the top
        if size == self.pos:
            return 0
        with open(self.path, 'rb') as f:
            f.seek(self.pos)
            chunk = f.read(min(self.max_read, size - self.pos))
        self.pos += len(chunk)
        text = self.rest + chunk.decode('utf-8', errors='replace')
        lines = text.split('\n')
        self.rest = lines.pop()[-400:]           # a half-written last line waits for the next poll
        for line in lines:
            self.on_line(line.rstrip('\r'))
        return len(lines)

    def run_forever(self):
        while True:
            try:
                self.poll()
            except Exception:
                pass                              # learn mode must never take the scoreboard down
            time.sleep(self.every)
