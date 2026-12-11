# shared settings for the game's broker
import os
import socket

# the broker's address. the game and its bots always run on the game PC, so this is localhost
HOST = os.environ.get('RPS_HOST', 'localhost')
# the built-in bots all share this one
PASSWORD = os.environ.get('RPS_PASSWORD', 'rpsclass')

LOCAL_HOSTS = ('localhost', '127.0.0.1')   # anything else = another pc, so we're on the network


def lan_ip():
    # this pc's address on the network. a udp "connect" sends nothing, it just makes windows pick the route
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(('10.255.255.255', 1))
        return s.getsockname()[0]
    except OSError:
        return '127.0.0.1'
    finally:
        s.close()


# set RPS_TLS=1 to use the encrypted listener, RPS_GAME=rpsls for lizard-spock
TLS = os.environ.get('RPS_TLS') == '1'
GAME = os.environ.get('RPS_GAME', 'rps')
MQTT_PORT = 8884 if TLS else 1884
# how the game connects, picked in the page's Game settings (play.py keeps the choice in .transport):
#   mqtt = everything goes through the mosquitto broker (publish / subscribe)
#   tcp  = every program keeps one direct TCP connection to the game server, no broker
#   udp  = single packets (datagrams) to the game server: no connection, no delivery guarantee
TRANSPORTS = ('mqtt', 'tcp', 'udp')


def _saved_transport():
    # play.py passes RPS_TRANSPORT to everything it starts. anything run by hand (cheater.py, evaluate.py)
    # follows the game that's running: the host's last choice, kept in .transport
    try:
        folder = os.environ.get('RPS_DATA') or os.path.dirname(os.path.abspath(__file__))   # docker keeps it in its data volume
        with open(os.path.join(folder, '.transport'), encoding='utf-8') as f:
            return f.read().strip()
    except OSError:
        return 'mqtt'


TRANSPORT = os.environ.get('RPS_TRANSPORT') or _saved_transport()
if TRANSPORT not in TRANSPORTS:
    TRANSPORT = 'mqtt'
TCP_PORT = 1885     # the game server's own tcp port (this pc only, like the broker)
UDP_PORT = 1886     # ...and its udp port
PORT = {'tcp': TCP_PORT, 'udp': UDP_PORT}.get(TRANSPORT, MQTT_PORT)   # what every client connects to
MAX_LOSS = 50       # the udp packet-loss slider goes 0..50 %
CA = os.path.join(os.path.dirname(__file__), 'broker', 'certs', 'ca.crt')

ROUND_SECONDS = 8   # how long players get to move. a round still ends early once everyone has moved,
                    # so bots-only rounds stay fast; people playing in the browser get the full 8 s
PAUSE = 1.7         # break between rounds (the scoreboard's PAUSE_S matches)
MATCH_PAUSE = 3.2    # longer break after the round that wins a match (the scoreboard plays that round 1.6x slower)
WIN_AT = 5          # first to this many round wins takes the match
# teaching pace: while anyone has the page's Learn switch on, breaks are LEARN_PACE x longer and a round stays open
# at least LEARN_MIN_ROUND seconds, so people can follow the messages. back to normal once nobody is learning
LEARN_PACE = 3
LEARN_MIN_ROUND = 4.5
MAX_NAME = 16       # longest player name (letters, digits, _ and -): the referee and the mqtt server both use this
