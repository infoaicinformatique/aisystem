#!/usr/bin/env python3
"""Adapter un modele a vos donnees (LoRA) : entrainement sur la machine, puis service par vLLM sous un
nom a lui, a cote du modele « local » (meme memoire graphique, pas de second modele a charger).

  ia-lora etat [--json]                       jeux de donnees, adaptateurs, entrainement en cours
  ia-lora donnees <nom> <fichier ou dossier>  importe des exemples (voir les formats plus bas)
  ia-lora donnees-supprimer <nom>
  ia-lora base [--json]                       modele de base a entrainer pour le modele en service
  ia-lora entrainer <nom> --donnees <jeu> [--base <depot>] [--epoques 2] [--rang 16]
                    [--contexte 2048] [--taux 0.0002] [--detache]
  ia-lora arreter                             arrete l'entrainement en cours (le moteur repart)
  ia-lora activer <nom> | desactiver <nom>    sert (ou plus) l'adaptateur sous le nom <nom>
  ia-lora supprimer <nom>

Formats des exemples :
  .jsonl / .json  {"messages": [{"role": "user", "content": ...}, {"role": "assistant", ...}]}
                  ou {"question": ..., "reponse": ...} (aussi instruction/output, prompt/completion)
                  ou {"texte": ...}
  .csv            colonnes question et reponse (ou instruction/output, prompt/completion)
  .txt .md .docx .pdf, ou un dossier de ces fichiers : vos textes (style, vocabulaire, connaissances)

Pendant l'entrainement, le moteur d'inference est arrete (les deux cartes servent a l'entrainement), puis
relance a la fin, reussie ou non. L'entrainement se fait sur la version d'origine (BF16) du modele en
service, en 4 bits (QLoRA) au-dela de 16 milliards de parametres ; l'adaptateur s'applique ensuite au
modele en service, meme quantifie (FP8, NVFP4). Dossiers : /opt/ia/lora (donnees, adaptateurs).
"""
import csv
import fcntl
import glob
import hashlib
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile

ETC = os.environ.get("IA_ETC", "/etc/ia")
ETAT_DIR = os.environ.get("IA_ETAT_DIR", "/var/lib/ia")
JOURNAUX = os.environ.get("IA_JOURNAL_DIR", "/var/log/ia")
BIN = os.environ.get("IA_BIN", "/usr/local/bin")
LIB = os.environ.get("IA_LIB", "/usr/local/lib/ia")
RACINE = os.environ.get("IA_LORA_RACINE", "/opt/ia/lora")
HF_HOME = os.environ.get("IA_HF_HOME", "/opt/ia/huggingface")
API_HF = os.environ.get("IA_HF_API", "https://huggingface.co")
CONF = os.environ.get("IA_VLLM_CONF", f"{ETC}/vllm.conf")
STATION = f"{ETC}/station.conf"
DONNEES = f"{RACINE}/donnees"
ADAPTATEURS = f"{RACINE}/adaptateurs"
TRAVAIL = f"{RACINE}/travail"
ENVOIS = f"{RACINE}/envois"
ETAT = f"{ETAT_DIR}/lora/entrainement.json"
CACHE_BASES = f"{ETAT_DIR}/lora/bases.json"
JOURNAL = f"{JOURNAUX}/lora.log"
SCRIPT = f"{LIB}/ia-lora-entrainer.py"
VERROU_MOTEUR = os.environ.get("IA_VERROU_MOTEUR", "/run/lock/ia-moteur.lock")
CONTENEUR = "ia-lora"
TEST = os.environ.get("IA_LORA_TEST") == "1"
NOM = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
DEPOT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*")
QUANTIFIE = re.compile(r"[-_.](fp8|nvfp4|fp4|mxfp4|awq|gptq|int4|int8|w4a16|w8a8|4bit|8bit|bnb|gguf|dynamic)", re.I)
SEUIL_QLORA = 16e9        # parametres : au-dela, modele de base charge en 4 bits
RANGS = (8, 16, 32, 64)
NOMS_RESERVES = {"local", "second", "default"}
Q = ("question", "instruction", "prompt", "entree", "input_text", "demande")
R = ("reponse", "réponse", "response", "output", "completion", "answer", "sortie")
VERSIONS = "peft==0.22.0 trl==1.19.0 bitsandbytes==0.50.2 datasets==5.2.0 accelerate==1.16.0"
DOCKERFILE = f"""\
ARG BASE
FROM $BASE
# Memes torch et transformers que vLLM (compiles pour les cartes Blackwell) : seules les bibliotheques
# d'entrainement s'ajoutent
RUN python3 -m pip freeze | grep -iE '^(torch|transformers|tokenizers|safetensors|huggingface.hub|numpy)==' > /tmp/fige.txt \\
 && python3 -m pip install --no-cache-dir -c /tmp/fige.txt {VERSIONS}
"""


