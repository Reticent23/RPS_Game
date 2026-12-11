"""
scoreboard.py -- the game page, and the gateway for people who play in the browser.
run it (play.py does), then open http://127.0.0.1:5000

  watch:  live players, scores, moves, round timer, metrics, join/leave feed
  play:   type a name, Join, then pick a move each round. the page posts it to the broker for you

the page logs in to the broker as 'web' (see broker/acl). mqtt can't limit it to "web players only",
so this file does: names that have their own broker login (alice, server, mallory...) or are already
playing are refused, and every browser player gets a private token that its moves must carry.

every POST is rate limited per player address.
"""
import json
import os
import re
import secrets
import socket
import threading
import time
from collections import Counter, deque

from flask import Flask, abort, jsonify, request, send_file

import config
from game import RULES
from learn import Learn, LogTail
from referee import SECONDS_RANGE, WIN_AT_RANGE, whole

HERE = os.path.dirname(os.path.abspath(__file__))
NAME_RE = re.compile(r'[A-Za-z0-9_-]{1,%d}' % config.MAX_NAME)   # same rule as the referee
MOVE_RE = re.compile(r'[a-z]{1,16}')
def _int_env(name, default, lo, hi):
    try:
        return min(hi, max(lo, int(os.environ.get(name, default))))
    except ValueError:
        return default


MAX_HUMANS = _int_env('RPS_MAX_HUMANS', 4, 1, 16)   # browser players at once (play.py raises it)
IDLE_SECONDS = 15       # a browser player whose page stops checking in is taken out of the game
LEARN_SECONDS = 6       # teaching pace stays on while some page with Learn on checked in this recently
PACE_RESEND = 4        # seconds between pace messages, if the referee hasn't switched yet
# RPS_WEB_HOST=0.0.0.0 (play.py sets it) lets other pcs open the page; they come from this pc's address, so those are allowed too
WEB_HOST = os.environ.get('RPS_WEB_HOST', '127.0.0.1')
WEB_PORT = _int_env('RPS_WEB_PORT', 5000, 1, 65535)        # play.py picks a free one
ALLOWED_ORIGINS = {f'http://127.0.0.1:{WEB_PORT}', f'http://localhost:{WEB_PORT}'}
if WEB_HOST != '127.0.0.1':
    _names = {config.lan_ip(), socket.gethostname(), socket.gethostname().lower()}
    ALLOWED_ORIGINS |= {f'http://{n}:{WEB_PORT}' for n in _names}
# server mode (docker): nobody sits at the game pc, so the host logs in with this password instead. unset = this-pc-only
HOST_PASSWORD = os.environ.get('RPS_HOST_PASSWORD') or None
HOST_COOKIE, HOST_HOURS = 'rps_host', 12
HOST_REVOKED = set()                                        # logged-out tokens (until they'd expire anyway)
_host_lock = threading.Lock()
RESULT_KEYS = {'round', 'moves', 'winners', 'reason', 'scores'}
# POSTs per player address per minute. the page itself sends 1 join, 1 move a round (~6/min) and 1 leave
POST_LIMITS = {'/admin/login': 5, '/join': 6, '/move': 30, '/leave': 10, '/admin/settings': 20, '/admin/transport': 4, '/admin/loss': 60, '/admin/votes': 20, '/vote/propose': 6, '/vote/yes': 20}

# the host's settings panel. these are the built-in bots (they have broker logins) and the styles they can play
BOT_NAMES = ('alice', 'bob', 'carol', 'dave', 'erin')
STYLES = ('random', 'beat_last', 'markov', 'frequency', 'genai')
# a tunnel or proxy adds one of these. a request carrying any of them did not come straight from the game PC
PROXY_HEADERS = ('X-Forwarded-For', 'X-Forwarded-Host', 'Forwarded', 'X-Real-Ip', 'Cf-Connecting-Ip', 'Cf-Ray', 'Via')
# players can vote on a change (only when the host switches voting on). a vote stays open VOTE_SECONDS, and after one closes
# the next must wait VOTE_COOLDOWN, so nobody can keep flipping the settings under everyone else
VOTE_SECONDS, VOTE_COOLDOWN = 30, 60
DEFAULT_BOTS = {'alice': 'random', 'bob': 'beat_last', 'carol': 'markov', 'dave': 'frequency', 'erin': 'genai'}
OPPONENTS = ('all',) + STYLES


