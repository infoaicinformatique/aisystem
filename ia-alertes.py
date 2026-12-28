#!/usr/bin/env python3
"""Alertes d'IA-Station : previent sur le telephone (ntfy, Telegram) ou par e-mail.

  ia-alertes verifier              lance toutes les 2 minutes (ia-alertes.timer)
  ia-alertes tester                envoie un message d'essai sur chaque canal configure
  ia-alertes envoyer TITRE TEXTE   envoie un message (pour d'autres scripts)
  ia-alertes telegram-chat         affiche l'identifiant des conversations recentes du robot Telegram
  ia-alertes etat                  problemes en cours et dernieres alertes (JSON)

Surveille : vLLM qui ne repond plus, carte graphique absente ou trop chaude, disque presque plein ou
en mauvaise sante (SMART : usure, reserve, erreurs, temperature),
service d'IA-Station en echec, mise a jour de vLLM ratee, recette en echec, mises a jour du noyau
et du pilote en attente, redemarrage necessaire depuis longtemps, connexion de Claude (prise en main
a distance) expiree ou bientot expiree.
Un probleme est signale quand il apparait (apres un delai de confirmation pour certains), rappele
s'il dure, et son retour a la normale est annonce.

Reglages : /etc/ia/alertes.conf (droits 600, modifiable dans la console).
"""
import json
import os
import re
import smtplib
import socket
import ssl
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from email.message import EmailMessage

ETC = os.environ.get("IA_ETC", "/etc/ia")
ETAT_DIR = os.environ.get("IA_ETAT_DIR", "/var/lib/ia")
VLLM = os.environ.get("IA_VLLM", "http://127.0.0.1:8000")
ROUTEUR = os.environ.get("IA_ROUTEUR", "http://127.0.0.1:8100")
BIN = os.environ.get("IA_BIN", "/usr/local/bin")
TELEGRAM = os.environ.get("IA_TELEGRAM_API", "https://api.telegram.org")
FLAG_REDEMARRAGE = os.environ.get("IA_REBOOT_FLAG", "/var/run/reboot-required")
NUT = os.environ.get("NUT_CONFPATH", "/etc/nut")
F_CONF = f"{ETC}/alertes.conf"
F_ETAT = f"{ETAT_DIR}/alertes/etat.json"
HEURE = 3600

# Delai avant de signaler (le probleme doit durer) et intervalle des rappels, en secondes
REGLES = {
    "vllm": (15 * 60, 6 * HEURE),        # le chargement d'un modele prend plusieurs minutes
    "gpu": (3 * 60, 6 * HEURE),
    "noyau_gpu": (10 * 60, 24 * HEURE),  # le temps qu'une mise a jour en cours installe aussi le module
    "temperature": (90, 6 * HEURE),      # deux verifications de suite
    "disque": (0, 12 * HEURE),
    "unite": (0, 12 * HEURE),
    "noyau": (0, 7 * 24 * HEURE),
    "redemarrage": (0, 3 * 24 * HEURE),
    "onduleur": (0, 10 * 60),            # sur batterie : rappel toutes les 10 minutes
    "onduleur_com": (5 * 60, 6 * HEURE),
    "onduleur_batterie": (0, 7 * 24 * HEURE),
    "routeur": (5 * 60, 6 * HEURE),
    "service": (10 * 60, 12 * HEURE),    # second modele, documents, voix
    "sauvegarde": (0, 24 * HEURE),
    "smart": (0, 24 * HEURE),            # sante des disques (SMART), relue toutes les 30 minutes
    "smart_hausse": (0, 24 * HEURE),
    "smart_info": (0, 30 * 24 * HEURE),  # usure a 80 %, anciennes erreurs stables : rappel mensuel
    "certificat": (0, 24 * HEURE),       # certificat HTTPS reconnu bientot expire (renouvellement rate)
    "claude": (10 * 60, 24 * HEURE),     # prise en main a distance : connexion expiree (le temps d'une reconnexion)
    "claude_bientot": (0, 24 * HEURE),
}
SANS_RETOUR = {"noyau", "redemarrage", "onduleur_batterie", "smart_hausse", "claude_bientot"}   # leur disparition n'est pas annoncee
UNITES = re.compile(r"^(vllm|nginx|docker|containerd|ia-[\w@.-]+)\.(service|timer|socket)$")
UNITES_IGNOREES = {"ia-maj-vllm.service"}   # signalee par son propre etat, plus parlant


