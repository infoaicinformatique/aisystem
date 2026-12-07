#!/usr/bin/env python3
"""Prereglages calcules pour chaque modele telecharge sur la machine, pour vLLM et pour SGLang.

  ia-prereglages                                            modeles installes et leurs prereglages
  ia-prereglages --json                                     la meme chose pour la console web
  ia-prereglages appliquer <depot> <prereglage> [moteur]    applique (vllm par defaut, ou sglang) ;
                                                            retour automatique si le moteur ne demarre pas
  ia-prereglages --mesurer                                  garde les mesures du cache KV des derniers demarrages

Pour chaque modele present dans le cache Hugging Face (/opt/ia/huggingface), la configuration
du modele (couches, tetes d'attention, quantification, contexte maximal, MoE, MTP) et la memoire
des cartes graphiques donnent la place des poids, celle qui reste pour le cache KV, et donc le
contexte et le nombre de requetes simultanees possibles. Des que vLLM a deja demarre avec un modele
(meme modele, meme cache, meme decodage speculatif), le cout reel d'un token et de chaque requete,
lu dans son journal, remplace le calcul (/var/lib/ia/mesures-cache-kv.json). Prereglages proposes :

  equilibre    le meilleur compromis pour un usage courant
  reactivite   une personne a la fois : reponses les plus rapides (decodage speculatif)
  debit        beaucoup de requetes en parallele (API, plusieurs utilisateurs)
  long         le plus long contexte possible (gros documents)

Un prereglage impossible (modele trop gros, contexte sans interet) n'est pas propose.
Decodage speculatif choisi par ordre d'efficacite : DFlash (brouillon par blocs), EAGLE-3, MTP
(integre au modele), sinon n-gram pour la reactivite.
"""
import glob
import json
import os
import re
import subprocess
import sys

HUB = os.environ.get("IA_HF_HUB", "/opt/ia/huggingface/hub")
CONF = os.environ.get("IA_VLLM_CONF", "/etc/ia/vllm.conf")
STATION = os.environ.get("IA_STATION_CONF", "/etc/ia/station.conf")
BIN = os.environ.get("IA_BIN", "/usr/local/bin")
GIO = 1024 ** 3
# Memoire que vLLM garde par carte en plus des poids et du cache KV : activations, graphes CUDA, NCCL
RESERVE_CARTE = 2.5 * GIO
CONTEXTE_COURANT = 32768
REQUETE_TYPE = 4096   # taille d'une requete courante (question + reponse), pour les estimations
TYPES_SANS_KV_FP8 = {"gpt_oss"}   # attention a « sinks » : cache KV FP8 non pris en charge
# Familles que la version stable de vLLM ne connait pas encore : image publiee par vLLM pour elles
# (VLLM_IMAGE_MODELE ; vide pour les autres modeles, qui gardent VLLM_IMAGE et ses mises a jour)
IMAGES_VLLM_FAMILLE = {"qwen4": "vllm/vllm-openai:qwen4"}
# Familles que SGLang ne sert pas encore sur cette station
FAMILLES_SANS_SGLANG = ("qwen4",)

MOTEURS = ("vllm", "sglang")
# Brouillons publies pour des modeles connus (methode, depot) ; telecharges au premier lancement si absents
BROUILLONS_CONNUS = {
    "qwen3.8-27b": ("dflash", "incoai/Qwen3.8-27B-DFlash2"),
    "qwen3.6-35b-a3b": ("dflash", "incoai/Qwen3.6-35B-A3B-DFlash2"),
    "qwen3-32b": ("eagle3", "RedHatAI/Qwen3-32B-speculator.eagle3"),
    "qwen3-30b-a3b-instruct-2507": ("eagle3", "RedHatAI/Qwen3-30B-A3B-Instruct-2507-speculator.eagle3"),
    "llama-3.3-70b-instruct": ("eagle3", "RedHatAI/Llama-3.3-70B-Instruct-speculator.eagle3"),
}
PRIORITE_SPEC = {"dflash": 0, "eagle3": 1}
# Tokens proposes par etape : DFlash propose un bloc entier (8 = 7 tokens + 1)
TOKENS_SPEC = {"dflash": "7", "eagle3": "3", "mtp": "3", "ngram": "3", "non": "3"}

TITRES = {
    "equilibre": "Équilibré",
    "reactivite": "Réactivité",
    "debit": "Débit",
    "long": "Long contexte",
}


def lire_conf(chemin=None):
    valeurs = {}
    try:
        with open(chemin or CONF, encoding="utf-8") as f:
            for ligne in f:
                ligne = ligne.strip()
                if ligne and not ligne.startswith("#") and "=" in ligne:
                    k, v = ligne.split("=", 1)
                    valeurs[k.strip()] = v.strip().strip('"')
    except OSError:
        pass
    return valeurs


# IA_UNE_CARTE=1 : estimations pour le modele seul sur la premiere carte, l'autre servant a autre chose
# (images sur la seconde carte) ; les documents n'y prennent alors que leur part d'une carte.
# Sans IA_UNE_CARTE (0 pour forcer les deux cartes) : d'office quand les images occupent la seconde carte
# (ia-images, place « carte » : modele de texte sur la carte 0, reglages d'avant gardes dans VLLM_IMAGES_AVANT).
def _une_carte():
    choix = os.environ.get("IA_UNE_CARTE", "")
    if choix in ("0", "1"):
        return choix == "1"
    v = lire_conf()
    return bool(v.get("VLLM_IMAGES_AVANT")) and v.get("VLLM_GPUS") == "device=0"


