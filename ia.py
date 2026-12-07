#!/usr/bin/env python3
"""ia - assistant en ligne de commande d'IA-Station.

Modele local servi par vLLM (reparti sur les GPU) par defaut, Claude (cloud) en renfort :
  - si on le demande (-c / /cloud),
  - si le texte depasse la fenetre de contexte du modele local,
  - si vLLM est indisponible (demarrage, mise a jour) ou echoue,
  - si la reponse locale est jugee mauvaise (vide, tronquee, en boucle,
    esquive, ou mal notee par le juge : voir IA_JUGE).

Exemples :
  ia "explique-moi les transformers"
  cat rapport.txt | ia "resume ce document"
  ia -c "analyse ce probleme difficile"
  ia                       # conversation interactive
  ia statut                # GPU, vLLM, cloud
  ia bench                 # vitesse d'inference (1 requete, puis 16 en parallele)
"""
import argparse
import io
import http.client
import json
import os
import shutil
import subprocess
import sys
import threading
import re
import time
import unicodedata
import urllib.error
import urllib.request

SYSTEME = (
    "Tu es l'assistant d'IA-Station, un poste de travail Linux dedie a l'inference. "
    "Reponds en francais, de facon claire et concise, sauf si on te demande autre chose."
)

# ---------------------------------------------------------------- configuration

DEFAUTS = {
    "IA_VLLM": "http://127.0.0.1:8000",
    # Nom sous lequel vLLM sert le modele (--served-model-name)
    "IA_MODELE_LOCAL": "local",
    # Utilise seulement si vLLM ne donne pas sa fenetre de contexte
    "IA_CTX_LOCAL": "32768",
    # Mode « reflexion » des modeles qui en ont un (Qwen3, Qwen4...) : non = reponses directes et rapides
    "IA_REFLEXION_LOCALE": "non",
    # Niveau de reflexion quand elle est active (Qwen4 : low | high | xhigh ; ignore par Qwen3)
    "IA_NIVEAU_REFLEXION": "high",
    "IA_MODELE_CLOUD": "claude-opus-5-5",
    "IA_EFFORT_CLOUD": "medium",
    # Controle de la reponse locale avant de la garder : aucun | local | cloud
    "IA_JUGE": "local",
    # Note minimale (sur 5) donnee par le juge pour garder la reponse locale
    "IA_SEUIL_JUGE": "3",
    "IA_MODELE_JUGE": "",
}


def charger_config():
    conf = dict(DEFAUTS)
    for chemin in ("/etc/ia/ia.conf", os.path.expanduser("~/.config/ia/ia.conf")):
        try:
            with open(chemin, encoding="utf-8") as f:
                for ligne in f:
                    ligne = ligne.strip()
                    if ligne and not ligne.startswith("#") and "=" in ligne:
                        k, v = ligne.split("=", 1)
                        conf[k.strip()] = v.strip().strip('"').strip("'")
        except OSError:
            pass
    for k in list(conf):
        if k in os.environ:
            conf[k] = os.environ[k]
    # Une cle API placee dans ~/.config/ia/ia.conf est transmise au SDK
    if conf.get("ANTHROPIC_API_KEY") and "ANTHROPIC_API_KEY" not in os.environ:
        os.environ["ANTHROPIC_API_KEY"] = conf["ANTHROPIC_API_KEY"]
    return conf


CONF = charger_config()
COULEUR = sys.stderr.isatty()


def info(msg):
    sys.stderr.write(("\033[2m" + msg + "\033[0m" if COULEUR else msg) + "\n")


def erreur(msg):
    sys.stderr.write(("\033[31m" + msg + "\033[0m" if COULEUR else msg) + "\n")


def estimer_tokens(messages):
    return sum(len(texte_de(m["content"])) for m in messages) // 3 + 50


