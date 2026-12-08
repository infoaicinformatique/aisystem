#!/usr/bin/env python3
"""Sauvegarde chiffree de la configuration d'IA-Station, restaurable sur une nouvelle installation.

  ia-sauvegarde creer [--sans-conversations] [--libelle auto]   cree une sauvegarde (mot de passe demande)
  ia-sauvegarde liste [--json]                     sauvegardes presentes sur la machine
  ia-sauvegarde restaurer <fichier> [--sans-conversations]
  ia-sauvegarde supprimer <nom>

Contenu : tous les reglages (/etc/ia : vLLM, console, cles de l'API, pare-feu, alertes, Grafana,
certificat), la cle Anthropic de la commande « ia », les mesures et recettes, la derniere copie de la
base de donnees (ia-base), les workflows n8n, les conversations
et documents d'Open WebUI, les tableaux et comptes Grafana. Pas les modeles (ils se
retelechargent) ni l'historique des statistiques.

Chiffrement AES-256 (openssl, cle derivee du mot de passe par PBKDF2) : sans le mot de passe, la
sauvegarde est illisible ; il n'est conserve nulle part. Fichiers : /var/lib/ia/sauvegardes
(10 dernieres gardees) ; telechargez-les depuis la console pour les garder hors de la machine.

La restauration fait d'abord une sauvegarde de l'etat actuel (meme mot de passe), garde ce qui
depend de la machine (image vLLM, nombre de cartes, utilisateur), refuse un pare-feu qui
couperait votre acces, puis reapplique tout et redemarre les services concernes.
"""
import getpass
import glob
import json
import os
import pwd
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time

ETC = os.environ.get("IA_ETC", "/etc/ia")
ETAT = os.environ.get("IA_ETAT_DIR", "/var/lib/ia")
BIN = os.environ.get("IA_BIN", "/usr/local/bin")
DOSSIER = os.environ.get("IA_SAUVEGARDES", f"{ETAT}/sauvegardes")
DONNEES = os.environ.get("IA_STATS_DONNEES", "/opt/ia")
WEBUI = os.environ.get("IA_WEBUI_DONNEES")   # sinon : volume Docker « open-webui »
GARDER = 10
VERSION = 1
SUFFIXE = ".sauvegarde"
NOM = re.compile(r"^[A-Za-z0-9._-]{1,120}\.sauvegarde$")
# Reglages propres a la machine : jamais remplaces par ceux d'une sauvegarde
PROPRES_VLLM = ("VLLM_IMAGE", "VLLM_IMAGE_PRECEDENTE", "VLLM_TP")
PROPRES_STATION = ("IA_UTILISATEUR",)
# Place des modeles sur les cartes (deux modeles, images) : celle de la machine, pas celle de la
# sauvegarde (sinon « device=0 » d'une sauvegarde irait avec 2 cartes ici, et le moteur ne demarrerait plus)
PLACE_VLLM = ("VLLM_GPUS", "VLLM_TP_AVANT", "VLLM_REPARTITION_AVANT", "VLLM_KV_RAM_AVANT", "VLLM_IMAGES_AVANT",
              "VLLM_VEILLE", "VLLM_GPU_MEM")
PLACE_STATION = ("IA_DEUX_MODELES", "IA_DEUX_MODELES_MODE", "IA_IMAGES", "IA_IMAGES_PLACE")
LORA = os.environ.get("IA_LORA_ADAPTATEURS", "/opt/ia/lora/adaptateurs")
COPIES_BASE = os.environ.get("IA_BASE_COPIES", "/var/lib/ia/base")
N8N = os.environ.get("IA_N8N_DONNEES", "/opt/ia/n8n")
CLES_PAREFEU = ("IA_PAREFEU", "IA_PAREFEU_RESEAUX", "IA_PAREFEU_API_PARTOUT")


def lire_conf(chemin):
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


def fixer_conf(chemin, valeurs):
    """Remplace des cles dans un fichier KEY="valeur" (commentaires et ordre conserves)."""
    try:
        with open(chemin, encoding="utf-8") as f:
            lignes = f.read().splitlines()
    except OSError:
        lignes = []
    restantes = dict(valeurs)
    for i, l in enumerate(lignes):
        k = l.split("=", 1)[0].strip() if "=" in l and not l.lstrip().startswith("#") else None
        if k in restantes:
            lignes[i] = f'{k}="{restantes.pop(k)}"'
    lignes += [f'{k}="{v}"' for k, v in restantes.items()]
    with open(chemin, "w", encoding="utf-8") as f:
        f.write("\n".join(lignes) + "\n")


