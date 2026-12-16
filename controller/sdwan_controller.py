"""Contrôleur SD-WAN (os-ken, OpenFlow 1.3).

Rôle :
- seul interlocuteur OpenFlow des switchs (A, B, C) ;
- commutation L2 apprenante par défaut ;
- politiques (règles prioritaires) enregistrées dans policies.yml et
  réinstallées automatiquement à chaque (re)connexion d'un switch ;
- API HTTP/JSON pour le CLI (cli.py).

Priorités dans la table 0 :
    >= 100  politiques            cookie 0x5D000000000000<id>
         1  règles L2 apprises     cookie 0xC0
         0  table-miss -> contrôleur

Variables d'environnement :
    TOPOLOGY   fichier containerlab   (défaut /sdwan/ovs3.clab.yml)
    POLICIES   fichier des politiques (défaut /sdwan/policies.yml)
    API_PORT   port de l'API HTTP     (défaut 8080)

API :
    GET    /switches                  état des switchs
    GET    /switches/<nom>/ports      {interface: n° OpenFlow}
    GET    /policies                  liste des politiques
    POST   /policies                  ajoute une politique (JSON)
    DELETE /policies/<id>             supprime une politique
"""
import json
import os
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import yaml
from os_ken.base import app_manager
from os_ken.controller import ofp_event
from os_ken.controller.handler import (CONFIG_DISPATCHER, DEAD_DISPATCHER,
                                       MAIN_DISPATCHER, set_ev_cls)
from os_ken.lib.packet import ether_types, ethernet, packet
from os_ken.ofproto import ofproto_v1_3

# topology.py est dans le dossier parent (racine du projet)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from topology import Network  # noqa: E402

COOKIE_L2 = 0xC0
COOKIE_POLICY = 0x5D << 56
COOKIE_MASK_ALL = 0xFFFFFFFFFFFFFFFF
L2_PRIORITY = 1
L2_IDLE_TIMEOUT = 30
MIN_POLICY_PRIORITY = 2
PROTOS = {"icmp": 1, "tcp": 6, "udp": 17}
MATCH_KEYS = ("in_port", "proto", "ip_src", "ip_dst")


class PolicyError(ValueError):
    pass


