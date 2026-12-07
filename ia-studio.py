#!/usr/bin/env python3
"""Studio images : un modele d'images servi par vLLM-Omni sur les DEUX cartes, pour des images en pleine
qualite (modele de 57 Go, trop gros pour une carte) ou plus rapides. Pendant une seance de studio le
modele de texte est arrete ; « arreter » remet tout comme avant (texte, ComfyUI, documents).

  ia-studio etat [--json]                 seance en cours, modele, place sur le disque, ce qui manque
  ia-studio catalogue [--json]            modeles d'images proposes pour le studio
  ia-studio preparer [--modele NOM] [--attendre]
                                          telecharge vLLM-Omni et le modele (sans rien arreter ; le modele
                                          en arriere-plan, sauf avec --attendre)
  ia-studio demarrer [--modele NOM] [--mode qualite|vitesse]
                                          arrete le texte, lance le studio, image d'essai, regle Open WebUI
  ia-studio arreter                       fin de la seance : le modele de texte revient
  ia-studio options                       options de « vllm serve » de l'image vLLM-Omni (verification)

Modes :
  qualite  le modele est coupe en deux, une moitie par carte (poids BF16 d'origine) : pleine qualite ;
  vitesse  une copie en FP8 par carte, chaque carte calcule une partie de l'image ; l'encodeur du texte
           reste en memoire vive : plus rapide, qualite un peu moindre (experimental).
Si une carte manque de place, les services des documents (embeddings, reranker) sont arretes pendant la
seance et reviennent a la fin. Le studio ne survit pas a un redemarrage de la machine : le texte revient.
Dans Open WebUI, le studio remplace pendant la seance les modeles de ComfyUI (bouton « Image »).
"""
import fcntl
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
import zlib

ETC = os.environ.get("IA_ETC", "/etc/ia")
STATION = os.environ.get("IA_STATION_CONF", os.path.join(ETC, "station.conf"))
BIN = os.environ.get("IA_BIN", "/usr/local/bin")
HF_HOME = os.environ.get("IA_HF_HOME", "/opt/ia/huggingface")
HUB = os.path.join(HF_HOME, "hub")
ETAT = os.environ.get("IA_STUDIO_ETAT", "/var/lib/ia/studio.json")
VERROU = os.environ.get("IA_VERROU_MOTEUR", "/run/lock/ia-moteur.lock")
TEST = bool(os.environ.get("IA_TEST"))

IMAGE = os.environ.get("IA_STUDIO_IMAGE", "vllm/vllm-omni:v0.34.0")
TAILLE_IMAGE = 12.2e9
CONTENEUR = "ia-studio"
SERVICE = "ia-studio"
PORT = 8090
URL = f"http://127.0.0.1:{PORT}"
ID_CONNEXION = "ia-studio"          # prefixe « ia- » : connexion geree par IA-Station (comme ia-images)
CONTENEURS_DOCUMENTS = ["ia-embeddings", "ia-reranker"]
RESERVE_CARTE_MIO = 700             # contexte CUDA et memoire de travail de PyTorch

CATALOGUE = {
    "qwen-image-2512": {
        "depot": "Qwen/Qwen-Image-2512", "nom": "Qwen-Image 2512", "retouche": False, "taille_go": 57.7,
        "taille": "1328x1328",
        "description": "Creation d'images (decembre 2025, Apache 2.0) : le meilleur pour le texte dans l'image, "
                       "affiches, schemas ; pleine qualite sur les deux cartes."},
    "qwen-image-edit-2511": {
        "depot": "Qwen/Qwen-Image-Edit-2511", "nom": "Qwen-Image-Edit 2511", "retouche": True, "taille_go": 57.7,
        "taille": "",
        "description": "Retouche d'une image envoyee dans la discussion (Apache 2.0), pleine qualite."},
}
DEFAUT = "qwen-image-2512"
# Decodage VAE (image finale) par tuiles, reparti sur les deux cartes : sans lui, une image 1328 x 1328
# deborde en mode qualite (27,5 Gio de poids par carte, decodage d'environ 4 Gio d'un bloc).
VAE = ["--vae-use-tiling", "--vae-patch-parallel-size", "2"]
MODES = {
    "qualite": ["--tensor-parallel-size", "2", "--text-encoder-tp-size", "2", *VAE],
    # Transformeur en FP8 (une copie par carte), encodeur du texte en memoire vive entre deux images
    "vitesse": ["--usp", "2", "--diffusion-quantization-config", '{"transformer":{"method":"fp8"}}',
                "--enable-cpu-offload", *VAE],
}


