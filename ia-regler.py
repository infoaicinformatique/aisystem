#!/usr/bin/env python3
"""Reglage automatique du moteur d'inference : essaie plusieurs reglages et garde le plus rapide.

  ia-regler                         critere « equilibre » (un utilisateur ET plusieurs en parallele)
  ia-regler --critere un_flux       vitesse d'une requete seule (un utilisateur)
  ia-regler --critere paralleles    debit total avec 16 requetes en parallele (API, n8n)
  ia-regler --planifier [HH:MM]     lance le reglage la nuit prochaine (02:30 par defaut)
  ia-regler --annuler               annule le reglage planifie
  ia-regler --etat                  dernier rapport (--json pour la console)
  ia-regler --energie [--perte 5]   cherche la limite de consommation des cartes qui garde la vitesse
                                    a 5 % pres (reglable) en consommant le moins (quelques minutes)

Le modele et le moteur en service restent les memes ; sont essayes, un par un, a partir du meilleur
reglage trouve jusque-la :
  1. repartition : modele coupe sur les 2 cartes, ou une copie par carte (s'il tient sur une carte) ;
  2. decodage speculatif : aucun, DFlash ou EAGLE-3 (brouillon connu), MTP (si le modele l'a), n-gram ;
  3. nombre de tokens proposes a chaque passe (EAGLE-3, MTP, n-gram) ;
  4. cache KV : precision d'origine ou FP8.
Chaque essai redemarre le moteur (retour automatique s'il ne demarre pas) puis lance « ia bench ».
Un reglage n'est garde que s'il fait mieux de 3 % au moins (marge de mesure). Duree : 20 a 60 minutes.
Rapport : /var/lib/ia/reglage/dernier.txt et dernier.json (console, onglet Modele & inference).
"""
import datetime
import fcntl
import json
import math
import os
import subprocess
import sys
import time
import urllib.request

ETC = os.environ.get("IA_ETC", "/etc/ia")
CONF = os.environ.get("IA_VLLM_CONF", f"{ETC}/vllm.conf")
BIN = os.environ.get("IA_BIN", "/usr/local/bin")
ETAT = os.environ.get("IA_ETAT_DIR", "/var/lib/ia")
MESURES = os.environ.get("IA_MESURES", f"{ETAT}/mesures.tsv")
DOSSIER = f"{ETAT}/reglage"
VERROU = os.environ.get("IA_VERROU_MOTEUR", "/run/lock/ia-moteur.lock")
VLLM = os.environ.get("IA_VLLM", "http://127.0.0.1:8000")
MARGE = 1.03
CRITERES = {"equilibre": "un utilisateur et 16 requêtes en parallèle", "un_flux": "une requête seule",
            "paralleles": "16 requêtes en parallèle"}
NOMS_SPEC = {"non": "sans décodage spéculatif", "dflash": "DFlash", "eagle3": "EAGLE-3", "mtp": "MTP", "ngram": "n-gram"}


def journal(texte):
    print(f"{time.strftime('%F %T')} {texte}", flush=True)


def lire_conf(chemin):
    v = {}
    try:
        with open(chemin, encoding="utf-8") as f:
            for ligne in f:
                if "=" in ligne and not ligne.lstrip().startswith("#"):
                    k, val = ligne.split("=", 1)
                    v[k.strip()] = val.strip().strip('"')
    except OSError:
        pass
    return v


def ecrire_proposee(modifs):
    """Copie de la configuration en service avec les reglages de l'essai (lignes remplacees en place)."""
    with open(CONF, encoding="utf-8") as f:
        lignes = f.readlines()
    vus = set()
    for i, ligne in enumerate(lignes):
        k = ligne.split("=", 1)[0].strip()
        if k in modifs and not ligne.lstrip().startswith("#"):
            lignes[i] = f'{k}="{modifs[k]}"\n'
            vus.add(k)
    lignes += [f'{k}="{v}"\n' for k, v in modifs.items() if k not in vus]
    chemin = f"{CONF}.proposee"
    with open(chemin, "w", encoding="utf-8") as f:
        f.writelines(lignes)
    return chemin