class SdwanController(app_manager.OSKenApp):
    OFP_VERSIONS = [ofproto_v1_3.OFP_VERSION]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.net = Network.from_file(
            os.environ.get("TOPOLOGY", "/sdwan/ovs3.clab.yml"))
        self.policies_file = os.environ.get("POLICIES", "/sdwan/policies.yml")
        self.lock = threading.RLock()

        self.datapaths = {}     # nom -> datapath connecté
        self.ports = {}         # nom -> {interface: n° de port}
        self.mac_to_port = {}   # nom -> {mac: n° de port}
        self.policies = self._load_policies()

        port = int(os.environ.get("API_PORT", 8080))
        self.api = ThreadingHTTPServer(("0.0.0.0", port), make_handler(self))
        threading.Thread(target=self.api.serve_forever, daemon=True).start()
        self.logger.info("API HTTP sur le port %d, %d politique(s) chargée(s)",
                         port, len(self.policies))

    # ------------------------------------------------------------------
    # Persistance des politiques
    # ------------------------------------------------------------------
    def _load_policies(self):
        try:
            with open(self.policies_file) as f:
                items = yaml.safe_load(f) or []
        except FileNotFoundError:
            return {}
        return {p["id"]: p for p in items}

    def _save_policies(self):
        tmp = self.policies_file + ".tmp"
        with open(tmp, "w") as f:
            yaml.safe_dump(sorted(self.policies.values(), key=lambda p: p["id"]),
                           f, sort_keys=False, allow_unicode=True)
        os.replace(tmp, self.policies_file)

    # ------------------------------------------------------------------
    # Outils OpenFlow
    # ------------------------------------------------------------------
    def sw_name(self, dp):
        node = self.net.switch_by_mgmt_ip(dp.address[0]) if dp.address else None
        return node.name if node else f"{dp.id:016x}"

    def _flow_mod(self, dp, **kw):
        parser, ofp = dp.ofproto_parser, dp.ofproto
        kw.setdefault("table_id", 0)
        kw.setdefault("out_port", ofp.OFPP_ANY)
        kw.setdefault("out_group", ofp.OFPG_ANY)
        dp.send_msg(parser.OFPFlowMod(datapath=dp, **kw))

    def _apply(self, dp, actions):
        parser, ofp = dp.ofproto_parser, dp.ofproto
        if not actions:
            return []                                   # drop
        return [parser.OFPInstructionActions(ofp.OFPIT_APPLY_ACTIONS, actions)]

    # ------------------------------------------------------------------
    # Politiques -> règles OpenFlow
    # ------------------------------------------------------------------
    def _port_no(self, name, ifname):
        ports = self.ports.get(name, {})
        if ifname not in ports:
            raise PolicyError(f"{name}: pas de port {ifname} "
                              f"(ports : {sorted(ports)})")
        return ports[ifname]

    def _build(self, dp, name, policy):
        """Politique -> (OFPMatch, instructions)."""
        parser, ofp = dp.ofproto_parser, dp.ofproto
        m = policy.get("match", {})
        fields = {}
        if m.get("in_port"):
            fields["in_port"] = self._port_no(name, m["in_port"])
        if m.get("proto") or m.get("ip_src") or m.get("ip_dst"):
            fields["eth_type"] = ether_types.ETH_TYPE_IP
        if m.get("proto"):
            fields["ip_proto"] = PROTOS[m["proto"]]
        if m.get("ip_src"):
            fields["ipv4_src"] = self.net.resolve_ip(m["ip_src"])
        if m.get("ip_dst"):
            fields["ipv4_dst"] = self.net.resolve_ip(m["ip_dst"])

        action = policy["action"]
        if action == "drop":
            actions = []
        elif action == "normal":
            actions = [parser.OFPActionOutput(ofp.OFPP_NORMAL)]
        else:                                           # output:ethX
            actions = [parser.OFPActionOutput(
                self._port_no(name, action.split(":", 1)[1]))]
        return parser.OFPMatch(**fields), self._apply(dp, actions)

    def _install_policy(self, policy):
        dp = self.datapaths.get(policy["switch"])
        if dp is None:
            return False                # sera installée à la connexion
        match, inst = self._build(dp, policy["switch"], policy)
        self._flow_mod(dp, cookie=COOKIE_POLICY | policy["id"],
                       priority=policy["priority"], match=match,
                       instructions=inst)
        return True

    def _remove_policy_flows(self, policy):
        dp = self.datapaths.get(policy["switch"])
        if dp is None:
            return
        self._flow_mod(dp, command=dp.ofproto.OFPFC_DELETE,
                       table_id=dp.ofproto.OFPTT_ALL,
                       cookie=COOKIE_POLICY | policy["id"],
                       cookie_mask=COOKIE_MASK_ALL,
                       match=dp.ofproto_parser.OFPMatch())

    def validate(self, data):
        """Vérifie et normalise une politique reçue par l'API."""
        switch = data.get("switch")
        node = self.net.nodes.get(switch)
        if node is None or node.role != "switch":
            raise PolicyError(f"switch inconnu : {switch}")
        match = {k: v for k, v in (data.get("match") or {}).items() if v}
        unknown = set(match) - set(MATCH_KEYS)
        if unknown:
            raise PolicyError(f"champs de match inconnus : {sorted(unknown)}")
        if match.get("proto") and match["proto"] not in PROTOS:
            raise PolicyError(f"protocole inconnu : {match['proto']}")
        for key in ("ip_src", "ip_dst"):
            if key in match:
                try:
                    socket.inet_aton(self.net.resolve_ip(match[key]))
                except OSError:
                    raise PolicyError(f"{key} : ni IP ni hôte connu : "
                                      f"{match[key]}") from None
        action = data.get("action", "drop")
        if action not in ("drop", "normal") and not action.startswith("output:"):
            raise PolicyError(f"action inconnue : {action}")
        priority = int(data.get("priority", 100))
        if priority < MIN_POLICY_PRIORITY:
            raise PolicyError(f"priorité minimale : {MIN_POLICY_PRIORITY} "
                              f"(1 est réservé à l'apprentissage L2)")
        policy = {"switch": switch, "priority": priority,
                  "match": match, "action": action}
        # si le switch est connecté, on vérifie aussi les noms de ports
        if switch in self.datapaths:
            self._build(self.datapaths[switch], switch, policy)
        return policy

    # --- appelées par l'API (thread HTTP) -------------------------------
    def add_policy(self, data):
        with self.lock:
            policy = self.validate(data)
            policy = {"id": max(self.policies, default=0) + 1, **policy}
            self.policies[policy["id"]] = policy
            self._save_policies()
            installed = self._install_policy(policy)
        self.logger.info("politique %d ajoutée sur %s%s", policy["id"],
                         policy["switch"], "" if installed else " (en attente)")
        return {**policy, "installed": installed}

    def delete_policy(self, pid):
        with self.lock:
            policy = self.policies.pop(pid, None)
            if policy is None:
                raise KeyError(pid)
            self._save_policies()
            self._remove_policy_flows(policy)
        self.logger.info("politique %d supprimée de %s", pid, policy["switch"])
        return policy

    def switches_state(self):
        with self.lock:
            return [{"name": s.name, "mgmt_ip": s.mgmt_ip,
                     "connected": s.name in self.datapaths,
                     "dpid": (f"{self.datapaths[s.name].id:016x}"
                              if s.name in self.datapaths else None),
                     "policies": sum(p["switch"] == s.name
                                     for p in self.policies.values())}
                    for s in self.net.switches]

    # ------------------------------------------------------------------
    # Événements OpenFlow
    # ------------------------------------------------------------------
    @set_ev_cls(ofp_event.EventOFPSwitchFeatures, CONFIG_DISPATCHER)
    def on_switch_connect(self, ev):
        dp = ev.msg.datapath
        parser, ofp = dp.ofproto_parser, dp.ofproto
        name = self.sw_name(dp)
        self.logger.info("[%s] connecté (dpid=%016x)", name, dp.id)

        # Le contrôleur est la seule source de vérité : on repart d'une
        # table vide, puis table-miss ; les politiques sont posées dès que
        # la liste des ports est connue (on_port_desc).
        self._flow_mod(dp, command=ofp.OFPFC_DELETE, table_id=ofp.OFPTT_ALL,
                       match=parser.OFPMatch())
        self._flow_mod(dp, priority=0, match=parser.OFPMatch(),
                       instructions=self._apply(dp, [parser.OFPActionOutput(
                           ofp.OFPP_CONTROLLER, ofp.OFPCML_NO_BUFFER)]))
        dp.send_msg(parser.OFPPortDescStatsRequest(dp, 0))

    @set_ev_cls(ofp_event.EventOFPPortDescStatsReply, MAIN_DISPATCHER)
    def on_port_desc(self, ev):
        dp = ev.msg.datapath
        name = self.sw_name(dp)
        with self.lock:
            self.ports[name] = {p.name.decode(): p.port_no for p in ev.msg.body
                                if p.port_no <= dp.ofproto.OFPP_MAX}
            self.mac_to_port[name] = {}
            self.datapaths[name] = dp
            count = 0
            for policy in self.policies.values():
                if policy["switch"] == name:
                    try:
                        self._install_policy(policy)
                        count += 1
                    except PolicyError as e:
                        self.logger.error("[%s] politique %d ignorée : %s",
                                          name, policy["id"], e)
        self.logger.info("[%s] ports %s, %d politique(s) installée(s)",
                         name, self.ports[name], count)

    @set_ev_cls(ofp_event.EventOFPStateChange, [MAIN_DISPATCHER, DEAD_DISPATCHER])
    def on_disconnect(self, ev):
        if ev.state != DEAD_DISPATCHER:
            return
        dp = ev.datapath
        with self.lock:
            for name, known in list(self.datapaths.items()):
                if known is dp:
                    del self.datapaths[name]
                    self.logger.warning("[%s] déconnecté", name)

    @set_ev_cls(ofp_event.EventOFPPortStatus, MAIN_DISPATCHER)
    def on_port_status(self, ev):
        msg = ev.msg
        dp, ofp, port = msg.datapath, msg.datapath.ofproto, msg.desc
        name, ifname = self.sw_name(dp), port.name.decode()
        with self.lock:
            ports = self.ports.setdefault(name, {})
            if msg.reason == ofp.OFPPR_DELETE:
                ports.pop(ifname, None)
                state = "SUPPRIMÉ"
            else:
                ports[ifname] = port.port_no
                state = "DOWN" if port.state & ofp.OFPPS_LINK_DOWN else "UP"
            # les MAC apprises sur ce port ne sont plus fiables
            macs = self.mac_to_port.get(name, {})
            for mac in [m for m, p in macs.items() if p == port.port_no]:
                del macs[mac]
        self.logger.info("[%s] port %s (%s) %s", name, ifname, port.port_no, state)

    @set_ev_cls(ofp_event.EventOFPErrorMsg, MAIN_DISPATCHER)
    def on_error(self, ev):
        msg = ev.msg
        self.logger.error("[%s] erreur OpenFlow type=%s code=%s",
                          self.sw_name(msg.datapath), msg.type, msg.code)

    @set_ev_cls(ofp_event.EventOFPPacketIn, MAIN_DISPATCHER)
    def on_packet_in(self, ev):
        msg = ev.msg
        dp = msg.datapath
        parser, ofp = dp.ofproto_parser, dp.ofproto
        in_port = msg.match["in_port"]
        eth = packet.Packet(msg.data).get_protocol(ethernet.ethernet)
        if eth is None or eth.ethertype == ether_types.ETH_TYPE_LLDP:
            return

        name = self.sw_name(dp)
        with self.lock:
            table = self.mac_to_port.setdefault(name, {})
            table[eth.src] = in_port
            out_port = table.get(eth.dst, ofp.OFPP_FLOOD)

        actions = [parser.OFPActionOutput(out_port)]
        if out_port != ofp.OFPP_FLOOD:
            self.logger.info("[%s] appris %s -> %s : port %s -> %s",
                             name, eth.src, eth.dst, in_port, out_port)
            self._flow_mod(dp, cookie=COOKIE_L2, priority=L2_PRIORITY,
                           idle_timeout=L2_IDLE_TIMEOUT,
                           match=parser.OFPMatch(in_port=in_port,
                                                 eth_src=eth.src,
                                                 eth_dst=eth.dst),
                           instructions=self._apply(dp, actions))

        data = msg.data if msg.buffer_id == ofp.OFP_NO_BUFFER else None
        dp.send_msg(parser.OFPPacketOut(datapath=dp, buffer_id=msg.buffer_id,
                                        in_port=in_port, actions=actions,
                                        data=data))


