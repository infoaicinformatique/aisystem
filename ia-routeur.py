#!/usr/bin/env python3
"""Routeur local d'IA-Station (127.0.0.1:8100) : une seule adresse pour tous les modeles et services.

Place entre la passerelle de l'API distante (nginx) ou Open WebUI et les serveurs :
  127.0.0.1:8000  moteur principal (vLLM ou SGLang), modele « local »
  127.0.0.1:8001  second modele (option « deux modeles », une carte chacun)
  127.0.0.1:8002  embeddings (documents : Qwen3-Embedding)          /v1/embeddings
  127.0.0.1:8003  reranker (documents : bge-reranker-v2-m3)        /v1/rerank (format Cohere / Jina)
  127.0.0.1:8004  voix (option : Whisper et Kokoro)                /v1/audio/transcriptions, /v1/audio/speech

Il :
  - envoie chaque requete au bon serveur selon le champ « model » et la route ; un nom de modele
    inconnu va au modele principal (les clients reglés sur « gpt-4o » fonctionnent tels quels) ;
  - compte les tokens consommes par cle d'API (en-tete X-IA-Cle pose par nginx ; « local » pour les
    appels depuis la machine) dans /var/lib/ia/consommation.db, et les expose a Prometheus (/metrics) ;
  - applique les quotas de tokens par jour et par mois de chaque cle (api-cles.tsv, colonnes 6 et 7) :
    au-dela, erreur 429 « quota_exceeded » jusqu'au jour (ou au mois) suivant ;
  - en mode bascule (deux modeles sur toutes les cartes, un seul eveille), reveille le modele demande :
    il attend la fin des requetes en cours sur l'autre, l'endort (poids en memoire vive) et reveille
    celui-ci, en quelques secondes. Les requetes arrivees entre-temps attendent leur tour.
Routes internes (jamais exposees par nginx) : /metrics, /sante, /conso.
"""
import http.client
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

ETC = os.environ.get("IA_ETC", "/etc/ia")
ETAT = os.environ.get("IA_ETAT_DIR", "/var/lib/ia")
BASE = os.environ.get("IA_ROUTEUR_BASE", f"{ETAT}/consommation.db")
ECOUTE = os.environ.get("IA_ROUTEUR_ECOUTE", "127.0.0.1")
PORT = int(os.environ.get("IA_ROUTEUR_PORT", "8100"))
HOTE = os.environ.get("IA_ROUTEUR_HOTE", "127.0.0.1")
PORTS = {"principal": 8000, "second": 8001, "embeddings": 8002, "reranker": 8003, "voix": 8004}
for _k in PORTS:
    PORTS[_k] = int(os.environ.get(f"IA_PORT_{_k.upper()}", PORTS[_k]))

EMBEDDINGS = "Qwen/Qwen3-Embedding-0.6B"
# Memoire des utilisateurs d'Open WebUI (ia-memoire) : la relecture qui decide quoi retenir passe par ici ;
# on y ajoute les regles de la station (que du professionnel, rien de sensible) et on coupe la reflexion.
MARQUE_MEMOIRE = "You are Open WebUI's private memory reviewer"
REGLES_MEMOIRE = """
Regles de la station (prioritaires sur les precedentes) :
- Ne retenir que le cadre professionnel de l'utilisateur : poste, service, sites ou batiments dont il
  s'occupe, projets et dossiers en cours, outils utilises, preferences de reponse (format, longueur, langue).
- Ne jamais retenir : mots de passe, codes, identifiants, cles ou numeros d'acces ; sante ; vie privee ou
  familiale ; opinions politiques, religieuses ou syndicales ; coordonnees bancaires ou numeros de carte ;
  informations sur d'autres personnes nommees (collegues, clients, fournisseurs).
- Ne pas retenir le contenu des documents consultes (il est deja dans la base de documents).
- En cas de doute, ne rien retenir. Rediger chaque souvenir en francais, en une phrase courte.
- Si l'utilisateur demande d'oublier quelque chose, supprimer le souvenir correspondant (action remove).
"""
RERANKER = "BAAI/bge-reranker-v2-m3"
STT = "deepdml/faster-whisper-large-v3-turbo-ct2"
TTS = "speaches-ai/Kokoro-82M-v1.0-ONNX"
VOIX_FR = "ff_siwis"
VOIX_OPENAI = {"alloy", "ash", "ballad", "coral", "echo", "fable", "onyx", "nova", "sage", "shimmer", "verse"}
STT_OPENAI = (b"whisper-1", b"gpt-4o-transcribe", b"gpt-4o-mini-transcribe")
COMPTEES = ("/v1/chat/completions", "/v1/completions", "/v1/responses", "/v1/embeddings")
ENTETES_SAUT = {"connection", "keep-alive", "transfer-encoding", "te", "trailer", "upgrade",
                "proxy-authorization", "proxy-authenticate", "content-length", "host", "x-ia-cle"}


