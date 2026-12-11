# one function per strategy: (me, history, rules) -> a move. rules = {move: moves it beats}
# history = past results, newest last: {'round': n, 'moves': {player: move}, 'winners': [...], ...}
import json
import os
import random
import re
import urllib.request
from collections import Counter, defaultdict

# learn mode: each strategy leaves a one-line reason for its last pick here, keyed by the bot's name.
# the bot sends it after its move; the scoreboard only shows it once the round is over
WHY = {}
MAX_WHY = 160


def _why(me, text):
    WHY[me] = str(text)[:MAX_WHY]


def random_move(me, history, rules):
    move = random.choice(list(rules))
    _why(me, 'random: picked ' + move + ' at random, so there is no pattern to read')
    return move


def beat_last(me, history, rules):
    # play something that beats the most common move the others showed last round
    if not history:
        move = random.choice(list(rules))
        _why(me, 'beat_last: first round, nothing to look at yet, so ' + move + ' at random')
        return move
    others = [m for p, m in history[-1]['moves'].items() if p != me and m in rules]   # skip moves this game doesn't have
    if not others:
        move = random.choice(list(rules))
        _why(me, 'beat_last: nobody else played last round, so ' + move + ' at random')
        return move
    common = max(set(others), key=others.count)
    move = next(m for m in rules if common in rules[m])
    _why(me, f'beat_last: {common} was played most last round ({others.count(common)} of {len(others)}), {move} beats {common}')
    return move


def best_reply(predicted, rules):
    # predicted = the moves we expect the others to play. score each move: +1 per predicted move it beats,
    # -1 per predicted move that beats it. ties broken at random so we're not predictable either
    if not predicted:
        return random.choice(list(rules))
    score = {m: sum(p in rules[m] for p in predicted) - sum(m in rules[p] for p in predicted) for m in rules}
    top = max(score.values())
    return random.choice([m for m in rules if score[m] == top])


def _guesses(guess):
    # {player: predicted move} -> "alice: rock, bob: paper" (first 3, so the line stays short)
    items = sorted(guess.items())
    text = ', '.join(f'{p}: {m}' for p, m in items[:3])
    return text + (f' +{len(items) - 3} more' if len(items) > 3 else '')


def markov(me, history, rules, depth=50):
    # statistical: for each opponent, count what they played right after each of their own moves
    # (a first-order markov chain), then predict their next move from the move they just played
    recent = history[-depth:]
    predicted, guessed, example = [], {}, {}
    opponents = {p for r in recent for p in r['moves'] if p != me}
    for opp in opponents:
        seq = [r['moves'][opp] for r in recent if opp in r['moves'] and r['moves'][opp] in rules]
        if not seq:
            continue
        follows = defaultdict(Counter)
        for prev, nxt in zip(seq, seq[1:]):
            follows[prev][nxt] += 1
        after = follows.get(seq[-1])
        # never seen what comes after their last move: fall back to their most used move
        guess = (after or Counter(seq)).most_common(1)[0][0]
        predicted.append(guess)
        guessed[opp] = guess
        if after and opp not in example:
            example[opp] = (seq[-1], guess, after[guess], sum(after.values()))
    move = best_reply(predicted, rules)
    if not guessed:
        _why(me, 'markov: no history yet, so ' + move + ' at random')
    elif example:
        opp, (last, nxt, n, total) = sorted(example.items())[0]
        _why(me, f'markov: after {last}, {opp} played {nxt} {n} of {total} times. expecting {_guesses(guessed)}, so {move}')
    else:
        _why(me, f'markov: no pattern yet, using favourite moves ({_guesses(guessed)}), so {move}')
    return move


def frequency(me, history, rules, window=20):
    # heuristic: each opponent's most used move over the last `window` rounds, then beat as many as possible
    recent = history[-window:]
    counts = defaultdict(Counter)
    for r in recent:
        for p, m in r['moves'].items():
            if p != me and m in rules:
                counts[p][m] += 1
    favourite = {p: c.most_common(1)[0][0] for p, c in counts.items()}
    move = best_reply(list(favourite.values()), rules)
    if favourite:
        _why(me, f'frequency: most played in the last {min(window, len(recent))} rounds ({_guesses(favourite)}), {move} beats the most of them')
    else:
        _why(me, 'frequency: no history yet, so ' + move + ' at random')
    return move