# ----------------------------------------------------------------------
# API HTTP
# ----------------------------------------------------------------------
def make_handler(app):
    class Handler(BaseHTTPRequestHandler):
        def _reply(self, code, body=None):
            data = json.dumps(body, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _parts(self):
            return [p for p in self.path.split("?")[0].split("/") if p]

        def do_GET(self):
            parts = self._parts()
            if parts == ["switches"]:
                return self._reply(200, app.switches_state())
            if len(parts) == 3 and parts[0] == "switches" and parts[2] == "ports":
                with app.lock:
                    if parts[1] not in app.datapaths:
                        return self._reply(404, {"error": f"{parts[1]} inconnu ou non connecté"})
                    return self._reply(200, app.ports[parts[1]])
            if parts == ["policies"]:
                with app.lock:
                    return self._reply(200, sorted(app.policies.values(),
                                                   key=lambda p: p["id"]))
            self._reply(404, {"error": "route inconnue"})

        def do_POST(self):
            if self._parts() != ["policies"]:
                return self._reply(404, {"error": "route inconnue"})
            try:
                length = int(self.headers.get("Content-Length", 0))
                data = json.loads(self.rfile.read(length) or b"{}")
                self._reply(201, app.add_policy(data))
            except (PolicyError, ValueError, TypeError) as e:
                self._reply(400, {"error": str(e)})

        def do_DELETE(self):
            parts = self._parts()
            if len(parts) != 2 or parts[0] != "policies" or not parts[1].isdigit():
                return self._reply(404, {"error": "route inconnue"})
            try:
                self._reply(200, app.delete_policy(int(parts[1])))
            except KeyError:
                self._reply(404, {"error": f"politique {parts[1]} inconnue"})

        def log_message(self, fmt, *args):     # journal HTTP discret
            app.logger.debug("API %s", fmt % args)

    return Handler