def lancer(cmd, **kw):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=kw.pop("timeout", 300), **kw)
    except (OSError, subprocess.TimeoutExpired) as e:
        return subprocess.CompletedProcess(cmd, 1, "", str(e))


def utilisateur():
    nom = lire_conf(f"{ETC}/station.conf").get("IA_UTILISATEUR") or "root"
    try:
        return pwd.getpwnam(nom)
    except KeyError:
        return pwd.getpwnam("root")


def volume_webui():
    if WEBUI:
        return WEBUI
    r = lancer(["docker", "volume", "inspect", "open-webui", "--format", "{{.Mountpoint}}"], timeout=20)
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None


def copier_arbre(source, cible, exclure=()):
    """Copie un dossier ; les bases SQLite sont copiees par l'API de sauvegarde (coherentes en marche)."""
    for racine, dossiers, fichiers in os.walk(source):
        rel = os.path.relpath(racine, source)
        dossiers[:] = [d for d in dossiers if os.path.normpath(os.path.join(rel, d)) not in exclure]
        os.makedirs(os.path.join(cible, rel), exist_ok=True)
        for f in fichiers:
            src, dst = os.path.join(racine, f), os.path.join(cible, rel, f)
            if os.path.islink(src) or not os.path.isfile(src):
                continue
            if f.endswith((".db", ".sqlite", ".sqlite3")):
                try:
                    with sqlite3.connect(f"file:{src}?mode=ro", uri=True) as a, sqlite3.connect(dst) as b:
                        a.backup(b)
                    shutil.copystat(src, dst)
                    continue
                except sqlite3.Error:
                    pass
            if f.endswith(("-wal", "-shm", "-journal")):
                continue
            shutil.copy2(src, dst)


def taille(chemin):
    return sum(os.path.getsize(os.path.join(r, f)) for r, _, fs in os.walk(chemin) for f in fs
               if os.path.isfile(os.path.join(r, f)))


def chiffrer(source, cible, mdp):
    r = subprocess.run(["openssl", "enc", "-aes-256-cbc", "-salt", "-pbkdf2", "-iter", "300000", "-md", "sha256",
                        "-in", source, "-out", cible, "-pass", "stdin"], input=mdp + "\n", text=True,
                       capture_output=True)
    if r.returncode:
        raise SystemExit(f"Chiffrement impossible : {r.stderr.strip()}")


def dechiffrer(source, cible, mdp):
    r = subprocess.run(["openssl", "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", "300000", "-md", "sha256",
                        "-in", source, "-out", cible, "-pass", "stdin"], input=mdp + "\n", text=True,
                       capture_output=True)
    if r.returncode or not tarfile.is_tarfile(cible):
        raise SystemExit("Mot de passe incorrect, ou fichier abîmé.")



def fr(x):
    """Nombre a la francaise (virgule decimale)."""
    return f"{x:.1f}".replace(".", ",")


# ================================================================ creation

