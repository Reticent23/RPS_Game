"""
server_tcp.py -- the game server when the page's Game settings say Connection: TCP. there is no broker:
every bot, the scoreboard (and so every browser player) opens ONE direct TCP connection to this server and keeps it.

  python server_tcp.py        (play.py starts it for you)

what's the same as mqtt: the referee and every check on players' messages (server_mqtt.py is reused as is), the
topics, and the rulebook (broker/acl, enforced by hub.py instead of mosquitto).
what's different: no broker process; this server accepts the connections, checks each login, cuts the byte stream
into messages (one JSON line each), and when a connection drops without a goodbye it sends that player's leave
itself (mqtt's 'last will'). TCP already guarantees delivery and order, so there are no QoS acks on top.

limits: 64 connections, 8 KB per line, 5 s to log in, 50 messages a second per connection, 200 queued per client.
"""
import logging
import queue
import socket
import threading
import time
from types import SimpleNamespace

import config
import server_mqtt as core          # message checks + the referee's publish queue, shared with the mqtt server
from hub import Hub
from netlog import NetLog
from net_tcp import LOGIN_WAIT, LineReader, encode
from referee import Referee

MAX_CONNECTIONS = 64
IDLE_LIMIT = 90            # a client that sends nothing (not even a ping) for this long is dropped
RATE, BURST = 50, 100      # messages per second per connection, and how many may come at once
OUT_QUEUE = 200

log = logging.getLogger('rps.tcp.server')


class LocalClient:
    """what server_mqtt calls 'client': its publishes go straight into the hub as the 'server' login"""

    def __init__(self, hub, session):
        self.hub, self.session = hub, session

    def publish(self, topic, payload, qos=1, retain=False):
        ok = self.hub.publish(self.session, topic, payload, retain=retain)
        return SimpleNamespace(rc=0 if ok else 5)


class Connection:
    def __init__(self, conn, addr):
        self.conn, self.addr = conn, '%s:%s' % addr[:2]
        self.out = queue.Queue(OUT_QUEUE)
        self.closed = False

    def queue_msg(self, topic, payload):
        try:
            self.out.put_nowait(encode({'op': 'msg', 'topic': topic, 'payload': payload}))
        except queue.Full:
            self.close()   # too slow to keep up: drop it rather than hold the game back

    def writer(self):
        while not self.closed:
            try:
                data = self.out.get(timeout=1)
            except queue.Empty:
                continue
            try:
                self.conn.sendall(data)
            except OSError:
                self.close()

    def close(self):
        if not self.closed:
            self.closed = True
            try:
                self.conn.close()
            except OSError:
                pass


NETLOG = NetLog('tcp', lambda t, p: None)   # replaced in build(): learn mode's view of the connections


def handle(hub, conn, addr, slots):
    c = Connection(conn, addr)
    session, clean, why = None, False, 'connection closed'
    NETLOG.event('conn', addr=c.addr)          # accept() returned: the 3-way handshake (SYN, SYN-ACK, ACK) is done
    try:
        conn.settimeout(LOGIN_WAIT)
        reader = LineReader(conn)
        first = reader.read()
        if not isinstance(first, dict) or first.get('op') != 'login':
            return
        session = hub.login(first.get('user'), first.get('password'), c.queue_msg, c.addr)
        if session is None:
            conn.sendall(encode({'op': 'login_fail', 'why': 'wrong user name or password'}))
            return
        will = first.get('will')
        if isinstance(will, dict):
            hub.set_will(session, will.get('topic'), will.get('payload'))
        conn.sendall(encode({'op': 'login_ok'}))
        threading.Thread(target=c.writer, daemon=True).start()
        conn.settimeout(IDLE_LIMIT)
        tokens, last = BURST, time.monotonic()
        while not c.closed:
            obj = reader.read()
            if obj is None:
                break
            now = time.monotonic()
            tokens = min(BURST, tokens + (now - last) * RATE)
            last = now
            if tokens < 1:
                log.warning('%s (%s) sent too fast: dropped', session.user, c.addr)
                why = 'sent too fast'
                break
            tokens -= 1
            op = obj.get('op')
            if op == 'pub':
                hub.publish(session, obj.get('topic'), obj.get('payload'), retain=obj.get('retain') is True)
            elif op == 'sub' and isinstance(obj.get('topics'), list):
                hub.subscribe(session, obj['topics'][:32])
            elif op == 'ping':
                NETLOG.event('ping', user=session.user)
                try:
                    c.out.put_nowait(encode({'op': 'pong'}))
                except queue.Full:
                    break
            elif op == 'bye':
                clean, why = True, 'said goodbye'
                break
    except socket.timeout:
        why = f'silent for {IDLE_LIMIT} s'
    except ValueError:
        why = 'sent a bad or oversized line'
    except OSError:
        why = 'connection dropped'
    finally:
        NETLOG.event('gone', user=session.user if session else '', addr=c.addr, why=why, clean=clean)
        if session is not None:
            hub.logout(session, clean)     # no goodbye = the hub publishes the player's last will (a leave)
        c.close()
        slots.release()


def serve(hub, host, port, ready=None):
    slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
    srv = socket.create_server((host, port))
    if ready is not None:
        ready.append(srv)
    while True:
        try:
            conn, addr = srv.accept()
        except OSError:
            return            # listener closed
        if not slots.acquire(blocking=False):
            conn.close()      # full
            continue
        threading.Thread(target=handle, args=(hub, conn, addr, slots), daemon=True).start()


def build(hub=None):
    """wire the hub, the shared message checks and the referee together. -> (hub, referee)"""
    hub = hub or Hub(config.PASSWORD)

    def to_referee(topic, payload):
        core.on_message(None, None, SimpleNamespace(topic=topic, payload=payload.encode('utf-8')))

    global NETLOG
    session = hub.login('server', config.PASSWORD, to_referee, 'game server')
    hub.subscribe(session, [t for t, _ in core.SUBSCRIPTIONS])
    NETLOG = NetLog('tcp', lambda t, p: hub.publish(session, t, p))
    hub.on_event = NETLOG.event
    hub.publish(session, 'rps/net', '{"transport":"tcp","loss":0}', retain=True)
    core.client = LocalClient(hub, session)
    core.ref = Referee(core.send)
    return hub, core.ref


def main():
    hub, ref = build()
    threading.Thread(target=serve, args=(hub, '127.0.0.1', config.TCP_PORT), daemon=True).start()
    threading.Thread(target=NETLOG.run_forever, daemon=True).start()
    core.send('state', ref.state())
    log.info('TCP game server on 127.0.0.1:%s, game=%s; waiting for 2+ players', config.TCP_PORT, config.GAME)
    try:
        ref.run()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
