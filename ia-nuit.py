#!/usr/bin/env python3
"""Nuit d'indexation : les cartes graphiques sont entierement donnees a l'indexation des documents
(Atlas, base de connaissances du Palm Beach), sans service de discussion pendant ce temps.

  ia-nuit etat [--json]          reglages, nuit en cours ou prochaine, derniere nuit
  ia-nuit configurer [--debut HH:MM] [--fin HH:MM] [--modele DEPOT|jour] [--repartition dp|tp|jour]
                     [--sequences N]
                                 --modele : modele servi la nuit (un modele de vision pour l'OCR et les
                                 plans ; « jour » = le modele de jour). --repartition dp : une copie du modele
                                 par carte (debit double ; le modele doit tenir dans 32 Go) ; tp : coupe sur
                                 les cartes. --sequences : requetes traitees en meme temps (64 par defaut).
  ia-nuit activer | desactiver   nuit d'indexation chaque nuit, de IA_NUIT_DEBUT a IA_NUIT_FIN
  ia-nuit veiller                (service ia-nuit) bascule en mode nuit, garde la main jusqu'a l'heure de fin
                                 ou l'arret du service, puis remet le modele de jour et le verifie
  ia-nuit retablir               remet le modele de jour tout de suite (en cas de besoin)

Pendant la nuit :
  - le modele de jour est remplace par le modele de nuit, sur toutes les cartes, toujours sur le port 8000 et
    sous le nom « local » : Atlas l'atteint par l'API distante comme d'habitude (le routeur envoie tout nom
    de modele inconnu au modele principal) ;
  - le verrou du moteur est tenu toute la nuit : reglage automatique, comparaison, studio, images, LoRA et
    mise a jour de vLLM attendent. La mise a jour de vLLM est lancee apres le retour du modele de jour ;
  - ia-indexation (autres dossiers) ne met plus le modele en pause : Docling reste sur le processeur ;
  - la bascule passe par un fichier de /run : apres un redemarrage de la machine pendant la nuit, le modele
    de jour revient de lui-meme.
"""
import argparse
import datetime
import fcntl
import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request

ETC = os.environ.get("IA_ETC", "/etc/ia")
STATION = os.path.join(ETC, "station.conf")
VLLM_CONF = os.path.join(ETC, "vllm.conf")
RUN = os.environ.get("IA_RUN_DIR", "/run/ia")
CONF_NUIT = os.path.join(RUN, "vllm-nuit.conf")
ACTIF = os.environ.get("IA_NUIT_ACTIF", "/run/ia-nuit.json")   # present : nuit d'indexation en cours
DROPIN_DIR = os.environ.get("IA_NUIT_DROPIN", "/run/systemd/system/vllm.service.d")
DROPIN = os.path.join(DROPIN_DIR, "ia-nuit.conf")
ETAT_DIR = os.environ.get("IA_ETAT_DIR", "/var/lib/ia")
DERNIERE = os.path.join(ETAT_DIR, "nuit.json")
UNITES = os.environ.get("IA_SYSTEMD_DIR", "/etc/systemd/system")
BIN = os.environ.get("IA_BIN", "/usr/local/bin")
VERROU_MOTEUR = os.environ.get("IA_VERROU_MOTEUR", "/run/lock/ia-moteur.lock")
MOTEUR = os.environ.get("IA_MOTEUR_URL", "http://127.0.0.1:8000")
TEST = bool(os.environ.get("IA_TEST"))

ATTENTE_VERROU_S = 45 * 60   # une operation sur le moteur en cours (reglage, studio...) : attendue au plus 45 min
CHARGEMENT_S = 40 * 60       # chargement d'un modele (telechargement compris) : 40 min au plus


class Erreur(Exception):
    pass


def dire(texte):
    print(f"{datetime.datetime.now():%F %T} {texte}", flush=True)


# ------------------------------------------------------------------------- reglages
def lire_conf(chemin):
    valeurs = {}
    try:
        with open(chemin) as f:
            for ligne in f:
                ligne = ligne.strip()
                if ligne and not ligne.startswith("#") and "=" in ligne:
                    k, v = ligne.split("=", 1)
                    valeurs[k.strip()] = v.strip().strip('"')
    except OSError:
        pass
    return valeurs


