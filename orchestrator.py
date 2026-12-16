#!/usr/bin/env python3
"""
1. Lit le fichier d'intention (format containerlab) et crée des
   objets Python : Node (switch ou hôte) et Link.
2. Parle OpenFlow 1.3 à un switch choisi via la librairie python-openflow
   (pyof), à travers le réseau de gestion.

Usage (depuis PCC) :
    python3 orchestrator.py ovs3.clab.yml show
    python3 orchestrator.py ovs3.clab.yml init                  # ouvre OpenFlow sur chaque switch
    python3 orchestrator.py ovs3.clab.yml ports C
    python3 orchestrator.py ovs3.clab.yml add-flow C --priority 100 --proto icmp --ip-dst PCB --action drop
    python3 orchestrator.py ovs3.clab.yml del-flow C --proto icmp --ip-dst PCB
"""
import argparse
import socket
import subprocess
from dataclasses import dataclass, field

import yaml
from pyof.foundation.basic_types import UBInt8, UBInt16, UBInt32
from pyof.v0x04.common.action import ActionOutput
from pyof.v0x04.common.flow_instructions import InstructionApplyAction
from pyof.v0x04.common.flow_match import Match, OxmOfbMatchField, OxmTLV
from pyof.v0x04.common.header import Header, Type
from pyof.v0x04.common.port import PortNo
from pyof.v0x04.common.utils import unpack_message
from pyof.v0x04.controller2switch.barrier_request import BarrierRequest
from pyof.v0x04.controller2switch.flow_mod import FlowMod, FlowModCommand
from pyof.v0x04.controller2switch.multipart_request import (
    MultipartRequest, MultipartType)
from pyof.v0x04.symmetric.hello import Hello

OVSDB_PORT = 6640
OPENFLOW_PORT = 6653
BRIDGE = "br0"


# --------------------------------------------------------------------------
# Modèle du réseau
# --------------------------------------------------------------------------

@dataclass
class Node:
    name: str
    role: str                               # "switch" ou "host"
    mgmt_ip: str | None = None              # switchs uniquement
    ips: dict = field(default_factory=dict)  # interface -> IP (hôtes)

    def __repr__(self):
        extra = self.mgmt_ip if self.role == "switch" else self.ips
        return f"<{self.role} {self.name} {extra}>"


@dataclass
class Link:
    a: Node
    a_if: str
    b: Node
    b_if: str

    def __repr__(self):
        return f"{self.a.name}:{self.a_if} <-> {self.b.name}:{self.b_if}"


class Network:
    def __init__(self, name):
        self.name = name
        self.nodes: dict[str, Node] = {}
        self.links: list[Link] = []

    @classmethod
    def from_file(cls, path):
        with open(path) as f:
            data = yaml.safe_load(f)
        net = cls(data.get("name", "network"))
        topo = data["topology"]

        for name, cfg in topo["nodes"].items():
            cfg = cfg or {}
            mgmt = (cfg.get("env") or {}).get("MGMT_IP")
            if mgmt:
                node = Node(name, "switch", mgmt_ip=mgmt.split("/")[0])
            else:
                node = Node(name, "host")
                # récupère "ip addr add X/YY dev ethN" dans les commandes exec
                for cmd in cfg.get("exec", []):
                    words = cmd.split()
                    if words[:3] == ["ip", "addr", "add"] and "dev" in words:
                        ip = words[3].split("/")[0]
                        node.ips[words[words.index("dev") + 1]] = ip
            net.nodes[name] = node

        for link in topo["links"]:
            (a, a_if), (b, b_if) = (ep.split(":") for ep in link["endpoints"])
            net.links.append(Link(net.nodes[a], a_if, net.nodes[b], b_if))
        return net

    @property
    def switches(self):
        return [n for n in self.nodes.values() if n.role == "switch"]

    def links_of(self, node_name):
        """Liens d'un noeud, vus depuis ce noeud : (mon_if, voisin, son_if)."""
        out = []
        for l in self.links:
            if l.a.name == node_name:
                out.append((l.a_if, l.b, l.b_if))
            elif l.b.name == node_name:
                out.append((l.b_if, l.a, l.a_if))
        return out

    def resolve_ip(self, value):
        """Accepte une IP ou un nom d'hôte du fichier (ex. 'PCB')."""
        node = self.nodes.get(value)
        if node and node.ips:
            return next(iter(node.ips.values()))
        return value


