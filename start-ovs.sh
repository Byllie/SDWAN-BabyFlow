#!/bin/bash
set -euo pipefail

MGMT_PORT="${MGMT_PORT:-}"
MGMT_IP="${MGMT_IP:-}"
NODE_IP="${NODE_IP:-}"
DATA_PORTS="${DATA_PORTS:-}"

# Charge le module kernel côté hôte (conteneur privilégié) si absent
modprobe openvswitch 2>/dev/null || true

# Attendre que containerlab ait créé tous les câbles du nœud
if [ -n "${CLAB_INTFS:-}" ]; then
    for i in $(seq 1 60); do
        n=$(ls /sys/class/net | grep -cE '^eth[1-9][0-9]*$' || true)
        [ "$n" -ge "$CLAB_INTFS" ] && break
        sleep 1
    done
fi

# Lance ovsdb-server et ovs-vswitchd (script officiel OVS, prêt à son retour)
/usr/share/openvswitch/scripts/ovs-ctl --system-id=random start

# Containerlab câble les liens APRÈS le démarrage du conteneur :
# on attend l'apparition des interfaces attendues (DATA_PORTS + MGMT_PORT),
# piloté par les événements netlink (ip monitor), sans polling.
WAIT_FOR=""
for p in $DATA_PORTS $MGMT_PORT; do
    [ -n "$p" ] && WAIT_FOR="$WAIT_FOR $p"
done
if [ -n "$WAIT_FOR" ]; then
    MISSING="$WAIT_FOR"
    while [ -n "$MISSING" ]; do
        MISSING=""
        for p in $WAIT_FOR; do
            ip link show "$p" >/dev/null 2>&1 || MISSING="$MISSING $p"
        done
        if [ -n "$MISSING" ]; then
            # bloque jusqu'au prochain événement réseau (10s max)
            read -r _ < <(timeout 10 ip monitor link) || {
                echo "AVERTISSEMENT : interfaces absentes :$MISSING" >&2
                break
            }
        fi
    done
fi

if [ -n "$DATA_PORTS" ]; then
    DATA_IFACES="$DATA_PORTS"
else
    # sans DATA_PORTS : toutes les ethN sauf eth0 et le port de gestion
    DATA_IFACES=$(ls /sys/class/net \
        | grep -E '^eth[0-9]+$' \
        | grep -vx 'eth0' \
        | grep -vx "$MGMT_PORT" \
        || true)
fi

# Bridges et ports en une seule transaction ovs-vsctl
ARGS=(--may-exist add-br br0
      -- set bridge br0 protocols=OpenFlow13)
for ifc in $DATA_IFACES; do
    ARGS+=(-- --may-exist add-port br0 "$ifc")
done
if [ -n "${STP:-}" ]; then
    ARGS+=(-- set bridge br0 rstp_enable=true)
fi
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

# Branche les interfaces créées par containerlab après le démarrage
(
  while true; do
    for ifc in $(ls /sys/class/net | grep -E '^eth[0-9]+$' | grep -vx 'eth0' | grep -vx "$MGMT_PORT" || true); do
      ovs-vsctl --may-exist add-port br0 "$ifc" 2>/dev/null || true
      ip link set "$ifc" up 2>/dev/null || true
    done
    sleep 2
  done
) &

exec sleep infinity