def lire_conf(chemin=F_CONF):
    valeurs = {}
    try:
        with open(chemin, encoding="utf-8") as f:
            for ligne in f:
                ligne = ligne.strip()
                if ligne and not ligne.startswith("#") and "=" in ligne:
                    k, v = ligne.split("=", 1)
                    v = v.strip()
                    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                        v = v[1:-1]
                    valeurs[k.strip()] = v
    except OSError:
        pass
    return valeurs


def charger_etat():
    try:
        with open(F_ETAT, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def sauver_etat(etat):
    os.makedirs(os.path.dirname(F_ETAT), exist_ok=True)
    tmp = f"{F_ETAT}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(etat, f, ensure_ascii=False, indent=1)
    os.replace(tmp, F_ETAT)


def executer(cmd, timeout=20):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           env={**os.environ, "LC_ALL": "C"})
        return r.returncode, r.stdout
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""


def entier(v, defaut):
    try:
        return int(v)
    except (TypeError, ValueError):
        return defaut


# ================================================================ canaux

def canaux(conf):
    c = []
    if conf.get("IA_ALERTES_NTFY_SUJET"):
        c.append("ntfy")
    if conf.get("IA_ALERTES_TELEGRAM_JETON") and conf.get("IA_ALERTES_TELEGRAM_CHAT"):
        c.append("telegram")
    if conf.get("IA_ALERTES_SMTP_SERVEUR") and conf.get("IA_ALERTES_SMTP_A"):
        c.append("e-mail")
    return c


def webhooks_alertes():
    """Nombre de webhooks actifs abonnes aux alertes."""
    try:
        with open(f"{ETC}/webhooks.json", encoding="utf-8") as f:
            hooks = json.load(f).get("webhooks", [])
    except (OSError, ValueError, AttributeError):
        return 0
    return sum(1 for h in hooks if h.get("actif", True) and
               any(e in ("*", "alerte.*", "alerte.nouvelle") for e in (h.get("evenements") or ["*"])))


def poster_json(url, donnees, entetes=None):
    req = urllib.request.Request(url, data=json.dumps(donnees).encode(), method="POST",
                                 headers={"Content-Type": "application/json", **(entetes or {})})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read() or b"{}")


def envoyer_ntfy(conf, titre, texte, gravite):
    serveur = (conf.get("IA_ALERTES_NTFY_SERVEUR") or "https://ntfy.sh").rstrip("/")
    entetes = {}
    if conf.get("IA_ALERTES_NTFY_JETON"):
        entetes["Authorization"] = f"Bearer {conf['IA_ALERTES_NTFY_JETON']}"
    poster_json(serveur + "/", {
        "topic": conf["IA_ALERTES_NTFY_SUJET"], "title": titre, "message": texte,
        "priority": {"critique": 5, "alerte": 4, "retour": 3, "info": 3}.get(gravite, 3),
        "tags": [{"critique": "rotating_light", "alerte": "warning", "retour": "white_check_mark"}.get(gravite, "information_source")],
    }, entetes)


def envoyer_telegram(conf, titre, texte, gravite):
    icone = {"critique": "🚨", "alerte": "⚠️", "retour": "✅"}.get(gravite, "ℹ️")
    r = poster_json(f"{TELEGRAM}/bot{conf['IA_ALERTES_TELEGRAM_JETON']}/sendMessage",
                    {"chat_id": conf["IA_ALERTES_TELEGRAM_CHAT"], "text": f"{icone} {titre}\n\n{texte}"})
    if not r.get("ok", False):
        raise RuntimeError(r.get("description", "refus de Telegram"))


def envoyer_email(conf, titre, texte, gravite):
    m = EmailMessage()
    m["Subject"] = titre
    m["From"] = conf.get("IA_ALERTES_SMTP_DE") or conf.get("IA_ALERTES_SMTP_UTILISATEUR") or f"ia-station@{socket.gethostname()}"
    m["To"] = conf["IA_ALERTES_SMTP_A"]
    m.set_content(texte + "\n\n-- \nIA-Station " + socket.gethostname())
    serveur, port = conf["IA_ALERTES_SMTP_SERVEUR"], entier(conf.get("IA_ALERTES_SMTP_PORT"), 587)
    contexte = ssl.create_default_context()
    if port == 465:
        s = smtplib.SMTP_SSL(serveur, port, timeout=20, context=contexte)
    else:
        s = smtplib.SMTP(serveur, port, timeout=20)
        s.ehlo()
        if s.has_extn("starttls"):
            s.starttls(context=contexte)
            s.ehlo()
    with s:
        if conf.get("IA_ALERTES_SMTP_UTILISATEUR"):
            s.login(conf["IA_ALERTES_SMTP_UTILISATEUR"], conf.get("IA_ALERTES_SMTP_MDP", ""))
        s.send_message(m)


