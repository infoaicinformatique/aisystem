#!/usr/bin/env python3
"""Bascule « comptage » : les cartes graphiques passent du modele de discussion au comptage de personnes
(ia-comptage), a la demande ou a heures fixes, puis le modele revient et doit repondre a une vraie question.

  ia-bascule etat [--json]
  ia-bascule prendre --jusqua HH:MM      donne les cartes au comptage maintenant, jusqu'a cette heure
  ia-bascule rendre                      remet le modele de discussion tout de suite
  ia-bascule configurer [--debut HH:MM] [--fin HH:MM] [--jours tous|lun,mar,...] [--modele DEPOT|aucun]
                        [--detecteur large|medium|dfine] [--tuiles 1|2|3] [--intervalle S] [--seuil 0.4]
  ia-bascule activer | desactiver        bascule automatique aux heures et jours configures
  ia-bascule veiller | retablir          (service ia-bascule) prend les cartes et les garde | rend tout

--modele : « aucun » (defaut) arrete le modele de discussion et vide les deux cartes ; un depot (modele qui tient
dans une carte, deja telecharge) garde une discussion plus legere sur la premiere carte. Le comptage prend
toujours la derniere carte, avec un detecteur plus grand et l'image decoupee (personnes eloignees).

Surete :
  - la camera est verifiee avant de toucher au modele ;
  - le verrou du moteur est tenu : nuit d'indexation, studio, reglages et mises a jour attendent ;
  - le modele est remis par ExecStopPost : fin normale, erreur ou arret brutal du service ;
  - la bascule ne laisse que des fichiers de /run : apres un redemarrage de la machine, le modele revient
    de lui-meme, et le comptage reprend sur le processeur s'il tournait avant (ia-bascule-reprise).
"""
import argparse
import datetime
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request

ETC = os.environ.get("IA_ETC", "/etc/ia")
STATION, VLLM_CONF = os.path.join(ETC, "station.conf"), os.path.join(ETC, "vllm.conf")
RUN = os.environ.get("IA_RUN_DIR", "/run/ia")
CARTES = os.path.join(RUN, "bascule-comptage.json")     # lu par ia-comptage : reglages propres aux cartes
CONF_BASCULE = os.path.join(RUN, "vllm-bascule.conf")
DEMANDE = os.path.join(RUN, "bascule-demande.json")     # heure de fin d'une bascule lancee a la main
ACTIF = os.environ.get("IA_BASCULE_ACTIF", "/run/ia-bascule.json")   # present : bascule en cours (lu par ia-alertes)
DROPIN = "/run/systemd/system/vllm.service.d/ia-bascule.conf"
ETAT_DIR = os.environ.get("IA_ETAT_DIR", "/var/lib/ia")
AVANT = os.path.join(ETAT_DIR, "bascule-avant.json")    # ce qui tournait avant ; garde au redemarrage
DERNIERE = os.path.join(ETAT_DIR, "bascule.json")
MINUTERIE = "/etc/systemd/system/ia-bascule.timer"
BIN = os.environ.get("IA_BIN", "/usr/local/bin")
VERROU_MOTEUR = os.environ.get("IA_VERROU_MOTEUR", "/run/lock/ia-moteur.lock")
MOTEUR = os.environ.get("IA_MOTEUR_URL", "http://127.0.0.1:8000")

ATTENTE_VERROU_S = 45 * 60
CHARGEMENT_S = int(os.environ.get("IA_DELAI_CHARGEMENT", 40 * 60))
LIBRE_MIO = 6 * 1024          # memoire libre exigee sur la carte du comptage
JOURS = {"lun": "Mon", "mar": "Tue", "mer": "Wed", "jeu": "Thu", "ven": "Fri", "sam": "Sat", "dim": "Sun"}
ARRET = {"demande": False}


class Erreur(Exception):
    pass


def dire(texte):
    print(f"{datetime.datetime.now():%F %T} {texte}", flush=True)