# --------------------------------------------------------------------------
# Client OpenFlow 1.3 (python-openflow)
# --------------------------------------------------------------------------

class OpenFlowSwitch:
    """Connexion OpenFlow vers le port passif (ptcp:6653) d'un switch."""

    def __init__(self, node: Node, port=OPENFLOW_PORT):
        self.node = node
        try:
            self.sock = socket.create_connection((node.mgmt_ip, port), timeout=5)
        except OSError as e:
            raise ConnectionError(
                f"{node.name} ({node.mgmt_ip}:{port}) injoignable : {e}. "
                f"As-tu lancé 'init' ?") from None
        self.xid = 0
        self._send(Hello())
        self._recv()            # HELLO du switch
        self._ports = None

    def close(self):
        self.sock.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # --- bas niveau ------------------------------------------------------
    def _send(self, msg):
        self.xid += 1
        msg.header.xid = self.xid
        self.sock.sendall(msg.pack())
        return self.xid

    def _recv_exact(self, n):
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("connexion fermée par le switch")
            buf += chunk
        return buf

    def _recv(self):
        raw = self._recv_exact(8)
        length = int.from_bytes(raw[2:4], "big")
        raw += self._recv_exact(length - 8)
        msg = unpack_message(raw)
        if msg.header.message_type == Type.OFPT_ERROR:
            raise RuntimeError(f"{self.node.name}: erreur OpenFlow {msg.error_type} "
                               f"code {msg.code}")
        return msg

    def _wait(self, msg_type, xid):
        while True:
            msg = self._recv()
            if msg.header.message_type == msg_type and msg.header.xid == xid:
                return msg

    def barrier(self):
        """Attend que le switch ait traité tous les messages envoyés."""
        xid = self._send(BarrierRequest())
        self._wait(Type.OFPT_BARRIER_REPLY, xid)

    # --- ports -----------------------------------------------------------
    def ports(self):
        """{nom d'interface: numéro de port OpenFlow}"""
        if self._ports is None:
            xid = self._send(MultipartRequest(
                multipart_type=MultipartType.OFPMP_PORT_DESC))
            reply = self._wait(Type.OFPT_MULTIPART_REPLY, xid)
            self._ports = {p.name.value: int(p.port_no) for p in reply.body}
        return self._ports

    def port_no(self, ifname):
        try:
            return self.ports()[ifname]
        except KeyError:
            raise ValueError(f"{self.node.name}: pas de port {ifname} "
                             f"(ports : {sorted(self.ports())})") from None

    # --- flows -----------------------------------------------------------
    def build_match(self, in_port=None, proto=None, ip_src=None, ip_dst=None):
        fields = []

        def add(f, value):
            fields.append(OxmTLV(oxm_field=f, oxm_value=value))

        if in_port:
            add(OxmOfbMatchField.OFPXMT_OFB_IN_PORT,
                UBInt32(self.port_no(in_port)).pack())
        if proto or ip_src or ip_dst:
            add(OxmOfbMatchField.OFPXMT_OFB_ETH_TYPE, UBInt16(0x0800).pack())
        if proto:
            num = {"icmp": 1, "tcp": 6, "udp": 17}[proto]
            add(OxmOfbMatchField.OFPXMT_OFB_IP_PROTO, UBInt8(num).pack())
        if ip_src:
            add(OxmOfbMatchField.OFPXMT_OFB_IPV4_SRC, socket.inet_aton(ip_src))
        if ip_dst:
            add(OxmOfbMatchField.OFPXMT_OFB_IPV4_DST, socket.inet_aton(ip_dst))
        return Match(oxm_match_fields=fields)

    def build_actions(self, action):
        """'drop', 'normal' ou 'output:ethX'."""
        if action == "drop":
            return []                                  # pas d'action = drop
        if action == "normal":
            port = PortNo.OFPP_NORMAL
        elif action.startswith("output:"):
            port = self.port_no(action.split(":", 1)[1])
        else:
            raise ValueError(f"action inconnue : {action}")
        return [InstructionApplyAction(actions=[ActionOutput(port=port)])]

    def add_flow(self, priority=100, action="drop", **match):
        self._send(FlowMod(command=FlowModCommand.OFPFC_ADD,
                           priority=priority,
                           flags=0,            # pas de notification de suppression
                           match=self.build_match(**match),
                           instructions=self.build_actions(action)))
        self.barrier()

    def del_flows(self, **match):
        """Supprime les flows qui matchent (non strict, comme ovs-ofctl del-flows)."""
        self._send(FlowMod(command=FlowModCommand.OFPFC_DELETE,
                           table_id=0xff,                  # toutes les tables
                           out_port=PortNo.OFPP_ANY,
                           out_group=0xffffffff,           # OFPG_ANY
                           match=self.build_match(**match)))
        self.barrier()