def texte_de(contenu):
    """Texte brut d'un contenu de message (chaine ou liste de blocs)."""
    if isinstance(contenu, str):
        return contenu
    morceaux = []
    for b in contenu:
        d = b if isinstance(b, dict) else {"type": getattr(b, "type", None), "text": getattr(b, "text", None)}
        if d.get("type") == "text" and d.get("text"):
            morceaux.append(d["text"])
    return "\n".join(morceaux)


# ---------------------------------------------------------------- moteur local

class LocalIndisponible(Exception):
    pass


def bascule_active():
    """Mode bascule (deux modeles, un seul eveille a la fois) : seul le routeur sait reveiller « local »."""
    try:
        with open(os.environ.get("IA_STATION_CONF", "/etc/ia/station.conf"), encoding="utf-8") as f:
            return 'IA_DEUX_MODELES_MODE="veille"' in f.read()
    except OSError:
        return False


def vllm(chemin, donnees=None, timeout=5):
    base = CONF["IA_VLLM"]
    if chemin.startswith("/v1/chat/") and bascule_active():
        base = "http://127.0.0.1:8100"
    url = base.rstrip("/") + chemin
    corps = json.dumps(donnees).encode() if donnees is not None else None
    req = urllib.request.Request(url, data=corps, headers={"Content-Type": "application/json"})
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:300]
        raise LocalIndisponible(f"vLLM a renvoye une erreur {e.code} : {detail}") from e
    except (urllib.error.URLError, OSError) as e:
        raise LocalIndisponible(f"vLLM injoignable ({e})") from e


def local_disponible():
    """vLLM repond-il ? (/health ne repond qu'une fois le modele charge sur les GPU)"""
    try:
        with vllm("/health", timeout=2) as r:
            return r.status == 200
    except LocalIndisponible:
        return False


_INFOS_MODELE = {}


def infos_modele():
    """Nom du modele et fenetre de contexte, lus aupres de vLLM."""
    if not _INFOS_MODELE:
        try:
            with vllm("/v1/models", timeout=3) as r:
                m = json.load(r)["data"][0]
            _INFOS_MODELE.update(nom=m.get("root") or m["id"], ctx=int(m.get("max_model_len") or 0))
        except (LocalIndisponible, KeyError, IndexError, ValueError):
            return {"nom": CONF["IA_MODELE_LOCAL"], "ctx": int(CONF["IA_CTX_LOCAL"])}
    return {"nom": _INFOS_MODELE["nom"], "ctx": _INFOS_MODELE["ctx"] or int(CONF["IA_CTX_LOCAL"])}


def corps_local(messages, systeme=SYSTEME, **options):
    corps = {
        "model": CONF["IA_MODELE_LOCAL"],
        "messages": [{"role": "system", "content": systeme}]
                    + [{"role": m["role"], "content": texte_de(m["content"])} for m in messages],
        **options,
    }
    if CONF["IA_REFLEXION_LOCALE"] != "oui":
        # Ignore par les modeles sans mode reflexion
        corps["chat_template_kwargs"] = {"enable_thinking": False}
    elif CONF.get("IA_NIVEAU_REFLEXION", "high") in ("low", "xhigh"):
        # Qwen4 : niveau de reflexion (« high » est son defaut) ; variable ignoree par les autres modeles.
        # Jamais avec enable_thinking=False : Qwen4 refuse cette combinaison.
        corps["chat_template_kwargs"] = {"reasoning_effort": CONF["IA_NIVEAU_REFLEXION"]}
    return corps


def lignes_flux(r):
    """Lignes du flux ; une coupure en cours de reponse (moteur redemarre) devient LocalIndisponible."""
    try:
        yield from r
    except (OSError, http.client.HTTPException) as e:
        raise LocalIndisponible(f"flux de vLLM interrompu ({e})") from e