ENVOIS = {"ntfy": envoyer_ntfy, "telegram": envoyer_telegram, "e-mail": envoyer_email}
WEBHOOKS = os.environ.get("IA_WEBHOOKS", "/usr/local/bin/ia-webhooks")


def webhook(evenement, titre, texte="", gravite="info", donnees=None):
    """Prevenir les webhooks abonnes (ia-webhooks rend la main tout de suite)."""
    if not os.access(WEBHOOKS, os.X_OK):
        return
    cmd = [WEBHOOKS, "emettre", evenement, titre, texte, "--gravite", gravite]
    if donnees:
        cmd += ["--donnees", json.dumps(donnees, ensure_ascii=False)]
    executer(cmd, 15)


def envoyer(titre, texte, gravite="alerte", conf=None, etat=None, webhooks=True):
    """Envoie sur tous les canaux ; renvoie {canal: "ok" ou message d'erreur}."""
    conf = conf if conf is not None else lire_conf()
    titre = f"IA-Station {socket.gethostname()} : {titre}"
    resultats = {}
    for canal in canaux(conf):
        try:
            ENVOIS[canal](conf, titre, texte, gravite)
            resultats[canal] = "ok"
        except Exception as e:  # un canal en panne ne doit pas empecher les autres
            resultats[canal] = f"{type(e).__name__} : {e}"[:300]
    if webhooks:
        webhook("alerte.retablie" if gravite == "retour" else "alerte.nouvelle", titre, texte, gravite)
    print(f"[{gravite}] {titre} : {texte.splitlines()[0] if texte else ''} -> "
          + (", ".join(f"{c} {r}" for c, r in resultats.items()) or "aucun canal configure"), flush=True)
    if etat is not None:
        etat.setdefault("historique", []).insert(0, {
            "date": time.strftime("%Y-%m-%d %H:%M"), "titre": titre.split(" : ", 1)[-1], "texte": texte,
            "gravite": gravite, "resultats": resultats})
        del etat["historique"][30:]
    return resultats


# ================================================================ verifications

def constats_claude(etat, maintenant):
    """Prise en main a distance activee, mais connexion au compte claude.ai expiree, absente ou bientot finie."""
    if lire_conf(f"{ETC}/station.conf").get("IA_CLAUDE_DISTANCE") != "oui":
        etat.pop("claude", None)
        return []
    vu = etat.get("claude") or {}
    # Relu toutes les 30 minutes ; a chaque passage tant qu'il y a un probleme, pour annoncer vite le retour
    if vu.get("compte") != "ok" or maintenant - vu.get("verifie", 0) >= 30 * 60:
        _, sortie = executer([f"{BIN}/ia-claude-distance", "etat", "--json"], 60)
        try:
            lu = json.loads(sortie or "{}")
        except ValueError:
            lu = {}
        if lu.get("compte") in ("ok", "expire", "absent"):   # reponse inexploitable : on garde le dernier etat connu
            vu = etat["claude"] = {"compte": lu["compte"], "fin": lu.get("fin") or "", "verifie": maintenant}
    commandes = ("Console, onglet Sécurité & alertes, « Reconnecter le compte » ; ou dans un terminal (ssh) : "
                 "« sudo ia-claude-distance connecter », puis « sudo ia-claude-distance activer ».")
    if vu.get("compte") in ("expire", "absent"):
        return [("claude", "claude", "alerte",
                 "Connexion de Claude expirée" if vu["compte"] == "expire" else "Claude n'est plus connecté",
                 "La prise en main à distance ne fonctionne plus : il faut se reconnecter au compte claude.ai. " + commandes)]
    try:
        fin = datetime.fromisoformat(vu.get("fin", "").replace("Z", "+00:00"))
    except ValueError:
        return []
    if fin.timestamp() - maintenant < 3 * 24 * HEURE:
        return [("claude_bientot", "claude_bientot", "info", "Connexion de Claude bientôt expirée",
                 f"La connexion au compte claude.ai prend fin au plus tard le {fin.astimezone():%d/%m/%Y à %H:%M}. Pour ne pas perdre "
                 "la prise en main à distance, reconnectez-vous avant. " + commandes)]
    return []