class Erreur(Exception):
    pass


def dire(*a):
    print(*a, flush=True)


def executer(*cmd, check=True, timeout=600):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if check and r.returncode:
        raise Erreur(f"{os.path.basename(cmd[0])} {' '.join(cmd[1:3])} : {(r.stderr or r.stdout).strip()[-600:]}")
    return r.stdout


def lire_conf(chemin):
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


def lire_json(chemin, defaut=None):
    try:
        with open(chemin, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return defaut


def ecrire_json(chemin, valeur):
    os.makedirs(os.path.dirname(chemin), exist_ok=True)
    tmp = chemin + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(valeur, f, ensure_ascii=False, indent=1)
    os.replace(tmp, chemin)


def nom_valide(nom, quoi="Nom"):
    if not NOM.fullmatch(str(nom or "")):
        raise Erreur(f"{quoi} invalide : minuscules, chiffres, - et _ (32 au plus), par exemple « support-client ».")
    return nom


def webhook(evenement, titre, texte="", gravite="info"):
    outil = f"{BIN}/ia-webhooks"
    if os.access(outil, os.X_OK):
        subprocess.run([outil, "emettre", evenement, titre, texte, "--gravite", gravite],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15, check=False)


# ================================================================ jeux de donnees
def texte_docx(chemin):
    with zipfile.ZipFile(chemin) as z:
        xml = z.read("word/document.xml").decode("utf-8", "replace")
    xml = re.sub(r"</w:p>", "\n", xml)
    xml = re.sub(r"<w:tab/>", "\t", xml)
    texte = re.sub(r"<[^>]+>", "", xml)
    return re.sub(r"&amp;", "&", re.sub(r"&lt;", "<", re.sub(r"&gt;", ">", re.sub(r"&quot;", '"', re.sub(r"&apos;", "'", texte)))))


def texte_fichier(chemin):
    ext = os.path.splitext(chemin)[1].lower()
    if ext == ".docx":
        return texte_docx(chemin)
    if ext == ".pdf":
        if not shutil.which("pdftotext"):
            raise Erreur("Lecture des PDF : paquet poppler-utils absent (sudo apt install poppler-utils).")
        return executer("pdftotext", "-layout", "-enc", "UTF-8", chemin, "-", timeout=300)
    with open(chemin, "rb") as f:
        brut = f.read()
    for codage in ("utf-8", "cp1252"):
        try:
            return brut.decode(codage)
        except UnicodeDecodeError:
            continue
    return brut.decode("latin-1")


def morceaux(texte, taille=4000):
    """Textes coupes en morceaux d'environ 1 000 tokens, aux limites de paragraphes."""
    paragraphes = [p.strip() for p in re.split(r"\n\s*\n", texte.replace("\r", "")) if p.strip()]
    res, courant = [], ""
    for p in paragraphes:
        while len(p) > taille:
            coupe = p.rfind(". ", 0, taille)
            coupe = coupe + 1 if coupe > taille // 2 else taille
            if courant:
                res.append(courant)
                courant = ""
            res.append(p[:coupe].strip())
            p = p[coupe:].strip()
        if courant and len(courant) + len(p) > taille:
            res.append(courant)
            courant = ""
        courant = f"{courant}\n\n{p}" if courant else p
    if courant:
        res.append(courant)
    return [m for m in res if len(m) >= 200]


def cle(d, noms):
    for n in noms:
        for k, v in d.items():
            if k.lower() == n and isinstance(v, str) and v.strip():
                return v.strip()
    return None


def exemple(d, ligne):
    """Un exemple normalise : {"messages": [...]} ou {"text": ...}."""
    if not isinstance(d, dict):
        raise Erreur(f"exemple {ligne} : objet JSON attendu.")
    if "messages" in d:
        msgs = d["messages"]
        if not isinstance(msgs, list) or not msgs:
            raise Erreur(f"exemple {ligne} : « messages » doit être une liste non vide.")
        propres = []
        for m in msgs:
            role, contenu = (m or {}).get("role"), (m or {}).get("content")
            if role not in ("system", "user", "assistant") or not isinstance(contenu, str) or not contenu.strip():
                raise Erreur(f"exemple {ligne} : chaque message a un rôle system, user ou assistant et un texte.")
            propres.append({"role": role, "content": contenu})
        if propres[-1]["role"] != "assistant" or not any(m["role"] == "user" for m in propres):
            raise Erreur(f"exemple {ligne} : la conversation doit contenir une question et finir par la réponse (assistant).")
        return {"messages": propres}
    texte = cle(d, ("texte", "text", "contenu", "content"))
    q, r = cle(d, Q), cle(d, R)
    if q and r:
        msgs = []
        systeme = cle(d, ("systeme", "système", "system"))
        if systeme:
            msgs.append({"role": "system", "content": systeme})
        contexte = cle(d, ("input", "contexte"))
        msgs += [{"role": "user", "content": q + (f"\n\n{contexte}" if contexte else "")}, {"role": "assistant", "content": r}]
        return {"messages": msgs}
    if texte:
        return {"text": texte}
    raise Erreur(f"exemple {ligne} : champs attendus « messages », « question » et « reponse », ou « texte ».")


def lire_exemples(source):
    if os.path.isdir(source):
        fichiers = sorted(f for f in glob.glob(os.path.join(source, "**", "*"), recursive=True)
                          if os.path.isfile(f) and os.path.splitext(f)[1].lower() in (".txt", ".md", ".docx", ".pdf"))
        if not fichiers:
            raise Erreur("Aucun fichier .txt, .md, .docx ou .pdf dans ce dossier.")
        return [{"text": m} for f in fichiers for m in morceaux(texte_fichier(f))]
    if not os.path.isfile(source):
        raise Erreur(f"Fichier introuvable : {source}")
    ext = os.path.splitext(source)[1].lower()
    if ext in (".txt", ".md", ".docx", ".pdf"):
        return [{"text": m} for m in morceaux(texte_fichier(source))]
    texte = texte_fichier(source)
    if ext == ".csv":
        try:
            dialecte = csv.Sniffer().sniff(texte[:4096], delimiters=",;\t")
        except csv.Error:
            dialecte = csv.excel
        return [exemple(d, i + 2) for i, d in enumerate(csv.DictReader(io.StringIO(texte), dialect=dialecte))]
    if ext == ".json":
        try:
            d = json.loads(texte)
        except ValueError as e:
            raise Erreur(f"JSON invalide : {e}")
        return [exemple(x, i + 1) for i, x in enumerate(d if isinstance(d, list) else [d])]
    if ext == ".jsonl":
        res = []
        for i, ligne in enumerate(texte.splitlines()):
            if ligne.strip():
                try:
                    res.append(exemple(json.loads(ligne), i + 1))
                except ValueError as e:
                    raise Erreur(f"ligne {i + 1} : JSON invalide ({e}).")
        return res
    raise Erreur("Format non reconnu : .jsonl, .json, .csv, .txt, .md, .docx, .pdf ou un dossier.")


def importer(nom, source):
    nom_valide(nom, "Nom du jeu de données")
    exemples = lire_exemples(source)
    if len(exemples) < 5:
        raise Erreur(f"Seulement {len(exemples)} exemple(s) : il en faut au moins 5 (50 à quelques milliers conseillés).")
    types = {"messages" if "messages" in e else "text" for e in exemples}
    if len(types) > 1:
        raise Erreur("Mélange de conversations et de textes : faites deux jeux de données séparés.")
    caracteres = sum(sum(len(m["content"]) for m in e["messages"]) if "messages" in e else len(e["text"]) for e in exemples)
    os.makedirs(DONNEES, exist_ok=True)
    chemin = f"{DONNEES}/{nom}.jsonl"
    with open(chemin + ".tmp", "w", encoding="utf-8") as f:
        for e in exemples:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")
    os.replace(chemin + ".tmp", chemin)
    meta = {"nom": nom, "type": "conversations" if types == {"messages"} else "textes", "exemples": len(exemples),
            "caracteres": caracteres, "tokens_estimes": int(caracteres / 3.5), "source": os.path.basename(source.rstrip("/")),
            "date": time.strftime("%Y-%m-%d %H:%M")}
    ecrire_json(f"{DONNEES}/{nom}.json", meta)
    conseil = " (peu d'exemples : 200 ou plus donnent un résultat plus net)" if len(exemples) < 50 else ""
    tokens = f"{meta['tokens_estimes']:,}".replace(",", " ")
    dire(f"Jeu « {nom} » : {len(exemples)} {meta['type']}, environ {tokens} tokens{conseil}.")
    return meta


def jeux():
    res = []
    for f in sorted(glob.glob(f"{DONNEES}/*.json")):
        m = lire_json(f)
        if m and os.path.exists(f[:-5] + ".jsonl"):
            res.append(m)
    return res


# ================================================================ modele de base
def api_hf(depot):
    jeton = lire_conf(f"{ETC}/vllm.env").get("HF_TOKEN", "")
    req = urllib.request.Request(f"{API_HF}/api/models/{depot}", headers={"Authorization": f"Bearer {jeton}"} if jeton else {})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def base_pour(depot):
    """Version d'origine (non quantifiee) d'un modele : carte du modele (base_model), sinon le nom."""
    cache = lire_json(CACHE_BASES, {})
    if depot in cache:
        return cache[depot]
    courant, info = depot, None
    for _ in range(3):
        try:
            info = api_hf(courant)
        except (OSError, ValueError):
            info = None
            break
        carte = info.get("cardData") or {}
        bases = carte.get("base_model")
        bases = [bases] if isinstance(bases, str) else (bases or [])
        relation = str(carte.get("base_model_relation") or "")
        if not (QUANTIFIE.search(courant) or relation == "quantized") or not bases:
            break
        courant = bases[0]
        info = None
    if info is None and QUANTIFIE.search(courant):
        courant = re.sub(r"(?i)[-_.](fp8|nvfp4|fp4|mxfp4|awq|gptq|int4|int8|w4a16|w8a8|4bit|8bit|bnb|dynamic)\b.*$", "", courant)
        courant = re.sub(r"^nvidia/", "Qwen/", courant) if "qwen" in courant.lower() else courant
        try:
            info = api_hf(courant)
        except (OSError, ValueError):
            info = None
    parametres = ((info or {}).get("safetensors") or {}).get("total")
    res = {"servi": depot, "base": courant, "parametres": parametres,
           "qlora": bool(parametres and parametres > SEUIL_QLORA) or parametres is None,
           "taille_go": round(parametres * 2 / 1e9) if parametres else None,
           "verifie": info is not None}
    if info is not None:
        cache[depot] = res
        ecrire_json(CACHE_BASES, cache)
    return res


def base_installee(depot):
    d = os.path.join(HF_HOME, "hub", "models--" + depot.replace("/", "--"))
    return bool(glob.glob(f"{d}/snapshots/*/config.json")) and not glob.glob(f"{d}/blobs/*.incomplete")


def modele_servi():
    return lire_conf(CONF).get("VLLM_MODELE", "")


# ================================================================ entrainement
def vivant(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError, TypeError):
        return False


def entrainement():
    e = lire_json(ETAT)
    if not e:
        return None
    p = lire_json(f"{TRAVAIL}/{e['nom']}/progression.json") or lire_json(f"{ADAPTATEURS}/{e['nom']}/progression.json") or {}
    e["progression"] = p
    if e.get("etat") in ("preparation", "telechargement", "image", "entrainement") and not vivant(e.get("pid")):
        e["etat"], e["message"] = "echec", "interrompu (redémarrage de la machine ?)"
    return e


def image_entrainement():
    image_vllm = lire_conf(CONF).get("VLLM_IMAGE") or ""
    if not image_vllm:
        raise Erreur("Image de vLLM inconnue (VLLM_IMAGE dans /etc/ia/vllm.conf).")
    ident = executer("docker", "image", "inspect", "-f", "{{.Id}}", image_vllm, check=False).strip()
    if not ident:
        dire(f"Téléchargement de l'image de vLLM ({image_vllm})...")
        executer("docker", "pull", "-q", image_vllm, timeout=3600)
        ident = executer("docker", "image", "inspect", "-f", "{{.Id}}", image_vllm).strip()
    tag = "ia-lora:" + hashlib.sha256((ident + DOCKERFILE).encode()).hexdigest()[:12]
    if executer("docker", "image", "inspect", tag, check=False).strip() in ("", "[]"):
        dire("Préparation de l'image d'entraînement (vLLM + PEFT, TRL, bitsandbytes ; quelques minutes, une seule fois)...")
        with tempfile.TemporaryDirectory() as d:
            with open(f"{d}/Dockerfile", "w") as f:
                f.write(DOCKERFILE)
            executer("docker", "build", "-q", "--build-arg", f"BASE={image_vllm}", "-t", tag, d, timeout=3600)
        for ancienne in executer("docker", "images", "--format", "{{.Repository}}:{{.Tag}}", "ia-lora", check=False).split():
            if ancienne != tag:
                executer("docker", "rmi", ancienne, check=False)
    return tag


def services_gpu_actifs():
    actifs = [s for s in ("vllm", "vllm2") if subprocess.run(["systemctl", "is-active", "-q", s]).returncode == 0]
    conteneurs = []
    for nom in executer("docker", "ps", "--format", "{{.Names}}", check=False).split():
        if nom in ("vllm", "vllm2", CONTENEUR):
            continue
        gpu = executer("docker", "inspect", "-f", "{{json .HostConfig.DeviceRequests}}", nom, check=False)
        if "gpu" in gpu.lower():
            conteneurs.append(nom)
    return actifs, conteneurs


def entrainer(nom, jeu, base=None, epoques=2, rang=16, contexte=2048, taux=2e-4):
    nom_valide(nom, "Nom de l'adaptateur")
    if nom in NOMS_RESERVES:
        raise Erreur(f"« {nom} » est réservé : choisissez un autre nom.")
    nom_valide(jeu, "Jeu de données")
    meta_jeu = lire_json(f"{DONNEES}/{jeu}.json")
    if not meta_jeu or not os.path.exists(f"{DONNEES}/{jeu}.jsonl"):
        raise Erreur(f"Jeu de données « {jeu} » introuvable (ia-lora donnees {jeu} <fichier>).")
    if os.path.exists(f"{ADAPTATEURS}/{nom}"):
        raise Erreur(f"L'adaptateur « {nom} » existe déjà : supprimez-le ou choisissez un autre nom.")
    if not (1 <= epoques <= 10) or rang not in RANGS or not (512 <= contexte <= 16384) or not (1e-6 <= taux <= 1e-3):
        raise Erreur(f"Réglages hors limites : époques 1 à 10, rang {'/'.join(map(str, RANGS))}, contexte 512 à 16384, taux 1e-6 à 1e-3.")
    e = entrainement()
    if e and e.get("etat") not in ("termine", "echec", "arrete"):
        raise Erreur(f"Un entraînement est déjà en cours (« {e['nom']} »).")
    infos = base_pour(base) if base else base_pour(modele_servi())
    if base:
        if not DEPOT.fullmatch(base):
            raise Erreur("Modèle de base : forme Organisation/Modèle attendue.")
        infos["base"] = base
    base = infos["base"]
    verrou = open(VERROU_MOTEUR, "w")
    try:
        fcntl.flock(verrou, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise Erreur("Une autre opération sur le moteur est en cours (réglage, comparaison, mise à jour) : réessayez après.")

    travail = f"{TRAVAIL}/{nom}"
    shutil.rmtree(travail, ignore_errors=True)
    os.makedirs(travail)
    debut = time.time()
    etat = {"nom": nom, "jeu": jeu, "base": base, "pid": os.getpid(), "debut": time.strftime("%Y-%m-%d %H:%M"),
            "etat": "preparation", "epoques": epoques, "rang": rang, "contexte": contexte, "taux": taux,
            "qlora": infos["qlora"], "exemples": meta_jeu["exemples"]}
    ecrire_json(ETAT, etat)

    def changer(**v):
        etat.update(v)
        ecrire_json(ETAT, etat)

    arrete = {"oui": False}

    def sur_signal(*_):
        arrete["oui"] = True
        executer("docker", "stop", "-t", "20", CONTENEUR, check=False)
        # Telechargement du modele de base en cours : son conteneur ne doit pas continuer seul
        if etat.get("etat") == "telechargement":
            executer("docker", "kill", "ia-telechargement", check=False)
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, sur_signal)
    actifs, conteneurs = [], []
    try:
        if not base_installee(base):
            changer(etat="telechargement", message=f"Téléchargement de {base} (version d'origine, environ {infos.get('taille_go') or '?'} Go)")
            dire(etat["message"] + "...")
            r = subprocess.run([f"{BIN}/ia-modeles", "telecharger", base])
            if r.returncode or not base_installee(base):
                raise Erreur(f"Téléchargement de {base} impossible (place, réseau, accès au dépôt : voir ci-dessus).")
        changer(etat="image", message="Préparation de l'image d'entraînement")
        image = image_entrainement()
        ecrire_json(f"{travail}/reglages.json", {"base": base, "epoques": epoques, "rang": rang, "contexte": contexte,
                                                  "taux": taux, "qlora": infos["qlora"]})
        actifs, conteneurs = services_gpu_actifs()
        if actifs or conteneurs:
            dire("Arrêt du moteur d'inférence pendant l'entraînement (" + ", ".join(actifs + conteneurs) + ")...")
            webhook("maintenance.prevue", "Entraînement LoRA : modèle indisponible",
                    f"Le moteur s'arrête pendant l'entraînement de « {nom} » ; il repart à la fin.", "alerte")
            for s in actifs:
                subprocess.run(["systemctl", "stop", s], check=False)
            for c in conteneurs:
                executer("docker", "stop", c, check=False)
            time.sleep(5)
        changer(etat="entrainement", message="Entraînement en cours")
        dire(f"Entraînement de « {nom} » sur {base} ({'QLoRA 4 bits' if infos['qlora'] else 'LoRA BF16'}), "
             f"{meta_jeu['exemples']} exemples, {epoques} époque(s), rang {rang}.")
        executer("docker", "rm", "-f", CONTENEUR, check=False)
        os.makedirs(JOURNAUX, exist_ok=True)
        with open(JOURNAL, "a") as j:
            j.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} entraînement {nom} ({base})\n")
            j.flush()
            r = subprocess.run(["docker", "run", "--rm", "--name", CONTENEUR, "--gpus", "all", "--ipc=host",
                                "--ulimit", "memlock=-1", "--ulimit", "stack=67108864",
                                "-e", "HF_HUB_OFFLINE=1", "-e", "PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True",
                                "-e", "TOKENIZERS_PARALLELISM=false",
                                "-v", f"{HF_HOME}:/root/.cache/huggingface", "-v", f"{travail}:/sortie",
                                "-v", f"{DONNEES}/{jeu}.jsonl:/donnees/exemples.jsonl:ro",
                                "-v", f"{SCRIPT}:/app/entrainer.py:ro", "--entrypoint", "python3", image, "/app/entrainer.py"],
                               stdout=j, stderr=subprocess.STDOUT)
        p = lire_json(f"{travail}/progression.json") or {}
        if r.returncode or not os.path.exists(f"{travail}/adaptateur/adapter_config.json"):
            raise Erreur(p.get("message") or f"échec de l'entraînement (journal : {JOURNAL})")
        os.makedirs(ADAPTATEURS, exist_ok=True)
        dest = f"{ADAPTATEURS}/{nom}"
        shutil.move(f"{travail}/adaptateur", dest)
        shutil.copy(f"{travail}/progression.json", f"{dest}/progression.json")
        meta = {"nom": nom, "base": base, "servi_a_l_entrainement": modele_servi(), "jeu": jeu, "type": meta_jeu["type"],
                "exemples": meta_jeu["exemples"], "epoques": epoques, "rang": rang, "contexte": contexte, "taux": taux,
                "qlora": infos["qlora"], "perte_depart": p.get("perte_depart"), "perte": p.get("perte"),
                "duree_min": round((time.time() - debut) / 60), "date": time.strftime("%Y-%m-%d %H:%M")}
        ecrire_json(f"{dest}/ia-lora.json", meta)
        shutil.rmtree(travail, ignore_errors=True)
        changer(etat="termine", message=f"Adaptateur « {nom} » prêt en {meta['duree_min']} min", fin=time.strftime("%Y-%m-%d %H:%M"))
        dire(etat["message"] + " : activez-le pour le servir (ia-lora activer " + nom + ").")
        webhook("lora.termine", f"Entraînement « {nom} » terminé",
                f"{meta['exemples']} exemples, {meta['duree_min']} min ; perte {fmt(meta['perte_depart'])} → {fmt(meta['perte'])}.")
        return meta
    except (Erreur, KeyboardInterrupt) as ex:
        message = "arrêté à la demande" if arrete["oui"] or isinstance(ex, KeyboardInterrupt) else str(ex)
        changer(etat="arrete" if arrete["oui"] else "echec", message=message, fin=time.strftime("%Y-%m-%d %H:%M"))
        if not arrete["oui"]:
            webhook("lora.echec", f"Entraînement « {nom} » en échec", message, "alerte")
        raise Erreur(message)
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        if actifs or conteneurs:
            dire("Redémarrage du moteur d'inférence...")
            for s in actifs:
                subprocess.run(["systemctl", "start", s], check=False)
            for c in conteneurs:
                executer("docker", "start", c, check=False)
        verrou.close()