def repondre_local(messages, verbeux=False, sortie=sys.stdout, **options):
    """Diffuse la reponse de vLLM (flux SSE compatible OpenAI). Renvoie (texte, stats)."""
    corps = corps_local(messages, stream=True, stream_options={"include_usage": True}, **options)
    texte, fin, usage = [], None, {}
    debut = time.time()
    premier = None
    with vllm("/v1/chat/completions", corps, timeout=900) as r:
        for ligne in lignes_flux(r):
            ligne = ligne.decode("utf-8", "replace").strip()
            if not ligne.startswith("data:"):
                continue
            donnees = ligne[5:].strip()
            if donnees == "[DONE]":
                break
            evt = json.loads(donnees)
            if evt.get("usage"):
                usage = evt["usage"]
            for choix in evt.get("choices", []):
                bout = (choix.get("delta") or {}).get("content") or ""
                if bout:
                    premier = premier or time.time()
                    texte.append(bout)
                    sortie.write(bout)
                    sortie.flush()
                fin = choix.get("finish_reason") or fin
    sortie.write("\n")
    maintenant = time.time()
    stats = {
        "fin": fin,
        "tokens": usage.get("completion_tokens", 0),
        "tokens_prompt": usage.get("prompt_tokens", 0),
        "latence": (premier or maintenant) - debut,
        "duree_generation": maintenant - (premier or maintenant),
    }
    if verbeux and stats["tokens"] and stats["duree_generation"] > 0:
        info(f"[local {infos_modele()['nom']} : {stats['tokens']} tokens, "
             f"{stats['tokens'] / stats['duree_generation']:.1f} tokens/s, "
             f"premier mot en {stats['latence']:.2f} s]")
    return "".join(texte), stats


# ---------------------------------------------------------------- moteur cloud

def repondre_cloud(messages, verbeux=False):
    try:
        import anthropic
    except ImportError:
        erreur("Le paquet 'anthropic' n'est pas installe (pip install anthropic).")
        return None

    try:
        client = anthropic.Anthropic()
        # Repli cote serveur : si le modele refuse pour raison de securite,
        # l'API relance automatiquement la requete sur un modele de secours.
        with client.beta.messages.stream(
            model=CONF["IA_MODELE_CLOUD"],
            max_tokens=64000,
            system=SYSTEME,
            messages=messages,
            output_config={"effort": CONF["IA_EFFORT_CLOUD"]},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        ) as flux:
            for bout in flux.text_stream:
                sys.stdout.write(bout)
                sys.stdout.flush()
            final = flux.get_final_message()
    except anthropic.AuthenticationError:
        erreur("Cle API refusee. Verifiez ANTHROPIC_API_KEY dans ~/.config/ia/ia.conf.")
        return None
    except anthropic.RateLimitError:
        erreur("Limite de requetes atteinte cote cloud, reessayez dans un instant.")
        return None
    except anthropic.APIStatusError as e:
        erreur(f"Erreur de l'API ({e.status_code}) : {e.message}")
        return None
    except anthropic.APIConnectionError:
        erreur("Pas de connexion Internet vers l'API.")
        return None
    except (anthropic.AnthropicError, TypeError) as e:
        # Sans identifiants, le SDK leve une TypeError « Could not resolve authentication method »
        if isinstance(e, TypeError) and "authentication" not in str(e):
            raise
        erreur("Cloud non configure : aucune cle API trouvee.\n"
               "Ajoutez ANTHROPIC_API_KEY=sk-ant-... dans ~/.config/ia/ia.conf.")
        return None

    sys.stdout.write("\n")
    if final.stop_reason == "refusal":
        erreur("La demande a ete refusee par le modele.")
    elif final.stop_reason == "max_tokens":
        erreur("[reponse tronquee : limite de longueur atteinte]")
    if verbeux:
        u = final.usage
        info(f"[cloud {final.model} : {u.input_tokens} tokens en entree, {u.output_tokens} en sortie]")
    return final.content


# ---------------------------------------------------------------- controle qualite

ESQUIVES = re.compile(
    r"je ne (sais|peux|suis pas en mesure)|je n'ai pas (acces|la capacite|d'information|assez d'information)"
    r"|en tant qu'(ia|intelligence artificielle|modele de langage)|desole, (mais )?je ne"
    r"|i (don't|do not|cannot|can't) |as an ai|i'm (not able|unable)|i am (not able|unable)"
)
AUTRE_ECRITURE = re.compile(r"[Ѐ-ӿ؀-ۿऀ-ॿ぀-ヿ㐀-鿿가-힯]")


