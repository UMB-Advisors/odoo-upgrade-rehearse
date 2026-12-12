#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Egress guard for a rehearsal network: run inside a container on that network.

    egress_guard.py SUBNET GATEWAY "CONTAINER_IP/LEN ..."

Exits 1 if any external TCP/DNS works, or if the host answers on the bridge.
Host candidates are the configured gateway and the subnet's first address (where
docker puts the bridge), minus addresses held by containers on the network: with
inhibit_ipv4 docker gives .1 to a container, and probing our own postgres is no proof.
"""
import ipaddress
import socket
import sys

HOST_PORTS = (22, 25, 53, 80, 443, 465, 587, 2375, 5432, 8069, 11434)


def main():
    net = ipaddress.ip_network(sys.argv[1])
    ours = {a.split("/")[0] for a in sys.argv[3].split()}
    ours.add(socket.gethostbyname(socket.gethostname()))
    cand = {str(next(net.hosts()))}
    try:
        cand.add(str(ipaddress.ip_address(sys.argv[2])))
        print(f"bridge has host address {sys.argv[2]} (network not created with inhibit_ipv4)")
    except ValueError:  # inhibit_ipv4: the bridge holds no address, docker reports none
        print("bridge holds no host address (inhibit_ipv4)")
    cand -= ours
    bad = []
    for h in sorted(cand):
        for port in HOST_PORTS:
            try:
                socket.create_connection((h, port), 1).close()
                bad.append(f"tcp host {h}:{port}")
            except OSError:
                pass
    print(f"host candidates {sorted(cand)}, containers excluded {sorted(ours)}: "
          f"{len(bad)} of {len(cand) * len(HOST_PORTS)} probes answer")
    for host, port in (("1.1.1.1", 443), ("8.8.8.8", 53)):
        try:
            socket.create_connection((host, port), 3).close()
            bad.append(f"tcp {host}:{port}")
        except OSError as e:
            print(f"egress denied tcp {host}:{port}: {type(e).__name__}")
    try:
        socket.getaddrinfo("www.googleapis.com", 443)
        bad.append("dns www.googleapis.com")
    except OSError as e:
        print(f"egress denied dns www.googleapis.com: {type(e).__name__}")
    if bad:
        print("EGRESS OPEN:", bad)
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
