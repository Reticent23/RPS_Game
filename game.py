# rules tables: move -> the moves it beats
RULES = {
    'rps': {
        'rock': {'scissors'},
        'paper': {'rock'},
        'scissors': {'paper'},
    },
    'rpsls': {
        'rock': {'scissors', 'lizard'},
        'paper': {'rock', 'spock'},
        'scissors': {'paper', 'lizard'},
        'lizard': {'paper', 'spock'},
        'spock': {'rock', 'scissors'},
    },
}


def resolve(moves, rules=RULES['rps']):
    # moves = {player: move}. returns (winners, reason). works for any number of players
    if len(moves) < 2:
        return [], 'not enough moves'
    present = set(moves.values())
    # a move wins if nothing on the table beats it AND it beats something on the table
    top = {m for m in present
           if not any(m in rules[o] for o in present) and rules[m] & present}
    if not top:
        return [], 'draw'   # all the same, or everything is beaten by something
    winners = [p for p, m in moves.items() if m in top]
    return winners, ' / '.join(sorted(top)) + ' wins'
