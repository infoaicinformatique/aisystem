#!/usr/bin/env python3
"""n8n sur IA-Station : automatisations (import des Excel dans la base, ingestion des documents,
alertes), a cote de la base de donnees (ia-base) et des modeles de la station.

  ia-n8n etat [--json]     n8n demarre ou non, version, adresse
  ia-n8n activer           installe et demarre n8n (IA_N8N=oui) ; premier acces : creation du compte
                           proprietaire dans le navigateur
  ia-n8n desactiver        arrete n8n (workflows et identifiants gardes)
  ia-n8n appliquer         remet n8n en conformite avec /etc/ia/station.conf
  ia-n8n maj               met a jour l'image de n8n puis redemarre

Acces : https://<machine>:5678 (certificat de la console), depuis les reseaux autorises par le pare-feu.
n8n tourne sur le reseau de la machine : il joint la base en local (hote 127.0.0.1, port 5432, base ia,
compte ia_ecriture, sans SSL : voir « sudo ia-base identifiants ») et les modeles par le routeur
(http://127.0.0.1:8100/v1, compatible OpenAI). Donnees : /opt/ia/n8n (workflows, identifiants chiffres
avec la cle de /etc/ia/n8n.secret), incluses dans la sauvegarde de la station.
"""
import json
import os
import secrets
import shutil
import subprocess
import sys
import time

ETC = os.environ.get("IA_ETC", "/etc/ia")
STATION = os.path.join(ETC, "station.conf")
BIN = os.environ.get("IA_BIN", "/usr/local/bin")
SECRET = os.path.join(ETC, "n8n.secret")
TLS = os.path.join(ETC, "n8n-tls")
DONNEES = os.environ.get("IA_N8N_DONNEES", "/opt/ia/n8n")
TEST = bool(os.environ.get("IA_TEST"))

IMAGE = os.environ.get("IA_IMAGE_N8N", "docker.n8n.io/n8nio/n8n:latest")
CONTENEUR = "ia-n8n"
UID_NODE = 1000              # utilisateur « node » de l'image


class Erreur(Exception):
    pass


def dire(*m):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *m, flush=True)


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
    if os.path.exists(chemin):
        shutil.copymode(chemin, tmp)
    os.replace(tmp, chemin)


def reglages():
    s = lire_conf(STATION)
    port = s.get("IA_N8N_PORT", "5678")
    return {"actif": s.get("IA_N8N", "non") == "oui", "port": int(port) if port.isdigit() else 5678,
            "adresse": s.get("IA_N8N_ADRESSE", ""), "parefeu": s.get("IA_PAREFEU", "oui") == "oui"}


def executer(*cmd, check=True, timeout=600):
    if TEST:
        print("[test]", " ".join(cmd), flush=True)
        return ""
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if check and r.returncode:
        raise Erreur(f"{os.path.basename(cmd[0])} : {(r.stderr or r.stdout).strip()[-800:] or 'echec'}")
    return r.stdout


def racine():
    if os.geteuid() != 0 and not TEST:
        raise Erreur("A lancer avec sudo.")