def bots_for(opponents):
    """what a player's 'opponents' choice means for the 5 bots: 'all' = the usual five, or one style and the rest off"""
    if opponents == 'all':
        return dict(DEFAULT_BOTS)
    bots = {b: 'off' for b in BOT_NAMES}
    bots[BOT_NAMES[0]] = opponents
    return bots


HOST_ADDRESSES = ('127.0.0.1', '::1')
HOST_NAMES = (f'127.0.0.1:{WEB_PORT}', f'localhost:{WEB_PORT}')


def _host_key():
    """signing key for host logins: the host password + a random salt kept in the data folder. a token signed with it
    survives the game restarting (e.g. a Connection switch) and dies when the password changes"""
    import hashlib
    import selfsetup
    path = selfsetup.data_path('host_secret')
    try:
        with open(path, 'rb') as f:
            salt = f.read()
    except OSError:
        salt = b''
    if len(salt) < 32:
        salt = secrets.token_bytes(32)
        with open(path, 'wb') as f:
            f.write(salt)
    return hashlib.sha256(b'rps-host\0' + HOST_PASSWORD.encode() + b'\0' + salt).digest()


def _sign(text):
    import hashlib
    import hmac
    return hmac.new(_host_key(), text.encode(), hashlib.sha256).hexdigest()


def host_login(password):
    """server mode: the right host password -> a signed token for a cookie ('expiry.signature'). None otherwise"""
    if not HOST_PASSWORD or not isinstance(password, str) or len(password) > 200 \
            or not secrets.compare_digest(password.encode(), HOST_PASSWORD.encode()):
        return None
    exp = str(int(time.time()) + HOST_HOURS * 3600)
    return exp + '.' + _sign(exp)


def _host_cookie_ok(req):
    if not HOST_PASSWORD:                                     # not server mode: there are no host logins
        return False
    token = (getattr(req, 'cookies', None) or {}).get(HOST_COOKIE)
    if not isinstance(token, str) or len(token) > 100 or token.count('.') != 1 or token in HOST_REVOKED:
        return False
    exp, sig = token.split('.')
    if not exp.isdigit() or int(exp) < time.time():
        return False
    return secrets.compare_digest(sig, _sign(exp))


def is_host(req):
    """True for the person running the game: at the game PC itself (the request comes from this PC, sent to 127.0.0.1 /
    localhost, no proxy header), or, in server mode, logged in with the host password"""
    if _host_cookie_ok(req):
        return True
    if req.remote_addr not in HOST_ADDRESSES or req.headers.get('Host', '').lower() not in HOST_NAMES:
        return False
    return not any(h in req.headers for h in PROXY_HEADERS)


class RateLimit:
    """per (address, path) count in a sliding 60 s window. bounded: the oldest addresses are dropped"""

    def __init__(self, limits, now=time.monotonic, max_keys=2048):
        self.limits, self.now, self.max_keys = limits, now, max_keys
        self.hits = {}
        self.lock = threading.Lock()

    def allow(self, who, path):
        limit = self.limits.get(path)
        if limit is None:
            return True
        t, key = self.now(), (who, path)
        with self.lock:
            q = [x for x in self.hits.pop(key, []) if t - x < 60]
            ok = len(q) < limit
            if ok:
                q.append(t)
            self.hits[key] = q                     # re-inserted = newest
            while len(self.hits) > self.max_keys:
                self.hits.pop(next(iter(self.hits)))
            return ok