UNE_CARTE = _une_carte()


def cartes(conf):
    """Memoire de chaque carte (octets), lue par nvidia-smi ; a defaut, la configuration."""
    toutes = cartes_machine(conf)
    return toutes[:1] if UNE_CARTE else toutes


def cartes_machine(conf):
    force = os.environ.get("IA_GPU_MEMOIRE_MIO")
    if force:
        return [int(x) * 1024 * 1024 for x in force.split(",")]
    try:
        r = subprocess.run(["nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
                           capture_output=True, text=True, timeout=20)
        valeurs = [int(float(l)) * 1024 * 1024 for l in r.stdout.split() if l.strip()]
        if r.returncode == 0 and valeurs:
            return valeurs
    except (OSError, subprocess.TimeoutExpired, ValueError):
        pass
    return [32607 * 1024 * 1024] * int(conf.get("VLLM_TP") or 2)   # RTX 5090


def nom_court(depot):
    """« RedHatAI/Qwen3-32B-quantized.w4a16 » -> « qwen3-32b » : le modele d'origine, sans quantification."""
    n = depot.split("/")[-1].lower()
    suffixes = (r"[-_.](fp8(-dynamic)?|awq(-int4)?|gptq(-int[48])?|nvfp4|mxfp4|quantized|w4a16|w8a8|w8a16|int4|int8|bf16|"
                r"fp16|gguf|dflash2?|speculator|eagle3|it)$")
    precedent = None
    while precedent != n:
        precedent, n = n, re.sub(suffixes, "", n)
    return n


def quantification(cfg):
    q = cfg.get("quantization_config") or {}
    m = (q.get("quant_method") or "").lower()
    if not m:
        return "16 bits (non quantifié)"
    if m == "compressed-tensors":
        fmt = (q.get("format") or "").lower()
        if "nvfp4" in fmt:
            return "NVFP4 (4 bits natif RTX 50xx)"
        if "float" in fmt:
            return "FP8"
        bits = {str(g.get("weights", {}).get("num_bits")) for g in (q.get("config_groups") or {}).values()}
        return f"{'/'.join(sorted(bits)) or '?'} bits (compressed-tensors)"
    return {"fp8": "FP8", "awq": "AWQ 4 bits", "gptq": f"GPTQ {q.get('bits', 4)} bits", "mxfp4": "MXFP4 (4 bits)",
            "bitsandbytes": "bitsandbytes", "modelopt": "NVFP4 / FP8 (ModelOpt)"}.get(m, m)


# Noms des analyseurs (verifies dans les sources de vLLM et de SGLang) : (vLLM, SGLang)
ANALYSEURS_RAISONNEMENT = {"deepseek_r1": ("deepseek_r1", "deepseek-r1"), "qwen3": ("qwen3", "qwen3"),
                           "gemma4": ("gemma4", "gemma4"), "qwen4": ("qwen4", None)}
ANALYSEURS_OUTILS = {"hermes": ("hermes", "hermes"), "qwen3_coder": ("qwen3_coder", "qwen3_coder"),
                     "qwen_xml": ("qwen3_xml", "qwen3_coder"), "qwen25": ("hermes", "qwen25"),
                     "llama3": ("llama3_json", "llama3"), "gemma4": ("gemma4", None), "gpt_oss": ("openai", "gpt-oss"),
                     "qwen4": ("qwen4", None)}


def options_modele(depot, type_, quant, moteur="vllm"):
    """Analyse du raisonnement et appels d'outils (API compatible OpenAI) selon la famille du modele."""
    n = depot.lower()
    i = MOTEURS.index(moteur)
    raisonnement = outils = None
    if "thinking-2507" in n or "qwq" in n or "deepseek-r1" in n:
        raisonnement = "deepseek_r1"
    elif type_.startswith("qwen4"):
        raisonnement = "qwen4"         # Qwen 4 : niveaux de reflexion (reasoning_effort)
    elif type_.startswith("qwen3") and "instruct" not in n and "coder" not in n and type_ != "qwen3_next":
        raisonnement = "qwen3"
    elif type_.startswith("gemma4"):
        raisonnement = "gemma4"
    if type_.startswith("qwen4"):
        outils = "qwen4"               # Qwen 4 : analyseur dedie (recette vLLM)
    elif type_.startswith(("qwen3_5", "qwen3_6")):
        outils = "qwen_xml"            # Qwen 3.5 et 3.6 : appels d'outils au format XML
    elif type_.startswith("qwen3"):
        outils = "qwen3_coder" if "coder" in n else "hermes"
    elif type_.startswith("qwen2"):
        outils = "qwen25"
    elif type_ == "llama" and "llama-3" in n:
        outils = "llama3"
    elif type_.startswith("gemma4"):
        outils = "gemma4"
    elif type_ == "gpt_oss":
        outils = "gpt_oss"
    opts = []
    if raisonnement and ANALYSEURS_RAISONNEMENT[raisonnement][i]:
        opts.append(f"--reasoning-parser {ANALYSEURS_RAISONNEMENT[raisonnement][i]}")
    if outils and ANALYSEURS_OUTILS[outils][i]:
        opts.append(("--enable-auto-tool-choice " if moteur == "vllm" else "")
                    + f"--tool-call-parser {ANALYSEURS_OUTILS[outils][i]}")
    if quant == "modelopt" and moteur == "vllm":
        opts.append("--quantization modelopt")   # NVFP4 de NVIDIA (recommande sur leurs fiches)
        # Sur 2 cartes, l'auto-reglage FlashInfer des noyaux fp8_gemm peut choisir des noyaux differents
        # d'une carte a l'autre (« Autotune group plan mismatch ») et vLLM refuse de demarrer.
        # Notation pointee, sans guillemets : la valeur est ecrite entre guillemets dans vllm.conf.
        opts.append("--kernel-config.enable_flashinfer_autotune=false")
    if type_.startswith("qwen4") and moteur == "vllm":
        # Recette vLLM de Qwen 4 : code du depot (encodage du dialogue) et sans auto-reglage FlashInfer
        # (demarrage plus court, et pas de desaccord entre cartes comme avec les modeles NVFP4)
        opts.append("--trust-remote-code --disable-flashinfer-autotune")
    return " ".join(opts)


def octets_tenseurs(fichiers, motif):
    """Taille des tenseurs dont le nom contient « motif », lue dans les en-tetes safetensors (sans charger les poids)."""
    total = 0
    for chemin in fichiers:
        try:
            with open(chemin, "rb") as f:
                taille = int.from_bytes(f.read(8), "little")
                if not 0 < taille < 100 * 1024 * 1024:
                    continue
                entete = json.loads(f.read(taille))
        except (OSError, ValueError):
            continue
        for nom, t in entete.items():
            if motif in nom and isinstance(t, dict) and len(t.get("data_offsets") or []) == 2:
                total += t["data_offsets"][1] - t["data_offsets"][0]
    return total


def lire_modele(dossier):
    """Infos d'un modele du cache, ou None si ce n'est pas un modele de langage complet."""
    depot = os.path.basename(dossier)[len("models--"):].replace("--", "/", 1)
    configs = sorted(glob.glob(f"{dossier}/snapshots/*/config.json"), key=os.path.getmtime)
    if not configs:
        return None
    try:
        with open(configs[-1], encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        return None
    instantane = os.path.dirname(configs[-1])
    poids = sum(os.path.getsize(p) for p in glob.glob(f"{instantane}/*.safetensors") + glob.glob(f"{instantane}/*.bin")
                if os.path.exists(p))
    incomplet = bool(glob.glob(f"{dossier}/blobs/*.incomplete"))
    archis = " ".join(cfg.get("architectures") or [])
    if "DFlash" in archis or "dflash" in depot.lower():
        # Le brouillon DFlash porte le nom de son modele : « Qwen3.8-27B-DFlash2 » -> qwen3.8-27b
        return {"depot": depot, "brouillon_pour": nom_court(depot), "methode": "dflash", "poids": poids}
    if cfg.get("speculators_model_type") or "Eagle" in archis or "eagle" in depot.lower():
        verif = ((cfg.get("speculators_config") or {}).get("verifier") or {}).get("name_or_path", "")
        return {"depot": depot, "brouillon_pour": nom_court(verif) if verif else "", "methode": "eagle3", "poids": poids}
    t = cfg.get("text_config") or cfg
    if not t.get("num_hidden_layers") or not re.search(r"ForCausalLM|ForConditionalGeneration", archis):
        return None
    # Qwen 4 : la table d'embeddings n-gram (~20 Go) reste en memoire vive (choix par defaut de vLLM)
    poids_fichiers = poids
    hors_carte = 0
    if t.get("ngram_vocab_size_base"):
        hors_carte = octets_tenseurs(glob.glob(f"{instantane}/*.safetensors"), "ngram_embedding")
        poids -= hors_carte
    # Poids reellement charges sur les cartes, mesures aux demarrages precedents (sans decodage speculatif
    # de preference) : les fichiers comptent parfois des parties que vLLM ne charge pas (Qwen3.6 NVFP4 :
    # 23,4 Go de fichiers, 12,7 Go charges)
    par_mode = {}   # {tp1, tp2, dp2... : {methode speculative : octets par carte}}
    for k, v in lire_mesures().items():
        morceaux = k.split("|")
        if len(morceaux) == 4 and morceaux[:2] == ["poids-carte", depot] and re.fullmatch(r"(tp|dp)\d+", morceaux[3]) \
                and isinstance(v, int) and v > 0:
            par_mode.setdefault(morceaux[3], {})[morceaux[2]] = v
    # Sans decodage speculatif de preference, sinon la plus petite mesure (poids du brouillon en moins)
    poids_carte = {mode: d.get("non") or min(d.values()) for mode, d in par_mode.items()}
    if "tp1" in poids_carte:
        poids = poids_carte["tp1"]
    couches = t["num_hidden_layers"]
    tetes = t.get("num_attention_heads") or 1
    tetes_kv = t.get("num_key_value_heads") or tetes
    dim_tete = t.get("head_dim") or (t.get("hidden_size", 0) // tetes)
    # Couches qui gardent tout le contexte (les autres : fenetre glissante ou attention lineaire)
    if t.get("layer_types"):
        couches_kv = sum(1 for x in t["layer_types"] if x == "full_attention")
    elif t.get("full_attention_interval"):
        couches_kv = couches // t["full_attention_interval"]
    else:
        couches_kv = couches
    # Attention lineaire (Qwen 3.5/3.6/3.8/4...) : vLLM range ces couches et celles a attention complete dans des
    # pages de meme taille, si bien qu'un token coute a peu pres comme si toutes les couches gardaient le contexte ;
    # chaque requete garde en plus un etat de taille fixe (memoire prise sur le cache).
    lineaires = sum(1 for x in (t.get("layer_types") or []) if x == "linear_attention") or \
        (couches - couches_kv if t.get("full_attention_interval") else 0)
    etat_requete = 0
    if lineaires:
        tk, tv = t.get("linear_num_key_heads") or 16, t.get("linear_num_value_heads") or 32
        dk, dv = t.get("linear_key_head_dim") or 128, t.get("linear_value_head_dim") or 128
        noyau = t.get("linear_conv_kernel_dim") or 4
        etat_requete = lineaires * (tv * dk * dv + (2 * tk * dk + tv * dv) * (noyau - 1)) * 2
    mla = bool(t.get("kv_lora_rank"))
    if mla:   # DeepSeek : cache compresse, identique sur chaque carte
        kv_valeurs = couches_kv * (t["kv_lora_rank"] + t.get("qk_rope_head_dim", 64))
    else:
        kv_valeurs = 2 * couches_kv * tetes_kv * dim_tete
    type_ = t.get("model_type") or cfg.get("model_type") or ""
    experts = t.get("num_experts") or t.get("num_local_experts") or t.get("n_routed_experts")
    return {
        "depot": depot, "poids": poids, "poids_fichiers": poids_fichiers, "hors_carte": hors_carte, "poids_carte_mesure": poids_carte,
        "incomplet": incomplet, "type": type_,
        "quantification": quantification(cfg), "contexte_max": int(t.get("max_position_embeddings") or 32768),
        "moe": int(experts) if experts else None, "kv_valeurs_par_token": kv_valeurs, "mla": mla,
        "facteur_hybride": couches / couches_kv if lineaires and couches_kv else 1, "etat_requete": etat_requete,
        "tetes_kv": tetes_kv, "mtp": bool(t.get("num_nextn_predict_layers") or t.get("mtp_num_hidden_layers")
                                        or type_ == "qwen3_next"),
        "options": {mo: options_modele(depot, type_, (cfg.get("quantization_config") or t.get("quantization_config") or {})
                                       .get("quant_method", ""), mo) for mo in MOTEURS},
        "kv_fp8": type_ not in TYPES_SANS_KV_FP8,
    }


# ---------------------------------------------------------------- mesures reelles du cache KV
# Chaque demarrage de vLLM ecrit dans son journal la memoire laissee au cache et le nombre de tokens qu'elle tient.
# Ces mesures (gardees dans MESURES, le journal ne vit que quelques jours) servent a estimer le cache des
# prereglages a la place du calcul theorique, souvent loin de la realite (modeles hybrides, decodage speculatif).
MESURES = os.path.join(os.environ.get("IA_ETAT_DIR", "/var/lib/ia"), "mesures-cache-kv.json")
SEQS_DEFAUT = 256   # max_num_seqs de vLLM quand il n'est pas fixe


def lire_mesures():
    try:
        with open(MESURES, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def demarrages_journal(texte):
    """Demarrages de vLLM lus dans le journal : [{modele, kv, spec, seqs, copie_octets, tokens}]."""
    sortie, cur = [], None
    for ligne in texte.splitlines():
        if "non-default args:" in ligne:
            a = ligne.split("non-default args:", 1)[1]
            val = lambda cle, motif=r"'([^']*)'": (re.search(rf"'{cle}': {motif}", a) or [None, None])[1]
            spec = re.search(r"'speculative_config': \{[^}]*'method': '([^']+)'", a)
            cur = {"modele": val("model"), "kv": val("kv_cache_dtype") or "auto", "spec": spec[1] if spec else "non",
                   "tp": int(val("tensor_parallel_size", r"(\d+)") or 1), "seqs": int(val("max_num_seqs", r"(\d+)") or SEQS_DEFAUT),
                   "dp": int(val("data_parallel_size", r"(\d+)") or 1),
                   "kv_gio": None}
            continue
        if not cur or not cur["modele"]:
            continue
        m = re.search(r"Model loading took ([0-9.]+) GiB", ligne)
        if m:
            cur["charge_gio"] = max(cur.get("charge_gio") or 0, float(m[1]))
            continue
        m = re.search(r"Available KV cache memory: ([0-9.]+) GiB", ligne)
        if m:
            cur["kv_gio"] = float(m[1])
        m = re.search(r"GPU KV cache size: ([0-9,]+) tokens", ligne)
        if m and cur["kv_gio"]:
            # Une copie du modele (coupee sur tp cartes) : memoire de toutes ses cartes, tokens de son cache
            sortie.append({**{k: cur[k] for k in ("modele", "kv", "spec", "seqs")},
                           "copie_octets": int(cur["kv_gio"] * GIO * cur["tp"]), "tokens": int(m[1].replace(",", "")),
                           # Poids reellement charges sur chaque carte (le decoupage n'est pas toujours moitie-moitie)
                           # Mode de la copie : tpN (coupee sur N cartes) ou dpN (une par carte : vLLM repartit
                           # alors les experts des modeles MoE sur les N cartes, d'ou moins de poids par carte)
                           "mode": f"dp{cur['dp']}" if cur["dp"] > 1 else f"tp{cur['tp']}",
                           "poids_carte_octets": int(cur["charge_gio"] * GIO) if cur.get("charge_gio") else 0})
            cur = dict(cur, modele=None) if "EngineCore_DP" not in ligne else cur
    return sortie


def mesurer():
    """Ajoute aux mesures gardees celles du journal de vLLM ; rend le nombre de mesures nouvelles."""
    try:
        texte = subprocess.run(["journalctl", "-u", "vllm", "-o", "cat", "--no-pager", "-g",
                                "non-default args|Model loading took|Available KV cache memory|GPU KV cache size"],
                               capture_output=True, text=True, timeout=60).stdout
    except (OSError, subprocess.TimeoutExpired):
        return 0
    mesures, nouvelles = lire_mesures(), 0
    # Anciennes cles « poids|... » : le mode une copie par carte y etait pris pour une carte seule
    for k in [k for k in mesures if k.startswith("poids|")]:
        del mesures[k]
        nouvelles += 1
    for d in demarrages_journal(texte):
        cle = f"{d['modele']}|{d['kv']}|{d['spec']}"
        point = [d["copie_octets"], d["tokens"], d["seqs"]]
        liste = mesures.setdefault(cle, [])
        if point not in liste:
            liste.append(point)
            del liste[:-8]   # les 8 dernieres suffisent
            nouvelles += 1
        if d.get("poids_carte_octets"):
            # Poids charges par carte, par methode speculative (MTP, EAGLE... ajoutent leurs propres poids)
            # et par mode de la copie
            cle_p = f"poids-carte|{d['modele']}|{d['spec']}|{d['mode']}"
            if mesures.get(cle_p) != d["poids_carte_octets"]:
                mesures[cle_p] = d["poids_carte_octets"]
                nouvelles += 1
    if nouvelles:
        try:
            os.makedirs(os.path.dirname(MESURES), exist_ok=True)
            with open(MESURES + ".tmp", "w", encoding="utf-8") as f:
                json.dump(mesures, f, indent=1, sort_keys=True)
            os.replace(MESURES + ".tmp", MESURES)
        except OSError:
            return 0
    return nouvelles


def cout_mesure(points):
    """(octets par token, octets par requete) ajustes sur les mesures : memoire = a * tokens + b * requetes."""
    if len({(t, q) for _, t, q in points}) >= 2:
        # Moindres carres a deux inconnues
        stt = sum(t * t for _, t, _ in points); sqq = sum(q * q for _, _, q in points)
        stq = sum(t * q for _, t, q in points); smt = sum(o * t for o, t, _ in points); smq = sum(o * q for o, _, q in points)
        det = stt * sqq - stq * stq
        if det:
            a, b = (smt * sqq - smq * stq) / det, (stt * smq - stq * smt) / det
            if a > 0 and b >= 0:
                return a, b
    # Une seule situation mesuree : tout est compte au token (prudent si on demande moins de requetes)
    return max(o / t for o, t, _ in points), 0.0


def cout_token(m, kv, spec, seqs, mesures=None):
    """(octets par token d'une copie, octets reserves aux requetes, origine) pour ce reglage."""
    points = (lire_mesures() if mesures is None else mesures).get(f"{m['depot']}|{kv}|{spec}")
    if points:
        a, b = cout_mesure(points)
        return a, b * seqs, "mesure"
    octets = 1 if kv == "fp8" else 2
    par_token = m["kv_valeurs_par_token"] * octets
    reserve = 0
    if m.get("facteur_hybride", 1) > 1:
        # Coefficients recales sur les mesures de Qwen 3.6, 3.8 et 4 sur cette station (vLLM 0.34) :
        # un token coute environ la moitie de « toutes les couches gardent le contexte », chaque requete
        # environ 40 % de l'etat theorique des couches lineaires, et le decodage speculatif multiplie le cout
        # d'un token (etats des tokens proposes) : x1,7 (DFlash, EAGLE, n-gram), x2,8 (MTP).
        par_token *= m["facteur_hybride"] / 2
        reserve = m.get("etat_requete", 0) * 0.4 * seqs
        par_token *= {"non": 1, "mtp": 2.8}.get(spec, 1.7)
        # Marge : l'ecart restant va de 0,5 a 1,6 fois la realite ; mieux vaut sous-estimer (contexte accepte)
        par_token *= 1.25
    return par_token, reserve, "calcul"


def poids_par_carte(m, repartition, n):
    """Octets des poids sur chaque carte : mesures des demarrages precedents si possible, sinon calcul."""
    mode = "tp1" if n == 1 else (f"dp{n}" if repartition == "dp" else f"tp{n}")
    mesure = (m.get("poids_carte_mesure") or {}).get(mode)
    if mesure:
        return mesure
    return m["poids"] * 1.02 if n == 1 or repartition == "dp" else m["poids"] * 1.03 / n


def requetes_max(m, memoires, util, repartition):
    """Modeles hybrides : vLLM reserve un bloc d'etat (couches lineaires) par requete admise et refuse de
    demarrer si max_num_seqs depasse le nombre de blocs. Borne prudente : memoire du cache d'une carte /
    etat d'une requete sur cette carte (vLLM 0.34 : 146 blocs pour 2,95 Go avec Qwen3.6, cette borne en
    donne 96). None : pas de limite."""
    etat = m.get("etat_requete") or 0
    if not etat:
        return None
    n = len(memoires)
    libre = min(memoires) * util - RESERVE_CARTE - poids_par_carte(m, repartition, n)
    parts = n if repartition == "tp" and n > 1 else 1
    return max(0, int(libre / (etat / parts)))


def capacite(m, memoires, util, repartition, kv, spec="non", seqs=64, mesures=None):
    """Tokens que le cache KV peut contenir (au total, toutes copies confondues) ; None si le modele ne tient pas."""
    n = len(memoires)
    utile = min(memoires) * util - RESERVE_CARTE
    par_token, reserve, _ = cout_token(m, kv, spec, seqs, mesures)
    if repartition == "dp" and n > 1:
        libre = utile - poids_par_carte(m, "dp", n)
        if libre <= 0:
            return None
        return max(0, int((libre - reserve) / par_token)) * n
    # Modele coupe : poids et tetes KV partages entre les cartes (sauf cache MLA, recopie partout)
    libre = utile - poids_par_carte(m, "tp", n)
    if libre <= 0:
        return None
    partage = 1 if m["mla"] else min(n, max(1, m["tetes_kv"]))
    return max(0, int((libre * partage - reserve) / par_token))


def arrondi(x, pas=1024):
    return int(x // pas * pas)


def part_documents(memoires):
    """Part de chaque carte laissee aux embeddings et au reranker (IA_RAG_GPU=oui), comme ia-vllm-lancer."""
    st = lire_conf(STATION)
    if st.get("IA_RAG", "oui") == "non" or st.get("IA_RAG_GPU") != "oui" or not memoires:
        return 0.0
    go = int(st["IA_RAG_GPU_GO"]) if st.get("IA_RAG_GPU_GO", "").isdigit() else 3
    if len(memoires) < 2 and not UNE_CARTE:
        go *= 2   # une seule carte dans la machine : elle porte les deux services
    return go * GIO / min(memoires)


def memoire_vive_go():
    try:
        with open("/proc/meminfo", encoding="utf-8") as f:
            return next(int(l.split()[1]) // 1048576 for l in f if l.startswith("MemTotal"))
    except (OSError, StopIteration, ValueError):
        return 0


def cache_ram(m):
    """VLLM_KV_RAM : « auto » (la moitie de la RAM, comme ia-vllm-lancer), moins ce que le modele garde
    lui-meme en memoire vive (table n-gram de Qwen 4), avec 2 Go de marge."""
    if not m.get("hors_carte"):
        return "auto"
    ram = memoire_vive_go()
    if not ram:
        return "auto"
    reste = min(ram // 2, ram - 24) - (-(-m["hors_carte"] // GIO)) - 2
    return str(reste) if reste >= 4 else "non"


def famille(m):
    return next((f for f in IMAGES_VLLM_FAMILLE if m["type"].startswith(f)), None)


# Modeles qu'ia-maj-vllm a fait passer avec succes sur une version stable : lignes « depot version »
STABLES_OK = os.path.join(os.environ.get("IA_ETAT_DIR", "/var/lib/ia"), "vllm-image-modele-inutile")


def version(tag):
    return tuple(int(x) for x in re.findall(r"\d+", tag or "")[:3])


def image_modele(m, moteur, conf):
    """Image propre au modele (VLLM_IMAGE_MODELE), vide si la version stable installee le sert deja."""
    if moteur != "vllm" or not famille(m):
        return ""
    stable = version(conf.get("VLLM_IMAGE", "").rpartition(":")[2])
    try:
        with open(STABLES_OK) as f:
            for ligne in f:
                depot, _, tag = ligne.strip().partition(" ")
                if depot == m["depot"] and stable and stable >= version(tag):
                    return ""
    except OSError:
        pass
    return IMAGES_VLLM_FAMILLE[famille(m)]


def prereglages(m, memoires, conf, brouillons, moteur="vllm"):
    if moteur == "sglang" and m["type"].startswith(FAMILLES_SANS_SGLANG):
        return [], "SGLang ne sert pas encore ce modèle sur cette station (vLLM seulement)"
    util = max(0.3, float(conf.get("VLLM_GPU_MEM") or 0.92) - part_documents(memoires))
    n = len(memoires)
    ctx_courant = min(m["contexte_max"], CONTEXTE_COURANT)
    kv_fp8 = "fp8" if m["kv_fp8"] else "auto"
    brouillon = brouillons.get(nom_court(m["depot"]))
    spec = brouillon if brouillon else (("mtp", "") if m["mtp"] else ("non", ""))
    if capacite(m, memoires, util, "tp", kv_fp8) is None:
        return [], (f"trop gros : {m['poids'] / 1e9:.0f} Go de poids pour {n} carte(s) de "
                    f"{min(memoires) / GIO:.0f} Go (prenez une version quantifiée en 4 bits)")
    # Une copie par carte : seulement si chaque carte garde de la place pour au moins 8 requetes courantes
    dp_possible = n > 1 and (capacite(m, memoires, util, "dp", kv_fp8) or 0) >= n * 8 * min(ctx_courant, 16384)
    liste = []

    def ajouter(nom, description, repartition, kv, ctx, seqs, lot, speculatif, minimum_requetes=1, pleins_auto=2):
        # Precision d'origine si le cache tient au moins « pleins_auto » contextes pleins, sinon FP8
        if kv == "auto" and (capacite(m, memoires, util, repartition, "auto", speculatif[0], seqs) or 0) \
                < ctx * max(pleins_auto, minimum_requetes):
            kv = kv_fp8   # pas assez de place en precision d'origine : cache KV FP8
        borne = requetes_max(m, memoires, util, repartition)
        if borne is not None and seqs > borne:
            seqs = max(8, borne // 8 * 8)
            if seqs > borne:
                return   # meme 8 requetes ne tiennent pas
        cap = capacite(m, memoires, util, repartition, kv, speculatif[0], seqs)
        # Modeles hybrides : chaque requete admise reserve un etat ; trop de requetes simultanees etouffent le
        # cache. On en admet moins tant que le cache ne tient pas la moitie d'entre elles (requetes courantes).
        while cap is not None and seqs > 16 and cap // REQUETE_TYPE < seqs // 2:
            seqs //= 2
            cap = capacite(m, memoires, util, repartition, kv, speculatif[0], seqs)
        if cap is None:
            return
        par_copie = cap // (n if repartition == "dp" else 1)
        ctx = min(ctx, arrondi(par_copie / minimum_requetes))
        if ctx < 4096:
            return
        reglages = {
            "VLLM_MOTEUR": moteur, "VLLM_MODELE": m["depot"], "VLLM_MAX_LEN": str(ctx), "VLLM_KV_DTYPE": kv,
            ("VLLM_ARGS_SUP" if moteur == "vllm" else "SGLANG_ARGS_SUP"): m["options"][moteur],
            "VLLM_REPARTITION": repartition, "VLLM_MAX_SEQS": str(seqs), "VLLM_MAX_BATCH_TOKENS": str(lot),
            "VLLM_SPECULATIF": speculatif[0], "VLLM_SPEC_BROUILLON": speculatif[1],
            "VLLM_SPEC_TOKENS": TOKENS_SPEC.get(speculatif[0], "3"), "VLLM_ASYNC": "auto", "VLLM_KV_RAM": cache_ram(m),
            # Toujours ecrits (vides pour les autres modeles) : un changement de modele les remet a zero
            "VLLM_IMAGE_MODELE": image_modele(m, moteur, conf),
            # Modele pour lequel ces deux reglages ont ete ecrits : ia-vllm-lancer les ignore pour un autre
            # (changement de modele par la console ou ia-modele sans passer par un prereglage)
            "VLLM_IMAGE_MODELE_POUR": m["depot"] if image_modele(m, moteur, conf) else "",
            "VLLM_MTP_INDEX_PARTAGE": "oui" if m["type"].startswith("qwen4") and speculatif[0] == "mtp" else "",
        }
        liste.append({
            "nom": nom, "titre": TITRES[nom], "description": description, "reglages": reglages, "moteur": moteur,
            "estimation": {"tokens_cache": cap, "requetes_courantes": cap // REQUETE_TYPE,
                           "requetes_contexte_plein": cap // ctx,
                           "origine": cout_token(m, kv, speculatif[0], seqs)[2]},
        })

    repart_eq = "dp" if dp_possible and m["poids"] < 0.35 * min(memoires) else "tp"
    ajouter("equilibre", "Le meilleur compromis pour un usage courant : contexte de 32k, cache en précision d'origine si la place le permet.",
            repart_eq, "auto", ctx_courant, 64, 8192, spec)
    ajouter("reactivite", "Une personne à la fois : modèle coupé sur les cartes et décodage spéculatif, pour les réponses les plus rapides.",
            "tp", "auto", ctx_courant, 16, 8192, spec if spec[0] != "non" else ("ngram", ""), pleins_auto=1)
    ajouter("debit", "Beaucoup de requêtes en parallèle (API, plusieurs utilisateurs) : "
            + ("une copie du modèle par carte, " if dp_possible else "") + "cache FP8, sans décodage spéculatif.",
            "dp" if dp_possible else "tp", kv_fp8, min(m["contexte_max"], 16384), 256, 16384, ("non", ""))
    long_ctx = m["contexte_max"]
    if long_ctx > ctx_courant:
        ajouter("long", "Gros documents : le plus long contexte possible (au moins 2 à la fois), cache FP8.",
                "tp", kv_fp8, long_ctx, 8, 8192, ("non", ""), minimum_requetes=2)
        if liste and liste[-1]["nom"] == "long" and int(liste[-1]["reglages"]["VLLM_MAX_LEN"]) <= ctx_courant:
            liste.pop()   # pas plus long que l'equilibre : sans interet
    return liste, None


def inventaire():
    if os.geteuid() == 0 and not os.environ.get("IA_TEST"):
        mesurer()   # demarrages recents de vLLM : estimations au plus pres de la realite
    conf = lire_conf()
    memoires = cartes(conf)
    trouves = [x for x in (lire_modele(d) for d in sorted(glob.glob(f"{HUB}/models--*"))) if x]
    brouillons = dict(BROUILLONS_CONNUS)
    installes = {}
    for b in sorted((x for x in trouves if "brouillon_pour" in x), key=lambda x: PRIORITE_SPEC.get(x["methode"], 9), reverse=True):
        installes[b["depot"]] = b
        if b["brouillon_pour"]:
            # Un brouillon installe remplace un brouillon connu moins efficace (DFlash avant EAGLE-3)
            connu = brouillons.get(b["brouillon_pour"])
            if not connu or PRIORITE_SPEC.get(b["methode"], 9) <= PRIORITE_SPEC.get(connu[0], 9):
                brouillons[b["brouillon_pour"]] = (b["methode"], b["depot"])
    moteur_actuel = conf.get("VLLM_MOTEUR") or "vllm"
    modeles = []
    for m in trouves:
        if "brouillon_pour" in m:
            continue
        actuel = m["depot"] == conf.get("VLLM_MODELE")
        n = max(1, len(memoires))
        fiche = {"depot": m["depot"], "taille_go": round(m.get("poids_fichiers", m["poids"]) / 1e9, 1),
                 # Memoire minimale par carte, sans cache KV : poids, activations, graphes CUDA (ia-images)
                 "besoin_carte_mio": {"tp": int((poids_par_carte(m, "tp", n) + RESERVE_CARTE) / 2 ** 20),
                                      "dp": int((poids_par_carte(m, "dp", n) + RESERVE_CARTE) / 2 ** 20),
                                      # Seul sur une carte (images sur l'autre)
                                      "une": int((poids_par_carte(m, "tp", 1) + RESERVE_CARTE) / 2 ** 20)},
                 "quantification": m["quantification"],
                 "type": m["type"], "moe": m["moe"], "contexte_max": m["contexte_max"], "mtp": m["mtp"], "actuel": actuel}
        for moteur in MOTEURS:
            cle = "prereglages" if moteur == "vllm" else f"prereglages_{moteur}"
            liste, raison = prereglages(m, memoires, conf, brouillons, moteur) if not m["incomplet"] \
                else ([], "téléchargement en cours ou interrompu")
            fiche[cle], fiche["remarque"] = liste, raison
            if actuel and moteur == moteur_actuel:
                fiche["prereglage_actuel"] = next((p["nom"] for p in liste if all(
                    conf.get(k, "") == v for k, v in p["reglages"].items())), None)
        fiche.setdefault("prereglage_actuel", None)
        modeles.append(fiche)
    return {"cartes": [round(x / GIO, 1) for x in memoires], "modeles": modeles, "moteur": moteur_actuel,
            "brouillons": sorted(installes)}


def appliquer(depot, nom, moteur="vllm"):
    if moteur not in MOTEURS:
        sys.exit(f"Moteur inconnu : {moteur} (vllm ou sglang)")
    inv = inventaire()
    m = next((x for x in inv["modeles"] if x["depot"] == depot), None)
    if not m:
        sys.exit(f"Modèle non installé : {depot}")
    p = next((x for x in m["prereglages" if moteur == "vllm" else f"prereglages_{moteur}"] if x["nom"] == nom), None)
    if not p:
        sys.exit(f"Préréglage indisponible pour ce modèle : {nom}" + (f" ({m['remarque']})" if m["remarque"] else ""))
    try:
        with open(CONF, encoding="utf-8") as f:
            lignes = f.read().splitlines()
    except OSError:
        sys.exit(f"{CONF} introuvable : lancez d'abord install.sh")
    restantes = dict(p["reglages"])
    for i, ligne in enumerate(lignes):
        cle = ligne.split("=", 1)[0].strip() if "=" in ligne and not ligne.lstrip().startswith("#") else None
        if cle in restantes:
            lignes[i] = f'{cle}="{restantes.pop(cle)}"'
    lignes += [f'{k}="{v}"' for k, v in restantes.items()]
    proposee = f"{CONF}.proposee"
    with open(proposee, "w", encoding="utf-8") as f:
        f.write("\n".join(lignes) + "\n")
    r = p["reglages"]
    print(f"Préréglage « {p['titre']} » ({'SGLang' if moteur == 'sglang' else 'vLLM'}) pour {depot} : "
          f"contexte {r['VLLM_MAX_LEN']} tokens, cache KV {r['VLLM_KV_DTYPE']}, "
          f"{'une copie par carte' if r['VLLM_REPARTITION'] == 'dp' else 'modèle coupé sur les cartes'}, "
          f"décodage spéculatif {r['VLLM_SPECULATIF']}, {r['VLLM_MAX_SEQS']} requêtes simultanées au plus.", flush=True)
    os.execv(f"{BIN}/ia-appliquer-vllm", [f"{BIN}/ia-appliquer-vllm", proposee])


def afficher():
    inv = inventaire()
    print(f"Cartes : {len(inv['cartes'])} x {min(inv['cartes'] or [0]):.0f} Go")
    if not inv["modeles"]:
        print("Aucun modèle téléchargé (choisissez-en un dans la console, onglet Modèle & inférence).")
    print(f"Moteur en service : {'SGLang' if inv['moteur'] == 'sglang' else 'vLLM'}")
    for m in inv["modeles"]:
        print(f"\n{m['depot']}{'   <- actuel' if m['actuel'] else ''}")
        print(f"  {m['taille_go']} Go, {m['quantification']}" + (f", MoE {m['moe']} experts" if m["moe"] else "")
              + f", contexte jusqu'à {m['contexte_max']} tokens")
        if m["remarque"]:
            print(f"  {m['remarque']}")
        for p in m["prereglages"] + m["prereglages_sglang"]:
            r, e = p["reglages"], p["estimation"]
            print(f"  {p['moteur']:6} {p['nom']:11} {p['titre']:14} contexte {int(r['VLLM_MAX_LEN']):>7}  KV {r['VLLM_KV_DTYPE']:4}  "
                  f"{'1 copie/carte' if r['VLLM_REPARTITION'] == 'dp' else 'coupé       '}  spéculatif {r['VLLM_SPECULATIF']:6}  "
                  f"~{e['requetes_courantes']} requêtes de 4k tokens en cache"
                  + ("  <- appliqué" if p["nom"] == m["prereglage_actuel"] and p["moteur"] == inv["moteur"] and m["actuel"] else ""))
    if inv["brouillons"]:
        print(f"\nModèles brouillons (DFlash, EAGLE-3) installés : {', '.join(inv['brouillons'])}")
    print("\nAppliquer : sudo ia-prereglages appliquer <dépôt> <préréglage> [vllm|sglang]   (ou console, onglet Modèle & inférence)")


def main():
    args = sys.argv[1:]
    if args[:1] == ["--json"]:
        print(json.dumps(inventaire(), ensure_ascii=False))
    elif args[:1] == ["--mesurer"]:
        print(f"{mesurer()} mesure(s) nouvelle(s) du cache KV ({MESURES}).")
    elif args[:1] == ["appliquer"] and len(args) in (3, 4):
        appliquer(args[1], args[2], args[3] if len(args) == 4 else "vllm")
    elif not args:
        afficher()
    else:
        print(__doc__.strip())
        sys.exit(1)


if __name__ == "__main__":
    main()
