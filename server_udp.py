"""
server_udp.py -- the game server when the page's Game settings say Connection: UDP. no broker, no connections:
every message is one datagram to (or from) this server's udp port.

  python server_udp.py        (play.py starts it for you)

the same referee, message checks (server_mqtt.py) and rulebook (broker/acl via hub.py) as the other two.
what udp changes, and what this server does about it:
  - no connection: a client 'exists' while datagrams keep coming. silent for SESSION_TIMEOUT s = gone, and its
    last will (a leave) is sent for it. clients ping every few seconds so that doesn't happen by accident
  - no proof of who sent a packet: the address on a datagram can be faked. each login gets a random session key
    and every later datagram must carry it. wrong or missing key = thrown away (and shown as blocked)
  - no delivery guarantee: the host's packet-loss slider (0-50 %) drops that share of the game's round, move and
    result datagrams on purpose, so you can watch what a lost packet does. joins, leaves and the scoreboard state are
    left alone, so the game stays playable. nothing is ever resent.
"""
import json
import logging
import random
import secrets
import socket
import threading
import time
from types import SimpleNamespace

import config
import server_mqtt as core
from hub import Hub
from net_udp import MAX_DGRAM, decode, encode
from netlog import NetLog
from referee import Referee

SESSION_TIMEOUT = 30          # seconds of silence before the server forgets a client
MAX_SESSIONS = 64
RATE, BURST = 50, 100         # datagrams per second per client
LOSSY_IN = ('rps/moves/',)               # topics the loss slider may drop on the way in...
LOSSY_OUT = ('rps/round', 'rps/results')  # ...and on the way out to each player

log = logging.getLogger('rps.udp.server')


def lossy(topic, kinds):
    return any(topic == k or (k.endswith('/') and topic.startswith(k)) for k in kinds)


class UdpServer:
    def __init__(self, hub, sock, netlog=None, rng=random.random):
        self.hub, self.sock, self.rng = hub, sock, rng
        self.netlog = netlog or NetLog('udp', lambda t, p: None)
        self.clients = {}             # addr -> {'session', 'key', 'seen', 'tokens', 'last'}
        self.lock = threading.Lock()
        self.loss = 0                 # percent

    # ---- the loss slider ----
    def set_loss(self, pct):
        if isinstance(pct, bool) or not isinstance(pct, int) or not 0 <= pct <= config.MAX_LOSS:
            return False
        self.loss = pct
        self.netlog.event('loss', pct=pct)
        return True

    def _dropped(self):
        return self.loss > 0 and self.rng() * 100 < self.loss

    # ---- sending ----
    def _sendto(self, addr, obj):
        try:
            self.sock.sendto(encode(obj), addr)
        except (OSError, ValueError):
            pass

    def _deliver(self, addr, user):
        def send(topic, payload):
            if lossy(topic, LOSSY_OUT) and self._dropped():
                self.netlog.event('lost', dir='out', user=user, topic=topic, size=len(payload))
                return
            self._sendto(addr, {'op': 'msg', 'topic': topic, 'payload': payload})
        return send

    # ---- receiving ----
    def handle(self, data, addr):
        """one datagram. never raises"""
        a = '%s:%s' % addr[:2]
        try:
            if len(data) > MAX_DGRAM:
                return
            obj = decode(data)
        except ValueError:
            return
        op = obj.get('op')
        if op == 'login':
            self._login(obj, addr, a)
            return
        with self.lock:
            c = self.clients.get(addr)
        if c is None:
            # unknown address: maybe our restart forgot it, maybe a spoof. either way: log in first
            self.netlog.event('spoof', addr=a, why='no session for this address: packet ignored', topic=str(obj.get('topic', ''))[:60])
            self.hub.blocked.appendleft(('?', str(obj.get('topic', ''))[:60]))
            self._sendto(addr, {'op': 'who'})
            return
        if not isinstance(obj.get('k'), str) or not secrets.compare_digest(obj['k'], c['key']):
            self.netlog.event('spoof', addr=a, user=c['session'].user, topic=str(obj.get('topic', ''))[:60],
                              why='wrong session key: someone else using this address? packet ignored')
            self.hub.blocked.appendleft(('?', str(obj.get('topic', ''))[:60]))
            return
        now = time.monotonic()
        c['tokens'] = min(BURST, c['tokens'] + (now - c['last']) * RATE)
        c['last'], c['seen'] = now, now
        if c['tokens'] < 1:
            return                      # too fast: dropped (udp: the sender never knows)
        c['tokens'] -= 1
        s = c['session']
        if op == 'pub':
            topic, payload = obj.get('topic'), obj.get('payload')
            if isinstance(topic, str) and lossy(topic, LOSSY_IN) and self._dropped():
                self.netlog.event('lost', dir='in', user=s.user, topic=topic, size=len(payload) if isinstance(payload, str) else 0)
                return
            self.hub.publish(s, topic, payload, retain=obj.get('retain') is True)
        elif op == 'sub' and isinstance(obj.get('topics'), list):
            self.hub.subscribe(s, obj['topics'][:32])
            self._sendto(addr, {'op': 'suback'})
        elif op == 'ping':
            self.netlog.event('ping', user=s.user)
            self._sendto(addr, {'op': 'pong'})
        elif op == 'bye':
            self._forget(addr, clean=True, why='said goodbye')

    def _login(self, obj, addr, a):
        with self.lock:
            old = self.clients.get(addr)
            full = len(self.clients) >= MAX_SESSIONS and old is None
        if full:
            self._sendto(addr, {'op': 'login_fail', 'why': 'server full'})
            return
        if old is not None:
            self._forget(addr, clean=True, why='logged in again')   # a retried login datagram, or a restarted client
        s = self.hub.login(obj.get('user'), obj.get('password'), self._deliver(addr, str(obj.get('user'))[:40]), a)
        if s is None:
            self._sendto(addr, {'op': 'login_fail', 'why': 'wrong user name or password'})
            return
        will = obj.get('will')
        if isinstance(will, dict):
            self.hub.set_will(s, will.get('topic'), will.get('payload'))
        key = secrets.token_hex(8)
        now = time.monotonic()
        with self.lock:
            self.clients[addr] = {'session': s, 'key': key, 'seen': now, 'tokens': BURST, 'last': now}
        self._sendto(addr, {'op': 'login_ok', 'k': key})

    def _forget(self, addr, clean, why):
        with self.lock:
            c = self.clients.pop(addr, None)
        if c:
            self.netlog.event('gone', user=c['session'].user, why=why, clean=clean)
            self.hub.logout(c['session'], clean)      # not clean = its last will (a leave) goes out

    def reap(self):
        """forget clients that went quiet: with udp, silence is the only way to notice someone left"""
        now = time.monotonic()
        with self.lock:
            quiet = [a for a, c in self.clients.items() if now - c['seen'] > SESSION_TIMEOUT]
        for a in quiet:
            self._forget(a, clean=False, why=f'no packets for {SESSION_TIMEOUT} s')
        return len(quiet)

    def serve_forever(self):
        while True:
            try:
                data, addr = self.sock.recvfrom(MAX_DGRAM + 1)
            except ConnectionResetError:
                continue                 # windows: an earlier sendto hit a closed port. harmless for udp
            except OSError:
                return
            try:
                self.handle(data, addr)
            except Exception:
                log.exception('bad datagram from %s', addr)