def reserved_names(passwd=os.path.join(HERE, 'broker', 'passwd')):
    """every broker login (bots, server, viewer, web, mallory) is off limits as a browser name"""
    names = {'server', 'viewer', 'web', 'mallory', 'alice', 'bob', 'carol', 'dave', 'erin'}
    try:
        with open(passwd, encoding='utf-8') as f:
            names |= {line.split(':', 1)[0].strip() for line in f if ':' in line}
    except OSError:
        pass
    return {n.lower() for n in names}


class Game:
    """what the page knows, fed by broker messages. no sockets in here, so it's easy to test"""

    def __init__(self, publish, reserved, now=time.monotonic):
        self.publish = publish   # publish(topic, dict)
        self.reserved = reserved
        self.now = now
        self.lock = threading.Lock()
        self.state = {'game': config.GAME, 'win_at': config.WIN_AT, 'players': {}, 'last': None}
        self.history = deque(maxlen=12)
        self.round = None                      # the round in progress: {'round', 'seconds', 't', 'done'}
        self.round_ms = deque(maxlen=300)      # announcement -> result, measured here
        self.rounds = self.draws = 0
        self.wins = Counter()
        self.events = deque(maxlen=14)
        self.learn_seen = None                 # last time a page with Learn on asked for the state
        self.pace_sent_at = None
        self.net = {'transport': config.TRANSPORT, 'loss': 0}   # from rps/net (tcp/udp servers): udp's packet loss
        self.recent_matches = deque(maxlen=5)  # newest first: {'at', 'round', 'names'}; the page shows the last few match winners
        self.humans = {}                       # token -> {'name', 'seen', 'joined_round', 'moved'}
        self.votes_on = False                  # the host's switch: may players suggest settings?
        self.proposal = None                   # the open vote: {'by', 'win_at', 'seconds', 'opponents', 'yes': {tokens}, 'ends'}
        self.pending = None                    # a passed vote waiting for the match to end
        self.cooldown_until = 0.0
        self.settings_lock = threading.Lock()  # one settings change at a time (host Apply runs on a web thread, a passed vote on the mqtt thread)
        self.bot_config = dict(DEFAULT_BOTS)   # what the host set (or how the bots start): the panel shows this, so it isn't all Off before the bots have joined

    # ---- broker side ----
    def on_message(self, topic, data):
        if not isinstance(data, dict):
            return
        with self.lock:
            t = self.now()
            if topic == 'rps/round' and isinstance(data.get('round'), int) and isinstance(data.get('seconds'), (int, float)):
                self.round = {'round': data['round'], 'seconds': data['seconds'], 't': t, 'done': False}
            elif topic == 'rps/results' and RESULT_KEYS <= data.keys() and isinstance(data.get('winners'), list):
                if self.round and self.round['round'] == data['round'] and not self.round['done']:
                    self.round['done'] = True
                    self.round_ms.append(round((t - self.round['t']) * 1000))
                self.rounds += 1
                self.draws += not data['winners']
                self.wins.update(w for w in data['winners'] if isinstance(w, str))
                self.history.appendleft(data)
                champs = data.get('match_winners') if isinstance(data.get('match_winners'), list) else [data.get('match_winner')]
                names = [str(c)[:32] for c in champs if isinstance(c, str)][:4]
                for champ in names:
                    self._event('match', champ)
                if names:
                    self.recent_matches.appendleft({'at': time.strftime('%H:%M'), 'round': data['round'], 'names': names})
            elif topic == 'rps/net' and isinstance(data.get('loss'), int) and not isinstance(data.get('loss'), bool):
                self.net = {'transport': config.TRANSPORT, 'loss': max(0, min(config.MAX_LOSS, data['loss']))}
            elif topic == 'rps/state' and isinstance(data.get('players'), dict):
                before, after = set(self.state.get('players', {})), set(data['players'])
                for p in sorted(after - before):
                    self._event('join', p, data['players'][p].get('label', '') if isinstance(data['players'][p], dict) else '')
                for p in sorted(before - after):
                    self._event('leave', p)
                self.state = data
        out = None
        with self.lock:
            if topic == 'rps/results' and isinstance(data.get('match_winner'), str) and self.pending:
                out, self.pending = self.pending, None   # the match is over: now the voted change can start
        self._flush(out)   # published after the lock is released

    def _event(self, kind, name, detail=''):
        self.events.appendleft({'at': time.strftime('%H:%M:%S'), 'kind': kind, 'name': str(name)[:32], 'detail': str(detail)[:16]})

    # ---- browser side ----
    def join(self, name):
        """-> (token, None) or (None, reason)"""
        if not isinstance(name, str) or not NAME_RE.fullmatch(name):
            return None, f'names are 1-{config.MAX_NAME} letters, digits, _ or -'
        with self.lock:
            taken = {p.lower() for p in self.state.get('players', {})} | {h['name'].lower() for h in self.humans.values()}
            if name.lower() in self.reserved:
                return None, 'that name belongs to a bot or the server'
            if name.lower() in taken:
                return None, 'that name is already playing'
            if len(self.humans) >= MAX_HUMANS:
                return None, f'the game is full ({MAX_HUMANS} browser players)'
            token = secrets.token_urlsafe(16)
            current = self.round['round'] if self.round and not self.round['done'] else -1
            self.humans[token] = {'name': name, 'seen': self.now(), 'joined_round': current, 'moved': None}
        self.publish('rps/join/' + name, {'label': 'human'})
        return token, None

    def move(self, token, move):
        with self.lock:
            h = self.humans.get(token)
            if not h:
                return 'not joined'
            if not isinstance(move, str) or not MOVE_RE.fullmatch(move):
                return 'not a move'
            r = self.round
            if not r or r['done']:
                return 'no round open'
            if r['round'] == h['joined_round']:
                return 'you joined mid-round: play from the next one'
            if h['moved'] == r['round']:
                return 'already moved this round'
            h['moved'], h['seen'] = r['round'], self.now()
            name, n = h['name'], r['round']
        self.publish('rps/moves/' + name, {'round': n, 'move': move})   # the referee still checks it's a legal move
        return None

    def leave(self, token):
        with self.lock:
            h = self.humans.pop(token, None)
            out = self._check_vote_locked(self.now()) if h else None   # fewer players = fewer yes votes needed
        if h:
            self.publish('rps/leave/' + h['name'], {})
        self._flush(out)
        return h is not None

    # ---- the host's settings ----
    def options(self):
        """what the panel shows now: first to N, seconds per round, and each bot's style or 'off'"""
        with self.lock:
            players = self.state.get('players', {})
            bots = {b: (players[b].get('label') or self.bot_config.get(b, 'off')) if b in players and isinstance(players[b], dict) else self.bot_config.get(b, 'off') for b in BOT_NAMES}
            return {'win_at': self.state.get('win_at', config.WIN_AT), 'seconds': self.state.get('seconds', config.ROUND_SECONDS),
                    'bots': bots, 'styles': list(STYLES), 'win_at_range': list(WIN_AT_RANGE), 'seconds_range': list(SECONDS_RANGE),
                    'votes_on': self.votes_on, 'transport': config.TRANSPORT, 'transports': list(config.TRANSPORTS),
                    'loss': self.net['loss'], 'max_loss': config.MAX_LOSS}

    def set_loss(self, pct):
        """udp only: ask the game server to drop pct % of round/move/result packets. -> None or why not"""
        if config.TRANSPORT != 'udp':
            return 'packet loss only applies to the UDP connection'
        if isinstance(pct, bool) or not isinstance(pct, int) or not 0 <= pct <= config.MAX_LOSS:
            return f'loss must be a whole number from 0 to {config.MAX_LOSS}'
        self.publish('rps/admin/settings', {'loss': pct})
        return None

    def set_options(self, data):
        """data = {win_at, seconds, bots: {name: style or 'off'}}. -> None, or why it was refused. nothing is sent unless all of it is valid"""
        win_at, seconds = whole(data.get('win_at'), *WIN_AT_RANGE), whole(data.get('seconds'), *SECONDS_RANGE)
        bots = data.get('bots')
        if win_at is None:
            return f'first to must be a whole number {WIN_AT_RANGE[0]}-{WIN_AT_RANGE[1]}'
        if seconds is None:
            return f'round time must be a whole number {SECONDS_RANGE[0]}-{SECONDS_RANGE[1]}'
        if not isinstance(bots, dict) or not set(bots) <= set(BOT_NAMES) or not all(v in STYLES + ('off',) for v in bots.values()):
            return 'bad bot choice'
        self._publish_settings(win_at, seconds, bots)
        return None

    def _publish_settings(self, win_at, seconds, bots):
        with self.settings_lock:
            self.publish('rps/admin/settings', {'win_at': win_at, 'seconds': seconds})
            self.bot_config.update(bots)
            for name, style in bots.items():
                self.publish('rps/admin/bot/' + name, {'strategy': style})

    def _flush(self, data):
        """send a settings change that was decided while the lock was held (never publish under the lock)"""
        if data:
            self._publish_settings(data['win_at'], data['seconds'], data['bots'])

    # ---- the players' vote ----
    def set_votes(self, enabled):
        """the host's switch. turning it off cancels a vote that is open"""
        with self.lock:
            self.votes_on = bool(enabled)
            if not self.votes_on:
                self.proposal = None

    def _match_running_locked(self):
        return any(isinstance(p, dict) and p.get('score', 0) > 0 for p in self.state.get('players', {}).values())

    def _close_vote_locked(self, t):
        if self.proposal and t >= self.proposal['ends']:
            self.proposal, self.cooldown_until = None, t + VOTE_COOLDOWN

    def _check_vote_locked(self, t):
        """a vote passes when MORE than half of the browser players now in the game said yes. -> the settings to send now, or None.
        a match in progress finishes first: then the change waits in self.pending until a match is won"""
        p = self.proposal
        if not p:
            return None
        yes = len(p['yes'] & set(self.humans))
        if not self.humans or 2 * yes <= len(self.humans):
            return None
        self.proposal, self.cooldown_until = None, t + VOTE_COOLDOWN
        data = {'win_at': p['win_at'], 'seconds': p['seconds'], 'bots': bots_for(p['opponents']), 'opponents': p['opponents']}
        if self._match_running_locked():
            self.pending = data
            return None
        return data

    def propose(self, token, data):
        """a browser player suggests settings: {win_at, seconds, opponents}. -> None, or why not. only these three, same limits as the host"""
        win_at, seconds = whole(data.get('win_at'), *WIN_AT_RANGE), whole(data.get('seconds'), *SECONDS_RANGE)
        opponents = data.get('opponents')
        if win_at is None or seconds is None or not isinstance(opponents, str) or opponents not in OPPONENTS:
            return 'that is not a choice you can suggest'
        with self.lock:
            if not self.votes_on:
                return 'the host has not turned voting on'
            if not isinstance(token, str) or token not in self.humans:
                return 'not joined'
            t = self.now()
            self._close_vote_locked(t)
            if self.pending:
                return 'a change is already waiting for this match to end'
            if self.proposal:
                return 'a vote is already open'
            if t < self.cooldown_until:
                return f'wait {int(self.cooldown_until - t) + 1} seconds before the next suggestion'
            self.proposal = {'by': self.humans[token]['name'], 'win_at': win_at, 'seconds': seconds, 'opponents': opponents,
                             'yes': {token}, 'ends': t + VOTE_SECONDS}   # the suggester's own yes counts
            out = self._check_vote_locked(t)
        self._flush(out)
        return None

    def vote_yes(self, token):
        with self.lock:
            if not isinstance(token, str) or token not in self.humans:
                return 'not joined'
            t = self.now()
            self._close_vote_locked(t)
            if not self.votes_on or not self.proposal:
                return 'there is no vote open'
            self.proposal['yes'].add(token)   # a set: a second click changes nothing
            out = self._check_vote_locked(t)
        self._flush(out)
        return None

    def reap(self):
        """take out browser players whose page went away (tab closed without a goodbye)"""
        with self.lock:
            idle = [tok for tok, h in self.humans.items() if self.now() - h['seen'] > IDLE_SECONDS]
        for tok in idle:
            self.leave(tok)
        return len(idle)

    # ---- teaching pace: the game slows down while anyone is watching in Learn mode ----
    def note_learner(self):
        with self.lock:
            self.learn_seen = self.now()

    def pace_check(self):
        """tell the referee 'learn' or 'normal' when it differs from what it's doing. -> the pace sent, or None"""
        with self.lock:
            t = self.now()
            want = 'learn' if self.learn_seen is not None and t - self.learn_seen < LEARN_SECONDS else 'normal'
            if self.state.get('pace', 'normal') == want or (self.pace_sent_at is not None and t - self.pace_sent_at < PACE_RESEND):
                return None
            self.pace_sent_at = t
        self.publish('rps/admin/settings', {'pace': want})
        return want

    def _vote_view_locked(self, t, token):
        """what the page shows about voting. counts only: other players' tokens never leave the server"""
        p, n = self.proposal, len(self.humans)
        proposal = None
        if p:
            proposal = {'by': p['by'], 'win_at': p['win_at'], 'seconds': p['seconds'], 'opponents': p['opponents'],
                        'yes': len(p['yes'] & set(self.humans)), 'needed': n // 2 + 1, 'left': max(0, int(p['ends'] - t)),
                        'voted': token in p['yes']}
        pend = {k: self.pending[k] for k in ('win_at', 'seconds', 'opponents')} if self.pending else None
        return {'enabled': self.votes_on, 'proposal': proposal, 'pending': pend, 'wait': max(0, int(self.cooldown_until - t) + 1) if t < self.cooldown_until else 0,
                'win_at_range': list(WIN_AT_RANGE), 'seconds_range': list(SECONDS_RANGE), 'opponents': list(OPPONENTS)}

    def snapshot(self, token=None):
        with self.lock:
            t = self.now()
            me = None
            h = self.humans.get(token) if token else None
            if h:
                h['seen'] = t
            self._close_vote_locked(t)
            r = self.round
            open_round = bool(r and not r['done'])
            if h:
                me = {'name': h['name'],
                      'can_move': open_round and r['round'] != h['joined_round'] and h['moved'] != r['round'],
                      'moved': open_round and h['moved'] == r['round'],
                      'waiting': open_round and r['round'] == h['joined_round']}
            ms = sorted(list(self.round_ms)[-10:])   # the last 10 rounds: follows changes (a bot off, learn pace) within a few rounds
            return {
                'state': self.state,
                'history': list(self.history),
                'round': {'round': r['round'], 'open': open_round,
                          'left': max(0.0, round(r['seconds'] - (t - r['t']), 1)) if open_round else 0,
                          'seconds': r['seconds']} if r else None,
                'metrics': {'rounds': self.rounds,
                            'draw_pct': round(100 * self.draws / self.rounds) if self.rounds else 0,
                            'median_ms': ms[len(ms) // 2] if ms else None,
                            'max_ms': ms[-1] if ms else None,
                            'wins': dict(self.wins)},
                'events': list(self.events),
                'recent_matches': list(self.recent_matches),
                'moves': list(RULES.get(self.state.get('game'), RULES['rps'])),   # buttons for the current game
                'rules': {m: sorted(b) for m, b in RULES.get(self.state.get('game'), RULES['rps']).items()},   # to explain results
                'me': me,
                'host_login': bool(HOST_PASSWORD),  # server mode: the page offers a host login for Game settings
                'transport': config.TRANSPORT,   # how this game is connected: the page explains it in learn mode
                'loss': self.net['loss'] if config.TRANSPORT == 'udp' else 0,
                'vote': self._vote_view_locked(t, token),
            }


def restart_game(transport):
    """switch the whole game to another connection. under 'play.py serve' (server / docker) the watcher does it:
    leave the choice + a restart request in the data folder. otherwise start 'play.py restart --transport X' as a separate
    process that outlives this one (it stops us first)"""
    if os.environ.get('RPS_SUPERVISED') == '1':
        import selfsetup
        with open(selfsetup.data_path('.transport'), 'w', encoding='utf-8') as f:
            f.write(transport)
        with open(selfsetup.data_path('.restart'), 'w', encoding='utf-8') as f:
            f.write(transport)
        return
    import subprocess
    import sys
    flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0) | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
    cmd = [sys.executable] if getattr(sys, 'frozen', False) else [sys.executable, os.path.join(HERE, 'play.py')]   # the app runs play itself
    subprocess.Popen(cmd + ['restart', '--transport', transport, '--no-browser'],
                     cwd=HERE, creationflags=flags, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, close_fds=True, start_new_session=os.name != 'nt')