def fmt(x):
    return "?" if x is None else f"{x:.2f}".replace(".", ",")


def lancer_detache(args):
    os.makedirs(JOURNAUX, exist_ok=True)
    cmd = [sys.executable, os.path.abspath(__file__), "entrainer", *args]
    if shutil.which("systemd-run") and not TEST:
        executer("systemd-run", f"--unit=ia-lora-{int(time.time())}", "--collect", "--quiet",
                 "--property=KillMode=mixed", "--property=TimeoutStopSec=60", *cmd)
    else:
        with open(JOURNAL, "a") as j:
            subprocess.Popen(cmd, stdout=j, stderr=subprocess.STDOUT, start_new_session=True)
    for _ in range(20):   # l'entrainement a demarre (ou refuse tout de suite)
        time.sleep(0.5)
        e = entrainement()
        if e and e.get("etat") not in ("termine", "echec", "arrete") and vivant(e.get("pid")):
            dire(f"Entraînement « {e['nom']} » lancé : suivi avec « ia-lora etat » ou dans la console.")
            return
    raise Erreur("L'entraînement n'a pas démarré : voir " + JOURNAL)


def arreter():
    e = entrainement()
    if not e or e.get("etat") in ("termine", "echec", "arrete"):
        raise Erreur("Aucun entraînement en cours.")
    os.kill(int(e["pid"]), signal.SIGTERM)
    dire("Arrêt demandé : le moteur d'inférence repart dans un instant.")