# ------------------------------------------------------------------------- fichiers et commandes
def lire_conf(chemin):
    valeurs = {}
    try:
        with open(chemin, encoding="utf-8") as f:
            for ligne in f:
                ligne = ligne.strip()
                if ligne and not ligne.startswith("#") and "=" in ligne:
                    k, v = ligne.split("=", 1)
                    valeurs[k.strip()] = v.strip().strip('"')
    except OSError:
        pass
    return valeurs


def fixer(chemin, valeurs):
    """Remplace ou ajoute des lignes CLE="valeur" (contenu reecrit sur place : droits du fichier gardes)."""
    try:
        with open(chemin, encoding="utf-8") as f:
            lignes = f.read().splitlines()
    except OSError:
        lignes = []
    restantes = dict(valeurs)
    for i, ligne in enumerate(lignes):
        k = ligne.split("=", 1)[0].strip()
        if "=" in ligne and not ligne.lstrip().startswith("#") and k in restantes:
            lignes[i] = f'{k}="{restantes.pop(k)}"'
    lignes += [f'{k}="{v}"' for k, v in restantes.items()]
    with open(chemin, "w", encoding="utf-8") as f:
        f.write("\n".join(lignes) + "\n")


def ecrire(chemin, texte):
    os.makedirs(os.path.dirname(chemin), exist_ok=True)
    with open(chemin + ".tmp", "w", encoding="utf-8") as f:
        f.write(texte)
    os.replace(chemin + ".tmp", chemin)


def ecrire_json(chemin, donnees):
    ecrire(chemin, json.dumps(donnees, ensure_ascii=False))


