#!/usr/bin/env python3
"""Webhooks d'IA-Station : previent d'autres applications (n8n, Home Assistant, Slack, Discord,
Mattermost, Google Chat, un script maison...) quand quelque chose d'utile se produit sur la machine.

  ia-webhooks evenements [--json]             catalogue des evenements
  ia-webhooks liste [--json]                  webhooks configures (secrets masques)
  ia-webhooks ajouter --nom N --url U [--format json|slack|discord] [--evenements a,b|*]
                                              ajoute un webhook ; affiche son secret de signature (une fois)
  ia-webhooks modifier ID [--nom N] [--url U] [--format F] [--evenements a,b|*] [--actif oui|non]
  ia-webhooks supprimer ID
  ia-webhooks nouveau-secret ID               remplace le secret de signature (affiche le nouveau)
  ia-webhooks tester ID                       envoie un evenement « test » et affiche la reponse
  ia-webhooks emettre EVENEMENT TITRE [TEXTE] [--gravite info|alerte|critique|retour] [--donnees JSON] [--attendre]
                                              utilise par les autres outils ; rend la main tout de suite
  ia-webhooks journal [--json] [-n N]         derniers envois

Format « json » : POST application/json
  {"evenement", "titre", "texte", "gravite", "machine", "date", "livraison", "donnees": {...}}
  en-tetes : X-IA-Evenement, X-IA-Livraison, X-IA-Horodatage et
  X-IA-Signature = "sha256=" + HMAC-SHA256(secret, horodatage + "." + corps), a verifier par le recepteur.
Formats « slack » ({"text": ...}, aussi Mattermost, Google Chat, Rocket.Chat) et « discord » ({"content": ...}).

Un envoi rate est retente 2 fois (apres 10 s puis 60 s). Reglages : /etc/ia/webhooks.json (droits 600).
"""
import hashlib
import hmac
import json
import os
import secrets
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from urllib.parse import urlsplit

ETC = os.environ.get("IA_ETC", "/etc/ia")
JOURNAUX = os.environ.get("IA_JOURNAL_DIR", "/var/log/ia")
F_CONF = f"{ETC}/webhooks.json"
F_JOURNAL = f"{JOURNAUX}/webhooks.log"
FORMATS = ("json", "slack", "discord")
ESSAIS = (0, 10, 60)          # attente avant chaque essai, en secondes
JOURNAL_MAX = 400             # lignes gardees

# (evenement, public, description) : « admin » pour l'administrateur, « utilisateurs » pour ceux qui
# se servent de l'IA (equipe, application cliente)
EVENEMENTS = [
    ("moteur.pret", "utilisateurs", "Le modèle est chargé et répond (après un démarrage, une mise à jour, un changement de modèle)"),
    ("moteur.arret", "utilisateurs", "Le modèle ne répond plus (arrêt, panne, redémarrage)"),
    ("modele.change", "utilisateurs", "Un autre modèle est mis en service"),
    ("maintenance.prevue", "utilisateurs", "Redémarrage de la machine ou du moteur lancé depuis la console"),
    ("api.quota", "utilisateurs", "Une clé d'API atteint son quota de tokens du jour ou du mois"),
    ("alerte.nouvelle", "admin", "Problème détecté : carte graphique, température, disque, service en panne, onduleur…"),
    ("alerte.retablie", "admin", "Retour à la normale après une alerte"),
    ("maj.terminee", "admin", "Mise à jour réussie (vLLM, système, pilote, Open WebUI, outils d'IA-Station)"),
    ("maj.echec", "admin", "Mise à jour ratée (retour automatique à la version précédente pour vLLM)"),
    ("sauvegarde.reussie", "admin", "Sauvegarde automatique envoyée à sa destination"),
    ("sauvegarde.echec", "admin", "Sauvegarde automatique en échec"),
    ("securite.connexion", "admin", "Connexion réussie à la console d'administration"),
    ("securite.echec_connexion", "admin", "Mot de passe ou code de double authentification refusé sur la console"),
    ("api.cle", "admin", "Clé d'API créée, modifiée ou supprimée"),
    ("reseau.adresse", "admin", "L'adresse IP de la machine a changé"),
    ("indexation.terminee", "admin", "Indexation de nuit des documents terminée (fichiers indexés, en erreur, restants)"),
    ("lora.termine", "admin", "Entraînement d'un adaptateur LoRA terminé"),
    ("lora.echec", "admin", "Entraînement d'un adaptateur LoRA en échec"),
    ("rapport.hebdomadaire", "admin", "Rapport de la semaine : utilisation, consommation, mises à jour, sauvegardes, disques, alertes"),
    ("installation.terminee", "admin", "Installation d'IA-Station terminée (ou en échec)"),
    ("test", "admin", "Message d'essai envoyé depuis la console"),
]
NOMS = {e[0] for e in EVENEMENTS}


