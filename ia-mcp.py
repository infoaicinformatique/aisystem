#!/usr/bin/env python3
"""Outils MCP pour les modeles : vos fichiers, vos agendas et vos bases de donnees, en lecture seule
(sauf dossier ouvert en ecriture), depuis Open WebUI et, si vous l'ouvrez, depuis l'API distante.

  ia-mcp etat [--json]                         reglages, service, outils proposes
  ia-mcp appliquer                             (re)demarre le service et regle Open WebUI et l'API
  ia-mcp activer | desactiver                  puis appliquer
  ia-mcp ajouter dossier <nom> <chemin> [--ecriture]
  ia-mcp ajouter agenda <nom> <adresse .ics>   adresse secrete iCal (Google, Outlook, Nextcloud...)
  ia-mcp ajouter base <nom> <url>              sqlite:////chemin/base.db, postgresql://u:mdp@hote/base,
                                               mysql://u:mdp@hote/base (utilisateur en lecture seule conseille)
  ia-mcp ajouter externe <nom> <url> [--jeton J]   autre serveur MCP (HTTP), propose dans Open WebUI
  ia-mcp ajouter --json -                      meme chose, entree JSON lue sur l'entree standard
                                               ({"type": "base", "nom": ..., "url": ...}) : rien dans « ps »
  ia-mcp retirer <dossier|agenda|base|externe> <nom>
  ia-mcp distant oui|non                       https://<machine>/mcp avec une cle d'API (ia-api)
  ia-mcp tester                                appelle le service comme le ferait Open WebUI

Apres ajouter, retirer, activer, desactiver ou distant : « sudo ia-mcp appliquer » (la console le fait).
Reglages : /etc/ia/mcp.json (600). Le service (conteneur ia-mcp, 127.0.0.1:8300) n'a acces qu'aux
dossiers declares (montes en lecture seule sauf --ecriture) ; les bases sont ouvertes en lecture seule.
"""
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
import urllib.request
from urllib.parse import urlsplit

ETC = os.environ.get("IA_ETC", "/etc/ia")
ETAT_DIR = os.environ.get("IA_ETAT_DIR", "/var/lib/ia")
BIN = os.environ.get("IA_BIN", "/usr/local/bin")
LIB = os.environ.get("IA_LIB", "/usr/local/lib/ia")
CONF = f"{ETC}/mcp.json"
JETON = f"{ETC}/mcp.jeton"
STATION = f"{ETC}/station.conf"
CONF_CONTENEUR = f"{ETAT_DIR}/mcp/conteneur.json"
SERVEUR = f"{LIB}/ia-mcp-serveur.py"
DOSSIER_DEFAUT = "/srv/ia/documents"
PORT = 8300
URL = os.environ.get("IA_MCP_URL", f"http://127.0.0.1:{PORT}")
NOM_CONTENEUR = "ia-mcp"
TEST = os.environ.get("IA_MCP_TEST") == "1"
TYPES = ("dossier", "agenda", "base", "externe")
LISTES = {"dossier": "dossiers", "agenda": "agendas", "base": "bases", "externe": "externes"}
ID_WEBUI = "ia-station"          # connexion d'Open WebUI geree par IA-Station
PREFIXE_EXTERNE = "ia-externe-"
INTERDITS = ("/etc", "/root", "/boot", "/proc", "/sys", "/dev", "/run", "/usr", "/bin", "/sbin", "/lib",
             "/lib64", "/var/lib/docker", "/var/lib/ia", "/opt/ia", "/snap")

DOCKERFILE = """\
FROM python:3.12-slim
RUN pip install --no-cache-dir mcp==2.3.0 uvicorn==0.55.0 icalendar==7.3.2 recurring-ical-events==3.8.2 \\
    pypdf==7.2.0 python-docx==1.2.0 openpyxl==3.1.5 "psycopg[binary]==3.3.9" pymysql==1.2.4
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
"""
IMAGE = "ia-mcp:" + hashlib.sha256(DOCKERFILE.encode()).hexdigest()[:12]


class Erreur(Exception):
    pass


def dire(*a):
    print(*a, flush=True)


def executer(*cmd, check=True, timeout=600, entree=None):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, input=entree)
    if check and r.returncode:
        raise Erreur(f"{' '.join(cmd[:3])} : {(r.stderr or r.stdout).strip()[-600:]}")
    return r.stdout