def etat_conteneur():
    if TEST:
        return os.environ.get("IA_TEST_N8N_ETAT", "")
    r = subprocess.run(["docker", "inspect", "-f", "{{.State.Status}}", CONTENEUR], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else ""


def adresse_machine(r):
    """Nom ou adresse sous lesquels on joint la station (liens des webhooks, retour apres connexion)."""
    if r["adresse"]:
        return r["adresse"]
    ips = subprocess.run(["hostname", "-I"], capture_output=True, text=True).stdout.split() if not TEST else []
    return next((ip for ip in ips if not ip.startswith(("172.17.", "172.18.", "10.88."))), ips[0] if ips else "localhost")


def cle():
    """Cle de chiffrement des identifiants enregistres dans n8n : creee une fois, a ne jamais perdre."""
    c = lire_conf(SECRET)
    if not c.get("N8N_ENCRYPTION_KEY"):
        # Sans guillemets : le fichier est lu tel quel par « docker run --env-file »
        ancien = os.umask(0o077)
        try:
            with open(SECRET, "w") as f:
                f.write(f"N8N_ENCRYPTION_KEY={secrets.token_hex(32)}\n")
        finally:
            os.umask(ancien)
        c = lire_conf(SECRET)
    os.chmod(SECRET, 0o600)
    return c["N8N_ENCRYPTION_KEY"]


def certificat():
    os.makedirs(TLS, mode=0o700, exist_ok=True)
    for src, dst in ((f"{ETC}/console.crt", "n8n.crt"), (f"{ETC}/console.key", "n8n.key")):
        if not os.path.exists(src):
            raise Erreur(f"Certificat introuvable ({src}).")
        shutil.copyfile(src, os.path.join(TLS, dst))
        os.chmod(os.path.join(TLS, dst), 0o600)
        if not TEST:
            os.chown(os.path.join(TLS, dst), UID_NODE, 0)
    if not TEST:
        os.chown(TLS, UID_NODE, 0)


def lancer_conteneur(r):
    os.makedirs(DONNEES, exist_ok=True)
    if not TEST:
        for racine_, dossiers, fichiers in os.walk(DONNEES):
            for x in [racine_] + [os.path.join(racine_, d) for d in dossiers] + [os.path.join(racine_, f) for f in fichiers]:
                try:
                    os.lchown(x, UID_NODE, UID_NODE)
                except OSError:
                    pass
    hote = adresse_machine(r)
    executer("docker", "rm", "-f", CONTENEUR, check=False)
    env = {
        "N8N_PORT": str(r["port"]), "N8N_PROTOCOL": "https", "N8N_HOST": hote,
        "N8N_SSL_CERT": "/certs/n8n.crt", "N8N_SSL_KEY": "/certs/n8n.key",
        "WEBHOOK_URL": f"https://{hote}:{r['port']}/", "N8N_EDITOR_BASE_URL": f"https://{hote}:{r['port']}/",
        "GENERIC_TIMEZONE": "Europe/Paris", "TZ": "Europe/Paris",
        "N8N_RUNNERS_ENABLED": "true",
        "N8N_ENFORCE_SETTINGS_FILE_PERMISSIONS": "true",
        # Pas d'envoi de statistiques d'usage ni de verification de version vers l'exterieur
        "N8N_DIAGNOSTICS_ENABLED": "false", "N8N_VERSION_NOTIFICATIONS_ENABLED": "false",
        "N8N_PERSONALIZATION_ENABLED": "false",
        # Historique des executions : 30 jours
        "EXECUTIONS_DATA_PRUNE": "true", "EXECUTIONS_DATA_MAX_AGE": "720",
        "NO_PROXY": "127.0.0.1,localhost",
    }
    args = []
    for k, v in env.items():
        args += ["-e", f"{k}={v}"]
    # Cle de chiffrement par fichier (jamais en clair dans « docker inspect »)
    executer("docker", "run", "-d", "--name", CONTENEUR, "--restart", "unless-stopped", "--network", "host",
             *args, "--env-file", SECRET,
             "-v", f"{DONNEES}:/home/node/.n8n", "-v", f"{TLS}:/certs:ro", IMAGE)


def attendre_pret(r, limite=300):
    if TEST:
        return
    import ssl
    import urllib.request
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    fin = time.time() + limite
    while time.time() < fin:
        try:
            with urllib.request.urlopen(f"https://127.0.0.1:{r['port']}/healthz", timeout=5, context=ctx) as rep:
                if rep.status == 200:
                    return
        except OSError:
            pass
        if etat_conteneur() not in ("running", "restarting", "created"):
            break
        time.sleep(3)
    journal = subprocess.run(["docker", "logs", "--tail", "25", CONTENEUR], capture_output=True, text=True)
    raise Erreur("n8n ne demarre pas :\n" + (journal.stdout + journal.stderr).strip()[-1500:])


def parefeu(r):
    if r["parefeu"] and os.path.exists(f"{BIN}/ia-parefeu") and not TEST:
        p = subprocess.run([f"{BIN}/ia-parefeu", "appliquer"], capture_output=True, text=True)
        if p.returncode:
            dire("ATTENTION : pare-feu non mis a jour : " + (p.stderr or p.stdout).strip()[-300:])


def appliquer(args=None, tirer=False):
    racine()
    r = reglages()
    if not r["actif"]:
        if etat_conteneur():
            executer("docker", "stop", "-t", "30", CONTENEUR, check=False)
            executer("docker", "rm", CONTENEUR, check=False)
        parefeu(r)
        dire(f"n8n arrete (workflows et identifiants gardes dans {DONNEES}).")
        return 0
    cle()
    certificat()
    if tirer or (not TEST and subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True).returncode):
        dire(f"Telechargement de {IMAGE}...")
        executer("docker", "pull", "-q", IMAGE, timeout=1800)
    dire("Demarrage de n8n...")
    lancer_conteneur(r)
    attendre_pret(r)
    parefeu(r)
    dire(f"OK : n8n pret sur https://{adresse_machine(r)}:{r['port']}/ "
         "(premier acces : creez le compte proprietaire).")
    return 0


def activer(args):
    racine()
    fixer(STATION, {"IA_N8N": "oui"})
    return appliquer()


def desactiver(args):
    racine()
    fixer(STATION, {"IA_N8N": "non"})
    return appliquer()


def maj(args):
    racine()
    if not reglages()["actif"]:
        raise Erreur("n8n n'est pas active (ia-n8n activer).")
    return appliquer(tirer=True)


def etat(args):
    r = reglages()
    e = {"actif": r["actif"], "conteneur": etat_conteneur(), "port": r["port"], "image": IMAGE}
    if e["conteneur"] and not TEST:
        v = subprocess.run(["docker", "exec", CONTENEUR, "n8n", "--version"], capture_output=True, text=True, timeout=60)
        e["version"] = v.stdout.strip().splitlines()[-1] if v.returncode == 0 and v.stdout.strip() else None
    e["adresse"] = f"https://{adresse_machine(r)}:{r['port']}/"
    if "--json" in args:
        print(json.dumps(e, ensure_ascii=False))
        return 0
    if not r["actif"]:
        print("n8n : desactive (sudo ia-n8n activer).")
        return 0
    print(f"n8n {e.get('version') or ''} : {'demarre' if e['conteneur'] == 'running' else e['conteneur'] or 'absent'}, "
          f"{e['adresse']}")
    return 0


COMMANDES = {"etat": etat, "activer": activer, "desactiver": desactiver, "appliquer": appliquer, "maj": maj}


def main():
    if len(sys.argv) < 2 or sys.argv[1] not in COMMANDES:
        print(__doc__.strip())
        return 1
    try:
        return COMMANDES[sys.argv[1]](sys.argv[2:]) or 0
    except Erreur as e:
        print(f"ERREUR : {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