# ================================================================ configuration (relue si modifiee)

class Fichiers:
    def __init__(self):
        self.cache = {}

    def lire(self, chemin, lecteur):
        try:
            m = os.stat(chemin).st_mtime_ns
        except OSError:
            return lecteur(None)
        c = self.cache.get(chemin)
        if not c or c[0] != m:
            try:
                with open(chemin, encoding="utf-8") as f:
                    c = (m, lecteur(f.read()))
            except OSError:
                c = (m, lecteur(None))
            self.cache[chemin] = c
        return c[1]


FICHIERS = Fichiers()


def conf_shell(texte):
    v = {}
    for ligne in (texte or "").splitlines():
        if "=" in ligne and not ligne.lstrip().startswith("#"):
            k, val = ligne.split("=", 1)
            v[k.strip()] = val.strip().strip('"')
    return v


QUOTAS_SIGNALES = set()


def signaler_quota(cle, periode, depuis, quota):
    """Webhook « api.quota », une fois par cle et par periode."""
    if (cle, depuis) in QUOTAS_SIGNALES:
        return
    QUOTAS_SIGNALES.add((cle, depuis))
    outil = os.environ.get("IA_WEBHOOKS", "/usr/local/bin/ia-webhooks")
    if os.access(outil, os.X_OK):
        try:
            subprocess.Popen([outil, "emettre", "api.quota", f"Quota {periode} atteint : clé « {cle} »",
                              f"La clé « {cle} » a utilisé ses {quota} tokens {periode} : ses requêtes sont refusées "
                              "jusqu'à la période suivante (quota modifiable dans la console, onglet API distante).",
                              "--gravite", "alerte", "--donnees",
                              json.dumps({"cle": cle, "periode": periode, "quota": quota})],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError:
            pass


def quotas(texte):
    """api-cles.tsv : nom, cle, creation, expiration, limite, quota jour, quota mois (tokens)."""
    q = {}
    for ligne in (texte or "").splitlines():
        p = ligne.split("\t")
        if p and p[0]:
            def n(i):
                try:
                    return int(p[i]) if len(p) > i and int(p[i]) > 0 else None
                except ValueError:
                    return None
            q[p[0]] = (n(5), n(6))
    return q


def station():
    return FICHIERS.lire(f"{ETC}/station.conf", conf_shell)


def loras():
    """Adaptateurs servis : seulement par vLLM, et pour le modele sur lequel ils ont ete actives."""
    v = FICHIERS.lire(f"{ETC}/vllm.conf", conf_shell)
    if v.get("VLLM_MOTEUR", "vllm") != "vllm" or v.get("VLLM_LORA_MODELE", v.get("VLLM_MODELE")) != v.get("VLLM_MODELE"):
        return set()
    return set(filter(None, v.get("VLLM_LORA", "").split(",")))


def services():
    s = station()
    second = FICHIERS.lire(f"{ETC}/vllm2.conf", conf_shell) if s.get("IA_DEUX_MODELES") == "oui" else {}
    return {"rag": s.get("IA_RAG", "oui") == "oui", "voix": s.get("IA_VOIX", "non") == "oui",
            "second": second.get("VLLM_NOM_SERVI") or ("second" if second else None),
            "second_depot": second.get("VLLM_MODELE", ""),
            # adaptateurs LoRA servis par le moteur principal, chacun sous son nom
            "loras": loras(),
            "veille": bool(second) and s.get("IA_DEUX_MODELES_MODE") == "veille"}


def court(depot):
    return depot.rsplit("/", 1)[-1].lower()


# ================================================================ bascule (mode veille)

class Commutateur:
    """Un seul des deux modeles eveille a la fois (vLLM « sleep mode », niveau 1 : poids en memoire vive).
    prendre(cible) bloque jusqu'a ce que cible soit eveille et compte la requete ; rendre(cible) la decompte.
    Une bascule n'a lieu que quand l'autre modele n'a plus de requete en cours ; tant qu'une requete attend
    l'autre modele, les nouvelles requetes pour le modele eveille attendent aussi (chacun son tour)."""
    AUTRE = {"principal": "second", "second": "principal"}

    def __init__(self):
        self.cond = threading.Condition()
        self.actif = None
        self.en_cours = {"principal": 0, "second": 0}
        self.attente = {"principal": 0, "second": 0}
        self.droit = 0         # requetes attendant le modele reveille, admises avant toute nouvelle bascule
        self.bascules = 0
        self.derniere = None   # {"vers", "duree_s", "date"}

    @staticmethod
    def appeler(nom, methode, chemin, timeout):
        c = http.client.HTTPConnection(HOTE, PORTS[nom], timeout=timeout)
        try:
            c.request(methode, chemin)
            r = c.getresponse()
            corps = r.read()
            if r.status >= 400:
                raise OSError(f"{chemin} : HTTP {r.status}")
            return corps
        finally:
            c.close()

    def endormi(self, nom):
        try:
            return bool(json.loads(self.appeler(nom, "GET", "/is_sleeping", 5)).get("is_sleeping"))
        except (OSError, ValueError, http.client.HTTPException):
            return None

    def basculer(self, cible):
        autre, debut = self.AUTRE[cible], time.time()
        try:
            if self.endormi(autre) is False:
                self.appeler(autre, "POST", "/sleep?level=1", 180)
            if self.endormi(cible) is not False:
                self.appeler(cible, "POST", "/wake_up", 300)
        except Exception:
            self.actif = None   # etat inconnu : relu a la prochaine requete
            raise
        self.actif = cible
        self.bascules += 1
        self.derniere = {"vers": cible, "duree_s": round(time.time() - debut, 1), "date": time.strftime("%Y-%m-%d %H:%M:%S")}
        print(f"bascule vers {cible} en {self.derniere['duree_s']} s", flush=True)

    def prendre(self, cible, delai=600):
        """True quand cible est eveille (requete comptee) ; False si l'attente depasse delai secondes.
        Chacun son tour : quand des requetes attendent l'autre modele, les nouvelles requetes pour le modele
        eveille attendent aussi ; apres une bascule, celles qui attendaient le modele reveille passent
        toutes (droit) avant qu'une nouvelle bascule soit possible."""
        autre, fin, admise = self.AUTRE[cible], time.time() + delai, False
        with self.cond:
            self.attente[cible] += 1
            try:
                while True:
                    if self.actif == cible and (self.droit > 0 or not self.attente[autre]):
                        # Premiere requete apres un temps calme : l'etat reel a pu changer (redemarrage)
                        if self.en_cours[cible] or self.endormi(cible) is False:
                            self.en_cours[cible] += 1
                            self.droit = max(0, self.droit - 1)
                            admise = True
                            return True
                        self.actif, self.droit = None, 0
                    if self.actif != cible and self.droit == 0 and not self.en_cours.get(self.actif or autre, 0):
                        self.basculer(cible)
                        self.droit = self.attente[cible]
                        self.cond.notify_all()
                        continue
                    reste = fin - time.time()
                    if reste <= 0:
                        return False
                    self.cond.wait(min(reste, 5))
            finally:
                self.attente[cible] -= 1
                if not admise and self.actif == cible and self.droit > 0:
                    self.droit -= 1
                    self.cond.notify_all()

    def rendre(self, cible):
        with self.cond:
            self.en_cours[cible] = max(0, self.en_cours[cible] - 1)
            self.cond.notify_all()

    def etat(self):
        return {"eveille": self.actif, "en_cours": dict(self.en_cours), "en_attente": dict(self.attente),
                "bascules": self.bascules, "derniere": self.derniere}


COMMUTATEUR = Commutateur()


# ================================================================ consommation

class Consommation:
    def __init__(self, chemin):
        os.makedirs(os.path.dirname(chemin) or ".", exist_ok=True)
        self.verrou = threading.Lock()
        self.db = sqlite3.connect(chemin, check_same_thread=False, timeout=30)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("""CREATE TABLE IF NOT EXISTS conso (jour TEXT, cle TEXT, modele TEXT, requetes INTEGER,
                           entree INTEGER, sortie INTEGER, erreurs INTEGER, PRIMARY KEY (jour, cle, modele))""")
        self.db.execute("DELETE FROM conso WHERE jour < date('now', '-400 days')")
        self.db.commit()
        self.compteurs = {}   # (cle, modele, type) -> total depuis le demarrage (Prometheus)

    def noter(self, cle, modele, entree, sortie, erreur):
        jour = time.strftime("%Y-%m-%d")
        with self.verrou:
            self.db.execute("""INSERT INTO conso VALUES (?, ?, ?, 1, ?, ?, ?) ON CONFLICT (jour, cle, modele) DO UPDATE SET
                               requetes = requetes + 1, entree = entree + excluded.entree, sortie = sortie + excluded.sortie,
                               erreurs = erreurs + excluded.erreurs""", (jour, cle, modele, entree, sortie, int(erreur)))
            self.db.commit()
            for t, n in (("entree", entree), ("sortie", sortie), ("requetes", 1), ("erreurs", int(erreur))):
                self.compteurs[(cle, modele, t)] = self.compteurs.get((cle, modele, t), 0) + n

    def total(self, cle, depuis):
        with self.verrou:
            r = self.db.execute("SELECT COALESCE(SUM(entree + sortie), 0) FROM conso WHERE cle = ? AND jour >= ?",
                                (cle, depuis)).fetchone()
        return r[0]

    def resume(self, jours=30):
        aujourdhui, debut_mois = time.strftime("%Y-%m-%d"), time.strftime("%Y-%m-01")
        depuis = time.strftime("%Y-%m-%d", time.localtime(time.time() - jours * 86400))
        with self.verrou:
            lignes = self.db.execute("""SELECT cle, jour, modele, requetes, entree, sortie, erreurs FROM conso
                                        WHERE jour >= ? OR jour >= ? ORDER BY jour""", (depuis, debut_mois)).fetchall()
        res = {}
        for cle, jour, modele, req, e, s, err in lignes:
            r = res.setdefault(cle, {"jour": {"requetes": 0, "tokens": 0}, "mois": {"requetes": 0, "tokens": 0},
                                     "periode": {"requetes": 0, "entree": 0, "sortie": 0, "erreurs": 0},
                                     "modeles": {}, "par_jour": {}})
            if jour == aujourdhui:
                r["jour"]["requetes"] += req
                r["jour"]["tokens"] += e + s
            if jour >= debut_mois:
                r["mois"]["requetes"] += req
                r["mois"]["tokens"] += e + s
            if jour >= depuis:
                p = r["periode"]
                p["requetes"] += req; p["entree"] += e; p["sortie"] += s; p["erreurs"] += err
                r["modeles"][modele] = r["modeles"].get(modele, 0) + e + s
                r["par_jour"][jour] = r["par_jour"].get(jour, 0) + e + s
        q = FICHIERS.lire(f"{ETC}/api-cles.tsv", quotas)
        for cle, r in res.items():
            r["quota_jour"], r["quota_mois"] = q.get(cle, (None, None))
        return res

    def metriques(self):
        lignes = ["# HELP ia_routeur_tokens_total Tokens consommes par cle et modele (entree = question, sortie = reponse)",
                  "# TYPE ia_routeur_tokens_total counter"]
        with self.verrou:
            items = sorted(self.compteurs.items())
        for (cle, modele, t), n in items:
            if t in ("entree", "sortie"):
                lignes.append(f'ia_routeur_tokens_total{{cle="{cle}",modele="{modele}",type="{t}"}} {n}')
        lignes += ["# HELP ia_routeur_requetes_total Requetes par cle et modele", "# TYPE ia_routeur_requetes_total counter", "# TYPE ia_routeur_erreurs_total counter"]
        for (cle, modele, t), n in items:
            if t in ("requetes", "erreurs"):
                nom = "ia_routeur_requetes_total" if t == "requetes" else "ia_routeur_erreurs_total"
                lignes.append(f'{nom}{{cle="{cle}",modele="{modele}"}} {n}')
        return "\n".join(lignes) + "\n"


def usage_de(obj):
    """Tokens (entree, sortie) d'une reponse ou d'un morceau de flux, quel que soit le format."""
    if not isinstance(obj, dict):
        return None
    u = obj.get("usage")
    if not isinstance(u, dict) and isinstance(obj.get("response"), dict):   # API « responses »
        u = obj["response"].get("usage")
    if not isinstance(u, dict):
        return None
    e = u.get("prompt_tokens", u.get("input_tokens", 0)) or 0
    s = u.get("completion_tokens", u.get("output_tokens", 0)) or 0
    if not s and not e:
        e = u.get("total_tokens", 0) or 0
    return int(e), int(s)


# ================================================================ serveur

def erreur_json(message, code="erreur", type_="invalid_request_error"):
    return json.dumps({"error": {"message": message, "type": type_, "code": code}}, ensure_ascii=False).encode()


class Routeur(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"   # reponses terminees par la fermeture : le flux passe tel quel
    server_version = "ia-routeur"

    def log_message(self, fmt, *args):
        pass

    def envoyer(self, code, corps, type_="application/json"):
        if isinstance(corps, str):
            corps = corps.encode()
        try:
            self.send_response(code)
            self.send_header("Content-Type", type_)
            self.send_header("Content-Length", str(len(corps)))
            self.end_headers()
            self.wfile.write(corps)
        except OSError:
            pass

    def cle(self):
        return re.sub(r"[^A-Za-z0-9_-]", "", self.headers.get("X-IA-Cle", ""))[:32] or "local"

    # ---- routes internes
    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/metrics":
            return self.envoyer(200, CONSO.metriques(), "text/plain; version=0.0.4")
        if url.path == "/sante":
            return self.envoyer(200, json.dumps(sante(), ensure_ascii=False))
        if url.path == "/conso":
            jours = int((parse_qs(url.query).get("jours") or ["30"])[0] or 30)
            return self.envoyer(200, json.dumps(CONSO.resume(max(1, min(jours, 400))), ensure_ascii=False))
        if url.path == "/v1/models":
            return self.modeles()
        self.relayer(None)

    def do_POST(self):
        self.relayer(self.lire_corps())

    def do_DELETE(self):
        self.relayer(self.lire_corps())

    def lire_corps(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n > 0 else b""

    def modeles(self):
        """Modeles des moteurs ; les services annexes ne sont listes que pour l'API distante,
        pour ne pas encombrer le choix des modeles dans Open WebUI."""
        sv = services()
        donnees = []
        for nom in ("principal", "second"):
            if nom == "second" and not sv["second"]:
                continue
            try:
                c = http.client.HTTPConnection(HOTE, PORTS[nom], timeout=10)
                c.request("GET", "/v1/models")
                donnees += json.loads(c.getresponse().read()).get("data", [])
            except (OSError, ValueError, http.client.HTTPException):
                pass
        if self.headers.get("X-IA-Cle"):
            maintenant = int(time.time())
            annexes = ([EMBEDDINGS, RERANKER] if sv["rag"] else []) + ([STT, TTS] if sv["voix"] else [])
            donnees += [{"id": m, "object": "model", "created": maintenant, "owned_by": "ia-station"} for m in annexes]
        self.envoyer(200, json.dumps({"object": "list", "data": donnees}))

    # ---- relais
    def destination(self, chemin, corps):
        """(serveur, corps eventuellement modifie, nom du modele pour le comptage, flux demande)."""
        sv = services()
        if chemin.startswith("/v1/audio/"):
            if not sv["voix"]:
                return None, "La voix n'est pas activée sur cette machine (console, onglet Optimisation).", None, False
            if chemin == "/v1/audio/speech":
                d = charger(corps)
                if d is not None:
                    if d.get("model") in (None, "", "tts-1", "tts-1-hd", "gpt-4o-mini-tts"):
                        d["model"] = TTS
                    if d.get("voice") in (None, "") or d.get("voice") in VOIX_OPENAI:
                        d["voice"] = VOIX_FR
                    return "voix", json.dumps(d).encode(), d["model"], False
                return "voix", corps, TTS, False
            for nom in STT_OPENAI:
                corps = corps.replace(b'name="model"\r\n\r\n' + nom + b"\r\n", b'name="model"\r\n\r\n' + STT.encode() + b"\r\n")
            return "voix", corps, STT, False
        if chemin in ("/v1/embeddings", "/embeddings"):
            if not sv["rag"]:
                return None, "Les embeddings (documents) sont désactivés sur cette machine.", None, False
            d = charger(corps) or {}
            d["model"] = EMBEDDINGS
            return "embeddings", json.dumps(d).encode(), EMBEDDINGS, False
        if chemin in ("/v1/rerank", "/rerank", "/v2/rerank"):
            if not sv["rag"]:
                return None, "Le reranker (documents) est désactivé sur cette machine.", None, False
            return "reranker", corps, RERANKER, False
        d = charger(corps)
        if d is None:
            return "principal", corps, "local", False
        if chemin == "/v1/chat/completions":
            regles_memoire(d)
        modele = str(d.get("model") or "")
        cible, servi = "principal", "local"
        if sv["second"] and modele and modele in (sv["second"], sv["second_depot"], court(sv["second_depot"])):
            cible, servi = "second", sv["second"]
        elif modele in sv["loras"]:
            servi = modele
        if "model" in d or chemin in COMPTEES:
            d["model"] = servi
        flux = bool(d.get("stream"))
        if flux and chemin in ("/v1/chat/completions", "/v1/completions"):
            opts = d.get("stream_options") if isinstance(d.get("stream_options"), dict) else {}
            if not opts.get("include_usage"):
                d["stream_options"] = {**opts, "include_usage": True}
                flux = "masquer"   # le client ne l'a pas demande : le morceau d'usage final lui est retire
        return cible, json.dumps(d).encode(), servi, flux

    def relayer(self, corps):
        chemin = urlparse(self.path).path
        if not chemin.startswith(("/v1/", "/health", "/rerank", "/v2/rerank", "/embeddings", "/version", "/tokenize", "/detokenize")):
            return self.envoyer(404, erreur_json("Route inconnue", "not_found"))
        cle = self.cle()
        comptee = chemin in COMPTEES or chemin.startswith("/v1/audio/") or chemin in ("/v1/rerank", "/rerank", "/v2/rerank")
        if comptee and cle != "local":
            qj, qm = FICHIERS.lire(f"{ETC}/api-cles.tsv", quotas).get(cle, (None, None))
            for quota, depuis, periode in ((qj, time.strftime("%Y-%m-%d"), "du jour"), (qm, time.strftime("%Y-%m-01"), "du mois")):
                if quota and CONSO.total(cle, depuis) >= quota:
                    signaler_quota(cle, periode, depuis, quota)
                    return self.envoyer(429, erreur_json(f"Quota de tokens {periode} atteint pour cette clé ({quota} tokens).",
                                                         "quota_exceeded", "insufficient_quota"))
        cible, corps_dest, modele, flux = ("principal", corps, "local", False)
        if corps is not None and self.command == "POST":
            cible, corps_dest, modele, flux = self.destination(chemin, corps)
            if cible is None:
                return self.envoyer(404, erreur_json(corps_dest, "service_disabled"))
        if chemin in ("/v1/rerank", "/rerank", "/v2/rerank"):
            return self.reranker(cle, corps)
        bascule = self.command == "POST" and cible in ("principal", "second") and services()["veille"]
        if bascule:
            try:
                pret = COMMUTATEUR.prendre(cible)
            except (OSError, ValueError, http.client.HTTPException) as e:
                return self.envoyer(503, erreur_json(f"Le modèle demandé n'a pas pu être réveillé ({e}).", "service_unavailable", "server_error"))
            if not pret:
                return self.envoyer(503, erreur_json("L'autre modèle est occupé depuis trop longtemps : réessayez dans un moment.",
                                                     "service_unavailable", "server_error"))
        try:
            return self.relayer_vers(cible, corps_dest, modele, flux, cle, comptee)
        finally:
            if bascule:
                COMMUTATEUR.rendre(cible)

    def relayer_vers(self, cible, corps_dest, modele, flux, cle, comptee):
        entetes = {k: v for k, v in self.headers.items() if k.lower() not in ENTETES_SAUT and k.lower() != "authorization"}
        try:
            amont = http.client.HTTPConnection(HOTE, PORTS[cible], timeout=3600)
            amont.request(self.command, self.path, body=corps_dest, headers=entetes)
            rep = amont.getresponse()
        except (OSError, http.client.HTTPException):
            noms = {"principal": "Le moteur d'inférence", "second": "Le second modèle", "embeddings": "Le service d'embeddings",
                    "voix": "Le service de voix"}
            return self.envoyer(503, erreur_json(f"{noms.get(cible, 'Le service')} ne répond pas (démarrage en cours ?).",
                                                 "service_unavailable", "server_error"))
        est_flux = "text/event-stream" in (rep.getheader("Content-Type") or "")
        u, morceaux = (0, 0), 0
        try:
            self.send_response(rep.status)
            for k, v in rep.getheaders():
                if k.lower() not in ENTETES_SAUT:
                    self.send_header(k, v)
            if not est_flux:
                corps_rep = rep.read()
                self.send_header("Content-Length", str(len(corps_rep)))
                self.end_headers()
                self.wfile.write(corps_rep)
                if comptee:
                    u = usage_de(charger(corps_rep)) or (0, 0)
                    CONSO.noter(cle, modele, u[0], u[1], rep.status >= 400)
                return
            self.end_headers()
            # morceaux : un token genere par morceau (au moins), pour compter meme si le flux est coupe
            # avant le morceau final qui porte l'usage exact (quotas non contournables en coupant)
            u, sauter_vide, morceaux = (0, 0), False, 0
            while True:
                ligne = rep.readline()
                if not ligne:
                    break
                if sauter_vide and ligne in (b"\n", b"\r\n"):
                    sauter_vide = False
                    continue
                if ligne.startswith(b"data: {") and b'"delta"' in ligne:
                    morceaux += 1
                if ligne.startswith(b"data: {") and b'"usage"' in ligne:
                    d = charger(ligne[6:])
                    vu = usage_de(d)
                    if vu and (vu[0] or vu[1]):
                        u = vu
                    if flux == "masquer" and d is not None and d.get("choices") == [] and d.get("usage"):
                        sauter_vide = True
                        continue
                self.wfile.write(ligne)
                if ligne in (b"\n", b"\r\n"):
                    self.wfile.flush()
            self.wfile.flush()
            if comptee:
                CONSO.noter(cle, modele, u[0], u[1], rep.status >= 400)
        except (OSError, http.client.HTTPException):
            # Le client a coupe (ou le moteur, en plein flux) : on ferme la connexion amont, ce qui arrete
            # la generation. Usage exact inconnu : estimation (environ 4 octets par token de la question)
            if comptee:
                if est_flux and u == (0, 0):
                    u = (len(corps_dest or b"") // 4, morceaux)
                CONSO.noter(cle, modele, u[0], u[1], True)
        finally:
            amont.close()

    def reranker(self, cle, corps):
        """Format Cohere / Jina (Open WebUI, n8n...) traduit vers celui de TEI."""
        d = charger(corps) or {}
        docs = d.get("documents") or []
        textes = [x.get("text", "") if isinstance(x, dict) else str(x) for x in docs]
        if not d.get("query") or not textes:
            return self.envoyer(400, erreur_json("« query » et « documents » sont obligatoires."))
        try:
            c = http.client.HTTPConnection(HOTE, PORTS["reranker"], timeout=600)
            c.request("POST", "/rerank", body=json.dumps({"query": d["query"], "texts": textes, "truncate": True}),
                      headers={"Content-Type": "application/json"})
            r = c.getresponse()
            brut = r.read()
            if r.status != 200:
                CONSO.noter(cle, RERANKER, 0, 0, True)
                return self.envoyer(r.status, brut)
            scores = json.loads(brut)
        except (OSError, ValueError, http.client.HTTPException):
            return self.envoyer(503, erreur_json("Le reranker ne répond pas (démarrage en cours ?).", "service_unavailable", "server_error"))
        scores.sort(key=lambda x: -x["score"])
        if d.get("top_n"):
            scores = scores[:int(d["top_n"])]
        resultats = [{"index": x["index"], "relevance_score": x["score"],
                      **({"document": {"text": textes[x["index"]]}} if d.get("return_documents") else {})} for x in scores]
        CONSO.noter(cle, RERANKER, 0, 0, False)
        self.envoyer(200, json.dumps({"model": RERANKER, "results": resultats, "usage": {"total_tokens": 0}}))


def regles_memoire(d):
    """Relecture de memoire d'Open WebUI : regles de la station ajoutees a la consigne, sans reflexion."""
    messages = d.get("messages")
    if not (isinstance(messages, list) and len(messages) >= 2 and isinstance(messages[0], dict)
            and str(messages[0].get("content") or "").startswith(MARQUE_MEMOIRE)
            and isinstance(messages[-1], dict) and isinstance(messages[-1].get("content"), str)):
        return False
    messages[-1]["content"] += "\n" + REGLES_MEMOIRE
    opts = d.get("chat_template_kwargs") if isinstance(d.get("chat_template_kwargs"), dict) else {}
    d["chat_template_kwargs"] = {**opts, "enable_thinking": False}
    return True


def charger(octets):
    try:
        d = json.loads(octets)
        return d if isinstance(d, dict) else None
    except (ValueError, TypeError, UnicodeDecodeError):
        return None


def sante():
    sv = services()
    res = {}
    attendus = {"principal": True, "second": bool(sv["second"]), "embeddings": sv["rag"], "reranker": sv["rag"], "voix": sv["voix"]}
    for nom, actif in attendus.items():
        if not actif:
            res[nom] = "desactive"
            continue
        try:
            c = http.client.HTTPConnection(HOTE, PORTS[nom], timeout=3)
            c.request("GET", "/health")
            res[nom] = "ok" if c.getresponse().status == 200 else "erreur"
        except (OSError, http.client.HTTPException):
            res[nom] = "injoignable"
    if sv["veille"]:
        res["bascule"] = COMMUTATEUR.etat()
    return res


CONSO = None


def main():
    global CONSO
    CONSO = Consommation(BASE)
    serveur = ThreadingHTTPServer((ECOUTE, PORT), Routeur)
    serveur.daemon_threads = True
    print(f"ia-routeur en ecoute sur {ECOUTE}:{PORT}", flush=True)
    try:
        serveur.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