def constats(conf, etat):
    """Liste des problemes en cours : (id, type, gravite, titre, texte)."""
    trouves = []
    maintenant = time.time()

    # vLLM
    _, actif = executer(["systemctl", "is-active", "vllm"], 10)
    actif = actif.strip() or "inconnu"
    sante = False
    try:
        with urllib.request.urlopen(urllib.request.Request(VLLM + "/health"), timeout=5) as r:
            sante = r.status == 200
    except Exception:
        pass
    if not sante and actif == "active":
        # Chargement du modele (ou telechargement d'un nouveau) : jusqu'a 45 minutes apres le demarrage
        _, depart = executer(["systemctl", "show", "-p", "ActiveEnterTimestampMonotonic", "--value", "vllm"], 10)
        try:
            with open("/proc/uptime") as f:
                if float(f.read().split()[0]) - int(depart.strip() or 0) / 1e6 < 45 * 60:
                    sante = True
        except (OSError, ValueError):
            pass
    # Seance de studio images : le modele de texte est arrete expres (ia-studio)
    _, studio = executer(["systemctl", "is-active", "ia-studio"], 10)
    if studio.strip() in ("active", "activating"):
        sante = True
    # Indexation de nuit des documents : le modele de texte est arrete expres (ia-indexation)
    if os.path.exists("/run/ia-indexation.pause"):
        sante = True
    # Nuit d'indexation (ia-nuit) : pendant la bascule, le moteur est arrete expres. Une fois le modele
    # de nuit annonce pret, il est surveille comme le modele de jour.
    try:
        with open("/run/ia-nuit.json") as f:
            if not json.load(f).get("pret"):
                sante = True
    except (OSError, ValueError):
        pass
    # Bascule comptage (ia-bascule) : modele arrete ou en changement. Un modele leger annonce pret reste surveille.
    try:
        with open("/run/ia-bascule.json") as f:
            bascule = json.load(f)
    except (OSError, ValueError):
        bascule = None
    if bascule and (not bascule.get("pret") or bascule.get("modele") == "aucun"):
        sante = True
    if not sante:
        trouves.append(("vllm", "vllm", "critique", "Le moteur d'inférence ne répond plus",
                        f"Le moteur d'inférence (vLLM ou SGLang) ne répond plus (service : {actif}). Les questions passent par le cloud "
                        "si une clé est configurée. Journal : console, onglet Journaux, ou « journalctl -u vllm »."))

    # Routeur local et services annexes (second modele, documents, voix)
    try:
        with urllib.request.urlopen(ROUTEUR + "/sante", timeout=15) as r:
            services = json.load(r)
    except Exception:
        services = None
    if services is None:
        trouves.append(("routeur", "routeur", "critique", "Routeur local arrêté",
                        "Le routeur local (ia-routeur) ne répond plus : l'API distante et Open WebUI n'atteignent plus les modèles. "
                        "« sudo systemctl restart ia-routeur », journal : « journalctl -u ia-routeur »."))
    else:
        noms = {"second": ("vllm2", "Le second modèle"), "embeddings": ("ia-embeddings", "Le service d'embeddings (documents)"),
                "reranker": ("ia-reranker", "Le reranker (documents)"), "voix": ("ia-voix", "Le service de voix")}
        for cle, (unite, libelle) in noms.items():
            if services.get(cle) not in ("injoignable", "erreur") or (cle == "second" and bascule):
                continue
            # Demarrage recent (modele en cours de telechargement ou de chargement) : pas d'alerte
            if cle == "second":
                _, depuis = executer(["systemctl", "show", "-p", "ActiveEnterTimestamp", "--value", "vllm2"], 10)
                depuis = depuis.strip()
            else:
                _, depuis = executer(["docker", "inspect", "-f", "{{.State.StartedAt}}", unite], 10)
                depuis = depuis.strip()[:19].replace("T", " ")
            _, age = executer(["date", "-d", depuis or "now", "+%s"], 5)
            if age.strip().isdigit() and maintenant - int(age.strip()) < 45 * 60 and depuis:
                continue
            trouves.append((f"service_{cle}", "service", "alerte", f"{libelle} ne répond pas",
                            f"{libelle} ne répond plus. Console, onglet Optimisation (services) ou Modèle & inférence ; "
                            f"journal : « {'journalctl -u vllm2' if cle == 'second' else 'docker logs ' + unite} »."))

    # Sauvegarde automatique : echec, ou aucune reussite depuis plus d'un jour et demi
    sauv = lire_conf(f"{ETC}/sauvegarde-auto.conf")
    if sauv.get("IA_SAUV_AUTO") == "oui":
        try:
            with open(f"{ETAT_DIR}/sauvegarde-auto.json", encoding="utf-8") as f:
                e = json.load(f)
        except (OSError, ValueError):
            e = {}
        reussie = e.get("horodatage_reussite") or 0
        if e.get("ok") is False and not e.get("en_cours"):
            trouves.append(("sauvegarde", "sauvegarde", "alerte", "Sauvegarde automatique en échec",
                            f"La sauvegarde du {e.get('derniere', '?')} a échoué : {e.get('message', '?')} "
                            "Console, onglet Mises à jour, « Tester la destination »."))
        elif reussie and maintenant - reussie > 36 * 3600:
            trouves.append(("sauvegarde", "sauvegarde", "alerte", "Sauvegarde automatique en retard",
                            f"Aucune sauvegarde réussie depuis le {e.get('derniere_reussie', '?')} : la machine était-elle éteinte "
                            "à l'heure prévue ? Console, onglet Mises à jour."))

    # VPN actif mais interface absente : les appareils ne peuvent plus se connecter
    if lire_conf(f"{ETC}/station.conf").get("IA_VPN") == "oui":
        code, _ = executer(["ip", "link", "show", "wg-ia"], 10)
        if code:
            trouves.append(("vpn", "service", "alerte", "VPN arrêté",
                            "Le VPN est activé mais son interface n'est pas montée : les appareils ne peuvent plus se connecter. "
                            "« sudo systemctl restart wg-quick@wg-ia », journal : « journalctl -u wg-quick@wg-ia »."))

    # Cartes graphiques
    vllm_conf = lire_conf(f"{ETC}/vllm.conf")
    attendues = entier(vllm_conf.get("VLLM_TP"), 1)
    code, sortie = executer(["nvidia-smi", "--query-gpu=index,name,temperature.gpu", "--format=csv,noheader,nounits"], 20)
    if code:
        raison = ""
        try:
            with open(FLAG_REDEMARRAGE + ".pkgs", encoding="utf-8") as f:
                if "nvidia" in f.read().lower():
                    raison = " Le pilote vient d'être mis à jour : redémarrez la machine."
        except OSError:
            pass
        trouves.append(("gpu", "gpu", "critique", "Cartes graphiques inaccessibles",
                        "nvidia-smi ne répond plus : pilote déchargé ou carte en défaut." + raison))
    else:
        cartes = [l.split(", ") for l in sortie.strip().splitlines() if l.count(", ") >= 2]
        if len(cartes) < attendues:
            trouves.append(("gpu", "gpu", "critique", "Carte graphique manquante",
                            f"{len(cartes)} carte(s) visible(s) sur {attendues} attendue(s). "
                            "Vérifiez l'alimentation et le slot PCIe (console, tableau de bord)."))
        seuil = entier(conf.get("IA_ALERTES_TEMP_MAX"), 85)
        for idx, nom, temp in cartes:
            t = entier(temp, 0)
            deja = f"temperature:{idx}" in etat.get("problemes", {})
            if t >= seuil or (deja and t >= seuil - 5):   # hysteresis : retour a la normale 5 °C sous le seuil
                trouves.append((f"temperature:{idx}", "temperature", "alerte", f"GPU {idx} trop chaud ({t} °C)",
                                f"{nom} : {t} °C (seuil {seuil} °C). Vérifiez la ventilation du boîtier, "
                                "ou baissez la limite de puissance (console, onglet Optimisation)."))

    # Disque
    st = os.statvfs("/")
    libre = st.f_bavail * st.f_frsize
    pct = 100 * st.f_bavail / st.f_blocks if st.f_blocks else 100
    if pct < entier(conf.get("IA_ALERTES_DISQUE_MIN"), 10):
        trouves.append(("disque", "disque", "alerte", "Disque presque plein",
                        f"Il reste {libre / 1e9:.0f} Go ({pct:.0f} %). Supprimez des modèles inutilisés "
                        "(/opt/ia/huggingface) ou d'anciennes images Docker (docker image prune)."))

    # Sante des disques (SMART) : usure, reserve, erreurs, temperature (relue toutes les 30 minutes)
    _, sortie = executer([f"{BIN}/ia-disques", "etat", "--json", "--cache", "1800"], 120)
    try:
        smart = json.loads(sortie or "{}")
    except ValueError:
        smart = {}
    for d in smart.get("disques") or []:
        for p in d.get("problemes") or []:
            hausse = p.get("code", "").startswith("hausse_")
            trouves.append((f"smart:{d.get('serie') or d.get('disque')}:{p.get('code')}", "smart_hausse" if hausse else ("smart_info" if p.get("gravite") == "info" else "smart"),
                            p.get("gravite", "alerte"), f"Disque {d.get('disque')} : {p.get('texte')}",
                            f"{d.get('modele')} ({d.get('capacite_go')} Go, {d.get('disque')}) : {p.get('texte')}. "
                            + ("Sauvegardez dès maintenant (console, onglet Mises à jour) et prévoyez de remplacer le disque. "
                               if p.get("gravite") == "critique" else "")
                            + "Détail : « sudo ia-disques etat » ou console, onglet Tableau de bord."))
    # Certificat HTTPS reconnu (ia-certificat) : normalement renouvele 30 jours avant ; sous 10 jours, il a rate
    domaine = lire_conf(f"{ETC}/certificat.conf").get("IA_CERT_DOMAINE")
    if domaine and os.path.exists(f"{ETC}/public.crt"):
        code, sortie = executer(["openssl", "x509", "-in", f"{ETC}/public.crt", "-noout", "-checkend", str(10 * 86400)], 10)
        if code == 1 and "will expire" in sortie:
            trouves.append(("certificat", "certificat", "alerte", f"Certificat HTTPS de {domaine} bientôt expiré",
                            f"Le certificat reconnu de {domaine} expire dans moins de 10 jours : le renouvellement automatique a échoué. "
                            "Console, onglet Sécurité & alertes, « Renouveler maintenant », ou « sudo ia-certificat renouveler »."))

    # Prise en main a distance par Claude
    trouves += constats_claude(etat, maintenant)

    # Services d'IA-Station en echec
    _, sortie = executer(["systemctl", "list-units", "--failed", "--plain", "--no-legend"], 10)
    for ligne in sortie.splitlines():
        unite = ligne.split()[0] if ligne.split() else ""
        if UNITES.match(unite) and unite not in UNITES_IGNOREES:
            trouves.append((f"unite:{unite}", "unite", "alerte", f"Service en échec : {unite}",
                            f"Le service {unite} s'est arrêté en erreur. Détail : journalctl -u {unite}"))

    # Mises a jour du noyau et du pilote en attente (exclues des mises a jour automatiques de nuit)
    if maintenant - etat.get("apt_verifie", 0) > 6 * HEURE:
        _, sortie = executer(["apt", "list", "--upgradable"], 120)
        etat["apt_sensibles"] = sorted({l.split("/")[0] for l in sortie.splitlines()
                                        if re.match(r"^(linux-|nvidia-|libnvidia-)", l)})
        etat["apt_verifie"] = maintenant
    if etat.get("apt_sensibles"):
        p = etat["apt_sensibles"]
        trouves.append(("noyau", "noyau", "info", "Mises à jour du noyau ou du pilote en attente",
                        f"{len(p)} paquet(s) : {', '.join(p[:6])}{'…' if len(p) > 6 else ''}. Pour ne jamais casser "
                        "vLLM pendant la nuit, elles ne s'installent pas toutes seules : console, onglet Mises à jour, "
                        "« Système Ubuntu » (un point de retour est créé avant)."))

    # Onduleur (s'il est configure)
    try:
        with open(f"{NUT}/ups.conf", encoding="utf-8") as f:
            onduleur = "[onduleur]" in f.read()
    except OSError:
        onduleur = False
    if onduleur:
        code, sortie = executer(["upsc", "onduleur@localhost"], 10)
        v = dict(l.split(": ", 1) for l in sortie.splitlines() if ": " in l)
        statut = v.get("ups.status", "").split()
        if code or not v:
            trouves.append(("onduleur_com", "onduleur_com", "alerte", "Onduleur injoignable",
                            "La machine ne communique plus avec l'onduleur (câble USB ?) : elle ne s'arrêtera pas "
                            "proprement en cas de coupure de courant."))
        else:
            if "OB" in statut:
                delai = lire_conf(f"{ETC}/station.conf").get("IA_ONDULEUR_DELAI", "5")
                autonomie = entier(str(v.get("battery.runtime", "0")).split(".")[0], 0) // 60
                trouves.append(("onduleur", "onduleur", "critique", "Coupure de courant : machine sur batterie",
                                f"Batterie à {v.get('battery.charge', '?')} %, environ {autonomie} min d'autonomie"
                                + (" (BATTERIE FAIBLE)" if "LB" in statut else "") + ". "
                                + (f"Arrêt propre de la machine après {delai} min sur batterie si le courant ne revient pas."
                                   if delai != "0" else "Arrêt propre de la machine à la batterie faible.")))
            if "RB" in statut:
                trouves.append(("onduleur_batterie", "onduleur_batterie", "info", "Batterie de l'onduleur à remplacer",
                                "L'onduleur signale une batterie usée : son autonomie n'est plus garantie."))

    # Noyau du prochain demarrage sans module NVIDIA : cartes perdues au redemarrage suivant
    _, sortie = executer([f"{BIN}/ia-materiel", "noyau-gpu", "--json"], 30)
    try:
        noyau = json.loads(sortie)
    except ValueError:
        noyau = {}
    if noyau.get("ok") is False:
        trouves.append(("noyau_gpu", "noyau_gpu", "alerte", "Ne redémarrez pas : module NVIDIA manquant",
                        f"{noyau['texte']} Dans la console : « Installer le module NVIDIA » (ou « sudo ia-materiel reparer-noyau »)."))

    # Redemarrage en attente depuis plus d'un jour
    try:
        age = maintenant - os.stat(FLAG_REDEMARRAGE).st_mtime
        if age > 24 * HEURE:
            try:
                with open(FLAG_REDEMARRAGE + ".pkgs", encoding="utf-8") as f:
                    raisons = ", ".join(sorted({l.strip() for l in f if l.strip()})[:5])
            except OSError:
                raisons = ""
            trouves.append(("redemarrage", "redemarrage", "info", "Redémarrage en attente",
                            f"Un redémarrage est nécessaire depuis {int(age // (24 * HEURE))} jour(s)"
                            + (f" ({raisons})" if raisons else "") + ". Le nouveau noyau ou pilote n'est pas encore actif."))
    except OSError:
        pass
    return trouves