def create_app(game, limiter=None, learn=None):
    app = Flask(__name__)
    app.config['MAX_CONTENT_LENGTH'] = 2048   # the page only ever sends a name, a move or a token
    limiter = limiter or RateLimit(POST_LIMITS)

    @app.before_request
    def rate_limit():
        if request.method == 'POST' and not limiter.allow(request.remote_addr or '-', request.path):
            return jsonify(error='too many tries, wait a minute'), 429

    def body():
        # json only: a plain html form on another site can't send application/json, and if a browser
        # says where the request came from, it has to be this page
        origin = request.headers.get('Origin')
        same_site = origin in (f'http://{request.host}', f'https://{request.host}')   # the page's own address, whatever it is
        if origin and origin not in ALLOWED_ORIGINS and not same_site:
            abort(403)
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            abort(400)
        return data

    @app.route('/')
    def page():
        resp = send_file(os.path.join(HERE, 'scoreboard.html'))
        resp.headers['Cache-Control'] = 'no-store'   # always the newest page, never an old copy from the browser cache
        return resp

    @app.route('/state')
    def state():
        snap = game.snapshot(request.args.get('token'))
        if learn is not None and request.args.get('learn') == '1':
            snap['learn'] = learn.snapshot()   # only when the page's Learn switch is on
            game.note_learner()                # ...which also keeps the game at teaching pace
        return jsonify(snap)

    @app.route('/join', methods=['POST'])
    def join():
        token, err = game.join(body().get('name'))
        return (jsonify(error=err), 400) if err else jsonify(token=token)

    @app.route('/move', methods=['POST'])
    def move():
        data = body()
        err = game.move(data.get('token'), data.get('move'))
        return (jsonify(error=err), 400) if err else jsonify(ok=True)

    @app.route('/leave', methods=['POST'])
    def leave():
        return jsonify(ok=game.leave(body().get('token')))

    # the host's settings panel. 403 for anyone who is not at the game PC, so the page never even shows it to them
    @app.route('/admin/state')
    def admin_state():
        if not is_host(request):
            abort(403)
        return jsonify(game.options())

    @app.route('/vote/propose', methods=['POST'])
    def vote_propose():
        data = body()
        err = game.propose(data.get('token'), data)
        return (jsonify(error=err), 400) if err else jsonify(ok=True)

    @app.route('/vote/yes', methods=['POST'])
    def vote_yes():
        err = game.vote_yes(body().get('token'))
        return (jsonify(error=err), 400) if err else jsonify(ok=True)

    @app.route('/admin/votes', methods=['POST'])
    def admin_votes():
        if not is_host(request):
            abort(403)
        enabled = body().get('enabled')
        if not isinstance(enabled, bool):
            return jsonify(error='enabled must be true or false'), 400
        game.set_votes(enabled)
        return jsonify(ok=True)

    # server mode: log in as the host (rate limited, see POST_LIMITS). the cookie is HttpOnly + SameSite=Strict
    @app.route('/admin/login', methods=['POST'])
    def admin_login():
        if not HOST_PASSWORD:
            abort(404)
        token = host_login(body().get('password'))
        if not token:
            return jsonify(error='wrong host password'), 403
        resp = jsonify(ok=True)
        resp.set_cookie(HOST_COOKIE, token, max_age=HOST_HOURS * 3600, httponly=True, samesite='Strict',
                        secure=request.is_secure)
        return resp

    @app.route('/admin/logout', methods=['POST'])
    def admin_logout():
        token = request.cookies.get(HOST_COOKIE)
        if isinstance(token, str) and len(token) <= 100:
            with _host_lock:
                if len(HOST_REVOKED) > 500:                   # bounded
                    HOST_REVOKED.clear()
                HOST_REVOKED.add(token)
        resp = jsonify(ok=True)
        resp.delete_cookie(HOST_COOKIE)
        return resp

    @app.route('/admin/loss', methods=['POST'])
    def admin_loss():
        if not is_host(request):
            abort(403)
        err = game.set_loss(body().get('loss'))
        return (jsonify(error=err), 400) if err else jsonify(ok=True)

    @app.route('/admin/transport', methods=['POST'])
    def admin_transport():
        # switch the whole game to another connection type. play.py restarts every piece (this server too),
        # so it runs as its own process and the page reconnects on its own a few seconds later
        if not is_host(request):
            abort(403)
        t = body().get('transport')
        if t not in config.TRANSPORTS:
            return jsonify(error='connection must be one of: ' + ', '.join(config.TRANSPORTS)), 400
        if t == config.TRANSPORT:
            return jsonify(ok=True, restarting=False)
        restart_game(t)
        return jsonify(ok=True, restarting=True)

    @app.route('/admin/settings', methods=['POST'])
    def admin_settings():
        if not is_host(request):
            abort(403)
        err = game.set_options(body())
        return (jsonify(error=err), 400) if err else jsonify(ok=True)

    return app