# generative ai: asks a local llm in lm studio over its openai-style http api. no key, nothing leaves the pc.
# change with RPS_LLM_URL / RPS_LLM_MODEL. a round is only a few seconds, so after LLM_TIMEOUT it plays random instead.
# qwen3-4b-2507: small, answers in ~0.1 s, no long "thinking" step. the first call loads it (falls back to random)
# 127.0.0.1, not localhost: on windows "localhost" tries ipv6 first, which can cost ~2 s
LLM_URL = os.environ.get('RPS_LLM_URL', 'http://127.0.0.1:1234/v1/chat/completions')
LLM_MODEL = os.environ.get('RPS_LLM_MODEL', 'qwen/qwen3-4b-2507')
LLM_TIMEOUT = 2.5
llm_stats = Counter()   # how often the llm answered vs. the random fallback (for the report)


def genai_prompt(me, history, rules, last=10):
    recent = history[-last:]
    lines = []
    for r in recent:
        moves = ', '.join(f'{p}={m}' for p, m in sorted(r['moves'].items()) if p != me)
        lines.append(f"round {r['round']}: {moves or 'nobody'}")
    # a per-player summary: small models read counts far better than they spot patterns in a raw list
    summary = []
    for p in sorted({p for r in recent for p in r['moves'] if p != me}):
        seq = [r['moves'][p] for r in recent if p in r['moves']]
        counts = ', '.join(f'{m} {n}x' for m, n in Counter(seq).most_common())
        summary.append(f'{p}: last {len(seq)} moves = {counts}; most recent = {seq[-1]}')
    beats = '; '.join(f"{m} beats {', '.join(sorted(b))}" for m, b in rules.items())
    return ('You are playing a multi-player rock-paper-scissors style game.\n'
            f'Rules: {beats}.\n'
            'What the other players played recently (oldest first):\n' + ('\n'.join(lines) or 'no rounds yet') + '\n'
            + ('Summary per player:\n' + '\n'.join(summary) + '\n' if summary else '')
            + 'Look for habits (repeating a move, a fixed cycle). '
            f"Predict the move the other players are most likely to play next. Answer with exactly ONE word from: {', '.join(rules)}.")


def warm_up(timeout=60):
    """load the model before the bot joins, so round 1 isn't spent waiting on it. -> True if the llm answered"""
    body = json.dumps({'model': LLM_MODEL, 'messages': [{'role': 'user', 'content': 'Say ready.'}], 'max_tokens': 4}).encode()
    try:
        req = urllib.request.Request(LLM_URL, data=body, headers={'Content-Type': 'application/json'})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            json.loads(resp.read(65536))['choices'][0]['message']['content']
        return True
    except (OSError, ValueError, KeyError, IndexError, TypeError):
        return False


def genai(me, history, rules):
    body = json.dumps({'model': LLM_MODEL, 'messages': [{'role': 'user', 'content': genai_prompt(me, history, rules)}],
                       'max_tokens': 8, 'temperature': 0.3}).encode()
    try:
        req = urllib.request.Request(LLM_URL, data=body, headers={'Content-Type': 'application/json'})
        with urllib.request.urlopen(req, timeout=LLM_TIMEOUT) as resp:
            text = json.loads(resp.read(65536))['choices'][0]['message']['content']
        words = re.findall(r'[a-z]+', str(text).lower())
        guess = next((w for w in words if w in rules), None)   # the llm's prediction of what THEY play
        if guess:
            llm_stats['llm'] += 1
            move = best_reply([guess], rules)   # so we play what beats it
            _why(me, f'genai: the local AI predicted the others play {guess}, so {move}')
            return move
        llm_stats['bad_answer'] += 1
        why = "genai: the AI's answer wasn't a move"
    except (OSError, ValueError, KeyError, IndexError, TypeError):   # down, slow, or a reply in the wrong shape
        llm_stats['timeout_or_error'] += 1
        why = f"genai: the AI didn't answer within {LLM_TIMEOUT} s"
    move = random.choice(list(rules))
    _why(me, f'{why}, so {move} at random')
    return move


STRATEGIES = {'random': random_move, 'beat_last': beat_last, 'markov': markov, 'frequency': frequency, 'genai': genai}
