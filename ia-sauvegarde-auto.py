#!/usr/bin/env python3
"""Sauvegarde automatique d'IA-Station, chaque nuit, hors de la machine.

  ia-sauvegarde-auto lancer            cree une sauvegarde chiffree et l'envoie a la destination
  ia-sauvegarde-auto tester            verifie que la destination est joignable et accessible en ecriture
  ia-sauvegarde-auto liste [--json]    sauvegardes presentes a la destination
  ia-sauvegarde-auto rapatrier <nom>   copie une sauvegarde de la destination vers la machine (pour la restaurer)
  ia-sauvegarde-auto appliquer         (re)programme l'heure de la sauvegarde nocturne
  ia-sauvegarde-auto etat [--json]     derniere sauvegarde, prochaine, destination

Destinations (rclone) : un dossier (disque USB, partage NAS monte), un serveur SFTP, un partage
SMB (NAS Synology, QNAP, Windows) ou un stockage S3 (AWS, Backblaze B2, Wasabi, Scaleway, OVH, MinIO).
Reglages : /etc/ia/sauvegarde-auto.conf (lisible par root seulement), via la console.
La sauvegarde est chiffree (AES-256) avec le mot de passe enregistre : gardez-le aussi ailleurs,
il est indispensable pour restaurer sur une autre machine.
Rotation a la destination : une sauvegarde par jour sur 7 jours, une par semaine sur 4 semaines,
une par mois sur 6 mois (reglable). Une alerte previent si la sauvegarde echoue ou n'a pas eu lieu.
"""
import datetime
import fcntl
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time

ETC = os.environ.get("IA_ETC", "/etc/ia")
ETAT = os.environ.get("IA_ETAT_DIR", "/var/lib/ia")
BIN = os.environ.get("IA_BIN", "/usr/local/bin")
CONF = f"{ETC}/sauvegarde-auto.conf"
SECRET = f"{ETC}/sauvegarde-auto.secret"
RCLONE_CONF = f"{ETC}/rclone.conf"
FICHIER_ETAT = f"{ETAT}/sauvegarde-auto.json"
LOCALES = os.environ.get("IA_SAUVEGARDES", f"{ETAT}/sauvegardes")
UNITES = os.environ.get("IA_SYSTEMD_DIR", "/etc/systemd/system")
MOTIF = re.compile(r"^ia-station-.+-(\d{8})-(\d{6})-auto\.sauvegarde$")
NOM = re.compile(r"^[A-Za-z0-9._-]{1,120}\.sauvegarde$")


def lire_conf(chemin=CONF):
    v = {}
    try:
        with open(chemin, encoding="utf-8") as f:
            for l in f:
                s = l.strip()
                if s and not s.startswith("#") and "=" in s:
                    k, x = s.split("=", 1)
                    v[k.strip()] = x.strip().strip('"')
    except OSError:
        pass
    return v


def rclone(*args, timeout=3600, entree=None):
    # Delais bornes : une destination injoignable doit echouer vite, pas reessayer pendant des heures
    r = subprocess.run(["rclone", "--config", RCLONE_CONF, "--contimeout", "30s", "--timeout", "10m",
                        "--low-level-retries", "3", *args], capture_output=True, text=True,
                       timeout=timeout, input=entree)
    return r.returncode, r.stdout, r.stderr.strip()


def expliquer(err):
    """Message d'erreur de rclone resume en une phrase comprehensible, avec le detail technique."""
    lignes = [re.sub(r"^\d{4}/\d\d/\d\d \d\d:\d\d:\d\d ", "", l).strip() for l in err.splitlines() if l.strip()]
    detail = next((l for l in reversed(lignes) if l.startswith(("Failed", "ERROR"))), lignes[-1] if lignes else "")
    causes = [("NoSuchBucket", "le bucket n'existe pas"),
              ("InvalidAccessKeyId", "clé d'accès S3 refusée"), ("SignatureDoesNotMatch", "secret S3 refusé"),
              ("AccessDenied", "accès refusé (droits de la clé ou du compte)"),
              ("connection refused", "destination injoignable (adresse ou port ?)"),
              ("no such host", "nom de serveur inconnu"), ("i/o timeout", "destination injoignable (délai dépassé)"),
              ("unable to authenticate", "identifiant ou mot de passe refusé"),
              ("logon failure", "identifiant ou mot de passe refusé"), ("permission denied", "écriture refusée (droits)"),
              ("no space left", "plus de place à la destination"), ("directory not found", "dossier introuvable")]
    texte = err.lower()
    cause = next((c for motif, c in causes if motif.lower() in texte), None)
    return f"{cause} ({detail[:200]})" if cause else detail[:300]