def enable_openflow(node: Node):
    """Ouvre le port OpenFlow passif sur l'IP de gestion du switch, via OVSDB.

    Un contrôleur 'ptcp:' est un contrôleur de service : la règle NORMAL par
    défaut reste en place, le trafic continue de passer.
    """
    subprocess.run(["ovs-vsctl", f"--db=tcp:{node.mgmt_ip}:{OVSDB_PORT}",
                    "set-controller", BRIDGE,
                    f"ptcp:{OPENFLOW_PORT}:{node.mgmt_ip}"], check=True)


# --------------------------------------------------------------------------
# Ligne de commande
# --------------------------------------------------------------------------

def main():
    p = argparse.ArgumentParser(description="SDWAN-BabyFlow")
    p.add_argument("intent", help="fichier d'intention (YAML)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("show", help="afficher le réseau lu dans le fichier")
    sub.add_parser("init", help="ouvrir OpenFlow (ptcp:6653) sur chaque switch")
    sp = sub.add_parser("ports", help="ports OpenFlow d'un switch")
    sp.add_argument("switch")

    for name in ("add-flow", "del-flow"):
        sp = sub.add_parser(name)
        sp.add_argument("switch")
        sp.add_argument("--in-port", help="interface d'entrée, ex. eth1")
        sp.add_argument("--proto", choices=["icmp", "tcp", "udp"])
        sp.add_argument("--ip-src", help="IP ou nom d'hôte (ex. PCA)")
        sp.add_argument("--ip-dst", help="IP ou nom d'hôte (ex. PCB)")
        if name == "add-flow":
            sp.add_argument("--priority", type=int, default=100)
            sp.add_argument("--action", default="drop",
                            help="drop | normal | output:ethX")
    args = p.parse_args()

    net = Network.from_file(args.intent)

    if args.cmd == "show":
        print(f"Réseau {net.name}")
        for node in net.nodes.values():
            print(f"  {node}")
            for my_if, peer, peer_if in net.links_of(node.name):
                print(f"      {my_if} -> {peer.name}:{peer_if}")
        return

    if args.cmd == "init":
        for sw in net.switches:
            enable_openflow(sw)
            print(f"{sw.name}: OpenFlow ouvert sur {sw.mgmt_ip}:{OPENFLOW_PORT}")
        return

    node = net.nodes.get(args.switch)
    if node is None or node.role != "switch":
        p.error(f"{args.switch} n'est pas un switch")

    try:
        run_switch_command(net, node, args)
    except (OSError, ValueError, RuntimeError) as e:
        p.exit(1, f"Erreur : {e}\n")


def run_switch_command(net, node, args):
    with OpenFlowSwitch(node) as sw:
        if args.cmd == "ports":
            for ifname, no in sorted(sw.ports().items(), key=lambda x: x[1]):
                print(f"  {no:>10}  {ifname}")
            return

        match = dict(in_port=args.in_port, proto=args.proto,
                     ip_src=args.ip_src and net.resolve_ip(args.ip_src),
                     ip_dst=args.ip_dst and net.resolve_ip(args.ip_dst))
        if args.cmd == "add-flow":
            sw.add_flow(priority=args.priority, action=args.action, **match)
            print(f"{node.name}: flow ajouté")
        else:
            sw.del_flows(**match)
            print(f"{node.name}: flows supprimés")


if __name__ == "__main__":
    main()