# wraps a strategy + the history it learns from. the mqtt client uses this
from game import RULES


class Player:
    def __init__(self, name, strategy):
        self.name = name
        self.strategy = strategy
        self.history = []

    def on_round(self, data):
        return self.strategy(self.name, self.history, RULES[data['game']])

    def on_results(self, data):
        self.history = (self.history + [data])[-200:]   # cap it so it can't grow forever
        text = data['reason'] + ' | winners: ' + (', '.join(data['winners']) or 'none')
        if data.get('match_winner'):
            text += ' | MATCH to ' + ', '.join(data.get('match_winners') or [data['match_winner']])
        return text


def apply_control(player, data, strategies):
    """the host's message for one bot: {"strategy": a style name or "off"}.
    returns the style, "off", or None for a bad message. a new style starts with a clean history"""
    style = data.get('strategy') if isinstance(data, dict) else None
    if style == 'off':
        return 'off'
    if isinstance(style, str) and style in strategies:
        player.strategy, player.history = strategies[style], []
        return style
    return None