def obscur(mdp):
    r = subprocess.run(["rclone", "obscure", "-"], input=mdp, capture_output=True, text=True, timeout=30)
    if r.returncode:
        raise SystemExit("rclone indisponible (sudo apt install rclone).")
    return r.stdout.strip()


def ecrire_rclone(c):
    """Configuration rclone d'un seul « remote » nomme ia, regeneree depuis les reglages."""
    t = c.get("IA_SAUV_TYPE", "dossier")
    lignes = ["[ia]"]
    if t == "dossier":
        lignes += ["type = local"]
    elif t == "sftp":
        lignes += ["type = sftp", f"host = {c.get('IA_SAUV_HOTE', '')}", f"user = {c.get('IA_SAUV_UTILISATEUR', '')}",
                   f"port = {c.get('IA_SAUV_PORT') or 22}"]
        if c.get("IA_SAUV_MDP"):
            lignes.append(f"pass = {obscur(c['IA_SAUV_MDP'])}")
        lignes.append("shell_type = unix")
    elif t == "smb":
        lignes += ["type = smb", f"host = {c.get('IA_SAUV_HOTE', '')}", f"user = {c.get('IA_SAUV_UTILISATEUR', '')}",
                   f"port = {c.get('IA_SAUV_PORT') or 445}"]
        if c.get("IA_SAUV_MDP"):
            lignes.append(f"pass = {obscur(c['IA_SAUV_MDP'])}")
    elif t == "s3":
        lignes += ["type = s3", f"provider = {c.get('IA_SAUV_S3_FOURNISSEUR') or 'Other'}",
                   f"access_key_id = {c.get('IA_SAUV_S3_CLE', '')}", f"secret_access_key = {c.get('IA_SAUV_S3_SECRET', '')}"]
        if c.get("IA_SAUV_S3_POINT"):
            lignes.append(f"endpoint = {c['IA_SAUV_S3_POINT']}")
        if c.get("IA_SAUV_S3_REGION"):
            lignes.append(f"region = {c['IA_SAUV_S3_REGION']}")
        lignes.append("no_check_bucket = true")
    else:
        raise SystemExit(f"Type de destination inconnu : {t}")
    old = os.umask(0o077)
    try:
        with open(RCLONE_CONF + ".tmp", "w", encoding="utf-8") as f:
            f.write("# Genere par ia-sauvegarde-auto a partir de sauvegarde-auto.conf : ne pas modifier\n")
            f.write("\n".join(lignes) + "\n")
        os.replace(RCLONE_CONF + ".tmp", RCLONE_CONF)
    finally:
        os.umask(old)


def destination(c):
    chemin = c.get("IA_SAUV_CHEMIN", "").strip().strip("/") if c.get("IA_SAUV_TYPE") != "dossier" \
        else c.get("IA_SAUV_CHEMIN", "").rstrip("/")
    if not chemin:
        raise SystemExit("Destination incomplète : indiquez le dossier (ou le bucket S3, ou le partage SMB).")
    return f"ia:{chemin}"


def libelle(c):
    t = c.get("IA_SAUV_TYPE", "dossier")
    ch = c.get("IA_SAUV_CHEMIN", "")
    return {"dossier": f"dossier {ch}", "sftp": f"SFTP {c.get('IA_SAUV_UTILISATEUR', '')}@{c.get('IA_SAUV_HOTE', '')}:{ch}",
            "smb": f"SMB //{c.get('IA_SAUV_HOTE', '')}/{ch}", "s3": f"S3 {c.get('IA_SAUV_S3_POINT') or 'AWS'} : {ch}"}.get(t, t)


