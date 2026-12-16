#!/bin/bash
set -euo pipefail

MGMT_PORT="${MGMT_PORT:-}"
MGMT_IP="${MGMT_IP:-}"
NODE_IP="${NODE_IP:-}"

# Charge le module kernel côté hôte (conteneur privilégié) si absent
modprobe openvswitch 2>/dev/null || true

# Lance ovsdb-server et ovs-vswitchd (script officiel OVS, prêt à son retour)
/usr/share/openvswitch/scripts/ovs-ctl --system-id=random start

# Interfaces data : toutes les ethN sauf eth0 et le port de gestion
DATA_IFACES=$(ls /sys/class/net \
    | grep -E '^eth[0-9]+$' \
    | grep -vx 'eth0' \
    | grep -vx "$MGMT_PORT" \
    || true)

# Bridges et ports en une seule transaction ovs-vsctl
ARGS=(--may-exist add-br br0
      -- set bridge br0 protocols=OpenFlow13)
for ifc in $DATA_IFACES; do
    ARGS+=(-- --may-exist add-port br0 "$ifc")
done
if [ -n "$MGMT_IP" ]; then
    ARGS+=(-- --may-exist add-br br-mgmt
           -- set bridge br-mgmt protocols=OpenFlow13
           -- --may-exist add-port br-mgmt "$MGMT_PORT")
fi
ovs-vsctl "${ARGS[@]}"

for ifc in $DATA_IFACES; do
    ip link set "$ifc" up
done
ip link set br0 up


# Gestion : OVSDB en TCP uniquement sur l'IP de gestion
if [ -n "$MGMT_IP" ]; then
    ip link set "$MGMT_PORT" up
    ip link set br-mgmt up
    ip addr add "$MGMT_IP" dev br-mgmt
    ovs-vsctl set-manager "ptcp:6640:${MGMT_IP%/*}"
fi

ovs-vsctl show
echo "OVS prêt sur $(hostname)"

exec sleep infinity
