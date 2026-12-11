"""
play.py -- run the whole class game with no extra windows: broker, game server, scoreboard and bots, all hidden.

  python play.py                 start everything, open the scoreboard, then press Enter here to stop it all
  python play.py stop            stop a game that was left running (window closed, crash)
  python play.py --transport tcp start over TCP (or udp) instead of MQTT (remembered; the page's Game settings can switch it too)
  python play.py restart        stop + start (the page uses this when the host switches the connection)
  python play.py serve          server / docker: start, keep it running, restart anything that crashes, follow the page's
                                 Connection switch. stops cleanly on Ctrl+C or 'docker stop'
  python play.py --no-wait       start and return (for scripts / tests).  --no-browser = don't open the scoreboard
                                 other pcs on the same network play in a browser at http://THIS-PC-ADDRESS:5000 once
                                 NETWORK-FIREWALL.bat has been run (one click). the broker never leaves this pc.

double-clicking PLAY.bat does the first one. only processes this script started are ever stopped (pids are kept in .play.pids).
"""
import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import webbrowser

import config
import selfsetup

HERE = os.path.dirname(os.path.abspath(__file__))
PID_FILE = selfsetup.data_path('.play.pids')
TRANSPORT_FILE = selfsetup.data_path('.transport')   # the host's Connection choice (mqtt / tcp / udp), kept between runs
RESTART_FILE = selfsetup.data_path('.restart')       # serve mode: the page asks for a restart by writing this
PROCS = []                                           # the programs started this run (serve mode watches them)
MQTT_PORT, WEB_PORT = 1884, 5000      # the game broker and the scoreboard
# one bot per strategy. names must have a broker login + acl block (broker/passwd, broker/acl)
BOTS = [('alice', 'random'), ('bob', 'beat_last'), ('carol', 'markov'), ('dave', 'frequency'), ('erin', 'genai')]
NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
MAX_BROWSER_PLAYERS = 12   # a class of browser players, not just 4


find_mosquitto = selfsetup.find_mosquitto


def port_open(port):
    s = socket.socket()
    s.settimeout(0.3)
    try:
        return s.connect_ex(('127.0.0.1', port)) == 0
    finally:
        s.close()


def udp_in_use(port):
    # udp has no 'connect' to test with: if we can't bind the port, something already owns it
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.bind(('127.0.0.1', port))
        return False
    except OSError:
        return True
    finally:
        s.close()


def wait_for_udp(port, seconds=8):
    end = time.time() + seconds
    while time.time() < end:
        if udp_in_use(port):
            return True
        time.sleep(0.2)
    return False


def wait_for(port, seconds=8):
    end = time.time() + seconds
    while time.time() < end:
        if port_open(port):
            return True
        time.sleep(0.2)
    return False


FROZEN = getattr(sys, 'frozen', False)          # running as RPS Arena.exe (the windows app), not from source


def program(script, *args):
    """the command that runs one of the game's .py programs: python script.py, or inside the app: 'RPS Arena.exe --script'"""
    if FROZEN:
        return [sys.executable, '--script', script, *args]
    return [sys.executable, os.path.join(HERE, script), *args]


def launch(cmd, started, env=None):
    quiet = None if selfsetup.server_mode() else subprocess.DEVNULL   # server: every program's output goes to the log
    p = subprocess.Popen(cmd, cwd=HERE, creationflags=NO_WINDOW, stdout=quiet, stderr=quiet,
                         env={**os.environ, **env} if env else None)
    PROCS.append(p)
    started.append({'pid': p.pid, 'name': os.path.basename(cmd[1] if len(cmd) > 1 and cmd[0] == sys.executable else cmd[0])})