def creer(mdp, conversations=True, libelle="", tourner=True):
    os.umask(0o077)   # copies de travail en clair : root seulement, des le debut
    os.makedirs(DOSSIER, mode=0o700, exist_ok=True)
    # Copies de travail en clair laissees par une sauvegarde interrompue (delai depasse, coupure)
    for f in glob.glob(f"{DOSSIER}/.prep-*"):
        if time.time() - os.path.getmtime(f) > 6 * 3600:
            shutil.rmtree(f, ignore_errors=True) if os.path.isdir(f) else os.remove(f)
    date = time.strftime("%Y%m%d-%H%M%S")
    nom = f"ia-station-{socket.gethostname()}-{date}{('-' + libelle) if libelle else ''}{SUFFIXE}"
    with tempfile.TemporaryDirectory(dir=DOSSIER, prefix=".prep-") as prep:
        contenu = []
        if os.path.isdir(ETC):
            copier_arbre(ETC, f"{prep}/etc-ia")
            for f in os.listdir(f"{prep}/etc-ia"):
                if f.endswith((".proposee", ".tmp")) or ".tmp" in f:
                    os.remove(f"{prep}/etc-ia/{f}")
            contenu.append("réglages (/etc/ia)")
        u = utilisateur()
        conf_ia = os.path.join(u.pw_dir, ".config", "ia")
        if os.path.isdir(conf_ia):
            copier_arbre(conf_ia, f"{prep}/utilisateur")
            contenu.append("clé du cloud (commande ia)")
        os.makedirs(f"{prep}/etat", exist_ok=True)
        for f in ("mesures.tsv",):
            if os.path.isfile(f"{ETAT}/{f}"):
                shutil.copy2(f"{ETAT}/{f}", f"{prep}/etat/{f}")
        if os.path.isdir(f"{ETAT}/recette"):
            copier_arbre(f"{ETAT}/recette", f"{prep}/etat/recette")
        contenu.append("mesures et recettes")
        # Base de donnees (ia-base) : sa derniere copie (pg_dump, faite chaque nuit a 00:15)
        copies = sorted(glob.glob(f"{COPIES_BASE}/ia-*.dump"))
        if copies:
            os.makedirs(f"{prep}/base", exist_ok=True)
            shutil.copy2(copies[-1], f"{prep}/base/{os.path.basename(copies[-1])}")
            contenu.append("base de données (dernière copie)")
        # n8n (ia-n8n) : workflows et identifiants (chiffres par la cle de /etc/ia/n8n.secret, sauvegardee avec)
        if os.path.isfile(f"{N8N}/database.sqlite"):
            copier_arbre(N8N, f"{prep}/n8n", exclure=("binaryData", "nodes", ".cache"))
            contenu.append("workflows n8n")
        if os.path.isfile(f"{DONNEES}/grafana/grafana.db"):
            os.makedirs(f"{prep}/grafana", exist_ok=True)
            copier_arbre(f"{DONNEES}/grafana", f"{prep}/grafana", exclure=("plugins", "csv", "png", "pdf"))
            contenu.append("tableaux Grafana")
        # Adaptateurs LoRA : resultat d'un entrainement (pas retelechargeable), quelques centaines de Mo
        if os.path.isdir(LORA) and os.listdir(LORA):
            copier_arbre(LORA, f"{prep}/lora")
            contenu.append("adaptateurs LoRA")
        vol = volume_webui() if conversations else None
        if vol and os.path.isdir(vol):
            copier_arbre(vol, f"{prep}/open-webui", exclure=("cache",))
            contenu.append("conversations Open WebUI")
        manifeste = {"version": VERSION, "date": time.strftime("%Y-%m-%d %H:%M"), "machine": socket.gethostname(),
                     "contenu": contenu, "taille": taille(prep)}
        with open(f"{prep}/manifeste.json", "w", encoding="utf-8") as f:
            json.dump(manifeste, f, ensure_ascii=False, indent=1)
        archive = f"{prep}.tar.gz"
        try:
            with tarfile.open(archive, "w:gz") as t:
                t.add(prep, arcname="ia-station")
            os.umask(0o077)
            chiffrer(archive, f"{DOSSIER}/{nom}", mdp)
        finally:
            if os.path.exists(archive):
                os.remove(archive)
    os.chmod(f"{DOSSIER}/{nom}", 0o600)
    if tourner:   # pas pendant une restauration : la sauvegarde restauree pourrait etre la plus ancienne
        rotation()
    mo = f"{os.path.getsize(f'{DOSSIER}/{nom}') / 1e6:.1f}".replace(".", ",")
    print(f"Sauvegarde créée : {nom} ({mo} Mo)")
    print("Contenu : " + ", ".join(manifeste["contenu"]) + ".")
    return nom


def rotation():
    """Les 10 plus recentes faites a la main (ou avant une restauration) et les 3 plus recentes automatiques,
    comptees a part : des envois automatiques en echec n'evincent jamais les autres."""
    fichiers = sorted((f for f in os.listdir(DOSSIER) if f.endswith(SUFFIXE)),
                      key=lambda f: os.path.getmtime(f"{DOSSIER}/{f}"), reverse=True)
    auto = [f for f in fichiers if f.endswith("-auto" + SUFFIXE)]
    autres = [f for f in fichiers if f not in auto]
    for f in autres[GARDER:] + auto[3:]:
        os.remove(f"{DOSSIER}/{f}")