def main():
    from net_mqtt import make_client
    client = make_client('web')

    def publish(topic, payload):
        client.publish(topic, json.dumps(payload), qos=1)

    game = Game(publish, reserved_names())
    learn = Learn()

    def on_connect(c, userdata, flags, rc, props):
        # the game feed, plus (for learn mode) joins, moves, leaves and bot reasons. see learn.py for what is kept
        c.subscribe([('rps/round', 1), ('rps/results', 1), ('rps/state', 1),
                     ('rps/join/+', 1), ('rps/moves/+', 1), ('rps/leave/+', 1), ('rps/why/+', 1),
                     ('rps/net', 1), ('rps/net/log', 1)])   # tcp/udp: the server's network log + udp loss setting

    def on_message(c, userdata, msg):
        try:
            data = json.loads(msg.payload) if len(msg.payload) <= 65536 else None
        except ValueError:
            data = None   # junk (or a plain 'bye' leave) is fine: never fatal
        try:
            if msg.topic == 'rps/net/log':
                learn.on_net_log(data)
                return
            learn.on_message(msg.topic, data)
            if data is not None and msg.topic in ('rps/round', 'rps/results', 'rps/state', 'rps/net'):
                game.on_message(msg.topic, data)
        except Exception:
            pass   # one bad message must not stop the mqtt thread

    def reaper():
        while True:
            time.sleep(2)
            game.reap()
            game.pace_check()

    client.on_connect, client.on_message = on_connect, on_message
    client.connect(config.HOST, config.PORT)
    client.loop_start()
    threading.Thread(target=reaper, daemon=True).start()
    broker_log = os.environ.get('RPS_BROKER_LOG') or os.path.join(HERE, 'broker', 'broker.log')   # play.py says where it is
    threading.Thread(target=LogTail(broker_log, learn.on_log_line).run_forever, daemon=True).start()
    create_app(game, learn=learn).run(host=WEB_HOST, port=WEB_PORT, threaded=True)


if __name__ == '__main__':
    main()