# ================================================================ service par vLLM
def adaptateurs():
    actifs = [n for n in lire_conf(CONF).get("VLLM_LORA", "").split(",") if n]
    res = []
    for f in sorted(glob.glob(f"{ADAPTATEURS}/*/ia-lora.json")):
        m = lire_json(f)
        if m:
            m["actif"] = m["nom"] in actifs
            res.append(m)
    return res


def appliquer_conf(modifs, titre):
    """Nouvelle configuration du moteur, appliquee avec verification (ancienne remise si echec)."""
    with open(CONF, encoding="utf-8") as f:
        lignes = f.read().splitlines()
    for k, v in modifs.items():
        lignes = [l for l in lignes if not l.startswith(k + "=")] + [f'{k}="{v}"']
    fd, prop = tempfile.mkstemp(prefix="vllm-lora-", suffix=".conf")
    with os.fdopen(fd, "w") as f:
        f.write("\n".join(lignes) + "\n")
    dire(titre)
    r = subprocess.run([f"{BIN}/ia-appliquer-vllm", prop])
    if r.returncode:
        raise Erreur("Le moteur ne démarre pas avec ce réglage : configuration précédente rétablie. "
                     "Si l'accélération (DFlash, EAGLE) est active, essayez sans (onglet Modèle).")


