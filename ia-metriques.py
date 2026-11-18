#!/usr/bin/env python3
"""Exportateur Prometheus d'IA-Station (http://127.0.0.1:9835/metrics), lu par les statistiques Grafana.

  ia-metriques            lance le serveur (service ia-metriques)
  ia-metriques --une-fois affiche les metriques et quitte (diagnostic)

Fournit ce que ni vLLM ni node-exporter ne donnent :
  - les cartes graphiques, lues par nvidia-smi (fonctionne avec les GeForce, sans DCGM) ;
  - l'etat d'IA-Station : problemes signales par les alertes, point de retour, pare-feu,
    dernieres mesures de « ia bench ».
N'ecoute que sur la boucle locale ; Prometheus l'interroge toutes les 15 secondes.
"""
import http.server
import json
import os
import subprocess
import sys
import threading
import time

ECOUTE = os.environ.get("IA_METRIQUES_ECOUTE", "127.0.0.1")
PORT = int(os.environ.get("IA_METRIQUES_PORT", "9835"))
ETAT = os.environ.get("IA_ETAT_DIR", "/var/lib/ia")
BIN = os.environ.get("IA_BIN", "/usr/local/bin")
JOURNAL_API = os.environ.get("IA_API_JOURNAL", "/var/log/nginx/ia-api.log")

CHAMPS_GPU = [  # (champ nvidia-smi, metrique, aide, facteur)
    ("temperature.gpu", "ia_gpu_temperature_celsius", "Temperature de la carte", 1),
    ("power.draw", "ia_gpu_power_watts", "Consommation", 1),
    ("power.limit", "ia_gpu_power_limit_watts", "Limite de consommation", 1),
    ("utilization.gpu", "ia_gpu_utilization_ratio", "Taux d'utilisation des coeurs", 0.01),
    ("utilization.memory", "ia_gpu_memory_bandwidth_ratio", "Taux d'utilisation de la memoire", 0.01),
    ("memory.used", "ia_gpu_memory_used_bytes", "Memoire utilisee", 1024 * 1024),
    ("memory.total", "ia_gpu_memory_total_bytes", "Memoire totale", 1024 * 1024),
    ("clocks.sm", "ia_gpu_clock_sm_mhz", "Frequence des coeurs", 1),
    ("clocks.mem", "ia_gpu_clock_memory_mhz", "Frequence de la memoire", 1),
    ("fan.speed", "ia_gpu_fan_ratio", "Vitesse du ventilateur", 0.01),
    ("pcie.link.gen.current", "ia_gpu_pcie_generation", "Generation PCIe en cours", 1),
    ("pcie.link.width.current", "ia_gpu_pcie_width", "Largeur de la liaison PCIe", 1),
]

CACHE = {}
VERROU = threading.Lock()


def executer(cmd, timeout=15):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env={**os.environ, "LC_ALL": "C"})
        return r.returncode, r.stdout
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""


def en_cache(cle, duree, fonction):
    """Les commandes lentes (lvs, nft) ne sont pas relancees a chaque interrogation."""
    with VERROU:
        t, v = CACHE.get(cle, (0, None))
        if time.time() - t < duree:
            return v
    v = fonction()
    with VERROU:
        CACHE[cle] = (time.time(), v)
    return v


def echapper(v):
    return str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


class Sortie:
    def __init__(self):
        self.lignes, self.declarees = [], set()

    def ajouter(self, nom, aide, valeur, etiquettes=None, type_="gauge"):
        if valeur is None:
            return
        if nom not in self.declarees:
            self.lignes += [f"# HELP {nom} {aide}", f"# TYPE {nom} {type_}"]
            self.declarees.add(nom)
        e = ",".join(f'{k}="{echapper(v)}"' for k, v in (etiquettes or {}).items())
        self.lignes.append(f"{nom}{{{e}}} {valeur}" if e else f"{nom} {valeur}")

    def texte(self):
        return "\n".join(self.lignes) + "\n"


