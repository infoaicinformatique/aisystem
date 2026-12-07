#!/usr/bin/env python3
"""Gestionnaire des modeles telecharges (cache Hugging Face de vLLM : /opt/ia/huggingface).

  ia-modeles                          modeles installes, place sur le disque, telechargements
  ia-modeles liste --json             la meme chose, avec le catalogue (console web)
  ia-modeles catalogue                modeles verifies qui conviennent a 2 x RTX 5090
  ia-modeles telecharger <depot>      telecharge un modele (en arriere-plan avec --detache)
  ia-modeles annuler <depot>          arrete le telechargement (le deja-recu est garde pour reprendre)
  ia-modeles supprimer <depot>        supprime un modele du disque (jamais le modele en service)
  ia-modeles nettoyer                 supprime les fichiers que plus aucun modele n'utilise

Le telechargement verifie d'abord la place libre et l'acces au depot (jeton Hugging Face pour
les modeles a acces restreint : HF_TOKEN dans /etc/ia/vllm.env). Il ne recupere que les
fichiers utiles a vLLM (pas les doublons « original/ », « consolidated », GGUF...), se fait
dans l'image de vLLM (meme bibliotheque, donc meme organisation du cache que vLLM attend),
un seul a la fois, et reprend la ou il s'etait arrete s'il est interrompu.
"""
import fnmatch
import glob
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

HF_HOME = os.environ.get("IA_HF_HOME", "/opt/ia/huggingface")
HUB = os.path.join(HF_HOME, "hub")
ETC = os.environ.get("IA_ETC", "/etc/ia")
CONF = os.environ.get("IA_VLLM_CONF", f"{ETC}/vllm.conf")
ENV_VLLM = f"{ETC}/vllm.env"
ETAT = os.path.join(os.environ.get("IA_ETAT_DIR", "/var/lib/ia"), "telechargements")
BIN = os.environ.get("IA_BIN", "/usr/local/bin")
API = os.environ.get("IA_HF_API", "https://huggingface.co")
# Par defaut le telechargement se fait dans l'image de vLLM ; IA_PYTHON_HF : autre interpreteur (tests)
PYTHON_HF = os.environ.get("IA_PYTHON_HF")
CODE_HF = ("import json, sys\nfrom huggingface_hub import snapshot_download\n"
           "snapshot_download(sys.argv[1], ignore_patterns=json.loads(sys.argv[2]))\n")