def activer(nom, actif=True):
    nom_valide(nom)
    conf = lire_conf(CONF)
    noms = [n for n in conf.get("VLLM_LORA", "").split(",") if n]
    if actif:
        meta = lire_json(f"{ADAPTATEURS}/{nom}/ia-lora.json")
        if not meta:
            raise Erreur(f"Adaptateur « {nom} » introuvable.")
        if conf.get("VLLM_MOTEUR", "vllm") != "vllm":
            raise Erreur("Les adaptateurs LoRA sont servis par vLLM : choisissez ce moteur (onglet Modèle).")
        attendu = base_pour(conf.get("VLLM_MODELE", ""))["base"]
        if meta["base"] != attendu:
            raise Erreur(f"« {nom} » a été entraîné sur {meta['base']} ; le modèle en service ({conf.get('VLLM_MODELE')}) "
                         f"vient de {attendu}. Remettez le modèle d'origine ou entraînez un nouvel adaptateur.")
        second = lire_conf(os.path.join(os.path.dirname(CONF), "vllm2.conf")).get("VLLM_NOM_SERVI", "")
        if nom == second:
            raise Erreur(f"« {nom} » est déjà le nom du second modèle : l'adaptateur serait injoignable.")
        if nom in noms:
            dire(f"« {nom} » est déjà servi.")
            return
        noms.append(nom)
    else:
        if nom not in noms:
            dire(f"« {nom} » n'est pas servi.")
            return
        noms.remove(nom)
    rangs = [lire_json(f"{ADAPTATEURS}/{n}/ia-lora.json", {}).get("rang", 16) for n in noms]
    rang = next((r for r in (8, 16, 32, 64, 128, 256) if r >= max(rangs or [16])), 64)
    # Modele pour lequel les adaptateurs sont servis : le lanceur les ignore si le modele change ensuite
    appliquer_conf({"VLLM_LORA": ",".join(noms), "VLLM_LORA_RANG": str(rang),
                    "VLLM_LORA_MODELE": conf.get("VLLM_MODELE", "") if noms else ""},
                   f"{'Activation' if actif else 'Retrait'} de « {nom} » : redémarrage et vérification du moteur (quelques minutes)...")
    dire(f"OK : modèle « {nom} » disponible dans Open WebUI et l'API (model: \"{nom}\")." if actif else f"« {nom} » n'est plus servi.")