def lire_conf_shell(chemin):
    conf = {}
    try:
        with open(chemin, encoding="utf-8") as f:
            for ligne in f:
                m = re.match(r'^\s*([A-Z_][A-Z0-9_]*)="?(.*?)"?\s*$', ligne)
                if m:
                    conf[m.group(1)] = m.group(2)
    except OSError:
        pass
    return conf


# ------------------------------------------------------------------------------ reglages
def defaut():
    return {"actif": True, "distant": False,
            "dossiers": [{"nom": "documents", "chemin": DOSSIER_DEFAUT, "ecriture": False}],
            "agendas": [], "bases": [], "externes": []}


def charger():
    try:
        with open(CONF, encoding="utf-8") as f:
            c = json.load(f)
    except FileNotFoundError:
        return defaut()
    except (OSError, ValueError) as e:
        raise Erreur(f"{CONF} illisible : {e}")
    for cle in LISTES.values():
        c.setdefault(cle, [])
    c.setdefault("actif", True)
    c.setdefault("distant", False)
    return c


def ecrire_secret(chemin, texte):
    os.makedirs(os.path.dirname(chemin), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(chemin), prefix=".mcp-")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(texte)
    os.chmod(tmp, 0o600)
    os.replace(tmp, chemin)


def sauver(c):
    ecrire_secret(CONF, json.dumps(c, ensure_ascii=False, indent=2) + "\n")


def jeton():
    try:
        with open(JETON, encoding="utf-8") as f:
            j = f.read().strip()
        if len(j) >= 32:
            return j
    except OSError:
        pass
    j = secrets.token_urlsafe(32)
    ecrire_secret(JETON, j + "\n")
    return j


def nom_valide(nom):
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", str(nom or "")):
        raise Erreur("Nom invalide : minuscules, chiffres, - et _ (32 au plus), par exemple « factures ».")
    return nom


def verifier_dossier(chemin):
    chemin = os.path.realpath(str(chemin or "").strip())
    if not chemin.startswith("/") or chemin == "/":
        raise Erreur("Chemin absolu attendu, par exemple /srv/partage ou /home/marie/Documents.")
    for x in INTERDITS:
        if chemin == x or chemin.startswith(x + "/"):
            raise Erreur(f"Dossier système refusé ({x}) : choisissez un dossier de données.")
        # Un dossier qui en contient un interdit (/var, /opt, /home/..) l'exposerait aussi
        if x.startswith(chemin + "/"):
            raise Erreur(f"Ce dossier contient un dossier système ({x}) : choisissez un dossier de données plus précis.")
    if not os.path.isdir(chemin) and not TEST:
        raise Erreur(f"Dossier introuvable : {chemin}")
    return chemin


def verifier_url_web(url, quoi):
    url = re.sub(r"^webcals?://", "https://", str(url or "").strip())
    u = urlsplit(url)
    if u.scheme not in ("http", "https") or not u.hostname or len(url) > 2000 or any(c.isspace() for c in url):
        raise Erreur(f"{quoi} : adresse http(s) attendue.")
    return url


def type_base(url):
    url = str(url or "").strip()
    if any(c.isspace() for c in url) or len(url) > 1000:
        raise Erreur("Adresse de base invalide.")
    if url.startswith("sqlite:///"):
        chemin = url[len("sqlite://"):]
        if not os.path.isfile(chemin) and not TEST:
            raise Erreur(f"Fichier SQLite introuvable : {chemin}")
        verifier_dossier(os.path.dirname(chemin))
        return "sqlite", "sqlite://" + os.path.realpath(chemin)
    u = urlsplit(url)
    if u.scheme in ("postgresql", "postgres") and u.hostname:
        return "postgresql", url.replace("postgres://", "postgresql://", 1)
    if u.scheme in ("mysql", "mariadb") and u.hostname:
        return "mysql", url
    raise Erreur("Adresse de base : sqlite:////chemin/base.db, postgresql://utilisateur:mdp@hote/base ou mysql://utilisateur:mdp@hote/base")


