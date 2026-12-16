"""Modèle du réseau lu depuis le fichier containerlab (ovs3.clab.yml).

Aucune dépendance à OpenFlow : ce module est partagé par le CLI et par
le contrôleur os-ken.

Un noeud avec MGMT_IP dans `env` est un switch OVS ; les autres sont des
hôtes, dont les IP sont lues dans les commandes `ip addr add ... dev ...`.
"""
from dataclasses import dataclass, field

import yaml


@dataclass
class Node:
    name: str
    role: str                                # "switch" ou "host"
    mgmt_ip: str | None = None               # switchs uniquement
    mgmt_port: str | None = None             # interface de gestion (ex. eth4)
    ips: dict = field(default_factory=dict)  # interface -> IP (hôtes)

    @property
    def ip(self):
        """Première IP d'un hôte (None pour un switch)."""
        return next(iter(self.ips.values()), None)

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
            env = cfg.get("env") or {}
            if "MGMT_IP" in env:
                node = Node(name, "switch",
                            mgmt_ip=env["MGMT_IP"].split("/")[0],
                            mgmt_port=env.get("MGMT_PORT"))
            else:
                node = Node(name, "host")
                for cmd in cfg.get("exec", []):
                    words = cmd.split()
                    if words[:3] == ["ip", "addr", "add"] and "dev" in words:
                        node.ips[words[words.index("dev") + 1]] = \
                            words[3].split("/")[0]
            net.nodes[name] = node

        for link in topo["links"]:
            (a, a_if), (b, b_if) = (ep.split(":") for ep in link["endpoints"])
            net.links.append(Link(net.nodes[a], a_if, net.nodes[b], b_if))
        return net

    # --- requêtes ---------------------------------------------------------
    @property
    def switches(self):
        return [n for n in self.nodes.values() if n.role == "switch"]

    def switch_by_mgmt_ip(self, ip):
        return next((s for s in self.switches if s.mgmt_ip == ip), None)

    def links_of(self, node_name):
        """Liens d'un noeud, vus depuis ce noeud : (mon_if, voisin, son_if)."""
        out = []
        for l in self.links:
            if l.a.name == node_name:
                out.append((l.a_if, l.b, l.b_if))
            elif l.b.name == node_name:
                out.append((l.b_if, l.a, l.a_if))
        return out

    def controller_ip_for(self, switch):
        """IP de la machine d'admin vue par ce switch (bout de son lien de gestion)."""
        for my_if, peer, peer_if in self.links_of(switch.name):
            if my_if == switch.mgmt_port and peer_if in peer.ips:
                return peer.ips[peer_if]
        raise ValueError(f"{switch.name}: aucun lien de gestion trouvé "
                         f"(MGMT_PORT={switch.mgmt_port})")

    def resolve_ip(self, value):
        """Accepte une IP ou un nom d'hôte du fichier (ex. 'PCB')."""
        node = self.nodes.get(value)
        if node and node.role == "host" and node.ip:
            return node.ip
        return value