class Erreur(Exception):
    pass


def dire(*morceaux):
    print(time.strftime("%F %T"), *morceaux, flush=True)


def fr(octets):
    return f"{octets / 1e9:.1f}".replace(".", ",") + " Go"


def lire_conf(chemin):
    valeurs = {}
    try:
        with open(chemin) as f:
            for ligne in f:
                ligne = ligne.strip()
                if "=" in ligne and not ligne.startswith("#"):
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
    modele = s.get("IA_STUDIO_MODELE", DEFAUT)
    mode = s.get("IA_STUDIO_MODE", "qualite")
    return {"modele": modele if modele in CATALOGUE else DEFAUT, "mode": mode if mode in MODES else "qualite",
            "args": s.get("IA_STUDIO_ARGS", ""), "etapes": s.get("IA_STUDIO_ETAPES", ""),
            "deux_modeles": s.get("IA_DEUX_MODELES", "non") == "oui", "webui": s.get("IA_WEBUI", "oui") == "oui",
            "images": s.get("IA_IMAGES", "non") == "oui"}


def executer(*cmd, check=True, timeout=None):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if check and r.returncode:
        raise Erreur(f"{os.path.basename(cmd[0])} : {(r.stderr or r.stdout).strip()[-600:] or 'echec'}")
    return r.stdout


def racine():
    if os.geteuid() != 0 and not TEST:
        raise Erreur("A lancer en root (sudo).")


def http(url, donnees=None, timeout=10, entetes=None, brut=None):
    corps = brut if brut is not None else (json.dumps(donnees).encode() if donnees is not None else None)
    h = dict(entetes or {})
    if donnees is not None and brut is None:
        h["Content-Type"] = "application/json"
    with urllib.request.urlopen(urllib.request.Request(url, data=corps, headers=h), timeout=timeout) as r:
        return json.loads(r.read() or b"null")


def service_actif():
    return executer("systemctl", "is-active", SERVICE, check=False).strip() in ("active", "activating")


def pret():
    try:
        with urllib.request.urlopen(f"{URL}/health", timeout=3) as r:
            return r.status == 200
    except (OSError, ValueError):
        return False


def nb_cartes():
    if os.environ.get("IA_NB_CARTES"):
        return int(os.environ["IA_NB_CARTES"])
    try:
        return sum(1 for l in executer("nvidia-smi", "-L", check=False).splitlines() if l.startswith("GPU"))
    except FileNotFoundError:
        return 0


def memoire_cartes_mio():
    if os.environ.get("IA_GPU_MEMOIRE_MIO"):
        return [int(x) for x in os.environ["IA_GPU_MEMOIRE_MIO"].split(",")]
    sortie = executer("nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader,nounits", check=False)
    return [int(l) for l in sortie.split() if l.strip().isdigit()] or [32607, 32607]


def memoire_conteneur_mio(nom):
    """Memoire de carte utilisee par un conteneur (processus du conteneur vus par nvidia-smi)."""
    if TEST:
        return int(os.environ.get("IA_TEST_DOCUMENTS_MIO", "1700"))
    pids = set(executer("docker", "top", nom, "-eo", "pid", check=False).split()[1:])
    total = 0
    for l in executer("nvidia-smi", "--query-compute-apps=pid,used_memory", "--format=csv,noheader,nounits", check=False).splitlines():
        p = [x.strip() for x in l.split(",")]
        if len(p) == 2 and p[0] in pids and p[1].isdigit():
            total += int(p[1])
    return total


def etat_conteneur(nom):
    return executer("docker", "inspect", "-f", "{{.State.Status}}", nom, check=False).strip() or "absent"


def image_presente():
    if TEST:
        return os.environ.get("IA_TEST_IMAGE", "oui") == "oui"
    return subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True).returncode == 0


# ------------------------------------------------------------------------- modele sur le disque
def dossier_modele(depot):
    return os.path.join(HUB, "models--" + depot.replace("/", "--"))