def ajouter(c, entree):
    t = entree.get("type")
    if t not in TYPES:
        raise Erreur(f"Type inconnu : {t} ({', '.join(TYPES)})")
    nom = nom_valide(entree.get("nom"))
    liste = c[LISTES[t]]
    if t == "dossier":
        e = {"nom": nom, "chemin": verifier_dossier(entree.get("chemin")), "ecriture": bool(entree.get("ecriture"))}
    elif t == "agenda":
        e = {"nom": nom, "url": verifier_url_web(entree.get("url"), "Agenda")}
    elif t == "base":
        typ, url = type_base(entree.get("url"))
        e = {"nom": nom, "type": typ, "url": url}
    else:
        e = {"nom": nom, "url": verifier_url_web(entree.get("url"), "Serveur MCP"), "jeton": str(entree.get("jeton") or "").strip()}
        if e["jeton"] and not re.fullmatch(r"[\x21-\x7e]{8,500}", e["jeton"]):
            raise Erreur("Jeton invalide.")
        if not e["jeton"]:
            ancien = next((x for x in liste if x["nom"] == nom), None)
            if ancien and ancien.get("url") == e["url"]:
                e["jeton"] = ancien.get("jeton", "")   # jeton deja enregistre garde
    c[LISTES[t]] = [x for x in liste if x["nom"] != nom] + [e]
    return e


def retirer(c, t, nom):
    if t not in TYPES:
        raise Erreur(f"Type inconnu : {t} ({', '.join(TYPES)})")
    avant = len(c[LISTES[t]])
    c[LISTES[t]] = [x for x in c[LISTES[t]] if x["nom"] != nom]
    if len(c[LISTES[t]]) == avant:
        raise Erreur(f"{t} « {nom} » introuvable.")


def masquer_url(url):
    """Adresse sans mot de passe ni partie secrete (affichage)."""
    u = urlsplit(url)
    if u.scheme == "sqlite":
        return url
    hote = (u.hostname or "") + (f":{u.port}" if u.port else "")
    if u.username:
        hote = f"{u.username}:•••@{hote}" if u.password else f"{u.username}@{hote}"
    chemin = u.path if u.scheme in ("postgresql", "mysql") else (u.path[:12] + "…" if len(u.path) > 12 else u.path)
    return f"{u.scheme}://{hote}{chemin}"


def public(c):
    return {"actif": c["actif"], "distant": c["distant"],
            "dossiers": c["dossiers"],
            "agendas": [{"nom": a["nom"], "url": masquer_url(a["url"])} for a in c["agendas"]],
            "bases": [{"nom": b["nom"], "type": b["type"], "url": masquer_url(b["url"])} for b in c["bases"]],
            "externes": [{"nom": e["nom"], "url": e["url"], "jeton": bool(e.get("jeton"))} for e in c["externes"]]}


# ------------------------------------------------------------------------------ service
def config_conteneur(c):
    """Copie pour le conteneur : sans les serveurs externes ; « localhost » des bases -> la machine."""
    bases = []
    for b in c["bases"]:
        url = b["url"]
        if b["type"] != "sqlite":
            url = re.sub(r"@(localhost|127\.0\.0\.1|\[::1\])([:/])", r"@host.docker.internal\2", url)
        bases.append({**b, "url": url})
    return {"dossiers": c["dossiers"], "agendas": c["agendas"], "bases": bases}


def options_docker(c):
    opts = ["--read-only", "--tmpfs", "/tmp:size=256m", "--cap-drop", "ALL", "--cap-add", "DAC_READ_SEARCH",
            "--security-opt", "no-new-privileges", "--memory", "2g", "--pids-limit", "256",
            "--add-host", "host.docker.internal:host-gateway",
            "-v", f"{CONF_CONTENEUR}:/config/mcp.json:ro", "-v", f"{SERVEUR}:/app/serveur.py:ro"]
    if any(d["ecriture"] for d in c["dossiers"]):
        opts += ["--cap-add", "DAC_OVERRIDE", "--cap-add", "CHOWN"]
    for d in c["dossiers"]:
        opts += ["-v", f"{d['chemin']}:/donnees/{d['nom']}:{'rw' if d['ecriture'] else 'ro'}"]
    for b in c["bases"]:
        if b["type"] == "sqlite":
            opts += ["-v", f"{os.path.dirname(b['url'][len('sqlite://'):])}:/bases/{b['nom']}:ro"]
    return opts


def etat_conteneur():
    return executer("docker", "inspect", "-f", "{{.State.Status}}", NOM_CONTENEUR, check=False).strip() or "absent"


def sain():
    try:
        with urllib.request.urlopen(f"{URL}/sante", timeout=3) as r:
            return r.status == 200
    except OSError:
        return False