MARGE = 10 * 10 ** 9   # place gardee libre apres un telechargement (journaux, images Docker...)
DEPOT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}/[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")
# Fichiers inutiles a vLLM : poids d'origine en double, formats pour d'autres moteurs
IGNORES = ["original/*", "metal/*", "*.pth", "*.gguf", "consolidated*.safetensors", "*.onnx", "onnx/*",
           "*.msgpack", "*.h5", "*.ot", "flax_model*", "tf_model*", "coreml/*", "openvino/*"]

# Modeles verifies (publics, sans restriction) qui tiennent sur 2 x 32 Go. Taille : fichiers utiles.
CATALOGUE = [
    ("Qwen/Qwen3.8-27B-FP8", 30.9, "Généraliste", "Qwen 3.8 27B (août 2026) en FP8 : le meilleur choix pour 2 cartes, mode réflexion, MTP intégré, contexte 256k."),
    ("nvidia/Qwen3.8-27B-NVFP4", 21.9, "Généraliste", "Le même au format 4 bits natif des RTX 50xx : tient sur une carte (une copie par carte)."),
    ("nvidia/Qwen3.6-35B-A3B-NVFP4", 23.4, "Rapide", "MoE 35B (3B actifs) en 4 bits natif : très rapide, tient sur une carte, MTP intégré."),
    ("Qwen/Qwen3.6-35B-A3B-FP8", 37.5, "Rapide", "Le même en FP8 : un peu plus précis, réparti sur les deux cartes."),
    ("Qwen/Qwen4-35B-A3B-FP8", 60.2, "Rapide", "Qwen 4 MoE 35B (3B actifs, décembre 2026) en FP8 : agents, contexte 1M, MTP intégré. "
     "39,7 Go sur les cartes, sa table n-gram (20 Go) reste en mémoire vive. Demande l'image vLLM « qwen4 »."),
    ("nvidia/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-NVFP4", 21.6, "Rapide", "Nemotron 3.5 de NVIDIA (MoE hybride Mamba) : très rapide sur les longs contextes."),
    ("nvidia/Gemma-4-31B-IT-NVFP4", 32.6, "Vision", "Gemma 4 31B de Google : multilingue, comprend les images et les documents scannés."),
    ("nvidia/Gemma-4-26B-A4B-NVFP4", 18.8, "Vision", "Gemma 4 MoE 26B (4B actifs) : rapide, comprend les images, tient sur une carte."),
    ("Qwen/Qwen3-Coder-30B-A3B-Instruct-FP8", 31.2, "Code", "Spécialisé en programmation et en appels d'outils (agents)."),
    ("openai/gpt-oss-20b", 13.8, "Léger", "Modèle ouvert d'OpenAI (MoE 21B, 4 bits) : très rapide, contexte 128k."),
    ("incoai/Qwen3.8-27B-DFlash2", 3.8, "Accélération", "Brouillon DFlash 2 pour Qwen 3.8 27B (toutes versions) : propose 7 tokens d'un coup, génération bien plus rapide."),
    ("incoai/Qwen3.6-35B-A3B-DFlash2", 1.1, "Accélération", "Brouillon DFlash 2 pour Qwen 3.6 35B-A3B (toutes versions)."),
    ("Qwen/Qwen-Image-2512", 57.7, "Studio images", "Création d'images sur les deux cartes (ia-studio) : pleine qualité, "
     "le meilleur pour le texte dans l'image. Le modèle de texte est arrêté pendant la séance."),
    ("Qwen/Qwen-Image-Edit-2511", 57.7, "Studio images", "Retouche d'images sur les deux cartes (ia-studio), pleine qualité."),
]



def fr(x):
    """Nombre a la francaise (virgule decimale)."""
    return f"{x:.1f}".replace(".", ",")


# ================================================================ outils

def lire_conf(chemin):
    v = {}
    try:
        with open(chemin, encoding="utf-8") as f:
            for l in f:
                l = l.strip()
                if l and not l.startswith("#") and "=" in l:
                    k, x = l.split("=", 1)
                    v[k.strip()] = x.strip().strip('"').strip("'")
    except OSError:
        pass
    return v


def jeton_hf():
    return lire_conf(ENV_VLLM).get("HF_TOKEN") or os.environ.get("HF_TOKEN") or None


def dossier(depot):
    return os.path.join(HUB, "models--" + depot.replace("/", "--"))


def fichier_etat(depot):
    return os.path.join(ETAT, depot.replace("/", "--") + ".json")


def lire_etat(depot):
    try:
        with open(fichier_etat(depot), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def ecrire_etat(depot, **valeurs):
    os.makedirs(ETAT, exist_ok=True)
    e = lire_etat(depot) or {"depot": depot}
    e.update(valeurs, maj=time.time())
    tmp = fichier_etat(depot) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(e, f, ensure_ascii=False)
    os.replace(tmp, fichier_etat(depot))
    return e


def vivant(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, TypeError, ValueError):
        return False


def fichiers_reels(chemin):
    """Fichiers reellement occupes par un modele. Les liens sont suivis : les versions recentes de
    huggingface_hub rangent les gros fichiers dans un magasin partage et dedoublonne (hub/blobs)."""
    vus = set()
    for racine, _, fichiers in os.walk(chemin):
        for f in fichiers:
            p = os.path.realpath(os.path.join(racine, f))
            if os.path.isfile(p):
                vus.add(p)
    return vus


def octets_sur_disque(chemin):
    total = 0
    for p in fichiers_reels(chemin):
        try:
            total += os.stat(p).st_blocks * 512
        except OSError:
            pass
    return total


def octets_recus(chemin):
    total = 0
    for p in fichiers_reels(chemin):
        try:
            total += os.path.getsize(p)
        except OSError:
            pass
    return total


def occupation(chemin):
    """Place occupee par tout un dossier (liens non suivis) : mesure la progression d'un telechargement."""
    total = 0
    for racine, _, fichiers in os.walk(chemin):
        for f in fichiers:
            try:
                total += os.lstat(os.path.join(racine, f)).st_blocks * 512
            except OSError:
                pass
    return total


def disque():
    os.makedirs(HF_HOME, exist_ok=True)
    st = os.statvfs(HF_HOME)
    return {"libre": st.f_bavail * st.f_frsize, "total": st.f_blocks * st.f_frsize}


def infos_depot(depot):
    """Fichiers utiles du depot et leur taille totale, via l'API de Hugging Face."""
    req = urllib.request.Request(f"{API}/api/models/{depot}?blobs=true", headers={"User-Agent": "ia-station"})
    jeton = jeton_hf()
    if jeton:
        req.add_header("Authorization", f"Bearer {jeton}")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            info = json.load(r)
    except urllib.error.HTTPError as e:
        if e.code in (401, 404):
            raise SystemExit(f"Dépôt introuvable sur huggingface.co : {depot}"
                             + ("" if jeton else " (s'il est privé, enregistrez votre jeton Hugging Face)"))
        raise SystemExit(f"Hugging Face a répondu {e.code} pour {depot}.")
    except OSError as e:
        raise SystemExit(f"Hugging Face injoignable : {e}")
    if info.get("gated") and not jeton:
        raise SystemExit(f"Accès restreint : acceptez les conditions de {depot} sur huggingface.co, "
                         "puis enregistrez votre jeton Hugging Face (console, gestion des modèles).")
    fichiers = [s for s in info.get("siblings", []) if s.get("rfilename")]
    noms = [s["rfilename"] for s in fichiers]
    ignores = IGNORES + (["*.bin", "*.pt"] if any(n.endswith(".safetensors") for n in noms) else [])
    utiles = [s for s in fichiers if not any(fnmatch.fnmatch(s["rfilename"], p) for p in ignores)]
    if not any(s["rfilename"] in ("config.json", "model_index.json") for s in utiles):
        raise SystemExit(f"{depot} n'est pas un modèle utilisable par vLLM (pas de config.json).")
    return {"taille": sum(s.get("size") or 0 for s in utiles), "ignores": ignores}


def en_service():
    """Modeles utilises : principal et son brouillon, second modele, services des documents."""
    actifs = set()
    station = lire_conf(os.path.join(os.path.dirname(CONF), "station.conf"))
    confs = [lire_conf(CONF)]
    if station.get("IA_DEUX_MODELES") == "oui":
        confs.append(lire_conf(os.path.join(os.path.dirname(CONF), "vllm2.conf")))
    for c in confs:
        actifs.add(c.get("VLLM_MODELE", ""))
        if c.get("VLLM_SPECULATIF") in ("eagle3", "dflash") and c.get("VLLM_SPEC_BROUILLON"):
            actifs.add(c["VLLM_SPEC_BROUILLON"])
    if station.get("IA_RAG", "oui") == "oui":
        actifs |= {"Qwen/Qwen3-Embedding-0.6B", "BAAI/bge-reranker-v2-m3"}
    if subprocess.run(["systemctl", "is-active", "--quiet", "ia-studio"], capture_output=True).returncode == 0:
        actifs.add({"qwen-image-edit-2511": "Qwen/Qwen-Image-Edit-2511"}.get(station.get("IA_STUDIO_MODELE"), "Qwen/Qwen-Image-2512"))
    return actifs - {""}


def point_de_retour():
    try:
        r = subprocess.run([f"{BIN}/ia-instantane", "etat", "--json"], capture_output=True, text=True, timeout=20)
        return json.loads(r.stdout or "null")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


# ================================================================ inventaire

def telechargements():
    res = []
    for f in sorted(glob.glob(os.path.join(ETAT, "*.json"))):
        try:
            with open(f, encoding="utf-8") as fh:
                e = json.load(fh)
        except (OSError, ValueError):
            continue
        if e.get("etat") == "en_cours" and e.get("pid") and not vivant(e["pid"]):
            e["etat"], e["message"] = "echec", "interrompu (redémarrage ?) : relancez pour reprendre"
        res.append(e)
    return res


def installes(telech):
    actifs = en_service()
    en_cours = {t["depot"] for t in telech if t.get("etat") == "en_cours"}
    liste = []
    for d in sorted(glob.glob(os.path.join(HUB, "models--*"))):
        depot = os.path.basename(d)[len("models--"):].replace("--", "/", 1)
        configs = glob.glob(os.path.join(d, "snapshots", "*", "config.json"))
        images = glob.glob(os.path.join(d, "snapshots", "*", "model_index.json"))   # modele d'images (studio)
        cfg = {}
        if configs:
            try:
                with open(configs[0], encoding="utf-8") as f:
                    cfg = json.load(f)
            except (OSError, ValueError):
                pass
        archis = " ".join(cfg.get("architectures") or [])
        nature = "brouillon" if (cfg.get("speculators_model_type") or "Eagle" in archis or "DFlash" in archis) else \
            ("embeddings" if re.search(r"Embedding|BertModel|XLMRobertaModel", archis + depot) else "modèle")
        if images and not configs:
            nature = "images"
        incomplet = not (configs or images) or bool(glob.glob(os.path.join(d, "blobs", "*.incomplete")))
        etat = lire_etat(depot)
        if etat and etat.get("etat") in ("annule", "echec"):
            incomplet = True
        liste.append({"depot": depot, "octets": octets_sur_disque(d), "en_service": depot in actifs,
                      "complet": not incomplet and depot not in en_cours, "telechargement": depot in en_cours,
                      "nature": nature})
    return liste


def inventaire():
    telech = telechargements()
    inst = installes(telech)
    noms = {m["depot"] for m in inst if m["complet"]}
    pdr = point_de_retour()
    return {
        "disque": disque(), "modeles": inst, "telechargements": telech,
        "catalogue": [{"depot": c[0], "taille_go": c[1], "categorie": c[2], "description": c[3],
                       "installe": c[0] in noms} for c in CATALOGUE],
        "point_de_retour": bool(pdr and pdr.get("existe")),
        "jeton_hf": bool(jeton_hf()),
    }


# ================================================================ actions

def telecharger(depot, detache):
    if not DEPOT.match(depot):
        raise SystemExit("Nom de dépôt invalide (forme attendue : Organisation/Modèle).")
    for t in telechargements():
        if t.get("etat") == "en_cours":
            raise SystemExit(f"Un téléchargement est déjà en cours ({t['depot']}) : attendez sa fin ou arrêtez-le.")
    info = infos_depot(depot)
    manque = max(0, info["taille"] - octets_recus(dossier(depot)))
    libre = disque()["libre"]
    if manque + MARGE > libre:
        raise SystemExit(f"Pas assez de place : il faut {fr(manque / 1e9)} Go (plus {MARGE // 10 ** 9} Go de marge), "
                         f"il reste {fr(libre / 1e9)} Go. Supprimez un modèle inutilisé.")
    ecrire_etat(depot, etat="en_cours", total=info["taille"], recu=octets_recus(dossier(depot)),
                debut=time.time(), message="", pid=None)
    if not detache:
        executer_telechargement(depot)
        return
    cmd = [sys.executable, os.path.abspath(__file__), "_telecharger", depot]
    unite = "ia-telechargement-" + re.sub(r"[^a-z0-9]+", "-", depot.lower()).strip("-")[:60]
    if shutil.which("systemd-run") and os.path.isdir("/run/systemd/system"):
        # Unite systemd a part : le telechargement survit a un redemarrage de la console
        subprocess.run(["systemd-run", "--quiet", "--collect", f"--unit={unite}", "--property=Nice=10",
                        *[f"--setenv={k}={v}" for k, v in os.environ.items() if k.startswith("IA_")], *cmd], check=True)
    else:
        subprocess.Popen(cmd, start_new_session=True, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print(f"Téléchargement de {depot} lancé ({fr(info['taille'] / 1e9)} Go).")


def executer_telechargement(depot):
    """Le telechargement lui-meme : sous-processus, progression mesuree sur le disque."""
    info = infos_depot(depot)
    deja = octets_recus(dossier(depot))
    depart = occupation(HF_HOME)
    jeton = jeton_hf()
    env = {**os.environ, "HF_HOME": HF_HOME, "HF_HUB_DISABLE_PROGRESS_BARS": "1", "HF_HUB_DISABLE_TELEMETRY": "1"}
    if jeton:
        env["HF_TOKEN"] = jeton   # par l'environnement : jamais visible dans la liste des processus
    args = [depot, json.dumps(info["ignores"])]
    if PYTHON_HF:
        cmd = [PYTHON_HF, "-c", CODE_HF, *args]
    else:
        image = lire_conf(CONF).get("VLLM_IMAGE")
        if not image:
            ecrire_etat(depot, etat="echec", message="image vLLM inconnue")
            raise SystemExit("Image vLLM inconnue (/etc/ia/vllm.conf) : téléchargement impossible.")
        cmd = ["docker", "run", "--rm", "--name", "ia-telechargement", "-v", f"{HF_HOME}:/root/.cache/huggingface",
               "-e", "HF_HUB_DISABLE_PROGRESS_BARS=1", "-e", "HF_HUB_DISABLE_TELEMETRY=1",
               *(["-e", "HF_TOKEN"] if jeton else []), "--entrypoint", "python3", image, "-c", CODE_HF, *args]
    proc = subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)
    ecrire_etat(depot, pid=os.getpid(), etat="en_cours", total=info["taille"], recu=deja)

    def arret(*_):
        proc.terminate()
        if not PYTHON_HF:
            subprocess.run(["docker", "kill", "ia-telechargement"], capture_output=True)
        try:
            proc.wait(15)
        except subprocess.TimeoutExpired:
            proc.kill()
        ecrire_etat(depot, etat="annule", message="arrêté (le déjà-reçu est gardé pour reprendre)",
                    recu=octets_recus(dossier(depot)))
        os._exit(0)
    signal.signal(signal.SIGTERM, arret)
    fin = threading.Event()

    def suivi():
        while not fin.wait(3):
            recu = deja + max(0, occupation(HF_HOME) - depart)
            ecrire_etat(depot, recu=min(recu, int(info["taille"] * 0.99)))
    threading.Thread(target=suivi, daemon=True).start()
    sortie = proc.communicate()[0] or ""
    fin.set()
    if proc.returncode:
        lignes = [l for l in sortie.strip().splitlines() if l.strip()] or [f"code {proc.returncode}"]
        ecrire_etat(depot, etat="echec", message=lignes[-1][-300:], recu=octets_recus(dossier(depot)))
        raise SystemExit(f"Échec du téléchargement de {depot} : {lignes[-1][-300:]}")
    # Morceaux laisses par un essai interrompu : la reprise les a remplaces, ils ne servent plus
    for p in glob.glob(os.path.join(dossier(depot), "blobs", "*.incomplete")):
        try:
            os.remove(p)
        except OSError:
            pass
    nettoyer()
    ecrire_etat(depot, etat="termine", recu=octets_recus(dossier(depot)), fini=time.time(), message="")
    print(f"{depot} téléchargé ({fr(octets_sur_disque(dossier(depot)) / 1e9)} Go).")


def annuler(depot):
    e = lire_etat(depot)
    if not e or e.get("etat") != "en_cours" or not vivant(e.get("pid")):
        raise SystemExit(f"Aucun téléchargement en cours pour {depot}.")
    os.kill(int(e["pid"]), signal.SIGTERM)
    for _ in range(80):
        if not vivant(e["pid"]):
            break
        time.sleep(0.25)
    print(f"Téléchargement de {depot} arrêté. Relancez-le pour reprendre, ou supprimez le modèle pour libérer la place.")


def nettoyer(candidats=None):
    """Supprime les fichiers du magasin partage qu'aucun modele n'utilise plus. Renvoie les octets liberes."""
    if candidats is None:
        candidats = {p for p in glob.glob(os.path.join(HUB, "blobs", "*", "*"))
                     if not p.endswith((".refs", ".lock", ".incomplete"))}
    utilises = set()
    for m in glob.glob(os.path.join(HUB, "models--*")):
        utilises |= fichiers_reels(m)
    libere = 0
    for p in candidats:
        if p in utilises or not os.path.isfile(p):
            continue
        try:
            libere += os.stat(p).st_blocks * 512
        except OSError:
            pass
        for f in (p, p + ".refs", p + ".lock"):
            try:
                os.remove(f)
            except OSError:
                pass
    return libere


def supprimer(depot):
    if not DEPOT.match(depot):
        raise SystemExit("Nom de dépôt invalide.")
    if depot in en_service():
        raise SystemExit(f"{depot} est en service : choisissez d'abord un autre modèle.")
    e = lire_etat(depot)
    if e and e.get("etat") == "en_cours" and vivant(e.get("pid")):
        raise SystemExit(f"{depot} est en cours de téléchargement : arrêtez-le d'abord.")
    d = dossier(depot)
    if not os.path.isdir(d):
        raise SystemExit(f"{depot} n'est pas installé.")
    avant = disque()["libre"]
    partages = {p for p in fichiers_reels(d) if not p.startswith(os.path.realpath(d) + os.sep)}
    shutil.rmtree(d)
    shutil.rmtree(os.path.join(HUB, ".locks", "models--" + depot.replace("/", "--")), ignore_errors=True)
    nettoyer(partages)
    try:
        os.remove(fichier_etat(depot))
    except OSError:
        pass
    print(f"{depot} supprimé : {fr((disque()['libre'] - avant) / 1e9)} Go libérés.")


def afficher():
    inv = inventaire()
    d = inv["disque"]
    print(f"Disque des modèles : {d['libre'] / 1e9:.0f} Go libres sur {d['total'] / 1e9:.0f} Go")
    print("\nInstallés :" if inv["modeles"] else "\nAucun modèle installé.")
    for m in inv["modeles"]:
        etat = "en service" if m["en_service"] else ("téléchargement en cours" if m["telechargement"]
                                                     else ("" if m["complet"] else "incomplet"))
        print(f"  {m['depot']:60} {m['octets'] / 1e9:6.1f} Go  {m['nature']:10} {etat}")
    for t in inv["telechargements"]:
        if t.get("etat") in ("en_cours", "echec", "annule"):
            pct = 100 * (t.get("recu") or 0) / t["total"] if t.get("total") else 0
            print(f"  -> {t['depot']} : {t['etat']} {pct:.0f} % {t.get('message', '')}")
    print("\nCatalogue (sudo ia-modeles telecharger <depot>) :")
    for c in inv["catalogue"]:
        print(f"  {c['depot']:60} {c['taille_go']:5.1f} Go  {c['categorie']:12} {'installé' if c['installe'] else ''}")


def main():
    a = sys.argv[1:]
    try:
        if not a:
            afficher()
        elif a[0] == "liste" and a[1:] == ["--json"]:
            print(json.dumps(inventaire(), ensure_ascii=False))
        elif a[0] == "catalogue":
            for c in CATALOGUE:
                print(f"{c[0]:60} {c[1]:5.1f} Go  {c[2]:12} {c[3]}")
        elif a[0] == "telecharger" and len(a) in (2, 3):
            telecharger(a[1], "--detache" in a[2:])
        elif a[0] == "_telecharger" and len(a) == 2:
            executer_telechargement(a[1])
        elif a[0] == "annuler" and len(a) == 2:
            annuler(a[1])
        elif a[0] == "supprimer" and len(a) == 2:
            supprimer(a[1])
        elif a[0] == "nettoyer":
            print(f"Fichiers orphelins supprimés : {fr(nettoyer() / 1e9)} Go libérés.")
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
