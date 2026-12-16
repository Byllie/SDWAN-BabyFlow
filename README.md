# SDWAN-BabyFlow — Lab OVS A/B/C avec containerlab

Lab de test : 3 switchs Open vSwitch (A, B, C) interconnectés en chaîne, 2 clients
data (PCA branché sur A, PCB branché sur C) et 1 PC d'administration (PCC) qui
configure les switchs à distance.

## Topologie

```
                          PCC (admin)
                       /     |      \
                  (mgmt)  (mgmt)  (mgmt)
                    |       |       |
                  +-+-----+-+-----+-+
        PCA --------+  A  +--+  B  +--+  C  +-------- PCB
                  +---------+  +----+  +----+
```

| Lien          | Endpoint A | Endpoint B | Plan    |
|---------------|------------|------------|---------|
| PCA — A       | PCA:eth1   | A:eth1     | data    |
| A — B         | A:eth3     | B:eth3     | data    |
| B — C         | B:eth2     | C:eth2     | data    |
| PCB — C       | PCB:eth1   | C:eth3     | data    |
| PCC — A       | PCC:eth1   | A:eth4     | gestion |
| PCC — B       | PCC:eth2   | B:eth4     | gestion |
| PCC — C       | PCC:eth3   | C:eth4     | gestion |


## Prérequis

- Docker
- containerlab (`dnf install containerlab` ou voir https://containerlab.dev/install/)

## Lancer le lab

### 1. Builder les images

```bash
./build.sh
```

Construit les deux images locales :
- `sdwan-ovs:latest` (Dockerfile.switch) — Debian + Open vSwitch + outils réseau
- `sdwan-client:latest` (Dockerfile.client) — Debian + outils réseau + outils OVS
  (PCC s'en sert pour `ovs-vsctl` distant)

### 2. Déployer le lab

```bash
containerlab deploy -t ovs3.clab.yml --reconfigure
```

`--reconfigure` détruit et recrée le lab à chaque lancement (IPs et bridges
reposés automatiquement, rien à faire à la main).

## Tester


Depuis PCA vers PCB — le trafic traverse les 3 switchs en L2 pur :

```bash
docker exec clab-ovs3-PCA ping -c 3 10.0.1.11
```

PCC pilote l'OVSDB de chaque switch en TCP (port 6640), via ses liens de
gestion uniquement :

```bash
# Voir l'état des 3 switchs
docker exec clab-ovs3-PCC ovs-vsctl --db=tcp:10.10.10.2:6640 show   # A
docker exec clab-ovs3-PCC ovs-vsctl --db=tcp:10.10.10.6:6640 show   # B
docker exec clab-ovs3-PCC ovs-vsctl --db=tcp:10.10.10.10:6640 show  # C

```


### Premier test OpenFlow

Les bridges parlent OpenFlow 1.3 — utiliser `-O OpenFlow13` avec `ovs-ofctl`.

Afficher les flows d'un switch :

```bash
docker exec clab-ovs3-C ovs-ofctl -O OpenFlow13 dump-flows br0
```

Exemple : bloquer puis débloquer le ping vers PCB (10.0.1.11) au niveau du switch C :

```bash
# Bloquer ICMP vers PCB
docker exec clab-ovs3-C ovs-ofctl -O OpenFlow13 add-flow br0 \
  "priority=100,icmp,ipv4,nw_dst=10.0.1.11,actions=drop"

# Vérifier : ce ping doit échouer
docker exec clab-ovs3-PCA ping -c 3 10.0.1.11

# Supprimer la règle : ce ping doit repasser
docker exec clab-ovs3-C ovs-ofctl -O OpenFlow13 del-flows br0 \
  "icmp,ipv4,nw_dst=10.0.1.11"
docker exec clab-ovs3-PCA ping -c 3 10.0.1.11
```

## Arrêter et supprimer le lab

```bash
# Détruire le lab (stoppe et supprime tous les conteneurs du lab)
containerlab destroy -t ovs3.clab.yml
```

Pour relancer ensuite :

```bash
containerlab deploy -t ovs3.clab.yml --reconfigure
```