def instantane(depot):
    """Dossier du modele complet (model_index.json present, rien en cours de telechargement), sinon None."""
    d = dossier_modele(depot)
    if any(f.endswith(".incomplete") for f in (os.listdir(os.path.join(d, "blobs")) if os.path.isdir(os.path.join(d, "blobs")) else [])):
        return None
    snaps = sorted((os.path.join(d, "snapshots", s) for s in (os.listdir(os.path.join(d, "snapshots")) if os.path.isdir(os.path.join(d, "snapshots")) else [])),
                   key=os.path.getmtime)
    for s in reversed(snaps):
        if os.path.exists(os.path.join(s, "model_index.json")):
            return s
    return None


def taille_dossier(chemin):
    total = 0
    for racine_, _, fichiers in os.walk(chemin):
        for f in fichiers:
            try:
                total += os.path.getsize(os.path.join(racine_, f))   # suit les liens du cache Hugging Face
            except OSError:
                pass
    return total


def libre():
    os.makedirs(HUB, exist_ok=True)
    return shutil.disk_usage(HUB).free


def modeles_rangeables():
    """Modeles de la machine qui peuvent aller sur le disque d'archives (pas en service), du plus gros au plus petit."""
    try:
        d = json.loads(executer(f"{BIN}/ia-modeles", "liste", "--json", check=False, timeout=60) or "{}")
    except (ValueError, OSError, subprocess.TimeoutExpired):
        return []
    return sorted((m for m in d.get("modeles") or [] if not m.get("en_service") and m.get("complet")),
                  key=lambda m: -m.get("octets", 0))


def besoin_disque(r):
    m = CATALOGUE[r["modele"]]
    manque = 0 if instantane(m["depot"]) else max(0, m["taille_go"] * 1e9 - taille_dossier(dossier_modele(m["depot"])))
    return manque + (0 if image_presente() else TAILLE_IMAGE)


# ------------------------------------------------------------------------- memoire des cartes
def besoin_carte_mio(r):
    """Estimation par carte d'apres les fichiers du modele : transformeur (DiT), encodeur du texte, VAE."""
    snap = instantane(CATALOGUE[r["modele"]]["depot"])
    if not snap:
        return None
    dit, enc, vae = (taille_dossier(os.path.join(snap, x)) / 2 ** 20 for x in ("transformer", "text_encoder", "vae"))
    activations = 3072
    if r["mode"] == "qualite":
        return int(dit / 2 + enc / 2 + vae + activations + RESERVE_CARTE_MIO)
    return int(dit / 2 + vae + activations + RESERVE_CARTE_MIO)   # FP8 : moitie des poids BF16 ; encodeur en memoire vive


# ------------------------------------------------------------------------- etat de seance
def lire_etat():
    try:
        with open(ETAT) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def ecrire_etat(e):
    os.makedirs(os.path.dirname(ETAT), exist_ok=True)
    with open(ETAT + ".tmp", "w") as f:
        json.dump(e, f)
    os.replace(ETAT + ".tmp", ETAT)


def suspendre(nom, e):
    """Arrete un conteneur pour la seance. Politique « always » le temps de la seance : si la machine
    redemarre, Docker le relance (le studio, lui, ne revient pas)."""
    if etat_conteneur(nom) != "running":
        return
    politique = executer("docker", "inspect", "-f", "{{.HostConfig.RestartPolicy.Name}}", nom, check=False).strip() or "unless-stopped"
    e["suspendus"].append({"nom": nom, "politique": politique})
    ecrire_etat(e)
    executer("docker", "update", "--restart", "always", nom, check=False)
    executer("docker", "stop", "-t", "20", nom, check=False)