def construire_image():
    if executer("docker", "image", "inspect", IMAGE, check=False).strip() not in ("", "[]"):
        return
    dire("Préparation du service (image d'environ 150 Mo, une seule fois)...")
    with tempfile.TemporaryDirectory() as d:
        with open(f"{d}/Dockerfile", "w") as f:
            f.write(DOCKERFILE)
        executer("docker", "build", "-q", "-t", IMAGE, d, timeout=1800)
    # anciennes images du service : inutiles
    for ligne in executer("docker", "images", "--format", "{{.Repository}}:{{.Tag}}", "ia-mcp", check=False).split():
        if ligne != IMAGE:
            executer("docker", "rmi", ligne, check=False)


def demarrer(c, j):
    construire_image()
    os.makedirs(os.path.dirname(CONF_CONTENEUR), exist_ok=True)
    ecrire_secret(CONF_CONTENEUR, json.dumps(config_conteneur(c), ensure_ascii=False))
    for d in c["dossiers"]:
        if d["chemin"] == DOSSIER_DEFAUT:
            os.makedirs(DOSSIER_DEFAUT, exist_ok=True)
        elif not os.path.isdir(d["chemin"]):
            raise Erreur(f"Dossier « {d['nom']} » introuvable : {d['chemin']}")
    opts = options_docker(c)
    with open(SERVEUR, "rb") as f:
        code = f.read()
    with open(CONF_CONTENEUR, "rb") as f:
        reglages = f.read()
    sig = hashlib.sha256(json.dumps([IMAGE, opts, j]).encode() + code + reglages).hexdigest()[:16]
    if etat_conteneur() == "running" and executer("docker", "inspect", "-f", '{{index .Config.Labels "ia.signature"}}',
                                                   NOM_CONTENEUR, check=False).strip() == sig and sain():
        dire("Service MCP déjà à jour.")
        return
    executer("docker", "rm", "-f", NOM_CONTENEUR, check=False)
    with tempfile.NamedTemporaryFile("w", dir=os.path.dirname(CONF_CONTENEUR), prefix=".env-", delete=False) as f:
        f.write(f"IA_MCP_JETON={j}\n")
        env = f.name
    try:
        executer("docker", "run", "-d", "--name", NOM_CONTENEUR, "--restart", "unless-stopped", "--label", f"ia.signature={sig}",
                 "-p", f"127.0.0.1:{PORT}:{PORT}", "--env-file", env, *opts, IMAGE, "python", "/app/serveur.py")
    finally:
        os.unlink(env)
    for _ in range(60):
        if sain():
            dire(f"Service MCP démarré ({URL}/mcp).")
            return
        if etat_conteneur() not in ("running", "created", "restarting"):
            break
        time.sleep(1)
    journal = executer("docker", "logs", "--tail", "15", NOM_CONTENEUR, check=False) or ""
    raise Erreur("Le service MCP ne démarre pas :\n" + journal)


def arreter():
    if etat_conteneur() != "absent":
        executer("docker", "rm", "-f", NOM_CONTENEUR, check=False)
        dire("Service MCP arrêté.")


# ------------------------------------------------------------------------------ Open WebUI
SCRIPT_WEBUI = r'''
import asyncio, json, os, sys
for f in (os.environ.get("WEBUI_SECRET_KEY_FILE") or ".webui_secret_key", "/app/backend/.webui_secret_key"):
    if not os.environ.get("WEBUI_SECRET_KEY") and os.path.isfile(f):
        os.environ["WEBUI_SECRET_KEY"] = open(f).read().strip()
from open_webui.models.config import Config
ia = json.loads(sys.stdin.read()); ids = set(sys.argv[1:])
async def main():
    connexions = await Config.get("tool_server.connections") or []
    gardees = [c for c in connexions if not any(str((c.get("info") or {}).get("id", "")).startswith(p) for p in ids)]
    await Config.upsert({"tool_server.connections": gardees + ia})
    print(json.dumps({"gardees": len(gardees), "ia": len(ia)}))
asyncio.run(main())
'''