def resume(r):
    rep = "1 copie par carte" if r.get("VLLM_REPARTITION") == "dp" else "coupé sur les cartes"
    spec = r.get("VLLM_SPECULATIF", "non")
    spec_txt = NOMS_SPEC.get(spec, spec) + (f" ({r.get('VLLM_SPEC_TOKENS')} tokens)" if spec not in ("non", "dflash") else "")
    kv = "cache FP8" if r.get("VLLM_KV_DTYPE") == "fp8" else "cache précision d'origine"
    return f"{rep}, {spec_txt}, {kv}"


def requetes_en_cours():
    try:
        with urllib.request.urlopen(f"{VLLM}/metrics", timeout=5) as r:
            texte = r.read().decode()
    except OSError:
        return 0
    return int(sum(float(l.split()[-1]) for l in texte.splitlines()
                   if l.startswith(("vllm:num_requests_running", "sglang:num_running_reqs"))))


def mesurer(moteur):
    """Lance ia bench ; renvoie (une requete, 16 en parallele) en tokens/s, ou None."""
    avant = nb_lignes()
    subprocess.run([f"{BIN}/ia", "bench"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1800)
    try:
        with open(MESURES, encoding="utf-8") as f:
            lignes = [l.rstrip("\n").split("\t") for l in f if l.strip()]
    except OSError:
        return None
    if len(lignes) <= avant:
        return None
    d = lignes[-1]
    if len(d) < 7 or (d[7] if len(d) > 7 else "vllm") != moteur:
        return None
    try:
        return float(d[5]), float(d[6])
    except ValueError:
        return None


def nb_lignes():
    try:
        with open(MESURES, encoding="utf-8") as f:
            return sum(1 for l in f if l.strip())
    except OSError:
        return 0


def score(mesure, critere):
    if not mesure:
        return 0.0
    un, par = mesure
    return {"un_flux": un, "paralleles": par}.get(critere, math.sqrt(max(un, 0) * max(par, 0)))


def appliquer(reglages):
    r = subprocess.run([f"{BIN}/ia-appliquer-vllm", ecrire_proposee(reglages)], capture_output=True, text=True,
                       env={**os.environ, "IA_VERROU_TENU": "1"})   # verrou du moteur deja tenu ici
    return r.returncode == 0


def modele_actuel():
    try:
        r = subprocess.run([f"{BIN}/ia-prereglages", "--json"], capture_output=True, text=True, timeout=120)
        inv = json.loads(r.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {}
    return next((m for m in inv.get("modeles", []) if m.get("actuel")), {})


def candidats_spec(conf, m):
    """Methodes de decodage speculatif possibles pour ce modele, avec leur brouillon."""
    options = {"non": {"VLLM_SPECULATIF": "non"}, "ngram": {"VLLM_SPECULATIF": "ngram", "VLLM_SPEC_TOKENS": "3"}}
    if m.get("mtp"):
        options["mtp"] = {"VLLM_SPECULATIF": "mtp", "VLLM_SPEC_TOKENS": "3"}
    brouillons = {}
    for p in (m.get("prereglages") or []):
        r = p.get("reglages", {})
        if r.get("VLLM_SPECULATIF") in ("dflash", "eagle3") and r.get("VLLM_SPEC_BROUILLON"):
            brouillons[r["VLLM_SPECULATIF"]] = r["VLLM_SPEC_BROUILLON"]
    if conf.get("VLLM_SPECULATIF") in ("dflash", "eagle3") and conf.get("VLLM_SPEC_BROUILLON"):
        brouillons[conf["VLLM_SPECULATIF"]] = conf["VLLM_SPEC_BROUILLON"]
    for methode, depot in brouillons.items():
        options[methode] = {"VLLM_SPECULATIF": methode, "VLLM_SPEC_BROUILLON": depot,
                            "VLLM_SPEC_TOKENS": "7" if methode == "dflash" else "3"}
    return options


def ecrire_rapport(rapport):
    os.makedirs(DOSSIER, exist_ok=True)
    with open(f"{DOSSIER}/dernier.json", "w", encoding="utf-8") as f:
        json.dump(rapport, f, ensure_ascii=False, indent=1)
    lignes = [f"Réglage automatique du {rapport['date']} : {rapport['modele']} ({rapport['moteur']})",
              f"Critère : {CRITERES[rapport['critere']]}", ""]
    for e in rapport["essais"]:
        val = f"{e['un_flux']:7.1f} tok/s seul  {e['paralleles']:8.1f} tok/s à 16" if e.get("un_flux") is not None else "      " + e["statut"]
        lignes.append(f"  {'*' if e.get('garde') else ' '} {val}   {e['resume']}")
    lignes += ["", rapport.get("conclusion", "")]
    with open(f"{DOSSIER}/dernier.txt", "w", encoding="utf-8") as f:
        f.write("\n".join(lignes) + "\n")


def regler(critere, forcer):
    verrou = open(VERROU, "w")
    try:
        fcntl.flock(verrou, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        journal("Une autre opération sur le moteur est en cours (réglage, comparaison ou mise à jour).")
        return 1
    if lire_conf(f"{ETC}/station.conf").get("IA_DEUX_MODELES") == "oui":
        journal("Mode « deux modèles » actif : désactivez-le avant le réglage automatique (une carte par modèle).")
        return 1
    if not forcer and requetes_en_cours():
        journal("Des requêtes sont en cours : réglage reporté (--forcer pour passer outre).")
        return 1
    conf = lire_conf(CONF)
    moteur = conf.get("VLLM_MOTEUR", "vllm")
    m = modele_actuel()
    cles = ("VLLM_REPARTITION", "VLLM_SPECULATIF", "VLLM_SPEC_BROUILLON", "VLLM_SPEC_TOKENS", "VLLM_KV_DTYPE")
    depart = {k: conf.get(k, "") for k in cles}
    depart["VLLM_SPECULATIF"] = {"oui": "ngram", "": "non"}.get(depart["VLLM_SPECULATIF"], depart["VLLM_SPECULATIF"])
    depart["VLLM_KV_DTYPE"] = depart["VLLM_KV_DTYPE"] or "auto"
    depart["VLLM_REPARTITION"] = depart["VLLM_REPARTITION"] or "tp"
    rapport = {"date": time.strftime("%Y-%m-%d %H:%M"), "critere": critere, "modele": conf.get("VLLM_MODELE", "?"),
               "moteur": "SGLang" if moteur == "sglang" else "vLLM", "essais": [], "en_cours": True}
    journal(f"Réglage automatique de {rapport['modele']} ({rapport['moteur']}), critère : {CRITERES[critere]}")

    def essai(reglages, appliquer_avant=True):
        e = {"reglages": reglages, "resume": resume(reglages)}
        rapport["essais"].append(e)
        journal(f"Essai {len(rapport['essais'])} : {e['resume']}")
        if appliquer_avant and not appliquer(reglages):
            e["statut"] = "ne démarre pas (configuration rétablie)"
            journal("  ne démarre pas : essai suivant")
            ecrire_rapport(rapport)
            return 0.0
        mes = mesurer(moteur)
        if not mes:
            e["statut"] = "mesure impossible"
            ecrire_rapport(rapport)
            return 0.0
        e["un_flux"], e["paralleles"] = mes
        e["score"] = round(score(mes, critere), 1)
        journal(f"  {mes[0]:.1f} tokens/s seul, {mes[1]:.1f} tokens/s à 16 en parallèle")
        ecrire_rapport(rapport)
        return e["score"]

    meilleur, meilleur_score = dict(depart), essai(dict(depart), appliquer_avant=False)
    if not meilleur_score:
        rapport.update(en_cours=False, conclusion="Le moteur ne répond pas : réglage impossible (journalctl -u vllm).")
        ecrire_rapport(rapport)
        journal(rapport["conclusion"])
        return 1
    meilleur_essai = rapport["essais"][0]

    def tenter(modifs):
        nonlocal meilleur, meilleur_score, meilleur_essai
        candidat = {**meilleur, **modifs}
        if all(candidat.get(k) == meilleur.get(k) for k in cles):
            return
        s = essai(candidat)
        if s > meilleur_score * MARGE:
            meilleur, meilleur_score, meilleur_essai = candidat, s, rapport["essais"][-1]

    # 1. repartition (une copie par carte seulement si un prereglage la propose : le modele tient sur une carte)
    une_carte = any(p.get("reglages", {}).get("VLLM_REPARTITION") == "dp" for p in (m.get("prereglages") or []))
    if int(conf.get("VLLM_TP", "1") or 1) > 1 and une_carte:
        tenter({"VLLM_REPARTITION": "dp" if meilleur["VLLM_REPARTITION"] != "dp" else "tp"})
    # 2. decodage speculatif
    for methode, modifs in candidats_spec(conf, m).items():
        if methode != meilleur["VLLM_SPECULATIF"]:
            tenter(modifs)
    # 3. tokens proposes par passe
    if meilleur["VLLM_SPECULATIF"] in ("eagle3", "mtp", "ngram"):
        actuel = int(meilleur.get("VLLM_SPEC_TOKENS") or 3)
        for n in sorted({2, 3, 5} - {actuel}):
            tenter({"VLLM_SPEC_TOKENS": str(n)})
    # 4. cache KV
    tenter({"VLLM_KV_DTYPE": "fp8" if meilleur["VLLM_KV_DTYPE"] != "fp8" else "auto"})

    # Le dernier essai n'est pas forcement le meilleur : on remet le meilleur
    dernier = rapport["essais"][-1]["reglages"]
    if any(dernier.get(k) != meilleur.get(k) for k in cles):
        journal(f"Retour au meilleur réglage : {resume(meilleur)}")
        if not appliquer(meilleur):
            journal("ATTENTION : le meilleur réglage ne redémarre plus ; la configuration précédente est en service.")
    meilleur_essai["garde"] = True
    gain = (meilleur_score / rapport["essais"][0]["score"] - 1) * 100 if rapport["essais"][0].get("score") else 0
    rapport["conclusion"] = (f"Gardé : {resume(meilleur)} ({gain:+.0f} % par rapport au réglage de départ)."
                             if meilleur_essai is not rapport["essais"][0] else
                             "Le réglage de départ était déjà le meilleur : il est conservé.")
    rapport["en_cours"] = False
    ecrire_rapport(rapport)
    journal(rapport["conclusion"])
    return 0


def planifier(heure):
    try:
        h, mi = (int(x) for x in heure.split(":"))
        assert 0 <= h < 24 and 0 <= mi < 60
    except (ValueError, AssertionError):
        print("Heure attendue au format HH:MM.", file=sys.stderr)
        return 1
    maintenant = datetime.datetime.now()
    quand = maintenant.replace(hour=h, minute=mi, second=0, microsecond=0)
    if quand <= maintenant:
        quand += datetime.timedelta(days=1)
    subprocess.run(["systemctl", "stop", "ia-regler-nuit.timer"], capture_output=True)
    subprocess.run(["systemctl", "reset-failed", "ia-regler-nuit.service", "ia-regler-nuit.timer"], capture_output=True)
    critere = lire_critere()
    r = subprocess.run(["systemd-run", "--unit", "ia-regler-nuit", "--on-calendar", quand.strftime("%Y-%m-%d %H:%M:00"),
                        "--timer-property=AccuracySec=1min", "--description", "IA-Station : reglage automatique planifie",
                        f"{BIN}/ia-regler", "--critere", critere], capture_output=True, text=True)
    if r.returncode:
        print(r.stderr.strip() or "Planification impossible.", file=sys.stderr)
        return 1
    print(f"Réglage automatique planifié le {quand.strftime('%d/%m à %H:%M')} (critère : {CRITERES[critere]}).")
    return 0


def lire_critere():
    for i, a in enumerate(sys.argv):
        if a == "--critere" and i + 1 < len(sys.argv):
            return sys.argv[i + 1]
    return "equilibre"


def etat(en_json):
    try:
        with open(f"{DOSSIER}/dernier.json", encoding="utf-8") as f:
            rapport = json.load(f)
    except (OSError, ValueError):
        rapport = None
    planifie = subprocess.run(["systemctl", "show", "ia-regler-nuit.timer", "-p", "NextElapseUSecRealtime", "--value"],
                              capture_output=True, text=True).stdout.strip()
    actif = subprocess.run(["systemctl", "is-active", "ia-regler-nuit.timer"], capture_output=True, text=True).stdout.strip()
    planifie = planifie if actif == "active" and planifie else None
    try:
        with open(f"{DOSSIER}/energie.json", encoding="utf-8") as f:
            energie = json.load(f)
    except (OSError, ValueError):
        energie = None
    if en_json:
        print(json.dumps({"rapport": rapport, "planifie": planifie, "energie": energie}, ensure_ascii=False))
        return 0
    if planifie:
        print(f"Planifié : {planifie}")
    try:
        with open(f"{DOSSIER}/dernier.txt", encoding="utf-8") as f:
            print(f.read(), end="")
    except OSError:
        print("Aucun réglage automatique n'a encore été fait.")
    return 0


# ================================================================ consommation des cartes

NVSMI = os.environ.get("IA_NVIDIA_SMI", "nvidia-smi")
STATION = f"{ETC}/station.conf"


def cartes():
    r = subprocess.run([NVSMI, "--query-gpu=index,power.limit,power.default_limit,power.min_limit,power.max_limit",
                        "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=30)
    res = []
    for l in r.stdout.strip().splitlines():
        p = [x.strip() for x in l.split(",")]
        try:
            res.append({"index": p[0], "limite": float(p[1]), "usine": float(p[2]), "mini": float(p[3]), "maxi": float(p[4])})
        except (ValueError, IndexError):
            pass
    return res


def fixer_limite(watts, liste):
    ok = True
    for c in liste:
        w = int(max(c["mini"], min(c["maxi"], watts)))
        ok &= subprocess.run([NVSMI, "-i", c["index"], "-pl", str(w)], capture_output=True, timeout=30).returncode == 0
    return ok


def puissance_totale():
    r = subprocess.run([NVSMI, "--query-gpu=power.draw", "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=10)
    try:
        return sum(float(x) for x in r.stdout.split())
    except ValueError:
        return 0.0


def mesurer_avec_puissance(moteur):
    """ia bench, en relevant chaque seconde la puissance des cartes pendant la mesure."""
    releves, fin = [], [False]

    def relever():
        while not fin[0]:
            releves.append(puissance_totale())
            time.sleep(1)
    import threading
    t = threading.Thread(target=relever, daemon=True)
    t.start()
    try:
        mes = mesurer(moteur)
    finally:
        fin[0] = True
        t.join(3)
    actifs = [w for w in releves if w > 0]
    # Seules les secondes ou les cartes travaillent comptent (pas l'attente entre les deux mesures)
    seuil = max(actifs) * 0.5 if actifs else 0
    charge = [w for w in actifs if w >= seuil]
    return mes, (sum(charge) / len(charge) if charge else 0.0)


def fixer_station(cle, valeur):
    lignes, vu = [], False
    try:
        with open(STATION, encoding="utf-8") as f:
            for l in f:
                if l.split("=", 1)[0].strip() == cle:
                    l, vu = f'{cle}="{valeur}"\n', True
                lignes.append(l)
    except OSError:
        pass
    if not vu:
        lignes.append(f'{cle}="{valeur}"\n')
    with open(STATION + ".tmp", "w", encoding="utf-8") as f:
        f.writelines(lignes)
    os.replace(STATION + ".tmp", STATION)


def regler_energie(critere, perte, forcer):
    verrou = open(VERROU, "w")
    try:
        fcntl.flock(verrou, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        journal("Une autre opération sur le moteur est en cours.")
        return 1
    if not forcer and requetes_en_cours():
        journal("Des requêtes sont en cours : réglage reporté (--forcer pour passer outre).")
        return 1
    liste = cartes()
    if not liste:
        journal("Cartes NVIDIA introuvables.")
        return 1
    moteur = lire_conf(CONF).get("VLLM_MOTEUR", "vllm")
    avant = max(c["limite"] for c in liste)
    usine = max(c["usine"] for c in liste)
    mini = max(c["mini"] for c in liste)
    paliers = [usine]
    w = usine - 50
    while w >= max(mini, usine * 0.5):
        paliers.append(w)
        w -= 50
    rapport = {"date": time.strftime("%Y-%m-%d %H:%M"), "critere": critere, "perte_max": perte, "usine": usine,
               "essais": [], "en_cours": True, "cartes": len(liste)}
    journal(f"Réglage de la consommation : {len(liste)} carte(s), limite d'usine {usine:.0f} W, paliers {', '.join(f'{p:.0f}' for p in paliers)} W")
    try:
        for p in paliers:
            if not fixer_limite(p, liste):
                rapport["essais"].append({"limite": p, "statut": "limite refusée par le pilote"})
                continue
            time.sleep(3)
            mes, watts = mesurer_avec_puissance(moteur)
            e = {"limite": p}
            if mes:
                e.update(un_flux=mes[0], paralleles=mes[1], watts=round(watts), score=round(score(mes, critere), 1),
                         tokens_par_joule=round(mes[1] / watts, 2) if watts else None)
                journal(f"  {p:.0f} W par carte : {mes[0]:.1f} tok/s seul, {mes[1]:.1f} tok/s à 16, {watts:.0f} W consommés")
            else:
                e["statut"] = "mesure impossible"
            rapport["essais"].append(e)
            with open(f"{DOSSIER}/energie.json", "w", encoding="utf-8") as f:
                json.dump(rapport, f, ensure_ascii=False, indent=1)
    except Exception:
        fixer_limite(avant, liste)
        raise
    mesures = [e for e in rapport["essais"] if e.get("score")]
    if not mesures:
        fixer_limite(avant, liste)
        rapport.update(en_cours=False, conclusion="Aucune mesure possible : limite d'origine rétablie.")
    else:
        reference = max(e["score"] for e in mesures)
        bons = [e for e in mesures if e["score"] >= reference * (1 - perte / 100)]
        choix = min(bons, key=lambda e: e["limite"])
        choix["garde"] = True
        fixer_limite(choix["limite"], liste)
        fixer_station("IA_LIMITE_W", str(int(choix["limite"])))   # reappliquee a chaque demarrage
        haut = next((e for e in mesures if e["limite"] == max(x["limite"] for x in mesures)), mesures[0])
        eco = (1 - choix["watts"] / haut["watts"]) * 100 if haut.get("watts") and choix.get("watts") else 0
        vit = (choix["score"] / haut["score"] - 1) * 100 if haut.get("score") else 0
        rapport["conclusion"] = (f"Limite gardée : {choix['limite']:.0f} W par carte : {eco:.0f} % de consommation en moins "
                                 f"pour {vit:+.1f} % de vitesse par rapport à {haut['limite']:.0f} W.")
    rapport["en_cours"] = False
    os.makedirs(DOSSIER, exist_ok=True)
    with open(f"{DOSSIER}/energie.json", "w", encoding="utf-8") as f:
        json.dump(rapport, f, ensure_ascii=False, indent=1)
    journal(rapport["conclusion"])
    return 0


def main():
    args = sys.argv[1:]
    if "--etat" in args:
        return etat("--json" in args)
    if "--annuler" in args:
        subprocess.run(["systemctl", "stop", "ia-regler-nuit.timer"], capture_output=True)
        print("Réglage planifié annulé.")
        return 0
    if os.geteuid() != 0 and "IA_VLLM_CONF" not in os.environ:
        print("Lancez avec sudo.", file=sys.stderr)
        return 1
    critere = lire_critere()
    if critere not in CRITERES:
        print("Critère : equilibre, un_flux ou paralleles.", file=sys.stderr)
        return 1
    if "--energie" in args:
        try:
            perte = float(args[args.index("--perte") + 1]) if "--perte" in args else 5.0
        except (ValueError, IndexError):
            perte = 5.0
        os.makedirs(DOSSIER, exist_ok=True)
        return regler_energie(critere, max(0.0, min(perte, 30.0)), "--forcer" in args)
    if "--planifier" in args:
        i = args.index("--planifier")
        heure = args[i + 1] if i + 1 < len(args) and ":" in args[i + 1] else "02:30"
        return planifier(heure)
    return regler(critere, "--forcer" in args)


if __name__ == "__main__":
    sys.exit(main())
