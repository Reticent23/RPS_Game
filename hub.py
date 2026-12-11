"""
hub.py -- the message switch inside the game server when the game runs WITHOUT the mqtt broker (tcp now, udp next).

it does the broker's job in a few lines, so the game code stays the same whatever the connection:
  - logins: the same user names as the broker (broker/acl), the same shared class password (config.PASSWORD)
  - the same rulebook: broker/acl is read here too, so 'mallory may only publish under her own name' holds on tcp
  - topics: a client subscribes to topics (+ = any one level, # = the rest), a publish goes to every allowed subscriber
  - retained: the last message on a retained topic (the game state) is handed to anyone who subscribes later
  - last will: if a client vanishes without saying goodbye, its will (rps/leave/NAME) is published for it

no sockets in here: a session is just a send function, so it can be tested without a network.
"""
import os
import re
import threading
from collections import deque

HERE = os.path.dirname(os.path.abspath(__file__))
ACL_FILE = os.path.join(HERE, 'broker', 'acl')
MAX_TOPIC = 100
MAX_PAYLOAD = 4096
MAX_SUBS = 32
TOPIC_RE = re.compile(r'[A-Za-z0-9_/+#-]{1,%d}' % MAX_TOPIC)


def topic_matches(filt, topic):
    """mqtt wildcard match: + = exactly one level, # = this level and everything under it"""
    f, t = filt.split('/'), topic.split('/')
    for i, part in enumerate(f):
        if part == '#':
            return True
        if i >= len(t) or (part != '+' and part != t[i]):
            return False
    return len(f) == len(t)


def load_acl(path=ACL_FILE):
    """the broker's acl file -> {user: {'read': [...], 'write': [...]}}, patterns (apply to every user, %u = the user)"""
    users, patterns, cur = {}, {'read': [], 'write': []}, None
    with open(path, encoding='utf-8') as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith('#'):   # comments are whole lines; '#' inside a rule is the wildcard
                continue
            parts = line.split()
            if parts[0] == 'user' and len(parts) == 2:
                cur = users.setdefault(parts[1], {'read': [], 'write': []})
            elif parts[0] in ('topic', 'pattern') and len(parts) in (2, 3):
                access, topic = (parts[1], parts[2]) if len(parts) == 3 else ('readwrite', parts[1])
                target = patterns if parts[0] == 'pattern' else cur
                if target is None:
                    continue
                for kind in ('read', 'write'):
                    if access in (kind, 'readwrite'):
                        target[kind].append(topic)
    return users, patterns


class Session:
    def __init__(self, sid, user, send, addr=''):
        self.sid, self.user, self.send, self.addr = sid, user, send, addr
        self.subs = []
        self.will = None          # (topic, payload) published if the client vanishes


class Hub:
    def __init__(self, password, acl=None, on_event=None):
        self.password = password
        self.users, self.patterns = acl if acl is not None else load_acl()
        self.sessions = {}
        self.retained = {}
        self.lock = threading.RLock()
        self.next_sid = 0
        self.on_event = on_event or (lambda kind, **info: None)   # learn mode hook: what the hub did
        self.blocked = deque(maxlen=50)

    # ---- the rulebook ----
    def allowed(self, user, kind, topic):
        rules = self.users.get(user, {}).get(kind, []) + [p.replace('%u', user) for p in self.patterns[kind]]
        return any(topic_matches(r, topic) for r in rules)

    # ---- sessions ----
    def login(self, user, password, send, addr=''):
        """-> Session, or None if the name/password is wrong (same logins as the broker)"""
        if not isinstance(user, str) or user not in self.users or password != self.password:
            self.on_event('login_refused', user=str(user)[:40], addr=addr)
            return None
        with self.lock:
            self.next_sid += 1
            s = Session(self.next_sid, user, send, addr)
            self.sessions[s.sid] = s
        self.on_event('login', user=user, addr=addr)
        return s

    def logout(self, session, clean):
        """clean = the client said goodbye. otherwise its last will goes out for it"""
        with self.lock:
            if self.sessions.pop(session.sid, None) is None:
                return
        self.on_event('logout', user=session.user, addr=session.addr, clean=clean)
        if not clean and session.will:
            self.publish(session, *session.will, retain=False, from_will=True)

    def set_will(self, session, topic, payload):
        if isinstance(topic, str) and TOPIC_RE.fullmatch(topic) and '+' not in topic and '#' not in topic \
                and isinstance(payload, str) and len(payload) <= MAX_PAYLOAD:
            session.will = (topic, payload)
            return True
        return False

    def subscribe(self, session, filters):
        """filters: list of topic filters. the retained message of every matching topic is sent right away"""
        got = []
        for f in filters:
            if isinstance(f, str) and TOPIC_RE.fullmatch(f) and len(session.subs) < MAX_SUBS and f not in session.subs:
                session.subs.append(f)
                got.append(f)
        with self.lock:
            retained = [(t, p) for t, p in self.retained.items() if any(topic_matches(f, t) for f in got)]
        for t, p in retained:
            if self.allowed(session.user, 'read', t):
                self._deliver(session, t, p)
        return got

    def publish(self, session, topic, payload, retain=False, from_will=False):
        """-> True if delivered (to nobody counts), False if the rulebook said no or the message is bad"""
        if not isinstance(topic, str) or not TOPIC_RE.fullmatch(topic) or '+' in topic or '#' in topic \
                or not isinstance(payload, str) or len(payload) > MAX_PAYLOAD:
            return False
        if not self.allowed(session.user, 'write', topic):
            self.blocked.appendleft((session.user, topic))
            self.on_event('denied', user=session.user, topic=topic, size=len(payload))
            return False
        with self.lock:
            if retain:
                self.retained[topic] = payload
            targets = [s for s in self.sessions.values()
                       if any(topic_matches(f, topic) for f in s.subs) and self.allowed(s.user, 'read', topic)]
        self.on_event('publish', user=session.user, topic=topic, size=len(payload),
                      to=[s.user for s in targets], will=from_will)
        for s in targets:
            self._deliver(s, topic, payload)
        return True

    def _deliver(self, session, topic, payload):
        try:
            session.send(topic, payload)
        except Exception:
            pass   # a broken client is dropped by its own connection, never by the sender