def connexions_webui(c, j):
    if not c["actif"]:
        return []
    public_ = [{"principal_type": "user", "principal_id": "*", "permission": "read"}]
    resume = ", ".join(x for x in (
        "fichiers" if c["dossiers"] else "", "agendas" if c["agendas"] else "", "bases de données" if c["bases"] else "") if x)
    res = []
    if resume:
        res.append({"type": "mcp", "url": f"{URL}/mcp", "path": "", "auth_type": "bearer", "key": j,
                    "config": {"enable": True, "access_grants": public_},
                    "info": {"id": ID_WEBUI, "name": "IA-Station", "description": f"Vos {resume} (IA-Station)"}})
    for e in c["externes"]:
        res.append({"type": "mcp", "url": e["url"], "path": "", "auth_type": "bearer" if e.get("jeton") else "none",
                    "key": e.get("jeton", ""), "config": {"enable": True, "access_grants": public_},
                    "info": {"id": PREFIXE_EXTERNE + e["nom"], "name": e["nom"], "description": f"Serveur MCP {e['nom']}"}})
    return res


def regler_webui(c, j):
    if lire_conf_shell(STATION).get("IA_WEBUI", "oui") != "oui":
        return
    if executer("docker", "inspect", "-f", "{{.State.Status}}", "open-webui", check=False).strip() != "running":
        dire("Open WebUI n'est pas démarré : il sera réglé au prochain « ia-mcp appliquer ».")
        return
    connexions = connexions_webui(c, j)
    memo = f"{ETAT_DIR}/mcp/webui.sig"
    sig = hashlib.sha256(json.dumps(connexions, sort_keys=True).encode()).hexdigest()
    try:
        with open(memo) as f:
            if f.read().strip() == sig:
                return
    except OSError:
        pass
    sortie = executer("docker", "exec", "-i", "-w", "/app/backend", "open-webui", "python3", "-c", SCRIPT_WEBUI,
                      ID_WEBUI, PREFIXE_EXTERNE, check=False, timeout=120, entree=json.dumps(connexions))
    try:
        json.loads(sortie.strip().splitlines()[-1])
    except (ValueError, IndexError):
        dire("ATTENTION : Open WebUI n'a pas pu être réglé automatiquement (version différente ?).")
        dire(f"  À la main : Administration > Réglages > Outils externes, type MCP, URL {URL}/mcp,")
        dire(f"  authentification « Bearer », jeton : sudo cat {JETON}")
        return
    with open(memo, "w") as f:
        f.write(sig)
    executer("docker", "restart", "open-webui", check=False)
    if connexions:
        dire(f"Open WebUI réglé : {len(connexions)} serveur(s) d'outils. Dans une discussion : bouton « + », Outils.")
    else:
        dire("Open WebUI : outils MCP d'IA-Station retirés (vos autres serveurs d'outils sont gardés).")


def regler_api():
    """La passerelle nginx (ia-api) ajoute ou retire /mcp selon le reglage « distant »."""
    api = f"{BIN}/ia-api"
    if lire_conf_shell(STATION).get("IA_API", "oui") == "oui" and os.access(api, os.X_OK):
        r = subprocess.run([api, "appliquer"], capture_output=True, text=True, timeout=120)
        if r.returncode:
            dire("ATTENTION : passerelle de l'API non mise à jour : " + (r.stderr or r.stdout).strip()[-300:])


def appliquer():
    c = charger()
    if not os.path.exists(CONF):
        sauver(c)
    j = jeton()
    if c["actif"] and (c["dossiers"] or c["agendas"] or c["bases"]):
        demarrer(c, j)
    else:
        arreter()
    regler_webui(c, j)
    regler_api()
    if c["actif"] and c["distant"]:
        dire("Accès distant : https://<machine>/mcp avec une clé d'API (en-tête Authorization: Bearer <clé>).")