def alive_and_ours(pid):
    """the pid still exists AND is a python / mosquitto process (a reused pid is never killed)"""
    if os.name == 'nt':
        out = subprocess.run(['tasklist', '/FI', f'PID eq {pid}', '/FO', 'CSV', '/NH'], capture_output=True, text=True).stdout.lower()
        return 'python' in out or 'mosquitto' in out or (FROZEN and os.path.basename(sys.executable).lower() in out)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def stop_all():
    try:
        with open(PID_FILE, encoding='utf-8') as f:
            started = json.load(f)
    except (OSError, ValueError):
        started = []
    stopped = 0
    for item in started:
        pid = item.get('pid') if isinstance(item, dict) else None
        if isinstance(pid, int) and alive_and_ours(pid):
            if os.name == 'nt':
                subprocess.run(['taskkill', '/PID', str(pid), '/F'], capture_output=True)
            else:
                os.kill(pid, 15)
            stopped += 1
    try:
        os.remove(PID_FILE)
    except OSError:
        pass
    for p in PROCS:                             # collect the ones we started ourselves (no zombies on linux)
        try:
            p.wait(timeout=5)
        except Exception:
            pass
    PROCS.clear()
    return stopped


def read_transport():
    try:
        with open(TRANSPORT_FILE, encoding='utf-8') as f:
            t = f.read().strip()
    except OSError:
        t = 'mqtt'
    return t if t in config.TRANSPORTS else 'mqtt'


def save_transport(t):
    with open(TRANSPORT_FILE, 'w', encoding='utf-8') as f:
        f.write(t)


def start_all(open_browser, transport=None):
    stop_all()                                  # never a double start
    # work out how to run here: connection (mqtt needs mosquitto), broker files, a free web port
    transport = selfsetup.pick_transport(transport or read_transport())
    web_port = selfsetup.pick_web_port()
    broker_conf = broker_log = None
    if transport == 'mqtt':
        broker_conf, broker_log = selfsetup.broker_config(selfsetup.ensure_passwd(config.PASSWORD))
    if transport == 'udp':
        if udp_in_use(config.UDP_PORT):
            sys.exit(f'udp port {config.UDP_PORT} (the udp game server) is already in use by something else: close it first.')
        checks = ()
    else:
        game_port = MQTT_PORT if transport == 'mqtt' else config.TCP_PORT
        checks = ((game_port, 'the class broker' if transport == 'mqtt' else 'the tcp game server'),)
    for port, what in checks:
        if port_open(port):
            sys.exit(f'port {port} ({what}) is already in use by something else: close it first.')
    mosq = selfsetup.find_mosquitto() if transport == 'mqtt' else None
    py, started = sys.executable, []
    env = {'RPS_TRANSPORT': transport, 'RPS_WEB_PORT': str(web_port)}   # every program connects the same way
    if broker_log:
        env['RPS_BROKER_LOG'] = broker_log
        try:
            open(broker_log, 'w').close()       # fresh broker log for this game
        except OSError:
            pass                                # learn mode just shows less; the game itself doesn't need it
    if selfsetup.server_mode():
        env['RPS_HOST_PASSWORD'] = selfsetup.host_password()
    try:
        if transport == 'mqtt':
            launch([mosq, '-c', broker_conf], started)
            if not wait_for(MQTT_PORT):
                raise RuntimeError('the broker did not come up')
            launch(program('server_mqtt.py'), started, env)
        elif transport == 'tcp':
            launch(program('server_tcp.py'), started, env)   # no broker: the server takes the connections
            if not wait_for(config.TCP_PORT):
                raise RuntimeError('the tcp game server did not come up')
        else:
            launch(program('server_udp.py'), started, env)   # no broker, no connections: datagrams
            if not wait_for_udp(config.UDP_PORT):
                raise RuntimeError('the udp game server did not come up')
        # the page answers other pcs too (windows still blocks them until NETWORK-FIREWALL.bat)
        web_env = {**env, 'RPS_WEB_HOST': '0.0.0.0', 'RPS_MAX_HUMANS': str(MAX_BROWSER_PLAYERS)}
        launch(program('scoreboard.py'), started, web_env)
        if not wait_for(web_port):
            raise RuntimeError('the scoreboard did not come up')
        for name, strategy in BOTS:
            launch(program('client_mqtt.py', name, strategy), started, {**env, 'RPS_CONTROL': '1'})
        with open(PID_FILE, 'w', encoding='utf-8') as f:
            json.dump(started, f)
    except Exception as e:
        with open(PID_FILE, 'w', encoding='utf-8') as f:
            json.dump(started, f)
        stop_all()                              # half-started: clean up instead of leaving pieces running
        sys.exit(f'could not start the game: {e}')
    if open_browser:
        webbrowser.open(f'http://127.0.0.1:{web_port}')
    what = 'broker, server' if transport == 'mqtt' else f'{transport} game server'
    print(f'game running over {transport.upper()}: {what}, scoreboard (http://127.0.0.1:{web_port}) and bots {", ".join(n for n, _ in BOTS)}.', flush=True)
    if selfsetup.server_mode():
        print(f'PLAYERS: open http://THIS-SERVER:{web_port} (or the port docker maps to it), type a name, press Join.', flush=True)
        return transport
    print(f'PLAYERS ON YOUR NETWORK: open http://{config.lan_ip()}:{web_port} in a browser, type a name, press Join (up to {MAX_BROWSER_PLAYERS} at once).')
    print('if they cannot connect, run NETWORK-FIREWALL.bat once (click Yes). when class is over: CLOSE-FIREWALL.bat, then press Enter here.')
    return transport