def verifier_dossier(c):
    """Un dossier local doit etre sur un autre disque que le systeme (cle USB, disque ou NAS monte) :
    sinon la sauvegarde ne protegerait de rien, et remplirait le disque du systeme si la cle est absente."""
    if c.get("IA_SAUV_TYPE", "dossier") != "dossier" or os.environ.get("IA_SAUV_TEST"):
        return
    chemin = c.get("IA_SAUV_CHEMIN", "")
    if not os.path.isabs(chemin):
        raise SystemExit("Dossier de destination : chemin absolu attendu (ex. /media/sauvegarde).")
    r = subprocess.run(["findmnt", "-n", "-o", "TARGET", "-T", chemin if os.path.exists(chemin) else os.path.dirname(chemin)],
                       capture_output=True, text=True)
    if r.stdout.strip() in ("/", ""):
        raise SystemExit(f"{chemin} est sur le disque du système (disque externe ou partage non monté ?) : "
                         "branchez et montez le disque, ou choisissez une autre destination.")


def ecrire_etat(**valeurs):
    etat = lire_etat()
    etat.update(valeurs)
    os.makedirs(ETAT, exist_ok=True)
    with open(FICHIER_ETAT + ".tmp", "w", encoding="utf-8") as f:
        json.dump(etat, f, ensure_ascii=False, indent=1)
    os.replace(FICHIER_ETAT + ".tmp", FICHIER_ETAT)


