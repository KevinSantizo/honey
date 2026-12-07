from honeycomb.socket_client import broker


def send_socket_message(channel, message):
    broker.publish(str(channel), message)