def lire_json(chemin):
    try:
        with open(chemin, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def effacer(*chemins):
    for c in chemins:
        if os.path.exists(c):
            os.remove(c)


def executer(*cmd, check=False, timeout=600):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if check and r.returncode:
        raise Erreur((r.stderr or r.stdout).strip()[-600:].removeprefix("Erreur : ") or f"{cmd[0]} : echec")
    return r.stdout


def outil(nom, *args, **k):
    return executer(os.path.join(BIN, nom), *args, **k)


def webhook(evenement, titre, texte="", gravite="info"):
    if os.access(os.path.join(BIN, "ia-webhooks"), os.X_OK):
        try:
            outil("ia-webhooks", "emettre", evenement, titre, texte, "--gravite", gravite, timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            pass


def service_actif(nom):
    # « activating » : service en cours de relance automatique
    return executer("systemctl", "is-active", nom).strip() in ("active", "activating")


def conteneur_actif(nom):
    return executer("docker", "inspect", "-f", "{{.State.Running}}", nom).strip() == "true"


# ------------------------------------------------------------------------- reglages et horaires
def heure(texte):
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", texte or "")
    if not m or int(m[1]) > 23 or int(m[2]) > 59:
        raise Erreur(f"Heure invalide : {texte} (attendu HH:MM)")
    return int(m[1]), int(m[2])


def reglages():
    s = lire_conf(STATION)
    return {"actif": s.get("IA_BASCULE") == "oui", "debut": s.get("IA_BASCULE_DEBUT") or "19:00",
         "fin": s.get("IA_BASCULE_FIN") or "23:30", "jours": s.get("IA_BASCULE_JOURS") or "tous",
         "modele": s.get("IA_BASCULE_MODELE") or "aucun", "detecteur": s.get("IA_BASCULE_DETECTEUR") or "large",
         "tuiles": s.get("IA_BASCULE_TUILES") or "3", "intervalle": s.get("IA_BASCULE_INTERVALLE") or "0.5",
         "seuil": s.get("IA_BASCULE_SEUIL") or ""}


def verifier_reglages(r):
    if heure(r["debut"]) == heure(r["fin"]):
        raise Erreur("L'heure de debut et l'heure de fin sont identiques.")
    if r["jours"] != "tous" and (not r["jours"] or set(r["jours"].split(",")) - set(JOURS)):
        raise Erreur("Jours : tous, ou une liste parmi " + ",".join(JOURS))
    if r["modele"] != "aucun" and not re.fullmatch(r"[A-Za-z0-9][\w.-]*/[\w.-]+", r["modele"]):
        raise Erreur("Modele : aucun, ou un depot Hugging Face (organisation/modele)")
    if r["detecteur"] not in ("large", "medium", "dfine") or r["tuiles"] not in ("1", "2", "3"):
        raise Erreur("Detecteur : large, medium ou dfine (D-FINE X) ; tuiles : 1, 2 ou 3")
    try:
        if not 0.2 <= float(r["intervalle"]) <= 60 or (r["seuil"] and not 0.2 <= float(r["seuil"]) <= 0.95):
            raise ValueError
    except ValueError:
        raise Erreur("Intervalle entre 0.2 et 60 s, seuil entre 0.2 et 0.95.") from None


def plages(debut, fin, jours, maintenant):
    """Creneaux (debut, fin) autour de maintenant ; un creneau a cheval sur minuit appartient au jour ou il commence."""
    (hd, md), (hf, mf) = heure(debut), heure(fin)
    noms = list(JOURS)
    for ecart in (-1, 0, 1):
        jour = (maintenant + datetime.timedelta(days=ecart)).replace(second=0, microsecond=0)
        if jours != "tous" and noms[jour.weekday()] not in jours.split(","):
            continue
        d, f = jour.replace(hour=hd, minute=md), jour.replace(hour=hf, minute=mf)
        yield d, f if f > d else f + datetime.timedelta(days=1)


def creneau_en_cours(r, maintenant=None):
    """Heure de fin du creneau automatique en cours, ou None."""
    maintenant = maintenant or datetime.datetime.now()
    if r["actif"]:
        for d, f in plages(r["debut"], r["fin"], r["jours"], maintenant):
            if d <= maintenant < f:
                return f
    return None


def refuser_nuit(debut, fin):
    """La nuit d'indexation veut les memes cartes : pas de chevauchement."""
    s = lire_conf(STATION)
    if s.get("IA_NUIT") != "oui":
        return
    nd, nf = s.get("IA_NUIT_DEBUT") or "00:30", s.get("IA_NUIT_FIN") or "06:30"
    for d, f in plages(nd, nf, "tous", debut):
        if debut < f and d < fin:
            raise Erreur(f"La nuit d'indexation (ia-nuit) occupe les cartes de {nd} a {nf} : choisissez un creneau "
                         "qui ne la chevauche pas, ou decalez-la (sudo ia-nuit configurer).")


def verifier_creneau(r):
    d, f = list(plages(r["debut"], r["fin"], "tous", datetime.datetime.now()))[1]
    refuser_nuit(d, f)


# ------------------------------------------------------------------------- moteur
def repond(limite):
    """Le moteur repond a une vraie question dans le delai (chargement du modele compris)."""
    fin = time.time() + limite
    corps = json.dumps({"model": "local", "max_tokens": 10, "messages": [{"role": "user", "content": "Reponds juste : OK"}],
                        "chat_template_kwargs": {"enable_thinking": False}}).encode()
    while time.time() < fin and not ARRET["demande"]:
        try:
            d = json.load(urllib.request.urlopen(urllib.request.Request(
                MOTEUR + "/v1/chat/completions", corps, {"Content-Type": "application/json"}), timeout=120))
            if (d["choices"][0]["message"].get("content") or "").strip():
                return True
        except (urllib.error.URLError, TimeoutError, OSError, KeyError, ValueError):
            pass
        time.sleep(10)
    return False


def conf_moteur(modele):
    """Reglages du modele leger : ceux du jour, sur la premiere carte, sans les options propres au modele de jour."""
    return "\n".join([
        "# Genere par ia-bascule ; efface au retour du modele de discussion.", f'. "{VLLM_CONF}"',
        f'VLLM_MODELE="{modele}"', 'VLLM_GPUS="device=0"', 'VLLM_TP="1"', 'VLLM_REPARTITION="tp"', 'VLLM_MAX_LEN="32768"',
        'VLLM_IMAGE_MODELE=""', 'VLLM_IMAGE_MODELE_POUR=""', 'VLLM_LORA=""', 'VLLM_ARGS_SUP=""', 'SGLANG_ARGS_SUP=""',
        'VLLM_SPECULATIF="non"', 'VLLM_SPEC_BROUILLON=""', 'VLLM_MTP_INDEX_PARTAGE=""', 'VLLM_KV_RAM="non"',
        'VLLM_VEILLE="non"']) + "\n"


def poser_dropin(modele):
    """Pendant la bascule, « systemctl start vllm » (console, script) ne peut pas reprendre les cartes au comptage."""
    if modele == "aucun":
        texte = f"[Unit]\nConditionPathExists=!{CARTES}\n"
    else:
        ecrire(CONF_BASCULE, conf_moteur(modele))
        texte = f"[Service]\nEnvironment=IA_VLLM_CONF={CONF_BASCULE}\n"
    ecrire(DROPIN, texte)
    executer("systemctl", "daemon-reload")


def cartes():
    """Memoire libre (Mio) de chaque carte."""
    s = executer("nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits", check=True, timeout=30)
    return [int(x) for x in s.split() if x.isdigit()]


def prendre_verrou(attente):
    """Verrou du moteur, ou None s'il reste pris (ou si l'arret est demande)."""
    f = open(VERROU_MOTEUR, "w")
    limite = time.time() + attente
    while True:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return f
        except OSError:
            if time.time() > limite or ARRET["demande"]:
                f.close()
                return None
            time.sleep(10)


# ------------------------------------------------------------------------- service
def attendre_fin(fin):
    """Garde les cartes jusqu'a l'heure de fin ; relance le comptage si son conteneur s'arrete."""
    echecs = 0
    while not ARRET["demande"]:
        if datetime.datetime.now() >= fin:
            fin = creneau_en_cours(reglages())      # lancee a la main, puis creneau automatique entre-temps
            if not fin:
                return
            ecrire_json(ACTIF, {**lire_json(ACTIF), "fin": f"{fin:%F %T}"})
        if conteneur_actif("ia-comptage"):
            echecs = 0
        else:
            echecs += 1
            if echecs > 3:
                raise Erreur("le conteneur de comptage ne tient pas (docker logs ia-comptage)")
            dire("Conteneur de comptage arrete : relance.")
            outil("ia-comptage", "demarrer", timeout=150)
        for _ in range(10):
            if not ARRET["demande"]:
                time.sleep(1)


def prendre_les_cartes(r, fin, verifie):
    verifier_reglages(r)
    if not verifie:
        outil("ia-comptage", "verifier", "--detecteur", r["detecteur"], check=True, timeout=150)   # camera muette : le modele n'est pas arrete
    nombre = len(cartes())
    if not nombre or (nombre < 2 and r["modele"] != "aucun"):
        raise Erreur("garder un modele de discussion demande deux cartes" if nombre else "aucune carte graphique")
    carte = nombre - 1
    debut = f"{datetime.datetime.now():%F %T}"
    avant = {"debut": debut, "moteur": service_actif("vllm"), "second": service_actif("vllm2"), "images": conteneur_actif("ia-images"),
             "comptage": conteneur_actif("ia-comptage")}
    ecrire_json(AVANT, avant)              # a partir d'ici, « retablir » remet tout
    ecrire_json(ACTIF, {"debut": debut, "fin": f"{fin:%F %T}", "modele": r["modele"],
                        "carte": carte, "pret": False})
    leger = r["modele"] != "aucun"
    dire(f"Cartes donnees au comptage jusqu'a {fin:%H:%M} ; modele de discussion : {r['modele']}.")
    webhook("maintenance.prevue", "Bascule comptage : " + ("modèle de discussion allégé" if leger else "modèle de discussion arrêté"),
            f"Cartes graphiques données au comptage de personnes jusqu'à {fin:%H:%M}.")
    executer("docker", "rm", "-f", "ia-comptage")
    executer("systemctl", "stop", "vllm2", timeout=300)
    executer("docker", "stop", "ia-images", timeout=120)
    reglage = {"materiel": str(carte), "detecteur": r["detecteur"], "tuiles": int(r["tuiles"]), "intervalle": float(r["intervalle"])}
    if r["seuil"]:
        reglage["seuil"] = float(r["seuil"])
    ecrire_json(CARTES, reglage)
    poser_dropin(r["modele"])
    executer("systemctl", "restart" if leger else "stop", "vllm", timeout=600)
    limite = time.time() + 90
    while (libre := cartes()[carte]) < LIBRE_MIO:
        if time.time() > limite or ARRET["demande"]:
            raise Erreur(f"la carte {carte} n'a que {libre} Mio libres apres l'arret du modele (nvidia-smi)")
        time.sleep(2)
    dire(outil("ia-comptage", "demarrer", check=True, timeout=150).strip())
    if leger and not repond(CHARGEMENT_S) and not ARRET["demande"]:
        raise Erreur(f"le modele {r['modele']} ne repond pas sur une carte (journalctl -u vllm)")
    ecrire_json(ACTIF, {**lire_json(ACTIF), "pret": True})
    dire("Comptage en marche sur la carte.")


def veiller(_):
    signal.signal(signal.SIGTERM, lambda *_: ARRET.update(demande=True))
    demande, r = lire_json(DEMANDE), reglages()
    effacer(DEMANDE)
    fin = datetime.datetime.fromtimestamp(demande["fin"]) if demande else creneau_en_cours(r)
    if not fin or fin <= datetime.datetime.now():
        raise Erreur("aucun creneau en cours (sudo ia-bascule prendre --jusqua HH:MM)")
    try:
        verrou = prendre_verrou(ATTENTE_VERROU_S)
        if not verrou:
            if ARRET["demande"]:
                return
            raise Erreur("une operation sur le moteur (reglage, studio, nuit d'indexation...) ne se termine pas")
        prendre_les_cartes(r, fin, demande.get("verifie"))
        attendre_fin(fin)
    except (Erreur, OSError, subprocess.TimeoutExpired) as e:
        if os.path.exists(ACTIF):
            ecrire_json(ACTIF, {**lire_json(ACTIF), "erreur": str(e)})
        webhook("alerte.nouvelle", "Bascule comptage interrompue", f"{e}. Le modèle de discussion est gardé ou remis.", "avertissement")
        raise
    # Le verrou est rendu avec la fin du processus ; ExecStopPost (retablir) remet le modele


def reprendre_comptage(avant):
    if avant.get("comptage"):
        dire("Comptage repris avec ses reglages ordinaires.")
        outil("ia-comptage", "demarrer", timeout=150)


def retablir(a):
    """Remet ce qui tournait avant. Sans effet si aucune bascule n'est en cours."""
    if not os.path.exists(AVANT):
        effacer(ACTIF)
        return
    avant, actif = lire_json(AVANT), lire_json(ACTIF)
    effacer(CARTES, CONF_BASCULE, DROPIN, os.path.join(RUN, "comptage-cartes.json"))
    executer("systemctl", "daemon-reload")
    executer("docker", "rm", "-f", "ia-comptage", "ia-comptage-comparaison")   # une comparaison occuperait aussi la carte
    verrou = prendre_verrou(ATTENTE_VERROU_S)
    ok = None
    if avant.get("moteur") or a.demarrage:
        dire("Retour du modele de discussion...")
        # Au demarrage de la machine, le service vllm part de lui-meme : ne pas le relancer
        executer("systemctl", "start" if a.demarrage or not verrou else "restart", "vllm", timeout=600)
    if avant.get("second"):
        executer("systemctl", "start", "--no-block", "vllm2")
    if avant.get("images"):
        executer("docker", "start", "ia-images")
    sur_carte = lire_json(os.path.join(ETC, "comptage.json")).get("materiel", "cpu") != "cpu"
    if not sur_carte:
        reprendre_comptage(avant)
    if avant.get("moteur"):
        ok = repond(CHARGEMENT_S)
        if ok:
            dire("Modele de discussion pret.")
            webhook("moteur.pret", "Modèle de discussion de retour après la bascule comptage")
        else:
            dire("ATTENTION : le modele de discussion ne repond pas (journalctl -u vllm).")
            webhook("alerte.nouvelle", "Le modèle de discussion ne redémarre pas après la bascule comptage",
                    "Voir journalctl -u vllm ; relancer : sudo systemctl restart vllm", "critique")
    if sur_carte:
        reprendre_comptage(avant)      # sur une carte aussi : apres le modele, qui reserve sa memoire en premier
    ecrire_json(DERNIERE, {"debut": avant.get("debut"), **({"erreur": "la machine a redemarre"} if a.demarrage else {}), **actif,
                           "termine": f"{datetime.datetime.now():%F %T}", "modele_revenu": ok})
    effacer(AVANT, ACTIF)
    if ok is False:
        raise Erreur("le modele de discussion ne repond pas")


# ------------------------------------------------------------------------- commandes
def prendre(a):
    r = reglages()
    verifier_reglages(r)
    if service_actif("ia-bascule"):
        raise Erreur("Une bascule est deja en cours (ia-bascule etat).")
    maintenant = datetime.datetime.now()
    h, m = heure(a.jusqua)
    fin = maintenant.replace(hour=h, minute=m, second=0, microsecond=0)
    if fin <= maintenant:
        fin += datetime.timedelta(days=1)
    refuser_nuit(maintenant, fin)
    print("Verification de la camera...", flush=True)
    outil("ia-comptage", "verifier", "--detecteur", reglages()["detecteur"], check=True, timeout=150)
    ecrire_json(DEMANDE, {"fin": fin.timestamp(), "verifie": True})
    executer("systemctl", "reset-failed", "ia-bascule")
    executer("systemctl", "start", "ia-bascule", check=True)
    print(f"Bascule lancee jusqu'a {fin:%H:%M} (le {fin:%d/%m}). Suivi : sudo ia-bascule etat, ou journalctl -fu ia-bascule")


def rendre(_):
    if not service_actif("ia-bascule"):
        if os.path.exists(AVANT):
            return retablir(argparse.Namespace(demarrage=False))
        raise Erreur("Aucune bascule en cours.")
    executer("systemctl", "stop", "--no-block", "ia-bascule", check=True)
    print("Le modele de discussion revient (plusieurs minutes de chargement).")


def poser_minuterie(r):
    jours = "" if r["jours"] == "tous" else ",".join(JOURS[j] for j in r["jours"].split(",")) + " "
    ecrire(MINUTERIE, f"""[Unit]
Description=IA-Station : bascule des cartes vers le comptage a {r['debut']}
[Timer]
OnCalendar={jours}*-*-* {r['debut']}:00
AccuracySec=1s
Persistent=false
[Install]
WantedBy=timers.target
""")
    executer("systemctl", "daemon-reload")
    executer("systemctl", "enable", "ia-bascule.timer", check=True)
    executer("systemctl", "restart", "ia-bascule.timer", check=True)


def configurer(a):
    r, valeurs = reglages(), {}
    if a.detecteur and a.seuil is None and (a.detecteur == "dfine") != (r["detecteur"] == "dfine"):
        a.seuil = ""   # les deux familles ne notent pas de la meme facon : retour au seuil conseille (ia-comptage)
    for cle in ("debut", "fin", "jours", "modele", "detecteur", "tuiles", "intervalle", "seuil"):
        v = getattr(a, cle)
        if v is not None:
            r[cle] = "%02d:%02d" % heure(v) if cle in ("debut", "fin") else v
            valeurs[f"IA_BASCULE_{cle.upper()}"] = r[cle]
    verifier_reglages(r)
    if r["actif"]:
        verifier_creneau(r)
    if valeurs:
        fixer(STATION, valeurs)
    if r["actif"]:
        poser_minuterie(r)
    etat(argparse.Namespace(json=False))


def activer(_):
    r = reglages()
    verifier_reglages(r)
    verifier_creneau(r)
    fixer(STATION, {"IA_BASCULE": "oui"})
    poser_minuterie(r)
    print(f"Bascule automatique activee : de {r['debut']} a {r['fin']}, jours : {r['jours']} ; modele de discussion pendant ce temps : {r['modele']}.")


def desactiver(_):
    fixer(STATION, {"IA_BASCULE": "non"})
    executer("systemctl", "disable", "--now", "ia-bascule.timer")
    print("Bascule automatique desactivee (une bascule en cours continue : « ia-bascule rendre » pour l'arreter).")


def etat(a):
    r, actif, service = reglages(), lire_json(ACTIF), service_actif("ia-bascule")
    if not actif:
        phase = "attente" if service else "repos"        # attente : le moteur est occupe par une autre operation
    elif not service:
        phase = "retour"                                 # ExecStopPost : etat « deactivating »
    else:
        phase = "comptage" if actif.get("pret") else "depart"
    derniere = lire_json(DERNIERE)
    if a.json:
        print(json.dumps({"reglages": r, "phase": phase, "en_cours": actif or None, "derniere": derniere or None}, ensure_ascii=False))
        return
    print(f"Bascule automatique : {'activee' if r['actif'] else 'desactivee'} ({r['debut']} -> {r['fin']}, jours : {r['jours']})")
    print(f"Pendant la bascule : modele de discussion {r['modele']} ; detecteur {r['detecteur']}, tuiles {r['tuiles']}, "
          f"une mesure toutes les {r['intervalle']} s")
    print({"repos": "Aucune bascule en cours.", "attente": "En attente : une autre operation occupe le moteur.",
           "depart": "Bascule en preparation...", "retour": "Retour du modele de discussion en cours...",
           "comptage": f"Cartes au comptage jusqu'a {actif.get('fin', '?')}."}[phase])
    if derniere:
        print(f"Derniere : {derniere.get('debut')} -> {derniere.get('termine')}"
              + (" ; LE MODELE DE DISCUSSION N'EST PAS REVENU" if derniere.get("modele_revenu") is False else "")
              + (f" ; interrompue : {derniere['erreur']}" if derniere.get("erreur") else ""))


def main():
    p = argparse.ArgumentParser(prog="ia-bascule", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    s = p.add_subparsers(dest="commande", required=True)
    for f in (rendre, activer, desactiver, veiller):
        s.add_parser(f.__name__).set_defaults(f=f)
    c = s.add_parser("etat"); c.set_defaults(f=etat); c.add_argument("--json", action="store_true")
    c = s.add_parser("prendre"); c.set_defaults(f=prendre); c.add_argument("--jusqua", required=True, metavar="HH:MM")
    c = s.add_parser("retablir"); c.set_defaults(f=retablir); c.add_argument("--demarrage", action="store_true")
    c = s.add_parser("configurer"); c.set_defaults(f=configurer)
    for o in ("debut", "fin", "jours", "modele", "detecteur", "tuiles", "intervalle", "seuil"):
        c.add_argument(f"--{o}")
    a = p.parse_args()
    if os.geteuid():
        sys.exit("Lancez avec sudo.")
    try:
        a.f(a)
    except (Erreur, OSError, subprocess.TimeoutExpired) as e:
        sys.exit(f"Erreur : {e}")


if __name__ == "__main__":
    main()