def lire_etat():
    try:
        with open(FICHIER_ETAT, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def webhook(evenement, titre, texte, gravite, donnees):
    outil = os.environ.get("IA_WEBHOOKS", "/usr/local/bin/ia-webhooks")
    if os.access(outil, os.X_OK):
        try:
            subprocess.run([outil, "emettre", evenement, titre, texte, "--gravite", gravite,
                            "--donnees", json.dumps(donnees, ensure_ascii=False)], timeout=15,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired):
            pass


def journal(texte):
    print(f"{time.strftime('%F %T')} {texte}", flush=True)


# ================================================================ rotation

def a_garder(noms, jours, semaines, mois, maintenant=None):
    """Grand-pere / pere / fils : la plus recente de chaque jour, de chaque semaine et de chaque mois."""
    maintenant = maintenant or datetime.datetime.now()
    dates = {}
    for n in noms:
        m = MOTIF.match(n)
        if m:
            dates[n] = datetime.datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S")
    gardes = set()
    for periode, nombre in (("jour", jours), ("semaine", semaines), ("mois", mois)):
        vus = []
        for n in sorted(dates, key=dates.get, reverse=True):
            d = dates[n]
            cle = {"jour": d.date(), "semaine": tuple(d.isocalendar()[:2]), "mois": (d.year, d.month)}[periode]
            if cle in vus:
                continue
            if len(vus) >= nombre:
                break
            vus.append(cle)
            gardes.add(n)
    return gardes, set(dates) - gardes


def liste_distante(c):
    code, sortie, err = rclone("lsjson", "--files-only", destination(c), timeout=300)
    if code:
        raise SystemExit(f"Destination inaccessible : {expliquer(err)}")
    res = []
    for f in json.loads(sortie or "[]"):
        if NOM.match(f["Name"]):
            res.append({"nom": f["Name"], "octets": f.get("Size", 0), "date": f.get("ModTime", "")[:16].replace("T", " ")})
    return sorted(res, key=lambda x: x["nom"], reverse=True)


# ================================================================ actions

def lancer():
    c = lire_conf()
    verrou = open(f"{ETAT}/.sauvegarde-auto.verrou", "w")
    try:
        fcntl.flock(verrou, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise SystemExit("Une sauvegarde automatique est déjà en cours.")
    debut = time.time()
    ecrire_etat(en_cours=True, debut=time.strftime("%Y-%m-%d %H:%M"))
    try:
        if not os.path.isfile(SECRET):
            raise SystemExit("Aucun mot de passe de chiffrement enregistré (console, onglet Mises à jour).")
        verifier_dossier(c)
        ecrire_rclone(c)
        dest = destination(c)
        journal(f"Sauvegarde vers {libelle(c)}")
        # ia-sauvegarde detruit le fichier du mot de passe apres lecture : on lui en donne une copie
        fd, copie = tempfile.mkstemp(dir=ETC, prefix=".sauv-")
        with os.fdopen(fd, "w", encoding="utf-8") as f, open(SECRET, encoding="utf-8") as s:
            f.write(s.read())
        args = [f"{BIN}/ia-sauvegarde", "creer", "--mot-de-passe-fichier", copie, "--libelle", "auto"]
        if c.get("IA_SAUV_CONVERSATIONS", "oui") != "oui":
            args.append("--sans-conversations")
        r = subprocess.run(args, capture_output=True, text=True, timeout=7200)
        if os.path.exists(copie):
            os.remove(copie)
        noms = re.findall(r"Sauvegarde créée : (\S+\.sauvegarde)", r.stdout)
        if r.returncode or not noms:
            raise SystemExit(f"Création impossible : {(r.stderr or r.stdout).strip()[-400:]}")
        nom = noms[0]
        local = f"{LOCALES}/{nom}"
        taille = os.path.getsize(local)
        journal(f"Envoi de {nom} ({taille / 1e6:.1f} Mo)")
        code, _, err = rclone("copyto", "--retries", "3", local, f"{dest}/{nom}")
        if code:
            raise SystemExit(f"Envoi impossible : {expliquer(err)}")
        distants = {f["nom"]: f["octets"] for f in liste_distante(c)}
        if distants.get(nom) != taille:
            raise SystemExit("La sauvegarde envoyée n'a pas la bonne taille à la destination : envoi incomplet.")
        # Rotation limitee aux sauvegardes de cette machine : une destination partagee par plusieurs
        # stations ne voit jamais l'une effacer celles d'une autre
        de_la_machine = re.compile(rf"^ia-station-{re.escape(socket.gethostname())}-\d{{8}}-\d{{6}}-auto\.sauvegarde$")
        gardes, a_supprimer = a_garder([n for n in distants if de_la_machine.match(n)], int(c.get("IA_SAUV_JOURS") or 7), int(c.get("IA_SAUV_SEMAINES") or 4),
                                       int(c.get("IA_SAUV_MOIS") or 6))
        for n in sorted(a_supprimer):
            rclone("deletefile", f"{dest}/{n}", timeout=300)
        # Sur la machine, seule la derniere sauvegarde automatique est gardee (restauration rapide)
        for f in os.listdir(LOCALES):
            if MOTIF.match(f) and f != nom:
                os.remove(f"{LOCALES}/{f}")
        message = (f"{nom} envoyée vers {libelle(c)} ({taille / 1e6:.1f} Mo, {time.time() - debut:.0f} s) ; "
                   f"{len(gardes)} sauvegarde(s) conservée(s) à la destination.")
        ecrire_etat(en_cours=False, ok=True, derniere=time.strftime("%Y-%m-%d %H:%M"), derniere_reussie=time.strftime("%Y-%m-%d %H:%M"),
                    horodatage_reussite=int(time.time()), message=message, nom=nom, octets=taille,
                    conservees=len(gardes), destination=libelle(c))
        journal(message)
        webhook("sauvegarde.reussie", "Sauvegarde envoyée", message, "info",
                {"nom": nom, "octets": taille, "destination": libelle(c)})
        return 0
    except SystemExit as e:
        ecrire_etat(en_cours=False, ok=False, derniere=time.strftime("%Y-%m-%d %H:%M"), message=str(e.code),
                    destination=libelle(c))
        webhook("sauvegarde.echec", "Sauvegarde en échec", str(e.code), "alerte", {"destination": libelle(c)})
        raise
    except Exception as e:   # erreur imprevue : elle doit apparaitre dans l'etat (alerte)
        ecrire_etat(en_cours=False, ok=False, derniere=time.strftime("%Y-%m-%d %H:%M"), message=f"Erreur : {e}",
                    destination=libelle(c))
        webhook("sauvegarde.echec", "Sauvegarde en échec", f"Erreur : {e}", "alerte", {"destination": libelle(c)})
        raise


def tester():
    c = lire_conf()
    verifier_dossier(c)
    ecrire_rclone(c)
    dest = destination(c)
    essai = f"{dest}/.ia-station-essai-{int(time.time())}"
    code, _, err = rclone("rcat", essai, timeout=120, entree="essai d'ecriture d'IA-Station\n")
    if code and "NoSuchBucket" in err and c.get("IA_SAUV_TYPE") == "s3":
        # Bucket absent : on le cree (si la cle en a le droit), puis on reessaie
        seau = destination(c).split(":", 1)[1].split("/")[0]
        rclone("mkdir", f"ia:{seau}", "--s3-no-check-bucket=false", timeout=120)
        code, _, err = rclone("rcat", essai, timeout=120, entree="essai d'ecriture d'IA-Station\n")
    if code:
        raise SystemExit(f"Écriture impossible vers {libelle(c)} : {expliquer(err)}")
    rclone("deletefile", essai, timeout=120)
    n = len(liste_distante(c))
    print(f"Destination joignable et accessible en écriture : {libelle(c)} ({n} sauvegarde(s) présente(s)).")
    return 0


def rapatrier(nom):
    if not NOM.match(nom):
        raise SystemExit("Nom de sauvegarde invalide.")
    c = lire_conf()
    ecrire_rclone(c)
    os.makedirs(LOCALES, mode=0o700, exist_ok=True)
    code, _, err = rclone("copyto", f"{destination(c)}/{nom}", f"{LOCALES}/{nom}")
    if code:
        raise SystemExit(f"Rapatriement impossible : {expliquer(err)}")
    os.chmod(f"{LOCALES}/{nom}", 0o600)
    print(f"Sauvegarde rapatriée sur la machine : {nom}. Choisissez-la dans la liste pour la restaurer.")
    return 0


def appliquer():
    c = lire_conf()
    actif = c.get("IA_SAUV_AUTO", "non") == "oui"
    heure = c.get("IA_SAUV_HEURE", "03:15")
    if not re.fullmatch(r"[0-2]\d:[0-5]\d", heure):
        raise SystemExit("Heure invalide (HH:MM).")
    if actif:
        ecrire_rclone(c)
    with open(f"{UNITES}/ia-sauvegarde-auto.timer", "w", encoding="utf-8") as f:
        f.write(f"""[Unit]
Description=IA-Station : sauvegarde automatique hors de la machine

[Timer]
OnCalendar=*-*-* {heure}:00
RandomizedDelaySec=5min
Persistent=true

[Install]
WantedBy=timers.target
""")
    if os.environ.get("IA_SAUV_TEST"):
        return 0
    subprocess.run(["systemctl", "daemon-reload"], capture_output=True)
    subprocess.run(["systemctl", "enable" if actif else "disable", "--now", "ia-sauvegarde-auto.timer"], capture_output=True)
    print(f"Sauvegarde automatique {'programmée chaque nuit à ' + heure if actif else 'désactivée'}.")
    return 0


def etat(en_json):
    c = lire_conf()
    e = lire_etat()
    e.update({"active": c.get("IA_SAUV_AUTO", "non") == "oui", "mot_de_passe": os.path.isfile(SECRET),
              "destination": libelle(c) if c.get("IA_SAUV_CHEMIN") else None, "heure": c.get("IA_SAUV_HEURE", "03:15")})
    prochaine = subprocess.run(["systemctl", "show", "ia-sauvegarde-auto.timer", "-p", "NextElapseUSecRealtime", "--value"],
                               capture_output=True, text=True).stdout.strip()
    e["prochaine"] = prochaine if e["active"] and prochaine else None
    if en_json:
        print(json.dumps(e, ensure_ascii=False))
    else:
        print(f"Sauvegarde automatique : {'active' if e['active'] else 'désactivée'}"
              + (f", chaque nuit à {e['heure']} vers {e['destination']}" if e["active"] else ""))
        if e.get("derniere"):
            print(f"Dernière : {e['derniere']} : {'réussie' if e.get('ok') else 'ÉCHEC'} : {e.get('message', '')}")
    return 0


def main():
    a = sys.argv[1:]
    try:
        if a[:1] == ["etat"]:
            return etat("--json" in a)
        if os.geteuid() != 0 and not os.environ.get("IA_SAUV_TEST"):
            raise SystemExit("Lancez avec sudo.")
        if a[:1] == ["lancer"]:
            return lancer()
        if a[:1] == ["tester"]:
            return tester()
        if a[:1] == ["liste"]:
            l = liste_distante(lire_conf()) if (ecrire_rclone(lire_conf()) or True) else []
            if "--json" in a:
                print(json.dumps(l, ensure_ascii=False))
            else:
                for s in l:
                    print(f"{s['date']}  {s['octets'] / 1e6:8.1f} Mo  {s['nom']}")
            return 0
        if a[:1] == ["rapatrier"] and len(a) == 2:
            return rapatrier(a[1])
        if a[:1] == ["appliquer"]:
            return appliquer()
        print(__doc__.strip())
        return 1
    except SystemExit as e:
        if isinstance(e.code, str):
            print(e.code, file=sys.stderr)
            return 1
        raise
    except subprocess.TimeoutExpired:
        print("La destination ne répond pas (délai dépassé).", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