# ================================================================ configuration

def charger():
    try:
        with open(F_CONF, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d.get("webhooks"), list) else {"webhooks": []}
    except (OSError, ValueError, AttributeError):
        return {"webhooks": []}


def sauver(conf):
    os.makedirs(ETC, exist_ok=True)
    tmp = F_CONF + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(conf, f, ensure_ascii=False, indent=1)
    os.replace(tmp, F_CONF)


def url_stdin(o):
    """« --url - » : adresse lue sur l'entree standard (elle contient souvent un secret : pas en argument)."""
    if o.get("--url") == "-":
        o["--url"] = sys.stdin.readline().strip()


def verifier_url(url):
    p = urlsplit(url or "")
    if p.scheme not in ("http", "https") or not p.hostname or len(url) > 2000 or any(c in url for c in " \n\r\t"):
        raise ValueError("Adresse invalide : elle doit commencer par https:// (ou http:// sur le réseau local).")
    return url


def verifier_evenements(texte):
    if isinstance(texte, list):
        liste = [str(e).strip() for e in texte]
    else:
        liste = [e.strip() for e in str(texte or "*").split(",")]
    liste = [e for e in liste if e]
    if not liste or "*" in liste:
        return ["*"]
    inconnus = [e for e in liste if e not in NOMS and not (e.endswith(".*") and any(n.startswith(e[:-1]) for n in NOMS))]
    if inconnus:
        raise ValueError(f"Événement(s) inconnu(s) : {', '.join(inconnus)} (voir « ia-webhooks evenements »).")
    return sorted(set(liste))


def abonne(hook, evenement):
    if not hook.get("actif", True):
        return False
    for e in hook.get("evenements") or ["*"]:
        if e == "*" and evenement != "test":
            return True
        if e == evenement or (e.endswith(".*") and evenement.startswith(e[:-1])):
            return True
    return False


def public(hook, montrer_secret=False):
    h = {k: v for k, v in hook.items() if k != "secret"}
    h["secret"] = hook.get("secret", "") if montrer_secret else (hook.get("secret", "")[:6] + "…")
    return h


def trouver(conf, ident):
    for h in conf["webhooks"]:
        if h.get("id") == ident:
            return h
    raise SystemExit(f"Webhook « {ident} » introuvable (voir « ia-webhooks liste »).")


# ================================================================ envoi

def corps(hook, ev):
    """(octets, en-tetes) selon le format du webhook."""
    fmt = hook.get("format", "json")
    icone = {"critique": "🚨", "alerte": "⚠️", "retour": "✅"}.get(ev["gravite"], "ℹ️")
    if fmt == "slack":
        donnees = {"text": f"{icone} *{ev['titre']}*" + (f"\n{ev['texte']}" if ev["texte"] else "")}
    elif fmt == "discord":
        donnees = {"content": (f"{icone} **{ev['titre']}**" + (f"\n{ev['texte']}" if ev["texte"] else ""))[:1990]}
    else:
        donnees = ev
    brut = json.dumps(donnees, ensure_ascii=False).encode()
    horodatage = str(int(time.time()))
    entetes = {"Content-Type": "application/json", "User-Agent": "IA-Station-Webhook/1",
               "X-IA-Evenement": ev["evenement"], "X-IA-Livraison": ev["livraison"], "X-IA-Horodatage": horodatage}
    if hook.get("secret"):
        sig = hmac.new(hook["secret"].encode(), horodatage.encode() + b"." + brut, hashlib.sha256).hexdigest()
        entetes["X-IA-Signature"] = f"sha256={sig}"
    return brut, entetes


def poster(hook, ev):
    """Un essai ; renvoie (ok, detail)."""
    brut, entetes = corps(hook, ev)
    req = urllib.request.Request(hook["url"], data=brut, method="POST", headers=entetes)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return 200 <= r.status < 300, f"HTTP {r.status}"
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}"
    except Exception as e:   # reseau, DNS, certificat...
        return False, f"{type(e).__name__} : {e}"[:200]