def evenements(etat):
    """Faits ponctuels (signales une seule fois) : (cle, valeur, gravite, titre, texte)."""
    faits = []
    try:
        with open(f"{ETAT_DIR}/maj-vllm.etat", encoding="utf-8") as f:
            texte = f.read().strip()
        if re.search(r"(?i)[EÉ]CHEC", texte):
            faits.append(("maj_vllm", texte, "alerte", "Mise à jour de vLLM ratée",
                          texte + ". vLLM continue avec sa version précédente si le retour a réussi."))
    except OSError:
        pass
    try:
        with open(f"{ETAT_DIR}/recette/derniere.json", encoding="utf-8") as f:
            r = json.load(f)
        if r.get("echec"):
            points = [f"- {l['verification']} : {l['detail']}" for l in r.get("lignes", []) if l.get("statut") == "ECHEC"]
            faits.append(("recette", r.get("date"), "alerte", f"Recette : {r['echec']} échec(s)",
                          f"Recette du {r.get('date')} : {r.get('ok')} OK, {r.get('attention')} attention, {r['echec']} échec(s).\n"
                          + "\n".join(points[:8])))
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return faits


def adresse_principale():
    _, sortie = executer(["ip", "-4", "route", "get", "1.1.1.1"], 5)
    m = re.search(r"\bsrc (\S+)", sortie)
    return m.group(1) if m else ""