# ------------------------------------------------------------------------------ etat et test
def outils_proposes():
    """Liste des outils annoncés par le service (protocole MCP, comme Open WebUI)."""
    j = jeton()
    entetes = {"Authorization": f"Bearer {j}", "Content-Type": "application/json",
               "Accept": "application/json, text/event-stream"}

    def appel(corps, session=None):
        h = dict(entetes, **({"Mcp-Session-Id": session} if session else {}))
        req = urllib.request.Request(f"{URL}/mcp", data=json.dumps(corps).encode(), headers=h, method="POST")
        with urllib.request.urlopen(req, timeout=20) as r:
            texte = r.read().decode()
            return (json.loads(texte) if texte.strip() else {}), r.headers.get("Mcp-Session-Id")

    init, session = appel({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                           "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                      "clientInfo": {"name": "ia-mcp", "version": "1"}}})
    appel({"jsonrpc": "2.0", "method": "notifications/initialized"}, session)
    rep, _ = appel({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, session)
    return [t["name"] for t in rep.get("result", {}).get("tools", [])]


def etat():
    c = charger()
    e = public(c)
    e["service"] = etat_conteneur()
    e["pret"] = sain()
    e["outils"] = []
    if e["pret"]:
        try:
            e["outils"] = outils_proposes()
        except (OSError, ValueError, KeyError):
            pass
    e["url_locale"] = f"{URL}/mcp"
    e["webui"] = lire_conf_shell(STATION).get("IA_WEBUI", "oui") == "oui"
    return e


def afficher_etat(e):
    dire(f"Outils MCP : {'activés' if e['actif'] else 'désactivés'} ; service {e['service']}" + (" (prêt)" if e["pret"] else ""))
    dire(f"Accès distant (https://<machine>/mcp, clé d'API) : {'oui' if e['distant'] else 'non'}")
    for d in e["dossiers"]:
        dire(f"  dossier {d['nom']} : {d['chemin']} ({'lecture et écriture' if d['ecriture'] else 'lecture seule'})")
    for a in e["agendas"]:
        dire(f"  agenda {a['nom']} : {a['url']}")
    for b in e["bases"]:
        dire(f"  base {b['nom']} ({b['type']}) : {b['url']}")
    for x in e["externes"]:
        dire(f"  serveur externe {x['nom']} : {x['url']}" + (" (jeton)" if x["jeton"] else ""))
    if e["outils"]:
        dire("Outils proposés aux modèles : " + ", ".join(e["outils"]))


# ------------------------------------------------------------------------------ commandes
def main(argv):
    if not argv or argv[0] in ("-h", "--help", "aide"):
        print(__doc__.strip())
        return 0 if argv else 1
    cmd, args = argv[0], argv[1:]
    if os.geteuid() != 0 and not TEST and cmd not in ("aide",):
        raise Erreur("À lancer en root (sudo).")
    if cmd == "etat":
        e = etat()
        print(json.dumps(e, ensure_ascii=False)) if "--json" in args else afficher_etat(e)
        return 0
    if cmd == "appliquer":
        appliquer()
        return 0
    if cmd == "tester":
        if not sain():
            raise Erreur("Le service MCP ne répond pas (sudo ia-mcp appliquer, puis docker logs ia-mcp).")
        outils = outils_proposes()
        dire("Service MCP opérationnel : " + (", ".join(outils) or "aucun outil"))
        return 0
    c = charger()
    if cmd in ("activer", "desactiver"):
        c["actif"] = cmd == "activer"
    elif cmd == "distant":
        if not args or args[0] not in ("oui", "non"):
            raise Erreur("ia-mcp distant oui|non")
        c["distant"] = args[0] == "oui"
    elif cmd == "ajouter":
        if args[:2] == ["--json", "-"]:
            try:
                entree = json.loads(sys.stdin.read())
            except ValueError:
                raise Erreur("JSON invalide sur l'entrée standard.")
            if not isinstance(entree, dict):
                raise Erreur("Objet JSON attendu.")
        else:
            if len(args) < 3:
                raise Erreur("ia-mcp ajouter <dossier|agenda|base|externe> <nom> <chemin ou adresse> [--ecriture] [--jeton J]")
            entree = {"type": args[0], "nom": args[1]}
            entree["chemin" if args[0] == "dossier" else "url"] = args[2]
            entree["ecriture"] = "--ecriture" in args
            if "--jeton" in args:
                i = args.index("--jeton")
                entree["jeton"] = args[i + 1] if i + 1 < len(args) else ""
        e = ajouter(c, entree)
        dire(f"{entree['type']} « {e['nom']} » enregistré.")
    elif cmd == "retirer":
        if len(args) != 2:
            raise Erreur("ia-mcp retirer <dossier|agenda|base|externe> <nom>")
        retirer(c, args[0], args[1])
        dire(f"{args[0]} « {args[1]} » retiré.")
    else:
        raise Erreur(f"Commande inconnue : {cmd} (ia-mcp --help)")
    sauver(c)
    if sys.stdout.isatty():
        dire("Pour l'appliquer : sudo ia-mcp appliquer")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Erreur as e:
        print(f"Erreur : {e}", file=sys.stderr)
        sys.exit(1)
