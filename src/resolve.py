"""Resolve a fetch target using the system DNS configuration. Invoked with a deadline by fetch.py."""

import socket
import sys

if __name__ == "__main__":
    addresses = socket.getaddrinfo(sys.argv[1], int(sys.argv[2]), type=socket.SOCK_STREAM)
    # Containers often have no IPv6 route, so prefer IPv4 when both are available.
    print(min((info[4][0] for info in addresses), key=lambda ip: ":" in ip))