def build(sock, hub=None, rng=random.random):
    """wire hub + referee + udp server together. -> (hub, referee, server, netlog)"""
    hub = hub or Hub(config.PASSWORD)
    holder = {}

    def to_referee(topic, payload):
        if topic == core.SETTINGS_TOPIC:
            try:
                data = json.loads(payload)
            except ValueError:
                data = None
            if isinstance(data, dict) and set(data) == {'loss'}:   # the host's loss slider: the network, not the game
                if holder['srv'].set_loss(data['loss']):
                    holder['publish_net']()
                return
        core.on_message(None, None, SimpleNamespace(topic=topic, payload=payload.encode('utf-8')))

    session = hub.login('server', config.PASSWORD, to_referee, 'game server')
    hub.subscribe(session, [t for t, _ in core.SUBSCRIPTIONS])
    netlog = NetLog('udp', lambda t, p: hub.publish(session, t, p))
    hub.on_event = netlog.event
    srv = UdpServer(hub, sock, netlog, rng)
    holder['srv'] = srv
    holder['publish_net'] = lambda: hub.publish(session, 'rps/net', json.dumps({'transport': 'udp', 'loss': srv.loss}), retain=True)
    holder['publish_net']()

    class LocalClient:
        def publish(self, topic, payload, qos=1, retain=False):
            return SimpleNamespace(rc=0 if hub.publish(session, topic, payload, retain=retain) else 5)

    core.client = LocalClient()
    core.ref = Referee(core.send)
    return hub, core.ref, srv, netlog


def main():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    if hasattr(socket, 'SIO_UDP_CONNRESET'):
        sock.ioctl(socket.SIO_UDP_CONNRESET, False)   # windows: don't turn 'that port is closed' replies into errors
    sock.bind(('127.0.0.1', config.UDP_PORT))
    hub, ref, srv, netlog = build(sock)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    threading.Thread(target=netlog.run_forever, daemon=True).start()

    def reaper():
        while True:
            time.sleep(2)
            srv.reap()
    threading.Thread(target=reaper, daemon=True).start()
    core.send('state', ref.state())
    log.info('UDP game server on 127.0.0.1:%s, game=%s', config.UDP_PORT, config.GAME)
    try:
        ref.run()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
