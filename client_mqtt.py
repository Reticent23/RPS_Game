# usage: python client_mqtt.py NAME STRATEGY    (strategy: random, beat_last, markov, frequency, genai)
import json
import os
import sys
import config
from net_mqtt import make_client
from player import Player, apply_control
from strategies import STRATEGIES, WHY, warm_up

name = sys.argv[1]
player = Player(name, STRATEGIES[sys.argv[2]])
if sys.argv[2] == 'genai':
    print('llm ready' if warm_up() else 'llm not answering: this bot will play random until it does')

CONTROL = os.environ.get('RPS_CONTROL') == '1'   # play.py sets it for its own bots: the host can change their style from the page
CONTROL_TOPIC = 'rps/admin/bot/' + name
playing, style_now = True, sys.argv[2]   # what the host last set: a reconnect must not undo it
client = make_client(name)
client.will_set('rps/leave/' + name, 'bye', qos=1)   # broker says goodbye for us if we die


def on_connect(client, userdata, flags, rc, props):
    if rc.is_failure:
        print('broker refused us:', rc)
        return
    client.subscribe([('rps/round', 1), ('rps/results', 1)] + ([(CONTROL_TOPIC, 1)] if CONTROL else []))
    if playing:
        client.publish('rps/join/' + name, json.dumps({'label': style_now}), qos=1)   # label = strategy, shown on the scoreboard


def on_message(client, userdata, msg):
    global playing, style_now
    try:
        data = json.loads(msg.payload)
        if CONTROL and msg.topic == CONTROL_TOPIC:
            style = apply_control(player, data, STRATEGIES)
            if style == 'off':
                playing = False
                client.publish('rps/leave/' + name, 'bye', qos=1)   # steps out of the game, stays connected
            elif style:
                playing, style_now = True, style
                client.publish('rps/join/' + name, json.dumps({'label': style}), qos=1)
            print('host set my style:', style)
        elif not playing:
            pass   # switched off: ignore rounds until the host turns it back on
        elif msg.topic == 'rps/round':
            move = player.on_round(data)
            client.publish('rps/moves/' + name, json.dumps({'round': data['round'], 'move': move}), qos=1)
            why = WHY.pop(name, '')
            if why:   # learn mode: the reason for the pick. the scoreboard holds it back until the round is over
                client.publish('rps/why/' + name, json.dumps({'round': data['round'], 'why': why}), qos=1)
            print('round', data['round'], 'i play', move)
        else:
            print(player.on_results(data))
    except (ValueError, KeyError, TypeError, AttributeError):
        print('ignored a malformed message on', msg.topic)   # never die because of one bad message


client.on_connect = on_connect
client.on_message = on_message
client.connect(config.HOST, config.PORT)
client.loop_forever()