def nombre(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None   # « [N/A] », « [Not Supported] »


def gpus(s):
    champs = ",".join(["index", "name"] + [c[0] for c in CHAMPS_GPU])
    code, sortie = executer(["nvidia-smi", f"--query-gpu={champs}", "--format=csv,noheader,nounits"])
    s.ajouter("ia_gpu_nvidia_smi_ok", "nvidia-smi repond (1) ou non (0)", 0 if code else 1)
    if code:
        return
    nb = 0
    for ligne in sortie.strip().splitlines():
        v = [x.strip() for x in ligne.split(",")]
        if len(v) != len(CHAMPS_GPU) + 2:
            continue
        nb += 1
        et = {"gpu": v[0], "nom": v[1]}
        for (_, metrique, aide, facteur), brut in zip(CHAMPS_GPU, v[2:]):
            n = nombre(brut)
            s.ajouter(metrique, aide, None if n is None else round(n * facteur, 4), et)
    s.ajouter("ia_gpu_count", "Nombre de cartes visibles", nb)


def ia_station(s):
    # Alertes : problemes en cours
    try:
        with open(f"{ETAT}/alertes/etat.json", encoding="utf-8") as f:
            e = json.load(f)
        probs = e.get("problemes", {}).values()
        s.ajouter("ia_alertes_problemes", "Problemes en cours vus par les alertes", sum(1 for p in probs if p.get("envoye")))
        s.ajouter("ia_alertes_derniere_verification_timestamp_seconds", "Derniere verification des alertes", e.get("verifie"))
    except (OSError, ValueError):
        pass
    # Point de retour
    def instantane():
        code, sortie = executer([f"{BIN}/ia-instantane", "etat", "--json"], 20)
        try:
            return json.loads(sortie) if not code else None
        except ValueError:
            return None
    i = en_cache("instantane", 120, instantane)
    if i and i.get("possible"):
        s.ajouter("ia_point_de_retour_existe", "Un point de retour existe (1) ou non (0)", 1 if i.get("existe") else 0)
        if i.get("existe"):
            s.ajouter("ia_point_de_retour_remplissage_ratio", "Remplissage du point de retour", (i.get("remplissage") or 0) / 100)
    # Pare-feu
    def parefeu():
        code, _ = executer(["nft", "list", "table", "inet", "ia_station"], 10)
        return 0 if code else 1
    s.ajouter("ia_parefeu_actif", "Pare-feu actif (1) ou non (0)", en_cache("parefeu", 60, parefeu))
    # Dernieres mesures de « ia bench »
    try:
        with open(f"{ETAT}/mesures.tsv", encoding="utf-8") as f:
            lignes = [l.rstrip("\n").split("\t") for l in f if l.strip()]
        if lignes and len(lignes[-1]) >= 7:
            date, modele, repartition, speculatif, _, un_flux, paralleles = lignes[-1][:7]
            et = {"modele": modele, "repartition": repartition, "speculatif": speculatif, "date": date}
            s.ajouter("ia_bench_tokens_par_seconde", "Derniere mesure de « ia bench »", nombre(un_flux), {**et, "type": "un_flux"})
            s.ajouter("ia_bench_tokens_par_seconde", "Derniere mesure de « ia bench »", nombre(paralleles), {**et, "type": "paralleles"})
    except OSError:
        pass
    # Redemarrage en attente
    s.ajouter("ia_redemarrage_necessaire", "Redemarrage en attente (1) ou non (0)", 1 if os.path.exists("/var/run/reboot-required") else 0)


class CompteurApi:
    """Requetes de l'API distante par cle et par resultat, lues au fil du journal de nginx."""

    def __init__(self):
        self.inode, self.position, self.compteurs = None, 0, {}
        self.verrou = threading.Lock()

    def lire(self):
        with self.verrou:
            try:
                st = os.stat(JOURNAL_API)
            except OSError:
                return self.compteurs
            if st.st_ino != self.inode or st.st_size < self.position:
                # Journal remplace (rotation) : on repart du debut du nouveau fichier ; au tout premier
                # passage on part de la fin, l'historique n'etant pas dans ce compteur
                self.position = 0 if self.inode is not None else st.st_size
                self.inode = st.st_ino
            with open(JOURNAL_API, "rb") as f:
                f.seek(self.position)
                bloc = f.read(16 * 1024 * 1024)
                fin = bloc.rfind(b"\n") + 1
                self.position += fin
            for ligne in bloc[:fin].decode("utf-8", "replace").splitlines():
                champs = ligne.split()
                if len(champs) < 7 or not champs[2].startswith("cle="):
                    continue
                cle = champs[2][4:] or "(sans clé)"
                code = champs[-3]
                resultat = {"2": "ok", "5": "erreur"}.get(code[:1], "refus")
                if code == "429":
                    resultat = "limite"
                self.compteurs[(cle, resultat)] = self.compteurs.get((cle, resultat), 0) + 1
            return dict(self.compteurs)


API = CompteurApi()


def api_distante(s):
    for (cle, resultat), n in sorted(API.lire().items()):
        s.ajouter("ia_api_requetes_total", "Requetes de l'API distante par cle et par resultat", n,
                  {"cle": cle, "resultat": resultat}, type_="counter")


def onduleur(s):
    try:
        with open(os.environ.get("NUT_CONFPATH", "/etc/nut") + "/ups.conf", encoding="utf-8") as f:
            if "[onduleur]" not in f.read():
                return
    except OSError:
        return
    code, sortie = executer(["upsc", "onduleur@localhost"], 10)
    v = dict(l.split(": ", 1) for l in sortie.splitlines() if ": " in l)
    s.ajouter("ia_onduleur_joignable", "Onduleur joignable (1) ou non (0)", 0 if code or not v else 1)
    if code or not v:
        return
    statut = v.get("ups.status", "").split()
    s.ajouter("ia_onduleur_sur_batterie", "Machine alimentee par la batterie (1) ou le secteur (0)", 1 if "OB" in statut else 0)
    for cle, nom, aide, facteur in (("battery.charge", "ia_onduleur_charge_ratio", "Charge de la batterie", 0.01),
                                    ("battery.runtime", "ia_onduleur_autonomie_secondes", "Autonomie estimee", 1),
                                    ("ups.load", "ia_onduleur_charge_electrique_ratio", "Puissance demandee a l'onduleur", 0.01),
                                    ("input.voltage", "ia_onduleur_tension_volts", "Tension du secteur", 1)):
        n = nombre(v.get(cle))
        s.ajouter(nom, aide, None if n is None else round(n * facteur, 4))


def collecter():
    s = Sortie()
    debut = time.time()
    for f in (gpus, ia_station, api_distante, onduleur):
        try:
            f(s)
        except Exception as e:   # une source en panne ne doit pas priver Prometheus des autres
            print(f"{f.__name__} : {e}", file=sys.stderr)
    s.ajouter("ia_metriques_duree_secondes", "Duree de la collecte", round(time.time() - debut, 3))
    return s.texte()


class Gestionnaire(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path.split("?")[0] != "/metrics":
            self.send_error(404)
            return
        corps = collecter().encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
        self.send_header("Content-Length", str(len(corps)))
        self.end_headers()
        self.wfile.write(corps)


def main():
    if "--une-fois" in sys.argv:
        sys.stdout.write(collecter())
        return
    serveur = http.server.ThreadingHTTPServer((ECOUTE, PORT), Gestionnaire)
    print(f"Metriques IA-Station : http://{ECOUTE}:{PORT}/metrics", flush=True)
    serveur.serve_forever()


if __name__ == "__main__":
    main()
