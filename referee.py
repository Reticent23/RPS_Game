# the game core. knows nothing about mqtt, the server just feeds it and passes on what it sends
import re
import threading
import time
import config
from game import RULES, resolve


# what the host may set from the scoreboard page: first to N round wins, and seconds per round
WIN_AT_RANGE = (1, 10)
SECONDS_RANGE = (3, 15)


def whole(value, lo, hi):
    """value if it is a whole number lo..hi, else None. bool is an int in python, so it is refused on purpose"""
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        return None
    return value


class Referee:
    def __init__(self, send, game=None, seconds=None, win_at=None):
        self.send = send   # send(event, data) where event = round / results / state
        self.game = game or config.GAME
        self.rules = RULES[self.game]
        self.seconds = config.ROUND_SECONDS if seconds is None else seconds
        self.win_at = win_at or config.WIN_AT
        self.players = set()   # joined names
        self.scores = {}
        self.matches = {}   # matches won
        self.labels = {}    # what each player says it is: a strategy name, or 'human'. display only
        self.moves = {}
        self.round_no = 0
        self.last = None
        self.pace = 'normal'   # 'learn' = teaching pace (longer breaks, rounds open a little longer)
        self.lock = threading.Lock()

    def join(self, name, label=None):
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,%d}' % config.MAX_NAME, str(name)):
            return False
        if label is not None and not re.fullmatch(r'[a-z_]{1,16}', str(label)):
            label = None   # a bad label is dropped, not a reason to refuse the player
        with self.lock:
            self.players.add(name)
            self.scores.setdefault(name, 0)
            self.matches.setdefault(name, 0)
            if label:
                self.labels[name] = label
        self.send('state', self.state())
        return True

    def set_options(self, win_at, seconds):
        """host settings. False (nothing changed) unless both are whole numbers in range. new settings = a fresh match, scores back to 0"""
        win_at, seconds = whole(win_at, *WIN_AT_RANGE), whole(seconds, *SECONDS_RANGE)
        if win_at is None or seconds is None:
            return False
        with self.lock:
            self.win_at, self.seconds = win_at, seconds
            self.scores = {p: 0 for p in self.scores}
        self.send('state', self.state())
        return True

    def set_pace(self, pace):
        """'normal' or 'learn'. only the timing changes: scores and the match carry on"""
        if pace not in ('normal', 'learn'):
            return False
        with self.lock:
            changed, self.pace = self.pace != pace, pace
        if changed:
            self.send('state', self.state())
        return True

    def leave(self, name):
        with self.lock:
            self.players.discard(name)
            self.moves.pop(name, None)
        self.send('state', self.state())

    def move(self, name, round_no, move):
        # only joined players, only this round, only real moves, first answer wins
        with self.lock:
            if name in self.players and round_no == self.round_no \
                    and isinstance(move, str) and move in self.rules and name not in self.moves:
                self.moves[name] = move

    def _everyone_moved(self, expected):
        # a player who left mid-round (crash -> last will) is no longer waited for
        with self.lock:
            return all(p in self.moves for p in expected & self.players)

    def state(self):
        with self.lock:
            people = {n: {'score': self.scores[n], 'matches': self.matches[n], 'label': self.labels.get(n, '')}
                      for n in self.players}
            return {'game': self.game, 'win_at': self.win_at, 'seconds': self.seconds, 'pace': self.pace, 'players': people, 'last': self.last}

    def play_round(self):
        with self.lock:
            self.round_no += 1
            self.moves = {}
            n = self.round_no
            expected = set(self.players)   # only these got the round message; anyone joining now waits for the next round
        self.send('round', {'round': n, 'seconds': self.seconds, 'game': self.game})
        start = time.time()
        end = start + self.seconds
        # teaching pace: stay open a little while even if everyone answered at once, so the moves can be watched
        earliest = start + (min(config.LEARN_MIN_ROUND, self.seconds) if self.pace == 'learn' else 0)
        # stop early once everyone who was in the round (and is still here) answered, otherwise wait out the timeout
        while time.time() < end and (time.time() < earliest or not self._everyone_moved(expected)):
            time.sleep(0.05)
        with self.lock:
            moves = dict(self.moves)
            winners, reason = resolve(moves, self.rules)
            for w in winners:
                if w in self.scores:
                    self.scores[w] += 1
            # everyone who reached the target this round wins the match (a 3-way tie used to name only the first one)
            champs = [p for p in winners if self.scores.get(p, 0) >= self.win_at]
            self.last = {'round': n, 'moves': moves, 'winners': winners, 'reason': reason,
                         'scores': dict(self.scores), 'match_winner': champs[0] if champs else None, 'match_winners': champs}
            if champs:
                for c in champs:
                    self.matches[c] += 1
                self.scores = {p: 0 for p in self.scores}   # new match
        self.send('results', self.last)
        self.send('state', self.state())

    def run(self):
        while True:
            if len(self.players) >= 2:
                self.play_round()
                won = bool((self.last or {}).get('match_winner'))
                slow = config.LEARN_PACE if self.pace == 'learn' else 1
                time.sleep((config.MATCH_PAUSE if won else config.PAUSE) * slow)
            else:
                time.sleep(0.5)