def sans_accents(s):
    s = s.replace("\u2019", "'")
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()


def defaut_evident(question, reponse, stats):
    """Detecteurs rapides et deterministes. Renvoie la raison du rejet, ou None."""
    r = reponse.strip()
    if not r:
        return "reponse vide"
    if stats.get("fin") == "length":
        return "reponse tronquee"
    # Boucle : une meme phrase repetee, ou une suite de 8 mots qui revient sans cesse
    phrases = [p.strip() for p in re.split(r"[.!?\n]+", r) if len(p.strip()) > 20]
    if phrases and max(phrases.count(p) for p in phrases) >= 3:
        return "reponse qui tourne en boucle"
    mots = r.split()
    if len(mots) >= 40:
        suites = [" ".join(mots[i:i + 8]) for i in range(len(mots) - 7)]
        if max(suites.count(s) for s in set(suites)) >= 4:
            return "reponse qui tourne en boucle"
    # Changement d'ecriture (ex. un modele qui bascule en chinois au milieu de la reponse)
    lettres = sum(c.isalpha() for c in r) or 1
    # (au-dela de 30 % des lettres, pour laisser passer un mot cite ou traduit)
    if (len(AUTRE_ECRITURE.findall(r)) / lettres > 0.30
            and not AUTRE_ECRITURE.search(question)):
        return "reponse dans une autre langue"
    # Esquive : la reponse COMMENCE par dire qu'elle ne sait pas (une explication
    # contenant plus loin « je ne peux pas tout detailler » reste acceptee)
    premiere_phrase = re.split(r"(?<=[.!?])\s|\n", r, maxsplit=1)[0][:200]
    if len(r) < 600 and ESQUIVES.search(sans_accents(premiere_phrase)):
        return "le modele local dit ne pas savoir"
    return None


CONSIGNE_JUGE = (
    "Tu es un evaluateur exigeant. On te donne une question et la reponse d'un assistant. "
    "Note la reponse de 1 a 5 : 1 = fausse, hors sujet ou inutile ; 2 = erreurs importantes "
    "ou tres incomplete ; 3 = correcte mais perfectible ; 4 = bonne ; 5 = excellente. "
    "Sois severe sur les erreurs factuelles et les raisonnements faux. "
    "Reponds en JSON : {\"note\": <1-5>, \"raison\": \"<une phrase>\"}."
)
SCHEMA_JUGE = {
    "type": "object",
    "properties": {"note": {"type": "integer"}, "raison": {"type": "string"}},
    "required": ["note", "raison"],
    "additionalProperties": False,
}


def texte_a_juger(question, reponse):
    return f"<question>\n{question}\n</question>\n\n<reponse>\n{reponse}\n</reponse>"


def juger_local(question, reponse):
    corps = corps_local(
        [{"role": "user", "content": texte_a_juger(question, reponse)}],
        systeme=CONSIGNE_JUGE,
        stream=False,
        temperature=0,
        max_tokens=300,
        # Sortie contrainte par vLLM : le JSON respecte forcement le schema
        response_format={"type": "json_schema", "json_schema": {"name": "verdict", "schema": SCHEMA_JUGE}},
    )
    with vllm("/v1/chat/completions", corps, timeout=120) as r:
        return json.loads(json.load(r)["choices"][0]["message"]["content"])


def juger_cloud(question, reponse):
    import anthropic
    client = anthropic.Anthropic()
    rep = client.beta.messages.create(
        model=CONF.get("IA_MODELE_JUGE") or CONF["IA_MODELE_CLOUD"],
        max_tokens=16000,
        system=CONSIGNE_JUGE,
        messages=[{"role": "user", "content": texte_a_juger(question, reponse)}],
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA_JUGE}},
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
    )
    if rep.stop_reason != "end_turn":
        raise RuntimeError(f"juge interrompu ({rep.stop_reason})")
    return json.loads(next(b.text for b in rep.content if b.type == "text"))