def liste():
    if not os.path.isdir(DOSSIER):
        return []
    res = []
    for f in sorted(os.listdir(DOSSIER), key=lambda f: os.path.getmtime(f"{DOSSIER}/{f}"), reverse=True):
        if f.endswith(SUFFIXE):
            st = os.stat(f"{DOSSIER}/{f}")
            res.append({"nom": f, "octets": st.st_size, "date": time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime))})
    return res


# ================================================================ restauration

def restaurer(chemin, mdp, conversations=True, client=None):
    if not os.path.isfile(chemin):
        raise SystemExit(f"Fichier introuvable : {chemin}")
    os.makedirs(DOSSIER, mode=0o700, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=DOSSIER, prefix=".restauration-") as tmp:
        archive = f"{tmp}/archive.tar.gz"
        dechiffrer(chemin, archive, mdp)
        with tarfile.open(archive) as t:
            if hasattr(tarfile, "data_filter"):
                t.extractall(tmp, filter="data")   # refuse les chemins hors du dossier, les liens dangereux
            else:
                for m in t.getmembers():
                    if m.name.startswith(("/", "..")) or ".." in m.name.split("/") or m.issym() or m.islnk():
                        raise SystemExit("Archive refusée : chemin suspect.")
                t.extractall(tmp)
        base = f"{tmp}/ia-station"
        try:
            with open(f"{base}/manifeste.json", encoding="utf-8") as f:
                manifeste = json.load(f)
        except (OSError, ValueError):
            raise SystemExit("Ce fichier n'est pas une sauvegarde d'IA-Station.")
        if manifeste.get("version", 0) > VERSION:
            raise SystemExit("Sauvegarde faite par une version plus récente d'IA-Station : mettez d'abord à jour.")
        print(f"Sauvegarde du {manifeste['date']} (machine {manifeste['machine']}) : {', '.join(manifeste['contenu'])}.")
        print("Sauvegarde de l'état actuel avant restauration...")
        creer(mdp, conversations, libelle="avant-restauration", tourner=False)

        avant_vllm = lire_conf(f"{ETC}/vllm.conf")
        avant_station = lire_conf(f"{ETC}/station.conf")
        avant_vllm2 = open(f"{ETC}/vllm2.conf", encoding="utf-8").read() if os.path.exists(f"{ETC}/vllm2.conf") else None
        etapes = []
        # 1. Reglages
        if os.path.isdir(f"{base}/etc-ia"):
            for racine, _, fichiers in os.walk(f"{base}/etc-ia"):
                rel = os.path.relpath(racine, f"{base}/etc-ia")
                os.makedirs(os.path.join(ETC, rel), exist_ok=True)
                for f in fichiers:
                    shutil.copy2(os.path.join(racine, f), os.path.join(ETC, rel, f))
            fixer_conf(f"{ETC}/vllm.conf", {k: avant_vllm.get(k, "") for k in PROPRES_VLLM + PLACE_VLLM
                                            if k in avant_vllm or k in lire_conf(f"{ETC}/vllm.conf")})
            fixer_conf(f"{ETC}/station.conf", {k: avant_station.get(k, "") for k in PROPRES_STATION + PLACE_STATION
                                               if k in avant_station or k in lire_conf(f"{ETC}/station.conf")})
            if avant_vllm2 is not None:   # second modele de la machine (s'il y en a un), pas celui de la sauvegarde
                with open(f"{ETC}/vllm2.conf", "w", encoding="utf-8") as f:
                    f.write(avant_vllm2)
            elif os.path.exists(f"{ETC}/vllm2.conf") and avant_station.get("IA_DEUX_MODELES") != "oui":
                os.remove(f"{ETC}/vllm2.conf")
            etapes.append("réglages")
        # 2. Cle du cloud de l'utilisateur de la machine
        if os.path.isdir(f"{base}/utilisateur"):
            u = utilisateur()
            cible = os.path.join(u.pw_dir, ".config", "ia")
            os.makedirs(cible, exist_ok=True)
            for f in os.listdir(f"{base}/utilisateur"):
                shutil.copy2(f"{base}/utilisateur/{f}", f"{cible}/{f}")
                os.chown(f"{cible}/{f}", u.pw_uid, u.pw_gid)
            os.chown(cible, u.pw_uid, u.pw_gid)
            etapes.append("clé du cloud")
        # 3. Mesures et recettes
        if os.path.isdir(f"{base}/etat"):
            copier_arbre(f"{base}/etat", ETAT)
        # 4. Conversations Open WebUI
        vol = volume_webui() if conversations else None
        if vol and os.path.isdir(f"{base}/open-webui"):
            lancer(["docker", "stop", "open-webui"], timeout=60)
            for f in os.listdir(vol):
                if f != "cache":
                    p = os.path.join(vol, f)
                    shutil.rmtree(p) if os.path.isdir(p) and not os.path.islink(p) else os.remove(p)
            copier_arbre(f"{base}/open-webui", vol)
            lancer(["docker", "start", "open-webui"], timeout=60)
            etapes.append("conversations")
            # Base d'Open WebUI remplacee : la connexion des outils MCP y est a recreer
            try:
                os.remove(f"{ETAT}/mcp/webui.sig")
            except OSError:
                pass
        # 4 bis. Adaptateurs LoRA (ceux de la machine sont gardes, ceux de la sauvegarde ajoutes)
        if os.path.isdir(f"{base}/lora"):
            os.makedirs(LORA, exist_ok=True)
            copier_arbre(f"{base}/lora", LORA)
            etapes.append("adaptateurs LoRA")
        # 4 ter. Copie de la base de donnees : remise a cote des autres, restauration a la demande
        for f in glob.glob(f"{base}/base/ia-*.dump"):
            os.makedirs(COPIES_BASE, mode=0o700, exist_ok=True)
            shutil.copy2(f, os.path.join(COPIES_BASE, os.path.basename(f)))
            etapes.append(f"copie de la base ({os.path.basename(f)} : sudo ia-base activer, puis "
                          f"sudo ia-base restaurer {COPIES_BASE}/{os.path.basename(f)})")
        # 4 quater. n8n
        if os.path.isfile(f"{base}/n8n/database.sqlite"):
            lancer(["docker", "stop", "ia-n8n"], timeout=60)
            os.makedirs(N8N, exist_ok=True)
            copier_arbre(f"{base}/n8n", N8N)
            for r, ds, fs in os.walk(N8N):
                for x in [r] + [os.path.join(r, y) for y in ds + fs]:
                    os.lchown(x, 1000, 1000)
            lancer(["docker", "start", "ia-n8n"], timeout=60)
            etapes.append("workflows n8n")
        # 5. Grafana
        if os.path.isfile(f"{base}/grafana/grafana.db"):
            lancer(["docker", "stop", "ia-grafana"], timeout=60)
            os.makedirs(f"{DONNEES}/grafana", exist_ok=True)
            copier_arbre(f"{base}/grafana", f"{DONNEES}/grafana")
            for r, ds, fs in os.walk(f"{DONNEES}/grafana"):
                for x in ds + fs:
                    os.chown(os.path.join(r, x), 472, 0)
            etapes.append("tableaux Grafana")

    # 6. Reapplication
    print("Réglages restaurés : " + ", ".join(etapes) + ". Application...")
    print(lancer([f"{BIN}/ia-api", "appliquer"]).stdout.strip())
    station = lire_conf(f"{ETC}/station.conf")
    if station.get("IA_PAREFEU") == "oui":
        cmd = [f"{BIN}/ia-parefeu", "appliquer"] + (["--client", client] if client else [])
        r = lancer(cmd)
        if r.returncode:
            fixer_conf(f"{ETC}/station.conf", {k: avant_station.get(k, "") for k in CLES_PAREFEU})
            lancer([f"{BIN}/ia-parefeu", "appliquer", "--force"])
            print("ATTENTION : le pare-feu de la sauvegarde couperait votre accès ; le pare-feu actuel est conservé.")
            print("  " + (r.stderr.strip() or r.stdout.strip()).splitlines()[0])
        else:
            print(r.stdout.strip())
    if os.path.exists(f"{BIN}/ia-stats"):
        print(lancer([f"{BIN}/ia-stats", "appliquer"], timeout=600).stdout.strip())
    if lire_conf(f"{ETC}/station.conf").get("IA_VPN") == "oui" and os.path.exists(f"{BIN}/ia-vpn"):
        r = lancer([f"{BIN}/ia-vpn", "activer"], timeout=120)
        print("VPN réactivé (mêmes clés : les appareils restent valables)." if r.returncode == 0
              else "VPN : à réactiver (console, Sécurité & alertes).")
    if os.path.exists(f"{BIN}/ia-sauvegarde-auto"):
        print(lancer([f"{BIN}/ia-sauvegarde-auto", "appliquer"], timeout=120).stdout.strip())
    if os.path.exists(f"{ETC}/mcp.json") and os.path.exists(f"{BIN}/ia-mcp"):
        # Jeton et dossiers restaures : le conteneur des outils repart avec eux (sinon 401 sur /mcp)
        r = lancer([f"{BIN}/ia-mcp", "appliquer"], timeout=900)
        print("Outils MCP réappliqués." if r.returncode == 0 else "Outils MCP : à réappliquer (sudo ia-mcp appliquer).")
    if os.path.exists(f"{BIN}/ia-services"):
        # Services annexes (documents, voix, recherche, code) : en arriere-plan, telechargements possibles
        lancer(["systemd-run", "--quiet", "--unit=ia-services-apres-restauration", f"{BIN}/ia-services", "appliquer"])
        print("Services annexes : remise en route en arrière-plan.")
    r = lancer([f"{BIN}/ia-optimiser"], timeout=600)
    print("Optimisations réappliquées." if r.returncode == 0 else "Optimisations : à vérifier (sudo ia-optimiser).")
    if lire_conf(f"{ETC}/vllm.conf") != avant_vllm:
        lancer(["systemctl", "--no-block", "restart", "vllm"])
        print("vLLM redémarre avec la configuration restaurée (le modèle est retéléchargé s'il manque).")
    # La console relit son mot de passe et son certificat : redemarrage differe, apres cette tache
    lancer(["systemd-run", "--quiet", "--on-active=5", "--unit=ia-console-apres-restauration",
            "systemctl", "restart", "ia-console"])
    print("Restauration terminée. La console redémarre : reconnectez-vous avec le mot de passe de la sauvegarde.")