def noter(hook, ev, ok, detail, essai):
    os.makedirs(JOURNAUX, exist_ok=True)
    ligne = json.dumps({"date": time.strftime("%Y-%m-%d %H:%M:%S"), "webhook": hook.get("id"), "nom": hook.get("nom"),
                        "evenement": ev["evenement"], "titre": ev["titre"], "ok": ok, "detail": detail, "essai": essai},
                       ensure_ascii=False)
    try:
        with open(F_JOURNAL, "a", encoding="utf-8") as f:
            f.write(ligne + "\n")
        with open(F_JOURNAL, encoding="utf-8") as f:
            lignes = f.readlines()
        if len(lignes) > JOURNAL_MAX * 1.25:
            with open(F_JOURNAL + ".tmp", "w", encoding="utf-8") as f:
                f.writelines(lignes[-JOURNAL_MAX:])
            os.replace(F_JOURNAL + ".tmp", F_JOURNAL)
    except OSError:
        pass


def livrer(hook, ev, essais=ESSAIS):
    ok, detail = False, ""
    for n, attente in enumerate(essais, 1):
        if attente:
            time.sleep(attente)
        ok, detail = poster(hook, ev)
        noter(hook, ev, ok, detail, n)
        if ok:
            break
    return ok, detail


def evenement(nom, titre, texte="", gravite="info", donnees=None):
    return {"evenement": nom, "titre": titre, "texte": texte or "", "gravite": gravite,
            "machine": socket.gethostname(), "date": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "livraison": str(uuid.uuid4()), "donnees": donnees or {}}


def emettre(nom, titre, texte="", gravite="info", donnees=None, attendre=False):
    hooks = [h for h in charger()["webhooks"] if abonne(h, nom)]
    if not hooks:
        return 0
    ev = evenement(nom, titre, texte, gravite, donnees)
    if not attendre:
        # Detache : l'outil appelant (console, alertes, routeur) ne doit jamais attendre un service distant
        if os.fork():
            return 0
        os.setsid()
        if os.fork():
            os._exit(0)
        devnull = os.open(os.devnull, os.O_RDWR)
        for fd in (0, 1, 2):
            os.dup2(devnull, fd)
        tous_livrer(hooks, ev)
        os._exit(0)
    return 0 if all(tous_livrer(hooks, ev)) else 1


def tous_livrer(hooks, ev):
    """En parallele : un destinataire lent ou en panne ne retarde pas les autres."""
    resultats = [False] * len(hooks)

    def un(i, h):
        resultats[i] = livrer(h, ev)[0]
    fils = [threading.Thread(target=un, args=(i, h)) for i, h in enumerate(hooks)]
    for t in fils:
        t.start()
    for t in fils:
        t.join()
    return resultats


# ================================================================ ligne de commande

def options(args, connues):
    vals, reste = {}, []
    i = 0
    while i < len(args):
        a = args[i]
        if a in connues:
            if connues[a]:
                if i + 1 >= len(args):
                    raise SystemExit(f"Valeur manquante après {a}")
                vals[a] = args[i + 1]
                i += 1
            else:
                vals[a] = True
        else:
            reste.append(a)
        i += 1
    return vals, reste