def supprimer(nom):
    nom_valide(nom)
    if nom in lire_conf(CONF).get("VLLM_LORA", "").split(","):
        raise Erreur(f"« {nom} » est servi : désactivez-le d'abord.")
    if not os.path.isdir(f"{ADAPTATEURS}/{nom}"):
        raise Erreur(f"Adaptateur « {nom} » introuvable.")
    shutil.rmtree(f"{ADAPTATEURS}/{nom}")
    dire(f"Adaptateur « {nom} » supprimé.")


# ================================================================ etat
def etat():
    conf = lire_conf(CONF)
    e = {"moteur": conf.get("VLLM_MOTEUR", "vllm"), "modele": conf.get("VLLM_MODELE", ""),
         "entrainement": entrainement(), "adaptateurs": adaptateurs(), "jeux": jeux(),
         "base": lire_json(CACHE_BASES, {}).get(conf.get("VLLM_MODELE", ""))}
    if e["base"]:
        e["base"]["installee"] = base_installee(e["base"]["base"])
    return e


def afficher(e):
    t = e["entrainement"]
    if t:
        p = t.get("progression") or {}
        ligne = f"Entraînement « {t['nom']} » : {t['etat']}"
        if p.get("etapes"):
            ligne += f", étape {p.get('etape', 0)}/{p['etapes']}"
        if p.get("perte") is not None:
            ligne += f", perte {fmt(p['perte'])}"
        if p.get("reste_s"):
            ligne += f", reste environ {p['reste_s'] // 60} min"
        dire(ligne + (f" ({t['message']})" if t.get("message") else ""))
    b = e["base"]
    if b:
        dire(f"Modèle de base pour l'entraînement : {b['base']}" + (" (installé)" if b.get("installee") else " (à télécharger)")
             + (", QLoRA 4 bits" if b.get("qlora") else ""))
    for j in e["jeux"]:
        dire(f"  jeu {j['nom']} : {j['exemples']} {j['type']}, ~{j['tokens_estimes']} tokens ({j['date']})")
    for a in e["adaptateurs"]:
        dire(f"  adaptateur {a['nom']}{' [servi]' if a['actif'] else ''} : {a['base']}, {a['exemples']} exemples, "
             f"perte {fmt(a.get('perte_depart'))} → {fmt(a.get('perte'))} ({a['date']})")
    if not (e["jeux"] or e["adaptateurs"] or t):
        dire("Aucun jeu de données ni adaptateur. Commencez par : ia-lora donnees <nom> <fichier>")