def fixer(chemin, valeurs):
    try:
        with open(chemin) as f:
            lignes = f.read().splitlines()
    except OSError:
        lignes = []
    restantes = dict(valeurs)
    for i, ligne in enumerate(lignes):
        k = ligne.split("=", 1)[0].strip()
        if "=" in ligne and not ligne.lstrip().startswith("#") and k in restantes:
            lignes[i] = f'{k}="{restantes.pop(k)}"'
    lignes += [f'{k}="{v}"' for k, v in restantes.items()]
    tmp = chemin + ".tmp"
    with open(tmp, "w") as f:
        f.write("\n".join(lignes) + "\n")
    os.replace(tmp, chemin)


def heure(texte, defaut):
    try:
        h, m = (int(x) for x in (texte or defaut).split(":"))
        if 0 <= h < 24 and 0 <= m < 60:
            return h, m
    except ValueError:
        pass
    return heure(defaut, defaut) if texte != defaut else (0, 30)


def reglages():
    s = lire_conf(STATION)
    seq = s.get("IA_NUIT_SEQUENCES", "64")
    return {"actif": s.get("IA_NUIT") == "oui",
            "debut": heure(s.get("IA_NUIT_DEBUT"), "00:30"), "fin": heure(s.get("IA_NUIT_FIN"), "06:30"),
            "modele": s.get("IA_NUIT_MODELE", "") or "jour",
            "repartition": s.get("IA_NUIT_REPARTITION", "") or "jour",
            "sequences": max(1, min(512, int(seq))) if seq.isdigit() else 64}


def fin_de_nuit(r, maintenant=None):
    """Heure de fin de la nuit en cours (ou de celle qui commence maintenant)."""
    maintenant = maintenant or datetime.datetime.now()
    (hd, md), (hf, mf) = r["debut"], r["fin"]
    debut = maintenant.replace(hour=hd, minute=md, second=0, microsecond=0)
    fin = maintenant.replace(hour=hf, minute=mf, second=0, microsecond=0)
    if fin <= debut:                      # creneau a cheval sur minuit (ex. 22:00 → 06:30)
        if maintenant >= debut:
            fin += datetime.timedelta(days=1)
    if fin <= maintenant:                 # lance a la main apres l'heure de fin : jusqu'a demain meme heure
        fin += datetime.timedelta(days=1)
    return fin


def racine():
    if os.geteuid() != 0 and not TEST:
        raise Erreur("A lancer avec sudo.")


def executer(*cmd, check=True, timeout=600):
    if TEST:
        print("[test]", " ".join(cmd[:6]), flush=True)
        return ""
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if check and r.returncode:
        raise Erreur(f"{os.path.basename(cmd[0])} : {(r.stderr or r.stdout).strip()[-600:] or 'echec'}")
    return r.stdout


def webhook(evenement, titre, texte="", gravite="info"):
    outil = os.path.join(BIN, "ia-webhooks")
    if os.access(outil, os.X_OK) and not TEST:
        subprocess.run([outil, "emettre", evenement, titre, texte, "--gravite", gravite],
                       capture_output=True, timeout=60)


def ecrire_json(chemin, donnees):
    os.makedirs(os.path.dirname(chemin), exist_ok=True)
    tmp = chemin + ".tmp"
    with open(tmp, "w") as f:
        json.dump(donnees, f, ensure_ascii=False, indent=1)
    os.replace(tmp, chemin)


def lire_json(chemin):
    try:
        with open(chemin) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


# ------------------------------------------------------------------------- modele de nuit
def conf_nuit(r, jour):
    """Reglages du moteur pour la nuit : ceux du jour, puis les changements de nuit (fichier de /run)."""
    lignes = [f'# Genere par ia-nuit (nuit d\'indexation) ; efface au retour du modele de jour.',
              f'. "{VLLM_CONF}"']
    if r["modele"] not in ("", "jour") and r["modele"] != jour.get("VLLM_MODELE"):
        lignes += [f'VLLM_MODELE="{r["modele"]}"',
                   # image, LoRA et options propres au modele de jour : pas pour un autre modele
                   'VLLM_IMAGE_MODELE=""', 'VLLM_IMAGE_MODELE_POUR=""', 'VLLM_LORA=""', 'VLLM_ARGS_SUP=""',
                   'SGLANG_ARGS_SUP=""', 'VLLM_SPEC_BROUILLON=""', 'VLLM_MTP_INDEX_PARTAGE=""']
    if r["repartition"] in ("dp", "tp"):
        lignes.append(f'VLLM_REPARTITION="{r["repartition"]}"')
    lignes += [
        f'VLLM_MAX_SEQS="{r["sequences"]}"',   # debit : beaucoup de pages lues en meme temps
        'VLLM_SPECULATIF="non"',               # le decodage speculatif aide un utilisateur seul, pas le debit
        'VLLM_KV_RAM="non"',
        'VLLM_VEILLE="non"',
    ]
    return "\n".join(lignes) + "\n"