def main():
    args = sys.argv[1:]
    cmd = args.pop(0) if args else ""
    sortie_json = "--json" in args
    args = [a for a in args if a != "--json"]
    try:
        if cmd == "evenements":
            if sortie_json:
                print(json.dumps([{"nom": n, "public": p, "description": d} for n, p, d in EVENEMENTS], ensure_ascii=False))
            else:
                for n, p, d in EVENEMENTS:
                    print(f"{n:26} {p:13} {d}")
            return 0
        if cmd == "liste":
            hooks = [public(h) for h in charger()["webhooks"]]
            if sortie_json:
                print(json.dumps(hooks, ensure_ascii=False))
            else:
                for h in hooks:
                    print(f"{h['id']}  {'actif ' if h.get('actif', True) else 'coupé '} {h.get('format', 'json'):8} "
                          f"{h.get('nom', '')} -> {h['url']}  [{', '.join(h.get('evenements') or ['*'])}]")
                if not hooks:
                    print("Aucun webhook.")
            return 0
        if cmd == "ajouter":
            o, _ = options(args, {"--nom": 1, "--url": 1, "--format": 1, "--evenements": 1})
            url_stdin(o)
            fmt = o.get("--format", "json")
            if fmt not in FORMATS:
                raise ValueError(f"Format inconnu : {fmt} ({', '.join(FORMATS)})")
            conf = charger()
            if len(conf["webhooks"]) >= 20:
                raise ValueError("20 webhooks au plus.")
            hook = {"id": secrets.token_hex(4), "nom": (o.get("--nom") or "webhook")[:60], "url": verifier_url(o.get("--url")),
                    "format": fmt, "evenements": verifier_evenements(o.get("--evenements", "*")),
                    "secret": secrets.token_urlsafe(24), "actif": True, "cree": time.strftime("%Y-%m-%d %H:%M")}
            conf["webhooks"].append(hook)
            sauver(conf)
            print(json.dumps(public(hook, True), ensure_ascii=False) if sortie_json else
                  f"Webhook {hook['id']} ajouté. Secret de signature (à copier dans l'application qui reçoit) : {hook['secret']}")
            return 0
        if cmd == "modifier" and args:
            ident = args.pop(0)
            o, _ = options(args, {"--nom": 1, "--url": 1, "--format": 1, "--evenements": 1, "--actif": 1})
            url_stdin(o)
            conf = charger()
            h = trouver(conf, ident)
            if "--nom" in o:
                h["nom"] = o["--nom"][:60] or h["nom"]
            if "--url" in o:
                h["url"] = verifier_url(o["--url"])
            if "--format" in o:
                if o["--format"] not in FORMATS:
                    raise ValueError(f"Format inconnu : {o['--format']}")
                h["format"] = o["--format"]
            if "--evenements" in o:
                h["evenements"] = verifier_evenements(o["--evenements"])
            if "--actif" in o:
                h["actif"] = o["--actif"] == "oui"
            sauver(conf)
            print(f"Webhook {ident} modifié.")
            return 0
        if cmd == "supprimer" and args:
            conf = charger()
            trouver(conf, args[0])
            conf["webhooks"] = [h for h in conf["webhooks"] if h.get("id") != args[0]]
            sauver(conf)
            print(f"Webhook {args[0]} supprimé.")
            return 0
        if cmd == "nouveau-secret" and args:
            conf = charger()
            h = trouver(conf, args[0])
            h["secret"] = secrets.token_urlsafe(24)
            sauver(conf)
            print(json.dumps({"id": h["id"], "secret": h["secret"]}) if sortie_json else f"Nouveau secret : {h['secret']}")
            return 0
        if cmd == "tester" and args:
            h = trouver(charger(), args[0])
            ev = evenement("test", "Message d'essai", "Les webhooks d'IA-Station fonctionnent.", "info",
                           {"exemple": True})
            ok, detail = livrer(h, ev, essais=(0,))
            print(f"{h.get('nom')} : {'reçu' if ok else 'ÉCHEC'} ({detail})")
            return 0 if ok else 1
        if cmd == "emettre" and len(args) >= 2:
            o, reste = options(args, {"--gravite": 1, "--donnees": 1, "--attendre": 0})
            if not reste or reste[0] not in NOMS:
                raise ValueError(f"Événement inconnu : {reste[0] if reste else ''}")
            donnees = json.loads(o["--donnees"]) if o.get("--donnees") else {}
            return emettre(reste[0], reste[1] if len(reste) > 1 else reste[0], reste[2] if len(reste) > 2 else "",
                           o.get("--gravite", "info"), donnees, bool(o.get("--attendre")))
        if cmd == "journal":
            o, _ = options(args, {"-n": 1})
            n = max(1, min(int(o.get("-n", 30)), JOURNAL_MAX))
            try:
                with open(F_JOURNAL, encoding="utf-8") as f:
                    lignes = [json.loads(l) for l in f.readlines()[-n:] if l.strip()]
            except (OSError, ValueError):
                lignes = []
            lignes.reverse()
            if sortie_json:
                print(json.dumps(lignes, ensure_ascii=False))
            else:
                for l in lignes:
                    print(f"{l['date']}  {'OK   ' if l['ok'] else 'ECHEC'} {l['nom']:20} {l['evenement']:24} {l['detail']}")
            return 0
    except ValueError as e:
        print(e, file=sys.stderr)
        return 2
    print(__doc__.strip())
    return 1


if __name__ == "__main__":
    sys.exit(main())
