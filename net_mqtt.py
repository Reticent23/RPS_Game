# one place that builds a broker connection, so server/clients/scoreboard all log in the same way
import paho.mqtt.client as mqtt
import config


def make_client(user, client_id=None):
    # Connection: TCP in the page's game settings -> a direct tcp connection to the game server, same interface
    if config.TRANSPORT in ('tcp', 'udp'):
        if config.TRANSPORT == 'tcp':
            from net_tcp import TcpClient as Client
        else:
            from net_udp import UdpClient as Client   # Connection: UDP -> single datagrams, no connection
        client = Client(user, client_id)
        client.username_pw_set(user, config.PASSWORD)
        return client
    # client ids must be unique: a second connection with the same id makes the broker drop the first one
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id or 'rps-' + user)
    client.username_pw_set(user, config.PASSWORD)
    if config.TLS:
        client.tls_set(ca_certs=config.CA)   # check the broker's cert against our class CA
        if config.HOST not in config.LOCAL_HOSTS:
            # the broker's cert says "localhost", but another pc connects by ip address. skip only the NAME check:
            # the cert still has to be signed by our class CA, so nobody else can pose as the broker
            client.tls_insecure_set(True)
    return client
