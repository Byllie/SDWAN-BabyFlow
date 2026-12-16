#!/usr/bin/env python3
"""SDWAN-BabyFlow : client en ligne de commande du contrôleur os-ken.

Le CLI ne parle plus OpenFlow : il envoie ses demandes au contrôleur
(API HTTP/JSON), qui programme les switchs.

Usage (depuis PCC) :
    python3 cli.py ovs3.clab.yml show                  # topologie (local)
    python3 cli.py ovs3.clab.yml connect               # raccorde les switchs au contrôleur
    python3 cli.py ovs3.clab.yml switches              # état vu par le contrôleur
    python3 cli.py ovs3.clab.yml ports C
    python3 cli.py ovs3.clab.yml add-flow C --proto icmp --ip-dst PCB --action drop
    python3 cli.py ovs3.clab.yml policies
    python3 cli.py ovs3.clab.yml del-flow C --proto icmp --ip-dst PCB
    python3 cli.py ovs3.clab.yml del-flow --id 3

URL du contrôleur : --api ou variable SDWAN_API (défaut http://127.0.0.1:8080).
"""
import argparse
import json
import os
import subprocess
import urllib.error
import urllib.request

from topology import Network

OVSDB_PORT = 6640
OPENFLOW_PORT = 6633
BRIDGE = "br0"


class ApiError(Exception):
    pass


class Api:
    def __init__(self, base):
        self.base = base.rstrip("/")

    def call(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return json.loads(resp.read() or b"null")
        except urllib.error.HTTPError as e:
            raise ApiError(json.loads(e.read() or b"{}").get("error", e.reason))
        except urllib.error.URLError as e:
            raise ApiError(f"contrôleur injoignable sur {self.base} ({e.reason}). "
                           f"Est-il lancé ?")


def connect_switches(net, fail_mode, port):
    """Via OVSDB : pointe chaque switch vers le contrôleur (IP de PCC sur son lien)."""
    for sw in net.switches:
        ctrl_ip = net.controller_ip_for(sw)
        cmd = ["ovs-vsctl", f"--db=tcp:{sw.mgmt_ip}:{OVSDB_PORT}",
               "set-fail-mode", BRIDGE, fail_mode, "--",
               "set-controller", BRIDGE, f"tcp:{ctrl_ip}:{port}"]
        try:
            subprocess.run(cmd, check=True, timeout=10)
        except FileNotFoundError:
            raise SystemExit("ovs-vsctl introuvable : lance le CLI depuis PCC")
        except subprocess.TimeoutExpired:
            raise SystemExit(f"{sw.name}: OVSDB {sw.mgmt_ip}:{OVSDB_PORT} injoignable")
        print(f"{sw.name}: contrôleur tcp:{ctrl_ip}:{port} ({fail_mode})")


def same_policy(net, p, switch, match):
    """Même switch et même match (PCB et 10.0.1.11 sont considérés égaux)."""
    def norm(m):
        return {k: net.resolve_ip(v) if k.startswith("ip_") else v
                for k, v in m.items()}
    return p["switch"] == switch and norm(p["match"]) == norm(match)


def print_policy(p):
    m = " ".join(f"{k}={v}" for k, v in p["match"].items()) or "*"
    print(f"  #{p['id']:<3} {p['switch']:<3} prio={p['priority']:<4} {m:<40} -> {p['action']}")


def main():
    p = argparse.ArgumentParser(description="SDWAN-BabyFlow CLI")
    p.add_argument("topology", help="fichier containerlab (ovs3.clab.yml)")
    p.add_argument("--api", default=os.environ.get("SDWAN_API", "http://127.0.0.1:8080"))
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("show", help="afficher la topologie lue dans le fichier")
    sp = sub.add_parser("connect", help="raccorder les switchs au contrôleur")
    sp.add_argument("--fail-mode", choices=["secure", "standalone"], default="secure")
    sp.add_argument("--port", type=int, default=OPENFLOW_PORT)
    sub.add_parser("switches", help="état des switchs vu par le contrôleur")
    sp = sub.add_parser("ports", help="ports OpenFlow d'un switch")
    sp.add_argument("switch")
    sub.add_parser("policies", help="lister les politiques")

    for name in ("add-flow", "del-flow"):
        sp = sub.add_parser(name)
        sp.add_argument("switch", nargs="?" if name == "del-flow" else None)
        sp.add_argument("--in-port", help="interface d'entrée, ex. eth1")
        sp.add_argument("--proto", choices=["icmp", "tcp", "udp"])
        sp.add_argument("--ip-src", help="IP ou nom d'hôte (ex. PCA)")
        sp.add_argument("--ip-dst", help="IP ou nom d'hôte (ex. PCB)")
        if name == "add-flow":
            sp.add_argument("--priority", type=int, default=100)
            sp.add_argument("--action", default="drop",
                            help="drop | normal | output:ethX")
        else:
            sp.add_argument("--id", type=int, help="supprimer la politique n° ID")
    args = p.parse_args()

    net = Network.from_file(args.topology)
    api = Api(args.api)

    try:
        if args.cmd == "show":
            print(f"Réseau {net.name}")
            for node in net.nodes.values():
                print(f"  {node}")
                for my_if, peer, peer_if in net.links_of(node.name):
                    print(f"      {my_if} -> {peer.name}:{peer_if}")

        elif args.cmd == "connect":
            connect_switches(net, args.fail_mode, args.port)

        elif args.cmd == "switches":
            for s in api.call("GET", "/switches"):
                state = f"connecté dpid={s['dpid']}" if s["connected"] else "NON connecté"
                print(f"  {s['name']:<3} {s['mgmt_ip']:<13} {state}  "
                      f"({s['policies']} politique(s))")

        elif args.cmd == "ports":
            ports = api.call("GET", f"/switches/{args.switch}/ports")
            for ifname, no in sorted(ports.items(), key=lambda x: x[1]):
                print(f"  {no:>3}  {ifname}")

        elif args.cmd == "policies":
            items = api.call("GET", "/policies")
            for pol in items:
                print_policy(pol)
            if not items:
                print("  (aucune politique)")

        else:
            match = {k: v for k, v in {"in_port": args.in_port, "proto": args.proto,
                                       "ip_src": args.ip_src,
                                       "ip_dst": args.ip_dst}.items() if v}
            if args.cmd == "add-flow":
                pol = api.call("POST", "/policies", {
                    "switch": args.switch, "priority": args.priority,
                    "match": match, "action": args.action})
                print(f"{args.switch}: politique #{pol['id']} ajoutée"
                      + ("" if pol["installed"] else " (switch non connecté : en attente)"))
            else:
                if args.id is not None:
                    ids = [args.id]
                elif args.switch:
                    ids = [q["id"] for q in api.call("GET", "/policies")
                           if same_policy(net, q, args.switch, match)]
                else:
                    p.error("del-flow : indiquer un switch et un match, ou --id")
                if not ids:
                    raise ApiError("aucune politique ne correspond")
                for pid in ids:
                    api.call("DELETE", f"/policies/{pid}")
                    print(f"politique #{pid} supprimée")
    except ApiError as e:
        p.exit(1, f"Erreur : {e}\n")


if __name__ == "__main__":
    main()