#!/usr/bin/env python3
"""Console web d'administration d'IA-Station.

  ia-console                          lance la console (service systemd « ia-console »)
  ia-console --definir-mot-de-passe   change le mot de passe

Ecoute en HTTPS (port 8443 par defaut, voir /etc/ia/console.conf). Tourne en root
pour pouvoir appliquer les reglages : elle n'execute que des actions predefinies,
avec des valeurs verifiees, jamais de commande libre.
"""
import base64
import getpass
import glob
import struct
import hashlib
import ipaddress
import hmac
import http.server
import json
import os
import pwd
import re
import secrets
import shutil
import ssl
import subprocess
import tempfile
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from http import cookies
from urllib.parse import parse_qs, urlparse

ETC = os.environ.get("IA_ETC", "/etc/ia")
ETAT = os.environ.get("IA_ETAT_DIR", "/var/lib/ia")
BIN = os.environ.get("IA_BIN", "/usr/local/bin")
JOURNAUX = os.environ.get("IA_JOURNAL_DIR", "/var/log/ia")
VLLM = os.environ.get("IA_VLLM", "http://127.0.0.1:8000")
FLAG_REDEMARRAGE = os.environ.get("IA_REBOOT_FLAG", "/var/run/reboot-required")

F_VLLM = f"{ETC}/vllm.conf"
F_STATION = f"{ETC}/station.conf"
F_WEBUI_ADMIN = f"{ETC}/webui-admin"
F_IA = f"{ETC}/ia.conf"
F_CONSOLE = f"{ETC}/console.conf"
F_ALERTES = f"{ETC}/alertes.conf"
F_SAUV_AUTO = f"{ETC}/sauvegarde-auto.conf"
F_SAUV_SECRET = f"{ETC}/sauvegarde-auto.secret"
CLES_SAUV_PUBLIQUES = ("IA_SAUV_AUTO", "IA_SAUV_TYPE", "IA_SAUV_CHEMIN", "IA_SAUV_HOTE", "IA_SAUV_PORT", "IA_SAUV_UTILISATEUR",
                       "IA_SAUV_S3_FOURNISSEUR", "IA_SAUV_S3_POINT", "IA_SAUV_S3_REGION", "IA_SAUV_S3_CLE", "IA_SAUV_HEURE",
                       "IA_SAUV_JOURS", "IA_SAUV_SEMAINES", "IA_SAUV_MOIS", "IA_SAUV_CONVERSATIONS")
DUREE_SESSION = 12 * 3600
MODELES_CLOUD = ["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5", "claude-fable-5-2"]


# ================================================================ fichiers de configuration

def lire_conf(chemin):
    valeurs = {}
    try:
        with open(chemin, encoding="utf-8") as f:
            for ligne in f:
                ligne = ligne.strip()
                if ligne and not ligne.startswith("#") and "=" in ligne:
                    k, v = ligne.split("=", 1)
                    valeurs[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return valeurs


def ouvrir_secret(chemin):
    """Fichier ouvert en ecriture, lisible par root seulement des sa creation."""
    f = os.fdopen(os.open(chemin, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8")
    os.chmod(chemin, 0o600)   # fichier .tmp laisse par une ecriture interrompue
    return f


def ecrire_conf(chemin, modifs, destination=None, mode=0o644):
    """Met a jour des cles en conservant commentaires et ordre ; ecriture atomique."""
    try:
        with open(chemin, encoding="utf-8") as f:
            lignes = f.read().splitlines()
    except OSError:
        lignes = []
    restantes = dict(modifs)
    for i, ligne in enumerate(lignes):
        cle = ligne.split("=", 1)[0].strip() if "=" in ligne and not ligne.lstrip().startswith("#") else None
        if cle in restantes:
            lignes[i] = f'{cle}="{restantes.pop(cle)}"'
    lignes += [f'{k}="{v}"' for k, v in restantes.items()]
    destination = destination or chemin
    os.makedirs(os.path.dirname(destination), exist_ok=True)
    tmp = f"{destination}.tmp{os.getpid()}"
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode), "w", encoding="utf-8") as f:
        f.write("\n".join(lignes) + "\n")
    os.chmod(tmp, mode)
    os.replace(tmp, destination)


# ================================================================ authentification

def hacher(mdp, sel=None):
    sel = sel or secrets.token_bytes(16)
    h = hashlib.scrypt(mdp.encode(), salt=sel, n=2 ** 14, r=8, p=1, dklen=32)
    return f"scrypt${sel.hex()}${h.hex()}"


def mdp_valide(mdp):
    attendu = lire_conf(F_CONSOLE).get("IA_CONSOLE_HASH", "")
    try:
        _, sel, _ = attendu.split("$")
        return hmac.compare_digest(hacher(mdp, bytes.fromhex(sel)), attendu)
    except ValueError:
        return False


SESSIONS = {}
ECHECS = {}
VERROU_AUTH = threading.Lock()


# ---- double authentification (TOTP, RFC 6238 : codes a 6 chiffres toutes les 30 s, Google
# Authenticator, Microsoft Authenticator, Aegis, 2FAS, Bitwarden...)
PAS_UTILISES = {}          # secret -> dernier pas accepte (un code ne sert qu'une fois)
EN_ATTENTE_2FA = {}        # jeton de session -> secret en cours d'activation


def totp(secret, pas):
    cle = base64.b32decode(secret + "=" * (-len(secret) % 8), casefold=True)
    h = hmac.new(cle, struct.pack(">Q", pas), hashlib.sha1).digest()
    o = h[-1] & 0x0F
    return "%06d" % ((struct.unpack(">I", h[o:o + 4])[0] & 0x7FFFFFFF) % 1000000)


def code_valide(secret, code):
    code = re.sub(r"\s", "", str(code or ""))
    if not secret or not re.fullmatch(r"\d{6}", code):
        return False
    maintenant = int(time.time() // 30)
    for pas in (maintenant - 1, maintenant, maintenant + 1):   # horloge du telephone un peu decalee
        if hmac.compare_digest(totp(secret, pas), code):
            with VERROU_AUTH:
                if PAS_UTILISES.get(secret, -1) >= pas:
                    return False
                PAS_UTILISES[secret] = pas
            return True
    return False


def secret_2fa():
    return lire_conf(F_CONSOLE).get("IA_CONSOLE_TOTP", "")


# ---- journal des actions d'administration (qui a change quoi, et quand)
CHAMPS_JOURNAL = ("nom", "action", "depot", "moteur", "critere", "type", "active", "limite", "expire", "quota_jour", "quota_mois",
                  "rag", "rag_gpu", "voix", "docling", "docling_gpu", "recherche", "code", "heure", "modele", "contexte", "port", "http", "adresse",
                  "repartition", "speculatif", "kv", "mode", "reflexion", "perte", "conversations", "cles_seulement", "delai",
                  "donnees", "epoques", "rang", "chemin", "ecriture", "distant", "domaine", "dns")


def journaliser(ip, route, donnees, code):
    """Une ligne par action : date, adresse, route, champs sans secret, resultat (code HTTP)."""
    if not route.startswith("/api/") or route in ("/api/tache",):
        return
    resume = {k: str(v)[:80] for k, v in (donnees or {}).items() if k in CHAMPS_JOURNAL}
    if route.startswith(("/api/2fa", "/api/connexion")):
        resume.pop("code", None)   # code a usage unique de la double authentification : jamais garde
    ligne = json.dumps({"date": time.strftime("%Y-%m-%d %H:%M:%S"), "ip": ip, "route": route, "resultat": code, **resume},
                       ensure_ascii=False)
    fichier = f"{JOURNAUX}/console-actions.log"
    try:
        os.makedirs(JOURNAUX, exist_ok=True)
        if os.path.exists(fichier) and os.path.getsize(fichier) > 2 * 1024 * 1024:   # garde la moitie recente
            with open(fichier, encoding="utf-8") as f:
                lignes = f.readlines()
            with open(fichier, "w", encoding="utf-8") as f:
                f.writelines(lignes[len(lignes) // 2:])
        with open(fichier, "a", encoding="utf-8") as f:
            f.write(ligne + "\n")
        os.chmod(fichier, 0o600)
    except OSError:
        pass


def ouvrir_session():
    jeton = secrets.token_urlsafe(32)
    with VERROU_AUTH:
        SESSIONS[jeton] = time.time() + DUREE_SESSION
    return jeton


def session_valide(jeton):
    with VERROU_AUTH:
        fin = SESSIONS.get(jeton or "")
        if fin and fin > time.time():
            return True
        SESSIONS.pop(jeton or "", None)
        return False


def connexion_bloquee(ip):
    with VERROU_AUTH:
        nb, jusqua = ECHECS.get(ip, (0, 0))
        return jusqua > time.time()


def noter_echec(ip):
    with VERROU_AUTH:
        nb, _ = ECHECS.get(ip, (0, 0))
        nb += 1
        # 5 essais, puis blocage de 60 s (doublant a chaque nouvelle serie)
        ECHECS[ip] = (nb, time.time() + 60 * 2 ** (nb // 5 - 1)) if nb % 5 == 0 else (nb, 0)


# ================================================================ taches de fond (une a la fois)

class Taches:
    def __init__(self):
        self.verrou = threading.Lock()
        self.courante = None
        os.makedirs(JOURNAUX, exist_ok=True)
        self.fichier = f"{JOURNAUX}/console-tache.log"

    def lancer(self, nom, cmd):
        with self.verrou:
            if self.courante and self.courante["code"] is None:
                return False
            # Root seulement : les commandes et leurs sorties peuvent contenir des secrets
            journal = os.fdopen(os.open(self.fichier, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8")
            os.chmod(self.fichier, 0o600)   # fichier cree avant ce reglage
            journal.write(f"$ {' '.join(cmd)}\n")
            journal.flush()
            try:
                proc = subprocess.Popen(cmd, stdout=journal, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
            except OSError as e:
                journal.write(f"Impossible de lancer la commande : {e}\n")
                journal.close()
                self.courante = {"nom": nom, "debut": time.time(), "fin": time.time(), "code": 127}
                return True
            self.courante = {"nom": nom, "debut": time.time(), "fin": None, "code": None}
            threading.Thread(target=self._attendre, args=(proc, journal), daemon=True).start()
            return True

    def _attendre(self, proc, journal):
        code = proc.wait()
        journal.close()
        with self.verrou:
            self.courante.update(code=code, fin=time.time())
            nom = self.courante["nom"]
        # Mises a jour lancees depuis la console : resultat annonce aux webhooks
        if nom.startswith(("Mise à jour", "Retour à la version")):
            try:
                with open(self.fichier, encoding="utf-8", errors="replace") as f:
                    fin = f.read()[-600:].strip()
            except OSError:
                fin = ""
            if code == 0:
                webhook("maj.terminee", f"{nom} : terminée", fin[-300:], "retour")
            else:
                webhook("maj.echec", f"{nom} : échec (code {code})", fin, "alerte")

    def etat(self, depuis=0):
        with self.verrou:
            c = dict(self.courante) if self.courante else None
        if not c:
            return {"tache": None}
        try:
            with open(self.fichier, encoding="utf-8", errors="replace") as f:
                texte = f.read()
        except OSError:
            texte = ""
        return {"tache": c, "texte": texte[depuis:], "taille": len(texte)}


TACHES = Taches()


def commande(nom, *args):
    return [f"{BIN}/{nom}", *args]


def webhook(evenement, titre, texte="", gravite="info", donnees=None):
    """Previent les webhooks abonnes, sans jamais attendre (ia-webhooks se detache)."""
    outil = f"{BIN}/ia-webhooks"
    if not os.access(outil, os.X_OK):
        return
    cmd = [outil, "emettre", evenement, titre, texte, "--gravite", gravite]
    if donnees:
        cmd += ["--donnees", json.dumps(donnees, ensure_ascii=False)]
    try:
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        pass


ACTIONS = {
    "verifier_maj": ("Recherche des mises à jour", commande("ia-maj-systeme", "--verifier")),
    "maj_tout": ("Mise à jour complète", commande("ia-maj-systeme", "--tout")),
    "maj_systeme": ("Mise à jour des paquets Ubuntu", commande("ia-maj-systeme", "--systeme")),
    "maj_pilote": ("Mise à jour du pilote NVIDIA", commande("ia-maj-systeme", "--pilote")),
    "maj_vllm": ("Mise à jour de vLLM", commande("ia-maj-systeme", "--vllm")),
    "maj_webui": ("Mise à jour d'Open WebUI", commande("ia-maj-systeme", "--webui")),
    "maj_sdk": ("Mise à jour du SDK Anthropic", commande("ia-maj-systeme", "--sdk")),
    "vllm_retour": ("Retour à la version précédente de vLLM", commande("ia-maj-vllm", "--retour")),
    "optimiser": ("Application des optimisations", commande("ia-optimiser")),
    "audit": ("Vérification des services actifs", commande("ia-audit")),
    "redemarrer_vllm": ("Redémarrage de vLLM", ["systemctl", "restart", "vllm"]),
    "bench": ("Mesure des performances", commande("ia", "bench")),
    "recette": ("Recette de la machine", commande("ia-recette")),
    "instantane_creer": ("Création d'un point de retour", commande("ia-instantane", "creer", "point de retour manuel")),
    "instantane_retour": ("Retour à l'état d'avant la mise à jour", commande("ia-instantane", "retour")),
    "instantane_supprimer": ("Validation de la mise à jour", commande("ia-instantane", "supprimer")),
    "alertes_tester": ("Envoi d'une alerte d'essai", commande("ia-alertes", "tester")),
    "maj_stats": ("Mise à jour des statistiques (Grafana)", commande("ia-maj-systeme", "--stats")),
    "maj_sglang": ("Mise à jour de SGLang", commande("ia-maj-systeme", "--sglang")),
    "maj_outils": ("Mise à jour des outils d'IA-Station", commande("ia-maj-systeme", "--outils")),
    "outils_retour": ("Retour à la version précédente des outils d'IA-Station", commande("ia-maj-systeme", "--outils-retour")),
    "materiel_verifier": ("Recherche des mises à jour du matériel", commande("ia-materiel", "verifier")),
    "materiel_maj": ("Mise à jour de tout le matériel", commande("ia-materiel", "maj", "tout")),
    "reparer_noyau": ("Installation du module NVIDIA du nouveau noyau", commande("ia-materiel", "reparer-noyau")),
    "materiel_installer": ("Installation des pilotes du matériel", commande("ia-materiel", "installer")),
    "claude_installer": ("Installation de Claude Code (prise en main à distance)", commande("ia-claude-distance", "installer")),
    "claude_activer": ("Prise en main à distance : activation", commande("ia-claude-distance", "activer")),
    "claude_desactiver": ("Prise en main à distance : arrêt", commande("ia-claude-distance", "desactiver")),
    "claude_acces_limite": ("Droits de Claude : limités", commande("ia-claude-distance", "acces", "limite")),
    "claude_acces_complet": ("Droits de Claude : administrateur", commande("ia-claude-distance", "acces", "complet")),
    "comparer_moteurs": ("Comparaison de vLLM et SGLang", commande("ia-comparer")),
    "onduleur_detecter": ("Recherche d'un onduleur", commande("ia-onduleur", "detecter")),
    "stats_mdp": ("Nouveau mot de passe de Grafana", commande("ia-stats", "mot-de-passe")),
    "rapport_apercu": ("Rapport de la semaine (aperçu)", commande("ia-rapport", "apercu")),
    "rapport_envoyer": ("Envoi du rapport de la semaine", commande("ia-rapport", "envoyer")),
    "rapport_rag_apercu": ("Rapport des documents (aperçu)", commande("ia-indexation", "rapport", "apercu")),
    "rapport_rag_envoyer": ("Envoi du rapport des documents", commande("ia-indexation", "rapport", "envoyer")),
    "disques_test": ("Autotest court des disques (SMART)", commande("ia-disques", "test", "court")),
}


# ================================================================ lecture de l'etat

def executer(cmd, timeout=10):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def nombre(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def etat_gpus():
    champs = ["index", "name", "memory.used", "memory.total", "utilization.gpu", "temperature.gpu",
              "power.draw", "power.limit", "power.min_limit", "power.max_limit", "power.default_limit",
              "driver_version", "pcie.link.gen.max", "pcie.link.width.current", "pcie.link.width.max"]
    sortie = executer(["nvidia-smi", f"--query-gpu={','.join(champs)}", "--format=csv,noheader,nounits"])
    gpus = []
    for ligne in sortie.strip().splitlines():
        v = [x.strip() for x in ligne.split(",")]
        if len(v) != len(champs):
            continue
        d = dict(zip(champs, v))
        gpus.append({
            "index": d["index"], "nom": d["name"], "pilote": d["driver_version"],
            "memoire": nombre(d["memory.used"]), "memoire_totale": nombre(d["memory.total"]),
            "utilisation": nombre(d["utilization.gpu"]), "temperature": nombre(d["temperature.gpu"]),
            "puissance": nombre(d["power.draw"]), "limite": nombre(d["power.limit"]),
            "limite_min": nombre(d["power.min_limit"]), "limite_max": nombre(d["power.max_limit"]),
            "limite_usine": nombre(d["power.default_limit"]),
            "pcie_gen": d["pcie.link.gen.max"], "pcie_largeur": nombre(d["pcie.link.width.current"]),
            "pcie_largeur_max": nombre(d["pcie.link.width.max"]),
        })
    return gpus


# ---------------------------------------------------------------- occupation detaillee des cartes
# Memoire de chaque processus (nvidia-smi), rattache a son conteneur ; pour vLLM, decoupage en poids et cache KV
# d'apres son journal de demarrage (« Model loading took », « Available KV cache memory », « GPU KV cache size »).
NOMS_CONTENEURS = {"vllm": "Moteur de texte", "vllm2": "Second modèle", "ia-embeddings": "Embeddings",
                   "ia-reranker": "Reranker", "ia-images": "ComfyUI (images)", "ia-voix": "Voix"}
_DEMARRAGE_MOTEUR = {}


def conteneur_du_pid(pid, noms):
    try:
        with open(f"/proc/{pid}/cgroup") as f:
            cgroup = f.read()
    except OSError:
        return None
    m = re.search(r"docker[-/]([0-9a-f]{64})", cgroup)
    return noms.get(m.group(1)) if m else None


def demarrage_moteur(service):
    """Chiffres memoire du dernier demarrage du moteur (lus une fois par demarrage)."""
    invocation = executer(["systemctl", "show", "-p", "InvocationID", "--value", service]).strip()
    if not invocation:
        return {}
    if _DEMARRAGE_MOTEUR.get(service, {}).get("invocation") == invocation and _DEMARRAGE_MOTEUR[service].get("kv_mio"):
        return _DEMARRAGE_MOTEUR[service]
    texte = executer(["journalctl", f"_SYSTEMD_INVOCATION_ID={invocation}", "-o", "cat", "--no-pager"], timeout=10)
    d = {"invocation": invocation}
    poids = [float(x) for x in re.findall(r"Model loading took ([0-9.]+) GiB", texte)]
    kv = [float(x) for x in re.findall(r"Available KV cache memory: ([0-9.]+) GiB", texte)]
    if poids:
        d["poids_mio"] = max(poids) * 1024
    if kv:
        d["kv_mio"] = kv[-1] * 1024
    m = re.findall(r"GPU KV cache size: ([0-9,]+) tokens", texte)
    if m:
        d["kv_tokens"] = sum(int(x.replace(",", "")) for x in m[-max(1, len(kv)):])
    m = re.findall(r"Maximum concurrency for ([0-9,]+) tokens per request: ([0-9.]+)x", texte)
    if m:
        d["contexte"], d["concurrence"] = int(m[-1][0].replace(",", "")), sum(float(x[1]) for x in m[-max(1, len(kv)):])
    _DEMARRAGE_MOTEUR[service] = d
    return d


def occupation_gpus(gpus, cache_kv):
    """Ajoute a chaque carte la liste des blocs de memoire qui l'occupent (Mio)."""
    uuids = {}
    for ligne in executer(["nvidia-smi", "--query-gpu=index,uuid", "--format=csv,noheader"]).splitlines():
        if "," in ligne:
            i, u = [x.strip() for x in ligne.split(",", 1)]
            uuids[u] = i
    noms = {}
    for ligne in executer(["docker", "ps", "--no-trunc", "--format", "{{.ID}} {{.Names}}"]).splitlines():
        if " " in ligne:
            cid, nom = ligne.split(" ", 1)
            noms[cid] = nom.strip()
    par_carte = {}
    for ligne in executer(["nvidia-smi", "--query-compute-apps=gpu_uuid,pid,used_memory",
                           "--format=csv,noheader,nounits"]).splitlines():
        v = [x.strip() for x in ligne.split(",")]
        if len(v) != 3 or nombre(v[2]) is None:
            continue
        par_carte.setdefault(uuids.get(v[0]), []).append((conteneur_du_pid(v[1], noms) or "autre", nombre(v[2])))
    for g in gpus:
        blocs = []
        for conteneur, mio in sorted(par_carte.get(g["index"], []), key=lambda x: x[0] not in ("vllm", "vllm2")):
            if conteneur in ("vllm", "vllm2"):
                d = demarrage_moteur(conteneur)
                poids, kv = min(d.get("poids_mio", 0), mio), d.get("kv_mio", 0)
                kv = min(kv, mio - poids)
                if poids:
                    blocs.append({"type": "poids", "nom": "Poids du modèle", "mio": round(poids)})
                if kv:
                    rempli = cache_kv if conteneur == "vllm" else None
                    blocs.append({"type": "kv", "nom": "Cache KV (contexte)", "mio": round(kv), "rempli": rempli,
                                  "tokens": d.get("kv_tokens"), "concurrence": d.get("concurrence"), "contexte": d.get("contexte")})
                reste = mio - poids - kv
                if reste > 0:
                    blocs.append({"type": "activ", "nom": "Activations, graphes CUDA" + (", brouillon" if poids else ""),
                                  "mio": round(reste)})
            else:
                type_ = "images" if conteneur == "ia-images" else ("docs" if conteneur in ("ia-embeddings", "ia-reranker") else "autre")
                blocs.append({"type": type_, "nom": NOMS_CONTENEURS.get(conteneur, conteneur), "mio": round(mio)})
        # Ce que nvidia-smi compte en plus des processus (contexte du pilote...)
        ecart = (g.get("memoire") or 0) - sum(b["mio"] for b in blocs)
        if ecart > 64:
            blocs.append({"type": "systeme", "nom": "Pilote et contextes CUDA", "mio": round(ecart)})
        g["occupation"] = blocs
    return gpus


def http_local(chemin, timeout=3):
    try:
        with urllib.request.urlopen(VLLM + chemin, timeout=timeout) as r:
            return r.read().decode()
    except (urllib.error.URLError, OSError):
        return None


def etat_vllm():
    actif = executer(["systemctl", "is-active", "vllm"]).strip() or "inconnu"
    pret = http_local("/health") is not None
    moteur = lire_conf(F_VLLM).get("VLLM_MOTEUR") or "vllm"
    e = {"service": actif, "pret": pret, "moteur": moteur}
    if not pret:
        if actif in ("active", "activating"):
            e["demarrage"] = phase_demarrage(executer(
                ["journalctl", "-u", "vllm", "-b", "-n", "600", "-o", "cat", "--no-pager"], timeout=10))
        return e
    try:
        e["version"] = json.loads(http_local("/get_server_info" if moteur == "sglang" else "/version") or "{}").get("version")
        m = json.loads(http_local("/v1/models") or "{}")["data"][0]
        e["modele"] = m.get("root") or m.get("id")
        if e["modele"] == "local":   # SGLang ne renvoie que le nom servi
            e["modele"] = lire_conf(F_VLLM).get("VLLM_MODELE") or "local"
        e["contexte"] = m.get("max_model_len")
    except (ValueError, KeyError, IndexError):
        pass
    valeurs, comptes = {}, {}
    for ligne in (http_local("/metrics") or "").splitlines():
        if ligne.startswith("#") or " " not in ligne:
            continue
        nom, val = ligne.rsplit(" ", 1)
        nom = nom.split("{")[0]
        if nombre(val) is not None:
            valeurs[nom] = valeurs.get(nom, 0) + nombre(val)
            comptes[nom] = comptes.get(nom, 0) + 1
    def premiere(*noms):
        return next((valeurs[n] for n in noms if n in valeurs), None)
    e["en_cours"] = premiere("vllm:num_requests_running", "sglang:num_running_reqs")
    e["en_attente"] = premiere("vllm:num_requests_waiting", "sglang:num_queue_reqs")
    # Taux d'occupation : moyenne des copies du modele (une par carte en « une copie par carte »)
    kv = next((n for n in ("vllm:kv_cache_usage_perc", "vllm:gpu_cache_usage_perc", "sglang:token_usage") if n in valeurs), None)
    e["cache_kv"] = valeurs[kv] / comptes[kv] if kv else None
    return e


# Phases du demarrage du moteur, reconnues dans son journal (vLLM puis SGLang) : (motif, phase, libelle)
PHASES_MOTEUR = [
    (r"Started vllm|Starting vLLM|vLLM API server version|server_args=|Initializing a V1 LLM engine", 1, "Démarrage du moteur"),
    (r"Starting to load model|Loading model from|Loading safetensors checkpoint shards|Load weight begin|Loading weights", 2, "Chargement du modèle en mémoire graphique"),
    (r"Loading weights took|Model loading took|Load weight end", 3, "Modèle chargé"),
    (r"torch\.compile|Dynamo bytecode transform|Compiling a graph|Compiling model", 4, "Compilation pour les cartes (la première fois : plusieurs minutes)"),
    (r"Available KV cache memory|GPU KV cache size|KV Cache is allocated|Memory pool end", 5, "Réservation du cache KV"),
    (r"[Aa]utotun|warm ?up|Warming up", 6, "Réglage fin des calculs (autotune)"),
    (r"Capturing CUDA graph|Capture cuda graph|CUDA graph", 7, "Préparation des graphes CUDA"),
    (r"Application startup complete|The server is fired up|Uvicorn running", 8, "Prêt dans un instant"),
]
ERREURS_MOTEUR = r"CUDA out of memory|OutOfMemoryError|RuntimeError|ValueError: |Engine core initialization failed|Traceback \(most recent"


def phase_demarrage(journal):
    """Ou en est le demarrage du moteur : phase (1 a 8), libelle, pourcentage, derniere ligne, erreur."""
    lignes = [l for l in journal.replace("\r", "\n").splitlines() if l.strip()]
    debut = max((i for i, l in enumerate(lignes) if re.search(r"^Started |Starting vLLM|Started vllm", l)), default=0)
    lignes = lignes[debut:]
    phase, libelle, pct, erreur = 0, "En attente du moteur", None, ""
    for l in lignes:
        for motif_, n, texte in PHASES_MOTEUR:
            if n >= phase and re.search(motif_, l):
                phase, libelle = n, texte
        if re.search(ERREURS_MOTEUR, l):
            erreur = l.strip()[-300:]
    # Pourcentage de la derniere barre de progression (chargement des poids, graphes CUDA)
    for l in reversed(lignes[-40:]):
        m = re.search(r"(\d{1,3})%\|", l) or re.search(r"\b(\d{1,3})%", l)
        if m and phase in (2, 7):
            pct = min(100, int(m.group(1)))
            break
    derniere = re.sub(r"\x1b\[[0-9;]*m", "", lignes[-1]).strip()[-200:] if lignes else ""
    return {"phase": phase, "phases": 8, "libelle": libelle, "pourcentage": pct, "ligne": derniere,
            "erreur": erreur if phase < 8 else ""}


F_INSTALLATION = f"{ETAT}/installation.json"
JOURNAL_INSTALLATION = os.environ.get("IA_JOURNAL_INSTALLATION", "/var/log/ia-station.log")


def etat_installation():
    """Avancement de l'installation (ecrit par install.sh) ; rien une fois terminee depuis une heure."""
    try:
        with open(F_INSTALLATION, encoding="utf-8") as f:
            e = json.load(f)
    except (OSError, ValueError):
        return None
    if e.get("statut") == "termine" and time.time() - e.get("maj", 0) > 3600:
        return None
    try:
        with open(JOURNAL_INSTALLATION, "rb") as f:
            f.seek(max(0, os.path.getsize(JOURNAL_INSTALLATION) - 6000))
            texte = f.read().decode("utf-8", "replace")
        e["journal"] = [re.sub(r"\x1b\[[0-9;]*m", "", l)[-200:] for l in texte.replace("\r", "\n").splitlines() if l.strip()][-12:]
    except OSError:
        e["journal"] = []
    return e


def etat_systeme():
    meminfo = {}
    try:
        with open("/proc/meminfo") as f:
            for l in f:
                k, v = l.split(":")
                meminfo[k] = int(v.split()[0])
        with open("/proc/uptime") as f:
            uptime = float(f.read().split()[0])
        with open("/proc/cmdline") as f:
            cmdline = f.read()
    except OSError:
        uptime, cmdline = 0, ""
    chemin_disque = "/opt/ia" if os.path.isdir("/opt/ia") else "/"
    disque = shutil.disk_usage(chemin_disque)
    raisons = []
    if os.path.exists(FLAG_REDEMARRAGE):
        try:
            with open(FLAG_REDEMARRAGE + ".pkgs") as f:
                raisons = sorted({l.strip() for l in f if l.strip()})
        except OSError:
            pass
    return {
        "hote": os.uname().nodename, "noyau": os.uname().release, "uptime": uptime,
        "ram_totale": meminfo.get("MemTotal", 0) * 1024, "ram_dispo": meminfo.get("MemAvailable", 0) * 1024,
        "swap": meminfo.get("SwapTotal", 0) * 1024,
        "disque_libre": disque.free, "disque_total": disque.total,
        "noyau_optimise": "pcie_aspm=off" in cmdline,
        "mitigations": "desactivees" if "mitigations=off" in cmdline else "actives",
        "tuned": (executer(["tuned-adm", "active"]).split(":", 1)[-1].strip() or "inactif"),
        "redemarrage": os.path.exists(FLAG_REDEMARRAGE), "raisons": raisons, "noyau_gpu": noyau_gpu(),
    }


NOYAU_GPU = {"date": 0, "etat": None}


def noyau_gpu(frais=False):
    """Le noyau du prochain demarrage a-t-il son module NVIDIA ? (affichage : relu chaque minute, plus souvent en cas de probleme)"""
    if frais or time.time() - NOYAU_GPU["date"] > (5 if (NOYAU_GPU["etat"] or {}).get("ok") is False else 60):
        NOYAU_GPU.update(date=time.time(), etat=json_outil("ia-materiel", "noyau-gpu", "--json", timeout=30))
    return NOYAU_GPU["etat"]


def etat_maj():
    e = {}
    try:
        with open(f"{ETAT}/maj-vllm.etat", encoding="utf-8") as f:
            e["vllm"] = f.read().strip()
    except OSError:
        pass
    try:
        with open(f"{ETAT}/maj-disponibles.json", encoding="utf-8") as f:
            e["disponibles"] = json.load(f)
    except (OSError, ValueError):
        pass
    return e


def etat_recette():
    try:
        with open(f"{ETAT}/recette/derniere.json", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def etat_instantane():
    try:
        return json.loads(executer(commande("ia-instantane", "etat", "--json"), timeout=15) or "null")
    except ValueError:
        return None


def etat_alertes():
    """Problemes en cours et dernieres alertes (lus dans l'etat tenu par ia-alertes)."""
    try:
        with open(f"{ETAT}/alertes/etat.json", encoding="utf-8") as f:
            e = json.load(f)
    except (OSError, ValueError):
        e = {}
    problemes = [{"titre": x.get("titre"), "texte": x.get("texte"), "gravite": x.get("gravite"),
                  "depuis": time.strftime("%Y-%m-%d %H:%M", time.localtime(x.get("depuis", 0))),
                  "signale": bool(x.get("envoye"))} for x in e.get("problemes", {}).values()]
    return {"problemes": problemes, "historique": e.get("historique", [])[:10],
            "verifie_il_y_a": int(time.time() - e["verifie"]) if e.get("verifie") else None}


SECRETS_ALERTES = ("IA_ALERTES_NTFY_JETON", "IA_ALERTES_TELEGRAM_JETON", "IA_ALERTES_SMTP_MDP")


def config_alertes():
    """Reglages des alertes, secrets masques (on indique seulement s'ils sont enregistres)."""
    c = lire_conf(F_ALERTES)
    return {k: (bool(v) if k in SECRETS_ALERTES else v) for k, v in c.items()}


def lancer_outil(*cmd, timeout=90, entree=None):
    """Lance un outil d'IA-Station ; renvoie (code, sortie, erreurs). entree : envoye sur l'entree standard."""
    try:
        r = subprocess.run(commande(*cmd), capture_output=True, text=True, timeout=timeout, input=entree)
        return r.returncode, r.stdout.strip(), r.stderr.strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, "", str(e)


class ConnexionClaude:
    """Reconnexion du compte claude.ai depuis la console : « ia-claude-distance connexion » reste en attente du
    code entre les deux requetes (adresse a ouvrir, puis code colle). Le code passe par l'entree standard."""
    ADRESSE = re.compile(r"https://(?:[a-z0-9-]+\.)*(?:claude\.ai|claude\.com|anthropic\.com)/[^\s\x1b\x07]+(?=\s)")

    def __init__(self):
        self.verrou = threading.Lock()
        self.p, self.sortie, self.session = None, "", None

    def _lire(self, p):
        while True:
            bloc = os.read(p.stdout.fileno(), 4096)
            if not bloc:
                break
            if self.p is p:
                self.sortie += bloc.decode("utf-8", "replace")
        p.wait()

    def _arreter(self):
        p, self.p = self.p, None
        if p and p.poll() is None:
            p.terminate()
            try:
                p.stdin.close()   # fin de l'entree : claude abandonne
            except OSError:
                pass

    def annuler(self):
        with self.verrou:
            self._arreter()

    def demarrer(self, session):
        """Lance la connexion ; renvoie l'adresse a ouvrir."""
        with self.verrou:
            self._arreter()
            self.sortie, self.session = "", session
            try:
                p = self.p = subprocess.Popen(commande("ia-claude-distance", "connexion"), stdin=subprocess.PIPE,
                                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
            except OSError as e:
                raise Invalide(f"Connexion impossible : {e}")
            threading.Thread(target=self._lire, args=(p,), daemon=True).start()
            fin = time.time() + 45
            while time.time() < fin:
                m = self.ADRESSE.search(self.sortie)
                if m:
                    return m.group(0)
                if p.poll() is not None:
                    break
                time.sleep(0.2)
            detail = self.sortie.strip()[-300:]
            self._arreter()
            raise Invalide("Claude n'a pas donné d'adresse de connexion. " + (detail or "Internet est-il joignable ?"))

    def terminer(self, session, code):
        """Transmet le code ; renvoie le message de fin."""
        with self.verrou:
            p = self.p
            if not p or p.poll() is not None or not hmac.compare_digest(self.session or "", session or ""):
                raise Invalide("Connexion expirée : cliquez de nouveau sur « Reconnecter le compte ».")
            avant = len(self.sortie)
            try:
                p.stdin.write(code.encode() + b"\n")
                p.stdin.flush()
                p.wait(timeout=120)
            except (OSError, subprocess.TimeoutExpired):
                self._arreter()
                raise Invalide("Claude n'a pas répondu : recommencez la reconnexion.")
            time.sleep(0.3)   # derniers mots lus par le fil de lecture
            suite, self.p = self.sortie[avant:], None
            if p.returncode or "== CONNECTE ==" not in suite:
                if "code wasn't accepted" in suite:
                    raise Invalide("Code refusé (incomplet, expiré ou déjà utilisé). Cliquez de nouveau sur « Reconnecter le compte » pour en obtenir un autre.")
                raise Invalide("Connexion refusée : " + (suite.strip()[-300:] or "raison inconnue"))
            return suite.split("== CONNECTE ==", 1)[1].strip()


CONNEXION_CLAUDE = ConnexionClaude()


def json_outil(*cmd, timeout=60):
    try:
        return json.loads(executer(commande(*cmd), timeout=timeout) or "null")
    except ValueError:
        return None


def etat_telechargements():
    """Progression des telechargements (fichiers tenus a jour par ia-modeles), lue a chaque rafraichissement."""
    res = []
    for f in sorted(glob.glob(f"{ETAT}/telechargements/*.json")):
        try:
            with open(f, encoding="utf-8") as fh:
                e = json.load(fh)
        except (OSError, ValueError):
            continue
        if e.get("etat") == "en_cours" and e.get("pid"):
            try:
                os.kill(int(e["pid"]), 0)
            except (OSError, ValueError):
                e["etat"], e["message"] = "echec", "interrompu : relancez pour reprendre"
        res.append({k: e.get(k) for k in ("depot", "etat", "total", "recu", "message", "maj")})
    return res


DOSSIER_SAUVEGARDES = f"{ETAT}/sauvegardes"
DOSSIER_LORA_ENVOIS = "/opt/ia/lora/envois"

DOSSIER_DIAGNOSTICS = f"{ETAT}/diagnostics"
NOM_DIAGNOSTIC = r"ia-diagnostic-[A-Za-z0-9._-]{1,100}\.tar\.gz"
ROUTEUR = os.environ.get("IA_ROUTEUR", "http://127.0.0.1:8100")
NOM_SAUVEGARDE = r"[A-Za-z0-9._-]{1,120}\.sauvegarde"


def prereglages_installes():
    try:
        return json.loads(executer(commande("ia-prereglages", "--json"), timeout=40) or "null")
    except ValueError:
        return None


def etat_stats():
    try:
        return json.loads(executer(commande("ia-stats", "etat", "--json"), timeout=20) or "null")
    except ValueError:
        return None


def etat_parefeu():
    try:
        return json.loads(executer(commande("ia-parefeu", "etat", "--json"), timeout=15) or "null")
    except ValueError:
        return None


def profils():
    liste = []
    for ligne in executer(commande("ia-modele", "--liste-brute")).splitlines():
        p = ligne.split("|")
        if len(p) in (8, 9):
            liste.append({"nom": p[0], "modele": p[1], "contexte": p[2], "kv": p[3], "options": p[4],
                          "brouillon": p[5], "une_carte": p[6], "description": p[7],
                          "speculatif": p[8] if len(p) == 9 else ("eagle3" if p[5] else "non")})
    return liste


def utilisateur():
    return lire_conf(F_STATION).get("IA_UTILISATEUR", "root")


def fichier_conf_utilisateur():
    try:
        maison = pwd.getpwnam(utilisateur()).pw_dir
    except KeyError:
        maison = "/root"
    return f"{maison}/.config/ia/ia.conf"


def cles_api():
    """Cles de l'API distante, sans jamais renvoyer la cle complete."""
    liste = []
    try:
        with open(f"{ETC}/api-cles.tsv", encoding="utf-8") as f:
            for ligne in f:
                p = ligne.rstrip("\n").split("\t")
                if len(p) >= 3 and p[0]:
                    expire = p[3] if len(p) > 3 and re.fullmatch(r"\d{4}-\d{2}-\d{2}", p[3]) else ""
                    quota = lambda i: int(p[i]) if len(p) > i and p[i].isdigit() and int(p[i]) > 0 else None
                    liste.append({"nom": p[0], "debut": p[1][:12] + "...", "date": p[2], "expire": expire,
                                  "expiree": bool(expire) and expire < time.strftime("%Y-%m-%d"),
                                  "limite": (p[4] if len(p) > 4 and p[4] else "illimitee"),
                                  "quota_jour": quota(5), "quota_mois": quota(6)})
    except OSError:
        pass
    if liste:
        try:
            usage = json.loads(ia_api("usage", "--json", timeout=30)[1] or "{}")
        except ValueError:
            usage = {}
        conso = consommation()
        for k in liste:
            k["usage"] = usage.get(k["nom"])
            k["tokens"] = conso.get(k["nom"])
    return liste


def routeur(chemin, timeout=10):
    """Lecture d'une route interne du routeur local (consommation, sante des services)."""
    try:
        with urllib.request.urlopen(ROUTEUR + chemin, timeout=timeout) as r:
            return json.load(r)
    except (OSError, ValueError):
        return None


def consommation():
    return routeur("/conso?jours=30") or {}


def liste_diagnostics():
    try:
        noms = sorted((f for f in os.listdir(DOSSIER_DIAGNOSTICS) if re.fullmatch(NOM_DIAGNOSTIC, f)), reverse=True)
    except OSError:
        return []
    return [{"nom": n, "octets": os.path.getsize(os.path.join(DOSSIER_DIAGNOSTICS, n)),
             "date": time.strftime("%d/%m/%Y %H:%M", time.localtime(os.path.getmtime(os.path.join(DOSSIER_DIAGNOSTICS, n))))}
            for n in noms]


def ia_api(*args, timeout=60):
    """Lance ia-api ; renvoie (code, sortie standard, erreurs)."""
    try:
        r = subprocess.run(commande("ia-api", *args), capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout.strip(), r.stderr.strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, "", str(e)


def configuration():
    cle = lire_conf(fichier_conf_utilisateur()).get("ANTHROPIC_API_KEY", "")
    return {
        "vllm": lire_conf(F_VLLM), "station": lire_conf(F_STATION), "ia": lire_conf(F_IA),
        "profils": profils(), "modeles_cloud": MODELES_CLOUD,
        "cloud": {"cle": ("..." + cle[-4:]) if cle else None},
        "api": {"cles": cles_api()},
        "mesures": historique_mesures(),
        "parefeu": etat_parefeu(), "alertes": config_alertes(), "stats": etat_stats(),
        "installes": prereglages_installes(),
        "modeles": json_outil("ia-modeles", "liste", "--json"),
        "ssh": json_outil("ia-ssh", "etat", "--json"),
        "sauvegardes": json_outil("ia-sauvegarde", "liste", "--json") or [],
        "regler": json_outil("ia-regler", "--etat", "--json"),
        "deux_modeles": json_outil("ia-deux-modeles", "etat", "--json"),
        "images": json_outil("ia-images", "etat", "--json", timeout=20),
        "services": json_outil("ia-services", "etat", "--json"),
        "sante": routeur("/sante", timeout=15),
        "conso_locale": consommation().get("local"),
        "diagnostics": liste_diagnostics(),
        "sauvegarde_auto": config_sauvegarde_auto(),
        "materiel": json_outil("ia-materiel", "etat", "--json", timeout=30),
        "disques": json_outil("ia-disques", "etat", "--json", "--cache", "600", timeout=60),
        "archive": json_outil("ia-archive", "etat", "--json", timeout=60),
        "studio": json_outil("ia-studio", "etat", "--json", timeout=30),
        "claude_distance": json_outil("ia-claude-distance", "etat", "--json", timeout=30),
        "evaluations": json_outil("ia-evaluer", "--historique", "--json") or [],
        "lora": json_outil("ia-lora", "etat", "--json", timeout=20),
        "vpn": json_outil("ia-vpn", "etat", "--json", timeout=20),
        "vpn_appareils": json_outil("ia-vpn", "liste", "--json", timeout=20) or [],
        "deux_facteurs": bool(secret_2fa()),
        "hf_compte": lire_texte(f"{ETAT}/hf-compte"),
        "webui_admin": lire_conf(F_WEBUI_ADMIN),
        "reseau": json_outil("ia-reseau", "etat", "--json", timeout=15),
        "mcp": json_outil("ia-mcp", "etat", "--json", timeout=30),
        "certificat": json_outil("ia-certificat", "etat", "--json", timeout=15),
        "webhooks": json_outil("ia-webhooks", "liste", "--json", timeout=15) or [],
        "webhooks_evenements": json_outil("ia-webhooks", "evenements", "--json", timeout=15) or [],
        "webhooks_journal": json_outil("ia-webhooks", "journal", "--json", "-n", "20", timeout=15) or [],
    }


def contexte_public():
    """(domaine, contexte TLS) du certificat reconnu installe par ia-certificat, ou None."""
    domaine = lire_conf(f"{ETC}/certificat.conf").get("IA_CERT_DOMAINE", "").lower()
    if not domaine:
        return None
    try:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(f"{ETC}/public.crt", f"{ETC}/public.key")
        return domaine, ctx
    except (OSError, ssl.SSLError):
        return None


def lire_texte(chemin, defaut=""):
    try:
        with open(chemin, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return defaut


def config_sauvegarde_auto():
    """Reglages de la sauvegarde automatique, sans jamais renvoyer un mot de passe ni un secret."""
    c = lire_conf(F_SAUV_AUTO)
    return {"reglages": {k: c.get(k, "") for k in CLES_SAUV_PUBLIQUES},
            "mdp_destination": bool(c.get("IA_SAUV_MDP")), "secret_s3": bool(c.get("IA_SAUV_S3_SECRET")),
            "etat": json_outil("ia-sauvegarde-auto", "etat", "--json", timeout=20)}


def valider_sauvegarde_auto(d):
    t = choix(d.get("type"), ("dossier", "sftp", "smb", "s3"), "Destination")
    texte = lambda k, nom, regex=r"[^\n\r\"$`\\]{0,300}": motif(str(d.get(k, "")).strip(), regex, nom)
    m = {"IA_SAUV_AUTO": choix(d.get("active"), OUI_NON, "Sauvegarde automatique"), "IA_SAUV_TYPE": t,
         "IA_SAUV_CHEMIN": texte("chemin", "Dossier, partage ou bucket"),
         "IA_SAUV_HOTE": texte("hote", "Serveur", r"[A-Za-z0-9.:_-]{0,253}"),
         "IA_SAUV_PORT": str(entier(d.get("port"), 1, 65535, "Port", vide_ok=True)),
         "IA_SAUV_UTILISATEUR": texte("utilisateur", "Utilisateur", r"[^\s\"$`\\]{0,100}"),
         "IA_SAUV_S3_FOURNISSEUR": choix(d.get("fournisseur") or "Other", ("AWS", "Other", "Wasabi", "Scaleway", "Minio", "Cloudflare", "IDrive"), "Fournisseur S3"),
         "IA_SAUV_S3_POINT": texte("point", "Adresse S3", r"(https?://[A-Za-z0-9.:/_-]{1,250})?"),
         "IA_SAUV_S3_REGION": texte("region", "Région S3", r"[A-Za-z0-9_-]{0,40}"),
         "IA_SAUV_S3_CLE": texte("cle", "Clé d'accès S3", r"[A-Za-z0-9/+=_-]{0,200}"),
         "IA_SAUV_HEURE": motif(str(d.get("heure", "03:15")), r"[0-2]\d:[0-5]\d", "Heure"),
         "IA_SAUV_JOURS": str(entier(d.get("jours", 7), 1, 60, "Jours")),
         "IA_SAUV_SEMAINES": str(entier(d.get("semaines", 4), 0, 52, "Semaines")),
         "IA_SAUV_MOIS": str(entier(d.get("mois", 6), 0, 60, "Mois")),
         "IA_SAUV_CONVERSATIONS": choix(d.get("conversations", "oui"), OUI_NON, "Conversations")}
    if m["IA_SAUV_AUTO"] == "oui" and not m["IA_SAUV_CHEMIN"]:
        raise Invalide("Indiquez le dossier (ou le partage, ou le bucket S3) de destination.")
    if t in ("sftp", "smb") and m["IA_SAUV_AUTO"] == "oui" and not m["IA_SAUV_HOTE"]:
        raise Invalide("Indiquez le serveur (nom ou adresse IP du NAS).")
    if d.get("mdp_destination"):
        m["IA_SAUV_MDP"] = texte("mdp_destination", "Mot de passe de la destination", r"[^\n\r\"$`\\]{1,200}")
    if d.get("secret"):
        m["IA_SAUV_S3_SECRET"] = texte("secret", "Secret S3", r"[A-Za-z0-9/+=_-]{1,200}")
    return m


def historique_mesures():
    """Dernieres mesures de « ia bench », avec la configuration du moment."""
    try:
        with open(f"{ETAT}/mesures.tsv", encoding="utf-8") as f:
            lignes = [l.rstrip("\n").split("\t") for l in f if l.strip()]
    except OSError:
        return []
    cles = ["date", "modele", "repartition", "speculatif", "async", "un_flux", "paralleles", "moteur"]
    return [{"moteur": "vllm", **dict(zip(cles, l))} for l in lignes[-15:] if len(l) in (7, 8)][::-1]


# ================================================================ validation

class Invalide(Exception):
    pass


def choix(v, options, nom):
    if v not in options:
        raise Invalide(f"{nom} : valeur non autorisée")
    return v


def entier(v, mini, maxi, nom, vide_ok=False):
    if vide_ok and (v is None or str(v).strip() == ""):
        return ""
    try:
        n = int(str(v).strip())
    except ValueError:
        raise Invalide(f"{nom} : nombre entier attendu")
    if not mini <= n <= maxi:
        raise Invalide(f"{nom} : entre {mini} et {maxi}")
    return str(n)


def decimal(v, mini, maxi, nom):
    try:
        x = float(str(v).strip())
    except ValueError:
        raise Invalide(f"{nom} : nombre attendu")
    if not mini <= x <= maxi:
        raise Invalide(f"{nom} : entre {mini} et {maxi}")
    return f"{x:.2f}"


def motif(v, regex, nom):
    v = str(v or "").strip()
    if not re.fullmatch(regex, v):
        raise Invalide(f"{nom} : format invalide")
    return v


OUI_NON = ("oui", "non")
PROFILS_TUNED = ("accelerator-performance", "throughput-performance", "latency-performance", "aucun")


def valider_vllm(d):
    moteur = choix(d.get("moteur", "vllm"), ("vllm", "sglang"), "Moteur")
    return {
        "VLLM_MOTEUR": moteur,
        "VLLM_MODELE": motif(d.get("modele"), r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+", "Modèle"),
        "VLLM_MAX_LEN": entier(d.get("contexte"), 1024, 1048576, "Contexte"),
        "VLLM_KV_DTYPE": choix(d.get("kv"), ("auto", "fp8"), "Cache KV"),
        # Options vLLM supplementaires : pas de guillemets, $, ;, *, etc.
        ("SGLANG_ARGS_SUP" if moteur == "sglang" else "VLLM_ARGS_SUP"):
            motif(d.get("options", ""), r"[A-Za-z0-9 ._=:/,-]{0,300}", "Options avancées"),
        "VLLM_GPU_MEM": decimal(d.get("gpu_mem"), 0.5, 0.97, "Mémoire GPU"),
        "VLLM_MAX_SEQS": entier(d.get("max_seqs"), 1, 2048, "Requêtes simultanées", vide_ok=True),
        "VLLM_MAX_BATCH_TOKENS": entier(d.get("max_batch"), 256, 262144, "Tokens par lot", vide_ok=True),
        **valider_acceleration(d),
    }


def kv_ram(v):
    v = str(v or "non").strip()
    if v in ("non", "auto"):
        return v
    return str(entier(v, 4, 4096, "Cache KV en mémoire vive (Go)"))


def valider_acceleration(d):
    spec = choix(d.get("speculatif"), ("non", "ngram", "eagle3", "dflash", "mtp"), "Décodage spéculatif")
    brouillon = str(d.get("brouillon", "")).strip()
    if spec in ("eagle3", "dflash") and not brouillon:
        raise Invalide("Modèle brouillon : obligatoire pour EAGLE-3 et DFlash")
    if brouillon:
        brouillon = motif(brouillon, r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+", "Modèle brouillon")
    return {
        "VLLM_SPECULATIF": spec,
        "VLLM_SPEC_BROUILLON": brouillon,
        "VLLM_SPEC_TOKENS": entier(d.get("spec_tokens"), 1, 15, "Tokens proposés par étape"),
        "VLLM_REPARTITION": choix(d.get("repartition"), ("tp", "dp"), "Répartition sur les cartes"),
        "VLLM_KV_RAM": kv_ram(d.get("kv_ram")),
        "VLLM_ASYNC": choix(d.get("async"), ("auto", "non"), "Ordonnancement asynchrone"),
    }


def valider_maj(d):
    return {
        "VLLM_MAJ_AUTO": choix(d.get("maj_auto"), OUI_NON, "Mise à jour automatique"),
        "VLLM_MAJ_DELAI_JOURS": entier(d.get("maj_delai"), 0, 60, "Délai"),
        "VLLM_MAJ_CONTROLE": choix(d.get("maj_controle", "oui"), OUI_NON, "Contrôle après mise à jour"),
        "VLLM_MAJ_TOLERANCE": entier(d.get("maj_tolerance") or 10, 1, 50, "Baisse de débit tolérée"),
    }


def valider_station(d):
    gpus = etat_gpus()
    limite = str(d.get("limite_w", "")).strip()
    if limite:
        mini = int(max((g["limite_min"] or 100) for g in gpus)) if gpus else 100
        maxi = int(min((g["limite_max"] or 1000) for g in gpus)) if gpus else 1000
        limite = entier(limite, mini, maxi, "Limite de puissance")
    return {
        "IA_LIMITE_W": limite,
        "IA_NOYAU_OPTI": choix(d.get("noyau_opti"), OUI_NON, "Options du noyau"),
        "IA_SWAP": choix(d.get("swap"), OUI_NON, "Swap"),
        "IA_ALLEGER": choix(d.get("alleger"), OUI_NON, "Services inutiles"),
        "IA_TUNED_PROFIL": choix(d.get("tuned"), PROFILS_TUNED, "Profil tuned"),
        "IA_MITIGATIONS": choix(d.get("mitigations"), OUI_NON, "Protections du processeur"),
    }


def options_cle(d):
    """Expiration (jours ou « jamais ») et limite de requetes d'une cle de l'API."""
    opts = []
    if d.get("expire") not in (None, ""):
        e = str(d["expire"])
        opts += ["--expire", "jamais" if e == "jamais" else str(entier(e, 1, 3650, "Expiration (jours)"))]
    if d.get("limite"):
        opts += ["--limite", choix(d.get("limite"), ("lente", "normale", "rapide", "illimitee"), "Limite")]
    for cle, option, nom in (("quota_jour", "--quota-jour", "Quota par jour"), ("quota_mois", "--quota-mois", "Quota par mois")):
        if cle in d:
            v = str(d.get(cle) or "").strip().replace(" ", "")
            opts += [option, "aucun" if v in ("", "0", "aucun") else str(entier(v, 1, 10 ** 12, f"{nom} (tokens)"))]
    return opts


def valider_api(d):
    return {
        "IA_API": choix(d.get("active"), OUI_NON, "API distante"),
        "IA_API_PORT": entier(d.get("port"), 1, 65535, "Port HTTPS"),
        "IA_API_HTTP": choix(d.get("http"), OUI_NON, "HTTP non chiffre"),
    }


def reseaux_valides(texte):
    """Liste d'adresses ou de reseaux (espaces, virgules ou retours a la ligne)."""
    morceaux = [m for m in re.split(r"[\s,;]+", str(texte or "")) if m]
    if not morceaux:
        raise Invalide("Indiquez au moins une adresse ou un réseau autorisé.")
    if len(morceaux) > 50:
        raise Invalide("50 réseaux au maximum.")
    for m in morceaux:
        try:
            ipaddress.ip_network(m, strict=False)
        except ValueError:
            raise Invalide(f"Adresse ou réseau invalide : {m} (exemples : 192.168.1.0/24, 203.0.113.7)")
    return " ".join(morceaux)


def valider_parefeu(d):
    mode = choix(d.get("mode"), ("local", "tout", "liste"), "Réseaux autorisés")
    return {
        "IA_PAREFEU": choix(d.get("active"), OUI_NON, "Pare-feu"),
        "IA_PAREFEU_RESEAUX": reseaux_valides(d.get("reseaux")) if mode == "liste" else mode,
        "IA_PAREFEU_API_PARTOUT": choix(d.get("api_partout"), OUI_NON, "API ouverte à tous"),
    }


def texte_simple(v, nom, maxi=200, vide_ok=True):
    v = str(v or "").strip()
    if not v and vide_ok:
        return ""
    if not v or len(v) > maxi or re.search(r"[\x00-\x1f\x7f\"]", v):
        raise Invalide(f"{nom} : valeur invalide.")
    return v


def valider_alertes(d):
    actuelle = lire_conf(F_ALERTES)
    sujet = motif(d.get("ntfy_sujet") or "x", r"[A-Za-z0-9_-]{1,64}", "Sujet ntfy") if d.get("ntfy_sujet") else ""
    serveur = str(d.get("ntfy_serveur") or "https://ntfy.sh").strip().rstrip("/")
    motif(serveur, r"https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?(/[A-Za-z0-9._~/-]*)?", "Serveur ntfy")
    chat = str(d.get("telegram_chat") or "").strip()
    if chat:
        motif(chat, r"-?[0-9]{1,20}|@[A-Za-z0-9_]{5,32}", "Identifiant de conversation Telegram")
    jeton_tg = str(d.get("telegram_jeton") or "").strip()
    if jeton_tg:
        motif(jeton_tg, r"[0-9]{3,15}:[A-Za-z0-9_-]{20,64}", "Jeton du robot Telegram")
    smtp = str(d.get("smtp_serveur") or "").strip()
    if smtp:
        motif(smtp, r"[A-Za-z0-9.-]{1,253}", "Serveur d'envoi")
    courriel = r"[^@\s,]+@[^@\s,]+\.[^@\s,]+"
    dest = str(d.get("smtp_a") or "").strip()
    if dest:
        motif(dest, rf"{courriel}(\s*,\s*{courriel})*", "Destinataire(s)")
    dest_rag = str(d.get("rapport_rag_a") or "").strip()
    if dest_rag:
        motif(dest_rag, rf"{courriel}(\s*,\s*{courriel})*", "Destinataire(s) du rapport des documents")
    if d.get("rapport_rag") and not (smtp and (dest or dest_rag)):
        raise Invalide("Rapport des documents : renseignez d'abord l'e-mail (serveur d'envoi et destinataire).")
    exp = str(d.get("smtp_de") or "").strip()
    if exp:
        motif(exp, courriel, "Expéditeur")
    modifs = {
        "IA_ALERTES_NTFY_SERVEUR": serveur, "IA_ALERTES_NTFY_SUJET": sujet,
        "IA_ALERTES_TELEGRAM_CHAT": chat,
        "IA_ALERTES_SMTP_SERVEUR": smtp, "IA_ALERTES_SMTP_PORT": str(entier(d.get("smtp_port") or 587, 1, 65535, "Port d'envoi")),
        "IA_ALERTES_SMTP_UTILISATEUR": texte_simple(d.get("smtp_utilisateur"), "Utilisateur"),
        "IA_ALERTES_SMTP_DE": exp, "IA_ALERTES_SMTP_A": dest,
        "IA_ALERTES_TEMP_MAX": str(entier(d.get("temp_max") or 85, 60, 100, "Température maximale")),
        "IA_ALERTES_DISQUE_MIN": str(entier(d.get("disque_min") or 10, 1, 50, "Disque libre minimal")),
        "IA_RAPPORT_HEBDO": "oui" if d.get("rapport") else "non",
        "IA_RAPPORT_RAG": "oui" if d.get("rapport_rag") else "non", "IA_RAPPORT_RAG_A": dest_rag,
        "IA_RAPPORT_PRIX_KWH": motif(str(d.get("prix_kwh") or "").strip().replace(",", "."), r"|[0-9]{1,2}(\.[0-9]{1,4})?", "Prix du kWh"),
    }
    # Secrets : vide = inchange, case « effacer » = supprime
    for cle, champ, valeur in (("IA_ALERTES_NTFY_JETON", "ntfy_jeton", texte_simple(d.get("ntfy_jeton"), "Jeton ntfy")),
                               ("IA_ALERTES_TELEGRAM_JETON", "telegram_jeton", jeton_tg),
                               ("IA_ALERTES_SMTP_MDP", "smtp_mdp", texte_simple(d.get("smtp_mdp"), "Mot de passe", 300))):
        if d.get(f"effacer_{champ}"):
            modifs[cle] = ""
        else:
            modifs[cle] = valeur or actuelle.get(cle, "")
    return modifs


def valider_routage(d):
    juge_modele = str(d.get("modele_juge", "")).strip()
    if juge_modele:
        choix(juge_modele, MODELES_CLOUD, "Modèle du juge")
    return {
        "IA_JUGE": choix(d.get("juge"), ("aucun", "local", "cloud"), "Juge"),
        "IA_SEUIL_JUGE": entier(d.get("seuil"), 1, 5, "Seuil"),
        "IA_REFLEXION_LOCALE": choix(d.get("reflexion"), OUI_NON, "Réflexion"),
        "IA_NIVEAU_REFLEXION": choix(d.get("niveau_reflexion") or "high", ("low", "high", "xhigh"), "Niveau de réflexion"),
        "IA_MODELE_CLOUD": choix(d.get("modele_cloud"), MODELES_CLOUD, "Modèle cloud"),
        "IA_EFFORT_CLOUD": choix(d.get("effort"), ("low", "medium", "high", "xhigh", "max"), "Effort"),
        "IA_MODELE_JUGE": juge_modele,
    }


# ================================================================ serveur HTTP

class Console(http.server.BaseHTTPRequestHandler):
    server_version = "IA-Station"
    sys_version = ""

    def log_message(self, fmt, *args):
        if "/api/connexion" in self.path or self.command == "POST":
            sys.stderr.write(f"{self.client_address[0]} {self.command} {self.path}\n")

    # ---- reponses
    def envoyer(self, code, corps, type_="application/json; charset=utf-8", entetes=()):
        b = corps if isinstance(corps, bytes) else corps.encode()
        self.send_response(code)
        self.send_header("Content-Type", type_)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'")
        for k, v in entetes:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(b)

    def json(self, obj, code=200, entetes=()):
        if self.command == "POST" and getattr(self, "a_journaliser", None) is not None:
            journaliser(self.client_address[0], urlparse(self.path).path, self.a_journaliser, code)
            self.a_journaliser = None
        self.envoyer(code, json.dumps(obj, ensure_ascii=False), entetes=entetes)

    def jeton(self):
        c = cookies.SimpleCookie(self.headers.get("Cookie", ""))
        return c["ia_session"].value if "ia_session" in c else None

    def corps(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 65536:
            raise Invalide("requete trop grande")
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            raise Invalide("JSON invalide")

    # ---- routes
    def do_GET(self):
        self.sans_plantage(self.traiter_get)

    def do_POST(self):
        self.sans_plantage(self.traiter_post)

    def sans_plantage(self, traiter):
        """Une erreur imprevue (donnee illisible d'un outil, en-tete invalide) renvoie une reponse claire
        au navigateur au lieu de couper la connexion (« Failed to fetch »)."""
        try:
            traiter()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:   # noqa: BLE001 - dernier recours, la trace va dans le journal du service
            traceback.print_exc()
            try:
                self.json({"erreur": "Erreur inattendue de la console (détails : journalctl -u ia-console)."}, 500)
            except OSError:
                pass

    def traiter_get(self):
        url = urlparse(self.path)
        statiques = {"/": (PAGE, "text/html; charset=utf-8"), "/app.css": (CSS, "text/css; charset=utf-8"),
                     "/app.js": (JS, "application/javascript; charset=utf-8"),
                     # Image de comptage seule, a ouvrir directement ; l'image, elle, demande la connexion
                     "/comptage": (PAGE_VUE, "text/html; charset=utf-8"), "/comptage.css": (CSS_VUE, "text/css; charset=utf-8"),
                     "/comptage.js": (JS_VUE, "application/javascript; charset=utf-8")}
        if url.path in statiques:
            return self.envoyer(200, *statiques[url.path])
        if not url.path.startswith("/api/"):
            return self.envoyer(404, "introuvable", "text/plain")
        if not session_valide(self.jeton()):
            return self.json({"erreur": "non connecte"}, 401)
        q = parse_qs(url.query)
        if url.path == "/api/etat":
            vllm = etat_vllm()
            return self.json({"gpus": occupation_gpus(etat_gpus(), vllm.get("cache_kv")), "vllm": vllm, "systeme": etat_systeme(),
                              "maj": etat_maj(), "recette": etat_recette(), "instantane": etat_instantane(),
                              "installation": etat_installation(),
                              "alertes": etat_alertes(), "telechargements": etat_telechargements(),
                              "onduleur": json_outil("ia-onduleur", "etat", "--json", timeout=15),
                              **TACHES.etat(10 ** 9)})
        if url.path == "/api/config":
            return self.json({**configuration(), "client": self.client_address[0]})
        if url.path == "/api/tache":
            return self.json(TACHES.etat(int((q.get("depuis") or ["0"])[0] or 0)))
        if url.path == "/api/combinaisons":
            return self.json(json_outil("ia-combinaisons", "--json", timeout=150) or {"combinaisons": []})
        if url.path == "/api/lora":
            return self.json(json_outil("ia-lora", "etat", "--json", timeout=20) or {})
        if url.path == "/api/sauvegarde/fichier":
            nom = (q.get("nom") or [""])[0]
            chemin = os.path.join(DOSSIER_SAUVEGARDES, nom)
            if not re.fullmatch(NOM_SAUVEGARDE, nom) or not os.path.isfile(chemin):
                return self.json({"erreur": "sauvegarde introuvable"}, 404)
            taille = os.path.getsize(chemin)
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(taille))
            self.send_header("Content-Disposition", f'attachment; filename="{nom}"')
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            with open(chemin, "rb") as f:
                shutil.copyfileobj(f, self.wfile, 1024 * 1024)
            return
        if url.path == "/api/comptage":
            e = json_outil("ia-comptage", "etat", "--json", timeout=20)
            return self.json({**e, "bascule": json_outil("ia-bascule", "etat", "--json", timeout=20)} if e else {"absent": True})
        if url.path == "/api/comptage/mesures":
            try:
                with open(f"{ETAT}/comptage/mesures.csv", "rb") as f:
                    contenu = f.read()
            except OSError:
                return self.json({"erreur": "aucune mesure"}, 404)
            return self.envoyer(200, contenu.decode("utf-8", "replace"), "text/csv; charset=utf-8",
                                [("Content-Disposition", 'attachment; filename="comptage.csv"')])
        if url.path == "/api/comptage/vue":
            # Image de comptage : le moteur ne la dessine que tant qu'elle est demandee (fichier « vue-demandee »)
            dossier, date, contenu = f"{ETAT}/comptage", 0, b""
            try:
                with open(f"{dossier}/vue-demandee", "w"):
                    os.utime(f"{dossier}/vue-demandee")
                with open(f"{dossier}/vue.jpg", "rb") as f:
                    date, contenu = os.fstat(f.fileno()).st_mtime, f.read()
            except OSError:
                pass
            if time.time() - date > 30:   # pas encore dessinee, ou camera muette
                return self.envoyer(204, b"")
            return self.envoyer(200, contenu, "image/jpeg",
                                [("X-Date", time.strftime("%Y-%m-%d_%H-%M-%S", time.localtime(date)))])
        if url.path == "/api/comptage/page":
            # Pages preparees par « ia-comptage image » et « ia-comptage releve » (images de la camera)
            try:
                with open(f"{ETAT}/comptage/page-{choix((q.get('nom') or [''])[0], ('zone', 'releve'), 'Page')}.html", "rb") as f:
                    contenu = f.read()
            except (OSError, Invalide):
                return self.json({"erreur": "page absente : lancez d'abord « sudo ia-comptage image » ou « sudo ia-comptage releve »"}, 404)
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(contenu)))
            self.send_header("Cache-Control", "no-store")
            # Page isolee (sandbox) : ses scripts n'ont acces ni a la session ni aux autres adresses de la console
            self.send_header("Content-Security-Policy", "sandbox allow-scripts; default-src 'none'; img-src data:; "
                             "script-src 'unsafe-inline'; style-src 'unsafe-inline'; frame-ancestors 'self'")
            self.end_headers()
            self.wfile.write(contenu)
            return
        if url.path == "/api/vpn/conf":
            nom = (q.get("nom") or [""])[0]
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", nom):
                return self.json({"erreur": "nom invalide"}, 400)
            code, sortie, _ = lancer_outil("ia-vpn", "conf", nom, timeout=30)
            if code:
                return self.json({"erreur": "appareil introuvable"}, 404)
            return self.envoyer(200, sortie + "\n", "text/plain; charset=utf-8",
                                entetes=[("Content-Disposition", f'attachment; filename="ia-station-{nom}.conf"')])
        if url.path == "/api/diagnostic/fichier":
            nom = (q.get("nom") or [""])[0]
            chemin = os.path.join(DOSSIER_DIAGNOSTICS, nom)
            if not re.fullmatch(NOM_DIAGNOSTIC, nom) or not os.path.isfile(chemin):
                return self.json({"erreur": "rapport introuvable"}, 404)
            with open(chemin, "rb") as f:
                return self.envoyer(200, f.read(), "application/gzip",
                                    entetes=[("Content-Disposition", f'attachment; filename="{nom}"'), ("Cache-Control", "no-store")])
        if url.path == "/api/certificat":
            try:
                with open(f"{ETC}/console.crt", "rb") as f:
                    return self.envoyer(200, f.read(), "application/x-x509-ca-cert",
                                        entetes=[("Content-Disposition", 'attachment; filename="ia-station.crt"')])
            except OSError:
                return self.json({"erreur": "certificat introuvable"}, 404)
        if url.path == "/api/journal":
            source = (q.get("source") or ["vllm"])[0]
            cmds = {
                "vllm": ["journalctl", "-u", "vllm", "-n", "300", "--no-pager", "-o", "short-iso"],
                "maj": ["journalctl", "-u", "ia-maj-vllm", "-n", "200", "--no-pager", "-o", "short-iso"],
                "console": ["journalctl", "-u", "ia-console", "-n", "200", "--no-pager", "-o", "short-iso"],
                "api": ["tail", "-n", "300", "/var/log/nginx/ia-api.log"],
                "installation": ["tail", "-n", "300", "/var/log/ia-station.log"],
                "vllm2": ["journalctl", "-u", "vllm2", "-n", "300", "--no-pager", "-o", "short-iso"],
                "routeur": ["journalctl", "-u", "ia-routeur", "-n", "200", "--no-pager", "-o", "short-iso"],
                "embeddings": ["docker", "logs", "--tail", "200", "ia-embeddings"],
                "reranker": ["docker", "logs", "--tail", "200", "ia-reranker"],
                "voix": ["docker", "logs", "--tail", "200", "ia-voix"],
                "regler": ["journalctl", "-u", "ia-regler-nuit", "-n", "200", "--no-pager", "-o", "short-iso"],
                "actions": ["tail", "-n", "300", f"{JOURNAUX}/console-actions.log"],
            }
            if source not in cmds:
                return self.json({"erreur": "source inconnue"}, 400)
            return self.json({"texte": executer(cmds[source]) or "(journal vide ou indisponible)"})
        self.json({"erreur": "introuvable"}, 404)

    def traiter_post(self):
        url = urlparse(self.path)
        # Protection CSRF : en-tete personnalise (impossible a ajouter depuis un autre site)
        # en plus du cookie SameSite=Strict.
        if self.headers.get("X-IA-Console") != "1":
            return self.json({"erreur": "requete refusee"}, 403)
        ip = self.client_address[0]
        if url.path == "/api/sauvegarde/envoyer":
            return self.recevoir_sauvegarde()
        if url.path == "/api/lora/envoyer":
            return self.recevoir_exemples()
        try:
            d = self.corps()
            self.a_journaliser = d
            if url.path == "/api/connexion":
                if connexion_bloquee(ip):
                    return self.json({"erreur": "Trop d'essais. Patientez une minute."}, 429)
                if not mdp_valide(str(d.get("mdp", ""))):
                    noter_echec(ip)
                    webhook("securite.echec_connexion", "Mot de passe refusé sur la console",
                            f"Essai depuis {ip}.", "alerte", {"ip": ip})
                    time.sleep(1)
                    return self.json({"erreur": "Mot de passe incorrect."}, 401)
                secret = secret_2fa()
                if secret:
                    if not d.get("code"):
                        return self.json({"erreur": "Code de vérification requis (application d'authentification).",
                                          "deux_facteurs": True}, 401)
                    if not code_valide(secret, d.get("code")):
                        noter_echec(ip)
                        webhook("securite.echec_connexion", "Code de double authentification refusé",
                                f"Mot de passe correct mais code refusé, depuis {ip}.", "alerte", {"ip": ip})
                        time.sleep(1)
                        return self.json({"erreur": "Code de vérification incorrect ou déjà utilisé.", "deux_facteurs": True}, 401)
                ECHECS.pop(ip, None)
                webhook("securite.connexion", "Connexion à la console", f"Depuis {ip}.", "info", {"ip": ip})
                secure = "; Secure" if isinstance(self.connection, ssl.SSLSocket) else ""
                return self.json({"ok": True}, entetes=[("Set-Cookie",
                    f"ia_session={ouvrir_session()}; HttpOnly; SameSite=Strict; Path=/; Max-Age={DUREE_SESSION}{secure}")])
            if not session_valide(self.jeton()):
                return self.json({"erreur": "non connecte"}, 401)
            if url.path == "/api/deconnexion":
                with VERROU_AUTH:
                    SESSIONS.pop(self.jeton(), None)
                return self.json({"ok": True}, entetes=[("Set-Cookie", "ia_session=; Max-Age=0; Path=/")])
            if url.path == "/api/action":
                return self.action(str(d.get("nom", "")))
            if url.path == "/api/config/vllm":
                modifs = valider_vllm(d)
                actuelle = lire_conf(F_VLLM)
                if all(actuelle.get(k, "") == v for k, v in modifs.items()):
                    return self.json({"message": "Aucun changement."})
                proposee = f"{F_VLLM}.proposee"
                ecrire_conf(F_VLLM, modifs, destination=proposee)
                return self.tache("appliquer_vllm", "Application de la configuration vLLM",
                                  commande("ia-appliquer-vllm", proposee))
            if url.path == "/api/config/maj":
                ecrire_conf(F_VLLM, valider_maj(d))
                return self.json({"message": "Réglages de mise à jour enregistrés."})
            if url.path == "/api/config/station":
                ecrire_conf(F_STATION, valider_station(d))
                return self.tache("optimiser", ACTIONS["optimiser"][0], ACTIONS["optimiser"][1])
            if url.path == "/api/config/api":
                ecrire_conf(F_STATION, valider_api(d))
                code, _, erreurs = ia_api("appliquer")
                if code:
                    return self.json({"erreur": f"Echec de la configuration : {erreurs[-300:]}"}, 500)
                return self.json({"message": "Réglages de l'API distante appliqués."})
            if url.path == "/api/api/cle-creer":
                nom = motif(d.get("nom"), r"[A-Za-z0-9_-]{1,32}", "Nom de la cle")
                code, sortie, erreurs = ia_api("cle-creer", nom, *options_cle(d))
                cles = [l for l in sortie.splitlines() if re.fullmatch(r"sk-ia-[A-Za-z0-9]{20,}", l)]
                if code or not cles:
                    return self.json({"erreur": erreurs[-300:] or "echec de la creation"}, 400)
                webhook("api.cle", f"Clé d'API créée : {nom}", "", "info", {"cle": nom, "action": "creee"})
                return self.json({"message": f"Clé « {nom} » créée.", "cle": cles[-1]})
            if url.path == "/api/api/cle-modifier":
                nom = motif(d.get("nom"), r"[A-Za-z0-9_-]{1,32}", "Nom de la cle")
                code, sortie, erreurs = ia_api("cle-modifier", nom, *options_cle(d))
                if code:
                    return self.json({"erreur": erreurs[-300:] or "echec"}, 400)
                webhook("api.cle", f"Clé d'API modifiée : {nom}", sortie.splitlines()[-1] if sortie else "", "info",
                        {"cle": nom, "action": "modifiee"})
                return self.json({"message": sortie.splitlines()[-1] if sortie else "Clé modifiée."})
            if url.path == "/api/api/cle-supprimer":
                nom = motif(d.get("nom"), r"[A-Za-z0-9_-]{1,32}", "Nom de la cle")
                code, _, erreurs = ia_api("cle-supprimer", nom)
                if code:
                    return self.json({"erreur": erreurs[-300:] or "echec"}, 400)
                webhook("api.cle", f"Clé d'API révoquée : {nom}", "", "alerte", {"cle": nom, "action": "supprimee"})
                return self.json({"message": f"Clé « {nom} » révoquée : elle ne fonctionne plus."})
            if url.path == "/api/api/certificat":
                # Regenere le certificat puis redemarre la console (detache de cette requete)
                subprocess.Popen(commande("ia-api", "certificat"), start_new_session=True,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return self.json({"message": "Nouveau certificat en cours. La console redémarre : rechargez la page dans 10 secondes."})
            if url.path == "/api/config/parefeu":
                modifs = valider_parefeu(d)
                avant = {k: v for k, v in lire_conf(F_STATION).items() if k in modifs}
                ecrire_conf(F_STATION, modifs)
                try:
                    r = subprocess.run(commande("ia-parefeu", "appliquer", "--client", self.client_address[0]),
                                       capture_output=True, text=True, timeout=60)
                    code, sortie, erreurs = r.returncode, r.stdout.strip(), r.stderr.strip()
                except (OSError, subprocess.TimeoutExpired) as e:
                    code, sortie, erreurs = 1, "", str(e)
                if code:
                    # Reglages refuses (adresse du navigateur exclue, nftables en echec) : on remet les precedents
                    ecrire_conf(F_STATION, {k: avant.get(k, "") for k in modifs})
                    return self.json({"erreur": (erreurs or sortie or "échec")[-400:]}, 400)
                return self.json({"message": "Pare-feu désactivé." if modifs["IA_PAREFEU"] == "non" else "Pare-feu appliqué."})
            if url.path in ("/api/modeles/telecharger", "/api/modeles/annuler", "/api/modeles/supprimer"):
                depot = motif(d.get("depot"), r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}/[A-Za-z0-9][A-Za-z0-9._-]{0,95}", "Dépôt")
                action = url.path.rsplit("/", 1)[1]
                code, sortie, erreurs = lancer_outil("ia-modeles", action, depot, *(["--detache"] if action == "telecharger" else []))
                if code:
                    return self.json({"erreur": erreurs or sortie or "échec"}, 400)
                return self.json({"message": sortie})
            if url.path == "/api/modeles/jeton":
                jeton = str(d.get("jeton", "")).strip()
                compte = ""
                if jeton:
                    motif(jeton, r"hf_[A-Za-z0-9]{20,100}", "Jeton Hugging Face")
                    # Verification aupres de Hugging Face avant d'enregistrer
                    req = urllib.request.Request("https://huggingface.co/api/whoami-v2",
                                                 headers={"Authorization": f"Bearer {jeton}"})
                    try:
                        with urllib.request.urlopen(req, timeout=15) as r:
                            compte = str(json.load(r).get("name", ""))[:80]
                    except urllib.error.HTTPError as e:
                        if e.code in (401, 403):
                            raise Invalide("Hugging Face refuse ce jeton (expiré, révoqué ou mal copié).")
                    except Exception:
                        compte = ""   # Hugging Face injoignable : enregistre quand meme
                fichier = f"{ETC}/vllm.env"
                lignes = []
                if os.path.exists(fichier):
                    with open(fichier, encoding="utf-8") as f:
                        lignes = [l.rstrip("\n") for l in f if not re.match(r"\s*HF_TOKEN=", l)]
                if jeton:
                    lignes.append(f"HF_TOKEN={jeton}")
                with ouvrir_secret(fichier + ".tmp") as f:
                    f.write("\n".join(lignes) + "\n")
                os.chmod(fichier + ".tmp", 0o600)
                os.replace(fichier + ".tmp", fichier)
                try:
                    if compte:
                        with open(f"{ETAT}/hf-compte", "w", encoding="utf-8") as f:
                            f.write(compte)
                    elif os.path.exists(f"{ETAT}/hf-compte"):
                        os.remove(f"{ETAT}/hf-compte")
                except OSError:
                    pass
                if not jeton:
                    return self.json({"message": "Jeton supprimé."})
                return self.json({"message": f"Jeton {'du compte « ' + compte + ' » ' if compte else ''}enregistré : "
                                  "téléchargements plus rapides et modèles à accès restreint. Pris en compte au prochain "
                                  "démarrage du moteur et des services."})
            if url.path in ("/api/sauvegarde/creer", "/api/sauvegarde/restaurer"):
                mdp = str(d.get("mdp", ""))
                if not 8 <= len(mdp) <= 200 or "\n" in mdp:
                    raise Invalide("Mot de passe de la sauvegarde : 8 caractères au moins.")
                creer = url.path.endswith("creer")
                nom = None if creer else motif(d.get("nom"), NOM_SAUVEGARDE, "Sauvegarde")   # valide avant d'ecrire le mot de passe
                os.makedirs(DOSSIER_SAUVEGARDES, mode=0o700, exist_ok=True)
                fd, fichier_mdp = tempfile.mkstemp(dir=DOSSIER_SAUVEGARDES, prefix=".mdp-")
                with os.fdopen(fd, "w", encoding="utf-8") as f:   # lu puis detruit par ia-sauvegarde
                    f.write(mdp)
                options = [] if d.get("conversations", "oui") == "oui" else ["--sans-conversations"]
                if creer:
                    titre, cmd = "Sauvegarde de la configuration", commande(
                        "ia-sauvegarde", "creer", "--mot-de-passe-fichier", fichier_mdp, *options)
                else:
                    titre, cmd = "Restauration d'une sauvegarde", commande(
                        "ia-sauvegarde", "restaurer", nom, "--mot-de-passe-fichier", fichier_mdp,
                        "--client", self.client_address[0], *options)
                lancee = TACHES.lancer(titre, cmd)
                if not lancee or TACHES.courante.get("code") == 127:
                    # Tache refusee (une autre en cours) ou impossible a lancer : le mot de passe ne reste pas sur le disque
                    try:
                        os.remove(fichier_mdp)
                    except OSError:
                        pass
                if not lancee:
                    return self.json({"erreur": "Une autre opération est en cours. Attendez sa fin."}, 409)
                return self.json({"message": f"{titre} : lancé.", "tache": "sauvegarde" if creer else "restauration"})
            if url.path == "/api/sauvegarde/supprimer":
                nom = motif(d.get("nom"), NOM_SAUVEGARDE, "Sauvegarde")
                code, sortie, erreurs = lancer_outil("ia-sauvegarde", "supprimer", nom)
                return self.json({"erreur": erreurs}, 400) if code else self.json({"message": sortie})
            if url.path == "/api/ssh/cle-ajouter":
                cle = str(d.get("cle", "")).strip()
                if not cle or len(cle) > 16000 or "\n" in cle:
                    raise Invalide("Collez une seule clé publique (une ligne commençant par ssh-ed25519, ssh-rsa...).")
                code, sortie, erreurs = lancer_outil("ia-ssh", "cle-ajouter", cle)
                return self.json({"erreur": erreurs or sortie}, 400) if code else self.json({"message": sortie})
            if url.path == "/api/ssh/cle-supprimer":
                empreinte = motif(d.get("empreinte"), r"SHA256:[A-Za-z0-9+/]{20,}", "Empreinte")
                code, sortie, erreurs = lancer_outil("ia-ssh", "cle-supprimer", empreinte)
                return self.json({"erreur": erreurs or sortie}, 400) if code else self.json({"message": sortie})
            if url.path == "/api/config/ssh":
                valeur = choix(d.get("cles_seulement"), OUI_NON, "Connexion par clé uniquement")
                avant = lire_conf(F_STATION).get("IA_SSH_CLES_SEULEMENT", "non")
                ecrire_conf(F_STATION, {"IA_SSH_CLES_SEULEMENT": valeur})
                code, sortie, erreurs = lancer_outil("ia-ssh", "appliquer")
                if code:
                    ecrire_conf(F_STATION, {"IA_SSH_CLES_SEULEMENT": avant})
                    return self.json({"erreur": erreurs or sortie}, 400)
                return self.json({"message": sortie})
            if url.path == "/api/onduleur/delai":
                ecrire_conf(F_STATION, {"IA_ONDULEUR_DELAI": str(entier(d.get("delai"), 0, 120, "Délai (minutes)"))})
                code, sortie, erreurs = lancer_outil("ia-onduleur", "appliquer")
                return self.json({"erreur": erreurs or sortie}, 400) if code else self.json({"message": sortie})
            if url.path == "/api/onduleur/desactiver":
                code, sortie, erreurs = lancer_outil("ia-onduleur", "desactiver")
                return self.json({"erreur": erreurs or sortie}, 400) if code else self.json({"message": sortie})
            if url.path == "/api/archive":
                action = d.get("action")
                if action == "preparer":
                    disque = motif(d.get("disque"), r"[a-z][a-z0-9]{1,15}", "Disque")
                    code = motif(d.get("code"), r"[A-Za-z0-9]{1,6}", "Code de confirmation")
                    return self.tache("archive", "Préparation du disque d'archives",
                                      commande("ia-archive", "preparer", disque, "--confirmer", code))
                if action in ("ranger", "ramener", "supprimer"):
                    depot = motif(d.get("depot"), r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}/[A-Za-z0-9][A-Za-z0-9._-]{0,95}", "Dépôt")
                    titres = {"ranger": "Rangement sur le disque d'archives", "ramener": "Retour du modèle sur la machine",
                              "supprimer": "Suppression de la copie d'archives"}
                    return self.tache("archive", titres[action], commande("ia-archive", action, depot))
                if action == "ejecter":
                    return self.tache("archive", "Éjection du disque d'archives", commande("ia-archive", "ejecter"))
                return self.json({"erreur": "Action inconnue."}, 400)
            if url.path == "/api/studio":
                action = d.get("action")
                modele = motif(d.get("modele") or "qwen-image-2512", r"[a-z0-9-]{1,40}", "Modèle")
                if action == "preparer":
                    return self.tache("studio", "Préparation du studio images", commande("ia-studio", "preparer", "--modele", modele))
                if action == "demarrer":
                    mode = motif(d.get("mode") or "qualite", r"qualite|vitesse", "Mode")
                    return self.tache("studio", "Démarrage du studio images",
                                      commande("ia-studio", "demarrer", "--modele", modele, "--mode", mode))
                if action == "arreter":
                    return self.tache("studio", "Fin de la séance de studio", commande("ia-studio", "arreter"))
                return self.json({"erreur": "Action inconnue."}, 400)
            if url.path == "/api/combinaison":
                ident = motif(d.get("id"), r"[a-z0-9._-]{1,80}", "Combinaison")
                return self.tache("combinaison", "Combinaison de modèles", commande("ia-combinaisons", "appliquer", ident))
            if url.path == "/api/config/prereglage":
                depot = motif(d.get("depot"), r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+", "Modèle")
                nom = choix(d.get("nom"), ("equilibre", "reactivite", "debit", "long"), "Préréglage")
                moteur = choix(d.get("moteur", "vllm"), ("vllm", "sglang"), "Moteur")
                return self.tache("appliquer_vllm", f"Préréglage pour {depot.split('/')[-1]} ({'SGLang' if moteur == 'sglang' else 'vLLM'})",
                                  commande("ia-prereglages", "appliquer", depot, nom, moteur))
            if url.path == "/api/config/stats":
                ecrire_conf(F_STATION, {"IA_STATS": choix(d.get("active"), OUI_NON, "Statistiques")})
                return self.tache("stats_appliquer", "Statistiques : " + ("activation" if d.get("active") == "oui" else "désactivation"),
                                  commande("ia-stats", "appliquer"))
            if url.path == "/api/regler":
                action = choix(d.get("action"), ("maintenant", "planifier", "annuler"), "Action")
                critere = choix(d.get("critere", "equilibre"), ("equilibre", "un_flux", "paralleles"), "Critère")
                if action == "maintenant":
                    return self.tache("regler", "Réglage automatique", commande("ia-regler", "--critere", critere))
                args = ["--annuler"] if action == "annuler" else ["--planifier", motif(d.get("heure", "02:30"), r"[0-2]\d:[0-5]\d", "Heure"), "--critere", critere]
                code, sortie, erreurs = lancer_outil("ia-regler", *args)
                return self.json({"erreur": erreurs or sortie}, 400) if code else self.json({"message": sortie})
            if url.path == "/api/deux-modeles":
                if d.get("action") == "desactiver":
                    return self.tache("deux_modeles", "Retour à un seul modèle", commande("ia-deux-modeles", "desactiver"))
                depot = motif(d.get("depot"), r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}/[A-Za-z0-9][A-Za-z0-9._-]{0,95}", "Second modèle")
                nom = motif(d.get("nom") or depot.split("/")[-1].lower(), r"[a-z0-9][a-z0-9._-]{0,40}", "Nom du modèle")
                if nom == "local":
                    raise Invalide("Nom du modèle : « local » désigne déjà le modèle principal.")
                ctx = str(entier(d.get("contexte", 32768), 2048, 1048576, "Contexte"))
                if d.get("mode") == "veille":
                    return self.tache("deux_modeles", f"Bascule rapide : {depot.split('/')[-1]} en veille",
                                      commande("ia-deux-modeles", "activer", depot, nom, ctx, "--veille"))
                return self.tache("deux_modeles", f"Deux modèles : {depot.split('/')[-1]} sur la seconde carte",
                                  commande("ia-deux-modeles", "activer", depot, nom, ctx))
            if url.path == "/api/images":
                if d.get("action") == "desactiver":
                    return self.tache("images", "Désactivation des images", commande("ia-images", "desactiver"))
                place = choix(d.get("place", "carte"), ("carte", "partage"), "Place sur les cartes")
                modeles = d.get("modeles") or []
                if not isinstance(modeles, list) or not modeles:
                    raise Invalide("Choisissez au moins un modèle d'images.")
                modeles = [choix(m, ("z-image-turbo", "qwen-image", "qwen-image-edit"), "Modèle d'images") for m in modeles]
                interface = choix(d.get("interface", "non"), OUI_NON, "Interface ComfyUI")
                return self.tache("images", "Images (ComfyUI)", commande("ia-images", "activer", "--place", place,
                                                                         "--modeles", ",".join(modeles), "--interface", interface))
            if url.path.startswith("/api/reseau/"):
                action = url.path.rsplit("/", 1)[1]
                if action == "fixe":
                    args = [motif(d.get("adresse"), r"[0-9]{1,3}(\.[0-9]{1,3}){3}/[0-9]{1,2}", "Adresse (ex. 192.168.1.50/24)"),
                            "--passerelle", motif(d.get("passerelle"), r"[0-9]{1,3}(\.[0-9]{1,3}){3}", "Passerelle")]
                    serveurs = str(d.get("dns") or "").replace(" ", "")
                    if serveurs:
                        args += ["--dns", motif(serveurs, r"[0-9.,]{7,47}", "DNS")]
                elif action in ("dhcp", "confirmer", "retour"):
                    args = []
                else:
                    raise Invalide("Action inconnue.")
                code, sortie, erreurs = lancer_outil("ia-reseau", action, *args, timeout=60)
                return self.json({"erreur": erreurs or sortie}, 400) if code else self.json({"message": sortie})
            if url.path == "/api/webui/inscriptions":
                ecrire_conf(F_STATION, {"IA_WEBUI_INSCRIPTIONS": choix(d.get("inscriptions"), OUI_NON, "Inscriptions")})
                return self.tache("services", "Réglage d'Open WebUI", commande("ia-services", "webui"))
            if url.path == "/api/config/services":
                rag_gpu = choix(d.get("rag_gpu", "non"), OUI_NON, "Documents sur les cartes graphiques")
                ecrire_conf(F_STATION, {"IA_RAG": choix(d.get("rag"), OUI_NON, "Documents"),
                                        "IA_VOIX": choix(d.get("voix"), OUI_NON, "Voix"),
                                        "IA_DOCLING": choix(d.get("docling", "oui"), OUI_NON, "Lecture des documents"),
                                        "IA_RECHERCHE_WEB": choix(d.get("recherche", "oui"), OUI_NON, "Recherche web"),
                                        "IA_CODE": choix(d.get("code", "oui"), OUI_NON, "Exécution du code")})
                # Cartes graphiques : ia-services enregistre le choix lui-meme (moteur redemarre et verifie,
                # retour a l'etat d'avant en cas d'echec)
                docling_gpu = choix(d.get("docling_gpu", "non"), OUI_NON, "Docling sur une carte graphique")
                if rag_gpu != (lire_conf(F_STATION).get("IA_RAG_GPU") or "non"):
                    # rag-gpu tient compte de Docling (part des documents portee a 5 Go par carte)
                    ecrire_conf(F_STATION, {"IA_DOCLING_GPU": docling_gpu})
                    return self.tache("services", "Services annexes (documents sur les cartes graphiques : " + rag_gpu + ")",
                                      commande("ia-services", "rag-gpu", rag_gpu, "--appliquer"))
                if docling_gpu != (lire_conf(F_STATION).get("IA_DOCLING_GPU") or "non"):
                    return self.tache("services", "Services annexes (Docling sur une carte graphique : " + docling_gpu + ")",
                                      commande("ia-services", "docling-gpu", docling_gpu, "--appliquer"))
                return self.tache("services", "Services annexes (documents, voix)", commande("ia-services", "appliquer"))
            if url.path == "/api/sauvegarde-auto/config":
                modifs = valider_sauvegarde_auto(d)
                mdp = str(d.get("mot_de_passe", ""))
                if mdp:
                    if not 8 <= len(mdp) <= 200 or "\n" in mdp:
                        raise Invalide("Mot de passe de chiffrement : 8 caractères au moins.")
                    with ouvrir_secret(F_SAUV_SECRET + ".tmp") as f:
                        f.write(mdp + "\n")
                    os.replace(F_SAUV_SECRET + ".tmp", F_SAUV_SECRET)
                elif modifs["IA_SAUV_AUTO"] == "oui" and not os.path.exists(F_SAUV_SECRET):
                    raise Invalide("Choisissez le mot de passe qui chiffrera les sauvegardes.")
                ecrire_conf(F_SAUV_AUTO, modifs, mode=0o600)
                code, sortie, erreurs = lancer_outil("ia-sauvegarde-auto", "appliquer", timeout=60)
                return self.json({"erreur": erreurs or sortie}, 400) if code else self.json({"message": sortie or "Enregistré."})
            if url.path == "/api/sauvegarde-auto/tester":
                code, sortie, erreurs = lancer_outil("ia-sauvegarde-auto", "tester", timeout=330)
                return self.json({"erreur": erreurs or sortie}, 400) if code else self.json({"message": sortie})
            if url.path == "/api/sauvegarde-auto/lancer":
                return self.tache("sauvegarde_auto", "Sauvegarde automatique (maintenant)", commande("ia-sauvegarde-auto", "lancer"))
            if url.path == "/api/sauvegarde-auto/liste":
                code, sortie, erreurs = lancer_outil("ia-sauvegarde-auto", "liste", "--json", timeout=330)
                if code:
                    return self.json({"erreur": erreurs or sortie}, 400)
                return self.json({"liste": json.loads(sortie or "[]")})
            if url.path == "/api/sauvegarde-auto/rapatrier":
                nom = motif(d.get("nom"), NOM_SAUVEGARDE, "Sauvegarde")
                return self.tache("rapatrier", "Rapatriement d'une sauvegarde", commande("ia-sauvegarde-auto", "rapatrier", nom))
            if url.path == "/api/mot-de-passe":
                if connexion_bloquee(ip):
                    return self.json({"erreur": "Trop d'essais. Patientez une minute."}, 429)
                if not mdp_valide(str(d.get("actuel", ""))):
                    noter_echec(ip)
                    time.sleep(1)
                    return self.json({"erreur": "Mot de passe actuel incorrect."}, 400)
                nouveau = str(d.get("nouveau", ""))
                if len(nouveau) < 8 or len(nouveau) > 200 or "\n" in nouveau:
                    raise Invalide("Nouveau mot de passe : 8 caractères au moins.")
                if nouveau != str(d.get("confirmation", "")):
                    raise Invalide("Les deux saisies du nouveau mot de passe sont différentes.")
                if mdp_valide(nouveau):
                    raise Invalide("Le nouveau mot de passe est identique à l'actuel.")
                ecrire_conf(F_CONSOLE, {"IA_CONSOLE_HASH": hacher(nouveau)}, mode=0o600)
                oublier_mot_de_passe_initial()
                # Les autres sessions (autres navigateurs, ancien mot de passe) sont fermees ; celle-ci reste
                with VERROU_AUTH:
                    for j in [j for j in SESSIONS if j != self.jeton()]:
                        SESSIONS.pop(j, None)
                webhook("securite.connexion", "Mot de passe de la console changé", f"Depuis {ip}.", "info", {"ip": ip})
                return self.json({"message": "Mot de passe changé. Les autres sessions ouvertes sont fermées."})
            if url.path == "/api/2fa/preparer":
                secret = base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")
                EN_ATTENTE_2FA[self.jeton()] = secret
                uri = f"otpauth://totp/IA-Station:{os.uname().nodename}?secret={secret}&issuer=IA-Station&digits=6&period=30"
                try:
                    svg = subprocess.run(["qrencode", "-t", "SVG", "-o", "-", uri], capture_output=True, text=True, timeout=10).stdout
                except (OSError, subprocess.TimeoutExpired):
                    svg = ""
                return self.json({"secret": secret, "uri": uri, "qr": base64.b64encode(svg.encode()).decode() if svg.startswith("<?xml") else None})
            if url.path == "/api/2fa/activer":
                secret = EN_ATTENTE_2FA.get(self.jeton())
                if not secret:
                    raise Invalide("Recommencez l'activation (QR code expiré).")
                if not code_valide(secret, d.get("code")):
                    raise Invalide("Code incorrect : vérifiez l'heure du téléphone et saisissez le code affiché.")
                ecrire_conf(F_CONSOLE, {"IA_CONSOLE_TOTP": secret}, mode=0o600)
                EN_ATTENTE_2FA.pop(self.jeton(), None)
                return self.json({"message": "Double authentification activée : le code sera demandé à chaque connexion."})
            if url.path == "/api/2fa/desactiver":
                if not code_valide(secret_2fa(), d.get("code")):
                    raise Invalide("Code incorrect.")
                ecrire_conf(F_CONSOLE, {"IA_CONSOLE_TOTP": ""}, mode=0o600)
                return self.json({"message": "Double authentification désactivée."})
            if url.path.startswith("/api/lora/"):
                return self.lora(url.path[len("/api/lora/"):], d)
            if url.path == "/api/evaluer":
                return self.tache("evaluer", "Évaluation de la qualité",
                                  commande("ia-evaluer", *(["--reflexion"] if d.get("reflexion") == "oui" else [])))
            if url.path == "/api/regler/energie":
                perte = str(entier(d.get("perte", 5), 1, 20, "Perte de vitesse acceptée (%)"))
                critere = choix(d.get("critere", "equilibre"), ("equilibre", "un_flux", "paralleles"), "Critère")
                return self.tache("energie", "Réglage de la consommation des cartes",
                                  commande("ia-regler", "--energie", "--perte", perte, "--critere", critere))
            if url.path == "/api/mcp":
                action = choix(d.get("action"), ("reglages", "ajouter", "retirer", "tester"), "Action")
                if action == "tester":
                    code, sortie, erreurs = lancer_outil("ia-mcp", "tester", timeout=60)
                    return self.json({"erreur": erreurs or sortie}, 400) if code else self.json({"message": sortie})
                if action == "reglages":
                    for args in (("activer" if d.get("actif") else "desactiver",), ("distant", "oui" if d.get("distant") else "non")):
                        code, sortie, erreurs = lancer_outil("ia-mcp", *args, timeout=30)
                        if code:
                            return self.json({"erreur": erreurs or sortie}, 400)
                elif action == "retirer":
                    type_ = choix(d.get("type"), ("dossier", "agenda", "base", "externe"), "Type")
                    nom = motif(d.get("nom"), r"[a-z0-9][a-z0-9_-]{0,31}", "Nom")
                    code, sortie, erreurs = lancer_outil("ia-mcp", "retirer", type_, nom, timeout=30)
                    if code:
                        return self.json({"erreur": erreurs or sortie}, 400)
                else:
                    # Adresse d'agenda ou de base, jeton : sur l'entree standard (jamais dans la liste des processus)
                    entree = {"type": choix(d.get("type"), ("dossier", "agenda", "base", "externe"), "Type"),
                              "nom": str(d.get("nom") or "").strip().lower(), "ecriture": bool(d.get("ecriture")),
                              "jeton": str(d.get("jeton") or "").strip()}
                    entree["chemin" if entree["type"] == "dossier" else "url"] = str(d.get("valeur") or "").strip()
                    try:
                        r = subprocess.run(commande("ia-mcp", "ajouter", "--json", "-"), input=json.dumps(entree),
                                           capture_output=True, text=True, timeout=30)
                    except (OSError, subprocess.TimeoutExpired) as e:
                        return self.json({"erreur": str(e)}, 400)
                    if r.returncode:
                        return self.json({"erreur": (r.stderr or r.stdout).strip().removeprefix("Erreur : ")}, 400)
                return self.tache("mcp", "Outils MCP : application des réglages", commande("ia-mcp", "appliquer"))
            if url.path == "/api/certificat-public":
                action = choix(d.get("action"), ("tailscale", "letsencrypt", "retirer", "renouveler"), "Action")
                if action == "retirer":
                    return self.tache("certificat", "Retour au certificat auto-signé", commande("ia-certificat", "retirer"))
                if action == "renouveler":
                    return self.tache("certificat", "Renouvellement du certificat", commande("ia-certificat", "renouveler"))
                if action == "tailscale":
                    cle_auth = str(d.get("cle_auth") or "").strip()
                    args, fichier_cle = [], None
                    if cle_auth:
                        # Par un fichier root seulement (detruit par ia-certificat), jamais en argument
                        motif(cle_auth, r"tskey-[A-Za-z0-9_-]{10,200}", "Clé d'authentification Tailscale")
                        fd, fichier_cle = tempfile.mkstemp(prefix="ia-tailscale-")
                        with os.fdopen(fd, "w", encoding="utf-8") as f:
                            f.write(cle_auth)
                        args = ["--cle-auth-fichier", fichier_cle]
                    if not TACHES.lancer("Certificat Tailscale", commande("ia-certificat", "tailscale", *args)):
                        if fichier_cle:
                            os.remove(fichier_cle)
                        return self.json({"erreur": "Une autre opération est en cours. Attendez sa fin."}, 409)
                    return self.json({"message": "Certificat Tailscale : lancé.", "tache": "certificat"})
                domaine = motif(str(d.get("domaine") or "").lower(), r"([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", "Domaine")
                email = motif(d.get("email"), r"[^@\s]+@[^@\s]+\.[^@\s]+", "Adresse e-mail")
                dns = choix(d.get("dns"), ("cloudflare", "ovh"), "Fournisseur DNS")
                ini = f"{ETC}/certbot-{dns}.ini"
                if dns == "cloudflare" and d.get("cf_jeton"):
                    jeton = motif(d["cf_jeton"], r"[A-Za-z0-9_-]{20,100}", "Jeton Cloudflare")
                    contenu = "dns_cloudflare_api_token = " + jeton + "\n"
                elif dns == "ovh" and d.get("ovh_ak"):
                    valeurs = [("endpoint", choix(d.get("ovh_endpoint", "ovh-eu"), ("ovh-eu", "ovh-ca", "ovh-us"), "Région OVH")),
                               ("application_key", motif(d["ovh_ak"], r"[A-Za-z0-9]{8,64}", "Application key")),
                               ("application_secret", motif(d.get("ovh_as"), r"[A-Za-z0-9]{16,64}", "Application secret")),
                               ("consumer_key", motif(d.get("ovh_ck"), r"[A-Za-z0-9]{16,64}", "Consumer key"))]
                    contenu = "".join(f"dns_ovh_{k} = {v}\n" for k, v in valeurs)
                elif os.path.isfile(ini):
                    contenu = None   # acces deja enregistre
                else:
                    raise Invalide("Accès au DNS : renseignez le jeton (Cloudflare) ou les trois clés (OVH).")
                if contenu:
                    fd = os.open(ini + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                    with os.fdopen(fd, "w") as f:
                        f.write(contenu)
                    os.replace(ini + ".tmp", ini)
                return self.tache("certificat", f"Certificat Let's Encrypt pour {domaine}",
                                  commande("ia-certificat", "letsencrypt", domaine, "--email", email, "--dns", dns))
            if url.path == "/api/vpn/activer":
                args = ["activer"]
                adresse = str(d.get("adresse", "")).strip()
                if adresse:
                    args += ["--adresse", motif(adresse, r"[A-Za-z0-9.:-]{1,253}", "Adresse publique")]
                args += ["--port", str(entier(d.get("port", 51820), 1024, 65535, "Port UDP"))]
                code, sortie, erreurs = lancer_outil("ia-vpn", *args, timeout=120)
                return self.json({"erreur": erreurs or sortie}, 400) if code else self.json({"message": sortie})
            if url.path == "/api/vpn/desactiver":
                code, sortie, erreurs = lancer_outil("ia-vpn", "desactiver", timeout=120)
                return self.json({"erreur": erreurs or sortie}, 400) if code else self.json({"message": sortie})
            if url.path in ("/api/vpn/ajouter", "/api/vpn/qr", "/api/vpn/supprimer"):
                nom = motif(d.get("nom"), r"[A-Za-z0-9_-]{1,32}", "Nom de l'appareil")
                action = url.path.rsplit("/", 1)[1]
                if action != "qr":
                    code, sortie, erreurs = lancer_outil("ia-vpn", action, nom, timeout=60)
                    if code:
                        return self.json({"erreur": erreurs or sortie}, 400)
                    if action == "supprimer":
                        return self.json({"message": sortie})
                code, svg, erreurs = lancer_outil("ia-vpn", "qr", nom, "--svg", timeout=30)
                if code or not svg.startswith("<?xml"):
                    return self.json({"erreur": erreurs or "QR code indisponible (qrencode absent ?)"}, 400)
                return self.json({"message": f"Appareil « {nom} » prêt : scannez le QR code dans l'application WireGuard." if action == "ajouter" else "",
                                  "qr": base64.b64encode(svg.encode()).decode()})
            if url.path == "/api/materiel/maj":
                elements = [e for e in ("firmwares", "microcode", "peripheriques", "nvidia", "noyau") if d.get(e) == "oui"]
                if not elements:
                    raise Invalide("Choisissez au moins un élément à mettre à jour.")
                return self.tache("materiel_maj", "Mise à jour du matériel : " + ", ".join(elements), commande("ia-materiel", "maj", *elements))
            if url.path == "/api/diagnostic/creer":
                return self.tache("diagnostic", "Rapport de diagnostic", commande("ia-diagnostic"))
            if url.path == "/api/diagnostic/supprimer":
                nom = motif(d.get("nom"), NOM_DIAGNOSTIC, "Rapport")
                try:
                    os.remove(os.path.join(DOSSIER_DIAGNOSTICS, nom))
                except OSError:
                    return self.json({"erreur": "rapport introuvable"}, 404)
                return self.json({"message": "Rapport supprimé."})
            if url.path == "/api/comptage":
                return self.comptage(d)
            if url.path == "/api/claude/connexion":
                action = choix(d.get("action"), ("demarrer", "terminer", "annuler"), "Action")
                if action == "demarrer":
                    return self.json({"adresse": CONNEXION_CLAUDE.demarrer(self.jeton())})
                if action == "annuler":
                    CONNEXION_CLAUDE.annuler()
                    return self.json({"message": "Reconnexion annulée."})
                # « reponse » et non « code » : ce champ n'est jamais ecrit dans le journal des actions
                reponse = motif(str(d.get("reponse") or "").strip(), r"[A-Za-z0-9_.~+/=#%&-]{8,2000}", "Code de connexion")
                return self.json({"message": CONNEXION_CLAUDE.terminer(self.jeton(), reponse)})
            if url.path == "/api/config/alertes":
                ecrire_conf(F_ALERTES, valider_alertes(d), mode=0o600)
                return self.json({"message": "Réglages des alertes enregistrés. Envoyez un essai pour vérifier."})
            if url.path.startswith("/api/webhooks/"):
                return self.webhooks(url.path.rsplit("/", 1)[1], d)
            if url.path == "/api/alertes/ntfy-express":
                # Alertes sur le telephone en une minute : sujet long et secret genere si besoin, puis QR code
                c = lire_conf(F_ALERTES)
                sujet = c.get("IA_ALERTES_NTFY_SUJET") or "ia-station-" + "".join(
                    secrets.choice("abcdefghijkmnpqrstuvwxyz23456789") for _ in range(16))
                serveur = (c.get("IA_ALERTES_NTFY_SERVEUR") or "https://ntfy.sh").rstrip("/")
                ecrire_conf(F_ALERTES, {"IA_ALERTES_NTFY_SUJET": sujet, "IA_ALERTES_NTFY_SERVEUR": serveur}, mode=0o600)
                lien = f"{serveur}/{sujet}"
                try:
                    svg = subprocess.run(["qrencode", "-t", "SVG", "-o", "-", lien], capture_output=True, text=True,
                                         timeout=10).stdout
                except (OSError, subprocess.TimeoutExpired):
                    svg = ""
                return self.json({"sujet": sujet, "serveur": serveur, "lien": lien,
                                  "lien_app": "ntfy://" + lien.split("://", 1)[1],
                                  "qr": base64.b64encode(svg.encode()).decode() if svg.startswith("<?xml") else None})
            if url.path == "/api/alertes/telegram-chat":
                try:
                    r = subprocess.run(commande("ia-alertes", "telegram-chat"), capture_output=True, text=True, timeout=30)
                except (OSError, subprocess.TimeoutExpired) as e:
                    return self.json({"erreur": str(e)}, 500)
                chats = [l.split("\t", 1) for l in r.stdout.splitlines() if "\t" in l]
                if r.returncode or not chats:
                    return self.json({"erreur": r.stdout.strip() or r.stderr.strip() or "échec"}, 400)
                return self.json({"chats": [{"id": i, "nom": n} for i, n in chats]})
            if url.path == "/api/config/routage":
                ecrire_conf(F_IA, valider_routage(d))
                return self.json({"message": "Routage enregistré (pris en compte à la prochaine question)."})
            if url.path == "/api/config/cloud":
                cle = str(d.get("cle", "")).strip()
                if cle:
                    motif(cle, r"sk-ant-[A-Za-z0-9_-]{20,300}", "Clé API")
                fichier = fichier_conf_utilisateur()
                if cle:
                    ecrire_conf(fichier, {"ANTHROPIC_API_KEY": cle}, mode=0o600)
                else:
                    lignes = []
                    if os.path.exists(fichier):
                        with open(fichier) as f:
                            lignes = [l for l in f if not l.startswith("ANTHROPIC_API_KEY=")]
                    with open(fichier, "w") as f:
                        f.writelines(lignes)
                try:
                    u = pwd.getpwnam(utilisateur())
                    os.chown(fichier, u.pw_uid, u.pw_gid)
                    os.chown(os.path.dirname(fichier), u.pw_uid, u.pw_gid)
                except (KeyError, PermissionError, FileNotFoundError):
                    pass
                return self.json({"message": "Clé enregistrée." if cle else "Clé supprimée."})
        except Invalide as e:
            return self.json({"erreur": str(e)}, 400)
        self.json({"erreur": "introuvable"}, 404)

    def recevoir_exemples(self):
        """Fichier d'exemples envoye depuis le navigateur, importe aussitot par ia-lora."""
        if not session_valide(self.jeton()):
            return self.json({"erreur": "non connecte"}, 401)
        nom = self.headers.get("X-Jeu", "")
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", nom):
            return self.json({"erreur": "Nom du jeu de données : minuscules, chiffres, - et _ (32 au plus)."}, 400)
        ext = os.path.splitext(self.headers.get("X-Nom", ""))[1].lower()
        if ext not in (".jsonl", ".json", ".csv", ".txt", ".md", ".docx", ".pdf"):
            return self.json({"erreur": "Format accepté : .jsonl, .json, .csv, .txt, .md, .docx ou .pdf."}, 400)
        n = int(self.headers.get("Content-Length") or 0)
        if not 1 <= n <= 512 * 1024 ** 2:
            return self.json({"erreur": "Fichier vide ou trop gros (512 Mo au plus)."}, 400)
        self.a_journaliser = {"nom": nom, "type": ext}
        os.makedirs(DOSSIER_LORA_ENVOIS, mode=0o700, exist_ok=True)
        fd, chemin = tempfile.mkstemp(dir=DOSSIER_LORA_ENVOIS, suffix=ext)
        try:
            with os.fdopen(fd, "wb") as f:
                reste = n
                while reste > 0:
                    bloc = self.rfile.read(min(reste, 1024 * 1024))
                    if not bloc:
                        raise OSError("envoi interrompu")
                    f.write(bloc)
                    reste -= len(bloc)
            code, sortie, erreurs = lancer_outil("ia-lora", "donnees", nom, chemin, timeout=600)
        except OSError as e:
            return self.json({"erreur": f"Réception impossible : {e}"}, 500)
        finally:
            try:
                os.remove(chemin)
            except OSError:
                pass
        return self.json({"erreur": erreurs or sortie}, 400) if code else self.json({"message": sortie})

    def lora(self, action, d):
        nom = lambda quoi="Nom": motif(d.get("nom"), r"[a-z0-9][a-z0-9_-]{0,31}", quoi)
        if action == "donnees":
            chemin = str(d.get("chemin", "")).strip()
            if not chemin.startswith("/") or "\n" in chemin or len(chemin) > 400:
                raise Invalide("Chemin sur la machine : chemin complet, par exemple /srv/ia/documents/exemples.jsonl")
            code, sortie, erreurs = lancer_outil("ia-lora", "donnees", nom("Nom du jeu de données"), chemin, timeout=900)
        elif action == "base":
            code, sortie, erreurs = lancer_outil("ia-lora", "base", timeout=60)
        elif action == "entrainer":
            args = ["entrainer", nom("Nom de l'adaptateur"), "--donnees", motif(d.get("donnees"), r"[a-z0-9][a-z0-9_-]{0,31}", "Jeu de données"),
                    "--epoques", str(entier(d.get("epoques", 2), 1, 10, "Époques")),
                    "--rang", str(choix(str(d.get("rang", "16")), ("8", "16", "32", "64"), "Rang")),
                    "--contexte", str(entier(d.get("contexte", 2048), 512, 16384, "Longueur des exemples")), "--detache"]
            code, sortie, erreurs = lancer_outil("ia-lora", *args, timeout=60)
        elif action == "arreter":
            code, sortie, erreurs = lancer_outil("ia-lora", "arreter", timeout=30)
        elif action in ("activer", "desactiver"):
            n = nom()
            webhook("maintenance.prevue", "Redémarrage du moteur d'inférence",
                    f"{'Activation' if action == 'activer' else 'Retrait'} de l'adaptateur « {n} » : le modèle est indisponible quelques minutes.",
                    "alerte", {"action": f"lora_{action}"})
            return self.tache("lora", f"{'Activation' if action == 'activer' else 'Retrait'} de l'adaptateur « {n} »",
                              commande("ia-lora", action, n))
        elif action == "supprimer":
            code, sortie, erreurs = lancer_outil("ia-lora", "supprimer", nom(), timeout=60)
        elif action == "donnees-supprimer":
            code, sortie, erreurs = lancer_outil("ia-lora", "donnees-supprimer", nom(), timeout=30)
        else:
            return self.json({"erreur": "introuvable"}, 404)
        return self.json({"erreur": erreurs or sortie}, 400) if code else self.json({"message": sortie})

    def recevoir_sauvegarde(self):
        """Reception d'une sauvegarde envoyee depuis le navigateur (pour la restaurer sur cette machine)."""
        if not session_valide(self.jeton()):
            return self.json({"erreur": "non connecte"}, 401)
        n = int(self.headers.get("Content-Length") or 0)
        if not 16 <= n <= 8 * 1024 ** 3:
            return self.json({"erreur": "Fichier vide ou trop gros (8 Go au plus)."}, 400)
        os.makedirs(DOSSIER_SAUVEGARDES, mode=0o700, exist_ok=True)
        base = re.sub(r"[^A-Za-z0-9._-]+", "-", self.headers.get("X-Nom", "envoi"))[:80].strip("-.") or "envoi"
        base = re.sub(r"\.sauvegarde$", "", base)
        nom = f"{base}-recu-{time.strftime('%Y%m%d-%H%M%S')}.sauvegarde"
        chemin = os.path.join(DOSSIER_SAUVEGARDES, nom)
        debut = self.rfile.read(8)
        if debut != b"Salted__":   # en-tete de tout fichier chiffre par openssl
            return self.json({"erreur": "Ce fichier n'est pas une sauvegarde d'IA-Station."}, 400)
        reste = n - 8
        try:
            with open(chemin, "wb") as f:
                os.chmod(chemin, 0o600)
                f.write(debut)
                while reste > 0:
                    bloc = self.rfile.read(min(reste, 1024 * 1024))
                    if not bloc:
                        raise OSError("envoi interrompu")
                    f.write(bloc)
                    reste -= len(bloc)
        except OSError as e:
            try:
                os.remove(chemin)
            except OSError:
                pass
            return self.json({"erreur": f"Réception impossible : {e}"}, 500)
        return self.json({"message": f"Sauvegarde reçue : {nom}. Choisissez-la dans la liste pour la restaurer.", "nom": nom})

    def webhooks(self, action, d):
        ident = lambda: motif(d.get("id"), r"[0-9a-f]{8}", "Webhook")
        if action == "ajouter":
            evs = d.get("evenements") or ["*"]
            if not isinstance(evs, list) or len(evs) > 40:
                raise Invalide("Événements invalides.")
            evs = [motif(e, r"\*|[a-z_]+(\.[a-z_*]+)?", "Événement") for e in evs]
            fmt = d.get("format") if d.get("format") in ("json", "slack", "discord") else "json"
            code, sortie, erreurs = lancer_outil("ia-webhooks", "ajouter", "--nom", texte_simple(d.get("nom"), "Nom")[:60] or "webhook",
                                                 "--url", "-", "--format", fmt,   # adresse secrete : par l'entree standard
                                                 "--evenements", ",".join(evs), "--json", timeout=15,
                                                 entree=str(d.get("url", "")).strip().replace("\n", "") + "\n")
            if code:
                return self.json({"erreur": erreurs or sortie or "échec"}, 400)
            h = json.loads(sortie)
            return self.json({"message": f"Webhook « {h['nom']} » ajouté. Cliquez sur « Tester » pour vérifier qu'il est reçu.",
                              "secret": h["secret"]})
        if action == "tester":
            code, sortie, erreurs = lancer_outil("ia-webhooks", "tester", ident(), timeout=30)
            return self.json({"erreur": sortie or erreurs} if code else {"message": sortie}, 400 if code else 200)
        if action == "modifier":
            actif = "oui" if d.get("actif") == "oui" else "non"
            code, sortie, erreurs = lancer_outil("ia-webhooks", "modifier", ident(), "--actif", actif, timeout=15)
            return self.json({"erreur": erreurs or "échec"} if code else
                             {"message": "Webhook réactivé." if actif == "oui" else "Webhook coupé : plus aucun envoi."}, 400 if code else 200)
        if action == "secret":
            code, sortie, erreurs = lancer_outil("ia-webhooks", "nouveau-secret", ident(), "--json", timeout=15)
            if code:
                return self.json({"erreur": erreurs or "échec"}, 400)
            return self.json({"message": "Nouveau secret créé.", "secret": json.loads(sortie)["secret"]})
        if action == "supprimer":
            code, sortie, erreurs = lancer_outil("ia-webhooks", "supprimer", ident(), timeout=15)
            return self.json({"erreur": erreurs or "échec"} if code else {"message": sortie}, 400 if code else 200)
        return self.json({"erreur": "action inconnue"}, 400)

    def bascule(self, action, d):
        """Cartes graphiques donnees au comptage, a la demande ou a heures fixes (ia-bascule)."""
        hhmm = r"([01]\d|2[0-3]):[0-5]\d"
        if action == "bascule_prendre":
            return self.tache("comptage", "Bascule des cartes", commande("ia-bascule", "prendre", "--jusqua",
                                                                         motif(d.get("jusqua"), hhmm, "Heure de fin")))
        if action == "bascule_rendre":
            etapes, message = [["rendre"]], "Le modèle de discussion revient : comptez plusieurs minutes de chargement."
        else:
            jours = d.get("jours") if isinstance(d.get("jours"), list) else []
            noms = ("lun", "mar", "mer", "jeu", "ven", "sam", "dim")
            jours = [choix(j, noms, "Jour") for j in jours]
            if not jours:
                raise Invalide("Choisissez au moins un jour.")
            modele = str(d.get("modele") or "").strip() or "aucun"
            if modele != "aucun":
                motif(modele, r"[A-Za-z0-9][\w.-]*/[\w.-]+", "Modèle léger")
            regler = ["configurer", "--debut", motif(d.get("debut"), hhmm, "Heure de début"), "--fin", motif(d.get("fin"), hhmm, "Heure de fin"),
                      "--jours", "tous" if len(set(jours)) == 7 else ",".join(jours), "--modele", modele,
                      "--tuiles", choix(d.get("tuiles"), ("1", "2", "3"), "Découpage"),
                      "--intervalle", motif(d.get("intervalle"), r"\d{1,2}(\.\d)?", "Intervalle")]
            if d.get("detecteur"):
                regler += ["--detecteur", choix(d["detecteur"], ("medium", "large", "dfine"), "Détecteur")]
            actif = d.get("actif") is True
            etapes = [regler, ["activer"]] if actif else [["desactiver"], regler]
            message = "Bascule automatique activée." if actif else "Réglages enregistrés ; bascule automatique désactivée."
        for args in etapes:
            code, sortie, erreurs = lancer_outil("ia-bascule", *args, timeout=60)
            if code:
                return self.json({"erreur": (erreurs or sortie or "échec").removeprefix("Erreur : ")}, 400)
        return self.json({"message": message})

    def comptage(self, d):
        """Comptage de personnes (ia-comptage)."""
        action = choix(d.get("action"), ("construire", "camera", "image", "zone", "regler", "demarrer", "arreter",
                                         "echantillonner", "releve", "bilan", "comparer", "effacer",
                                         "bascule_prendre", "bascule_rendre", "bascule_regler"), "Action")
        if action.startswith("bascule_"):
            return self.bascule(action, d)
        if action == "construire":
            return self.tache("comptage", "Préparation du comptage", commande("ia-comptage", "construire"))
        if action == "comparer":
            return self.tache("comptage", "Comparaison des détecteurs", commande("ia-comptage", "comparer"))
        if action == "demarrer":
            return self.tache("comptage", "Démarrage du comptage", commande("ia-comptage", "demarrer"))
        args, entree = [], None
        if action == "camera":
            args = [motif(d.get("adresse"), r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}", "Adresse de la caméra"),
                    motif(d.get("utilisateur"), r"[^\s-]\S{0,63}", "Utilisateur"),
                    "--canal", str(entier(d.get("canal") or 101, 101, 99999, "Canal")),
                    "--port", str(entier(d.get("port") or 554, 1, 65535, "Port RTSP"))]
            # Mot de passe : sur l'entree standard, jamais en argument ni dans le journal des actions
            entree = motif(d.get("mdp"), r"[^\r\n]{1,128}", "Mot de passe de la caméra") + "\n"
        elif action == "zone":
            points = d.get("points") if isinstance(d.get("points"), list) else []
            if not 3 <= len(points) <= 50:
                raise Invalide("Zone : cliquez trois points au moins.")
            args = [motif(p, r"[01](\.\d{1,6})?,[01](\.\d{1,6})?", "Point") for p in points]
        elif action == "regler":
            args = ["--seuil", motif(d.get("seuil"), r"0\.\d{1,2}", "Seuil"),
                    "--tuiles", choix(d.get("tuiles"), ("1", "2", "3"), "Découpage"),
                    "--intervalle", motif(d.get("intervalle"), r"\d{1,2}(\.\d)?", "Intervalle"),
                    "--materiel", choix(d.get("materiel"), ("cpu", "0", "1"), "Calcul")]
            if d.get("detecteur"):   # absent d'une page ouverte avant la mise a jour
                args += ["--detecteur", choix(d["detecteur"], ("medium", "large", "dfine"), "Détecteur")]
        elif action == "echantillonner":
            args = [str(entier(d.get("nombre"), 1, 500, "Nombre d'images")), "--toutes", str(entier(d.get("toutes"), 1, 86400, "Intervalle"))]
        elif action == "bilan":
            comptes = d.get("comptes") if isinstance(d.get("comptes"), list) else []
            # « -- » : la liste peut commencer par « - » (premiere image non comptee)
            args = ["--", motif(",".join(map(str, comptes)), r"(-|\d{1,4})(,(-|\d{1,4})){0,499}", "Comptes")]
        code, sortie, erreurs = lancer_outil("ia-comptage", action, *args, timeout=150, entree=entree)
        if code:
            return self.json({"erreur": (erreurs or sortie or "échec").removeprefix("Erreur : ")}, 400)
        messages = {"camera": "Caméra enregistrée. Prenez une image pour dessiner la zone.", "image": "Dessinez la zone au sol.",
                    "zone": "Zone enregistrée.", "regler": "Réglages enregistrés.", "arreter": "Comptage arrêté.",
                    "echantillonner": "Mesure lancée : les images s'enregistrent pendant que le comptage tourne.",
                    "releve": "Comptez les personnes de chaque image.", "bilan": "Bilan calculé.", "effacer": "Images effacées."}
        return self.json({"message": messages[action], "sortie": sortie})

    def tache(self, nom, titre, cmd):
        if not TACHES.lancer(titre, cmd):
            return self.json({"erreur": "Une autre opération est en cours. Attendez sa fin."}, 409)
        return self.json({"message": f"{titre} : lancé.", "tache": nom})

    def action(self, nom):
        if nom in ("redemarrer_machine", "redemarrer_bios"):
            noyau = noyau_gpu(frais=True) or {}
            if noyau.get("ok") is False:
                return self.json({"erreur": f"Redémarrage bloqué. {noyau['texte']} Cliquez d'abord sur « Installer le module NVIDIA »."}, 409)
        if nom in ("redemarrer_machine", "redemarrer_bios", "redemarrer_vllm"):
            quoi = "le moteur d'inférence" if nom == "redemarrer_vllm" else "la machine"
            webhook("maintenance.prevue", f"Redémarrage de {quoi}",
                    f"Redémarrage de {quoi} lancé depuis la console : le modèle est indisponible quelques minutes.",
                    "alerte", {"action": nom})
        if nom == "redemarrer_bios":
            threading.Timer(2, lambda: subprocess.Popen(commande("ia-materiel", "bios-uefi"))).start()
            return self.json({"message": "La machine redémarre dans le BIOS. Reconnectez-vous une fois la mise à jour faite et la machine redémarrée."})
        if nom == "redemarrer_machine":
            threading.Timer(2, lambda: subprocess.Popen(["systemctl", "reboot"])).start()
            return self.json({"message": "La machine redémarre. Reconnectez-vous dans 2 à 3 minutes."})
        if nom not in ACTIONS:
            return self.json({"erreur": "action inconnue"}, 400)
        titre, cmd = ACTIONS[nom]
        return self.tache(nom, titre, cmd)


# ================================================================ interface (HTML / CSS / JS)

PAGE_VUE = """<!doctype html>
<html lang="fr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Comptage - IA-Station</title><link rel="stylesheet" href="/comptage.css"></head>
<body><img id="image" alt="Image de la caméra, têtes encadrées et nombre de personnes" hidden><p id="texte" role="status">Préparation de la première image…</p>
<nav><button id="telecharger" disabled>Télécharger l'image</button><button id="plein">Plein écran</button><a href="/">Console</a></nav>
<script src="/comptage.js"></script></body></html>"""

CSS_VUE = """body{margin:0;height:100dvh;display:flex;flex-direction:column;background:#0b0d12;color:#e8eaf0;font:16px system-ui,sans-serif}
#image{flex:1;min-height:0;width:100%;object-fit:contain}[hidden]{display:none!important}
#texte{margin:auto;padding:16px;text-align:center}#image:not([hidden])+#texte{margin:0 auto;padding:8px 16px}#texte:empty{display:none}
nav{display:flex;flex-wrap:wrap;gap:10px;justify-content:center;align-items:center;padding:10px}:fullscreen nav{display:none}
button,a{font:inherit;color:inherit;background:#232733;border:1px solid #3d4458;border-radius:8px;padding:8px 14px;text-decoration:none;cursor:pointer}
button:disabled{opacity:.5;cursor:default}"""

JS_VUE = r"""'use strict';
const $ = s => document.querySelector(s), opts = {credentials: 'same-origin', headers: {'X-IA-Console': '1'}};
let vue = null, prochainEtat = 0;
async function raison() {   // pourquoi il n'y a pas d'image (demande au plus toutes les 10 s)
  if (Date.now() < prochainEtat) return $('#texte').textContent;
  prochainEtat = Date.now() + 10000;
  const r = await fetch('/api/comptage', opts), c = r.ok ? await r.json() : {};
  if (c.absent) return 'Comptage indisponible.';
  if (!c.marche) return 'Le comptage est arrêté : démarrez-le dans la console, onglet « Comptage ».';
  if (!c.vue) return 'Réinstallez le détecteur, puis relancez le comptage (console, onglet « Comptage »).';
  return c.ok ? (vue ? 'Image figée : la suivante tarde.' : 'Préparation de la première image…') : 'Comptage indisponible : ' + c.erreur + '.';
}
async function charger() {
  if (!document.hidden) try {
    const r = await fetch('/api/comptage/vue', opts);
    if (r.status === 401) { location.href = '/#comptage'; return; }   // connexion, puis retour ici
    if (r.status === 200) {
      const contenu = await r.blob(), l = new FileReader();
      await new Promise((ok, ko) => { l.onload = ok; l.onerror = ko; l.readAsDataURL(contenu); });
      vue = {contenu, date: r.headers.get('X-Date')}; $('#image').src = l.result;
      $('#image').hidden = $('#telecharger').disabled = false; $('#texte').textContent = ''; prochainEtat = 0;
    } else $('#texte').textContent = await raison();
  } catch { $('#texte').textContent = 'La station ne répond pas.'; }
  setTimeout(charger, 3000);
}
$('#telecharger').onclick = () => {
  const a = document.createElement('a'), url = URL.createObjectURL(vue.contenu);
  a.href = url; a.download = `comptage-${vue.date}.jpg`; a.click(); setTimeout(() => URL.revokeObjectURL(url), 10000); };
$('#plein').hidden = !document.documentElement.requestFullscreen;
$('#plein').onclick = () => document.documentElement.requestFullscreen();
charger();
"""

PAGE = """<!doctype html>
<html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>IA-Station</title><link rel="stylesheet" href="/app.css"></head>
<body>
<div id="connexion" class="ecran-connexion" hidden>
  <form id="f-connexion" class="carte connexion">
    <h1>IA-Station</h1><p class="discret">Console d'administration</p>
    <label>Mot de passe<input type="password" name="mdp" autocomplete="current-password" autofocus required></label>
    <label id="champ-code" hidden>Code de vérification<input name="code" inputmode="numeric" autocomplete="one-time-code" pattern="[0-9 ]{6,7}" maxlength="7"></label>
    <button class="principal">Se connecter</button><p class="erreur" id="err-connexion"></p>
  </form>
</div>
<div id="app" hidden>
  <header>
    <div class="marque"><span class="logo">&#9670;</span> IA-Station <span class="discret" id="hote"></span></div>
    <nav id="onglets">
      <button data-onglet="tableau" class="actif">Tableau de bord</button>
      <button data-onglet="modele">Modèle &amp; inférence</button>
      <button data-onglet="optim">Optimisation</button>
      <button data-onglet="maj">Mises à jour</button>
      <button data-onglet="comptage">Comptage</button>
      <button data-onglet="routage">Routage &amp; cloud</button>
      <button data-onglet="api">API distante</button>
      <button data-onglet="securite">Sécurité &amp; alertes</button>
      <button data-onglet="journaux">Journaux</button>
    </nav>
    <button id="deconnexion" class="lien">Déconnexion</button>
  </header>
  <div id="bandeau" class="bandeau" hidden>
    <span id="bandeau-texte"></span>
    <button class="petit" id="btn-reparer-noyau" data-action="reparer_noyau" hidden>Installer le module NVIDIA</button>
    <button class="danger petit" id="btn-redemarrer" data-action="redemarrer_machine" data-confirmer="Redémarrer la machine maintenant ? L'inférence sera interrompue 2 à 3 minutes.">Redémarrer la machine</button>
  </div>
  <main>
    <section id="tableau" class="onglet">
      <div class="carte" id="carte-installation" hidden>
        <h2 id="titre-installation">Installation en cours</h2>
        <p id="texte-installation" class="discret"></p>
        <div class="jauge"><i id="jauge-installation"></i></div>
        <pre id="journal-installation" class="journal-court"></pre>
      </div>
      <div class="grille" id="cartes-gpu"></div>
      <div class="grille">
        <div class="carte"><h2 id="titre-moteur">Moteur d'inférence</h2><dl id="vllm"></dl>
          <div id="demarrage-moteur" hidden>
            <div class="jauge"><i id="jauge-moteur"></i></div>
            <small id="ligne-moteur" class="discret"></small>
          </div>
          <div class="boutons">
            <button data-action="redemarrer_vllm">Redémarrer vLLM</button>
            <button data-action="bench">Mesurer les performances</button>
          </div></div>
        <div class="carte"><h2>Système</h2><dl id="systeme"></dl></div>
        <div class="carte"><h2>Mises à jour</h2><dl id="resume-maj"></dl>
          <div class="boutons"><button data-onglet-lien="maj">Gérer les mises à jour</button></div></div>
        <div class="carte"><h2>Disques</h2><dl id="etat-disques"></dl>
          <p class="discret">Santé lue toutes les 30 minutes (SMART) ; une alerte part dès qu'un disque se dégrade.</p>
          <div class="boutons"><button data-action="disques_test" data-confirmer="Lancer l'autotest court (2 minutes environ) de chaque disque ? Le résultat apparaît ici à la lecture suivante.">Autotest court</button></div></div>
      </div>
      <div class="carte"><h2>Statistiques</h2>
        <p class="discret">Historique et graphiques Grafana : débit en tokens/s, latences, requêtes, cache, températures, consommation, mémoire des cartes, processeur, réseau. 90 jours conservés.</p>
        <dl id="etat-stats"></dl>
        <div class="boutons">
          <a class="bouton principal" id="lien-grafana" target="_blank" rel="noopener">Ouvrir les statistiques</a>
          <button type="button" id="voir-mdp-grafana">Afficher le mot de passe</button>
          <button data-action="stats_mdp" id="btn-mdp-grafana" data-confirmer="Créer un nouveau mot de passe pour Grafana ? L'ancien ne fonctionnera plus.">Nouveau mot de passe</button>
          <button type="button" id="basculer-stats"></button>
        </div>
      </div>
      <div class="carte"><h2>Recette</h2>
        <p class="discret" id="bilan-recette">Vérification complète de la machine : cartes, pilote, vLLM, réponses, performances, console, API, services.</p>
        <ul id="points-recette" class="liste"></ul>
        <div class="boutons"><button data-action="recette">Lancer la recette</button></div>
      </div>
    </section>

    <section id="modele" class="onglet" hidden>
      <div class="carte">
        <h2>Combinaisons de modèles</h2>
        <p class="discret">Ce que chaque combinaison met sur les deux cartes (texte, images, documents), avec le contexte qu'elle permet. Estimations fondées sur les démarrages réels quand il y en a ; la bascule rend le modèle de texte indisponible quelques minutes.</p>
        <div id="combinaisons" class="combinaisons"><p class="discret">Calcul en cours…</p></div>
      </div>
      <div class="carte">
        <h2>Studio images (2 cartes)</h2>
        <p class="discret">Un modèle d'images en pleine qualité servi par vLLM-Omni sur les deux cartes. Pendant la séance, le modèle de texte est arrêté : les images se créent dans Open WebUI avec le modèle « Studio images » (les autres modèles ne répondent plus) ; « Terminer la séance » remet tout comme avant.</p>
        <div id="studio"><p class="discret">Chargement…</p></div>
      </div>
      <div class="carte">
        <h2>Gestion des modèles</h2>
        <div id="disque-modeles"></div>
        <div id="telechargements"></div>
        <h3>Sur la machine</h3>
        <div id="modeles-machine"></div>
        <h3>Catalogue</h3>
        <p class="discret">Modèles vérifiés, publics, qui tiennent sur vos cartes. Le téléchargement se fait en arrière-plan ; la console reste utilisable.</p>
        <div id="catalogue" class="profils"></div>
        <form id="f-depot" class="barre">
          <input name="depot" placeholder="Autre dépôt Hugging Face (ex. Organisation/Modèle)" pattern="[A-Za-z0-9][A-Za-z0-9._\\-]*/[A-Za-z0-9][A-Za-z0-9._\\-]*" required>
          <button class="principal">Télécharger</button>
        </form>
        <form id="f-jeton" class="barre">
          <input name="jeton" type="password" autocomplete="off" placeholder="Jeton Hugging Face (hf_...)">
          <button>Enregistrer le jeton</button>
          <button type="button" id="suppr-jeton" class="petit">Supprimer</button>
        </form>
        <small id="etat-jeton"></small>
        <small>Facultatif mais conseillé : sans jeton, Hugging Face limite le débit et le nombre de téléchargements, et refuse les modèles à accès restreint (Llama, Gemma…). Jeton gratuit, en lecture seule : huggingface.co, Settings, Access Tokens, « Read ».</small>
      </div>
      <div class="carte">
        <h2>Disque d'archives (USB)</h2>
        <p class="discret">Rangez sur un disque USB les modèles dont vous ne vous servez pas : la place est libérée sur la machine, et le modèle revient en quelques minutes, sans être retéléchargé. Le disque peut être débranché après « Éjecter ».</p>
        <div id="archive"><p class="discret">Chargement…</p></div>
      </div>
      <div class="carte">
        <h2>Modèles installés : préréglages</h2>
        <div class="boutons serre">
          <span class="discret">Préréglages pour :</span>
          <button type="button" class="petit choix-moteur" data-moteur="vllm">vLLM</button>
          <button type="button" class="petit choix-moteur" data-moteur="sglang">SGLang</button>
          <button type="button" class="petit" data-action="comparer_moteurs" data-confirmer="Comparer vLLM et SGLang sur le modèle et le préréglage en service ? Chaque moteur est chargé puis mesuré (plusieurs minutes, 15 Go à télécharger la première fois pour SGLang) ; le plus rapide est gardé.">Comparer les deux moteurs</button>
        </div>
        <p class="discret">Pour chaque modèle déjà téléchargé, des réglages calculés d'après sa taille, sa quantification, son contexte maximal et la mémoire de vos cartes. Un clic applique le préréglage avec le moteur choisi (vLLM ou SGLang) ; s'il ne démarre pas, l'ancienne configuration revient toute seule.</p>
        <div id="liste-installes"></div>
      </div>
      <form id="f-vllm" class="carte">
        <h2>Modèle</h2>
        <div id="profils" class="profils"></div>
        <div class="champs">
          <label>Dépôt Hugging Face<input name="modele" required placeholder="Organisation/Modele"></label>
          <label>Contexte maximal (tokens)<input name="contexte" type="number" min="1024" step="1024" required></label>
          <label><span id="libelle-options">Options vLLM avancées</span><input name="options" placeholder="ex. --reasoning-parser qwen3"></label>
        </div>
        <h2>Performances</h2>
        <div class="champs">
          <label>Moteur d'inférence
            <select name="moteur"><option value="vllm">vLLM</option><option value="sglang">SGLang</option></select>
            <small>Même API pour vos outils. SGLang est souvent plus rapide pour une personne seule, vLLM est la référence pour beaucoup de requêtes : comparez-les sur votre machine.</small></label>
          <label>Cache KV
            <select name="kv"><option value="auto">Précision d'origine (qualité max)</option>
            <option value="fp8">FP8 : 2× plus de contexte et de requêtes simultanées</option></select></label>
          <label>Mémoire GPU réservée à vLLM<input name="gpu_mem" type="number" min="0.5" max="0.97" step="0.01" required>
            <small>0,92 recommandé. Plus haut : plus de cache, mais risque de manque de mémoire.</small></label>
          <label>Requêtes simultanées max<input name="max_seqs" type="number" min="1" placeholder="auto (256)">
            <small>Baisser améliore la latence de chaque requête, monter augmente le débit total.</small></label>
          <label>Tokens par lot<input name="max_batch" type="number" min="256" placeholder="auto">
            <small>8192 à 16384 : lecture des longs textes plus rapide.</small></label>
        </div>
        <h2>Accélération de la génération</h2>
        <div class="champs">
          <label>Répartition sur les cartes
            <select name="repartition">
              <option value="tp">Coupé sur les 2 cartes</option>
              <option value="dp">Une copie par carte</option></select>
            <small id="aide-repartition">Sans NVLink, un modèle coupé oblige les cartes à se synchroniser à chaque token. Une copie par carte évite cette synchronisation et double le débit total, mais le modèle doit tenir dans 32 Go.</small></label>
          <label>Décodage spéculatif
            <select name="speculatif">
              <option value="non">Aucun</option>
              <option value="dflash">DFlash (brouillon par blocs, le plus rapide)</option>
              <option value="eagle3">EAGLE-3 (modèle brouillon)</option>
              <option value="ngram">n-gram (textes fournis)</option>
              <option value="mtp">MTP (intégré au modèle)</option></select>
            <small>Résultat identique. EAGLE-3 : ×1,5 à ×2 pour un utilisateur seul ; n-gram : résumés et corrections ; MTP : modèles qui l'intègrent. Le gain diminue sous forte charge.</small></label>
          <label id="champ-brouillon">Modèle brouillon (EAGLE-3 ou DFlash)<input name="brouillon" placeholder="Organisation/Modèle">
            <small>Prérempli selon le profil. Il doit avoir été entraîné pour le modèle principal.</small></label>
          <label>Tokens proposés par étape<input name="spec_tokens" type="number" min="1" max="8">
            <small>3 est un bon point de départ ; plus haut aide un utilisateur seul, moins quand la charge monte.</small></label>
          <label>Cache KV étendu à la mémoire vive
            <select name="kv_ram" id="kv-ram"></select>
            <small id="aide-kv-ram">Les contextes qui ne tiennent plus dans les cartes sont gardés en mémoire vive au lieu d'être recalculés : les longues conversations et les documents relus répondent bien plus vite.</small></label>
          <label id="champ-async">Ordonnancement asynchrone
            <select name="async">
              <option value="auto">Actif (défaut)</option>
              <option value="non">Désactivé</option></select>
            <small>Le processeur prépare l'étape suivante pendant que les cartes calculent. Actif par défaut depuis vLLM 0.14.</small></label>
        </div>
        <h3>Mesures enregistrées</h3>
        <div id="mesures"></div>
        <div class="boutons"><button type="button" data-action="bench">Mesurer les performances</button></div>
        <small>Mesurez après chaque changement : la meilleure configuration dépend du modèle et de votre usage.</small>
        <p class="note">Appliquer redémarre vLLM (quelques minutes). Si le modèle ne démarre pas, l'ancienne configuration est rétablie automatiquement.</p>
        <button class="principal">Appliquer</button>
      </form>
      <div class="carte" id="carte-regler">
        <h2>Réglage automatique</h2>
        <p class="discret">Essaie plusieurs réglages sur le modèle et le moteur en service (répartition sur les cartes, décodage spéculatif, tokens proposés, cache KV), les mesure un par un et garde le plus rapide. Le moteur redémarre à chaque essai : 20 à 60 minutes, à lancer quand personne ne s'en sert.</p>
        <div class="champs">
          <label>Ce qui compte pour vous
            <select id="critere-regler">
              <option value="equilibre">Les deux : un utilisateur et plusieurs en parallèle</option>
              <option value="un_flux">Un utilisateur à la fois (réponse la plus rapide)</option>
              <option value="paralleles">Beaucoup de requêtes en parallèle (API, n8n)</option></select></label>
        </div>
        <div class="boutons">
          <button type="button" id="regler-nuit" class="principal">Cette nuit à 2 h 30</button>
          <button type="button" id="regler-maintenant">Lancer maintenant</button>
          <button type="button" id="regler-annuler" hidden>Annuler le réglage planifié</button>
        </div>
        <p id="regler-planifie" class="note" hidden></p>
        <div id="regler-rapport"></div>
        <h3>Consommation des cartes</h3>
        <p class="discret">Cherche la limite de puissance qui garde presque toute la vitesse en consommant (et chauffant) le moins. Sans redémarrage du moteur : quelques minutes.</p>
        <div class="barre"><label class="en-ligne">Perte de vitesse acceptée
          <select id="perte-energie"><option value="2">2 %</option><option value="5" selected>5 %</option><option value="10">10 %</option></select></label>
          <button type="button" id="regler-energie">Régler la consommation</button></div>
        <div id="energie-rapport"></div>
      </div>
      <div class="carte" id="carte-evaluer">
        <h2>Qualité des réponses</h2>
        <p class="discret">Une trentaine de questions types en français, corrigées automatiquement : faits, calcul, respect des consignes, extraction en JSON, appels d'outils, code (exécuté dans le bac à sable) et recherche dans un long document. Pour comparer les modèles et vérifier qu'un modèle 4 bits ou une mise à jour ne dégrade rien. 2 à 10 minutes.</p>
        <div class="barre"><label class="case en-ligne"><input type="checkbox" id="evaluer-reflexion"> Avec le mode réflexion</label>
          <button type="button" id="evaluer" class="principal">Évaluer la qualité</button></div>
        <div id="evaluations"></div>
      </div>
      <div class="carte" id="carte-deux">
        <h2>Deux modèles</h2>
        <p class="discret">Un second modèle à côté du principal (« local »), par exemple un modèle de code. Open WebUI les propose tous les deux et l'API distante les accepte par leur nom.</p>
        <div id="deux-etat"></div>
        <form id="f-deux" class="champs">
          <fieldset class="champs"><legend>Fonctionnement</legend>
            <label class="case"><input type="radio" name="mode" value="veille" checked> Bascule rapide : chaque modèle a toutes les cartes, un seul est éveillé ; l'autre attend en mémoire vive et se réveille en quelques secondes quand on le choisit. N'importe quel modèle installé.</label>
            <label class="case"><input type="radio" name="mode" value="cartes"> Une carte chacun : les deux répondent en même temps ; chacun doit tenir dans 32 Go (versions 4 bits, MoE).</label>
          </fieldset>
          <label>Second modèle<select name="depot"></select>
            <small id="aide-deux">Seuls les modèles installés qui tiennent sur une carte sont proposés.</small></label>
          <label>Nom du modèle dans les outils<input name="nom" placeholder="ex. code" pattern="[a-z0-9][a-z0-9._\\-]{0,40}"></label>
          <label>Contexte maximal (tokens)<input name="contexte" type="number" min="2048" step="1024" value="32768"></label>
          <div class="boutons"><button class="principal">Activer les deux modèles</button></div>
        </form>
        <div class="boutons"><button type="button" id="deux-desactiver" hidden>Revenir à un seul modèle</button></div>
      </div>
      <form class="carte" id="f-images">
        <h2>Images (ComfyUI)</h2>
        <p class="discret">Génération et retouche d'images sur la carte graphique, directement dans Open WebUI : bouton « Image » sous la zone de saisie, ou demandez simplement « dessine… ». Modèles Apache 2.0 ou MIT, utilisables commercialement, sauf FLUX 3 Image Klein (usage non commercial, licence à accepter sur Hugging Face).</p>
        <dl id="images-etat"></dl>
        <label>Place sur les cartes
          <select name="place">
            <option value="carte">Seconde carte entière (recommandé)</option>
            <option value="partage">Partagée avec le modèle de texte</option></select>
          <small id="aide-images-place">Seconde carte : le modèle de texte passe sur la première carte (il doit tenir dans 32 Go) ; images en quelques secondes. Partagée : le modèle de texte garde les deux cartes mais avec moins de mémoire (contexte plus court) ; seul Z-Image Turbo (version légère) est possible.</small></label>
        <fieldset id="images-modeles" class="champs"><legend>Modèles d'images</legend></fieldset>
        <label class="case"><input type="checkbox" name="interface"> Ouvrir l'interface ComfyUI sur le réseau local (port 8188)
          <small>Pour composer vos propres chaînes de traitement (workflows). Sans mot de passe : accessible seulement depuis les réseaux autorisés du pare-feu, comme Open WebUI.</small></label>
        <div class="boutons"><button class="principal">Activer les images</button>
          <button type="button" id="images-desactiver" hidden>Désactiver les images</button>
          <a id="images-lien" class="bouton" target="_blank" rel="noopener" hidden>Ouvrir ComfyUI</a></div>
        <small>Premier lancement : construction de ComfyUI (environ 10 Go) et téléchargement des modèles (20 à 30 Go chacun) : comptez 15 à 45 minutes selon la connexion. Le modèle de texte redémarre s'il change de place ; la configuration d'avant revient en cas d'échec.</small>
      </form>
      <div class="carte" id="carte-lora">
        <h2>Adapter le modèle à vos données (LoRA)</h2>
        <p class="discret">Apprend au modèle votre façon de répondre, votre vocabulaire, vos formats : quelques centaines d'exemples de questions et de bonnes réponses (ou vos textes). Le résultat, un « adaptateur » de quelques centaines de Mo, est servi à côté du modèle sous son propre nom, sans mémoire graphique en plus. Pour des connaissances qui changent souvent, préférez les documents (RAG) d'Open WebUI.</p>
        <div id="lora-suivi"></div>
        <h3>1. Exemples</h3>
        <p class="discret">.jsonl ou .json (<code>{"messages": [...]}</code> ou <code>{"question": ..., "reponse": ...}</code>), .csv (colonnes question et reponse), ou vos textes (.txt, .md, .docx, .pdf ; un dossier de la machine est aussi accepté).</p>
        <div class="barre"><input id="lora-jeu" placeholder="nom du jeu, ex. support" pattern="[a-z0-9][a-z0-9_\\-]{0,31}" class="moyen">
          <input type="file" id="lora-fichier" accept=".jsonl,.json,.csv,.txt,.md,.docx,.pdf">
          <button type="button" id="lora-envoyer">Envoyer</button></div>
        <div class="barre"><input id="lora-chemin" placeholder="ou chemin sur la machine, ex. /srv/ia/documents/faq.csv">
          <button type="button" id="lora-importer">Importer</button></div>
        <div id="lora-jeux"></div>
        <h3>2. Entraînement</h3>
        <p class="discret" id="lora-base"></p>
        <form id="f-lora" class="champs">
          <label>Nom de l'adaptateur (= nom du modèle dans les outils)<input name="nom" required placeholder="ex. support" pattern="[a-z0-9][a-z0-9_\\-]{0,31}"></label>
          <label>Jeu de données<select name="donnees" required></select></label>
          <label>Passages sur les exemples (époques)<input name="epoques" type="number" min="1" max="10" value="2">
            <small>2 ou 3 en général ; plus, le modèle récite au lieu de généraliser.</small></label>
          <label>Capacité (rang)<select name="rang"><option value="8">8 : style, ton</option><option value="16" selected>16 : recommandé</option>
            <option value="32">32 : formats, tâches précises</option><option value="64">64 : beaucoup d'exemples variés</option></select></label>
          <label>Longueur maximale d'un exemple (tokens)<input name="contexte" type="number" min="512" max="16384" step="512" value="2048"></label>
          <div class="boutons"><button class="principal">Entraîner</button></div>
        </form>
        <h3>3. Adaptateurs</h3>
        <div id="lora-adaptateurs"></div>
      </div>
    </section>

    <section id="optim" class="onglet" hidden>
      <form id="f-station" class="carte">
        <h2>Cartes graphiques</h2>
        <label>Limite de consommation par carte (watts)<input name="limite_w" type="number" placeholder="valeur d'usine">
          <small id="aide-limite"></small></label>
        <h2>Système</h2>
        <label class="case"><input type="checkbox" name="noyau_opti"> Options du noyau pour l'inférence
          <small>pcie_aspm=off (bus PCIe jamais en veille), iommu=pt (transferts plus rapides entre les cartes), nmi_watchdog=0 (moins d'interruptions). Redémarrage nécessaire.</small></label>
        <label class="case"><input type="checkbox" name="swap_off"> Désactiver le swap
          <small>Évite les pauses dues à la pagination. Gardez au moins 64 Go de RAM.</small></label>
        <label>Profil d'optimisation (tuned)
          <select name="tuned">
            <option value="accelerator-performance">Accélérateurs GPU : performance maximale, latence réduite (recommandé)</option>
            <option value="throughput-performance">Débit maximal</option>
            <option value="latency-performance">Latence minimale</option>
            <option value="aucun">Aucun</option></select>
          <small>Processeur à fréquence maximale, états de veille profonds interdits, réglages mémoire et disque.</small></label>
        <label class="case"><input type="checkbox" name="mitigations_off"> Désactiver les protections Spectre/Meltdown
          <small>mitigations=off : quelques % de performance processeur en plus. À réserver à une machine dédiée sur un réseau de confiance. Redémarrage nécessaire.</small></label>
        <label class="case"><input type="checkbox" name="alleger"> Arrêter les services inutiles
          <small>snapd, ModemManager, multipathd, apport, cloud-init après installation…</small></label>
        <h2>Toujours appliqués</h2>
        <ul class="liste">
          <li>Processeur en mode performance (gouverneur et préférence énergétique)</li>
          <li>GPU en mode persistant (pas de rechargement du pilote entre deux requêtes)</li>
          <li>Swappiness minimale, pas de rééquilibrage NUMA</li>
          <li>Réseau réglé pour beaucoup de clients en streaming (BBR, files d'attente élargies)</li>
          <li>Démarrage rapide : menu de démarrage d'1 s, pas d'attente d'une interface réseau débranchée</li>
          <li>vLLM : mémoire verrouillable illimitée, caches de compilation conservés entre les redémarrages</li>
          <li>Le pilote NVIDIA et Docker ne sont jamais mis à jour automatiquement en cours d'utilisation</li>
          <li>Journaux Docker et système limités en taille</li>
        </ul>
        <div class="boutons"><button class="principal">Appliquer</button>
          <button type="button" data-action="audit">Vérifier les services</button></div>
        <small>La vérification liste tout ce qui tourne et signale ce qui ne sert pas à l'inférence.</small>
      </form>
      <form id="f-services" class="carte">
        <h2>Documents, recherche, code et voix</h2>
        <p class="discret">Services locaux, sur le processeur : ils ne prennent pas de mémoire graphique au modèle (sauf l'option « sur les cartes graphiques » ci-dessous). Open WebUI est réglé automatiquement pour s'en servir, et l'API distante les propose.</p>
        <label class="case"><input type="checkbox" name="rag"> Recherche dans les documents (embeddings et reranker)
          <small>Qwen3-Embedding et bge-reranker-v2-m3, multilingues : bien meilleurs que le modèle intégré d'Open WebUI pour retrouver un passage dans vos PDF et bases de connaissances. Environ 5 Go de mémoire vive. Après le premier passage, réindexez les bases de connaissances existantes (Open WebUI, Administration, Documents).</small></label>
        <label class="case retrait"><input type="checkbox" name="rag_gpu"> … sur les cartes graphiques (indexation bien plus rapide)
          <small>Pour indexer beaucoup de documents (des milliers de fichiers) : embeddings sur la première carte, reranker sur la seconde. <strong>Le modèle de texte cède 3 Go par carte</strong> (un peu moins de contexte en mémoire graphique) : il est redémarré et vérifié, et tout revient comme avant s'il ne répond plus ou si les services ne démarrent pas sur les cartes. Mêmes modèles, mêmes adresses : les index existants restent valables, sans réindexation. Mettez l'indexation en pause pendant la bascule (quelques minutes).</small></label>
        <label class="case"><input type="checkbox" name="docling"> Lecture fine des documents (Docling)
          <small>Tableaux, colonnes, titres et PDF scannés (reconnaissance du texte en français) : les réponses sur vos documents s'appuient sur un texte fidèle. Environ 3 à 6 Go de mémoire vive pendant la lecture.</small></label>
        <label class="case retrait"><input type="checkbox" name="docling_gpu"> … sur une carte graphique (lecture bien plus rapide)
          <small>Avec les documents sur les cartes : Docling rejoint le reranker sur la seconde carte, un document à la fois. <strong>Le modèle de texte cède 5 Go par carte au lieu de 3</strong> : il est redémarré et vérifié, et Docling revient sur le processeur s'il ne démarre pas sur la carte. Pendant une séance du studio d'images, Docling est mis en pause.</small></label>
        <label class="case"><input type="checkbox" name="recherche"> Recherche web (SearXNG)
          <small>Moteur de recherche local, sans compte ni pistage : dans Open WebUI, le bouton « Recherche web » d'une conversation permet au modèle de citer des pages à jour. Seules les questions de recherche sortent de la machine, vers les moteurs publics.</small></label>
        <label class="case"><input type="checkbox" name="code"> Exécution du code (bac à sable)
          <small>Le modèle peut écrire et exécuter du Python (calculs, pandas, graphiques, Excel) dans un conteneur isolé : aucun accès à Internet, au réseau local ni à la machine. Bouton « Interpréteur de code » d'Open WebUI.</small></label>
        <label class="case"><input type="checkbox" name="voix"> Voix : dictée et lecture à voix haute
          <small>Whisper large-v3-turbo pour la dictée, Kokoro (voix française) pour la lecture, dans Open WebUI (micro et haut-parleur) et l'API (/v1/audio/…). Environ 3 Go de mémoire vive.</small></label>
        <dl id="etat-services"></dl>
        <div class="boutons"><button class="principal">Appliquer</button></div>
        <small>Le premier démarrage télécharge les modèles (3 à 6 Go) : quelques minutes.</small>
      </form>
      <form id="f-webui" class="carte">
        <h2>Open WebUI</h2>
        <p class="discret">L'interface de conversation, prête à l'emploi : le modèle local est choisi d'office. Connectez-vous avec le compte administrateur ci-dessous, puis créez les comptes de vos utilisateurs (Administration, Utilisateurs) et changez ce mot de passe (Réglages, Compte).</p>
        <dl id="etat-webui"></dl>
        <label class="case"><input type="checkbox" name="inscriptions"> Laisser les visiteurs créer leur compte
          <small>Chaque nouveau compte reste en attente jusqu'à ce que l'administrateur le valide (Administration, Utilisateurs). Décoché : seul l'administrateur crée les comptes.</small></label>
        <div class="boutons"><button class="principal">Appliquer</button></div>
      </form>
      <div class="carte" id="carte-mcp">
        <h2>Outils pour les modèles (MCP)</h2>
        <p class="discret">Le modèle peut consulter vos fichiers, vos agendas et vos bases de données pour répondre, en lecture seule (sauf dossier ouvert en écriture). Dans Open WebUI : bouton « + » sous la zone de saisie, Outils, « IA-Station ». Les modèles récents (Qwen 3.x, Gemma 4, gpt-oss) savent s'en servir.</p>
        <dl id="etat-mcp"></dl>
        <form id="f-mcp">
          <label class="case"><input type="checkbox" name="actif"> Activer les outils</label>
          <label class="case"><input type="checkbox" name="distant"> Les proposer aussi par l'API distante
            <small>Clients MCP (Claude Desktop, Cursor, VS Code, n8n…) : adresse https://&lt;machine&gt;/mcp, avec une clé d'API (onglet API distante) en en-tête « Authorization: Bearer ».</small></label>
          <div class="boutons"><button class="principal">Appliquer</button><button type="button" id="mcp-tester">Tester</button></div>
        </form>
        <h3>Sources</h3>
        <div id="liste-mcp"></div>
        <form id="f-mcp-ajout">
          <div class="grille">
            <label>Type<select name="type">
              <option value="dossier">Dossier de la machine</option><option value="agenda">Agenda (adresse iCal)</option>
              <option value="base">Base de données</option><option value="externe">Autre serveur MCP</option></select></label>
            <label>Nom<input name="nom" placeholder="ex. factures" pattern="[a-z0-9][a-z0-9_\\-]{0,31}" required></label>
            <label id="mcp-libelle-valeur">Chemin<input name="valeur" required autocomplete="off"></label>
          </div>
          <label class="case" data-mcp="dossier"><input type="checkbox" name="ecriture"> Autoriser l'écriture
            <small>Le modèle pourra créer et modifier des fichiers dans ce dossier (jamais en supprimer).</small></label>
          <label data-mcp="externe" hidden>Jeton (facultatif)<input name="jeton" autocomplete="off"></label>
          <small id="mcp-aide"></small>
          <div class="boutons"><button class="principal">Ajouter</button></div>
        </form>
      </div>
    </section>

    <section id="maj" class="onglet" hidden>
      <div class="carte">
        <h2>Retour arrière système</h2>
        <p class="discret">Avant chaque mise à jour du système, du noyau ou du pilote, un point de retour est créé. Si la machine fonctionne moins bien ensuite, vous revenez exactement à l'état d'avant. Ce qui a été écrit entre-temps (modèles téléchargés, conversations, journaux) est alors perdu.</p>
        <dl id="etat-instantane"></dl>
        <div class="boutons">
          <button class="danger" data-action="instantane_retour" id="btn-retour" data-confirmer="Revenir à l'état d'avant la mise à jour ? Tout ce qui a été écrit depuis sera perdu. La machine devra redémarrer.">Revenir à l'état d'avant</button>
          <button data-action="instantane_supprimer" id="btn-valider" data-confirmer="Valider la mise à jour et supprimer le point de retour ?">Valider la mise à jour</button>
          <button data-action="instantane_creer" id="btn-creer">Créer un point de retour</button>
        </div>
        <small>Le point de retour est supprimé automatiquement 7 jours après le redémarrage sur la mise à jour, ou s'il se remplit à 80 % (il deviendrait inutilisable).</small>
      </div>
      <div class="carte">
        <h2>Sauvegarde de la configuration</h2>
        <p class="discret">Une archive chiffrée de tous vos réglages (modèle, console, clés de l'API, pare-feu, alertes, clé du cloud), des conversations d'Open WebUI et des tableaux Grafana, à restaurer sur cette machine ou sur une nouvelle installation. Les modèles n'y sont pas : ils se retéléchargent. Téléchargez-la pour la garder hors de la machine.</p>
        <form id="f-sauvegarde">
          <div class="champs">
            <label>Mot de passe de la sauvegarde<input name="mdp" type="password" minlength="8" autocomplete="new-password" required>
              <small>Il n'est conservé nulle part : sans lui, la sauvegarde est illisible.</small></label>
            <label>Confirmez<input name="mdp2" type="password" minlength="8" autocomplete="new-password" required></label>
          </div>
          <label class="case"><input type="checkbox" name="conversations" checked> Inclure les conversations et documents d'Open WebUI</label>
          <button class="principal">Créer une sauvegarde</button>
        </form>
        <h3>Sauvegardes sur la machine</h3>
        <div id="liste-sauvegardes"></div>
        <form id="f-restaurer" class="note" hidden>
          <strong id="titre-restaurer"></strong>
          <p>La restauration remplace les réglages, les conversations et les tableaux actuels (une sauvegarde de l'état actuel est faite avant). Ce qui dépend de la machine est gardé : version de vLLM, nombre de cartes, utilisateur. La console redémarre ensuite : reconnectez-vous avec le mot de passe de la console de la sauvegarde.</p>
          <label>Mot de passe de cette sauvegarde<input name="mdp" type="password" autocomplete="off" required></label>
          <label class="case"><input type="checkbox" name="conversations" checked> Restaurer aussi les conversations d'Open WebUI</label>
          <div class="boutons"><button class="danger">Restaurer</button><button type="button" id="annuler-restaurer">Annuler</button></div>
        </form>
        <h3>Restaurer une sauvegarde venant d'ailleurs</h3>
        <div class="barre"><input type="file" id="fichier-sauvegarde" accept=".sauvegarde"><button type="button" id="envoyer-sauvegarde">Envoyer sur la machine</button></div>
      </div>
      <div class="carte" id="carte-materiel">
        <h2>Matériel et pilotes</h2>
        <p class="discret">Sous Linux, la carte mère (chipset AMD, USB4, NVMe, réseau 5 GbE) est prise en charge par le noyau, ses firmwares et le microcode du processeur : pas de pilotes ASRock à installer. Les cartes graphiques utilisent le pilote NVIDIA « open », obligatoire pour les RTX 50xx.</p>
        <dl id="etat-materiel"></dl>
        <div class="boutons">
          <button type="button" data-action="materiel_verifier">Rechercher les mises à jour</button>
          <button type="button" data-action="materiel_maj" class="principal" data-confirmer="Mettre à jour tout le matériel (firmwares, microcode AMD, micrologiciels des SSD, pilote NVIDIA, noyau) ? Un point de retour est créé avant ; un redémarrage sera nécessaire.">Tout mettre à jour</button>
          <button type="button" data-action="materiel_installer">Réinstaller les pilotes du matériel</button>
          <button type="button" data-action="redemarrer_bios" data-confirmer="Redémarrer dans le BIOS ? Pour le mettre à jour : onglet Tool, Instant Flash (ou Internet Flash, câble réseau branché). Le moteur d'inférence s'arrête jusqu'au redémarrage.">Redémarrer dans le BIOS</button>
        </div>
        <form id="f-materiel-maj" class="barre">
          <label class="case en-ligne"><input type="checkbox" name="firmwares" checked> Firmwares Linux</label>
          <label class="case en-ligne"><input type="checkbox" name="microcode" checked> Microcode AMD</label>
          <label class="case en-ligne"><input type="checkbox" name="peripheriques" checked> SSD et périphériques</label>
          <label class="case en-ligne"><input type="checkbox" name="nvidia"> Pilote NVIDIA (RTX 5090)</label>
          <label class="case en-ligne"><input type="checkbox" name="noyau"> Noyau</label>
          <button>Mettre à jour la sélection</button>
        </form>
        <small>BIOS : la mise à jour se fait depuis le BIOS lui-même (Instant Flash, ou Internet Flash qui la télécharge). Après une mise à jour, vérifiez EXPO, Above 4G Decoding et Resizable BAR, qui peuvent revenir aux valeurs d'usine. <a id="lien-asrock" target="_blank" rel="noopener">Page de la carte chez le fabricant</a></small>
      </div>
      <form id="f-sauv-auto" class="carte">
        <h2>Sauvegarde automatique</h2>
        <p class="discret">Chaque nuit, une sauvegarde chiffrée part hors de la machine : disque USB, NAS, serveur SFTP ou stockage S3. Une alerte prévient si elle échoue. Gardez le mot de passe de chiffrement ailleurs : il est indispensable pour restaurer sur une autre machine.</p>
        <dl id="etat-sauv-auto"></dl>
        <label class="case"><input type="checkbox" name="active"> Activer la sauvegarde automatique</label>
        <div class="champs">
          <label>Destination
            <select name="type">
              <option value="dossier">Dossier (disque USB, partage déjà monté)</option>
              <option value="smb">NAS ou partage Windows (SMB)</option>
              <option value="sftp">Serveur SFTP (SSH)</option>
              <option value="s3">Stockage S3 (Backblaze B2, Wasabi, Scaleway, OVH, AWS…)</option></select></label>
          <label data-sauv="smb sftp">Serveur (nom ou adresse IP)<input name="hote" placeholder="ex. 192.168.1.20 ou nas.local"></label>
          <label data-sauv="smb sftp">Port<input name="port" type="number" min="1" max="65535" placeholder="par défaut"></label>
          <label data-sauv="smb sftp">Utilisateur<input name="utilisateur" autocomplete="off"></label>
          <label data-sauv="smb sftp">Mot de passe<input name="mdp_destination" type="password" autocomplete="new-password">
            <small id="aide-mdp-dest">Laissez vide pour garder celui enregistré.</small></label>
          <label data-sauv="s3">Fournisseur
            <select name="fournisseur"><option value="Other">Autre (Backblaze B2, OVH, MinIO…)</option><option value="AWS">Amazon S3</option>
              <option value="Wasabi">Wasabi</option><option value="Scaleway">Scaleway</option><option value="Cloudflare">Cloudflare R2</option>
              <option value="IDrive">IDrive e2</option></select></label>
          <label data-sauv="s3">Adresse du service (endpoint)<input name="point" placeholder="ex. https://s3.eu-central-003.backblazeb2.com"></label>
          <label data-sauv="s3">Région<input name="region" placeholder="ex. eu-central-003"></label>
          <label data-sauv="s3">Clé d'accès<input name="cle" autocomplete="off"></label>
          <label data-sauv="s3">Secret<input name="secret" type="password" autocomplete="new-password">
            <small id="aide-secret">Laissez vide pour garder celui enregistré.</small></label>
          <label><span id="libelle-chemin">Dossier</span><input name="chemin" placeholder="/media/sauvegarde">
            <small id="aide-chemin"></small></label>
          <label>Heure<input name="heure" type="time" value="03:15"></label>
          <label>Mot de passe de chiffrement<input name="mot_de_passe" type="password" minlength="8" autocomplete="new-password">
            <small id="aide-mdp-chiffrement">8 caractères au moins.</small></label>
          <label>Garder (jours / semaines / mois)
            <span class="barre"><input name="jours" type="number" min="1" max="60" class="court">
              <input name="semaines" type="number" min="0" max="52" class="court">
              <input name="mois" type="number" min="0" max="60" class="court"></span>
            <small>Une sauvegarde par jour sur 7 jours, une par semaine sur 4 semaines, une par mois sur 6 mois.</small></label>
        </div>
        <label class="case"><input type="checkbox" name="conversations"> Inclure les conversations et documents d'Open WebUI</label>
        <div class="boutons"><button class="principal">Enregistrer</button>
          <button type="button" id="sauv-tester">Tester la destination</button>
          <button type="button" id="sauv-maintenant">Sauvegarder maintenant</button>
          <button type="button" id="sauv-liste">Voir les sauvegardes à la destination</button></div>
        <div id="liste-sauv-distantes"></div>
      </form>
      <div class="carte">
        <h2>État</h2><dl id="detail-maj"></dl>
        <div class="boutons">
          <button data-action="verifier_maj">Rechercher les mises à jour</button>
          <button class="principal" data-action="maj_tout" data-confirmer="Tout mettre à jour ? vLLM sera indisponible quelques minutes ; un redémarrage peut être nécessaire ensuite.">Tout mettre à jour</button>
        </div>
      </div>
      <div class="grille">
        <div class="carte"><h3>Système Ubuntu</h3><p class="discret">Noyau, Docker, NVIDIA Container Toolkit, utilitaires. Les correctifs de sécurité ordinaires s'installent seuls chaque nuit ; le noyau et le pilote seulement d'ici.</p>
          <button data-action="maj_systeme">Mettre à jour</button></div>
        <div class="carte"><h3>Pilote NVIDIA</h3><p class="discret">Passage à la branche « open » la plus récente. Redémarrage nécessaire.</p>
          <button data-action="maj_pilote" data-confirmer="Installer la dernière branche du pilote NVIDIA ? Il faudra redémarrer.">Mettre à jour</button></div>
        <div class="carte"><h3>vLLM</h3><p class="discret">Dernière version stable, testée avec votre modèle, retour arrière automatique en cas d'échec.</p>
          <button data-action="maj_vllm">Mettre à jour</button>
          <button data-action="vllm_retour" data-confirmer="Revenir à la version précédente de vLLM ?">Version précédente</button></div>
        <div class="carte"><h3>Outils d'IA-Station</h3><p class="discret">Console, alertes, webhooks, réglages : dernière version publiée, sans réinstaller. Le modèle, vLLM et le pilote ne sont pas touchés ; la console redémarre (reconnectez-vous).</p>
          <dl id="etat-outils"></dl>
          <div class="boutons"><button data-action="maj_outils">Mettre à jour</button>
            <button data-action="outils_retour" id="btn-outils-retour" hidden data-confirmer="Revenir à la version précédente des outils d'IA-Station ?">Revenir à la version précédente</button></div></div>
        <div class="carte"><h3>Open WebUI</h3><p class="discret">Interface de discussion. Les conversations sont conservées.</p>
          <button data-action="maj_webui">Mettre à jour</button></div>
        <div class="carte"><h3>SGLang</h3><p class="discret">Second moteur d'inférence (version stable pour les RTX 50xx). Testé avant d'être gardé s'il est en service.</p>
          <button data-action="maj_sglang">Mettre à jour</button></div>
        <div class="carte"><h3>Statistiques</h3><p class="discret">Grafana et Prometheus. L'historique et les tableaux sont conservés.</p>
          <button data-action="maj_stats">Mettre à jour</button></div>
        <div class="carte"><h3>SDK Anthropic</h3><p class="discret">Utilise par la commande « ia » pour le cloud.</p>
          <button data-action="maj_sdk">Mettre à jour</button></div>
      </div>
      <form id="f-maj" class="carte">
        <h2>Mise à jour automatique de vLLM</h2>
        <label class="case"><input type="checkbox" name="maj_auto"> Installer chaque nuit les nouvelles versions publiées sur github.com/vllm-project/vllm</label>
        <label>Jours de recul après la sortie d'une version<input name="maj_delai" type="number" min="0" max="60"></label>
        <label class="case"><input type="checkbox" name="maj_controle"> Contrôler la nouvelle version de vLLM ou de SGLang : débit et réponses justes, mesurés avant et après ; retour automatique si elle fait moins bien</label>
        <label>Baisse de débit tolérée (%)<input name="maj_tolerance" type="number" min="1" max="50"></label>
        <button class="principal">Enregistrer</button>
      </form>
    </section>

    <section id="comptage" class="onglet" hidden>
      <div class="carte">
        <h2>Comptage de personnes <small>(prototype : une caméra, une zone)</small></h2>
        <p class="discret">Compte les personnes présentes dans une zone filmée par une caméra Hikvision. Calcul sur le processeur par défaut : le modèle de texte n'est pas touché. Seuls des nombres sont gardés ; l'image de comptage n'existe que pendant que vous la regardez. Informez les personnes filmées (RGPD), et ne fondez pas une jauge de sécurité sur ce comptage.</p>
        <dl id="etat-comptage"></dl>
        <div class="boutons">
          <button type="button" data-comptage="construire">Installer le détecteur</button>
          <button type="button" data-comptage="demarrer" class="principal">Démarrer</button>
          <button type="button" data-comptage="arreter">Arrêter</button>
          <button type="button" id="comptage-voir" disabled>Voir l'image</button>
          <a class="bouton" id="comptage-csv" href="/api/comptage/mesures" hidden>Télécharger les mesures (CSV)</a>
        </div>
      </div>
      <div class="carte" id="comptage-vue" hidden>
        <h2>Image du comptage</h2>
        <p id="comptage-vue-info"></p>
        <img id="comptage-image" alt="Image de la caméra, têtes encadrées et nombre de personnes" hidden>
        <p class="discret">Cadre vert : personne comptée. Cadre gris : personne hors de la zone jaune. Le nombre est celui de cette image ; celui du tableau est lissé sur 10 secondes.</p>
        <div class="boutons"><button type="button" id="comptage-telecharger" class="principal" disabled>Télécharger l'image</button><button type="button" id="comptage-vue-fermer">Fermer</button></div>
        <p>Adresse de cette image seule, à ouvrir sur un autre écran (connexion demandée) : <a id="comptage-adresse" href="/comptage" target="_blank" rel="noopener"></a></p>
      </div>
      <div class="carte">
        <h2>Caméra et zone</h2>
        <form id="f-comptage-camera" class="champs">
          <label>Adresse de la caméra ou de l'enregistreur<input name="adresse" placeholder="192.168.1.64" maxlength="253" required></label>
          <label>Utilisateur<input name="utilisateur" maxlength="64" autocomplete="off" required><small>De préférence un compte réservé, limité à la vue en direct.</small></label>
          <label>Mot de passe<input name="mdp" type="password" maxlength="128" autocomplete="new-password" required></label>
          <label>Canal<input name="canal" type="number" min="101" max="99999" value="101"><small>101 : caméra 1, flux principal ; 102 : flux secondaire ; 201 : caméra 2 d'un enregistreur.</small></label>
          <label>Port RTSP<input name="port" type="number" min="1" max="65535" value="554"></label>
          <div><button class="principal">Enregistrer la caméra</button></div>
        </form>
        <div class="boutons"><button type="button" data-comptage="image">Prendre une image et dessiner la zone</button></div>
      </div>
      <div class="carte" id="comptage-page" hidden>
        <h2 id="comptage-page-titre"></h2>
        <iframe id="comptage-cadre" sandbox="allow-scripts" title="Image de la caméra"></iframe>
        <div class="boutons"><button type="button" id="comptage-valider" class="principal"></button><button type="button" id="comptage-fermer">Fermer</button></div>
      </div>
      <div class="carte">
        <h2>Réglages</h2>
        <form id="f-comptage-reglages" class="champs">
          <label>Détecteur<select name="detecteur"><option value="medium">RF-DETR Medium (rapide)</option><option value="large">RF-DETR Large</option><option value="dfine">D-FINE X (le plus lent)</option></select><small>En changer remet le seuil conseillé pour lui. « Comparer » (plus bas) dit lequel se trompe le moins sur vos images.</small></label>
          <label>Seuil de détection<input name="seuil" type="number" min="0.2" max="0.95" step="0.05" required><small>Plus bas : moins d'oublis, plus de fausses détections. Le bilan propose la meilleure valeur.</small></label>
          <label>Personnes éloignées<select name="tuiles"><option value="1">Image entière (rapide)</option><option value="2">Découpage 2 × 2 (5 fois plus de calcul)</option><option value="3">Découpage 3 × 3 (10 fois plus de calcul)</option></select></label>
          <label>Une mesure toutes les (secondes)<input name="intervalle" type="number" min="0.2" max="60" step="0.1" required></label>
          <label>Calcul<select name="materiel"><option value="cpu">Processeur</option><option value="0">Carte graphique 0</option><option value="1">Carte graphique 1</option></select><small>Carte graphique : seulement s'il y reste de la mémoire (le modèle de texte en réserve presque toute la place).</small></label>
          <div><button class="principal">Enregistrer</button></div>
        </form>
      </div>
      <div class="carte" id="carte-bascule">
        <h2>Cartes graphiques pour le comptage</h2>
        <p class="discret">Pendant les heures d'affluence, les cartes passent au comptage : détecteur plus précis et image découpée pour voir les personnes éloignées. <b>Le modèle de discussion est alors arrêté</b> (ou remplacé par un modèle léger), puis il revient tout seul ; son chargement prend plusieurs minutes. Si une clé cloud est configurée, les questions partent dans le cloud pendant ce temps.</p>
        <dl id="etat-bascule"></dl>
        <form id="f-bascule-prendre" class="barre">
          <label>Jusqu'à <input name="jusqua" type="time" value="23:30" required></label>
          <button class="principal">Donner les cartes au comptage</button>
          <button type="button" data-comptage="bascule_rendre" data-question="Rendre les cartes au modèle de discussion maintenant ?">Rendre les cartes</button>
        </form>
        <h3>Automatique</h3>
        <form id="f-bascule-regler">
          <div class="champs">
            <label>Début<input name="debut" type="time" required></label>
            <label>Fin<input name="fin" type="time" required><small>Une fin plus tôt que le début : le lendemain.</small></label>
            <label>Modèle léger (facultatif)<input name="modele" maxlength="200" placeholder="organisation/modele"><small>Vide : aucune discussion pendant la bascule. Sinon, un modèle déjà téléchargé qui tient dans une carte de 32 Go.</small></label>
            <label>Détecteur<select name="detecteur"><option value="medium">RF-DETR Medium (rapide)</option><option value="large">RF-DETR Large</option><option value="dfine">D-FINE X (le plus lent)</option></select></label>
            <label>Personnes éloignées<select name="tuiles"><option value="1">Image entière</option><option value="2">Découpage 2 × 2</option><option value="3">Découpage 3 × 3</option></select></label>
            <label>Une mesure toutes les (secondes)<input name="intervalle" type="number" min="0.2" max="60" step="0.1" required></label>
          </div>
          <div class="barre" id="bascule-jours"></div>
          <div class="barre"><label class="case en-ligne"><input type="checkbox" name="actif"> Bascule automatique activée</label><button class="principal">Enregistrer</button></div>
        </form>
      </div>
      <div class="carte">
        <h2>Mesurer la précision</h2>
        <p class="discret">Enregistre des images pendant que le comptage tourne ; vous les comptez ensuite à la main, sans voir le résultat du détecteur. Ces images montrent des personnes : effacez-les après le bilan (sinon, elles le sont après 30 jours).</p>
        <form id="f-comptage-mesure" class="champs">
          <label>Nombre d'images<input name="nombre" type="number" min="1" max="500" value="100" required></label>
          <label>Une image toutes les (secondes)<input name="toutes" type="number" min="1" max="86400" value="300" required></label>
          <div><button class="principal">Lancer la mesure</button></div>
        </form>
        <div class="boutons"><button type="button" data-comptage="releve">Compter à la main</button>
          <button type="button" data-comptage="effacer" class="danger" data-question="Effacer les images de mesure ?">Effacer les images</button></div>
        <pre id="comptage-bilan" hidden></pre>
        <h3>Comparer deux détecteurs</h3>
        <p class="discret">Passe les images que vous avez comptées dans RF-DETR Large et D-FINE X, puis dit lequel se trompe le moins. Le comptage en service n'est pas modifié : choisissez ensuite le détecteur dans les réglages. <span id="comptage-comparer-manque"></span></p>
        <div class="boutons"><button type="button" data-comptage="comparer" data-question="Lancer la comparaison ? Sur le processeur, elle peut durer une heure ou plus pour 100 images, et les autres opérations de la console attendent sa fin.">Comparer RF-DETR Large et D-FINE X</button></div>
      </div>
    </section>

    <section id="routage" class="onglet" hidden>
      <form id="f-routage" class="carte">
        <h2>Qualité des réponses locales</h2>
        <label class="case"><input type="checkbox" name="reflexion"> Mode réflexion (Qwen3, Qwen4)
          <small>Le modèle raisonne avant de répondre : meilleure qualité sur les questions difficiles, réponses plus lentes. Concerne l'assistant en ligne de commande « ia » (dans Open WebUI, la réflexion se règle dans les paramètres de la discussion).</small></label>
        <label>Niveau de réflexion (Qwen4)<select name="niveau_reflexion"><option value="low">Faible (plus rapide)</option>
          <option value="high">Normal</option><option value="xhigh">Maximal (plus lent)</option></select>
          <small>Utilisé seulement quand le mode réflexion est actif ; ignoré par les modèles qui n'ont pas de niveaux (Qwen3).</small></label>
        <label>Juge des réponses locales
          <select name="juge"><option value="aucun">Aucun (détecteurs seulement)</option>
          <option value="local">Local (privé, gratuit)</option><option value="cloud">Claude (plus fiable, payant)</option></select></label>
        <label>Note minimale pour garder la réponse locale (sur 5)<input name="seuil" type="number" min="1" max="5"></label>
        <h2>Cloud (Claude)</h2>
        <label>Modèle<select name="modele_cloud" id="modele-cloud"></select></label>
        <label>Effort<select name="effort"><option value="low">Faible</option><option value="medium">Moyen</option>
          <option value="high">Élevé</option><option value="xhigh">Très élevé</option><option value="max">Maximal</option></select></label>
        <label>Modèle du juge cloud<select name="modele_juge" id="modele-juge"></select></label>
        <button class="principal">Enregistrer</button>
      </form>
      <form id="f-cloud" class="carte">
        <h2>Clé API Anthropic</h2>
        <p class="discret" id="etat-cle"></p>
        <label>Nouvelle clé<input name="cle" type="password" autocomplete="off" placeholder="sk-ant-..."></label>
        <div class="boutons"><button class="principal">Enregistrer</button>
          <button type="button" id="suppr-cle" class="danger">Supprimer la clé</button></div>
      </form>
    </section>

    <section id="api" class="onglet" hidden>
      <form id="f-api" class="carte">
        <h2>Accès à l'API depuis d'autres machines</h2>
        <p class="discret">API compatible OpenAI (chat, complétions, embeddings…), protégée par HTTPS et par clé. vLLM lui-même reste fermé au réseau.</p>
        <label class="case"><input type="checkbox" name="active"> Activer l'API distante
          <small>Sans clé créée, toutes les requêtes sont refusées.</small></label>
        <label>Port HTTPS<input name="port" type="number" min="1" max="65535"></label>
        <label class="case"><input type="checkbox" name="http"> Accepter aussi le HTTP non chiffré (port 8080)
          <small>Pour les outils qui refusent les certificats auto-signés. Les clés circulent alors en clair : réseau de confiance uniquement.</small></label>
        <button class="principal">Appliquer</button>
      </form>
      <div class="carte">
        <h2>Clés API</h2>
        <div id="liste-cles"></div>
        <form id="f-cle" class="barre">
          <input name="nom" placeholder="nom de la clé (ex. portable, n8n)" pattern="[A-Za-z0-9_\\-]{1,32}" required>
          <select name="limite" title="Requêtes par minute">
            <option value="illimitee">Sans limite</option><option value="rapide">600 requêtes/min</option>
            <option value="normale">60 requêtes/min</option><option value="lente">10 requêtes/min</option></select>
          <select name="expire" title="Durée de validité">
            <option value="jamais">N'expire pas</option><option value="7">7 jours</option><option value="30">30 jours</option>
            <option value="90">90 jours</option><option value="365">1 an</option></select>
          <input name="quota_jour" type="number" min="0" step="1000" placeholder="quota tokens/jour" title="Tokens par jour (vide : sans quota)" class="moyen">
          <input name="quota_mois" type="number" min="0" step="10000" placeholder="quota tokens/mois" title="Tokens par mois (vide : sans quota)" class="moyen">
          <button class="principal">Créer une clé</button>
        </form>
        <div id="nouvelle-cle" class="note" hidden>
          <strong>Copiez cette clé maintenant : elle ne sera plus jamais affichée.</strong>
          <pre id="texte-nouvelle-cle" class="journal"></pre>
        </div>
      </div>
      <div class="carte">
        <h2>Utilisation</h2>
        <p class="discret">Adresse de l'API : <code id="url-api"></code> · modèles : <span id="modeles-api"><code>local</code></span></p>
        <div class="boutons">
          <a class="bouton" href="/api/certificat" download>Télécharger le certificat (ia-station.crt)</a>
          <button type="button" id="regen-cert">Régénérer le certificat</button>
        </div>
        <small>Le certificat est auto-signé : donnez le fichier ia-station.crt à vos clients pour qu'ils l'acceptent. Régénérez-le si l'adresse IP de la machine change.</small>
        <h3>curl</h3><pre id="exemple-curl" class="journal"></pre>
        <h3>Python (SDK OpenAI)</h3><pre id="exemple-python" class="journal"></pre>
      </div>
    </section>

    <section id="securite" class="onglet" hidden>
      <form id="f-reseau" class="carte">
        <h2>Adresse sur le réseau</h2>
        <p class="discret">Avec une adresse fixe, la console, l'API et Open WebUI restent toujours au même endroit. Le nom <code id="nom-local">machine.local</code> fonctionne aussi depuis les ordinateurs et téléphones du même réseau, même si l'adresse change.</p>
        <dl id="etat-reseau"></dl>
        <div id="reseau-confirmer" class="note" hidden>
          Nouveau réglage appliqué : s'il fonctionne (vous voyez cette page), confirmez-le, sinon l'ancien revient tout seul dans les 5 minutes.
          <div class="boutons"><button type="button" class="principal" id="btn-reseau-confirmer">Confirmer</button>
            <button type="button" id="btn-reseau-retour">Revenir au réglage d'avant</button></div>
        </div>
        <div class="grille">
          <label>Adresse fixe<input name="adresse" placeholder="192.168.1.50/24"></label>
          <label>Passerelle (box)<input name="passerelle" placeholder="192.168.1.1"></label>
          <label>DNS (facultatif)<input name="dns" placeholder="la box"></label>
        </div>
        <div class="boutons"><button class="principal">Fixer cette adresse</button>
          <button type="button" id="btn-reseau-dhcp">Adresse automatique (box)</button></div>
        <small>Choisissez une adresse hors de la plage distribuée par la box, ou réservez l'adresse actuelle dans la box (bail DHCP statique) : deux appareils ne doivent jamais avoir la même. Si l'adresse change, rouvrez la console à la nouvelle adresse pour confirmer.</small>
      </form>
      <form id="f-parefeu" class="carte">
        <h2>Pare-feu</h2>
        <p class="discret">Ferme tous les ports de la machine, sauf SSH, la console, l'API et Open WebUI pour les réseaux autorisés. vLLM n'est jamais exposé directement.</p>
        <dl id="etat-parefeu"></dl>
        <h3>Réglages</h3>
        <label class="case"><input type="checkbox" name="active"> Activer le pare-feu</label>
        <label>Réseaux autorisés
          <select name="mode">
            <option value="local">Réseaux privés : box, réseau d'entreprise, VPN (recommandé)</option>
            <option value="liste">Seulement certaines adresses ou certains réseaux</option>
            <option value="tout">Tout le monde (déconseillé)</option>
          </select></label>
        <label id="champ-reseaux">Adresses et réseaux autorisés, séparés par des espaces
          <input name="reseaux" placeholder="ex. 192.168.1.0/24 203.0.113.7">
          <small id="aide-client"></small></label>
        <label class="case"><input type="checkbox" name="api_partout"> Laisser l'API accessible depuis n'importe où
          <small>Pour l'utiliser depuis Internet (redirection de port sur votre box). Elle reste protégée par HTTPS et par clé ; la console, SSH et Open WebUI restent réservés aux réseaux autorisés.</small></label>
        <button class="principal">Appliquer</button>
      </form>

      <div class="carte">
        <h2>SSH</h2>
        <p class="discret">Toujours appliqué : connexion directe en root interdite, 3 essais par connexion, et le pare-feu freine les essais répétés depuis une même adresse. Le plus sûr : la connexion par clé uniquement (les mots de passe ne servent plus à rien à un attaquant).</p>
        <dl id="etat-ssh"></dl>
        <h3>Clés autorisées</h3>
        <div id="cles-ssh"></div>
        <form id="f-cle-ssh" class="barre">
          <input name="cle" placeholder="Clé publique : ssh-ed25519 AAAA... vous@portable" autocomplete="off" required>
          <button>Autoriser cette clé</button>
        </form>
        <small>Sur votre ordinateur, la clé publique est dans ~/.ssh/id_ed25519.pub (à créer avec « ssh-keygen -t ed25519 » si besoin).</small>
        <form id="f-ssh">
          <label class="case"><input type="checkbox" name="cles_seulement"> Connexion par clé uniquement
            <small>Refusé tant qu'aucune clé n'est autorisée, pour ne pas vous enfermer dehors.</small></label>
          <button class="principal">Appliquer</button>
        </form>
      </div>
      <form class="carte" id="f-mdp">
        <h2>Mot de passe de la console</h2>
        <p class="discret">8 caractères au moins ; une phrase de quelques mots est à la fois sûre et facile à retenir. Les autres sessions ouvertes sont fermées.</p>
        <div class="grille">
          <label>Mot de passe actuel<input type="password" name="actuel" autocomplete="current-password" required></label>
          <label>Nouveau mot de passe<input type="password" name="nouveau" autocomplete="new-password" minlength="8" required></label>
          <label>Confirmation<input type="password" name="confirmation" autocomplete="new-password" minlength="8" required></label>
        </div>
        <div class="boutons"><button class="principal">Changer le mot de passe</button></div>
      </form>
      <div class="carte" id="carte-2fa">
        <h2>Double authentification de la console</h2>
        <p class="discret">En plus du mot de passe, un code à 6 chiffres donné par une application sur votre téléphone (Google Authenticator, Microsoft Authenticator, Aegis, 2FAS, Bitwarden…). Un mot de passe volé ne suffit plus. En cas de perte du téléphone : « sudo ia-console --desactiver-2fa » sur la machine.</p>
        <dl id="etat-2fa"></dl>
        <div class="boutons"><button type="button" id="activer-2fa" class="principal">Activer</button></div>
        <div id="zone-2fa" hidden>
          <p>Scannez ce QR code avec l'application, puis saisissez le code affiché.</p>
          <img id="qr-2fa" alt="QR code" width="200" height="200">
          <p class="discret">Ou saisissez la clé à la main : <code id="secret-2fa"></code></p>
          <form id="f-2fa" class="barre"><input name="code" inputmode="numeric" placeholder="123456" maxlength="7" required><button class="principal">Confirmer</button></form>
        </div>
        <form id="f-2fa-off" class="barre" hidden><input name="code" inputmode="numeric" placeholder="code actuel" maxlength="7" required><button class="danger">Désactiver</button></form>
        <small>Chaque action d'administration est journalisée (date, adresse, réglage modifié, sans les secrets) : onglet Journaux, « Actions d'administration ».</small>
      </div>
      <div class="carte" id="carte-claude">
        <h2>Prise en main à distance par Claude</h2>
        <p class="discret">Claude Code « Remote Control » : depuis claude.ai/code ou l'application Claude (téléphone, ordinateur), vous ouvrez une session sur la machine et Claude diagnostique, explique et agit, en vous demandant confirmation avant chaque action sensible. La machine ouvre elle-même une connexion sortante chiffrée : aucun port n'est ouvert. Compte requis : abonnement claude.ai (Pro, Max, Team ou Enterprise ; une clé d'API ne suffit pas).</p>
        <dl id="etat-claude"></dl>
        <ol class="liste">
          <li>Installer Claude Code (compte dédié « claude-ia »).</li>
          <li>Une seule fois, dans un terminal (ssh) : <code>sudo ia-claude-distance connecter</code> (connexion à votre compte claude.ai par un code, puis acceptation de Remote Control). Ensuite, si la connexion expire, « Reconnecter le compte » suffit.</li>
          <li>Activer : la machine apparaît dans claude.ai/code et l'application Claude, onglet Code.</li>
        </ol>
        <div class="boutons">
          <button type="button" data-action="claude_installer">Installer Claude Code</button>
          <button type="button" data-action="claude_activer" class="principal">Activer</button>
          <button type="button" id="claude-reconnecter" hidden>Reconnecter le compte</button>
          <button type="button" data-action="claude_desactiver">Couper</button>
          <button type="button" data-action="claude_acces_limite">Droits limités</button>
          <button type="button" data-action="claude_acces_complet" class="danger" data-confirmer="Donner à Claude les droits d'administrateur complets (sudo sans mot de passe) ? À réserver à un dépannage, puis revenir aux droits limités.">Droits administrateur</button>
        </div>
        <div id="claude-connexion" hidden>
          <p>1. <a id="claude-adresse" target="_blank" rel="noopener noreferrer">Ouvrir la page de connexion claude.ai</a>, connectez-vous et copiez le code affiché.<br>2. Collez le code ici (valable quelques minutes) :</p>
          <form id="f-claude" class="barre"><input name="reponse" placeholder="code donné par claude.ai" maxlength="2000" autocomplete="off" spellcheck="false" required><button class="principal">Valider</button><button type="button" id="claude-annuler">Annuler</button></form>
          <small>Si la prise en main est activée, le service redémarre ensuite : les sessions Claude en cours sur la machine sont coupées.</small>
        </div>
        <small>Droits limités (par défaut) : outils d'IA-Station, journaux, état des cartes, des services et des conteneurs ; jamais ses propres droits, le mot de passe ni la double authentification de la console. Chaque action reste soumise à votre accord depuis l'application.</small>
      </div>
      <div class="carte" id="carte-certificat">
        <h2>Certificat HTTPS reconnu</h2>
        <p class="discret">Supprime l'avertissement de sécurité du navigateur pour la console et l'API, sous un vrai nom. L'adresse IP et le nom .local gardent le certificat de la machine.</p>
        <dl id="etat-certificat"></dl>
        <form id="f-cert-tailscale" class="champs">
          <h3>Avec Tailscale (le plus simple)</h3>
          <small>Réseau privé gratuit : accès depuis vos appareils, partout, sans ouvrir de port. Nom obtenu : machine.votre-reseau.ts.net. Dans la console Tailscale, page DNS, activez « HTTPS Certificates ».</small>
          <label>Clé d'authentification (facultative)<input name="cle_auth" placeholder="tskey-auth-…" autocomplete="off">
            <small>Sans clé, un lien de connexion s'affiche dans le suivi de l'opération : ouvrez-le, puis relancez.</small></label>
          <div class="boutons"><button class="principal">Installer Tailscale et le certificat</button></div>
        </form>
        <form id="f-cert-le" class="champs">
          <h3>Avec votre nom de domaine (Let's Encrypt)</h3>
          <small>Vérification par le DNS : aucun port à ouvrir. Faites ensuite pointer le nom vers l'adresse de la machine (DNS de la box ou du réseau, ou VPN).</small>
          <div class="grille">
            <label>Nom<input name="domaine" placeholder="ia.mon-entreprise.fr"></label>
            <label>E-mail (avis d'expiration)<input name="email" type="email"></label>
            <label>DNS géré par<select name="dns"><option value="ovh">OVH</option><option value="cloudflare">Cloudflare</option></select></label>
          </div>
          <div data-dns="cloudflare" hidden><label>Jeton d'API Cloudflare (droit « Zone DNS : modifier »)<input name="cf_jeton" autocomplete="off"></label></div>
          <div data-dns="ovh" class="grille">
            <label>Région<select name="ovh_endpoint"><option value="ovh-eu">Europe</option><option value="ovh-ca">Canada</option><option value="ovh-us">États-Unis</option></select></label>
            <label>Application key<input name="ovh_ak" autocomplete="off"></label>
            <label>Application secret<input name="ovh_as" autocomplete="off"></label>
            <label>Consumer key<input name="ovh_ck" autocomplete="off"></label>
          </div>
          <small id="aide-cert-dns">Clés OVH : créez-les sur la page « createToken » de l'API OVH (droits GET/POST/PUT/DELETE sur /domain/zone/*). Laissez vide pour garder celles déjà enregistrées.</small>
          <div class="boutons"><button class="principal">Obtenir le certificat</button></div>
        </form>
        <div class="boutons"><button type="button" id="cert-renouveler" hidden>Renouveler maintenant</button>
          <button type="button" id="cert-retirer" hidden>Revenir au certificat de la machine</button></div>
      </div>
      <div class="carte" id="carte-vpn">
        <h2>Accès à distance (VPN)</h2>
        <p class="discret">WireGuard : depuis l'extérieur, votre téléphone ou votre portable rejoint la machine comme s'il était sur place (console, Open WebUI, API, SSH), sans rien exposer d'autre sur Internet. Une fois sur votre box : rediriger le port UDP vers cette machine.</p>
        <dl id="etat-vpn"></dl>
        <form id="f-vpn" class="champs">
          <label>Adresse publique (nom ou IP)<input name="adresse" placeholder="détectée si vide (ex. maison.ddns.net)">
            <small>Si l'adresse IP de votre box change, utilisez un nom DynDNS (souvent proposé par la box).</small></label>
          <label>Port UDP<input name="port" type="number" min="1024" max="65535" value="51820"></label>
          <div class="boutons"><button class="principal">Activer le VPN</button><button type="button" id="vpn-desactiver" hidden>Désactiver</button></div>
        </form>
        <h3>Appareils</h3>
        <div id="vpn-appareils"></div>
        <form id="f-vpn-appareil" class="barre"><input name="nom" placeholder="nom de l'appareil (ex. telephone)" pattern="[A-Za-z0-9_\\-]{1,32}" required><button>Ajouter</button></form>
        <div id="vpn-qr" class="note" hidden><strong id="vpn-qr-titre"></strong><br><img id="vpn-qr-image" alt="QR code WireGuard" width="260" height="260"></div>
        <small>Application WireGuard (Android, iPhone, Windows, macOS, Linux) : « Ajouter un tunnel », scanner le QR code ou importer le fichier. Ensuite, la machine est à l'adresse 10.88.0.1 (console : https://10.88.0.1:8443).</small>
      </div>
      <div class="carte">
        <h2>Onduleur</h2>
        <p class="discret">Branché en USB, l'onduleur prévient la machine d'une coupure de courant : elle arrête vLLM proprement puis s'éteint avant que la batterie soit vide, au lieu de s'arrêter net en pleine écriture. Pour qu'elle redémarre seule au retour du courant, réglez le BIOS sur « Restore on AC power loss : Power On ».</p>
        <dl id="etat-onduleur"></dl>
        <form id="f-onduleur" class="barre">
          <label class="en-ligne">Arrêt après <input name="delai" type="number" min="0" max="120"> minutes sur batterie</label>
          <button>Enregistrer</button>
        </form>
        <small>0 : la machine attend que l'onduleur signale « batterie faible ».</small>
        <div class="boutons">
          <button type="button" data-action="onduleur_detecter">Détecter un onduleur</button>
          <button type="button" id="desactiver-onduleur" class="danger">Désactiver</button>
        </div>
      </div>
      <div class="carte">
        <h2>Alertes</h2>
        <p class="discret">Vous êtes prévenu sur votre téléphone ou par e-mail quand vLLM ne répond plus, qu'une carte disparaît ou dépasse la température maximale, que le disque se remplit, qu'un service ou une mise à jour échoue, qu'une recette signale un échec, ou que des mises à jour du noyau attendent. Le retour à la normale est aussi annoncé.</p>
        <dl id="etat-alertes"></dl>
        <ul id="problemes-alertes" class="liste"></ul>
        <h3>Dernières alertes envoyées</h3>
        <ul id="historique-alertes" class="liste"></ul>
      </div>
      <form id="f-alertes" class="carte">
        <h2>Canaux d'alerte</h2>
        <p class="discret">Renseignez au moins un canal. Les trois peuvent fonctionner ensemble.</p>
        <div class="express">
          <h3>Alertes sur votre téléphone en 1 minute</h3>
          <ol class="liste">
            <li>Installez l'application gratuite <b>ntfy</b> (Play Store, App Store ou F-Droid).</li>
            <li>Cliquez sur « Préparer », puis scannez le QR code avec l'appareil photo du téléphone et touchez « S'abonner » (ou, dans l'application : « + », puis collez le nom du sujet).</li>
            <li>Cliquez sur « Envoyer un essai » en bas de cette carte : la notification arrive sur le téléphone.</li>
          </ol>
          <button type="button" id="ntfy-express" class="principal">Préparer</button>
          <div id="ntfy-qr" hidden>
            <img id="ntfy-qr-image" alt="QR code d'abonnement ntfy" width="200" height="200">
            <p><small>Sujet : <code id="ntfy-qr-sujet"></code> · <a id="ntfy-qr-lien" target="_blank" rel="noopener">ouvrir</a> · <a id="ntfy-qr-app">ouvrir dans l'application</a></small></p>
          </div>
        </div>
        <h3>ntfy (application gratuite, Android et iPhone)</h3>
        <small>Installez l'application ntfy, abonnez-vous au sujet ci-dessous. Le nom du sujet fait office de mot de passe : gardez-le long et secret.</small>
        <div class="champs">
          <label>Sujet<input name="ntfy_sujet" pattern="[A-Za-z0-9_\\-]{1,64}" autocomplete="off"></label>
          <label>Serveur<input name="ntfy_serveur" placeholder="https://ntfy.sh"></label>
          <label>Jeton d'accès (serveur privé, facultatif)<input name="ntfy_jeton" type="password" autocomplete="off">
            <small id="etat-ntfy_jeton"></small></label>
        </div>
        <button type="button" id="generer-sujet" class="petit">Générer un nom de sujet</button>
        <h3>Telegram</h3>
        <small>Créez un robot avec @BotFather, collez son jeton, envoyez-lui un message, puis cliquez sur « Trouver l'identifiant ».</small>
        <div class="champs">
          <label>Jeton du robot<input name="telegram_jeton" type="password" autocomplete="off" placeholder="123456789:AA...">
            <small id="etat-telegram_jeton"></small></label>
          <label>Identifiant de la conversation<input name="telegram_chat" autocomplete="off"></label>
        </div>
        <button type="button" id="trouver-chat" class="petit">Trouver l'identifiant</button>
        <h3>E-mail</h3>
        <div class="champs">
          <label>Serveur d'envoi (SMTP)<input name="smtp_serveur" placeholder="smtp.exemple.fr"></label>
          <label>Port<input name="smtp_port" type="number" min="1" max="65535" placeholder="587"></label>
          <label>Utilisateur<input name="smtp_utilisateur" autocomplete="off"></label>
          <label>Mot de passe<input name="smtp_mdp" type="password" autocomplete="new-password">
            <small id="etat-smtp_mdp"></small></label>
          <label>Expéditeur (facultatif)<input name="smtp_de" type="email"></label>
          <label>Destinataire(s)<input name="smtp_a" placeholder="vous@exemple.fr"></label>
        </div>
        <h3>Seuils</h3>
        <div class="champs">
          <label>Température maximale d'une carte (°C)<input name="temp_max" type="number" min="60" max="100"></label>
          <label>Espace disque libre minimal (%)<input name="disque_min" type="number" min="1" max="50"></label>
        </div>
        <h3>Rapport de la semaine</h3>
        <p class="discret">Chaque lundi à 8 h, sur les mêmes canaux : requêtes et tokens par clé, disponibilité du moteur, consommation des cartes, mises à jour, sauvegarde, disques et alertes de la semaine.</p>
        <div class="champs">
          <label class="case"><input type="checkbox" name="rapport"> Envoyer le rapport de la semaine</label>
          <label>Prix du kWh (€, facultatif, pour le coût estimé)<input name="prix_kwh" inputmode="decimal" placeholder="0,25"></label>
        </div>
        <div class="boutons">
          <button class="principal">Enregistrer</button>
          <button type="button" data-action="alertes_tester">Envoyer un essai</button>
          <button type="button" data-action="rapport_apercu">Aperçu du rapport</button>
          <button type="button" data-action="rapport_envoyer">Envoyer le rapport maintenant</button>
        </div>
        <h3>Rapport quotidien des documents (RAG)</h3>
        <p class="discret">Chaque matin à 7 h 40, par e-mail : documents déjà dans la base (fichiers, pages, morceaux, par rubrique), ce qui reste à indexer, la passe de la nuit, les documents ajoutés ces dernières 24 heures et les fichiers en erreur. Le même serveur d'envoi que ci-dessus ; d'autres destinataires possibles.</p>
        <div class="champs">
          <label class="case"><input type="checkbox" name="rapport_rag"> Envoyer le rapport quotidien des documents</label>
          <label>Destinataire(s) du rapport (facultatif, sinon ceux des alertes)<input name="rapport_rag_a" placeholder="technique@exemple.fr, direction@exemple.fr"></label>
        </div>
        <div class="boutons">
          <button class="principal">Enregistrer</button>
          <button type="button" data-action="rapport_rag_apercu">Aperçu du rapport des documents</button>
          <button type="button" data-action="rapport_rag_envoyer">Envoyer le rapport des documents maintenant</button>
        </div>
      </form>
      <div class="carte" id="carte-webhooks">
        <h2>Webhooks</h2>
        <p class="discret">Prévenez d'autres applications quand quelque chose se produit sur la machine : automatisations (n8n, Make, Zapier, Home Assistant), messageries d'équipe (Slack, Discord, Mattermost, Google Chat), ou votre propre programme. Chaque événement est envoyé en POST ; un envoi raté est retenté deux fois.</p>
        <div id="liste-webhooks"></div>
        <form id="f-webhook">
          <h3>Nouveau webhook</h3>
          <div class="champs">
            <label>Nom<input name="nom" maxlength="60" required placeholder="n8n, équipe, Home Assistant…"></label>
            <label>Adresse (URL)<input name="url" type="url" required placeholder="https://…"></label>
            <label>Format
              <select name="format">
                <option value="json">JSON signé (n8n, Make, Zapier, Home Assistant, programme maison)</option>
                <option value="slack">Message Slack (aussi Mattermost, Google Chat, Rocket.Chat)</option>
                <option value="discord">Message Discord</option>
              </select></label>
          </div>
          <h3>Événements</h3>
          <div class="boutons serre">
            <button type="button" class="petit" data-choix-evenements="admin">Administrateur</button>
            <button type="button" class="petit" data-choix-evenements="utilisateurs">Utilisateurs</button>
            <button type="button" class="petit" data-choix-evenements="tous">Tous</button>
            <button type="button" class="petit" data-choix-evenements="aucun">Aucun</button>
          </div>
          <div id="evenements-webhook" class="evenements"></div>
          <div class="boutons"><button class="principal">Ajouter</button></div>
        </form>
        <div id="secret-webhook" class="note" hidden></div>
        <h3>Derniers envois</h3>
        <ul id="journal-webhooks" class="liste"></ul>
        <small>Format JSON : <code>{"evenement", "titre", "texte", "gravite", "machine", "date", "livraison", "donnees"}</code>. Signature : en-tête <code>X-IA-Signature: sha256=…</code>, HMAC-SHA256 du secret sur <code>X-IA-Horodatage + "." + corps</code> ; vérifiez-la pour rejeter les faux messages. Le secret n'est affiché qu'une fois.</small>
      </div>
    </section>

    <section id="journaux" class="onglet" hidden>
      <div class="carte">
        <div class="barre"><select id="source-journal">
          <option value="vllm">vLLM</option><option value="maj">Mises à jour automatiques de vLLM</option>
          <option value="installation">Installation</option><option value="console">Console</option>
          <option value="api">API distante (accès par clé)</option><option value="routeur">Routeur local</option>
          <option value="vllm2">Second modèle</option><option value="embeddings">Documents : embeddings</option>
          <option value="reranker">Documents : reranker</option><option value="voix">Voix</option>
          <option value="regler">Réglage automatique planifié</option><option value="actions">Actions d'administration</option></select>
          <button id="rafraichir-journal">Rafraîchir</button></div>
        <pre id="texte-journal" class="journal"></pre>
      </div>
      <div class="carte">
        <h2>Rapport de diagnostic</h2>
        <p class="discret">Un fichier qui rassemble tout ce qu'il faut pour comprendre un problème : machine, cartes (pilote, PCIe, erreurs), moteur, services, journaux, pare-feu, recette. Les mots de passe, clés et jetons sont masqués. Environ 2 minutes.</p>
        <div class="boutons"><button type="button" id="creer-diagnostic" class="principal">Créer un rapport</button></div>
        <div id="liste-diagnostics"></div>
      </div>
    </section>
  </main>
  <aside id="panneau-tache" class="panneau" hidden>
    <div class="barre"><strong id="titre-tache"></strong><span id="statut-tache" class="pastille"></span>
      <button id="fermer-tache" class="lien">Fermer</button></div>
    <pre id="sortie-tache" class="journal"></pre>
  </aside>
  <div id="message" class="message" hidden></div>
</div>
<script src="/app.js"></script>
</body></html>
"""

CSS = """
[hidden]{display:none!important}
fieldset.champs{border:0;padding:0;margin:0;min-width:0}fieldset.champs legend{font-weight:600;margin-bottom:4px}
:root{--fond:#f4f5f7;--carte:#fff;--texte:#1d2330;--discret:#667085;--bord:#e2e5ea;--accent:#2f6fde;
--accent-texte:#fff;--danger:#c4372d;--ok:#1f8a4c;--attention:#b7791f;--journal:#0f1420;--journal-texte:#d6dbe4}
@media (prefers-color-scheme:dark){:root{--fond:#0f1218;--carte:#171b23;--texte:#e6e8ec;--discret:#98a1b2;
--bord:#272d38;--accent:#5b8ff0;--danger:#e5574c;--ok:#3fb56f;--attention:#e0a43a;--journal:#0a0d12}}
*{box-sizing:border-box}body{margin:0;font:15px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif;background:var(--fond);color:var(--texte)}
header{display:flex;align-items:center;gap:16px;flex-wrap:wrap;padding:10px 20px;background:var(--carte);border-bottom:1px solid var(--bord);position:sticky;top:0;z-index:2}
.marque{font-weight:650;font-size:17px}.logo{color:var(--accent)}
nav{display:flex;gap:4px;flex-wrap:wrap;flex:1}nav button{background:none;border:0;padding:8px 12px;border-radius:8px;color:var(--discret);cursor:pointer;font:inherit}
nav button.actif{background:var(--fond);color:var(--texte);font-weight:600}
main{max-width:1200px;margin:0 auto;padding:20px}
.grille{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:16px;margin-bottom:16px}
.carte{background:var(--carte);border:1px solid var(--bord);border-radius:12px;padding:18px;margin-bottom:16px}
.grille .carte{margin-bottom:0}
h2{font-size:16px;margin:0 0 12px}h3{font-size:15px;margin:0 0 6px}h2:not(:first-child){margin-top:22px}
dl{display:grid;grid-template-columns:auto 1fr;gap:6px 14px;margin:0}dt{color:var(--discret)}dd{margin:0;font-variant-numeric:tabular-nums}
.discret,small{color:var(--discret)}small{display:block;font-size:12.5px;margin-top:3px;font-weight:400}
label{display:block;margin:0 0 14px;font-weight:550}
input,select{display:block;width:100%;margin-top:5px;padding:8px 10px;border:1px solid var(--bord);border-radius:8px;background:var(--fond);color:var(--texte);font:inherit}
label.case{display:grid;grid-template-columns:auto 1fr;column-gap:10px;align-items:start}
label.case input{width:auto;margin-top:4px}label.case small{grid-column:2}
label.case.retrait{margin-left:26px}
.champs{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:0 18px}
button{padding:8px 14px;border-radius:8px;border:1px solid var(--bord);background:var(--carte);color:var(--texte);cursor:pointer;font:inherit}
button:hover{border-color:var(--accent)}button.principal{background:var(--accent);border-color:var(--accent);color:var(--accent-texte)}
button.danger{color:var(--danger);border-color:var(--danger)}button.lien{border:0;background:none;color:var(--discret)}
button.petit{padding:4px 10px}button:disabled{opacity:.5;cursor:wait}
.boutons{display:flex;gap:8px;flex-wrap:wrap;margin-top:14px}.carte>button{margin-top:10px;margin-right:6px}
.barre{display:flex;gap:10px;align-items:center;margin-bottom:10px;flex-wrap:wrap}.barre select{width:auto;margin:0}
.profils{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:10px;margin-bottom:16px}
.profil{border:1px solid var(--bord);border-radius:10px;padding:12px;cursor:pointer;text-align:left;background:var(--fond)}
.profil.choisi{border-color:var(--accent);box-shadow:0 0 0 1px var(--accent)}.profil b{display:block;margin-bottom:4px;text-transform:capitalize}
.profil span{font-size:13px;color:var(--discret)}
.installe{border-top:1px solid var(--bord);padding:14px 0 4px}.installe:first-child{border-top:0;padding-top:0}
.installe h3{margin:0 0 2px;display:flex;gap:8px;align-items:center;flex-wrap:wrap;word-break:break-all}
.installe .profils{margin:10px 0 6px}button.choix-moteur.actif{background:var(--accent);border-color:var(--accent);color:var(--accent-texte)}
.ligne-modele{display:flex;gap:10px;align-items:center;justify-content:space-between;padding:8px 0;border-bottom:1px solid var(--bord);flex-wrap:wrap}
.ligne-modele:last-child{border-bottom:0}.ligne-modele span{word-break:break-all}.ligne-modele small{display:inline;margin-left:6px}
.progression{padding:10px 12px;border:1px solid var(--bord);border-radius:10px;margin:10px 0}.progression .jauge{margin:8px 0 4px}
#catalogue .profil:disabled{opacity:.55;cursor:default}#catalogue .profil .details{display:block}
.barre input[type=file]{padding:6px}
label.en-ligne{display:flex;align-items:center;gap:8px;margin:0;font-weight:400;flex-wrap:wrap}label.en-ligne input{width:5.5em;margin:0;flex:0 0 auto}.profil .details{display:block;margin-top:6px;font-size:12.5px}
.profil .applique{color:var(--ok);font-weight:600}.installe .lien{padding:0;font-size:13px;text-decoration:underline;cursor:pointer}
.jauge{height:8px;border-radius:4px;background:var(--fond);overflow:hidden;margin:4px 0 10px}.jauge i{display:block;height:100%;background:var(--accent)}
.occ{display:flex;height:30px;border-radius:6px;overflow:hidden;border:1px solid var(--bord);background:var(--fond);margin:6px 0 4px}
.occ span{position:relative;display:flex;align-items:center;justify-content:center;overflow:hidden;white-space:nowrap;font-size:12px;font-weight:600;color:#fff;transition:flex-basis .6s ease}
.occ span+span{border-left:1px solid var(--carte)}
.occ .poids{background:#1f4e79}.occ .activ{background:#7d93ab}.occ .kv{background:color-mix(in srgb,#e0306f 35%,var(--carte));color:var(--texte)}
.occ .kv i{position:absolute;left:0;top:0;bottom:0;background:#e0306f}.occ .kv b{position:relative}
.occ .docs{background:#d99a2b}.occ .images{background:#6b55e0}.occ .autre,.occ .systeme{background:#9aa3b2}
.occ-legende{display:flex;flex-wrap:wrap;gap:2px 12px;font-size:12px;color:var(--discret);margin:0 0 10px}
.occ-legende i{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:5px;vertical-align:-1px}
@media (prefers-reduced-motion:reduce){.occ span{transition:none}}
.combinaisons{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,380px),1fr));gap:12px}
.combi{border:1px solid var(--bord);border-radius:10px;padding:12px 14px;display:flex;flex-direction:column;gap:6px}
.combi.actuelle{border-color:var(--accent);box-shadow:0 0 0 1px var(--accent)}
.combi h3{margin:0;font-size:15px}.combi p{margin:0;font-size:13px}
.combi .ligne-carte{display:grid;grid-template-columns:3.2em minmax(0,1fr);align-items:center;gap:8px;font-size:12px;color:var(--discret)}
.combi .ligne-carte .occ{margin:0;height:24px}
.combi .chiffres{display:flex;flex-wrap:wrap;gap:4px 14px;font-size:13px}.combi .chiffres b{font-weight:600}
.combi button{align-self:flex-start;margin-top:4px}
.badge-actuelle{font-size:12px;font-weight:600;color:var(--accent);margin-left:6px}
.gpu dl{margin-top:6px}.etat-ok{color:var(--ok);font-weight:600}.etat-ko{color:var(--danger);font-weight:600}.etat-att{color:var(--attention);font-weight:600}
.journal-court{background:#0f172a;color:#cbd5e1;font-size:12px;padding:10px;border-radius:8px;overflow-x:auto;white-space:pre-wrap;max-height:220px;margin:10px 0 0}
#demarrage-moteur{margin-top:10px}
#demarrage-moteur small{display:block;margin-top:6px;overflow-wrap:anywhere}
.boutons.serre{margin:0 0 8px}
input.court{max-width:5em}
input.moyen{max-width:11em}
.note{background:var(--fond);padding:10px 12px;border-radius:8px;color:var(--discret);font-size:13.5px}
#carte-bascule .case{display:flex;gap:6px;align-items:center}#carte-bascule .case input{flex:none;width:auto;margin:0}#comptage-cadre{width:100%;height:78vh;border:1px solid var(--bord);border-radius:8px}#comptage-bilan{overflow-x:auto}#comptage-image{width:100%;height:auto;border-radius:8px}
.liste{margin:0 0 16px;padding-left:20px;color:var(--discret)}
a.bouton{display:inline-block;padding:8px 14px;border-radius:8px;border:1px solid var(--bord);color:var(--texte);text-decoration:none}
fieldset.champs{border:0;padding:0;margin:0;min-width:0}fieldset.champs legend{font-weight:600;margin-bottom:4px}a.bouton:hover{border-color:var(--accent)}a.bouton.principal{background:var(--accent);border-color:var(--accent);color:var(--accent-texte)}code{font-family:ui-monospace,Menlo,Consolas,monospace;font-size:.92em}
.cle{display:flex;justify-content:space-between;align-items:center;gap:10px;padding:8px 0;border-bottom:1px solid var(--bord)}
.cle:last-child{border-bottom:0}.carte h3{margin-top:20px}
.mesures{width:100%;border-collapse:collapse;font-size:13.5px;margin:8px 0;font-variant-numeric:tabular-nums}
.mesures th,.mesures td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--bord)}
.mesures th{color:var(--discret);font-weight:600}.mesures tr.meilleur td{font-weight:600}#mesures{overflow-x:auto}.barre input{margin:0;flex:1}#liste-cles{margin-bottom:14px}
.journal{background:var(--journal);color:var(--journal-texte);padding:12px;border-radius:8px;max-height:60vh;overflow:auto;font:12.5px/1.45 ui-monospace,Menlo,Consolas,monospace;white-space:pre-wrap;margin:0}
.panneau{position:fixed;right:16px;bottom:16px;width:min(640px,calc(100vw - 32px));background:var(--carte);border:1px solid var(--bord);border-radius:12px;padding:14px;box-shadow:0 10px 30px rgba(0,0,0,.25);z-index:3}
.panneau .journal{max-height:40vh}.pastille{font-size:12px;padding:2px 8px;border-radius:10px;background:var(--fond)}
.bandeau{background:var(--attention);color:#1d1400;padding:10px 20px;display:flex;gap:14px;align-items:center;flex-wrap:wrap}
.bandeau button{background:#fff8e8}
.message{position:fixed;left:50%;transform:translateX(-50%);top:70px;background:var(--texte);color:var(--carte);padding:10px 16px;border-radius:8px;z-index:4;max-width:90vw}
.message.erreur{background:var(--danger);color:#fff}
.ecran-connexion{min-height:100vh;display:grid;place-items:center;padding:16px}.connexion{width:min(360px,100%)}
.connexion h1{margin:0}.erreur{color:var(--danger);min-height:1em}
.express{border:1px dashed var(--accent);border-radius:10px;padding:12px 14px;margin-bottom:18px}
#ntfy-qr img,#vpn-qr img{background:#fff;padding:8px;border-radius:8px}
.evenements{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:2px 18px;margin-bottom:10px}
.evenements label.case{margin:0 0 6px;font-weight:500}.webhook{border-top:1px solid var(--bord);padding:10px 0}
.webhook:first-child{border-top:0}.webhook .boutons{margin-top:6px}.secret{display:block;word-break:break-all;background:var(--carte);padding:8px;border-radius:8px}
#deconnexion{margin-left:auto}nav button{white-space:nowrap}
@media (max-width:760px){header{padding:10px 16px}main{padding:16px}nav{order:3;flex:1 0 100%;overflow-x:auto;flex-wrap:nowrap}}
"""

JS = r"""
const $ = s => document.querySelector(s), $$ = s => [...document.querySelectorAll(s)];
let CONFIG = null, suiviTache = null, positionTache = 0;

async function api(chemin, corps) {
  const opts = {credentials: 'same-origin', headers: {'X-IA-Console': '1'}};
  if (corps !== undefined) { opts.method = 'POST'; opts.headers['Content-Type'] = 'application/json'; opts.body = JSON.stringify(corps); }
  const r = await fetch(chemin, opts);
  const d = await r.json().catch(() => ({}));
  if (r.status === 401 && chemin !== '/api/connexion') { afficherConnexion(); throw new Error('non connecte'); }
  if (!r.ok) throw new Error(d.erreur || ('Erreur ' + r.status));
  return d;
}
function message(texte, erreur) {
  const m = $('#message'); m.textContent = texte; m.className = 'message' + (erreur ? ' erreur' : ''); m.hidden = false;
  clearTimeout(message.t); message.t = setTimeout(() => m.hidden = true, erreur ? 7000 : 4000);
}
const go = o => o >= 1e12 ? (o / 1e12).toFixed(1) + ' To' : (o / 1e9).toFixed(0) + ' Go';
const duree = s => { const j = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600); return (j ? j + ' j ' : '') + h + ' h'; };
function dl(el, lignes) {
  el.replaceChildren(...lignes.flatMap(([k, v, cls]) => {
    const dt = document.createElement('dt'), dd = document.createElement('dd');
    dt.textContent = k; dd.textContent = v ?? '-'; if (cls) dd.className = cls; return [dt, dd];
  }));
}

function afficherConnexion() { $('#app').hidden = true; $('#connexion').hidden = false; }
$('#f-connexion').addEventListener('submit', async e => {
  e.preventDefault();
  const f = e.target;
  const r = await fetch('/api/connexion', {method: 'POST', credentials: 'same-origin',
    headers: {'X-IA-Console': '1', 'Content-Type': 'application/json'}, body: JSON.stringify({mdp: f.mdp.value, code: f.code.value})});
  const d = await r.json().catch(() => ({}));
  if (r.ok) { f.reset(); $('#champ-code').hidden = true; $('#err-connexion').textContent = '';
    if (location.hash === '#comptage') { location.replace('/comptage'); return; }   // venu de la page de l'image
    demarrer(); return; }
  if (d.deux_facteurs) { $('#champ-code').hidden = false; f.code.focus(); }
  $('#err-connexion').textContent = d.erreur || ('Erreur ' + r.status);
});
$('#deconnexion').onclick = async () => { await api('/api/deconnexion', {}).catch(() => {}); afficherConnexion(); };

function ouvrirOnglet(nom) {
  $$('.onglet').forEach(s => s.hidden = s.id !== nom);
  $$('#onglets button').forEach(b => b.classList.toggle('actif', b.dataset.onglet === nom));
  if (nom === 'journaux') chargerJournal();
  if (nom === 'modele') chargerCombinaisons();
}
$$('#onglets button').forEach(b => b.onclick = () => ouvrirOnglet(b.dataset.onglet));
document.addEventListener('click', e => { const l = e.target.closest('[data-onglet-lien]'); if (l) ouvrirOnglet(l.dataset.ongletLien); });

// ---------------------------------------------------------------- occupation detaillee d'une carte
const COULEURS_OCC = {poids: '#1f4e79', activ: '#7d93ab', kv: '#e0306f', docs: '#d99a2b', images: '#6b55e0', autre: '#9aa3b2', systeme: '#9aa3b2'};
function occupation(x) {
  const boite = document.createElement('div');
  const barre = document.createElement('div'); barre.className = 'occ';
  const total = x.memoire_totale || 1, blocs = x.occupation;
  for (const b of blocs) {
    const s = document.createElement('span'); s.className = b.type;
    s.style.flex = `0 0 ${(100 * b.mio / total).toFixed(2)}%`;
    const goStr = (b.mio / 1024).toFixed(1).replace('.', ',');
    s.title = `${b.nom} : ${goStr} Go` + (b.type === 'kv' && b.rempli != null ? ` (rempli à ${Math.round(b.rempli * 100)} %)` : '');
    if (b.type === 'kv' && b.rempli != null) { const r = document.createElement('i'); r.style.width = Math.min(100, b.rempli * 100) + '%'; s.append(r); }
    const t = document.createElement('b'); t.style.fontWeight = '600'; t.textContent = b.mio / total > 0.09 ? goStr : '';
    s.append(t); barre.append(s);
  }
  const libre = Math.max(0, total - blocs.reduce((a, b) => a + b.mio, 0));
  const leg = document.createElement('div'); leg.className = 'occ-legende';
  const vus = new Map(); for (const b of blocs) vus.set(b.nom, (vus.get(b.nom) || 0) + b.mio);
  for (const [nom, mio] of vus) {
    const b = blocs.find(y => y.nom === nom), e = document.createElement('span'), i = document.createElement('i');
    i.style.background = COULEURS_OCC[b.type] || '#9aa3b2';
    e.append(i, `${nom} ${(mio / 1024).toFixed(1).replace('.', ',')} Go`); leg.append(e);
  }
  const e = document.createElement('span'); e.textContent = `Libre ${(libre / 1024).toFixed(1).replace('.', ',')} Go`; leg.append(e);
  boite.append(barre, leg);
  return boite;
}

// ---------------------------------------------------------------- combinaisons de modeles
async function chargerCombinaisons() {
  const zone = $('#combinaisons');
  let d; try { d = await api('/api/combinaisons'); } catch (err) { zone.textContent = 'Indisponible : ' + err.message; return; }
  const liste = d.combinaisons || [];
  if (!liste.length) { zone.innerHTML = ''; const p = document.createElement('p'); p.className = 'discret';
    p.textContent = d.remarque || 'Aucune combinaison possible avec les modèles installés.'; zone.append(p); return; }
  const total = Math.min(...(d.cartes_mio || [32768]));
  const nb = n => Math.round(n).toLocaleString('fr-FR');
  zone.replaceChildren(...liste.map(c => {
    const el = document.createElement('div'); el.className = 'combi' + (c.actuelle ? ' actuelle' : '');
    const h = document.createElement('h3'); h.textContent = c.titre;
    if (c.actuelle) { const b = document.createElement('span'); b.className = 'badge-actuelle'; b.textContent = 'en place'; h.append(b); }
    const p = document.createElement('p'); p.className = 'discret'; p.textContent = c.description;
    el.append(h, p);
    c.cartes.forEach((blocs, i) => {
      const l = document.createElement('div'); l.className = 'ligne-carte';
      const t = document.createElement('span'); t.textContent = 'GPU ' + i;
      l.append(t, occupation({memoire_totale: total, occupation: blocs}).firstChild);
      el.append(l);
    });
    const ch = document.createElement('div'); ch.className = 'chiffres';
    for (const [k, v] of [['Contexte', nb(c.contexte) + ' tokens'], ['Cache', nb(c.tokens) + ' tokens'],
                          ['Conversations pleines', Math.floor(c.tokens / c.contexte)],
                          ['Images', c.images.length ? c.images.length + ' modèle(s)' : 'non'],
                          ['Estimation', c.origine === 'mesure' ? 'mesurée' : 'calculée']]) {
      const s = document.createElement('span'); s.append(k + ' : '); const b = document.createElement('b'); b.textContent = v; s.append(b); ch.append(s);
    }
    el.append(ch);
    const bouton = document.createElement('button'); bouton.type = 'button';
    bouton.textContent = c.actuelle ? 'En place' : 'Appliquer'; bouton.disabled = c.actuelle;
    if (!c.actuelle) bouton.className = 'principal';
    bouton.onclick = () => {
      if (!confirm(`Basculer sur « ${c.titre} » ? Le modèle de texte sera indisponible quelques minutes.`)) return;
      lancerTache(api('/api/combinaison', {id: c.id}));
    };
    el.append(bouton);
    return el;
  }));
}

// ---------------------------------------------------------------- etat
async function rafraichir() {
  let e; try { e = await api('/api/etat'); } catch { return; }
  $('#hote').textContent = e.systeme.hote;
  const g = $('#cartes-gpu');
  g.replaceChildren(...(e.gpus.length ? e.gpus : [null]).map(x => {
    const c = document.createElement('div'); c.className = 'carte gpu';
    if (!x) { c.innerHTML = '<h2>Cartes graphiques</h2><p class="etat-ko">Aucune carte NVIDIA active (pilote absent ou redémarrage nécessaire).</p>'; return c; }
    const h = document.createElement('h2'); h.textContent = `GPU ${x.index} - ${x.nom}`;
    const pct = x.memoire_totale ? 100 * x.memoire / x.memoire_totale : 0;
    const j = x.occupation && x.occupation.length ? occupation(x) : document.createElement('div');
    if (!j.childElementCount) { j.className = 'jauge'; j.innerHTML = '<i></i>'; j.firstChild.style.width = pct + '%'; }
    const d = document.createElement('dl');
    const kv = (x.occupation || []).find(b => b.type === 'kv');
    dl(d, [['Mémoire', `${(x.memoire / 1024).toFixed(1)} / ${(x.memoire_totale / 1024).toFixed(1)} Go`],
           ['Contexte en cache', kv && kv.tokens ? `${Math.round(kv.tokens).toLocaleString('fr-FR')} tokens` +
             (kv.concurrence ? ` (${Math.floor(kv.concurrence)} requêtes de ${Math.round(kv.contexte / 1024)}k)` : '') +
             (kv.rempli != null ? ` ; rempli à ${Math.round(kv.rempli * 100)} %` : '') : null],
           ['Utilisation', x.utilisation + ' %'], ['Température', x.temperature + ' °C', x.temperature > 83 ? 'etat-ko' : ''],
           ['Puissance', `${Math.round(x.puissance)} / ${Math.round(x.limite)} W`],
           // Une carte branchee en x4 (ou moins) ralentit nettement le partage du modele entre les 2 cartes
           ['PCIe', `Gen ${x.pcie_gen} x${x.pcie_largeur}` + (x.pcie_largeur < x.pcie_largeur_max ? ` (max x${x.pcie_largeur_max})` : '') +
             (x.pcie_largeur < 8 ? ' : liaison lente, vérifiez le slot' : ''), x.pcie_largeur < 8 ? 'etat-ko' : ''],
           ['Pilote', x.pilote]]);
    c.append(h, j, d); return c;
  }));
  const v = e.vllm, dm = v.demarrage;
  $('#titre-moteur').textContent = 'Moteur ' + (v.moteur === 'sglang' ? 'SGLang' : 'vLLM');
  afficherInstallation(e.installation);
  $('#demarrage-moteur').hidden = !dm;
  if (dm) {
    $('#jauge-moteur').style.width = Math.round(100 * ((dm.phase - 1) + (dm.pourcentage || 0) / 100) / dm.phases) + '%';
    $('#ligne-moteur').textContent = dm.erreur ? 'Erreur : ' + dm.erreur : dm.ligne;
    $('#ligne-moteur').className = dm.erreur ? 'etat-ko' : 'discret';
  }
  dl($('#vllm'), [
    ['État', v.pret ? 'Prêt' : (dm ? `Démarrage ${Math.max(dm.phase, 1)}/${dm.phases} : ${dm.libelle}` + (dm.pourcentage != null ? ` (${dm.pourcentage} %)` : '')
      : (v.service === 'active' ? 'Chargement du modèle…' : 'Arrêté (' + v.service + ')')),
      v.pret ? 'etat-ok' : (dm && dm.erreur ? 'etat-ko' : (v.service === 'active' || dm ? 'etat-att' : 'etat-ko'))],
    ['Version', v.version], ['Modèle', v.modele], ['Contexte', v.contexte ? v.contexte + ' tokens' : null],
    ['Requêtes', v.en_cours != null ? `${v.en_cours} en cours, ${v.en_attente} en attente` : null],
    ['Cache KV', v.cache_kv != null ? Math.round(v.cache_kv * 100) + ' %' : null]]);
  const s = e.systeme;
  if (!RAM_GO && s.ram_totale) { RAM_GO = Math.round(s.ram_totale / 1024 ** 3); if (CONFIG) optionsKvRam(CONFIG.vllm.VLLM_KV_RAM || 'non'); }
  dl($('#systeme'), [['Noyau', s.noyau], ['Allumé depuis', duree(s.uptime)],
    ['RAM', `${go(s.ram_totale - s.ram_dispo)} / ${go(s.ram_totale)}`], ['Swap', s.swap ? go(s.swap) : 'désactivé'],
    ['Disque libre', `${go(s.disque_libre)} / ${go(s.disque_total)}`],
    ['Options noyau', s.noyau_optimise ? 'actives' : 'inactives', s.noyau_optimise ? 'etat-ok' : ''],
    ['Profil tuned', s.tuned, s.tuned === 'inactif' ? '' : 'etat-ok'], ['Protections CPU', s.mitigations]]);
  const m = e.maj, dispo = m.disponibles;
  const lignesMaj = [['vLLM', m.vllm || 'pas encore vérifié'],
    ['Paquets Ubuntu', dispo ? (dispo.paquets.nombre ? dispo.paquets.nombre + ' à mettre à jour' : 'à jour') : 'non vérifié'],
    ...(dispo && dispo.paquets.sensibles && dispo.paquets.sensibles.length ? [['Noyau et pilote',
      dispo.paquets.sensibles.length + ' paquet(s) en attente : installés seulement d\'ici, avec un point de retour', 'etat-att']] : []),
    ['Pilote NVIDIA', dispo ? dispo.pilote.installe + (dispo.pilote.nouvelle_branche ? ' -> ' + dispo.pilote.disponible + ' disponible' : ' (à jour)') : null],
    ['Dernière recherche', dispo ? dispo.date : 'jamais']];
  dl($('#resume-maj'), lignesMaj);
  const o = dispo && dispo.outils;
  // « nouvelle » calcule par ia-maj-systeme (historique du depot) ; ancien fichier : simple comparaison
  const nouvelleOutils = x => !!x && (typeof x.nouvelle === 'boolean' ? x.nouvelle : x.disponible !== 'inconnue' && x.disponible !== x.installe);
  dl($('#etat-outils'), [['Installée', o ? o.installe : '?'],
    ['Publiée', o ? o.disponible + (nouvelleOutils(o) ? ' (nouvelle)' : '') : 'non vérifié', nouvelleOutils(o) ? 'etat-att' : '']]);
  $('#btn-outils-retour').hidden = !(o && o.precedent);
  dl($('#detail-maj'), [...lignesMaj, ['vLLM (nouvelle version)', dispo ? dispo.vllm : null]]);
  afficherRecette(e.recette); afficherInstantane(e.instantane); afficherAlertes(e.alertes);
  afficherTelechargements(e.telechargements); afficherOnduleur(e.onduleur);
  const sansModule = !!s.noyau_gpu && s.noyau_gpu.ok === false;
  $('#bandeau').hidden = !s.redemarrage && !sansModule;
  $('#btn-reparer-noyau').hidden = !sansModule; $('#btn-redemarrer').hidden = sansModule;
  $('#bandeau-texte').textContent = sansModule ? 'Ne redémarrez pas. ' + s.noyau_gpu.texte : 'Redémarrage nécessaire' + (s.raisons.length ? ' : ' + s.raisons.join(', ') : '') + '.';
  if (e.tache && e.tache.code === null && !suiviTache) suivreTache(e.tache.nom);
}

function afficherInstallation(i) {
  const c = $('#carte-installation'); c.hidden = !i; if (!i) return;
  const titres = {en_cours: 'Installation en cours', redemarrage: 'Installation : redémarrage de la machine',
    termine: 'Installation terminée', echec: "L'installation s'est arrêtée"};
  $('#titre-installation').textContent = `${titres[i.statut] || 'Installation'} (étape ${i.numero}/${i.total})`;
  $('#titre-installation').className = i.statut === 'echec' ? 'etat-ko' : (i.statut === 'termine' ? 'etat-ok' : '');
  $('#texte-installation').textContent = {
    en_cours: `${i.etape}. La console reste utilisable ; certaines fonctions n'apparaîtront qu'à la fin.`,
    redemarrage: "La machine redémarre pour activer le pilote NVIDIA ; l'installation reprendra toute seule. Rechargez cette page dans 2 à 3 minutes.",
    termine: 'Le modèle se charge : suivez son démarrage dans la carte « Moteur » ci-dessous.',
    echec: `Arrêt à l'étape « ${i.etape} ». Nouvel essai au prochain démarrage, ou : sudo /opt/ia-station/install.sh. Envoyez le rapport de diagnostic si cela se reproduit.`}[i.statut] || i.etape;
  $('#jauge-installation').style.width = Math.round(100 * (i.statut === 'termine' ? 1 : (i.numero - 1) / i.total)) + '%';
  $('#journal-installation').textContent = (i.journal || []).join('\n');
  $('#journal-installation').hidden = i.statut === 'termine';
}

function afficherRecette(r) {
  const liste = $('#points-recette');
  if (!r) { liste.replaceChildren(); return; }
  $('#bilan-recette').textContent = `Dernière recette le ${r.date} : ${r.ok} OK, ${r.attention} attention, ${r.echec} échec(s).`;
  $('#bilan-recette').className = r.echec ? 'etat-ko' : (r.attention ? 'etat-att' : 'etat-ok');
  liste.replaceChildren(...r.lignes.filter(l => l.statut === 'ECHEC' || l.statut === 'ATTENTION').map(l => {
    const li = document.createElement('li'); li.textContent = `${l.statut === 'ECHEC' ? 'Échec' : 'Attention'} : ${l.verification} - ${l.detail}`;
    li.className = l.statut === 'ECHEC' ? 'etat-ko' : 'etat-att'; return li; }));
}
function afficherInstantane(i) {
  const d = $('#etat-instantane'); if (!d) return;
  const existe = i && i.existe, attente = i && i.en_attente;
  if (!i || !i.possible) dl(d, [['État', 'indisponible (partition système hors LVM)', 'etat-ko']]);
  else if (attente) dl(d, [['État', 'retour en attente : redémarrez la machine', 'etat-att']]);
  else if (i.finalisation) dl(d, [['État', 'retour effectué, finalisation en arrière-plan (quelques minutes)', 'etat-ok']]);
  else if (existe) dl(d, [['Point de retour', i.libelle], ['Créé le', i.date], ['Noyau à ce moment', i.noyau],
    ['Rempli à', i.remplissage + ' %', i.remplissage >= 60 ? 'etat-att' : ''], ...(i.invalide ? [['État', 'plein, inutilisable', 'etat-ko']] : [])]);
  else dl(d, [['Point de retour', 'aucun'], ['Espace réservé', (i.reserve_go ?? '?') + ' Go']]);
  if (i && i.retour_effectue) d.append(...(() => { const dt = document.createElement('dt'), dd = document.createElement('dd');
    dt.textContent = 'Dernier retour'; dd.textContent = i.retour_effectue; return [dt, dd]; })());
  $('#btn-retour').hidden = !existe || i.invalide; $('#btn-valider').hidden = !existe; $('#btn-creer').hidden = !i || !i.possible || attente || i.finalisation;
}

// ---------------------------------------------------------------- taches
function suivreTache(titre) {
  $('#panneau-tache').hidden = false; $('#titre-tache').textContent = titre; $('#sortie-tache').textContent = '';
  positionTache = 0; clearInterval(suiviTache);
  const tour = async () => {
    let t; try { t = await api('/api/tache?depuis=' + positionTache); } catch { return; }
    if (!t.tache) return;
    const sortie = $('#sortie-tache'), enBas = sortie.scrollTop + sortie.clientHeight >= sortie.scrollHeight - 20;
    sortie.textContent += t.texte; positionTache = t.taille; if (enBas) sortie.scrollTop = sortie.scrollHeight;
    const st = $('#statut-tache');
    if (t.tache.code === null) { st.textContent = 'en cours'; st.className = 'pastille etat-att'; return; }
    st.textContent = t.tache.code === 0 ? 'terminé' : 'échec (code ' + t.tache.code + ')';
    st.className = 'pastille ' + (t.tache.code === 0 ? 'etat-ok' : 'etat-ko');
    clearInterval(suiviTache); suiviTache = null; $$('button').forEach(b => b.disabled = false);
    rafraichir(); chargerConfig();
  };
  suiviTache = setInterval(tour, 1000); tour();
}
$('#fermer-tache').onclick = () => $('#panneau-tache').hidden = true;
async function lancerTache(promesse) {
  try { const r = await promesse; if (r.message) message(r.message); if (r.tache) suivreTache(r.message.replace(/ : lancé\.$/, '')); }
  catch (err) { message(err.message, true); }
}
document.addEventListener('click', e => {
  const b = e.target.closest('[data-action]'); if (!b) return;
  if (b.dataset.confirmer && !confirm(b.dataset.confirmer)) return;
  lancerTache(api('/api/action', {nom: b.dataset.action}));
});

// ---------------------------------------------------------------- formulaires
const val = (f, n) => f.elements[n].type === 'checkbox' ? f.elements[n].checked : f.elements[n].value;
const ouiNon = b => b ? 'oui' : 'non';
async function chargerConfig() {
  try { CONFIG = await api('/api/config'); } catch { return; }
  const c = CONFIG, v = c.vllm, fv = $('#f-vllm');
  fv.modele.value = v.VLLM_MODELE || ''; fv.contexte.value = v.VLLM_MAX_LEN || 32768; fv.options.value = v.VLLM_ARGS_SUP || '';
  fv.kv.value = v.VLLM_KV_DTYPE || 'auto'; fv.gpu_mem.value = v.VLLM_GPU_MEM || 0.92;
  fv.max_seqs.value = v.VLLM_MAX_SEQS || ''; fv.max_batch.value = v.VLLM_MAX_BATCH_TOKENS || '';
  fv.speculatif.value = v.VLLM_SPECULATIF === 'oui' ? 'ngram' : (v.VLLM_SPECULATIF || 'non');
  fv.brouillon.value = v.VLLM_SPEC_BROUILLON || ''; fv.spec_tokens.value = v.VLLM_SPEC_TOKENS || 3;
  fv.repartition.value = v.VLLM_REPARTITION || 'tp'; fv.async.value = v.VLLM_ASYNC || 'auto';
  fv.moteur.value = v.VLLM_MOTEUR || 'vllm'; fv.options.value = (fv.moteur.value === 'sglang' ? v.SGLANG_ARGS_SUP : v.VLLM_ARGS_SUP) || '';
  majChampMoteur();
  optionsKvRam(v.VLLM_KV_RAM || 'non');
  majChampsAcceleration(); afficherMesures(c.mesures || []);
  $('#profils').replaceChildren(...c.profils.map(p => {
    const b = document.createElement('button'); b.type = 'button'; b.className = 'profil';
    b.classList.toggle('choisi', p.modele === v.VLLM_MODELE);
    const t = document.createElement('b'); t.textContent = ({rapide: 'Rapide', equilibre: 'Équilibre',
      'equilibre-4bits': 'Équilibre 4 bits', qualite: 'Qualité et images', code: 'Code'})[p.nom] || p.nom; const d = document.createElement('span'); d.textContent = p.description;
    b.append(t, d);
    b.onclick = () => { fv.modele.value = p.modele; fv.contexte.value = p.contexte; fv.kv.value = p.kv; fv.options.value = p.options;
      fv.brouillon.value = p.brouillon; fv.speculatif.value = p.speculatif;
      fv.spec_tokens.value = p.speculatif === 'dflash' ? 7 : 3; fv.moteur.value = 'vllm'; majChampMoteur();
      if (p.une_carte === 'non' && fv.repartition.value === 'dp') { fv.repartition.value = 'tp'; message('Ce modèle ne tient pas sur une carte : retour au modèle coupé sur les deux cartes.'); }
      majChampsAcceleration(p.une_carte);
      $$('.profil').forEach(x => x.classList.toggle('choisi', x === b)); };
    return b;
  }));
  const fs = $('#f-station'), s = c.station;
  fs.limite_w.value = s.IA_LIMITE_W || ''; fs.noyau_opti.checked = (s.IA_NOYAU_OPTI || 'oui') === 'oui';
  fs.swap_off.checked = (s.IA_SWAP || 'non') === 'non'; fs.alleger.checked = (s.IA_ALLEGER || 'oui') === 'oui';
  fs.tuned.value = s.IA_TUNED_PROFIL || 'accelerator-performance'; fs.mitigations_off.checked = s.IA_MITIGATIONS === 'non';
  const fm = $('#f-maj'); fm.maj_auto.checked = (v.VLLM_MAJ_AUTO || 'oui') === 'oui'; fm.maj_delai.value = v.VLLM_MAJ_DELAI_JOURS || 2;
  fm.maj_controle.checked = (v.VLLM_MAJ_CONTROLE || 'oui') === 'oui'; fm.maj_tolerance.value = v.VLLM_MAJ_TOLERANCE || 10;
  const fr = $('#f-routage'), ia = c.ia;
  const options = (sel, liste, vide) => sel.replaceChildren(...(vide ? [[ '', vide ]] : []).concat(liste.map(m => [m, m]))
    .map(([valeur, texte]) => { const o = document.createElement('option'); o.value = valeur; o.textContent = texte; return o; }));
  options($('#modele-cloud'), c.modeles_cloud); options($('#modele-juge'), c.modeles_cloud, 'Le même que le modèle cloud');
  fr.reflexion.checked = ia.IA_REFLEXION_LOCALE === 'oui'; fr.niveau_reflexion.value = ia.IA_NIVEAU_REFLEXION || 'high'; fr.juge.value = ia.IA_JUGE || 'local'; fr.seuil.value = ia.IA_SEUIL_JUGE || 3;
  fr.modele_cloud.value = ia.IA_MODELE_CLOUD || c.modeles_cloud[0]; fr.effort.value = ia.IA_EFFORT_CLOUD || 'medium';
  fr.modele_juge.value = ia.IA_MODELE_JUGE || '';
  afficherApi(c); afficherSecurite(c); afficherStats(c.stats); afficherInstalles(c.installes);
  afficherModeles(c.modeles); afficherArchive(c.archive); afficherStudio(c.studio); afficherSauvegardes(c.sauvegardes); afficherSsh(c.ssh);
  afficherRegler(c.regler); afficherDeux(c.deux_modeles, c.installes, c.sante); afficherImages(c.images); afficherServices(c); afficherWebui(c); afficherReseau(c.reseau); afficherMcp(c.mcp);
  afficherDiagnostics(c.diagnostics || []); afficherSauvAuto(c.sauvegarde_auto); afficherMateriel(c.materiel); afficherDisques(c.disques);
  afficherEvaluations(c.evaluations || []); afficherEnergie(c.regler && c.regler.energie); afficherLora(c.lora);
  afficherVpn(c.vpn, c.vpn_appareils || []); afficherCertificat(c.certificat); afficher2fa(c.deux_facteurs); afficherClaude(c.claude_distance); afficherWebhooks(c);
  $('#f-onduleur').delai.value = c.station.IA_ONDULEUR_DELAI || 5;
  $('#etat-cle').textContent = c.cloud.cle ? 'Clé configurée (' + c.cloud.cle + ').' : 'Aucune clé : le cloud est désactivé.';
}
async function aideLimite() {
  try { const e = await api('/api/etat'); const g = e.gpus[0];
    if (g) $('#aide-limite').textContent = `Entre ${Math.round(g.limite_min)} et ${Math.round(g.limite_max)} W (usine : ${Math.round(g.limite_usine)} W). ` +
      'Vers 450 W, une RTX 5090 garde l\'essentiel de ses performances en chauffant bien moins.'; } catch {}
}
function formulaire(id, chemin, construire) {
  $(id).addEventListener('submit', e => { e.preventDefault(); lancerTache(api(chemin, construire(e.target))); });
}
formulaire('#f-vllm', '/api/config/vllm', f => ({modele: val(f, 'modele'), contexte: val(f, 'contexte'), options: val(f, 'options'),
  kv: val(f, 'kv'), gpu_mem: val(f, 'gpu_mem'), max_seqs: val(f, 'max_seqs'), max_batch: val(f, 'max_batch'),
  speculatif: val(f, 'speculatif'), brouillon: val(f, 'brouillon'), spec_tokens: val(f, 'spec_tokens'),
  repartition: val(f, 'repartition'), async: val(f, 'async'), kv_ram: val(f, 'kv_ram'), moteur: val(f, 'moteur')}));
function majChampMoteur() {
  const f = $('#f-vllm'), sg = f.moteur.value === 'sglang';
  $('#libelle-options').textContent = sg ? 'Options SGLang avancées' : 'Options vLLM avancées';
  f.options.placeholder = sg ? 'ex. --reasoning-parser qwen3' : 'ex. --reasoning-parser qwen3';
  $('#champ-async').hidden = sg;   // propre a vLLM
}
$('#f-vllm').moteur.onchange = () => { const f = $('#f-vllm'), v = (CONFIG && CONFIG.vllm) || {};
  f.options.value = (f.moteur.value === 'sglang' ? v.SGLANG_ARGS_SUP : v.VLLM_ARGS_SUP) || ''; majChampMoteur(); };
let RAM_GO = 0;
function optionsKvRam(actuel) {
  const sel = $('#kv-ram'), auto = RAM_GO ? Math.max(0, Math.min(Math.floor(RAM_GO / 2), RAM_GO - 24)) : null;
  const tailles = [16, 32, 48, 64, 96, 128, 192, 256, 384, 512].filter(t => !RAM_GO || t <= RAM_GO - 16);
  if (/^\d+$/.test(actuel) && !tailles.includes(+actuel)) tailles.push(+actuel);
  sel.replaceChildren(...[['non', 'Désactivé'], ['auto', 'Automatique' + (auto == null ? '' : (auto >= 4 ? ` (${auto} Go)` : ' (inactif : trop peu de mémoire vive)'))],
    ...tailles.sort((a, b) => a - b).map(t => [String(t), t + ' Go'])].map(([v, t]) => {
      const o = document.createElement('option'); o.value = v; o.textContent = t; return o; }));
  sel.value = actuel;
  if (RAM_GO) $('#aide-kv-ram').textContent = `Mémoire vive de la machine : ${RAM_GO} Go. ` +
    'Les contextes qui ne tiennent plus dans les cartes y sont gardés au lieu d\'être recalculés : les longues conversations et les documents relus répondent bien plus vite.';
}
function majChampsAcceleration(uneCarte) {
  const f = $('#f-vllm');
  $('#champ-brouillon').hidden = !['eagle3', 'dflash'].includes(f.speculatif.value);
  if (uneCarte === 'serre' && f.repartition.value === 'dp')
    message('Une copie par carte : ce modèle tient de justesse, gardez le cache KV en FP8.');
}
$('#f-vllm').speculatif.addEventListener('change', () => majChampsAcceleration());
$('#f-vllm').repartition.addEventListener('change', () => majChampsAcceleration());
function afficherMesures(liste) {
  const zone = $('#mesures');
  if (!liste.length) { zone.innerHTML = '<p class="discret">Aucune mesure pour l\'instant.</p>'; return; }
  const t = document.createElement('table'); t.className = 'mesures';
  const entete = ['Date', 'Moteur', 'Modèle', 'Répartition', 'Spéculatif', 'Async', '1 requête', '16 en parallèle'];
  t.innerHTML = '<thead><tr>' + entete.map(h => `<th>${h}</th>`).join('') + '</tr></thead>';
  const corps = document.createElement('tbody');
  const meilleur = Math.max(...liste.map(m => parseFloat(m.un_flux) || 0));
  liste.forEach(m => {
    const tr = document.createElement('tr');
    [m.date, m.moteur === 'sglang' ? 'SGLang' : 'vLLM', m.modele.split('/').pop(), m.repartition === 'dp' ? 'une copie par carte' : 'coupé sur 2 cartes',
     m.speculatif, m.async, m.un_flux + ' tok/s', m.paralleles + ' tok/s'].forEach((v, i) => {
      const td = document.createElement('td'); td.textContent = v;
      if (i === 6 && parseFloat(m.un_flux) === meilleur) td.className = 'etat-ok';
      tr.append(td); });
    corps.append(tr);
  });
  t.append(corps); zone.replaceChildren(t);
}
formulaire('#f-station', '/api/config/station', f => ({limite_w: val(f, 'limite_w'), noyau_opti: ouiNon(val(f, 'noyau_opti')),
  swap: ouiNon(!val(f, 'swap_off')), alleger: ouiNon(val(f, 'alleger')), tuned: val(f, 'tuned'),
  mitigations: ouiNon(!val(f, 'mitigations_off'))}));
formulaire('#f-maj', '/api/config/maj', f => ({maj_auto: ouiNon(val(f, 'maj_auto')), maj_delai: val(f, 'maj_delai'),
  maj_controle: ouiNon(val(f, 'maj_controle')), maj_tolerance: val(f, 'maj_tolerance')}));
formulaire('#f-routage', '/api/config/routage', f => ({reflexion: ouiNon(val(f, 'reflexion')), niveau_reflexion: val(f, 'niveau_reflexion'), juge: val(f, 'juge'), seuil: val(f, 'seuil'),
  modele_cloud: val(f, 'modele_cloud'), effort: val(f, 'effort'), modele_juge: val(f, 'modele_juge')}));
$('#f-cloud').addEventListener('submit', async e => { e.preventDefault();
  try { message((await api('/api/config/cloud', {cle: e.target.cle.value})).message); e.target.reset(); chargerConfig(); } catch (err) { message(err.message, true); } });
$('#suppr-cle').onclick = async () => { if (!confirm('Supprimer la clé API ?')) return;
  try { message((await api('/api/config/cloud', {cle: ''})).message); chargerConfig(); } catch (err) { message(err.message, true); } };

function afficherApi(c) {
  const s = c.station, fa = $('#f-api');
  fa.active.checked = (s.IA_API || 'oui') === 'oui'; fa.port.value = s.IA_API_PORT || 443; fa.http.checked = s.IA_API_HTTP === 'oui';
  const port = (s.IA_API_PORT || '443') === '443' ? '' : ':' + s.IA_API_PORT;
  const url = `https://${location.hostname}${port}/v1`;
  $('#url-api').textContent = url;
  $('#exemple-curl').textContent = `curl --cacert ia-station.crt ${url}/chat/completions \\
  -H "Authorization: Bearer VOTRE_CLE" -H "Content-Type: application/json" \\
  -d '{"model": "local", "messages": [{"role": "user", "content": "Bonjour"}]}'`;
  $('#exemple-python').textContent = `import httpx
from openai import OpenAI

client = OpenAI(base_url="${url}", api_key="VOTRE_CLE",
                http_client=httpx.Client(verify="ia-station.crt"))
reponse = client.chat.completions.create(
    model="local", messages=[{"role": "user", "content": "Bonjour"}])
print(reponse.choices[0].message.content)`;
  const liste = $('#liste-cles');
  if (!c.api.cles.length) { liste.innerHTML = '<p class="discret">Aucune clé : l\'API refuse toutes les requêtes.</p>'; return; }
  liste.replaceChildren(...c.api.cles.map(k => {
    const ligne = document.createElement('div'); ligne.className = 'cle';
    const info = document.createElement('span'); info.textContent = `${k.nom} · ${k.debut} · créée le ${k.date}`;
    const det = document.createElement('small'); det.style.display = 'block';
    const u = k.usage;
    det.textContent = (k.expiree ? `expirée le ${k.expire}` : (k.expire ? `expire le ${k.expire}` : 'n\'expire pas')) +
      (u ? ` · ${u.jour} requête(s) sur 24 h, ${u.mois} sur 30 jours, dernière le ${u.derniere.replace('T', ' ').slice(0, 16)}` +
           (u.limitees ? ` · ${u.limitees} refusée(s) par la limite` : '') : ' · pas encore utilisée');
    if (k.expiree) det.className = 'etat-ko';
    const tk = k.tokens, nb = n => Number(n || 0).toLocaleString('fr-FR');
    const quotas = document.createElement('small'); quotas.style.display = 'block';
    quotas.textContent = `Tokens : ${nb(tk && tk.jour.tokens)} aujourd'hui` + (k.quota_jour ? ` / ${nb(k.quota_jour)}` : '') +
      ` · ${nb(tk && tk.mois.tokens)} ce mois` + (k.quota_mois ? ` / ${nb(k.quota_mois)}` : '') +
      (k.quota_jour || k.quota_mois ? '' : ' · sans quota');
    if ((k.quota_jour && tk && tk.jour.tokens >= k.quota_jour) || (k.quota_mois && tk && tk.mois.tokens >= k.quota_mois)) {
      quotas.className = 'etat-ko'; quotas.textContent += ' · quota atteint : requêtes refusées'; }
    info.append(det, quotas);
    const lim = document.createElement('select'); lim.className = 'petit'; lim.style.width = 'auto'; lim.style.margin = '0';
    for (const [v, t] of [['illimitee', 'Sans limite'], ['rapide', '600/min'], ['normale', '60/min'], ['lente', '10/min']]) {
      const o = document.createElement('option'); o.value = v; o.textContent = t; o.selected = k.limite === v; lim.append(o); }
    lim.onchange = async () => { try { message((await api('/api/api/cle-modifier', {nom: k.nom, limite: lim.value})).message); chargerConfig(); }
      catch (err) { message(err.message, true); chargerConfig(); } };
    const b = document.createElement('button'); b.type = 'button'; b.className = 'danger petit'; b.textContent = 'Révoquer';
    b.onclick = async () => { if (!confirm(`Révoquer la clé « ${k.nom} » ? Les outils qui l'utilisent n'auront plus accès.`)) return;
      try { message((await api('/api/api/cle-supprimer', {nom: k.nom})).message); chargerConfig(); } catch (err) { message(err.message, true); } };
    const actions = document.createElement('div'); actions.className = 'boutons'; actions.style.marginTop = '0';
    if (k.expiree) { const p = document.createElement('button'); p.type = 'button'; p.className = 'petit'; p.textContent = 'Prolonger de 30 jours';
      p.onclick = async () => { try { message((await api('/api/api/cle-modifier', {nom: k.nom, expire: 30})).message); chargerConfig(); }
        catch (err) { message(err.message, true); } }; actions.append(p); }
    const q = document.createElement('button'); q.type = 'button'; q.className = 'petit'; q.textContent = 'Quotas…';
    q.onclick = async () => {
      const j = prompt(`Tokens par jour pour « ${k.nom} » (vide : sans quota)`, k.quota_jour || ''); if (j === null) return;
      const m = prompt(`Tokens par mois pour « ${k.nom} » (vide : sans quota)`, k.quota_mois || ''); if (m === null) return;
      try { message((await api('/api/api/cle-modifier', {nom: k.nom, quota_jour: j, quota_mois: m})).message); chargerConfig(); }
      catch (err) { message(err.message, true); } };
    actions.append(q, lim, b); ligne.append(info, actions); return ligne;
  }));
}
$('#f-api').addEventListener('submit', async e => { e.preventDefault(); const f = e.target;
  try { message((await api('/api/config/api', {active: ouiNon(f.active.checked), port: f.port.value, http: ouiNon(f.http.checked)})).message); chargerConfig(); }
  catch (err) { message(err.message, true); } });
$('#f-cle').addEventListener('submit', async e => { e.preventDefault();
  try { const r = await api('/api/api/cle-creer', {nom: e.target.nom.value, limite: e.target.limite.value, expire: e.target.expire.value,
      quota_jour: e.target.quota_jour.value, quota_mois: e.target.quota_mois.value});
    $('#texte-nouvelle-cle').textContent = r.cle; $('#nouvelle-cle').hidden = false; e.target.reset(); message(r.message); chargerConfig(); }
  catch (err) { message(err.message, true); } });
$('#regen-cert').onclick = async () => { if (!confirm('Régénérer le certificat ? Les clients devront récupérer le nouveau fichier ia-station.crt.')) return;
  try { message((await api('/api/api/certificat', {})).message); } catch (err) { message(err.message, true); } };

// ---------------------------------------------------------------- securite et alertes
function elementListe(texte, cls) { const li = document.createElement('li'); li.textContent = texte; if (cls) li.className = cls; return li; }
function afficherAlertes(a) {
  if (!a) return;
  const canaux = (CONFIG && CONFIG.alertes) ? ['ntfy', 'telegram', 'e-mail'].filter(k =>
    ({ntfy: CONFIG.alertes.IA_ALERTES_NTFY_SUJET, telegram: CONFIG.alertes.IA_ALERTES_TELEGRAM_JETON && CONFIG.alertes.IA_ALERTES_TELEGRAM_CHAT,
      'e-mail': CONFIG.alertes.IA_ALERTES_SMTP_SERVEUR && CONFIG.alertes.IA_ALERTES_SMTP_A})[k]) : [];
  dl($('#etat-alertes'), [
    ['Canaux', canaux.length ? canaux.join(', ') : 'aucun : vous ne serez pas prévenu', canaux.length ? 'etat-ok' : 'etat-att'],
    ['Surveillance', a.verifie_il_y_a == null ? 'pas encore lancée' : (a.verifie_il_y_a < 600 ? 'active' : 'arrêtée depuis ' + duree(a.verifie_il_y_a)),
      a.verifie_il_y_a != null && a.verifie_il_y_a < 600 ? 'etat-ok' : 'etat-att'],
    ['Problèmes en cours', a.problemes.length ? a.problemes.length : 'aucun', a.problemes.length ? 'etat-ko' : 'etat-ok']]);
  $('#problemes-alertes').replaceChildren(...a.problemes.map(p => elementListe(
    `${p.titre} (depuis ${p.depuis}${p.signale ? '' : ', en observation'}) : ${p.texte}`, p.gravite === 'info' ? 'etat-att' : 'etat-ko')));
  $('#historique-alertes').replaceChildren(...(a.historique.length ? a.historique.map(h => {
    const echecs = Object.entries(h.resultats || {}).filter(([, r]) => r !== 'ok');
    return elementListe(`${h.date} : ${h.titre}` + (echecs.length ? ` (échec de l'envoi : ${echecs.map(([c, r]) => c + ' : ' + r).join(' ; ')})` : ''),
      echecs.length ? 'etat-ko' : (h.gravite === 'retour' ? 'etat-ok' : ''));
  }) : [elementListe('aucune')]));
}
function afficherSecurite(c) {
  const p = c.parefeu, f = $('#f-parefeu');
  if (p) {
    dl($('#etat-parefeu'), [
      ['État', p.actif ? 'actif' : (p.souhaite ? 'inactif alors qu\'il devrait l\'être' : 'désactivé'), p.actif ? 'etat-ok' : (p.souhaite ? 'etat-ko' : 'etat-att')],
      ['Réseaux autorisés', ({local: 'réseaux privés', tout: 'tout le monde'})[p.reseaux] || p.reseaux],
      ['Ports ouverts à ces réseaux', p.ports], ...(p.api_partout && p.ports_api ? [['API ouverte à tous', 'port ' + p.ports_api]] : []),
      ['Connexions refusées', p.actif ? String(p.refuses) + (p.ssh_freines ? ` (dont ${p.ssh_freines} essais SSH freinés)` : '') : '-']]);
    f.active.checked = p.souhaite; f.api_partout.checked = p.api_partout;
    f.mode.value = ['local', 'tout'].includes(p.reseaux) ? p.reseaux : 'liste';
    f.reseaux.value = ['local', 'tout'].includes(p.reseaux) ? '' : p.reseaux;
  } else dl($('#etat-parefeu'), [['État', 'indisponible (ia-parefeu absent)', 'etat-ko']]);
  $('#aide-client').textContent = `Votre adresse actuelle : ${c.client}. Elle doit rester autorisée, sinon le réglage est refusé.`;
  majChampReseaux();
  const a = c.alertes || {}, fa = $('#f-alertes');
  fa.ntfy_sujet.value = a.IA_ALERTES_NTFY_SUJET || ''; fa.ntfy_serveur.value = a.IA_ALERTES_NTFY_SERVEUR || 'https://ntfy.sh';
  fa.telegram_chat.value = a.IA_ALERTES_TELEGRAM_CHAT || '';
  fa.smtp_serveur.value = a.IA_ALERTES_SMTP_SERVEUR || ''; fa.smtp_port.value = a.IA_ALERTES_SMTP_PORT || 587;
  fa.smtp_utilisateur.value = a.IA_ALERTES_SMTP_UTILISATEUR || ''; fa.smtp_de.value = a.IA_ALERTES_SMTP_DE || '';
  fa.smtp_a.value = a.IA_ALERTES_SMTP_A || ''; fa.temp_max.value = a.IA_ALERTES_TEMP_MAX || 85; fa.disque_min.value = a.IA_ALERTES_DISQUE_MIN || 10;
  fa.rapport_rag.checked = a.IA_RAPPORT_RAG === 'oui'; fa.rapport_rag_a.value = a.IA_RAPPORT_RAG_A || '';
  fa.rapport.checked = (a.IA_RAPPORT_HEBDO || 'oui') === 'oui'; fa.prix_kwh.value = (a.IA_RAPPORT_PRIX_KWH || '').replace('.', ',');
  for (const [champ, cle] of [['ntfy_jeton', 'IA_ALERTES_NTFY_JETON'], ['telegram_jeton', 'IA_ALERTES_TELEGRAM_JETON'], ['smtp_mdp', 'IA_ALERTES_SMTP_MDP']]) {
    fa[champ].value = ''; fa[champ].placeholder = a[cle] ? 'enregistré (laisser vide pour le garder)' : '';
    const etat = $('#etat-' + champ); etat.replaceChildren();
    if (a[cle]) { const l = document.createElement('label'); l.className = 'case'; l.style.margin = '4px 0 0';
      const cb = document.createElement('input'); cb.type = 'checkbox'; cb.name = 'effacer_' + champ;
      l.append(cb, document.createTextNode(' effacer la valeur enregistrée')); etat.append(l); }
  }
}
// ---------------------------------------------------------------- gestion des modeles
const go1 = o => (o / 1e9).toLocaleString('fr-FR', {maximumFractionDigits: 1}) + ' Go';
let etatsTelech = {}, vitesses = {};
function appelModele(chemin, depot, confirmation) {
  if (confirmation && !confirm(confirmation)) return;
  api(chemin, {depot}).then(r => { message(r.message); chargerConfig(); rafraichir(); }).catch(err => message(err.message, true));
}
function afficherTelechargements(liste) {
  const zone = $('#telechargements'); if (!zone) return;
  liste = (liste || []).filter(t => t.etat !== 'termine' || Date.now() / 1000 - (t.maj || 0) < 60);
  let fini = false;
  zone.replaceChildren(...liste.map(t => {
    const avant = etatsTelech[t.depot];
    if (avant && avant.etat === 'en_cours' && t.etat !== 'en_cours') fini = true;
    if (avant && t.etat === 'en_cours' && t.maj > avant.maj) vitesses[t.depot] = Math.max(0, (t.recu - avant.recu) / (t.maj - avant.maj));
    etatsTelech[t.depot] = t;
    const pct = t.total ? Math.min(100, 100 * (t.recu || 0) / t.total) : 0;
    const bloc = document.createElement('div'); bloc.className = 'progression';
    const titre = document.createElement('strong'); titre.textContent = t.depot;
    const j = document.createElement('div'); j.className = 'jauge'; j.innerHTML = '<i></i>'; j.firstChild.style.width = pct + '%';
    const info = document.createElement('small'); const v = vitesses[t.depot];
    info.textContent = ({en_cours: 'Téléchargement', termine: 'Terminé', echec: 'Échec', annule: 'Arrêté'})[t.etat] +
      ` : ${go1(t.recu || 0)} sur ${go1(t.total || 0)} (${Math.floor(pct)} %)` +
      (t.etat === 'en_cours' && v ? ` · ${(v / 1e6).toFixed(0)} Mo/s · reste environ ${Math.ceil((t.total - t.recu) / v / 60)} min` : '') +
      (t.message ? ' · ' + t.message : '');
    info.className = t.etat === 'echec' ? 'etat-ko' : (t.etat === 'termine' ? 'etat-ok' : '');
    const boutons = document.createElement('div'); boutons.className = 'boutons';
    const b = document.createElement('button'); b.type = 'button'; b.className = 'petit';
    if (t.etat === 'en_cours') { b.textContent = 'Arrêter'; b.onclick = () => appelModele('/api/modeles/annuler', t.depot); }
    else if (t.etat !== 'termine') { b.textContent = 'Reprendre'; b.onclick = () => appelModele('/api/modeles/telecharger', t.depot); }
    else b.hidden = true;
    boutons.append(b); bloc.append(titre, j, info, boutons); return bloc;
  }));
  if (fini) chargerConfig();
}
function afficherModeles(m) {
  if (!m) { $('#disque-modeles').innerHTML = '<p class="etat-ko">Inventaire indisponible.</p>'; return; }
  const d = m.disque, pct = d.total ? 100 * (1 - d.libre / d.total) : 0;
  $('#disque-modeles').innerHTML = '';
  const j = document.createElement('div'); j.className = 'jauge'; j.innerHTML = '<i></i>'; j.firstChild.style.width = pct + '%';
  const t = document.createElement('small'); t.textContent = `Disque : ${go1(d.libre)} libres sur ${go1(d.total)}.`;
  $('#disque-modeles').append(j, t);
  if (m.point_de_retour) { const a = document.createElement('p'); a.className = 'etat-att';
    a.textContent = 'Un point de retour système existe : un gros téléchargement le remplit (il est supprimé s\'il dépasse 80 %). Validez la mise à jour avant si possible.';
    $('#disque-modeles').append(a); }
  $('#modeles-machine').replaceChildren(...(m.modeles.length ? m.modeles.map(x => {
    const l = document.createElement('div'); l.className = 'ligne-modele';
    const n = document.createElement('span'); n.textContent = x.depot;
    const i = document.createElement('small');
    i.textContent = `${go1(x.octets)} · ${x.nature}` + (x.en_service ? ' · en service' : '') + (x.telechargement ? ' · téléchargement en cours' : (!x.complet ? ' · incomplet' : ''));
    i.className = x.en_service ? 'etat-ok' : (!x.complet && !x.telechargement ? 'etat-att' : '');
    n.append(i);
    const b = document.createElement('button'); b.type = 'button'; b.className = 'danger petit'; b.textContent = 'Supprimer';
    b.disabled = x.en_service || x.telechargement; b.title = x.en_service ? 'Modèle en service : choisissez-en d\'abord un autre' : '';
    b.onclick = () => appelModele('/api/modeles/supprimer', x.depot, `Supprimer ${x.depot} (${go1(x.octets)}) du disque ?`);
    l.append(n, b); return l;
  }) : [Object.assign(document.createElement('p'), {className: 'discret', textContent: 'Aucun modèle téléchargé.'})]));
  $('#catalogue').replaceChildren(...m.catalogue.map(c => {
    const b = document.createElement('button'); b.type = 'button'; b.className = 'profil';
    const t = document.createElement('b'); t.textContent = c.depot.split('/')[1];
    const desc = document.createElement('span'); desc.textContent = c.description;
    const det = document.createElement('span'); det.className = 'details';
    const place = c.taille_go * 1e9 + 10e9 <= d.libre;
    det.textContent = `${c.categorie} · ${c.taille_go.toLocaleString('fr-FR')} Go · ` + (c.installe ? 'installé' : (place ? 'télécharger' : 'place insuffisante'));
    if (c.installe) det.classList.add('applique');
    b.disabled = c.installe || !place; b.title = c.depot;
    b.onclick = () => appelModele('/api/modeles/telecharger', c.depot, `Télécharger ${c.depot} (${c.taille_go.toLocaleString('fr-FR')} Go) ?`);
    b.append(t, desc, det); return b;
  }));
  $('#etat-jeton').textContent = m.jeton_hf ? `Jeton Hugging Face enregistré${CONFIG.hf_compte ? ' (compte « ' + CONFIG.hf_compte + ' »)' : ''}.`
    : 'Aucun jeton : modèles publics seulement, téléchargements limités en débit.';
  $('#suppr-jeton').hidden = !m.jeton_hf;
}
$('#f-depot').addEventListener('submit', e => { e.preventDefault(); appelModele('/api/modeles/telecharger', e.target.depot.value.trim()); e.target.reset(); });
$('#suppr-jeton').onclick = async () => { if (!confirm('Supprimer le jeton Hugging Face ?')) return;
  try { message((await api('/api/modeles/jeton', {jeton: ''})).message); chargerConfig(); } catch (err) { message(err.message, true); } };
$('#f-jeton').addEventListener('submit', async e => { e.preventDefault(); if (!e.target.jeton.value.trim()) return;
  try { message((await api('/api/modeles/jeton', {jeton: e.target.jeton.value})).message); e.target.reset(); chargerConfig(); }
  catch (err) { message(err.message, true); } });

// ---------------------------------------------------------------- disque d'archives USB
function afficherArchive(x) {
  const zone = $('#archive');
  const el = (tag, cls, texte) => { const e = document.createElement(tag); if (cls) e.className = cls; if (texte != null) e.textContent = texte; return e; };
  if (!x) { zone.replaceChildren(el('p', 'etat-ko', 'État du disque d\'archives indisponible.')); return; }
  const a = x.archive, blocs = [];
  if (a.erreur) blocs.push(el('p', 'etat-att', a.erreur));
  const ligne = (texte, detail, boutons, cls) => {
    const l = el('div', 'ligne-modele'); const n = el('span', '', texte); const i = el('small', cls || '', detail); n.append(i);
    l.append(n, ...boutons); return l;
  };
  const bouton = (texte, cls, actif, corps, question, titre) => {
    const b = el('button', cls, texte); b.type = 'button'; b.disabled = !actif; if (titre) b.title = titre;
    b.onclick = () => { if (question && !confirm(question)) return; lancerTache(api('/api/archive', corps)); }; return b;
  };
  if (a.monte) {
    const j = el('div', 'jauge'); j.innerHTML = '<i></i>'; j.firstChild.style.width = (a.total ? 100 * (1 - a.libre / a.total) : 0) + '%';
    blocs.push(el('h3', '', 'Sur le disque d\'archives'), j, el('small', '', `${go1(a.libre)} libres sur ${go1(a.total)}.`));
    blocs.push(...(a.modeles.length ? a.modeles.map(m => ligne(m.depot,
      `${go1(m.octets)}` + (m.inutilisable ? ' · copie INUTILISABLE (poids absents) : à supprimer, modèle à retélécharger' : m.complet ? '' : ' · copie interrompue') + (m.sur_machine ? ' · aussi sur la machine' : ''),
      [bouton('Ramener', 'petit', m.complet && !m.sur_machine, {action: 'ramener', depot: m.depot},
              `Recopier ${m.depot} (${go1(m.octets)}) sur la machine ? (la copie d'archives est gardée)`,
              m.sur_machine ? 'Déjà sur la machine' : ''),
       bouton('Supprimer', 'danger petit', true, {action: 'supprimer', depot: m.depot},
              `Supprimer la copie d'archives de ${m.depot} ?` + (m.sur_machine ? '' : ' Ce modèle n\'est plus sur la machine : il faudra le retélécharger.'))],
      m.inutilisable ? 'etat-ko' : m.complet ? '' : 'etat-att')) : [el('p', 'discret', 'Aucun modèle rangé.')]));
    blocs.push(el('h3', '', 'Sur la machine'));
    blocs.push(...x.machine.map(m => ligne(m.depot, `${go1(m.octets)}` + (m.en_service ? ' · en service' : '') + (m.archive ? ' · copie sur le disque d\'archives' : ''),
      [bouton(m.archive ? 'Ranger (immédiat)' : 'Ranger', 'petit', !m.en_service && !m.telechargement && m.complet,
              {action: 'ranger', depot: m.depot},
              `Ranger ${m.depot} sur le disque d'archives ? Il sera supprimé de la machine après vérification de la copie (${go1(m.octets)} libérés).`,
              m.en_service ? 'Modèle en service : choisissez-en d\'abord un autre' : '')],
      m.en_service ? 'etat-ok' : '')));
    const ej = el('div', 'boutons serre'); ej.append(bouton('Éjecter le disque', '', true, {action: 'ejecter'}, null)); blocs.push(ej);
  } else if (a.present) {
    blocs.push(el('p', 'etat-att', 'Disque d\'archives branché mais pas monté.'));
  }
  const libres = x.disques_usb.filter(d => !d.archive);
  if (!a.present && !libres.length) blocs.push(el('p', 'discret', 'Aucun disque USB branché. Branchez un disque (de préférence un SSD USB 3), puis rechargez la page.'));
  if (libres.length) {
    blocs.push(el('h3', '', a.present ? 'Autres disques USB' : 'Disques USB branchés'));
    for (const d of libres) {
      const parts = d.partitions.map(p => `${p.nom} ${go1(p.taille)} ${p.type || 'vide'}${p.etiquette ? ' « ' + p.etiquette + ' »' : ''}`).join(', ') || 'aucune partition';
      const b = el('button', 'danger petit', 'Effacer et préparer'); b.type = 'button';
      b.disabled = d.montages.length > 0; if (d.montages.length) b.title = `Monté sur ${d.montages.join(', ')} : démontez-le d'abord`;
      b.onclick = () => {
        const code = prompt(`ATTENTION : tout le contenu de ${d.modele} (${go1(d.taille)}, /dev/${d.nom}) sera DÉFINITIVEMENT effacé.\n` +
                            `Partitions actuelles : ${parts}.\n\nPour confirmer, tapez le code ${d.code} :`);
        if (code == null) return;
        if (code.trim().toUpperCase() !== d.code) { message('Code incorrect : rien n\'est effacé.', true); return; }
        lancerTache(api('/api/archive', {action: 'preparer', disque: d.nom, code: code.trim()}));
      };
      blocs.push(ligne(`${d.modele} · ${go1(d.taille)}`, `/dev/${d.nom} · ${parts}` + (d.serie ? ` · n° ${d.serie}` : ''), [b]));
    }
    blocs.push(el('small', 'discret', 'La préparation efface tout le disque et crée une partition unique « IA-ARCHIVE » (ext4, lisible sous Linux). Seuls les disques USB sont proposés.'));
  }
  zone.replaceChildren(...blocs);
}

function afficherStudio(x) {
  const zone = $('#studio');
  const el = (tag, cls, texte) => { const e = document.createElement(tag); if (cls) e.className = cls; if (texte != null) e.textContent = texte; return e; };
  if (!x) { zone.replaceChildren(el('p', 'etat-ko', 'État du studio indisponible.')); return; }
  const blocs = [];
  const bouton = (texte, cls, actif, corps, question, titre) => {
    const b = el('button', cls, texte); b.type = 'button'; b.disabled = !actif; if (titre) b.title = titre;
    b.onclick = () => { if (question && !confirm(question)) return; lancerTache(api('/api/studio', corps)); }; return b;
  };
  const choisi = x.modeles[x.modele];
  if (x.actif) {
    blocs.push(el('p', x.pret ? 'etat-ok' : 'etat-att', `Séance en cours : ${choisi.nom}, mode « ${x.mode === 'vitesse' ? 'Vitesse' : 'Qualité'} » — `
      + (x.pret ? `prêt : dans Open WebUI, choisissez le modèle « Studio images : ${choisi.nom} ».` : 'chargement…') + ' Le modèle de texte est arrêté.'));
    const b = el('div', 'boutons serre');
    b.append(bouton('Terminer la séance', 'danger', true, {action: 'arreter'}, 'Terminer la séance de studio ? Le modèle de texte redémarre (quelques minutes).'));
    blocs.push(b);
    zone.replaceChildren(...blocs); return;
  }
  if (x.cartes < 2) { zone.replaceChildren(el('p', 'discret', 'Il faut deux cartes graphiques.')); return; }
  const choix = el('div', 'boutons serre');
  const selModele = el('select'); selModele.setAttribute('aria-label', 'Modèle du studio');
  for (const [n, m] of Object.entries(x.modeles)) { const o = el('option', '', `${m.nom} (${m.retouche ? 'retouche' : 'création'})` + (m.installe ? '' : ' — à télécharger')); o.value = n; o.selected = n === x.modele; selModele.append(o); }
  const selMode = el('select'); selMode.setAttribute('aria-label', 'Mode du studio');
  for (const [n, t] of [['qualite', 'Qualité : modèle coupé en deux, pleine qualité'], ['vitesse', 'Vitesse : FP8, une copie par carte (expérimental)']]) {
    const o = el('option', '', t); o.value = n; o.selected = n === x.mode; selMode.append(o); }
  choix.append(selModele, selMode); blocs.push(choix);
  const m = () => x.modeles[selModele.value];
  const pretAPartir = () => x.image_presente && m().installe;
  const info = el('p'); const actions = el('div', 'boutons serre');
  const maj = () => {
    const manque = [];
    if (!x.image_presente) manque.push('vLLM-Omni (12,2 Go)');
    if (!m().installe) manque.push(`${m().nom} (${m().taille_go.toLocaleString('fr-FR')} Go)`);
    info.className = pretAPartir() ? 'etat-ok' : 'etat-att';
    info.textContent = pretAPartir() ? 'Prêt à démarrer.' : `À télécharger : ${manque.join(' et ')}. Disque : ${go1(x.libre)} libres.`
      + (selModele.value === x.modele && x.conseil ? ' ' + x.conseil : '');
    actions.replaceChildren(
      bouton('Télécharger', '', !pretAPartir(), {action: 'preparer', modele: selModele.value},
             'Télécharger ce qui manque pour le studio ? Rien n\'est arrêté pendant le téléchargement.'),
      bouton('Démarrer la séance', '', pretAPartir() && !x.deux_modeles, {action: 'demarrer', modele: selModele.value, mode: selMode.value},
             'Démarrer le studio ? Le modèle de texte est arrêté pendant toute la séance (les discussions ne répondent plus).',
             x.deux_modeles ? 'Désactivez d\'abord le mode « deux modèles »' : ''));
  };
  selModele.onchange = maj; selMode.onchange = maj; maj();
  blocs.push(info, actions);
  if (x.besoin_carte_mio) blocs.push(el('small', 'discret', `Mémoire estimée par carte (mode actuel) : ${(x.besoin_carte_mio / 1024).toFixed(1).replace('.', ',')} Gio sur ${(x.carte_mio / 1024).toFixed(1).replace('.', ',')}. Si la place manque, les services des documents sont arrêtés pendant la séance.`));
  zone.replaceChildren(...blocs);
}

// ---------------------------------------------------------------- ssh et onduleur
function afficherSsh(x) {
  if (!x) { dl($('#etat-ssh'), [['État', 'indisponible', 'etat-ko']]); return; }
  dl($('#etat-ssh'), [
    ['Protection', x.protection ? 'active' : 'non appliquée', x.protection ? 'etat-ok' : 'etat-att'],
    ['Connexion', x.cles_seulement ? 'par clé uniquement' : 'mot de passe ou clé', x.cles_seulement ? 'etat-ok' : 'etat-att'],
    ['Utilisateur', x.utilisateur], ['Tentatives échouées (24 h)', String(x.echecs_24h), x.echecs_24h > 20 ? 'etat-att' : '']]);
  $('#f-ssh').cles_seulement.checked = x.cles_seulement;
  $('#cles-ssh').replaceChildren(...(x.cles.length ? x.cles.map(k => {
    const l = document.createElement('div'); l.className = 'ligne-modele';
    const n = document.createElement('span'); n.textContent = k.commentaire || '(sans nom)';
    const i = document.createElement('small'); i.textContent = `${k.type} · ${k.empreinte}`; n.append(i);
    const b = document.createElement('button'); b.type = 'button'; b.className = 'danger petit'; b.textContent = 'Retirer';
    b.onclick = async () => { if (!confirm(`Retirer la clé « ${k.commentaire || k.empreinte} » ?`)) return;
      try { message((await api('/api/ssh/cle-supprimer', {empreinte: k.empreinte})).message); chargerConfig(); } catch (err) { message(err.message, true); } };
    l.append(n, b); return l;
  }) : [Object.assign(document.createElement('p'), {className: 'discret', textContent: 'Aucune clé autorisée.'})]));
}
function afficherOnduleur(o) {
  const d = $('#etat-onduleur'); if (!d) return;
  $('#desactiver-onduleur').hidden = !(o && o.configure);
  if (!o || !o.configure) { dl(d, [['État', 'aucun onduleur configuré : une coupure de courant éteint la machine brutalement', 'etat-att']]); return; }
  if (!o.joignable) { dl(d, [['État', 'configuré mais injoignable (câble USB ?)', 'etat-ko']]); return; }
  dl(d, [['Modèle', o.modele || '-'],
    ['Alimentation', o.batterie ? 'SUR BATTERIE' + (o.batterie_faible ? ' (batterie faible)' : '') : 'secteur', o.batterie ? 'etat-ko' : 'etat-ok'],
    ['Batterie', o.charge != null ? Math.round(o.charge) + ' %' : '-', o.charge != null && o.charge < 50 ? 'etat-att' : ''],
    ['Autonomie', o.autonomie_s != null ? Math.round(o.autonomie_s / 60) + ' min' : '-'],
    ['Charge de l\'onduleur', o.charge_electrique != null ? Math.round(o.charge_electrique) + ' %' : '-', o.charge_electrique > 80 ? 'etat-att' : ''],
    ...(o.remplacer ? [['Batterie', 'à remplacer', 'etat-ko']] : [])]);
}
$('#f-cle-ssh').addEventListener('submit', async e => { e.preventDefault();
  try { message((await api('/api/ssh/cle-ajouter', {cle: e.target.cle.value})).message); e.target.reset(); chargerConfig(); }
  catch (err) { message(err.message, true); } });
$('#f-ssh').addEventListener('submit', async e => { e.preventDefault();
  try { message((await api('/api/config/ssh', {cles_seulement: ouiNon(e.target.cles_seulement.checked)})).message); chargerConfig(); }
  catch (err) { message(err.message, true); chargerConfig(); } });
$('#f-onduleur').addEventListener('submit', async e => { e.preventDefault();
  try { message((await api('/api/onduleur/delai', {delai: e.target.delai.value})).message); } catch (err) { message(err.message, true); } });
$('#desactiver-onduleur').onclick = async () => { if (!confirm('Désactiver la surveillance de l\'onduleur ? La machine ne s\'arrêtera plus proprement en cas de coupure.')) return;
  try { message((await api('/api/onduleur/desactiver', {})).message); rafraichir(); } catch (err) { message(err.message, true); } };

// ---------------------------------------------------------------- sauvegardes
function afficherSauvegardes(liste) {
  const zone = $('#liste-sauvegardes');
  if (!liste.length) { zone.innerHTML = '<p class="discret">Aucune sauvegarde pour l\'instant.</p>'; return; }
  zone.replaceChildren(...liste.map(s => {
    const l = document.createElement('div'); l.className = 'ligne-modele';
    const n = document.createElement('span'); n.textContent = s.date;
    const i = document.createElement('small'); i.textContent = `${(s.octets / 1e6).toLocaleString('fr-FR', {maximumFractionDigits: 1})} Mo · ${s.nom}`; n.append(i);
    const bs = document.createElement('div'); bs.className = 'boutons'; bs.style.marginTop = '0';
    const tel = document.createElement('a'); tel.className = 'bouton'; tel.textContent = 'Télécharger';
    tel.href = '/api/sauvegarde/fichier?nom=' + encodeURIComponent(s.nom); tel.download = s.nom;
    const res = document.createElement('button'); res.type = 'button'; res.textContent = 'Restaurer';
    res.onclick = () => { const f = $('#f-restaurer'); f.hidden = false; f.dataset.nom = s.nom;
      $('#titre-restaurer').textContent = `Restaurer la sauvegarde du ${s.date}`; f.mdp.value = ''; f.mdp.focus(); };
    const sup = document.createElement('button'); sup.type = 'button'; sup.className = 'danger petit'; sup.textContent = 'Supprimer';
    sup.onclick = async () => { if (!confirm(`Supprimer la sauvegarde du ${s.date} ?`)) return;
      try { message((await api('/api/sauvegarde/supprimer', {nom: s.nom})).message); chargerConfig(); } catch (err) { message(err.message, true); } };
    bs.append(tel, res, sup); l.append(n, bs); return l;
  }));
}
$('#f-sauvegarde').addEventListener('submit', e => { e.preventDefault(); const f = e.target;
  if (f.mdp.value !== f.mdp2.value) { message('Les deux mots de passe diffèrent.', true); return; }
  lancerTache(api('/api/sauvegarde/creer', {mdp: f.mdp.value, conversations: ouiNon(f.conversations.checked)}).then(r => { f.reset(); return r; }));
});
$('#f-restaurer').addEventListener('submit', e => { e.preventDefault(); const f = e.target;
  if (!confirm('Restaurer cette sauvegarde ? Les réglages et conversations actuels seront remplacés (une sauvegarde de l\'état actuel est faite avant).')) return;
  lancerTache(api('/api/sauvegarde/restaurer', {nom: f.dataset.nom, mdp: f.mdp.value, conversations: ouiNon(f.conversations.checked)})
    .then(r => { f.hidden = true; f.mdp.value = ''; return r; }));
});
$('#annuler-restaurer').onclick = () => { $('#f-restaurer').hidden = true; };
$('#envoyer-sauvegarde').onclick = async () => {
  const fichier = $('#fichier-sauvegarde').files[0];
  if (!fichier) { message('Choisissez d\'abord un fichier .sauvegarde.', true); return; }
  try {
    const r = await fetch('/api/sauvegarde/envoyer', {method: 'POST', credentials: 'same-origin', body: fichier,
      headers: {'X-IA-Console': '1', 'Content-Type': 'application/octet-stream', 'X-Nom': fichier.name.replace(/[^A-Za-z0-9._-]/g, '-')}});
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.erreur || ('Erreur ' + r.status));
    message(d.message); $('#fichier-sauvegarde').value = ''; chargerConfig();
  } catch (err) { message(err.message, true); }
};

const TEXTE_SPEC = {dflash: 'DFlash', eagle3: 'EAGLE-3', mtp: 'MTP', ngram: 'n-gram', non: 'sans spéculatif'};

// ---------------------------------------------------------------- reglage automatique
function afficherRegler(r) {
  const rap = r && r.rapport, zone = $('#regler-rapport');
  $('#regler-planifie').hidden = !(r && r.planifie); $('#regler-annuler').hidden = !(r && r.planifie);
  if (r && r.planifie) $('#regler-planifie').textContent = 'Réglage planifié : ' + r.planifie + '.';
  if (!rap) { zone.innerHTML = '<p class="discret">Aucun réglage automatique pour l\'instant.</p>'; return; }
  const t = document.createElement('table'); t.className = 'mesures';
  t.innerHTML = '<thead><tr><th>Essai</th><th>Une requête</th><th>16 en parallèle</th><th></th></tr></thead>';
  const tb = document.createElement('tbody');
  rap.essais.forEach(e => {
    const tr = document.createElement('tr'); if (e.garde) tr.className = 'meilleur';
    const cell = (x, cls) => { const td = document.createElement('td'); td.textContent = x; if (cls) td.className = cls; tr.append(td); };
    cell(e.resume);
    if (e.un_flux != null) { cell(e.un_flux.toFixed(0) + ' tok/s'); cell(e.paralleles.toFixed(0) + ' tok/s'); }
    else { cell(e.statut || '…', 'etat-ko'); cell(''); }
    cell(e.garde ? 'gardé' : ''); tb.append(tr);
  });
  t.append(tb);
  const titre = document.createElement('p'); titre.className = 'discret';
  titre.textContent = `${rap.en_cours ? 'En cours depuis le' : 'Dernier réglage :'} ${rap.date} · ${rap.modele.split('/').pop()} (${rap.moteur})`;
  const fin = document.createElement('p'); fin.className = 'note'; fin.textContent = rap.conclusion || 'Réglage en cours…';
  zone.replaceChildren(titre, t, fin);
}
$('#regler-maintenant').onclick = () => {
  if (!confirm('Lancer le réglage automatique maintenant ? Le moteur redémarre à chaque essai (20 à 60 minutes) : les questions passent par le cloud pendant ce temps.')) return;
  lancerTache(api('/api/regler', {action: 'maintenant', critere: $('#critere-regler').value}));
};
$('#regler-nuit').onclick = async () => {
  try { message((await api('/api/regler', {action: 'planifier', heure: '02:30', critere: $('#critere-regler').value})).message); chargerConfig(); }
  catch (err) { message(err.message, true); } };
$('#regler-annuler').onclick = async () => {
  try { message((await api('/api/regler', {action: 'annuler'})).message); chargerConfig(); } catch (err) { message(err.message, true); } };

// ---------------------------------------------------------------- deux modeles
let DEUX_DERNIER = [null, null, null];
function afficherDeux(d, inv, sante) {
  DEUX_DERNIER = [d, inv, sante];
  const f = $('#f-deux'), etat = $('#deux-etat'), actif = d && d.actif;
  $('#deux-desactiver').hidden = !actif;
  const veille = f.mode.value === 'veille';
  const candidats = ((inv && inv.modeles) || []).filter(m => !m.actuel &&
    (veille || (m.prereglages || []).some(p => (p.reglages || {}).VLLM_REPARTITION === 'dp')));
  const sel = f.depot, avant = sel.value;
  sel.replaceChildren(...candidats.map(m => { const o = document.createElement('option'); o.value = m.depot;
    o.textContent = `${m.depot} (${m.taille_go} Go)`; return o; }));
  if (avant) sel.value = avant;
  if (actif && d.mode === 'veille') {
    const b = ((sante || {}).bascule || {}).derniere;
    dl(etat, [['Mode', 'bascule rapide (toutes les cartes, un modèle éveillé à la fois)'],
              ['Principal', `${(d.principal || '').split('/').pop()} · nom « local »${d.eveille === 'local' ? ' · éveillé' : ' · en veille'}`, d.eveille === 'local' ? 'etat-ok' : ''],
              ['Second', `${d.modele.split('/').pop()} · nom « ${d.nom} »${d.eveille === d.nom ? ' · éveillé' : ' · en veille'}`, d.eveille === d.nom ? 'etat-ok' : ''],
              ...(b ? [['Dernière bascule', `vers ${b.vers === 'principal' ? '« local »' : '« ' + d.nom + ' »'} en ${String(b.duree_s).replace('.', ',')} s (${b.date})`]] : [])]);
    f.querySelector('button').textContent = 'Changer le second modèle';
  } else if (actif) {
    dl(etat, [['Carte 1', `${(d.principal || '').split('/').pop()} · nom « local »`],
              ['Carte 2', `${d.modele.split('/').pop()} · nom « ${d.nom} » · ${d.pret ? 'prêt' : 'pas encore prêt'}`, d.pret ? 'etat-ok' : 'etat-att']]);
    f.querySelector('button').textContent = 'Changer le second modèle';
  } else {
    etat.innerHTML = '<p class="discret">Un seul modèle, réparti sur les deux cartes.</p>';
    f.querySelector('button').textContent = 'Activer les deux modèles';
  }
  const principalUneCarte = ((inv && inv.modeles) || []).some(m => m.actuel && (m.prereglages || []).some(p => (p.reglages || {}).VLLM_REPARTITION === 'dp'));
  $('#aide-deux').textContent = veille ? (candidats.length ? 'Il faut assez de mémoire vive pour garder le plus gros des deux modèles en veille (sa taille + 16 Go).'
      : 'Aucun autre modèle installé : téléchargez-en un (Gestion des modèles).')
    : !principalUneCarte && !actif ? 'Le modèle principal ne tient pas sur une carte : choisissez d\'abord un profil 4 bits (Rapide ou Équilibre 4 bits), ou la bascule rapide.'
    : candidats.length ? 'Seuls les modèles installés qui tiennent sur une carte sont proposés.'
    : 'Aucun autre modèle installé ne tient sur une carte : téléchargez-en un (Gestion des modèles), par exemple Gemma 4 26B-A4B ou gpt-oss-20b.';
  f.querySelector('button').disabled = !candidats.length || (!veille && !principalUneCarte && !actif);
}
$('#f-deux').addEventListener('submit', e => { e.preventDefault(); const f = e.target;
  const texte = f.mode.value === 'veille' ? 'Charger le second modèle en veille ? Les deux moteurs redémarrent (quelques minutes) ; ensuite, choisir l\'un ou l\'autre dans Open WebUI ou l\'API le réveille en quelques secondes.'
    : 'Placer un modèle par carte ? Les deux moteurs redémarrent (quelques minutes) ; la configuration actuelle revient si l\'un ne démarre pas.';
  if (!confirm(texte)) return;
  lancerTache(api('/api/deux-modeles', {action: 'activer', mode: f.mode.value, depot: f.depot.value, nom: f.nom.value, contexte: f.contexte.value})); });
document.querySelectorAll('#f-deux [name=mode]').forEach(r => r.onchange = () => afficherDeux(...DEUX_DERNIER));
$('#deux-desactiver').onclick = () => {
  if (!confirm('Revenir à un seul modèle réparti sur les deux cartes ?')) return;
  lancerTache(api('/api/deux-modeles', {action: 'desactiver'})); };

// ---------------------------------------------------------------- images (ComfyUI)
function afficherImages(d) {
  const f = $('#f-images'), carte = f.closest('.carte') || f;
  if (!d) { $('#images-etat').innerHTML = ''; return; }
  const actif = d.actif;
  f.place.value = d.place || 'carte'; f.interface.checked = !!d.interface;
  const texte = {absent: 'arrêté', running: d.pret ? 'prêt' : 'démarrage…', exited: 'arrêté (erreur)', restarting: 'redémarre en boucle'};
  dl($('#images-etat'), actif ? [
    ['État', `ComfyUI ${d.version} · ${texte[d.conteneur] || d.conteneur}`, d.pret ? 'etat-ok' : 'etat-att'],
    ['Place', d.place === 'partage' ? `partagée (${d.memoire} Go laissés sur chaque carte)` : 'seconde carte entière'],
    ['Modèles', d.modeles.filter(m => m.choisi).map(m => m.titre + (m.installe ? '' : ' (à télécharger)')).join(', ') || 'aucun']]
    : [['État', d.deux_modeles ? 'désactivé (la seconde carte sert au second modèle de texte)' : 'désactivé']]);
  const zone = $('#images-modeles'), coches = new Set([...zone.querySelectorAll('input:checked')].map(x => x.value));
  const premier = !zone.querySelector('input');
  zone.replaceChildren(zone.querySelector('legend') || Object.assign(document.createElement('legend'), {textContent: 'Modèles d\'images'}),
    ...d.modeles.map(m => {
      const l = document.createElement('label'); l.className = 'case';
      const c = document.createElement('input'); c.type = 'checkbox'; c.name = 'modele'; c.value = m.nom;
      c.checked = premier ? m.choisi : coches.has(m.nom);
      const s = document.createElement('small');
      s.textContent = `${m.description} ${m.taille_go} Go${m.installe ? ', installé' : ''}${m.retouche ? ' — retouche d\'une image envoyée' : ''}.`;
      l.append(c, ` ${m.titre}`, s); return l; }));
  $('#images-desactiver').hidden = !actif;
  f.querySelector('button.principal').textContent = actif ? 'Appliquer' : 'Activer les images';
  f.querySelector('button.principal').disabled = !!d.deux_modeles && !actif;
  const lien = $('#images-lien');
  lien.hidden = !(actif && d.interface && d.pret);
  lien.href = `http://${location.hostname}:${d.port || 8188}/`;
}
$('#f-images').addEventListener('submit', e => { e.preventDefault(); const f = e.target;
  const modeles = [...f.querySelectorAll('input[name=modele]:checked')].map(x => x.value);
  if (!modeles.length) { message('Choisissez au moins un modèle d\'images.', true); return; }
  if (f.place.value === 'partage' && modeles.some(m => m !== 'z-image-turbo')) {
    message('En place partagée, seul Z-Image Turbo est possible : décochez les modèles Qwen ou choisissez la seconde carte.', true); return; }
  if (!confirm('Installer et démarrer la génération d\'images ? Le modèle de texte peut redémarrer (quelques minutes).')) return;
  lancerTache(api('/api/images', {action: 'activer', place: f.place.value, modeles, interface: f.interface.checked ? 'oui' : 'non'})); });
$('#images-desactiver').onclick = () => {
  if (!confirm('Désactiver les images ? Le modèle de texte reprend toute la place (redémarrage de quelques minutes).')) return;
  lancerTache(api('/api/images', {action: 'desactiver'})); };
// ---------------------------------------------------------------- adaptateurs LoRA
const LORA_ETATS = {preparation: 'préparation', telechargement: 'téléchargement du modèle d\'origine', image: 'préparation de l\'image',
  entrainement: 'entraînement', termine: 'terminé', echec: 'échec', arrete: 'arrêté', chargement: 'chargement du modèle'};
const virgule = x => x == null ? '?' : Number(x).toFixed(2).replace('.', ',');
function afficherLora(l) {
  l = l || {};
  const t = l.entrainement, suivi = $('#lora-suivi'), enCours = t && !['termine', 'echec', 'arrete'].includes(t.etat);
  suivi.replaceChildren();
  if (t) {
    const p = t.progression || {}, d = document.createElement('dl'), lignes = [];
    lignes.push(['Entraînement « ' + t.nom + ' »', LORA_ETATS[(enCours && p.etat) || t.etat] || t.etat,
      t.etat === 'termine' ? 'etat-ok' : (t.etat === 'echec' ? 'etat-ko' : 'etat-att')]);
    if (p.etapes) lignes.push(['Avancement', `étape ${p.etape || 0} sur ${p.etapes}` + (p.reste_s ? ` · reste environ ${Math.ceil(p.reste_s / 60)} min` : '')]);
    if (p.perte != null) lignes.push(['Perte (plus bas = mieux appris)', `${virgule(p.perte_depart)} → ${virgule(p.perte)}`]);
    if (t.message) lignes.push(['', t.message]);
    d.className = 'gpu'; dl(d, lignes); suivi.append(d);
    if (enCours && p.etapes) { const b = document.createElement('progress'); b.max = p.etapes; b.value = p.etape || 0; b.style.width = '100%'; suivi.append(b); }
    if (enCours) { const b = document.createElement('button'); b.type = 'button'; b.textContent = 'Arrêter l\'entraînement';
      b.onclick = () => { if (confirm('Arrêter l\'entraînement ? Le moteur d\'inférence repart.')) lancerTache(api('/api/lora/arreter', {})).then(suivreLora); };
      suivi.append(b); }
  }
  $('#f-lora').querySelector('button').disabled = !!enCours;
  const jeux = l.jeux || [], sel = $('#f-lora').donnees, avant = sel.value;
  sel.replaceChildren(...jeux.map(j => { const o = document.createElement('option'); o.value = j.nom;
    o.textContent = `${j.nom} (${j.exemples} ${j.type})`; return o; }));
  if (avant) sel.value = avant;
  const tableau = (zone, entetes, lignes, vide) => {
    if (!lignes.length) { zone.innerHTML = '<p class="discret">' + vide + '</p>'; return; }
    const tb = document.createElement('table'); tb.className = 'mesures';
    tb.innerHTML = '<thead><tr>' + entetes.map(e => '<th>' + e + '</th>').join('') + '</tr></thead>';
    const corps = document.createElement('tbody');
    lignes.forEach(cellules => { const tr = document.createElement('tr');
      cellules.forEach(c => { const td = document.createElement('td'); if (c instanceof Node) td.append(c); else td.textContent = c; tr.append(td); });
      corps.append(tr); });
    tb.append(corps); zone.replaceChildren(tb);
  };
  const bouton = (texte, fn) => { const b = document.createElement('button'); b.type = 'button'; b.textContent = texte; b.onclick = fn; return b; };
  const groupe = (...b) => { const s = document.createElement('span'); s.append(...b); return s; };
  tableau($('#lora-jeux'), ['Jeu', 'Exemples', 'Taille', ''], jeux.map(j => [j.nom, `${j.exemples} ${j.type}`,
    `~${Number(j.tokens_estimes).toLocaleString('fr-FR')} tokens`,
    bouton('Supprimer', () => { if (confirm(`Supprimer le jeu « ${j.nom} » ?`)) lancerTache(api('/api/lora/donnees-supprimer', {nom: j.nom})).then(suivreLora); })]),
    'Aucun jeu de données pour l\'instant.');
  tableau($('#lora-adaptateurs'), ['Nom', 'Appris sur', 'Perte', 'État', ''], (l.adaptateurs || []).map(a => [a.nom,
    `${a.jeu} (${a.exemples} exemples, ${a.epoques} époque${a.epoques > 1 ? 's' : ''}, rang ${a.rang})`,
    `${virgule(a.perte_depart)} → ${virgule(a.perte)}`, a.actif ? 'servi' : 'non servi',
    a.actif ? bouton('Ne plus servir', () => { if (confirm(`Ne plus servir « ${a.nom} » ? Le moteur redémarre (quelques minutes).`)) lancerTache(api('/api/lora/desactiver', {nom: a.nom})); })
            : groupe(bouton('Servir', () => { if (confirm(`Servir « ${a.nom} » à côté du modèle ? Le moteur redémarre (quelques minutes) ; l'ancienne configuration revient s'il ne démarre pas.`)) lancerTache(api('/api/lora/activer', {nom: a.nom})); }),
                     bouton('Supprimer', () => { if (confirm(`Supprimer l'adaptateur « ${a.nom} » ?`)) lancerTache(api('/api/lora/supprimer', {nom: a.nom})).then(suivreLora); }))]),
    'Aucun adaptateur. Une fois servi, il apparaît dans Open WebUI sous son nom et l\'API l\'accepte (model: "nom").');
  const b = l.base, zb = $('#lora-base');
  if (l.moteur && l.moteur !== 'vllm') zb.textContent = 'Les adaptateurs sont servis par vLLM : choisissez ce moteur pour les utiliser (l\'entraînement reste possible).';
  else if (b) zb.textContent = `Le modèle en service vient de ${b.base}` + (b.parametres ? ` (${Math.round(b.parametres / 1e9)} milliards de paramètres)` : '')
    + ' : c\'est cette version d\'origine qui est entraînée' + (b.installee ? ' (déjà téléchargée)' : ` (téléchargée au premier entraînement, environ ${b.taille_go || '?'} Go)`)
    + (b.qlora ? ', chargée en 4 bits (QLoRA) pour tenir sur les deux cartes.' : '.') + ' Le moteur d\'inférence est arrêté pendant l\'entraînement (de quelques minutes à quelques heures).';
  else { zb.textContent = 'Le moteur d\'inférence est arrêté pendant l\'entraînement. '; zb.append(bouton('Vérifier le modèle de base', () => lancerTache(api('/api/lora/base', {})).then(suivreLora))); }
  clearTimeout(afficherLora.t);
  if (enCours) afficherLora.t = setTimeout(suivreLora, 10000);
}
async function suivreLora() { try { afficherLora(await api('/api/lora')); } catch { /* console deconnectee */ } }
async function envoyerExemples(corps, entetes) {
  const r = await fetch('/api/lora/envoyer', {method: 'POST', credentials: 'same-origin', body: corps,
    headers: {'X-IA-Console': '1', 'Content-Type': 'application/octet-stream', ...entetes}});
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(d.erreur || ('Erreur ' + r.status));
  return d;
}
$('#lora-envoyer').onclick = async () => {
  const fichier = $('#lora-fichier').files[0], jeu = $('#lora-jeu').value.trim();
  if (!jeu || !fichier) { message('Donnez un nom au jeu et choisissez un fichier.', true); return; }
  try { message('Envoi et lecture des exemples...');
    const d = await envoyerExemples(fichier, {'X-Jeu': jeu, 'X-Nom': fichier.name.replace(/[^A-Za-z0-9._-]/g, '-')});
    message(d.message); $('#lora-fichier').value = ''; $('#f-lora').donnees.value = jeu; suivreLora();
  } catch (err) { message(err.message, true); }
};
$('#lora-importer').onclick = () => {
  const jeu = $('#lora-jeu').value.trim();
  if (!jeu) { message('Donnez d\'abord un nom au jeu de données.', true); return; }
  lancerTache(api('/api/lora/donnees', {nom: jeu, chemin: $('#lora-chemin').value.trim()})).then(suivreLora);
};
$('#f-lora').addEventListener('submit', e => { e.preventDefault(); const f = e.target;
  if (!confirm('Lancer l\'entraînement ? Le modèle est indisponible pendant ce temps (Open WebUI, API) ; il repart automatiquement à la fin.')) return;
  lancerTache(api('/api/lora/entrainer', {nom: f.nom.value, donnees: f.donnees.value, epoques: f.epoques.value, rang: f.rang.value, contexte: f.contexte.value}))
    .then(() => setTimeout(suivreLora, 1500));
});

// ---------------------------------------------------------------- documents et voix
function afficherServices(c) {
  const s = c.station, sv = c.services || {}, sante = c.sante || {}, f = $('#f-services');
  f.rag.checked = (s.IA_RAG || 'oui') === 'oui'; f.voix.checked = s.IA_VOIX === 'oui';
  f.rag_gpu.checked = s.IA_RAG_GPU === 'oui';
  f.docling.checked = (s.IA_DOCLING || 'oui') === 'oui'; f.docling_gpu.checked = s.IA_DOCLING_GPU === 'oui';
  f.recherche.checked = (s.IA_RECHERCHE_WEB || 'oui') === 'oui';
  f.code.checked = (s.IA_CODE || 'oui') === 'oui';
  const texte = x => ({pret: 'prêt', running: 'démarrage (téléchargement du modèle ?)', absent: 'arrêté', exited: 'arrêté (erreur)',
    restarting: 'redémarre en boucle'})[x] || x || '?';
  const cls = x => x === 'pret' ? 'etat-ok' : (x === 'absent' ? '' : 'etat-att');
  const ou = (x, m) => x === 'absent' || !m ? '' : (m === 'graphique' ? ' · carte graphique' : ' · processeur');
  dl($('#etat-services'), [
    ['Routeur local', c.sante ? 'en service' : 'injoignable (systemctl status ia-routeur)', c.sante ? 'etat-ok' : 'etat-ko'],
    ['Embeddings', texte(sv.embeddings) + ou(sv.embeddings, sv.embeddings_materiel), cls(sv.embeddings)],
    ['Reranker', texte(sv.reranker) + ou(sv.reranker, sv.reranker_materiel), cls(sv.reranker)],
    ...(sv.rag_repli ? [['Cartes graphiques', 'démarrage impossible : services sur le processeur (docker logs ia-embeddings)', 'etat-att']] : []),
    ['Lecture (Docling)', texte(sv.docling_service), cls(sv.docling_service)],
    ['Recherche web', texte(sv.recherche_service), cls(sv.recherche_service)],
    ['Bac à sable du code', texte(sv.code_service), cls(sv.code_service)],
    ['Voix', texte(sv.voix_service), cls(sv.voix_service)]]);
  const modeles = ['local'].concat(c.deux_modeles && c.deux_modeles.actif ? [c.deux_modeles.nom] : [])
    .concat(sante.embeddings === 'ok' ? ['Qwen/Qwen3-Embedding-0.6B (embeddings)', 'BAAI/bge-reranker-v2-m3 (/v1/rerank)'] : [])
    .concat(sante.voix === 'ok' ? ['whisper-1 (dictée)', 'tts-1 (lecture)'] : []);
  $('#modeles-api').replaceChildren(...modeles.flatMap((m, i) => { const code = document.createElement('code'); code.textContent = m;
    return i ? [document.createTextNode(', '), code] : [code]; }));
}
$('#f-mdp').addEventListener('submit', async e => { e.preventDefault(); const f = e.target;
  if (f.nouveau.value !== f.confirmation.value) { message('Les deux saisies du nouveau mot de passe sont différentes.', true); return; }
  try { const d = await api('/api/mot-de-passe', {actuel: f.actuel.value, nouveau: f.nouveau.value, confirmation: f.confirmation.value});
    f.reset(); message(d.message); }
  catch (x) { message(x.message, true); }
});

function afficherReseau(r) {
  const f = $('#f-reseau'); if (!r) { f.hidden = true; return; }
  $('#nom-local').textContent = r.nom_local;
  dl($('#etat-reseau'), [['Adresse', `${r.adresse || '?'} (${r.mode === 'fixe' ? 'fixe' : 'automatique, donnée par la box'})`],
    ['Nom local', `${r.nom_local}${r.mdns ? '' : ' (indisponible : avahi-daemon arrêté)'}`, r.mdns ? 'etat-ok' : 'etat-att'],
    ['Passerelle', r.passerelle], ['DNS', (r.dns || []).join(', ') || '-'], ['Interface', r.interface]]);
  $('#reseau-confirmer').hidden = !r.a_confirmer;
  if (document.activeElement && f.contains(document.activeElement)) return;
  f.adresse.value = r.adresse || ''; f.passerelle.value = r.passerelle || ''; f.dns.value = (r.dns || []).join(', ');
}
async function actionReseau(action, corps, question) {
  if (question && !confirm(question)) return;
  try { const d = await api('/api/reseau/' + action, corps || {}); message(d.message); }
  catch (e) { message(e.message, true); }
  setTimeout(chargerConfig, 4000);
}
$('#f-reseau').addEventListener('submit', e => { e.preventDefault(); const f = e.target;
  actionReseau('fixe', {adresse: f.adresse.value.trim(), passerelle: f.passerelle.value.trim(), dns: f.dns.value.trim()},
    `Fixer l'adresse ${f.adresse.value} ? La connexion peut être coupée quelques secondes ; confirmez ensuite le réglage dans les 5 minutes.`); });
$('#btn-reseau-dhcp').onclick = () => actionReseau('dhcp', {}, "Revenir à une adresse donnée par la box ? Elle peut changer : rouvrez ensuite la console par son nom .local et confirmez dans les 5 minutes.");
$('#btn-reseau-confirmer').onclick = () => actionReseau('confirmer');
$('#btn-reseau-retour').onclick = () => actionReseau('retour', {}, "Revenir au réglage réseau d'avant ?");

const MCP_AIDE = {
  dossier: ['Chemin', '/srv/partage', 'Dossier de la machine, par exemple /srv/partage ou /home/marie/Documents. Par défaut, « documents » (/srv/ia/documents) est partagé en lecture seule.'],
  agenda: ['Adresse iCal secrète', 'https://calendar.google.com/calendar/ical/…/basic.ics', 'Google Agenda : Paramètres de l\'agenda, « Adresse secrète au format iCal ». Outlook : Calendrier, Partager, Publier, lien ICS. Nextcloud : Lien d\'abonnement.'],
  base: ['Adresse de la base', 'postgresql://lecteur:mdp@serveur/base', 'sqlite:////chemin/base.db, postgresql://utilisateur:mdp@serveur/base ou mysql://utilisateur:mdp@serveur/base. Ouverte en lecture seule ; un compte en lecture seule est conseillé. « localhost » désigne cette machine.'],
  externe: ['Adresse du serveur MCP', 'https://exemple.fr/mcp', 'Serveur MCP en HTTP (« Streamable HTTP ») : proposé tel quel dans Open WebUI, à côté des outils d\'IA-Station.']};
function majMcpType() {
  const f = $('#f-mcp-ajout'), t = f.type.value, [libelle, exemple, aide] = MCP_AIDE[t];
  $('#mcp-libelle-valeur').firstChild.textContent = libelle; f.valeur.placeholder = exemple; $('#mcp-aide').textContent = aide;
  f.querySelectorAll('[data-mcp]').forEach(e => e.hidden = e.dataset.mcp !== t);
}
$('#f-mcp-ajout').type.onchange = majMcpType; majMcpType();
function afficherMcp(m) {
  const carte = $('#carte-mcp'); carte.hidden = !m; if (!m) return;
  const f = $('#f-mcp');
  if (!(document.activeElement && f.contains(document.activeElement))) { f.actif.checked = m.actif; f.distant.checked = m.distant; }
  const service = !m.actif ? ['désactivés', ''] : m.pret ? ['en service', 'etat-ok'] : m.service === 'absent' ? ['arrêté (aucune source ?)', 'etat-att'] : [m.service, 'etat-att'];
  const lignes = [['Outils', service[0], service[1]]];
  if (m.outils && m.outils.length) lignes.push(['Proposés au modèle', m.outils.join(', ')]);
  if (m.actif && m.distant) lignes.push(['Accès distant', `https://${location.hostname}${CONFIG && CONFIG.station.IA_API_PORT && CONFIG.station.IA_API_PORT !== '443' ? ':' + CONFIG.station.IA_API_PORT : ''}/mcp (clé d'API)`]);
  dl($('#etat-mcp'), lignes);
  const sources = [...m.dossiers.map(x => ['dossier', x.nom, `${x.chemin} · ${x.ecriture ? 'lecture et écriture' : 'lecture seule'}`]),
    ...m.agendas.map(x => ['agenda', x.nom, x.url]), ...m.bases.map(x => ['base', x.nom, `${x.type} · ${x.url}`]),
    ...m.externes.map(x => ['externe', x.nom, x.url + (x.jeton ? ' · jeton' : '')])];
  const noms = {dossier: 'Dossier', agenda: 'Agenda', base: 'Base', externe: 'Serveur MCP'};
  const liste = $('#liste-mcp');
  if (!sources.length) { liste.innerHTML = '<p class="discret">Aucune source : ajoutez un dossier, un agenda ou une base.</p>'; return; }
  liste.replaceChildren(...sources.map(([type, nom, detail]) => {
    const ligne = document.createElement('div'); ligne.className = 'cle';
    const info = document.createElement('span'); info.textContent = `${noms[type]} « ${nom} »`;
    const det = document.createElement('small'); det.style.display = 'block'; det.textContent = detail; info.append(det);
    const b = document.createElement('button'); b.type = 'button'; b.className = 'danger petit'; b.textContent = 'Retirer';
    b.onclick = () => { if (confirm(`Retirer ${noms[type].toLowerCase()} « ${nom} » des outils ?`)) lancerTache(api('/api/mcp', {action: 'retirer', type, nom})); };
    ligne.append(info, b); return ligne; }));
}
formulaire('#f-mcp', '/api/mcp', f => ({action: 'reglages', actif: f.actif.checked, distant: f.distant.checked}));
$('#mcp-tester').onclick = async () => { try { message((await api('/api/mcp', {action: 'tester'})).message); } catch (e) { message(e.message, true); } };
$('#f-mcp-ajout').addEventListener('submit', e => { e.preventDefault(); const f = e.target;
  lancerTache(api('/api/mcp', {action: 'ajouter', type: f.type.value, nom: f.nom.value.trim(), valeur: f.valeur.value.trim(),
    ecriture: f.ecriture.checked, jeton: f.jeton.value}).then(r => { f.reset(); majMcpType(); return r; })); });

function afficherWebui(c) {
  const a = c.webui_admin || {}, f = $('#f-webui'), adresse = `http://${location.hostname}:3000`;
  f.hidden = (c.station.IA_WEBUI || 'oui') !== 'oui';
  f.inscriptions.checked = c.station.IA_WEBUI_INSCRIPTIONS === 'oui';
  dl($('#etat-webui'), [['Adresse', adresse],
    ['Identifiant', a.IDENTIFIANT || 'premier compte créé dans Open WebUI'],
    ['Mot de passe', a.MOT_DE_PASSE ? a.MOT_DE_PASSE + ' (à changer après la première connexion)' : '—']]);
}
formulaire('#f-webui', '/api/webui/inscriptions', f => ({inscriptions: ouiNon(f.inscriptions.checked)}));
formulaire('#f-services', '/api/config/services', f => ({rag: ouiNon(f.rag.checked), rag_gpu: ouiNon(f.rag_gpu.checked), voix: ouiNon(f.voix.checked),
  docling: ouiNon(f.docling.checked), docling_gpu: ouiNon(f.docling_gpu.checked), recherche: ouiNon(f.recherche.checked), code: ouiNon(f.code.checked)}));

// ---------------------------------------------------------------- materiel
function afficherMateriel(m) {
  if (!m) return;
  const lignes = [['Carte mère', `${m.carte || '?'} · BIOS ${m.bios || '?'} (${m.bios_date || '?'})`],
    ['Processeur', `${m.processeur} · microcode ${m.microcode}`],
    ['Noyau', m.noyau + (m.noyau_hwe ? ' (HWE, récent)' : ' (d\'origine : réinstallez les pilotes pour le noyau HWE)'), m.noyau_hwe ? '' : 'etat-att'],
    ['Pilote NVIDIA', m.nvidia_version ? `${m.nvidia_version} (${m.nvidia_paquet})` : 'absent ou inactif', m.nvidia_version ? 'etat-ok' : 'etat-ko'],
    ...(m.cartes_graphiques || []).map(g => [`GPU ${g.index}`, `${g.nom} · vBIOS ${g.vbios} · PCIe Gen ${g.pcie_gen} x${g.pcie_largeur}`]),
    ...(m.reseau || []).map(r => [`Réseau ${r.interface}`, `${r.puce || ''} · pilote ${r.pilote} · ${r.vitesse} Mb/s`]),
    ['Capteurs de la carte', m.capteurs_carte ? 'actifs (températures, ventilateurs)' : 'module nct6775 non chargé', m.capteurs_carte ? '' : 'etat-att']];
  if (m.nvidia_dispo && m.nvidia_paquet && m.nvidia_dispo !== m.nvidia_paquet) lignes.push(['Nouvelle branche NVIDIA', m.nvidia_dispo, 'etat-att']);
  if ((m.sans_pilote || []).length) lignes.push(['Sans pilote', m.sans_pilote.join(' ; ') + ' (le Wi-Fi n\'est pas utilisé par IA-Station)', 'etat-att']);
  if ((m.firmwares_manquants || []).length) lignes.push(['Firmwares manquants', m.firmwares_manquants.join(' ; '), 'etat-ko']);
  dl($('#etat-materiel'), lignes);
  $('#lien-asrock').href = m.page_asrock;
}

function afficherDisques(d) {
  if (!d) return;
  if (!d.disponible) { dl($('#etat-disques'), [['SMART', d.message || 'indisponible', 'etat-att']]); return; }
  const rang = {critique: 3, alerte: 2, info: 1};
  dl($('#etat-disques'), d.disques.flatMap(x => {
    const pire = Math.max(0, ...(x.problemes || []).map(p => rang[p.gravite] || 0));
    const infos = [`${x.capacite_go} Go ${x.type.toUpperCase()}`];
    if (x.usure != null) infos.push(`usure ${x.usure} %`);
    if (x.temperature != null) infos.push(`${x.temperature} °C`);
    if (x.ecrit_to != null) infos.push(`${x.ecrit_to} To écrits`);
    const sante = x.smart_ok === false ? 'EN ÉCHEC' : pire >= 2 ? 'à surveiller' : 'bon état';
    return [[`${x.disque}`, `${x.modele} : ${sante} (${infos.join(', ')})`, pire >= 3 || x.smart_ok === false ? 'etat-ko' : pire === 2 ? 'etat-att' : 'etat-ok'],
      ...(x.problemes || []).map(p => ['', p.texte, p.gravite === 'info' ? '' : p.gravite === 'alerte' ? 'etat-att' : 'etat-ko'])];
  }));
}

$('#f-materiel-maj').addEventListener('submit', e => { e.preventDefault(); const f = e.target;
  const d = {}; ['firmwares', 'microcode', 'peripheriques', 'nvidia', 'noyau'].forEach(n => d[n] = ouiNon(f[n].checked));
  if (!confirm('Mettre à jour les éléments cochés ? Un point de retour est créé avant ; un redémarrage sera sans doute nécessaire.')) return;
  lancerTache(api('/api/materiel/maj', d)); });

// ---------------------------------------------------------------- sauvegarde automatique
function majChampsSauv() {
  const f = $('#f-sauv-auto'), t = f.type.value;
  $$('#f-sauv-auto [data-sauv]').forEach(l => l.hidden = !l.dataset.sauv.split(' ').includes(t));
  $('#libelle-chemin').textContent = {dossier: 'Dossier', smb: 'Partage et dossier', sftp: 'Dossier sur le serveur', s3: 'Bucket et dossier'}[t];
  f.chemin.placeholder = {dossier: '/media/sauvegarde', smb: 'sauvegardes/ia-station', sftp: 'sauvegardes/ia-station', s3: 'mon-bucket/ia-station'}[t];
  $('#aide-chemin').textContent = {dossier: 'Un disque branché ou un partage monté, pas le disque du système.',
    smb: 'Nom du partage, puis le dossier (créé s\'il n\'existe pas).', sftp: 'Relatif au dossier de l\'utilisateur, ou absolu (/...).',
    s3: 'Le bucket est créé s\'il n\'existe pas et si la clé en a le droit.'}[t];
}
function afficherSauvAuto(sa) {
  if (!sa) return;
  const f = $('#f-sauv-auto'), r = sa.reglages, e = sa.etat || {};
  f.active.checked = r.IA_SAUV_AUTO === 'oui'; f.type.value = r.IA_SAUV_TYPE || 'dossier';
  for (const [champ, cle] of [['chemin', 'IA_SAUV_CHEMIN'], ['hote', 'IA_SAUV_HOTE'], ['port', 'IA_SAUV_PORT'],
      ['utilisateur', 'IA_SAUV_UTILISATEUR'], ['point', 'IA_SAUV_S3_POINT'], ['region', 'IA_SAUV_S3_REGION'], ['cle', 'IA_SAUV_S3_CLE']])
    f[champ].value = r[cle] || '';
  f.fournisseur.value = r.IA_SAUV_S3_FOURNISSEUR || 'Other'; f.heure.value = r.IA_SAUV_HEURE || '03:15';
  f.jours.value = r.IA_SAUV_JOURS || 7; f.semaines.value = r.IA_SAUV_SEMAINES || 4; f.mois.value = r.IA_SAUV_MOIS || 6;
  f.conversations.checked = (r.IA_SAUV_CONVERSATIONS || 'oui') === 'oui';
  $('#aide-mdp-dest').textContent = sa.mdp_destination ? 'Mot de passe enregistré : laissez vide pour le garder.' : 'Aucun mot de passe enregistré.';
  $('#aide-secret').textContent = sa.secret_s3 ? 'Secret enregistré : laissez vide pour le garder.' : 'Aucun secret enregistré.';
  $('#aide-mdp-chiffrement').textContent = e.mot_de_passe ? 'Mot de passe enregistré : laissez vide pour le garder. S\'il change, les anciennes sauvegardes gardent l\'ancien.' : 'À choisir (8 caractères au moins) et à noter ailleurs.';
  majChampsSauv();
  const lignes = [['Sauvegarde automatique', e.active ? `active, chaque nuit à ${e.heure}` : 'désactivée', e.active ? 'etat-ok' : '']];
  if (e.destination) lignes.push(['Destination', e.destination]);
  if (e.en_cours) lignes.push(['En cours', 'depuis ' + e.debut, 'etat-att']);
  if (e.derniere) lignes.push(['Dernière', `${e.derniere} : ${e.ok ? 'réussie' : 'ÉCHEC'}`, e.ok ? 'etat-ok' : 'etat-ko'], ['Détail', e.message || '']);
  if (e.prochaine) lignes.push(['Prochaine', e.prochaine]);
  dl($('#etat-sauv-auto'), lignes);
}
$('#f-sauv-auto').type.onchange = majChampsSauv;
$('#f-sauv-auto').addEventListener('submit', async e => { e.preventDefault(); const f = e.target;
  const d = {active: ouiNon(f.active.checked), type: f.type.value, chemin: f.chemin.value, hote: f.hote.value, port: f.port.value,
    utilisateur: f.utilisateur.value, mdp_destination: f.mdp_destination.value, fournisseur: f.fournisseur.value, point: f.point.value,
    region: f.region.value, cle: f.cle.value, secret: f.secret.value, heure: f.heure.value, mot_de_passe: f.mot_de_passe.value,
    jours: f.jours.value, semaines: f.semaines.value, mois: f.mois.value, conversations: ouiNon(f.conversations.checked)};
  try { message((await api('/api/sauvegarde-auto/config', d)).message);
    f.mdp_destination.value = ''; f.secret.value = ''; f.mot_de_passe.value = ''; chargerConfig(); }
  catch (err) { message(err.message, true); } });
$('#sauv-tester').onclick = async () => { message('Test de la destination…');
  try { message((await api('/api/sauvegarde-auto/tester', {})).message); } catch (err) { message(err.message, true); } };
$('#sauv-maintenant').onclick = () => lancerTache(api('/api/sauvegarde-auto/lancer', {}));
$('#sauv-liste').onclick = async () => {
  const zone = $('#liste-sauv-distantes'); zone.innerHTML = '<p class="discret">Lecture de la destination…</p>';
  try {
    const l = (await api('/api/sauvegarde-auto/liste', {})).liste;
    if (!l.length) { zone.innerHTML = '<p class="discret">Aucune sauvegarde à la destination.</p>'; return; }
    zone.replaceChildren(...l.map(s => {
      const ligne = document.createElement('div'); ligne.className = 'ligne-modele';
      const n = document.createElement('span'); n.textContent = s.date;
      const i = document.createElement('small'); i.textContent = `${(s.octets / 1e6).toLocaleString('fr-FR', {maximumFractionDigits: 1})} Mo · ${s.nom}`; n.append(i);
      const b = document.createElement('button'); b.type = 'button'; b.className = 'petit'; b.textContent = 'Rapatrier sur la machine';
      b.onclick = () => lancerTache(api('/api/sauvegarde-auto/rapatrier', {nom: s.nom}));
      ligne.append(n, b); return ligne; }));
  } catch (err) { zone.innerHTML = ''; message(err.message, true); }
};

// ---------------------------------------------------------------- evaluation de la qualite
const NOMS_DOMAINES = {faits: 'Faits', calcul: 'Calcul', consignes: 'Consignes', extraction: 'Extraction', outils: 'Outils', code: 'Code', document: 'Long doc.'};
function afficherEvaluations(liste) {
  const zone = $('#evaluations');
  if (!liste.length) { zone.innerHTML = '<p class="discret">Aucune évaluation pour l\'instant.</p>'; return; }
  const meilleur = Math.max(...liste.map(e => e.score));
  const t = document.createElement('table'); t.className = 'mesures';
  t.innerHTML = '<thead><tr><th>Date</th><th>Modèle</th><th>Score</th>' + Object.values(NOMS_DOMAINES).map(n => `<th>${n}</th>`).join('') + '</tr></thead>';
  const tb = document.createElement('tbody');
  liste.forEach(e => {
    const tr = document.createElement('tr'); if (e.score === meilleur) tr.className = 'meilleur';
    const cell = (x, cls) => { const td = document.createElement('td'); td.textContent = x; if (cls) td.className = cls; tr.append(td); return td; };
    cell(e.date);
    const c = e.configuration || {};
    cell(`${(c.modele || '?').split('/').pop()} · ${c.moteur === 'sglang' ? 'SGLang' : 'vLLM'}${c.speculatif && c.speculatif !== 'non' ? ' · ' + (TEXTE_SPEC[c.speculatif] || c.speculatif) : ''}${e.reflexion ? ' · réflexion' : ''}`);
    cell(e.score + ' %', e.score >= 85 ? 'etat-ok' : (e.score < 60 ? 'etat-ko' : ''));
    Object.keys(NOMS_DOMAINES).forEach(d => cell(e.scores[d] === undefined ? '–' : e.scores[d] + ' %'));
    tb.append(tr);
  });
  t.append(tb);
  const dernier = liste[0], det = document.createElement('details');
  const som = document.createElement('summary'); som.textContent = `Questions ratées à la dernière évaluation (${dernier.echecs.length})`; det.append(som);
  const ul = document.createElement('ul'); ul.className = 'liste';
  dernier.echecs.forEach(x => { const li = document.createElement('li');
    li.textContent = `[${NOMS_DOMAINES[x.domaine] || x.domaine}] ${x.question} → ${(x.reponse || x.detail || '(rien)').slice(0, 160)}`; ul.append(li); });
  det.append(ul);
  zone.replaceChildren(t, det);
}
$('#evaluer').onclick = () => lancerTache(api('/api/evaluer', {reflexion: ouiNon($('#evaluer-reflexion').checked)}));

// ---------------------------------------------------------------- consommation des cartes
function afficherEnergie(e) {
  const zone = $('#energie-rapport');
  if (!e) { zone.innerHTML = ''; return; }
  const t = document.createElement('table'); t.className = 'mesures';
  t.innerHTML = '<thead><tr><th>Limite par carte</th><th>Une requête</th><th>16 en parallèle</th><th>Consommation</th><th>Tokens par joule</th><th></th></tr></thead>';
  const tb = document.createElement('tbody');
  e.essais.forEach(x => { const tr = document.createElement('tr'); if (x.garde) tr.className = 'meilleur';
    const cell = v => { const td = document.createElement('td'); td.textContent = v; tr.append(td); };
    cell(Math.round(x.limite) + ' W');
    if (x.un_flux != null) { cell(x.un_flux.toFixed(0) + ' tok/s'); cell(x.paralleles.toFixed(0) + ' tok/s'); cell(x.watts + ' W'); cell(x.tokens_par_joule ?? '–'); }
    else { cell(x.statut || '…'); cell(''); cell(''); cell(''); }
    cell(x.garde ? 'gardée' : ''); tb.append(tr); });
  t.append(tb);
  const p = document.createElement('p'); p.className = 'note'; p.textContent = `${e.date} : ${e.conclusion || 'en cours…'}`;
  zone.replaceChildren(t, p);
}
$('#regler-energie').onclick = () => {
  if (!confirm('Mesurer plusieurs limites de puissance (quelques minutes, sans redémarrage) ? Les requêtes en cours ralentiraient la mesure.')) return;
  lancerTache(api('/api/regler/energie', {perte: $('#perte-energie').value, critere: $('#critere-regler').value}));
};

// ---------------------------------------------------------------- double authentification
function afficher2fa(actif) {
  dl($('#etat-2fa'), [['Double authentification', actif ? 'active' : 'désactivée', actif ? 'etat-ok' : '']]);
  $('#activer-2fa').hidden = actif; $('#f-2fa-off').hidden = !actif; if (actif) $('#zone-2fa').hidden = true;
}
$('#activer-2fa').onclick = async () => {
  try { const r = await api('/api/2fa/preparer', {});
    $('#secret-2fa').textContent = r.secret.replace(/(.{4})/g, '$1 ').trim();
    if (r.qr) $('#qr-2fa').src = 'data:image/svg+xml;base64,' + r.qr; $('#qr-2fa').hidden = !r.qr;
    $('#zone-2fa').hidden = false; $('#f-2fa').code.focus(); }
  catch (err) { message(err.message, true); } };
$('#f-2fa').addEventListener('submit', async e => { e.preventDefault();
  try { message((await api('/api/2fa/activer', {code: e.target.code.value})).message); e.target.reset(); chargerConfig(); }
  catch (err) { message(err.message, true); } });
$('#f-2fa-off').addEventListener('submit', async e => { e.preventDefault();
  if (!confirm('Désactiver la double authentification ?')) return;
  try { message((await api('/api/2fa/desactiver', {code: e.target.code.value})).message); e.target.reset(); chargerConfig(); }
  catch (err) { message(err.message, true); } });

// ---------------------------------------------------------------- comptage de personnes
let saisieComptage = [], modeComptage = '', reglagesComptage = '', reglagesBascule = '';
const JOURS_BASCULE = ['lun', 'mar', 'mer', 'jeu', 'ven', 'sam', 'dim'];
for (const j of JOURS_BASCULE) {
  const l = document.createElement('label'), c = document.createElement('input');
  l.className = 'case en-ligne'; c.type = 'checkbox'; c.name = 'jour'; c.value = j; l.append(c, ' ' + j); $('#bascule-jours').append(l); }
function afficherBascule(b, manque) {
  $('#carte-bascule').hidden = !b; if (!b) return;
  const r = b.reglages, d = b.derniere, libre = b.phase === 'repos', hm = t => (t || '').slice(11, 16);
  dl($('#etat-bascule'), [
    ['Cartes', {repos: 'modèle de discussion', attente: 'en attente : une autre opération occupe le moteur', depart: 'bascule en préparation…',
      comptage: `comptage jusqu'à ${hm((b.en_cours || {}).fin)}`, retour: 'retour du modèle de discussion…'}[b.phase],
      b.phase === 'comptage' ? 'etat-ok' : libre ? '' : 'etat-att'],
    ['Automatique', r.actif ? `${r.debut} → ${r.fin}, ${r.jours === 'tous' ? 'tous les jours' : r.jours.replaceAll(',', ', ')}` : 'désactivée'],
    ...(d ? [['Dernière bascule', d.modele_revenu === false ? "le modèle de discussion n'est pas revenu (journalctl -u vllm)"
      : d.erreur ? `interrompue : ${d.erreur}` : `${d.debut.slice(0, 16)} → ${hm(d.termine)}`, d.modele_revenu === false || d.erreur ? 'etat-ko' : '']] : [])]);
  $('#f-bascule-prendre button.principal').disabled = !libre || !!manque; $('[data-comptage=bascule_rendre]').disabled = libre || b.phase === 'retour';
  if (JSON.stringify(r) === reglagesBascule) return;
  reglagesBascule = JSON.stringify(r);
  const f = $('#f-bascule-regler');
  for (const k of ['debut', 'fin', 'detecteur', 'tuiles', 'intervalle']) f.elements[k].value = r[k];
  f.elements.modele.value = r.modele === 'aucun' ? '' : r.modele; f.elements.actif.checked = r.actif;
  f.querySelectorAll('[name=jour]').forEach(c => c.checked = r.jours === 'tous' || r.jours.split(',').includes(c.value));
}
const NOMS_DETECTEURS = {medium: 'RF-DETR Medium', large: 'RF-DETR Large', dfine: 'D-FINE X'};
$('#f-comptage-reglages').elements.detecteur.addEventListener('change', e => {
  e.target.form.elements.seuil.value = e.target.value === 'dfine' ? 0.6 : 0.4; });   // seuils conseilles, comme ia-comptage
async function chargerComptage() {
  let c; try { c = await api('/api/comptage'); } catch { return; }
  if (c.absent) return dl($('#etat-comptage'), [['État', 'indisponible (Docker arrêté ou outil absent)', 'etat-ko']]);
  const r = c.reglages;
  const manque = !c.construit ? 'détecteur à installer' : !r.adresse ? 'caméra à déclarer' : !c.zone ? 'zone à dessiner' : '';
  dl($('#etat-comptage'), [
    ['Personnes dans la zone', c.ok ? c.personnes : '–', c.ok ? 'etat-ok' : ''],
    ['État', c.ok ? 'en marche' : manque || (c.marche ? c.erreur : 'arrêté'), c.ok ? 'etat-ok' : c.marche && !manque ? 'etat-ko' : 'etat-att'],
    ['Caméra', r.adresse ? `${r.adresse} · canal ${r.canal}${c.ok ? ' · ' + c.image : ''}` : 'aucune'],
    ['Calcul', ((c.ok ? c.materiel : r.materiel) === 'cpu' ? 'processeur' : 'carte graphique ' + (c.ok ? c.materiel : r.materiel)
      + (c.ok ? c.decodage === 'carte' ? ' (vidéo et détection)' : ' (détection ; vidéo décodée par le processeur)' : '')) + (c.ok ? ` · ${c.ms_par_image} ms par image` : '')],
    ['Détecteur', NOMS_DETECTEURS[(c.ok && c.detecteur) || r.detecteur] || '–'],
    ['Images de mesure', `${c.echantillons} enregistrée(s), ${c.echantillons_restants} à venir`]]);
  $('#comptage-csv').hidden = !c.mesures;
  const ancien = c.construit && !c.vue;
  $('#comptage-voir').disabled = !c.ok || ancien;
  $('#comptage-voir').title = ancien ? "Réinstallez le détecteur, puis relancez le comptage, pour voir l'image" : '';
  etatVue = c.ok ? '' : 'Comptage indisponible : ' + (c.erreur || 'arrêté') + '.';
  afficherBascule(c.bascule, manque);
  $('[data-comptage=construire]').textContent = c.construit ? 'Réinstaller le détecteur' : 'Installer le détecteur';
  const prises = !!c.bascule && c.bascule.phase !== 'repos';
  $('[data-comptage=demarrer]').disabled = !!manque || prises; $('[data-comptage=arreter]').disabled = !c.marche || prises;
  $('[data-comptage=image]').disabled = !c.construit || !r.adresse; $('[data-comptage=releve]').disabled = !c.echantillons;
  $('[data-comptage=comparer]').disabled = !!c.comparaison || !r.adresse || !c.zone;
  $('#comptage-comparer-manque').textContent = c.comparaison === 'installer' ? "D'abord : réinstallez le détecteur, qui ne contient pas encore D-FINE X."
    : c.comparaison ? "D'abord : enregistrez des images, puis comptez-les à la main." : '';
  // Formulaires remplis seulement quand les reglages changent : une saisie en cours n'est jamais ecrasee
  if (JSON.stringify(r) === reglagesComptage) return;
  reglagesComptage = JSON.stringify(r);
  for (const f of [$('#f-comptage-camera'), $('#f-comptage-reglages')])
    for (const [k, v] of Object.entries(r)) if (f.elements[k] && v != null) f.elements[k].value = v;
}
async function actionComptage(corps, bouton) {
  if (bouton) bouton.disabled = true;
  try {
    const r = await api('/api/comptage', corps); message(r.message);
    if (r.tache) suivreTache(r.message.replace(/ : lancé\.$/, ''));
    return r;
  } catch (err) { message(err.message, true); }
  finally { if (bouton) bouton.disabled = false; chargerComptage(); }
}
// Image de comptage : redemandee toutes les 3 s tant qu'elle est affichee ; on telecharge exactement l'image vue
let etatVue = '', imageVue = null, minuteurVue = 0;
async function chargerVue() {
  clearTimeout(minuteurVue);
  const carte = $('#comptage-vue');
  if (carte.hidden) return;
  if (!document.hidden && !$('#app').hidden && !$('#comptage').hidden) try {
    const r = await fetch('/api/comptage/vue', {credentials: 'same-origin', headers: {'X-IA-Console': '1'}});
    if (r.status === 401) { fermerVue(); return afficherConnexion(); }
    let texte = etatVue || (imageVue ? 'Image figée : la suivante tarde.' : 'Préparation de la première image…');
    if (r.status === 200) {
      const image = {contenu: await r.blob(), date: r.headers.get('X-Date')}, l = new FileReader();
      await new Promise((ok, ko) => { l.onload = ok; l.onerror = ko; l.readAsDataURL(image.contenu); });
      if (carte.hidden) return;
      imageVue = image; $('#comptage-image').src = l.result;
      $('#comptage-image').hidden = $('#comptage-telecharger').disabled = false; texte = etatVue;
    }
    $('#comptage-vue-info').textContent = texte;
  } catch { $('#comptage-vue-info').textContent = 'La console ne répond pas.'; }
  clearTimeout(minuteurVue); minuteurVue = setTimeout(chargerVue, 3000);
}
function fermerVue() {
  clearTimeout(minuteurVue); imageVue = null; $('#comptage-image').removeAttribute('src');
  $('#comptage-vue').hidden = $('#comptage-image').hidden = $('#comptage-telecharger').disabled = true;
}
$('#comptage-voir').addEventListener('click', () => {
  $('#comptage-vue').hidden = false; $('#comptage-vue').scrollIntoView({behavior: 'smooth'}); chargerVue(); });
$('#comptage-adresse').textContent = location.origin + '/comptage';
$('#comptage-vue-fermer').addEventListener('click', fermerVue);
$('#comptage-telecharger').addEventListener('click', () => {
  if (!imageVue) return;
  const a = document.createElement('a'), url = URL.createObjectURL(imageVue.contenu);
  a.href = url; a.download = `comptage-${imageVue.date}.jpg`; a.click(); setTimeout(() => URL.revokeObjectURL(url), 10000); });
function ouvrirPageComptage(mode) {
  modeComptage = mode; saisieComptage = [];
  $('#comptage-page-titre').textContent = mode === 'zone' ? 'Dessiner la zone' : 'Compter à la main';
  $('#comptage-valider').textContent = mode === 'zone' ? 'Enregistrer la zone' : 'Calculer le bilan';
  $('#comptage-cadre').src = `/api/comptage/page?nom=${mode}&t=${Date.now()}`;
  $('#comptage-page').hidden = false; $('#comptage-page').scrollIntoView({behavior: 'smooth'});
}
function fermerPageComptage() { $('#comptage-page').hidden = true; $('#comptage-cadre').removeAttribute('src'); }
window.addEventListener('message', e => {
  if (e.source === $('#comptage-cadre').contentWindow && Array.isArray(e.data && e.data.comptage)) saisieComptage = e.data.comptage; });
$('#comptage').addEventListener('click', async e => {
  const b = e.target.closest('[data-comptage]'); if (!b) return;
  if (b.dataset.question && !confirm(b.dataset.question)) return;
  const action = b.dataset.comptage, r = await actionComptage({action}, b); if (!r) return;
  if (action === 'image') ouvrirPageComptage('zone');
  if (action === 'releve') ouvrirPageComptage('releve');
  if (action === 'effacer') { fermerPageComptage(); $('#comptage-bilan').hidden = true; } });
$('#comptage-fermer').addEventListener('click', fermerPageComptage);
$('#comptage-valider').addEventListener('click', async e => {
  const zone = modeComptage === 'zone';
  const r = await actionComptage(zone ? {action: 'zone', points: saisieComptage} : {action: 'bilan', comptes: saisieComptage}, e.target);
  if (!r) return;
  fermerPageComptage();
  if (!zone) { $('#comptage-bilan').textContent = r.sortie; $('#comptage-bilan').hidden = false; } });
for (const [id, action] of [['#f-comptage-camera', 'camera'], ['#f-comptage-reglages', 'regler'], ['#f-comptage-mesure', 'echantillonner']])
  $(id).addEventListener('submit', async e => { e.preventDefault();
    const f = e.target;
    if (action === 'echantillonner' && !confirm('Lancer une nouvelle mesure ? Les images de la mesure précédente sont effacées.')) return;
    if (await actionComptage({action, ...Object.fromEntries(new FormData(f))}, f.querySelector('button')) && action === 'camera') f.mdp.value = ''; });
$('#f-bascule-prendre').addEventListener('submit', e => { e.preventDefault();
  if (confirm("Donner les cartes au comptage ? Le modèle de discussion s'arrête jusqu'à l'heure choisie."))
    actionComptage({action: 'bascule_prendre', jusqua: e.target.jusqua.value}, e.target.querySelector('button')); });
$('#f-bascule-regler').addEventListener('submit', e => { e.preventDefault();
  const f = e.target, v = Object.fromEntries(new FormData(f)); delete v.jour;
  actionComptage({action: 'bascule_regler', ...v, actif: f.elements.actif.checked,
    jours: [...f.querySelectorAll('[name=jour]:checked')].map(c => c.value)}, f.querySelector('button')); });
setInterval(() => { if (!document.hidden && !$('#app').hidden && !$('#comptage').hidden) chargerComptage(); }, 3000);
$('[data-onglet=comptage]').addEventListener('click', chargerComptage);

// ---------------------------------------------------------------- prise en main par Claude
$('#claude-reconnecter').addEventListener('click', async e => {
  const b = e.target; b.disabled = true; $('#claude-connexion').hidden = true; message('Préparation de la connexion…');
  try {
    $('#claude-adresse').href = (await api('/api/claude/connexion', {action: 'demarrer'})).adresse;
    $('#f-claude').reset(); $('#claude-connexion').hidden = false; message('Ouvrez la page claude.ai, puis collez le code.');
  } catch (err) { message(err.message, true); }
  b.disabled = false; });
$('#f-claude').addEventListener('submit', async e => { e.preventDefault();
  const f = e.target, b = f.querySelector('.principal'); b.disabled = true; message('Connexion en cours…');
  try { message((await api('/api/claude/connexion', {action: 'terminer', reponse: f.reponse.value})).message); chargerConfig(); }
  catch (err) { message(err.message, true); }
  f.reset(); b.disabled = false; $('#claude-connexion').hidden = true; });
$('#claude-annuler').addEventListener('click', async () => { $('#claude-connexion').hidden = true; $('#f-claude').reset();
  try { await api('/api/claude/connexion', {action: 'annuler'}); } catch (err) { message(err.message, true); } });
function afficherClaude(x) {
  if (!x) return;
  const actif = x.service === 'active';
  const refaire = 'cliquez sur « Reconnecter le compte »';
  $('#claude-reconnecter').hidden = !x.installe;
  const fin = x.fin ? new Date(x.fin) : null, bientot = fin && fin - Date.now() < 3 * 86400e3;
  const compte = x.compte === 'expire' ? [`connexion expirée : ${refaire}`, 'etat-ko']
    : x.compte === 'absent' ? [`non connecté : ${refaire}`, 'etat-ko']
    : bientot ? [`connexion bientôt expirée (au plus tard le ${fin.toLocaleString('fr-FR')}) : ${refaire}`, 'etat-att']
    : [x.connexion || (x.installe ? 'pas encore connecté (sudo ia-claude-distance connecter)' : '–'), x.connexion ? '' : 'etat-att'];
  dl($('#etat-claude'), [
    ['Claude Code', x.installe ? `installé ${x.version ? '(' + x.version + ')' : ''}` : 'non installé', x.installe ? 'etat-ok' : ''],
    ['Compte claude.ai', ...compte],
    ['Service', actif ? `actif : « ${x.nom} » dans claude.ai/code` : 'coupé', actif ? 'etat-ok' : ''],
    ['Droits', x.acces === 'complet' ? 'administrateur (à remettre en limités après le dépannage)' : 'limités', x.acces === 'complet' ? 'etat-ko' : '']]);
}

// ---------------------------------------------------------------- VPN
function montrerQrVpn(nom, qr) {
  $('#vpn-qr-titre').textContent = `QR code de « ${nom} » : scannez-le dans l'application WireGuard`;
  $('#vpn-qr-image').src = 'data:image/svg+xml;base64,' + qr; $('#vpn-qr').hidden = false;
}
function afficherCertificat(c) {
  const actif = c && c.source;
  $('#cert-retirer').hidden = $('#cert-renouveler').hidden = !actif;
  if (!c) { dl($('#etat-certificat'), [['État', 'inconnu (ia-certificat absent ?)', 'etat-att']]); return; }
  const lignes = actif ? [['Certificat', `${c.source === 'tailscale' ? 'Tailscale' : 'Let\'s Encrypt'} · ${c.domaine}`, 'etat-ok'],
      ['Valable', `jusqu'au ${c.expire} (${c.jours_restants} jours), renouvelé automatiquement`, c.jours_restants != null && c.jours_restants < 15 ? 'etat-att' : ''],
      ['Console', `https://${c.domaine}:8443`], ['API', `https://${c.domaine}/v1`]]
    : [['Certificat', 'celui de la machine (auto-signé) : le navigateur affiche un avertissement', 'etat-att']];
  if (c.tailscale && c.tailscale.etat) lignes.push(['Tailscale', c.tailscale.etat === 'Running' ? `connecté (${c.tailscale.nom})` : c.tailscale.etat,
    c.tailscale.etat === 'Running' ? 'etat-ok' : 'etat-att']);
  if (c.tailscale && c.tailscale.lien) lignes.push(['Connexion Tailscale', c.tailscale.lien, 'etat-att']);
  dl($('#etat-certificat'), lignes);
  const f = $('#f-cert-le');
  if (c.source === 'letsencrypt') { f.domaine.value = c.domaine; f.email.value = c.email; f.dns.value = c.dns || 'ovh'; majCertDns(); }
}
function majCertDns() { const t = $('#f-cert-le').dns.value;
  document.querySelectorAll('#f-cert-le [data-dns]').forEach(e => e.hidden = e.dataset.dns !== t);
  $('#aide-cert-dns').textContent = t === 'ovh' ? 'Clés OVH : créez-les sur la page « createToken » de l\'API OVH (droits GET/POST/PUT/DELETE sur /domain/zone/*). Laissez vide pour garder celles déjà enregistrées.'
    : 'Jeton Cloudflare : Mon profil, Jetons d\'API, modèle « Modifier la zone DNS ». Laissez vide pour garder celui déjà enregistré.'; }
$('#f-cert-le').dns.onchange = majCertDns;
$('#f-cert-tailscale').addEventListener('submit', e => { e.preventDefault();
  lancerTache(api('/api/certificat-public', {action: 'tailscale', cle_auth: e.target.cle_auth.value})); e.target.cle_auth.value = ''; });
$('#f-cert-le').addEventListener('submit', e => { e.preventDefault(); const f = e.target, d = {action: 'letsencrypt'};
  for (const n of ['domaine', 'email', 'dns', 'cf_jeton', 'ovh_endpoint', 'ovh_ak', 'ovh_as', 'ovh_ck']) d[n] = f[n].value;
  lancerTache(api('/api/certificat-public', d)); ['cf_jeton', 'ovh_ak', 'ovh_as', 'ovh_ck'].forEach(n => f[n].value = ''); });
$('#cert-renouveler').onclick = () => lancerTache(api('/api/certificat-public', {action: 'renouveler'}));
$('#cert-retirer').onclick = () => { if (confirm('Revenir au seul certificat de la machine (avertissement du navigateur) ?'))
  lancerTache(api('/api/certificat-public', {action: 'retirer'})); };

function afficherVpn(v, appareils) {
  if (!v) return;
  const f = $('#f-vpn');
  if (v.adresse && !f.adresse.value) f.adresse.value = v.adresse;
  f.port.value = v.port || 51820;
  $('#vpn-desactiver').hidden = !v.active;
  f.querySelector('button.principal').textContent = v.active ? 'Mettre à jour' : 'Activer le VPN';
  dl($('#etat-vpn'), [['VPN', v.active ? `actif : ${v.adresse}, port UDP ${v.port}` : 'désactivé', v.active ? (v.interface ? 'etat-ok' : 'etat-att') : ''],
    ...(v.active && !v.interface ? [['Interface', 'pas encore montée (voir journalctl -u wg-quick@wg-ia)', 'etat-ko']] : []),
    ...(v.wireguard ? [] : [['WireGuard', 'absent (sudo apt install wireguard-tools)', 'etat-ko']])]);
  const zone = $('#vpn-appareils');
  if (!appareils.length) { zone.innerHTML = '<p class="discret">Aucun appareil.</p>'; return; }
  zone.replaceChildren(...appareils.map(a => {
    const l = document.createElement('div'); l.className = 'ligne-modele';
    const n = document.createElement('span'); n.textContent = `${a.nom} · ${a.ip}`;
    const i = document.createElement('small');
    i.textContent = a.il_y_a < 0 ? 'jamais connecté' : (a.il_y_a < 180 ? 'connecté' : `dernière connexion il y a ${Math.round(a.il_y_a / 60)} min`) +
      (a.recu ? ` · ${(a.recu / 1e6).toFixed(1)} Mo reçus` : '');
    n.append(i);
    const bs = document.createElement('div'); bs.className = 'boutons'; bs.style.marginTop = '0';
    const qr = document.createElement('button'); qr.type = 'button'; qr.className = 'petit'; qr.textContent = 'QR code';
    qr.onclick = async () => { try { montrerQrVpn(a.nom, (await api('/api/vpn/qr', {nom: a.nom})).qr); } catch (err) { message(err.message, true); } };
    const tel = document.createElement('a'); tel.className = 'bouton'; tel.textContent = 'Fichier'; tel.href = '/api/vpn/conf?nom=' + encodeURIComponent(a.nom);
    const sup = document.createElement('button'); sup.type = 'button'; sup.className = 'danger petit'; sup.textContent = 'Révoquer';
    sup.onclick = async () => { if (!confirm(`Révoquer « ${a.nom} » ? Il ne pourra plus se connecter.`)) return;
      try { message((await api('/api/vpn/supprimer', {nom: a.nom})).message); $('#vpn-qr').hidden = true; chargerConfig(); } catch (err) { message(err.message, true); } };
    bs.append(qr, tel, sup); l.append(n, bs); return l; }));
}
$('#f-vpn').addEventListener('submit', async e => { e.preventDefault();
  try { message((await api('/api/vpn/activer', {adresse: e.target.adresse.value, port: e.target.port.value})).message); chargerConfig(); }
  catch (err) { message(err.message, true); } });
$('#vpn-desactiver').onclick = async () => { if (!confirm('Désactiver le VPN ? Les appareils sont gardés.')) return;
  try { message((await api('/api/vpn/desactiver', {})).message); chargerConfig(); } catch (err) { message(err.message, true); } };
$('#f-vpn-appareil').addEventListener('submit', async e => { e.preventDefault();
  try { const r = await api('/api/vpn/ajouter', {nom: e.target.nom.value}); message(r.message); montrerQrVpn(e.target.nom.value, r.qr); e.target.reset(); chargerConfig(); }
  catch (err) { message(err.message, true); } });

// ---------------------------------------------------------------- diagnostic
function afficherDiagnostics(liste) {
  const zone = $('#liste-diagnostics');
  if (!liste.length) { zone.innerHTML = '<p class="discret">Aucun rapport.</p>'; return; }
  zone.replaceChildren(...liste.map(r => {
    const l = document.createElement('div'); l.className = 'ligne-modele';
    const n = document.createElement('span'); n.textContent = r.date;
    const i = document.createElement('small'); i.textContent = `${Math.max(1, Math.round(r.octets / 1024))} Ko · ${r.nom}`; n.append(i);
    const bs = document.createElement('div'); bs.className = 'boutons'; bs.style.marginTop = '0';
    const tel = document.createElement('a'); tel.className = 'bouton'; tel.textContent = 'Télécharger';
    tel.href = '/api/diagnostic/fichier?nom=' + encodeURIComponent(r.nom); tel.download = r.nom;
    const sup = document.createElement('button'); sup.type = 'button'; sup.className = 'danger petit'; sup.textContent = 'Supprimer';
    sup.onclick = async () => { try { message((await api('/api/diagnostic/supprimer', {nom: r.nom})).message); chargerConfig(); }
      catch (err) { message(err.message, true); } };
    bs.append(tel, sup); l.append(n, bs); return l;
  }));
}
$('#creer-diagnostic').onclick = () => lancerTache(api('/api/diagnostic/creer', {}));
let MOTEUR_PREREGLAGES = null;
function afficherInstalles(inv) {
  const zone = $('#liste-installes');
  if (inv && !MOTEUR_PREREGLAGES) MOTEUR_PREREGLAGES = inv.moteur || 'vllm';
  $$('.choix-moteur').forEach(b => { b.classList.toggle('actif', b.dataset.moteur === MOTEUR_PREREGLAGES);
    b.onclick = () => { MOTEUR_PREREGLAGES = b.dataset.moteur; afficherInstalles(inv); }; });
  if (!inv) { zone.innerHTML = '<p class="etat-ko">Inventaire indisponible.</p>'; return; }
  if (!inv.modeles.length) { zone.innerHTML = '<p class="discret">Aucun modèle téléchargé pour l\'instant : choisissez un profil ci-dessous, il sera téléchargé au premier lancement.</p>'; return; }
  zone.replaceChildren(...inv.modeles.map(m => {
    const bloc = document.createElement('div'); bloc.className = 'installe';
    const h = document.createElement('h3'); h.textContent = m.depot;
    if (m.actuel) { const b = document.createElement('span'); b.className = 'pastille etat-ok'; b.textContent = 'en service'; h.append(b); }
    const infos = document.createElement('small');
    infos.textContent = `${m.taille_go.toLocaleString('fr-FR')} Go · ${m.quantification}` + (m.moe ? ` · MoE ${m.moe} experts` : '') +
      ` · contexte jusqu'à ${m.contexte_max.toLocaleString('fr-FR')} tokens` + (m.mtp ? ' · MTP intégré' : '');
    bloc.append(h, infos);
    if (m.remarque) { const p = document.createElement('p'); p.className = 'etat-att'; p.textContent = m.remarque; bloc.append(p); }
    const grille = document.createElement('div'); grille.className = 'profils';
    const liste = (MOTEUR_PREREGLAGES === 'sglang' ? m.prereglages_sglang : m.prereglages) || [];
    const enPlace = m.actuel && inv.moteur === MOTEUR_PREREGLAGES ? m.prereglage_actuel : null;
    for (const p of liste) {
      const r = p.reglages, e = p.estimation;
      const b = document.createElement('button'); b.type = 'button'; b.className = 'profil';
      b.classList.toggle('choisi', enPlace === p.nom);
      const t = document.createElement('b'); t.textContent = p.titre;
      const d = document.createElement('span'); d.textContent = p.description;
      const det = document.createElement('span'); det.className = 'details';
      det.textContent = `${(+r.VLLM_MAX_LEN / 1024)}k tokens · cache ${r.VLLM_KV_DTYPE === 'fp8' ? 'FP8' : 'précision d\'origine'} · ` +
        `${r.VLLM_REPARTITION === 'dp' ? 'une copie par carte' : 'coupé sur les cartes'} · ${TEXTE_SPEC[r.VLLM_SPECULATIF] || r.VLLM_SPECULATIF} · ` +
        `place pour ~${e.requetes_courantes} requêtes de 4k tokens` + (r.VLLM_KV_RAM && r.VLLM_KV_RAM !== 'non' ? ' (plus le cache en mémoire vive)' : '');
      b.append(t, d, det);
      if (enPlace === p.nom) { const a = document.createElement('span'); a.className = 'details applique'; a.textContent = 'Appliqué'; b.append(a); }
      const nomMoteur = p.moteur === 'sglang' ? 'SGLang' : 'vLLM';
      b.onclick = () => {
        if (!confirm(`Appliquer « ${p.titre} » (${nomMoteur}) à ${m.depot} ? Le moteur redémarre (quelques minutes${p.moteur === 'sglang' ? ' ; 15 Go à télécharger la première fois' : ''}).`)) return;
        lancerTache(api('/api/config/prereglage', {depot: m.depot, nom: p.nom, moteur: p.moteur}));
      };
      grille.append(b);
    }
    if (liste.length) {
      const ajuster = document.createElement('button'); ajuster.type = 'button'; ajuster.className = 'lien';
      ajuster.textContent = 'Partir d\'un préréglage et l\'ajuster à la main';
      ajuster.onclick = () => { const p = liste.find(x => x.nom === (enPlace || 'equilibre')) || liste[0];
        remplirAvecPrereglage(p.reglages); $('#f-vllm').scrollIntoView({behavior: 'smooth'}); message('Réglages repris dans le formulaire : ajustez puis « Appliquer ».'); };
      bloc.append(grille, ajuster);
    }
    return bloc;
  }));
}
function remplirAvecPrereglage(r) {
  const f = $('#f-vllm');
  f.moteur.value = r.VLLM_MOTEUR || 'vllm';
  f.modele.value = r.VLLM_MODELE; f.contexte.value = r.VLLM_MAX_LEN; f.kv.value = r.VLLM_KV_DTYPE;
  f.options.value = (f.moteur.value === 'sglang' ? r.SGLANG_ARGS_SUP : r.VLLM_ARGS_SUP) || ''; majChampMoteur();
  f.max_seqs.value = r.VLLM_MAX_SEQS; f.max_batch.value = r.VLLM_MAX_BATCH_TOKENS; f.repartition.value = r.VLLM_REPARTITION;
  f.speculatif.value = r.VLLM_SPECULATIF; f.brouillon.value = r.VLLM_SPEC_BROUILLON; f.spec_tokens.value = r.VLLM_SPEC_TOKENS;
  f.async.value = r.VLLM_ASYNC; optionsKvRam(r.VLLM_KV_RAM || 'non'); majChampsAcceleration();
}
function afficherStats(st) {
  const actif = st && st.active, ok = actif && st.grafana === 'running';
  dl($('#etat-stats'), !st ? [['État', 'indisponible', 'etat-ko']] : !actif ? [['État', 'désactivées']] : [
    ['État', ok ? 'en service' : 'Grafana : ' + st.grafana, ok ? 'etat-ok' : 'etat-ko'],
    ['Collecte', st.prometheus === 'running' && st.systeme === 'running' && st.metriques !== 'failed' ? 'active' : 'incomplète (voir la recette)',
      st.prometheus === 'running' ? '' : 'etat-att'],
    ['Adresse', `https://${location.hostname}:${st.port}`], ['Compte', 'admin'], ['Mot de passe', '••••••••••']]);
  $('#lien-grafana').href = st ? `https://${location.hostname}:${st.port}/` : '#';
  $('#lien-grafana').hidden = $('#voir-mdp-grafana').hidden = $('#btn-mdp-grafana').hidden = !actif;
  $('#basculer-stats').textContent = actif ? 'Désactiver' : 'Activer les statistiques';
  $('#basculer-stats').className = actif ? '' : 'principal';
  $('#voir-mdp-grafana').onclick = () => { const dd = [...$('#etat-stats').querySelectorAll('dd')].pop();
    if (dd && st) dd.textContent = dd.textContent.startsWith('•') ? st.mot_de_passe : '••••••••••'; };
  $('#basculer-stats').onclick = () => {
    if (actif && !confirm('Désactiver les statistiques ? L\'historique est conservé et revient si vous les réactivez.')) return;
    lancerTache(api('/api/config/stats', {active: actif ? 'non' : 'oui'}).then(r => { setTimeout(chargerConfig, 20000); return r; }));
  };
}
function majChampReseaux() { $('#champ-reseaux').hidden = $('#f-parefeu').mode.value !== 'liste'; }
$('#f-parefeu').mode.onchange = majChampReseaux;
$('#f-parefeu').addEventListener('submit', async e => { e.preventDefault(); const f = e.target;
  if (f.mode.value === 'tout' && f.active.checked && !confirm('Ouvrir la console, SSH et Open WebUI à tout Internet ? Déconseillé.')) return;
  try { message((await api('/api/config/parefeu', {active: ouiNon(f.active.checked), mode: f.mode.value, reseaux: f.reseaux.value,
    api_partout: ouiNon(f.api_partout.checked)})).message); chargerConfig(); } catch (err) { message(err.message, true); } });
$('#f-alertes').addEventListener('submit', async e => { e.preventDefault(); const f = e.target, d = {};
  for (const el of f.elements) if (el.name) d[el.name] = el.type === 'checkbox' ? el.checked : el.value;
  try { message((await api('/api/config/alertes', d)).message); chargerConfig(); } catch (err) { message(err.message, true); } });
$('#generer-sujet').onclick = () => { const a = new Uint8Array(12); crypto.getRandomValues(a);
  $('#f-alertes').ntfy_sujet.value = 'ia-station-' + [...a].map(x => 'abcdefghijkmnpqrstuvwxyz23456789'[x % 32]).join(''); };
// ---------------------------------------------------------------- webhooks
const PUBLICS = {admin: 'administrateur', utilisateurs: 'utilisateurs'};
function libelleEvenements(liste) {
  if (!liste || !liste.length || liste.includes('*')) return 'tous les événements';
  return liste.join(', ');
}
function afficherWebhooks(c) {
  const evs = c.webhooks_evenements || [], zone = $('#evenements-webhook');
  if (!zone.children.length && evs.length) {
    zone.replaceChildren(...evs.filter(e => e.nom !== 'test').map(e => {
      const l = document.createElement('label'); l.className = 'case';
      const i = document.createElement('input'); i.type = 'checkbox'; i.name = 'ev'; i.value = e.nom; i.dataset.public = e.public;
      i.checked = e.public === 'admin';
      const t = document.createElement('span'); t.textContent = e.nom;
      const s = document.createElement('small'); s.textContent = `${e.description} (${PUBLICS[e.public] || e.public})`;
      l.append(i, t, s); return l; }));
  }
  const hooks = c.webhooks || [];
  $('#liste-webhooks').replaceChildren(...(hooks.length ? hooks.map(h => {
    const d = document.createElement('div'); d.className = 'webhook';
    const t = document.createElement('b'); t.textContent = h.nom;
    const etat = document.createElement('span'); etat.className = h.actif ? 'etat-ok' : 'etat-att';
    etat.textContent = h.actif ? ' actif' : ' coupé';
    const det = document.createElement('small');
    det.textContent = `${h.url} · ${h.format} · ${libelleEvenements(h.evenements)} · secret ${h.secret}`;
    const b = document.createElement('div'); b.className = 'boutons';
    const bouton = (texte, chemin, corps, confirmer, cls) => { const x = document.createElement('button'); x.type = 'button';
      x.className = 'petit' + (cls ? ' ' + cls : ''); x.textContent = texte;
      x.onclick = async () => { if (confirmer && !confirm(confirmer)) return;
        try { const r = await api(chemin, corps); message(r.message);
          if (r.secret) montrerSecret(h.nom, r.secret); chargerConfig(); } catch (err) { message(err.message, true); } };
      return x; };
    b.append(bouton('Tester', '/api/webhooks/tester', {id: h.id}),
             bouton(h.actif ? 'Couper' : 'Réactiver', '/api/webhooks/modifier', {id: h.id, actif: h.actif ? 'non' : 'oui'}),
             bouton('Nouveau secret', '/api/webhooks/secret', {id: h.id}, 'Remplacer le secret ? L\'application qui reçoit devra utiliser le nouveau.'),
             bouton('Supprimer', '/api/webhooks/supprimer', {id: h.id}, `Supprimer le webhook « ${h.nom} » ?`, 'danger'));
    d.append(t, etat, det, b); return d;
  }) : [elementListe('Aucun webhook.')]));
  const j = c.webhooks_journal || [];
  $('#journal-webhooks').replaceChildren(...(j.length ? j.map(l => elementListe(
    `${l.date} · ${l.nom} · ${l.evenement} : ${l.ok ? 'reçu' : 'échec'} (${l.detail}${l.essai > 1 ? ', essai ' + l.essai : ''})`,
    l.ok ? '' : 'etat-ko')) : [elementListe('aucun')]));
}
function montrerSecret(nom, secret) {
  const z = $('#secret-webhook'); z.replaceChildren();
  const p = document.createElement('p'); p.textContent = `Secret de signature de « ${nom} » (copiez-le maintenant, il ne sera plus affiché) :`;
  const c = document.createElement('code'); c.className = 'secret'; c.textContent = secret;
  z.append(p, c); z.hidden = false;
}
document.addEventListener('click', e => { const b = e.target.closest('[data-choix-evenements]'); if (!b) return;
  const choix = b.dataset.choixEvenements;
  $$('#evenements-webhook input').forEach(i => { i.checked = choix === 'tous' || i.dataset.public === choix; }); });
$('#f-webhook').addEventListener('submit', async e => { e.preventDefault(); const f = e.target;
  const evs = $$('#evenements-webhook input:checked').map(i => i.value);
  if (!evs.length) return message('Choisissez au moins un événement.', true);
  const tous = evs.length === $$('#evenements-webhook input').length;
  try { const r = await api('/api/webhooks/ajouter', {nom: f.nom.value, url: f.url.value, format: f.format.value,
      evenements: tous ? ['*'] : evs});
    message(r.message); montrerSecret(f.nom.value, r.secret); f.reset(); chargerConfig(); }
  catch (err) { message(err.message, true); } });
$('#ntfy-express').onclick = async () => {
  try { const r = await api('/api/alertes/ntfy-express', {});
    $('#ntfy-qr-sujet').textContent = r.sujet; $('#ntfy-qr-lien').href = r.lien; $('#ntfy-qr-app').href = r.lien_app;
    if (r.qr) $('#ntfy-qr-image').src = 'data:image/svg+xml;base64,' + r.qr;
    $('#ntfy-qr-image').hidden = !r.qr; $('#ntfy-qr').hidden = false; $('#ntfy-express').textContent = 'Afficher le QR code';
    message('Sujet ntfy enregistré. Scannez le QR code, abonnez-vous, puis envoyez un essai.'); chargerConfig(); }
  catch (err) { message(err.message, true); } };
$('#trouver-chat').onclick = async () => {
  try { const r = await api('/api/alertes/telegram-chat', {}); $('#f-alertes').telegram_chat.value = r.chats[0].id;
    message(`Conversation trouvée : ${r.chats[0].nom || r.chats[0].id}. Enregistrez, puis envoyez un essai.`); }
  catch (err) { message(err.message, true); } };

async function chargerJournal() {
  try { const j = await api('/api/journal?source=' + $('#source-journal').value);
    const p = $('#texte-journal'); p.textContent = j.texte; p.scrollTop = p.scrollHeight; } catch (err) { message(err.message, true); }
}
$('#source-journal').onchange = chargerJournal; $('#rafraichir-journal').onclick = chargerJournal;

async function demarrer() {
  try { await api('/api/etat'); } catch { return; }
  $('#connexion').hidden = true; $('#app').hidden = false;
  await Promise.all([rafraichir(), chargerConfig(), aideLimite()]);
  clearInterval(demarrer.t); demarrer.t = setInterval(rafraichir, 5000);
}
demarrer();
"""


# ================================================================ lancement

def demander_mot_de_passe():
    mdp = getpass.getpass("Mot de passe de la console web (8 caracteres minimum) : ")
    if len(mdp) < 8:
        sys.exit("8 caracteres minimum.")
    if getpass.getpass("Confirmez : ") != mdp:
        sys.exit("Les mots de passe different.")
    return hacher(mdp)


def oublier_mot_de_passe_initial():
    """Le mot de passe initial genere a l'installation n'est plus valable : fichier et ecran de connexion."""
    try:
        os.remove("/root/ia-console-mot-de-passe.txt")
    except OSError:
        pass
    banniere = "/etc/issue.d/ia-station.issue"
    try:
        with open(banniere, encoding="utf-8") as f:
            ancien = f.read()
        if "mot de passe" in ancien.lower():
            with open(banniere, "w", encoding="utf-8") as f:
                f.write("IA-Station : prete.\nConsole d'administration : https://\\4:8443\n\n")
    except OSError:
        pass


def main():
    if "--definir-mot-de-passe" in sys.argv:
        ecrire_conf(F_CONSOLE, {"IA_CONSOLE_HASH": demander_mot_de_passe()}, mode=0o600)
        oublier_mot_de_passe_initial()
        return print("Mot de passe enregistre (sudo systemctl restart ia-console pour fermer les sessions ouvertes).")
    if "--desactiver-2fa" in sys.argv:   # telephone perdu : depuis la machine (root)
        ecrire_conf(F_CONSOLE, {"IA_CONSOLE_TOTP": ""}, mode=0o600)
        return print("Double authentification désactivée (sudo systemctl restart ia-console).")
    if "--definir-mot-de-passe-sortie" in sys.argv:  # utilise par l'installateur
        return print(demander_mot_de_passe())
    if "--hacher" in sys.argv:  # utilise par l'installateur : lit le mot de passe sur l'entree standard
        return print(hacher(sys.stdin.readline().rstrip("\n")))
    c = lire_conf(F_CONSOLE)
    if not c.get("IA_CONSOLE_HASH"):
        sys.exit(f"Aucun mot de passe defini : sudo ia-console --definir-mot-de-passe")
    adresse, port = c.get("IA_CONSOLE_ECOUTE", "0.0.0.0"), int(c.get("IA_CONSOLE_PORT", "8443"))
    serveur = http.server.ThreadingHTTPServer((adresse, port), Console)
    serveur.daemon_threads = True
    cert, cle = f"{ETC}/console.crt", f"{ETC}/console.key"
    protocole = "http"
    if c.get("IA_CONSOLE_TLS", "oui") == "oui" and os.path.exists(cert):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(cert, cle)
        public = contexte_public()
        if public:
            # Certificat reconnu (ia-certificat) pour son nom ; l'auto-signe reste pour l'adresse IP et .local
            domaine, ctx_public = public
            ctx.sni_callback = lambda sock, nom, _ctx: setattr(sock, "context", ctx_public) if (nom or "").lower() == domaine else None
        serveur.socket = ctx.wrap_socket(serveur.socket, server_side=True)
        protocole = "https"
    print(f"Console IA-Station : {protocole}://{adresse}:{port}", flush=True)
    serveur.serve_forever()


if __name__ == "__main__":
    main()