def evaluer(messages, reponse, stats, juge, verbeux):
    """Renvoie la raison pour laquelle la reponse locale est insuffisante, ou None."""
    question = texte_de(messages[-1]["content"])
    raison = defaut_evident(question, reponse, stats)
    if raison or juge == "aucun":
        return raison
    # Le juge local ne peut lire que ce qui tient dans sa fenetre de contexte
    if juge == "local" and (len(question) + len(reponse)) // 3 > infos_modele()["ctx"] * 3 // 4:
        return None
    debut = time.time()
    try:
        verdict = (juger_cloud if juge == "cloud" else juger_local)(question, reponse)
        note = int(verdict["note"])
    except Exception as e:  # le juge ne doit jamais empecher de repondre
        if verbeux:
            info(f"[juge {juge} indisponible : {e}]")
        return None
    if verbeux:
        info(f"[juge {juge} : {note}/5 en {time.time() - debut:.1f} s - {verdict.get('raison', '')}]")
    if note < int(CONF["IA_SEUIL_JUGE"]):
        return f"note {note}/5 du juge {juge} : {verdict.get('raison', '')}"
    return None


# ---------------------------------------------------------------- routage

def choisir(messages, mode):
    """Renvoie 'local' ou 'cloud' et la raison du choix."""
    if mode in ("local", "cloud"):
        return mode, "demande explicite"
    if not local_disponible():
        return "cloud", "vLLM indisponible (demarrage, mise a jour ou arret)"
    if estimer_tokens(messages) > infos_modele()["ctx"] * 3 // 4:
        return "cloud", "texte trop long pour le modele local"
    return "local", "par defaut"


def repondre(messages, mode, verbeux=False, juge=None):
    """Repond et renvoie le contenu a ajouter a l'historique (ou None)."""
    juge = juge or CONF["IA_JUGE"]
    cible, raison = choisir(messages, mode)
    if verbeux or raison != "par defaut":
        info(f"-> {cible} ({raison})")
    if cible == "cloud":
        return repondre_cloud(messages, verbeux)

    # En mode auto, si la sortie n'est pas un terminal (fichier, tube), on garde la
    # reponse locale en attente pour n'ecrire que la reponse finalement retenue.
    differe = mode == "auto" and not sys.stdout.isatty()
    tampon = io.StringIO() if differe else sys.stdout
    try:
        texte, stats = repondre_local(messages, verbeux, sortie=tampon)
    except LocalIndisponible as e:
        if mode == "local":
            erreur(str(e))
            return None
        info(f"-> cloud (echec local : {e})")
        return repondre_cloud(messages, verbeux)

    if mode == "auto":
        probleme = evaluer(messages, texte, stats, juge, verbeux)
        if probleme:
            info(f"-> cloud (reponse locale insuffisante : {probleme})")
            if not differe:
                info("---------------- reponse du cloud ----------------")
            contenu = repondre_cloud(messages, verbeux)
            if contenu is not None:
                return contenu
            info("Cloud indisponible : la reponse locale est conservee.")
    if differe:
        sys.stdout.write(tampon.getvalue())
    return texte


# ---------------------------------------------------------------- commandes

def metriques_vllm():
    """Quelques compteurs Prometheus du moteur (vLLM ou SGLang ; les noms varient selon les versions)."""
    try:
        with vllm("/metrics", timeout=3) as r:
            brut = r.read().decode()
    except LocalIndisponible:
        return {}
    valeurs = {}
    for ligne in brut.splitlines():
        if ligne.startswith("#") or " " not in ligne:
            continue
        nom, valeur = ligne.rsplit(" ", 1)
        nom = nom.split("{")[0]
        try:
            valeurs[nom] = valeurs.get(nom, 0.0) + float(valeur)
        except ValueError:
            pass
    def lire(*noms):
        return next((valeurs[n] for n in noms if n in valeurs), None)
    return {
        "en_cours": lire("vllm:num_requests_running", "sglang:num_running_reqs"),
        "en_attente": lire("vllm:num_requests_waiting", "sglang:num_queue_reqs"),
        "cache_kv": lire("vllm:kv_cache_usage_perc", "vllm:gpu_cache_usage_perc", "sglang:token_usage"),
    }