def transitions(etat):
    """Changements d'etat annonces aux webhooks tout de suite (sans delai de confirmation) :
    moteur pret ou arrete, adresse IP changee."""
    try:
        with urllib.request.urlopen(urllib.request.Request(VLLM + "/health"), timeout=5) as r:
            pret = r.status == 200
    except Exception:
        pret = False
    avant = etat.get("moteur_pret")
    if avant is not None and pret != avant:
        modele = lire_conf(f"{ETC}/vllm.conf").get("VLLM_MODELE", "")
        if pret:
            webhook("moteur.pret", "Modèle prêt", f"{modele} est chargé et répond.", "retour", {"modele": modele})
        else:
            webhook("moteur.arret", "Modèle indisponible", f"{modele} ne répond plus (arrêt, redémarrage ou panne).",
                    "alerte", {"modele": modele})
    etat["moteur_pret"] = pret
    ip = adresse_principale()
    if ip and etat.get("adresse") and ip != etat["adresse"]:
        webhook("reseau.adresse", "Adresse IP changée", f"La machine est maintenant en {ip} (avant : {etat['adresse']}). "
                f"Console : https://{ip}:8443", "alerte", {"adresse": ip, "precedente": etat["adresse"]})
    if ip:
        etat["adresse"] = ip


def verifier():
    conf = lire_conf()
    etat = charger_etat()
    maintenant = time.time()
    problemes = etat.setdefault("problemes", {})
    vus = set()
    for ident, type_, gravite, titre, texte in constats(conf, etat):
        vus.add(ident)
        delai, rappel = REGLES[type_]
        p = problemes.setdefault(ident, {"depuis": maintenant, "envoye": 0, "type": type_})
        p.update(titre=titre, texte=texte, gravite=gravite, type=type_)
        if maintenant - p["depuis"] < delai:
            continue
        if not p["envoye"] or maintenant - p["envoye"] >= rappel:
            prefixe = "Toujours : " if p["envoye"] else ""
            envoyer(prefixe + titre, texte, gravite, conf, etat)
            p["envoye"] = maintenant
            p.setdefault("titre_envoye", titre)
    for ident in [i for i in problemes if i not in vus]:
        p = problemes.pop(ident)
        if p.get("envoye") and p.get("type") not in SANS_RETOUR:
            duree = int((maintenant - p["depuis"]) // 60)
            envoyer(f"Rétabli : {p.get('titre_envoye', p['titre'])}", f"Le problème a duré environ {duree} min.", "retour", conf, etat)
    deja = etat.setdefault("evenements", {})
    for cle, valeur, gravite, titre, texte in evenements(etat):
        if deja.get(cle) != valeur:
            if cle in deja:   # premier passage : on note l'existant sans alerter
                envoyer(titre, texte, gravite, conf, etat)
            deja[cle] = valeur
    for cle in ("maj_vllm", "recette"):
        deja.setdefault(cle, None)
    transitions(etat)
    etat["verifie"] = maintenant
    sauver_etat(etat)


def tester():
    conf = lire_conf()
    if not canaux(conf) and not webhooks_alertes():
        print("Aucun canal configuré : renseignez ntfy, Telegram ou l'e-mail dans la console (onglet Sécurité).")
        return 2
    etat = charger_etat()
    res = envoyer("message d'essai", "Les alertes fonctionnent : vous serez prévenu ici en cas de problème.",
                  "info", conf, etat, webhooks=False)
    sauver_etat(etat)
    for canal, r in res.items():
        print(f"  {canal:9} {'envoyé' if r == 'ok' else 'ÉCHEC : ' + r}")
    return 0 if all(r == "ok" for r in res.values()) else 1


def telegram_chat():
    jeton = lire_conf().get("IA_ALERTES_TELEGRAM_JETON")
    if not jeton:
        print("Enregistrez d'abord le jeton du robot Telegram.")
        return 2
    try:
        with urllib.request.urlopen(f"{TELEGRAM}/bot{jeton}/getUpdates", timeout=15) as r:
            maj = json.loads(r.read())
    except Exception as e:
        print(f"Telegram injoignable ou jeton refusé : {e}")
        return 1
    vus = {}
    for u in maj.get("result", []):
        chat = (u.get("message") or u.get("channel_post") or {}).get("chat") or {}
        if "id" in chat:
            vus[chat["id"]] = chat.get("title") or " ".join(filter(None, (chat.get("first_name"), chat.get("last_name")))) or chat.get("username", "")
    if not vus:
        print("Aucune conversation : envoyez d'abord un message à votre robot dans Telegram, puis recommencez.")
        return 1
    for i, nom in vus.items():
        print(f"{i}\t{nom}")
    return 0


def resume_etat():
    etat = charger_etat()
    conf = lire_conf()
    maintenant = time.time()
    actifs = [{"titre": p["titre"], "texte": p["texte"], "gravite": p["gravite"],
               "depuis": time.strftime("%Y-%m-%d %H:%M", time.localtime(p["depuis"])),
               "signale": bool(p.get("envoye"))} for p in etat.get("problemes", {}).values()]
    return {"canaux": canaux(conf) + (["webhook"] if webhooks_alertes() else []), "problemes": actifs, "historique": etat.get("historique", [])[:15],
            "verifie_il_y_a": int(maintenant - etat["verifie"]) if etat.get("verifie") else None}


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "verifier":
        verifier()
        return 0
    if cmd == "tester":
        return tester()
    if cmd == "envoyer" and len(sys.argv) >= 4:
        etat = charger_etat()
        res = envoyer(sys.argv[2], sys.argv[3], "alerte", None, etat)
        sauver_etat(etat)
        return 0 if res and all(r == "ok" for r in res.values()) else 1
    if cmd == "telegram-chat":
        return telegram_chat()
    if cmd == "etat":
        print(json.dumps(resume_etat(), ensure_ascii=False))
        return 0
    print(__doc__.strip())
    return 1


if __name__ == "__main__":
    sys.exit(main())