def sain(delai=5):
    if TEST:
        return True
    try:
        return urllib.request.urlopen(MOTEUR + "/health", timeout=delai).status == 200
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


def repond(limite):
    """Le moteur repond a une vraie question dans le delai (chargement du modele compris)."""
    if TEST:
        return True
    fin = time.time() + limite
    corps = json.dumps({"model": "local", "max_tokens": 10, "messages": [{"role": "user", "content": "Reponds juste : OK"}],
                        "chat_template_kwargs": {"enable_thinking": False}}).encode()
    while time.time() < fin:
        if sain():
            try:
                d = json.load(urllib.request.urlopen(urllib.request.Request(
                    MOTEUR + "/v1/chat/completions", corps, {"Content-Type": "application/json"}), timeout=120))
                if (d["choices"][0]["message"].get("content") or "").strip():
                    return True
            except (urllib.error.URLError, TimeoutError, OSError, KeyError, ValueError):
                pass
        time.sleep(15)
    return False


def poser_dropin(actif):
    """Le service vllm lit les reglages de nuit (drop-in dans /run : disparait au redemarrage)."""
    if actif:
        os.makedirs(DROPIN_DIR, exist_ok=True)
        with open(DROPIN, "w") as f:
            f.write(f"[Service]\nEnvironment=IA_VLLM_CONF={CONF_NUIT}\n")
    elif os.path.exists(DROPIN):
        os.remove(DROPIN)
    executer("systemctl", "daemon-reload", check=False)


def passer_en_nuit(r):
    jour = lire_conf(VLLM_CONF)
    os.makedirs(RUN, exist_ok=True)
    with open(CONF_NUIT, "w") as f:
        f.write(conf_nuit(r, jour))
    modele = jour.get("VLLM_MODELE", "?") if r["modele"] in ("", "jour") else r["modele"]
    dire(f"Nuit d'indexation : arret du service de discussion, modele de nuit {modele} "
         f"({'une copie par carte' if r['repartition'] == 'dp' else 'reglage de jour' if r['repartition'] == 'jour' else 'coupe sur les cartes'}, "
         f"{r['sequences']} requetes en meme temps).")
    webhook("maintenance.prevue", "Nuit d'indexation : le modèle de discussion est arrêté jusqu'au matin",
            f"Cartes graphiques réservées à l'indexation des documents jusqu'à {r['fin'][0]:02d}:{r['fin'][1]:02d}.")
    for service in ("vllm2", "ia-studio"):   # second modele, studio : la nuit appartient a l'indexation
        executer("systemctl", "stop", service, check=False, timeout=300)
    executer("docker", "rm", "-f", "ia-images", check=False)
    poser_dropin(True)
    executer("systemctl", "restart", "vllm", check=False, timeout=600)
    return modele


def revenir_au_jour(raison):
    """Modele de jour remis et verifie. Renvoie True s'il repond."""
    poser_dropin(False)
    for chemin in (CONF_NUIT,):
        if os.path.exists(chemin):
            os.remove(chemin)
    dire(f"Retour du modele de jour ({raison})...")
    executer("systemctl", "restart", "vllm", check=False, timeout=600)
    ok = repond(CHARGEMENT_S)
    if os.path.exists(ACTIF):
        os.remove(ACTIF)
    if ok:
        dire("Modele de jour pret.")
        webhook("moteur.pret", "Modèle de discussion de retour après la nuit d'indexation")
        lancer_maj_reportee()
    else:
        dire("ATTENTION : le modele de jour ne repond pas (journalctl -u vllm).")
        webhook("alerte.nouvelle", "Le modèle de discussion ne redémarre pas après la nuit d'indexation",
                "Voir journalctl -u vllm ; relancer : sudo systemctl restart vllm", "critique")
    return ok


def lancer_maj_reportee():
    """La mise a jour de vLLM (04:00) tombe pendant la nuit et attend le verrou : elle passe maintenant."""
    if TEST:
        return
    if subprocess.run(["systemctl", "is-enabled", "--quiet", "ia-maj-vllm.timer"]).returncode == 0:
        subprocess.run(["systemctl", "start", "--no-block", "ia-maj-vllm.service"], capture_output=True)


