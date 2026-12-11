"""
selfsetup.py -- the game works out how to run wherever it lands (this pc, another pc, a docker container on a server)
and sets up what's missing by itself. play.py calls prepare() before it starts anything.

  - where to keep its files: RPS_DATA (a docker volume), else the game folder
  - the broker's password file: written here if missing (same hash format as mosquitto_passwd), for every login in broker/acl
  - the broker's config: written fresh each start with absolute paths; the encrypted (TLS) listener only if its certificate
    files are actually there, so a missing key never stops the broker from starting
  - which connection: the host's choice, but MQTT needs mosquitto. if it isn't installed, TCP is used instead (and it says so)
  - the web port: 5000, or the next free one if something else already has it
  - server mode (RPS_SERVER=1, set in the docker image): the host logs in with a password instead of sitting at the game pc.
    RPS_HOST_PASSWORD, else one is made up once and kept in the data folder (and printed in the log)

every decision is printed, so 'what did it do and why' is always in the log.
"""
import base64
import hashlib
import os
import secrets
import shutil
import socket

HERE = os.path.dirname(os.path.abspath(__file__))
BROKER_DIR = os.path.join(HERE, 'broker')


def data_dir():
    d = os.environ.get('RPS_DATA') or HERE
    os.makedirs(d, exist_ok=True)
    return d


def data_path(name):
    return os.path.join(data_dir(), name)


def server_mode():
    return os.environ.get('RPS_SERVER') == '1'


BUNDLED_BROKER = os.path.join(HERE, 'mosquitto')   # the windows app ships its own broker here


def find_mosquitto():
    bundled = os.path.join(BUNDLED_BROKER, 'mosquitto.exe')
    if os.path.isfile(bundled):
        return bundled
    return shutil.which('mosquitto') or next(
        (p for p in (r'C:\Program Files\mosquitto\mosquitto.exe', '/usr/sbin/mosquitto', '/usr/local/sbin/mosquitto') if os.path.isfile(p)), None)


def find_mosquitto_passwd():
    bundled = os.path.join(BUNDLED_BROKER, 'mosquitto_passwd.exe')
    if os.path.isfile(bundled):
        return bundled
    return shutil.which('mosquitto_passwd') or next(
        (p for p in (r'C:\Program Files\mosquitto\mosquitto_passwd.exe', '/usr/bin/mosquitto_passwd') if os.path.isfile(p)), None)


# ---- broker password file ----
def mosquitto_hash(password, iterations=1000):
    """the line format mosquitto_passwd writes: $7$iterations$salt$hash (pbkdf2-sha512, 64-byte hash). the salt is
    12 bytes: mosquitto 2.0 only reads 12 (2.1 writes 64 but still reads 12), so this works with every 2.x broker"""
    salt = os.urandom(12)
    h = hashlib.pbkdf2_hmac('sha512', password.encode(), salt, iterations, dklen=64)
    return '$7$%d$%s$%s' % (iterations, base64.b64encode(salt).decode(), base64.b64encode(h).decode())


def check_hash(password, line_hash):
    try:
        _, alg, it, salt, h = line_hash.split('$')
        salt_b, h_b = base64.b64decode(salt), base64.b64decode(h)
        return alg == '7' and hashlib.pbkdf2_hmac('sha512', password.encode(), salt_b, int(it), dklen=len(h_b)) == h_b
    except (ValueError, TypeError):
        return False


def ensure_passwd(password, say=print):
    """-> path of a password file with every acl login and this password, written fresh in the data folder at every start.
    fresh each time = it always matches the broker that's installed now (2.0 and 2.1 write different formats) and the
    current class password, so an old or broken file can never lock the game out"""
    from hub import load_acl
    users = sorted(load_acl()[0])
    path = data_path('passwd')
    tool = find_mosquitto_passwd()
    if tool:   # the broker's own tool: its format always matches the installed broker version
        import subprocess
        try:
            if os.path.exists(path):
                os.remove(path)
            for i, u in enumerate(users):
                subprocess.run([tool] + (['-c'] if i == 0 else []) + ['-b', path, u, password],
                               check=True, capture_output=True, timeout=20)
            say(f'setup: wrote the broker password file for {len(users)} logins with mosquitto_passwd -> {path}')
            return path
        except (OSError, subprocess.SubprocessError):
            say('setup: mosquitto_passwd failed, writing the password file directly instead')
    with open(path, 'w', encoding='utf-8', newline='\n') as f:
        for u in users:
            f.write(f'{u}:{mosquitto_hash(password)}\n')
    say(f'setup: wrote the broker password file for {len(users)} logins -> {path}')
    return path


# ---- broker config ----
def broker_config(passwd, say=print):
    """write the broker config for this run (absolute paths). -> (config path, broker log path)"""
    log = data_path('broker.log')
    certs = [os.path.join(BROKER_DIR, 'certs', n) for n in ('ca.crt', 'server.crt', 'server.key')]
    lines = ['# written by selfsetup.py at every start -- edit broker/mosquitto.conf\'s comments for the why',
             'allow_anonymous false', f'password_file {passwd}', f'acl_file {os.path.join(BROKER_DIR, "acl")}',
             'listener 1884 127.0.0.1']
    if all(os.path.isfile(c) for c in certs):
        lines += ['listener 8884 127.0.0.1', f'cafile {certs[0]}', f'certfile {certs[1]}', f'keyfile {certs[2]}', 'tls_version tlsv1.3']
    else:
        say('setup: no TLS certificate files, so the broker runs without its encrypted listener (the game uses the plain one)')
    lines += [f'log_dest file {log}'] + [f'log_type {t}' for t in ('error', 'warning', 'notice', 'information', 'debug')]
    lines += ['log_timestamp_format %H:%M:%S']
    path = data_path('mosquitto.conf')
    with open(path, 'w', encoding='utf-8', newline='\n') as f:
        f.write('\n'.join(lines) + '\n')
    return path, log


# ---- connection + ports ----
def pick_transport(wanted, say=print):
    if wanted == 'mqtt' and not find_mosquitto():
        say('setup: MQTT needs mosquitto, which isn\'t installed here, so the game runs over TCP instead')
        return 'tcp'
    return wanted


def port_free(port, host='0.0.0.0'):
    s = socket.socket()
    try:
        if os.name != 'nt':
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)   # linux: a just-closed port is fine to reuse
        s.bind((host, port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def pick_web_port(say=print, first=None, tries=20):
    first = first or int(os.environ.get('RPS_WEB_PORT', '5000'))
    import time
    for _ in range(15):                 # a restart just closed the old page server: give the port a moment to free up
        if port_free(first):
            return first
        time.sleep(0.2)
    for p in range(first, first + tries):
        if port_free(p):
            if p != first:
                say(f'setup: port {first} is taken, so the page uses port {p}')
            return p
    return first


# ---- server mode: the host logs in with a password ----
def host_password(say=print):
    pw = os.environ.get('RPS_HOST_PASSWORD')
    if pw:
        return pw
    path = data_path('host_password.txt')
    try:
        with open(path, encoding='utf-8') as f:
            pw = f.read().strip()
    except OSError:
        pw = ''
    if len(pw) < 8:
        pw = secrets.token_urlsafe(9)
        with open(path, 'w', encoding='utf-8') as f:
            f.write(pw)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    say(f'setup: host password for Game settings: {pw}   (kept in {path}; set RPS_HOST_PASSWORD to choose your own)')
    return pw