# ================================================================ interface

def lire_mdp(args, confirmer):
    if "--mot-de-passe-fichier" in args:
        f = args[args.index("--mot-de-passe-fichier") + 1]
        with open(f, encoding="utf-8") as fh:
            mdp = fh.read().rstrip("\n")
        os.remove(f)   # fichier temporaire de la console : detruit des la lecture
    else:
        mdp = getpass.getpass("Mot de passe de la sauvegarde : ")
        if confirmer and getpass.getpass("Confirmez : ") != mdp:
            raise SystemExit("Les deux mots de passe diffèrent.")
    if len(mdp) < 8:
        raise SystemExit("Mot de passe trop court : 8 caractères au moins.")
    return mdp


def main():
    a = sys.argv[1:]
    try:
        if a[:1] == ["creer"]:
            if os.geteuid() != 0:
                raise SystemExit("Lancez avec sudo.")
            lib = a[a.index("--libelle") + 1] if "--libelle" in a else ""
            if lib and not re.fullmatch(r"[a-z]{1,20}", lib):
                raise SystemExit("Libellé : lettres minuscules seulement.")
            creer(lire_mdp(a, True), "--sans-conversations" not in a, libelle=lib)
        elif a[:1] == ["liste"]:
            l = liste()
            if "--json" in a:
                print(json.dumps(l, ensure_ascii=False))
            else:
                for s in l:
                    mo = f"{s['octets'] / 1e6:.1f}".replace(".", ",")
                    print(f"{s['date']}  {mo:>8} Mo  {s['nom']}")
                print(f"({DOSSIER})" if l else "Aucune sauvegarde.")
        elif a[:1] == ["restaurer"] and len(a) >= 2:
            if os.geteuid() != 0:
                raise SystemExit("Lancez avec sudo.")
            chemin = a[1] if os.sep in a[1] else f"{DOSSIER}/{a[1]}"
            client = a[a.index("--client") + 1] if "--client" in a else None
            restaurer(chemin, lire_mdp(a, False), "--sans-conversations" not in a, client)
        elif a[:1] == ["supprimer"] and len(a) == 2:
            if not NOM.match(a[1]) or not os.path.isfile(f"{DOSSIER}/{a[1]}"):
                raise SystemExit("Sauvegarde introuvable.")
            os.remove(f"{DOSSIER}/{a[1]}")
            print(f"Sauvegarde supprimée : {a[1]}")
        else:
            print(__doc__.strip())
            return 1
    except SystemExit as e:
        if isinstance(e.code, str):
            print(e.code, file=sys.stderr)
            return 1
        raise
    return 0


if __name__ == "__main__":
    sys.exit(main())