def serve():
    """server / docker: run the game and keep it running. checks every second:
      - the page asked for another connection (RESTART_FILE)  -> restart on it
      - one of the programs stopped (crash)                    -> restart everything, waiting longer each time (1 s .. 60 s)
      - docker stop / Ctrl+C                                   -> stop everything cleanly"""
    import signal
    os.environ['RPS_SUPERVISED'] = '1'          # the page's Connection switch then asks us (see scoreboard.restart_game)
    stopping = []
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *a: stopping.append(1))
    backoff, healthy_since = 1, None
    while not stopping:
        try:
            start_all(False)
            healthy_since = time.time()
        except SystemExit as e:                 # could not start (port taken, broker failed...): say why, try again later
            print(f'watch: {e}. trying again in {backoff} s', flush=True)
            time.sleep(backoff)
            backoff = min(60, backoff * 2)
            continue
        while not stopping:
            time.sleep(1)
            if os.path.exists(RESTART_FILE):
                try:
                    os.remove(RESTART_FILE)
                except OSError:
                    pass
                print(f'watch: the host switched the connection to {read_transport().upper()}: restarting', flush=True)
                break
            dead = [p for p in PROCS if p.poll() is not None]
            if dead:
                print(f'watch: {len(dead)} program(s) stopped on their own: restarting the game in {backoff} s', flush=True)
                time.sleep(backoff)
                backoff = min(60, backoff * 2)
                break
            if healthy_since and time.time() - healthy_since > 120:
                backoff = 1                     # ran fine for 2 minutes: next crash restarts quickly again
    print(f'stopped {stop_all()} process(es).', flush=True)


def main():
    ap = argparse.ArgumentParser(description='run the whole class game, hidden')
    ap.add_argument('action', nargs='?', choices=['start', 'stop', 'restart', 'serve'], default='start')
    ap.add_argument('--transport', choices=config.TRANSPORTS, help='mqtt, tcp or udp (remembered for next time)')
    ap.add_argument('--no-wait', action='store_true', help='start and return instead of waiting for Enter')
    ap.add_argument('--no-browser', action='store_true', help='do not open the scoreboard page')
    a = ap.parse_args()
    if a.action == 'stop':
        print(f'stopped {stop_all()} process(es).')
        return
    if a.transport:
        save_transport(a.transport)
    if a.action == 'serve':
        serve()
        return
    if a.action == 'restart':
        time.sleep(1)                           # the page that asked for it gets its answer first
    start_all(not a.no_browser)
    if a.no_wait or a.action == 'restart':
        return
    try:
        input('press Enter here to stop the game... ')
    except (KeyboardInterrupt, EOFError):
        pass
    print(f'stopped {stop_all()} process(es).')


if __name__ == '__main__':
    main()
