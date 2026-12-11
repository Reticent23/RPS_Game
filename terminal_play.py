"""
terminal_play.py -- play the game from a terminal instead of the browser page.
it talks to the same web gateway the page uses (scoreboard.py: /join, /state, /move, /leave), so the game,
the referee and the bots don't change, and it works from any pc that can open the page.

  on the game pc:     python terminal_play.py
  from another pc:    python terminal_play.py --server http://GAME-PC-IP:5000
  then type a move (r / p / s, or its number) and press Enter. q + Enter leaves.

standard library only (urllib, json, threading), so other pcs need nothing but python.
"""
import argparse
import json
import queue
import re
import sys
import threading
import time
import urllib.error
import urllib.request

POLL = 0.5            # the page checks in about this often too; the gateway drops players silent for 15 s
TIMEOUT = 5
MAX_REPLY = 200_000   # a reply bigger than this is not our scoreboard
NAME_RE = re.compile(r'[A-Za-z0-9_-]{1,16}')


class Gateway:
    """the scoreboard's web api. call(path, data) can be swapped out in tests"""

    def __init__(self, server, call=None):
        self.server = server.rstrip('/')
        self.call = call or self._http

    def _http(self, path, data=None):
        req = urllib.request.Request(self.server + path, method='POST' if data is not None else 'GET',
                                     data=json.dumps(data).encode() if data is not None else None,
                                     headers={'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                return r.status, json.loads(r.read(MAX_REPLY) or b'{}')
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read(MAX_REPLY) or b'{}')
            except ValueError:
                return e.code, {}

    def join(self, name):
        code, body = self.call('/join', {'name': name})
        return (body.get('token'), None) if code == 200 else (None, body.get('error') or f'refused ({code})')

    def state(self, token):
        code, body = self.call('/state?token=' + (token or ''), None)
        return body if code == 200 and isinstance(body, dict) else None

    def move(self, token, move):
        code, body = self.call('/move', {'token': token, 'move': move})
        return None if code == 200 else (body.get('error') or f'refused ({code})')

    def leave(self, token):
        self.call('/leave', {'token': token})


def keys_for(moves):
    """{'r': 'rock', '1': 'rock', ...}: first letters where they're unique, numbers always"""
    keys = {str(i): m for i, m in enumerate(moves, 1)}
    firsts = [m[0] for m in moves]
    for m in moves:
        if firsts.count(m[0]) == 1:
            keys[m[0]] = m
    for m in moves:
        keys[m] = m
    return keys


def menu(moves):
    """'r) rock  p) paper  s) scissors'; a move whose first letter is shared shows its number instead"""
    firsts = [m[0] for m in moves]
    return '  '.join(f'{m[0] if firsts.count(m[0]) == 1 else i}) {m}' for i, m in enumerate(moves, 1))


def result_text(res, me):
    """one finished round as a few readable lines"""
    moves = res.get('moves') or {}
    mine = moves.get(me)
    lines = [f'round {res.get("round")}: ' + ', '.join(f'{p} {m}' for p, m in sorted(moves.items()))]
    winners = [w for w in res.get('winners') or [] if isinstance(w, str)]
    if mine is None:
        lines.append('  you did not move this round')
    elif me in winners:
        others = [w for w in winners if w != me]
        lines.append('  YOU WIN the round' + (f' (with {", ".join(others)})' if others else ''))
    elif winners:
        lines.append(f'  you lose: {", ".join(winners)} won')
    else:
        lines.append('  draw')
    if res.get('reason') and res['reason'] != 'draw':
        lines.append(f'  ({res["reason"]})')
    scores = res.get('scores') or {}
    if scores:
        lines.append('  score: ' + ', '.join(f'{p} {s}' for p, s in sorted(scores.items(), key=lambda kv: -kv[1])))
    champs = res.get('match_winners') or ([res['match_winner']] if res.get('match_winner') else [])
    if champs:
        lines.append(f'  *** MATCH to {", ".join(champs)}' + (' (that is you!)' if me in champs else '') + ' ***')
    return '\n'.join(lines)


def read_lines(q):
    """typing happens on its own thread so the round timer and results keep coming"""
    for line in sys.stdin:
        q.put(line.strip().lower())
    q.put('q')


def play(gw, name, out=print, typed=None, stop_after=None):
    token, err = gw.join(name)
    if not token:
        out(f'could not join: {err}')
        return 1
    out(f'joined as {name}. type a move and press Enter. q + Enter leaves.')
    if typed is None:
        typed = queue.Queue()
        threading.Thread(target=read_lines, args=(typed,), daemon=True).start()
    seen_round = asked_round = None
    misses = 0
    try:
        while stop_after is None or stop_after():
            snap = gw.state(token)
            if snap is None:
                misses += 1
                if misses >= 10:
                    out('lost the game server (it stopped, or the network dropped). bye.')
                    return 1
                time.sleep(POLL)
                continue
            misses = 0
            me = snap.get('me') or {}
            if not me:
                out('the game dropped you (no check-in for 15 s). run it again to rejoin.')
                return 1
            history = [h for h in snap.get('history') or [] if isinstance(h, dict) and isinstance(h.get('round'), int)]
            if seen_round is None:                 # rounds before we joined are not ours to report
                seen_round = history[0]['round'] if history else -1
            new = [h for h in history if h['round'] > seen_round]
            for res in reversed(new):
                out(result_text(res, name))
            if new:
                seen_round = new[0]['round']
            rnd = snap.get('round') or {}
            moves = [m for m in snap.get('moves') or [] if isinstance(m, str)]
            if me.get('can_move') and rnd.get('round') != asked_round:
                asked_round = rnd.get('round')
                out(f'\nround {asked_round}: {menu(moves)}   ({rnd.get("left", "?")} s)')
            elif me.get('waiting') and rnd.get('round') != asked_round:
                asked_round = rnd.get('round')
                out(f'round {asked_round} already started: you play from the next one.')
            try:
                line = typed.get(timeout=POLL)
            except queue.Empty:
                continue
            if line in ('q', 'quit', 'exit'):
                return 0
            if not line:
                continue
            move = keys_for(moves).get(line)
            if not move:
                out(f'"{line}" is not a move. pick one of: {menu(moves)}')
                continue
            err = gw.move(token, move)
            out(f'  you played {move}' if not err else f'  not sent: {err}')
    except KeyboardInterrupt:
        return 0
    finally:
        try:
            gw.leave(token)
        except OSError:
            pass
        out('left the game.')
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description='play rock-paper-scissors in this terminal')
    ap.add_argument('--server', default='http://127.0.0.1:5000', help='the game page address (default: this pc)')
    ap.add_argument('--name', help='your player name (asked if left out)')
    a = ap.parse_args(argv)
    if not re.fullmatch(r'https?://[A-Za-z0-9.\-:\[\]]{1,80}/?', a.server):
        sys.exit('--server looks like http://192.168.0.33:5000')
    name = a.name
    while not name or not NAME_RE.fullmatch(name):
        if name:
            print('names are 1-16 letters, digits, _ or -')
        try:
            name = input('your name: ').strip()
        except (EOFError, KeyboardInterrupt):
            return 1
    gw = Gateway(a.server)
    try:
        if gw.state('') is None:
            sys.exit(f'no game at {a.server}. start it with PLAY.bat on the game pc (and check the address).')
    except OSError as e:
        sys.exit(f'cannot reach {a.server}: {e}. is the game running, and is this pc on the same network?')
    return play(gw, name)


if __name__ == '__main__':
    sys.exit(main())