def cmd_statut():
    print("== Cartes graphiques ==")
    if shutil.which("nvidia-smi"):
        r = subprocess.run(
            ["nvidia-smi", "--query-gpu=index,name,memory.used,memory.total,utilization.gpu,"
             "temperature.gpu,power.draw,power.limit", "--format=csv,noheader"],
            capture_output=True, text=True)
        for l in r.stdout.strip().splitlines():
            print("  GPU", l)
    else:
        print("  nvidia-smi introuvable : pilote NVIDIA absent ?")

    print("\n== Moteur local ==")
    if local_disponible():
        m = infos_modele()
        version = "?"
        try:
            with vllm("/version", timeout=3) as r:
                version = json.load(r).get("version", "?")
        except LocalIndisponible:
            pass
        print(f"  Pret sur {CONF['IA_VLLM']} - vLLM {version}")
        print(f"  Modele : {m['nom']} (contexte {m['ctx']} tokens)")
        x = metriques_vllm()
        if x.get("en_cours") is not None:
            print(f"  Requetes en cours : {x['en_cours']:.0f}   en attente : {x['en_attente'] or 0:.0f}")
        if x.get("cache_kv") is not None:
            print(f"  Cache KV utilise : {x['cache_kv'] * 100:.0f} %")
    else:
        print("  Pas pret. Le chargement prend quelques minutes apres un demarrage ou une mise a jour.")
        print("  Suivi : journalctl -u vllm -f")
    try:
        with open("/var/lib/ia/maj-vllm.etat", encoding="utf-8") as f:
            print("  Derniere verification de mise a jour : " + f.read().strip())
    except OSError:
        pass

    print("\n== Cloud ==")
    cle = bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"))
    print(f"  Modele : {CONF['IA_MODELE_CLOUD']} - identifiants : "
          + ("configures" if cle else "absents (ajoutez ANTHROPIC_API_KEY dans ~/.config/ia/ia.conf)"))


def cmd_bench(paralleles=16):
    if not local_disponible():
        erreur("Le moteur local n'est pas pret (journalctl -u vllm -f).")
        return 1
    print(f"Mesure de {infos_modele()['nom']}")
    msg = [{"role": "user", "content": "Ecris un long texte sur l'histoire de l'informatique."}]
    # ignore_eos + max_tokens : chaque requete genere exactement 256 tokens
    opts = {"max_tokens": 256, "ignore_eos": True}
    nul = open(os.devnull, "w")

    _, s = repondre_local(msg, sortie=nul, **opts)
    print(f"  1 requete       : premier mot en {s['latence']:.2f} s, "
          f"{s['tokens'] / max(s['duree_generation'], 1e-9):7.1f} tokens/s")

    resultats, erreurs = [], []
    def une_requete():
        try:
            resultats.append(repondre_local(msg, sortie=nul, **opts)[1])
        except LocalIndisponible as e:
            erreurs.append(e)
    debut = time.time()
    fils = [threading.Thread(target=une_requete) for _ in range(paralleles)]
    for f in fils:
        f.start()
    for f in fils:
        f.join()
    duree = time.time() - debut
    total = sum(r["tokens"] for r in resultats)
    print(f"  {paralleles} en parallele : {total / duree:7.1f} tokens/s au total "
          f"({len(resultats)} reussies, {len(erreurs)} en echec, {duree:.1f} s)")
    enregistrer_mesure(s["tokens"] / max(s["duree_generation"], 1e-9), total / duree)
    return 0 if not erreurs else 1