# ------------------------------------------------------------------------- commandes
def veiller(args):
    """Service ia-nuit : toute la nuit dans un seul processus (le verrou du moteur est tenu jusqu'au bout)."""
    racine()
    r = reglages()
    fin = fin_de_nuit(r)
    arret = {"demande": False}

    def sur_signal(*_):
        arret["demande"] = True
    signal.signal(signal.SIGTERM, sur_signal)
    signal.signal(signal.SIGINT, sur_signal)

    verrou = open(VERROU_MOTEUR, "w")
    limite = time.time() + ATTENTE_VERROU_S
    while True:
        try:
            fcntl.flock(verrou, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError:
            if time.time() > limite or arret["demande"]:
                dire("Une operation sur le moteur ne se termine pas : nuit d'indexation annulee.")
                webhook("alerte.nouvelle", "Nuit d'indexation annulée : le moteur est occupé",
                        "Une opération sur le moteur (réglage, studio, LoRA...) dure depuis 45 minutes.", "avertissement")
                return 1
            time.sleep(30)

    debut = datetime.datetime.now()
    etat = {"debut": f"{debut:%F %T}", "fin_prevue": f"{fin:%F %T}", "pret": False}
    ecrire_json(ACTIF, etat)
    try:
        modele = passer_en_nuit(r)
        etat["modele"] = modele
        if repond(CHARGEMENT_S):
            etat.update(pret=True, pret_a=f"{datetime.datetime.now():%F %T}")
            ecrire_json(ACTIF, etat)
            dire(f"Modele de nuit pret ; cartes reservees a l'indexation jusqu'a {fin:%H:%M}.")
        else:
            etat["erreur"] = "le modele de nuit ne repond pas"
            dire("ATTENTION : le modele de nuit ne repond pas : retour au modele de jour.")
            webhook("alerte.nouvelle", "Nuit d'indexation : le modèle de nuit ne démarre pas",
                    f"Modèle : {modele}. Voir journalctl -u vllm. Le modèle de jour est remis.", "critique")
            return 1
        while not arret["demande"] and datetime.datetime.now() < fin:
            time.sleep(min(30, max(1, (fin - datetime.datetime.now()).total_seconds())))
            if TEST:
                break
        return 0
    finally:
        ok = revenir_au_jour("arret demande" if arret["demande"] else "heure de fin")
        etat.update(termine=f"{datetime.datetime.now():%F %T}", jour_ok=ok)
        ecrire_json(DERNIERE, etat)
        fcntl.flock(verrou, fcntl.LOCK_UN)


def retablir(args):
    racine()
    if subprocess.run(["systemctl", "is-active", "--quiet", "ia-nuit.service"]).returncode == 0 and not TEST:
        executer("systemctl", "stop", "ia-nuit.service", check=False, timeout=45 * 60)
        return 0
    return 0 if revenir_au_jour("retablir") else 1


def ecrire_unites(r):
    (hd, md), (hf, mf) = r["debut"], r["fin"]
    service = f"""[Unit]
Description=IA-Station : nuit d'indexation (cartes graphiques reservees aux documents)
After=docker.service vllm.service
[Service]
Type=simple
ExecStart={BIN}/ia-nuit veiller
# Retour du modele de jour : chargement et verification (plusieurs minutes)
TimeoutStopSec=45min
KillMode=mixed
"""
    debut = f"""[Unit]
Description=IA-Station : debut de la nuit d'indexation a {hd:02d}:{md:02d}
[Timer]
OnCalendar=*-*-* {hd:02d}:{md:02d}:00
Persistent=false
Unit=ia-nuit.service
[Install]
WantedBy=timers.target
"""
    # Filet de securite : a l'heure de fin + 15 min, le service est arrete s'il tourne encore
    h, m = divmod(hf * 60 + mf + 15, 60)
    fin_service = f"""[Unit]
Description=IA-Station : fin de la nuit d'indexation (filet de securite)
[Service]
Type=oneshot
ExecStart=/bin/systemctl stop ia-nuit.service
TimeoutStartSec=50min
"""
    fin_timer = f"""[Unit]
Description=IA-Station : fin de la nuit d'indexation (filet de securite) a {h % 24:02d}:{m:02d}
[Timer]
OnCalendar=*-*-* {h % 24:02d}:{m:02d}:00
Persistent=false
[Install]
WantedBy=timers.target
"""
    for nom, texte in (("ia-nuit.service", service), ("ia-nuit.timer", debut),
                       ("ia-nuit-fin.service", fin_service), ("ia-nuit-fin.timer", fin_timer)):
        with open(os.path.join(UNITES, nom), "w") as f:
            f.write(texte)
    executer("systemctl", "daemon-reload", check=False)


def configurer(args):
    racine()
    valeurs = {}
    if args.debut:
        valeurs["IA_NUIT_DEBUT"] = "%02d:%02d" % heure(args.debut, "00:30")
    if args.fin:
        valeurs["IA_NUIT_FIN"] = "%02d:%02d" % heure(args.fin, "06:30")
    if args.modele:
        valeurs["IA_NUIT_MODELE"] = "" if args.modele == "jour" else args.modele
    if args.repartition:
        valeurs["IA_NUIT_REPARTITION"] = "" if args.repartition == "jour" else args.repartition
    if args.sequences:
        valeurs["IA_NUIT_SEQUENCES"] = str(args.sequences)
    if valeurs:
        fixer(STATION, valeurs)
    r = reglages()
    if r["actif"]:
        ecrire_unites(r)
        executer("systemctl", "enable", "ia-nuit.timer", "ia-nuit-fin.timer", check=False)
    return etat(argparse.Namespace(json=False))


def activer(args):
    racine()
    fixer(STATION, {"IA_NUIT": "oui"})
    r = reglages()
    ecrire_unites(r)
    executer("systemctl", "enable", "--now", "ia-nuit.timer", "ia-nuit-fin.timer")
    print(f"Nuit d'indexation activee : chaque nuit de {r['debut'][0]:02d}:{r['debut'][1]:02d} "
          f"a {r['fin'][0]:02d}:{r['fin'][1]:02d}, sans service de discussion pendant ce temps.")
    if lire_conf(STATION).get("IA_INDEXATION") == "oui":
        print("Note : ia-indexation est aussi active ; pendant la nuit d'indexation, elle lit ses documents sur le "
              "processeur (Docling) sans arreter le modele. Ne lui donnez pas le dossier du Palm Beach : Atlas l'indexe.")
    return 0


def desactiver(args):
    racine()
    fixer(STATION, {"IA_NUIT": "non"})
    executer("systemctl", "disable", "--now", "ia-nuit.timer", "ia-nuit-fin.timer", check=False)
    print("Nuit d'indexation desactivee (une nuit en cours se termine normalement ; « ia-nuit retablir » pour arreter).")
    return 0


def etat(args):
    r = reglages()
    en_cours = lire_json(ACTIF) if os.path.exists(ACTIF) else None
    derniere = lire_json(DERNIERE)
    if args.json:
        print(json.dumps({"reglages": {**r, "debut": "%02d:%02d" % r["debut"], "fin": "%02d:%02d" % r["fin"]},
                          "en_cours": en_cours, "derniere": derniere}, ensure_ascii=False))
        return 0
    print(f"Nuit d'indexation : {'activee' if r['actif'] else 'desactivee'} "
          f"({r['debut'][0]:02d}:{r['debut'][1]:02d} → {r['fin'][0]:02d}:{r['fin'][1]:02d})")
    print(f"Modele de nuit : {r['modele']} ; repartition : {r['repartition']} ; {r['sequences']} requetes en meme temps")
    if en_cours:
        print(f"En cours depuis {en_cours.get('debut')} ; modele {'pret' if en_cours.get('pret') else 'en chargement'} ; "
              f"fin prevue {en_cours.get('fin_prevue')}")
    if derniere:
        print(f"Derniere nuit : {derniere.get('debut')} → {derniere.get('termine', '?')} ; "
              f"modele de nuit {'pret a ' + derniere['pret_a'] if derniere.get('pret_a') else 'jamais pret'} ; "
              f"modele de jour {'revenu' if derniere.get('jour_ok') else 'EN ECHEC'}"
              + (f" ; erreur : {derniere['erreur']}" if derniere.get("erreur") else ""))
    return 0


def main():
    p = argparse.ArgumentParser(prog="ia-nuit", description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("etat")
    e.add_argument("--json", action="store_true")
    c = sub.add_parser("configurer")
    c.add_argument("--debut")
    c.add_argument("--fin")
    c.add_argument("--modele")
    c.add_argument("--repartition", choices=["dp", "tp", "jour"])
    c.add_argument("--sequences", type=int)
    for nom in ("activer", "desactiver", "veiller", "retablir"):
        sub.add_parser(nom)
    args = p.parse_args()
    try:
        return {"etat": etat, "configurer": configurer, "activer": activer, "desactiver": desactiver,
                "veiller": veiller, "retablir": retablir}[args.cmd](args)
    except Erreur as e:
        print(f"Erreur : {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