# ================================================================ commandes
def options(args, connues):
    res, reste, i = {}, [], 0
    while i < len(args):
        a = args[i]
        if a.startswith("--") and a[2:] in connues:
            if connues[a[2:]] is bool:
                res[a[2:]] = True
            else:
                if i + 1 >= len(args):
                    raise Erreur(f"Valeur manquante pour {a}")
                try:
                    res[a[2:]] = connues[a[2:]](args[i + 1])
                except ValueError:
                    raise Erreur(f"Valeur invalide pour {a} : {args[i + 1]}")
                i += 1
        elif a.startswith("--"):
            raise Erreur(f"Option inconnue : {a}")
        else:
            reste.append(a)
        i += 1
    return res, reste


def main(argv):
    if not argv or argv[0] in ("-h", "--help", "aide"):
        print(__doc__.strip())
        return 0 if argv else 1
    cmd, args = argv[0], argv[1:]
    if os.geteuid() != 0 and not TEST:
        raise Erreur("À lancer en root (sudo).")
    if cmd == "etat":
        e = etat()
        print(json.dumps(e, ensure_ascii=False)) if "--json" in args else afficher(e)
    elif cmd == "base":
        b = base_pour(modele_servi())
        b["installee"] = base_installee(b["base"])
        if "--json" in args:
            print(json.dumps(b, ensure_ascii=False))
        else:
            dire(f"Modèle en service : {b['servi']}\nBase à entraîner : {b['base']}"
                 + (f" ({b['parametres'] / 1e9:.0f} milliards de paramètres, {'QLoRA 4 bits' if b['qlora'] else 'LoRA BF16'})" if b["parametres"] else "")
                 + ("" if b["installee"] else f"\nÀ télécharger (environ {b['taille_go'] or '?'} Go) au premier entraînement."))
    elif cmd == "donnees":
        if len(args) != 2:
            raise Erreur("ia-lora donnees <nom> <fichier ou dossier>")
        importer(args[0], args[1])
    elif cmd == "donnees-supprimer":
        nom_valide(args[0] if args else "")
        for ext in ("json", "jsonl"):
            try:
                os.remove(f"{DONNEES}/{args[0]}.{ext}")
            except FileNotFoundError:
                pass
        dire(f"Jeu « {args[0]} » supprimé.")
    elif cmd == "entrainer":
        o, reste = options(args, {"donnees": str, "base": str, "epoques": int, "rang": int, "contexte": int, "taux": float, "detache": bool})
        if len(reste) != 1 or not o.get("donnees"):
            raise Erreur("ia-lora entrainer <nom> --donnees <jeu> [--base <depot>] [--epoques 2] [--rang 16] [--contexte 2048]")
        if o.pop("detache", False):
            lancer_detache([a for a in args if a != "--detache"])
        else:
            entrainer(reste[0], o["donnees"], o.get("base"), o.get("epoques", 2), o.get("rang", 16),
                      o.get("contexte", 2048), o.get("taux", 2e-4))
    elif cmd == "arreter":
        arreter()
    elif cmd in ("activer", "desactiver"):
        activer(args[0] if args else "", cmd == "activer")
    elif cmd == "supprimer":
        supprimer(args[0] if args else "")
    else:
        raise Erreur(f"Commande inconnue : {cmd} (ia-lora --help)")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Erreur as e:
        print(f"Erreur : {e}", file=sys.stderr)
        sys.exit(1)