def enregistrer_mesure(un_flux, paralleles):
    """Garde la mesure avec la configuration du moment (affichee par la console)."""
    v = {}
    try:
        with open(os.environ.get("IA_VLLM_CONF", "/etc/ia/vllm.conf"), encoding="utf-8") as f:
            for ligne in f:
                if "=" in ligne and not ligne.startswith("#"):
                    k, val = ligne.split("=", 1)
                    v[k.strip()] = val.strip().strip('"')
    except OSError:
        pass
    spec = v.get("VLLM_SPECULATIF", "non")
    nom = infos_modele()["nom"]
    if nom == "local":   # SGLang ne renvoie que le nom servi : celui de la configuration
        nom = v.get("VLLM_MODELE") or nom
    ligne = "\t".join([time.strftime("%Y-%m-%d %H:%M"), nom, v.get("VLLM_REPARTITION", "tp"),
                       "ngram" if spec == "oui" else spec, v.get("VLLM_ASYNC", "auto"),
                       f"{un_flux:.1f}", f"{paralleles:.1f}", v.get("VLLM_MOTEUR", "vllm")])
    try:
        with open(os.environ.get("IA_MESURES", "/var/lib/ia/mesures.tsv"), "a", encoding="utf-8") as f:
            f.write(ligne + "\n")
        print("  Mesure enregistree (console, onglet Modele & inference).")
    except OSError:
        pass   # sans droit d'ecriture (utilisateur simple) : affichage seulement


def cmd_chat(mode, verbeux, juge):
    print("IA-Station - conversation. Commandes : /local /cloud /auto /nouveau /quitter")
    historique = []
    while True:
        try:
            invite = {"auto": "ia", "local": "ia[local]", "cloud": "ia[cloud]"}[mode]
            texte = input(f"\n{invite}> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if not texte:
            continue
        if texte in ("/quitter", "/q", "exit"):
            return 0
        if texte in ("/local", "/cloud", "/auto"):
            mode = texte[1:]
            print(f"Mode : {mode}")
            continue
        if texte == "/nouveau":
            historique = []
            print("Nouvelle conversation.")
            continue
        historique.append({"role": "user", "content": texte})
        contenu = repondre(historique, mode, verbeux, juge)
        if contenu is None:
            historique.pop()
        else:
            historique.append({"role": "assistant", "content": contenu})


def main():
    p = argparse.ArgumentParser(prog="ia", description="Assistant IA local + cloud d'IA-Station.")
    p.add_argument("question", nargs="*", help="question (sinon : conversation interactive)")
    g = p.add_mutually_exclusive_group()
    g.add_argument("-l", "--local", action="store_true", help="forcer le modele local")
    g.add_argument("-c", "--cloud", action="store_true", help="forcer le cloud (Claude)")
    p.add_argument("-v", "--verbeux", action="store_true", help="afficher le routage, le juge et les statistiques")
    p.add_argument("-j", "--juge", choices=["aucun", "local", "cloud"],
                   help="controle de la reponse locale avant passage au cloud (defaut : IA_JUGE)")
    a = p.parse_args()

    mode = "local" if a.local else "cloud" if a.cloud else "auto"
    if a.question == ["statut"]:
        return cmd_statut()
    if a.question == ["bench"]:
        return cmd_bench()

    question = " ".join(a.question)
    entree = ""
    if not sys.stdin.isatty():
        # Avec une question en argument, on ne lit l'entree standard que si des
        # donnees arrivent (evite de bloquer dans un script ou une tache cron).
        import select
        if not question or select.select([sys.stdin], [], [], 0.5)[0]:
            entree = sys.stdin.read()
    if not question and not entree:
        return cmd_chat(mode, a.verbeux, a.juge)
    contenu = f"{question}\n\n<document>\n{entree}\n</document>" if entree else question
    return 0 if repondre([{"role": "user", "content": contenu}], mode, a.verbeux, a.juge) is not None else 1


if __name__ == "__main__":
    sys.exit(main() or 0)
