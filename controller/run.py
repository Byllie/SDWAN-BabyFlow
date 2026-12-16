#!/usr/bin/env python3
"""Lanceur os-ken (os-ken 5.x ne fournit plus de commande osken-manager).

Usage :
    python3 run.py sdwan_controller.py [--ofp-tcp-listen-port 6633] [--verbose]
"""
import logging
import sys

from os_ken import cfg
from os_ken.base.app_manager import AppManager
from os_ken.controller import controller
from os_ken.controller.handler import DEAD_DISPATCHER


def patch_disconnect_detection():
    """Contournement d'un bug d'os-ken 5.0 (passage d'eventlet aux threads).

    Quand un switch se déconnecte, Datapath.serve() attend la fin des threads
    d'envoi et d'echo, qui ne s'arrêtent que si l'état vaut DEAD... état qui
    n'est posé qu'après serve(). Résultat : la déconnexion n'est jamais
    signalée aux applications et deux threads restent bloqués par connexion.

    Correctif : dès que la boucle de réception se termine, on passe l'état à
    DEAD (ce qui émet EventOFPStateChange) et on réveille la boucle d'envoi.
    """
    original = controller.Datapath._recv_loop

    def recv_loop(self):
        try:
            original(self)
        finally:
            self.set_state(DEAD_DISPATCHER)
            # Débloque _send_loop (en attente sur la file) avec un message
            # vide ; le sémaphore est pris comme le ferait Datapath.send().
            if self.send_q and self._send_q_sem.acquire(blocking=False):
                self.send_q.put((b"", True))

    controller.Datapath._recv_loop = recv_loop


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    app, options = sys.argv[1], sys.argv[2:]
    verbose = "--verbose" in options
    options = [o for o in options if o != "--verbose"]

    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO,
                        format="%(asctime)s %(name)s %(message)s",
                        datefmt="%H:%M:%S")
    patch_disconnect_detection()
    cfg.CONF(options, project="os_ken")
    AppManager.run_apps([app])


if __name__ == "__main__":
    main()