def verrou_libre():
    os.makedirs(os.path.dirname(VERROU), exist_ok=True)
    with open(VERROU, "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Erreur("Une autre operation sur le moteur est en cours (reglage, mise a jour, entrainement...) : reessayez apres.")


# ------------------------------------------------------------------------- Open WebUI
def connexion_webui(r):
    m = CATALOGUE[r["modele"]]
    config = {"enable": True, "model_ids": [m["depot"]], "auth_type": "none",
              "access_grants": [{"principal_type": "user", "principal_id": "*", "permission": "read"}],
              "capabilities": {"image_generation": not m["retouche"], "image_edit": m["retouche"]}, "params": {}}
    if m["taille"]:
        config["size"] = m["taille"]
    if r["etapes"].isdigit():
        config["params"]["num_inference_steps"] = int(r["etapes"])
    return {"id": ID_CONNEXION, "name": f"Studio : {m['nom']} (2 cartes)", "type": "openai", "url": f"{URL}/v1",
            "key": "", "config": config}


def regler_webui(r):
    """Pendant la seance, la connexion du studio remplace celles de ComfyUI (arrete). Meme script qu'ia-images."""
    if not r["webui"] or TEST:
        return
    if etat_conteneur("open-webui") != "running":
        dire("Open WebUI n'est pas demarre : reglage des images a faire plus tard.")
        return
    from importlib.machinery import SourceFileLoader
    images = SourceFileLoader("ia_images", f"{BIN}/ia-images").load_module()
    c = connexion_webui(r)
    p = subprocess.run(["docker", "exec", "-i", "-w", "/app/backend", "open-webui", "python3", "-c", images.SCRIPT_WEBUI,
                        json.dumps([c]), images.PREFIXE_CONNEXION, "{}"], capture_output=True, text=True, timeout=120)
    if "IA-RESULTAT " not in p.stdout:
        dire("ATTENTION : Open WebUI n'a pas pu etre regle automatiquement "
             f"({[l for l in (p.stderr or p.stdout).strip().splitlines() if l.strip()][-1:] or '?'}).")
        dire(f"  A la main : Administration > Reglages > Images, connexion OpenAI, URL {URL}/v1, modele {c['config']['model_ids'][0]}.")
        return
    executer("docker", "restart", "open-webui", check=False)
    dire(f"Open WebUI regle : {c['name']} (bouton « Image » sous la zone de saisie).")


# ------------------------------------------------------------------------- essai
def png_uni(cote=512):
    """Petite image unie (pour l'essai de retouche), sans bibliotheque d'images."""
    ligne = b"\x00" + bytes([200, 60, 40]) * cote
    def bloc(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    return (b"\x89PNG\r\n\x1a\n" + bloc(b"IHDR", struct.pack(">IIBBBBB", cote, cote, 8, 2, 0, 0, 0))
            + bloc(b"IDAT", zlib.compress(ligne * cote)) + bloc(b"IEND", b""))


def essai(r):
    m = CATALOGUE[r["modele"]]
    if TEST:
        dire(f"Essai {m['nom']} : (test, pas d'image)")
        return
    debut = time.time()
    if m["retouche"]:
        frontiere = uuid.uuid4().hex
        champs = {"model": m["depot"], "prompt": "make it blue", "num_inference_steps": "8", "seed": "1"}
        corps = b"".join(f"--{frontiere}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode() for k, v in champs.items())
        corps += (f"--{frontiere}\r\nContent-Disposition: form-data; name=\"image\"; filename=\"essai.png\"\r\n"
                  "Content-Type: image/png\r\n\r\n").encode() + png_uni() + f"\r\n--{frontiere}--\r\n".encode()
        rep = http(f"{URL}/v1/images/edits", timeout=900, brut=corps,
                   entetes={"Content-Type": f"multipart/form-data; boundary={frontiere}"})
    else:
        # Taille pleine (la memoire la plus demandee, au decodage), peu d'etapes : un debordement se voit ici
        rep = http(f"{URL}/v1/images/generations", {"model": m["depot"], "prompt": "a red apple on a wooden table",
                                                     "size": m["taille"] or "1024x1024", "num_inference_steps": 4,
                                                     "seed": 1}, timeout=900)
    if not ((rep or {}).get("data") or [{}])[0].get("b64_json"):
        raise Erreur(f"Image d'essai non recue : {json.dumps(rep)[:300]}")
    dire(f"Essai {m['nom']} : image {'retouchee' if m['retouche'] else 'generee'} en {time.time() - debut:.0f} s "
         f"({'8 etapes' if m['retouche'] else '4 etapes, ' + (m['taille'] or '1024x1024')}).")


# ------------------------------------------------------------------------- commandes
def options_ligne(args):
    args = [a for a in args if a != "--attendre"]
    o = dict(zip(args[::2], args[1::2]))
    r = reglages()
    if "--modele" in o:
        if o["--modele"] not in CATALOGUE:
            raise Erreur(f"Modele inconnu : {o['--modele']} ({', '.join(CATALOGUE)}).")
        r["modele"] = o["--modele"]
    if "--mode" in o:
        if o["--mode"] not in MODES:
            raise Erreur("Mode : qualite ou vitesse.")
        r["mode"] = o["--mode"]
    return r


def conseil_place(manque):
    rangeables = modeles_rangeables()
    cumul, choix = 0, []
    for m in rangeables:
        if cumul >= manque:
            break
        choix.append(m)
        cumul += m.get("octets", 0)
    texte = f"Il manque {fr(manque)} sur le disque de la machine."
    if choix and cumul >= manque:
        texte += (" Rangez sur le disque d'archives USB (console, « Disque d'archives ») : "
                  + ", ".join(f"{m['depot']} ({fr(m['octets'])})" for m in choix) + ".")
    else:
        texte += " Branchez le disque d'archives USB et rangez-y des modeles inutilises (console, « Disque d'archives »)."
    return texte


def preparer(args):
    racine()
    r = options_ligne(args)
    m = CATALOGUE[r["modele"]]
    manque = besoin_disque(r) + 10e9 - libre()
    if manque > 0:
        raise Erreur(conseil_place(manque))
    fixer(STATION, {"IA_STUDIO_MODELE": r["modele"]})
    if not image_presente():
        dire(f"Telechargement de vLLM-Omni ({IMAGE}, {fr(TAILLE_IMAGE)})...")
        p = subprocess.run(["docker", "pull", "-q", IMAGE], capture_output=True, text=True)
        if p.returncode:
            raise Erreur(f"Telechargement de {IMAGE} impossible : {(p.stderr or p.stdout).strip()[-400:]}")
    if not instantane(m["depot"]):
        # En arriere-plan (plus d'une heure) : la console reste libre ; suivi dans « Gestion des modeles »
        attendre = "--attendre" in args
        p = subprocess.run([f"{BIN}/ia-modeles", "telecharger", m["depot"], *([] if attendre else ["--detache"])])
        if p.returncode:
            raise Erreur(f"Telechargement de {m['depot']} impossible (voir ci-dessus).")
        if not attendre:
            dire(f"Telechargement de {m['depot']} lance ({m['taille_go']:.1f} Go) : suivi dans la console, « Gestion des "
                 "modeles ». Le studio pourra demarrer a la fin du telechargement.")
            return 0
        if not instantane(m["depot"]):
            raise Erreur(f"Telechargement de {m['depot']} incomplet : relancez « ia-studio preparer » pour le reprendre.")
    dire(f"OK : studio pret a demarrer avec {m['nom']} (ia-studio demarrer, ou la console).")
    return 0


def demarrer(args):
    racine()
    r = options_ligne(args)
    m = CATALOGUE[r["modele"]]
    if nb_cartes() < 2:
        raise Erreur("Il faut deux cartes graphiques.")
    if r["deux_modeles"]:
        raise Erreur("Le mode « deux modeles » est actif : desactivez-le d'abord (ia-deux-modeles desactiver).")
    if service_actif():
        raise Erreur("Une seance de studio est deja en cours (ia-studio arreter).")
    if not image_presente() or not instantane(m["depot"]):
        manque = besoin_disque(r) + 10e9 - libre()
        raise Erreur(f"{m['nom']} n'est pas encore telecharge : « ia-studio preparer --modele {r['modele']} »."
                     + (" " + conseil_place(manque) if manque > 0 else ""))
    verrou_libre()
    fixer(STATION, {"IA_STUDIO_MODELE": r["modele"], "IA_STUDIO_MODE": r["mode"]})
    besoin = besoin_carte_mio(r)
    carte = min(memoire_cartes_mio())
    dire(f"Studio : {m['nom']}, mode « {r['mode']} », environ {besoin / 1024:.1f} Gio par carte sur {carte / 1024:.1f}.")
    e = {"debut": time.time(), "modele": r["modele"], "mode": r["mode"], "suspendus": []}
    ecrire_etat(e)
    try:
        dire("Arret du modele de texte...")
        if not TEST:
            executer("systemctl", "stop", "vllm", check=False)
        suspendre("ia-images", e)
        documents = max((memoire_conteneur_mio(c) for c in CONTENEURS_DOCUMENTS if etat_conteneur(c) == "running"), default=0)
        if documents and besoin + documents > carte:
            dire(f"Place insuffisante a cote des services des documents ({documents} Mio par carte) : ils sont arretes "
                 "pendant la seance (envoi de documents indisponible jusqu'a la fin).")
            for c in CONTENEURS_DOCUMENTS:
                suspendre(c, e)
        dire("Demarrage de vLLM-Omni sur les deux cartes (premier chargement : plusieurs minutes)...")
        if not TEST:
            executer("systemctl", "start", SERVICE)
        attendre_pret()
        essai(r)
        regler_webui(r)
    except (Erreur, OSError, subprocess.TimeoutExpired) as err:
        dire(f"ECHEC : {err}")
        journal = executer("docker", "logs", "--tail", "15", CONTENEUR, check=False) if not TEST else ""
        if journal.strip():
            dire("Fin du journal de vLLM-Omni :\n" + journal.strip()[-1500:])
        dire("Retour a la configuration d'avant...")
        arreter_seance()
        return 1
    dire(f"OK : studio pret. Dans Open WebUI, bouton « Image » ({m['nom']}). Fin de seance : ia-studio arreter (ou la console).")
    return 0


def attendre_pret(limite=2400):
    if TEST:
        if os.environ.get("IA_TEST_STUDIO_OK", "oui") != "oui":
            raise Erreur("vLLM-Omni ne demarre pas (test).")
        return
    fin = time.time() + limite
    while time.time() < fin:
        if pret():
            return
        if not service_actif():
            raise Erreur("vLLM-Omni s'est arrete pendant le chargement.")
        time.sleep(10)
    raise Erreur("vLLM-Omni ne repond toujours pas apres 40 minutes.")


def arreter_seance():
    if not TEST:
        # Attend la fin de l'ExecStopPost (ia-studio retablir) ; sans effet si le service est deja arrete
        executer("systemctl", "stop", SERVICE, check=False, timeout=2400)
    if lire_etat() is not None:
        retablir([])


def arreter(args):
    racine()
    if not lire_etat() and not service_actif():
        dire("Aucune seance de studio en cours.")
        return 0
    dire("Fin de la seance de studio...")
    arreter_seance()
    dire("OK : le modele de texte redemarre (quelques minutes).")
    return 0


def retablir(args):
    """Fin de seance (ExecStopPost du service, ou apres un redemarrage) : texte, ComfyUI, documents, Open WebUI."""
    racine()
    e = lire_etat()
    if e is None:
        return 0
    if "--demarrage" in args:
        if service_actif():
            return 0
        # Apres un redemarrage pendant une seance : Open WebUI doit tourner pour retrouver ses connexions
        fin = time.time() + 300
        while etat_conteneur("open-webui") != "running" and time.time() < fin and not TEST:
            time.sleep(10)
    for s in e.get("suspendus") or []:
        executer("docker", "update", "--restart", s.get("politique") or "unless-stopped", s["nom"], check=False)
        if s["nom"] != "ia-images" and etat_conteneur(s["nom"]) != "running":
            executer("docker", "start", s["nom"], check=False)
    if not TEST and executer("systemctl", "is-active", "vllm", check=False).strip() not in ("active", "activating"):
        executer("systemctl", "start", "--no-block", "vllm", check=False)
    # ComfyUI (s'il etait actif) et connexions d'images d'Open WebUI comme avant la seance
    if not TEST:
        p = subprocess.run([f"{BIN}/ia-images", "appliquer"], capture_output=True, text=True, timeout=1800)
        if p.returncode:
            dire("Images (ComfyUI) : " + ((p.stderr or p.stdout).strip().splitlines() or ["?"])[-1])
    try:
        os.remove(ETAT)
    except OSError:
        pass
    dire("Seance de studio terminee : configuration d'avant remise.")
    return 0


def lancer(args):
    """ExecStart du service : vLLM-Omni au premier plan, verrou du moteur tenu toute la seance."""
    r = reglages()
    m = CATALOGUE[r["modele"]]
    env = ["--env-file", f"{ETC}/vllm.env"] if os.path.exists(f"{ETC}/vllm.env") else []
    for d in ("/opt/ia/cache/vllm-omni", "/opt/ia/cache/flashinfer", "/opt/ia/cache/triton"):
        os.makedirs(d, exist_ok=True)
    cmd = ["flock", "-n", VERROU, "docker", "run", "--rm", "--name", CONTENEUR, "--gpus", "all", "--ipc=host",
           "--ulimit", "memlock=-1", "--ulimit", "stack=67108864", "-p", f"127.0.0.1:{PORT}:8000",
           "-e", "NCCL_P2P_DISABLE=1", "-e", "HF_HUB_OFFLINE=1", *env,
           "-v", f"{HF_HOME}:/root/.cache/huggingface", "-v", "/opt/ia/cache/vllm-omni:/root/.cache/vllm",
           "-v", "/opt/ia/cache/flashinfer:/root/.cache/flashinfer", "-v", "/opt/ia/cache/triton:/root/.triton",
           "--entrypoint", "vllm", IMAGE, "serve", m["depot"], "--omni", "--host", "0.0.0.0", "--port", "8000",
           *MODES[r["mode"]], *r["args"].split()]
    print(" ".join(cmd[3:]), flush=True)
    os.execvp(cmd[0], cmd)


def options(args):
    racine()
    if not image_presente():
        raise Erreur("vLLM-Omni n'est pas encore telecharge (ia-studio preparer).")
    # Une carte visible : vLLM en a besoin pour construire la liste des options (rien n'y est charge)
    p = subprocess.run(["docker", "run", "--rm", "--gpus", "all", "--entrypoint", "vllm", IMAGE, "serve", "--omni", "--help=all"],
                       capture_output=True, text=True, timeout=300)
    print(p.stdout or p.stderr)
    return p.returncode


def etat(args):
    r = reglages()
    m = CATALOGUE[r["modele"]]
    e = lire_etat()
    actif = service_actif()
    modeles = {n: {**c, "installe": bool(instantane(c["depot"]))} for n, c in CATALOGUE.items()}
    manque = max(0, besoin_disque(r) + 10e9 - libre())
    d = {"actif": actif, "pret": actif and pret(), "seance": e, "modele": r["modele"], "mode": r["mode"],
         "modes": list(MODES), "image_docker": IMAGE, "image_presente": image_presente(), "modeles": modeles,
         "libre": libre(), "manque": manque, "conseil": conseil_place(manque) if manque else "",
         "deux_modeles": r["deux_modeles"], "cartes": nb_cartes(), "url": URL,
         "besoin_carte_mio": besoin_carte_mio(r), "carte_mio": min(memoire_cartes_mio())}
    if "--json" in args:
        print(json.dumps(d, ensure_ascii=False))
        return 0
    if actif:
        print(f"Studio en cours : {m['nom']}, mode « {r['mode']} », {'pret' if d['pret'] else 'chargement'} ; "
              "le modele de texte est arrete (ia-studio arreter pour le faire revenir).")
    else:
        print("Studio arrete (le modele de texte a les cartes).")
    print(f"vLLM-Omni ({IMAGE}) : {'telecharge' if d['image_presente'] else 'a telecharger (' + fr(TAILLE_IMAGE) + ')'}")
    for n, c in modeles.items():
        print(f"  {'[x]' if n == r['modele'] else '[ ]'} {n:22} {c['nom']} ({c['taille_go']:.1f} Go"
              f"{', telecharge' if c['installe'] else ''})")
    print(f"Disque : {fr(d['libre'])} libres." + (f" {d['conseil']}" if manque else ""))
    return 0


def catalogue(args):
    if "--json" in args:
        print(json.dumps(CATALOGUE, ensure_ascii=False))
    else:
        for n, c in CATALOGUE.items():
            print(f"{n:22} {c['nom']} ({c['taille_go']:.1f} Go) : {c['description']}")
    return 0


def main(argv):
    if not argv or argv[0] in ("-h", "--help", "aide"):
        print(__doc__.strip())
        return 0 if argv else 1
    actions = {"etat": etat, "catalogue": catalogue, "preparer": preparer, "demarrer": demarrer, "arreter": arreter,
               "options": options, "lancer": lancer, "retablir": retablir}
    if argv[0] not in actions:
        print(__doc__.strip(), file=sys.stderr)
        return 1
    return actions[argv[0]](argv[1:])


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Erreur as e:
        print(e, file=sys.stderr)
        sys.exit(1)
