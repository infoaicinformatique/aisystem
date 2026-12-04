#!/usr/bin/env python3
"""Rapport hebdomadaire d'IA-Station : utilisation, disponibilite, consommation, mises a jour,
sauvegardes, disques et alertes de la semaine.

  ia-rapport apercu [--json] [--jours N]   affiche le rapport (7 jours par defaut)
  ia-rapport envoyer [--si-active]         l'envoie sur les canaux des alertes (ntfy, Telegram, e-mail)
                                           et aux webhooks abonnes a « rapport.hebdomadaire »

Envoye chaque lundi a 8 h (ia-rapport.timer) si IA_RAPPORT_HEBDO="oui" dans /etc/ia/alertes.conf.
IA_RAPPORT_PRIX_KWH (par exemple 0.25) ajoute le cout estime de l'electricite des cartes.
Chaque rapport est garde dans /var/lib/ia/rapports (12 derniers).
"""
import glob
import gzip
import importlib.machinery
import importlib.util
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request

ETC = os.environ.get("IA_ETC", "/etc/ia")
ETAT_DIR = os.environ.get("IA_ETAT_DIR", "/var/lib/ia")
BIN = os.environ.get("IA_BIN", "/usr/local/bin")
ROUTEUR = os.environ.get("IA_ROUTEUR", "http://127.0.0.1:8100")
PROMETHEUS = os.environ.get("IA_PROMETHEUS", "http://127.0.0.1:9090")
HISTORIQUE_APT = os.environ.get("IA_APT_HISTORIQUE", "/var/log/apt/history.log")
DOSSIER = os.path.join(ETAT_DIR, "rapports")
GARDES = 12
INTERVALLE_PROMETHEUS = 15   # secondes entre deux mesures (ia-stats)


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


def outil(*args, timeout=60):
    try:
        r = subprocess.run([f"{BIN}/{args[0]}", *args[1:]], capture_output=True, text=True, timeout=timeout)
        return json.loads(r.stdout or "null")
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None


def http_json(url, timeout=15):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.load(r)
    except Exception:
        return None


def prometheus(requete):
    """Valeur scalaire d'une requete PromQL, ou None (statistiques non activees, pas de donnees)."""
    d = http_json(f"{PROMETHEUS}/api/v1/query?" + urllib.parse.urlencode({"query": requete}))
    try:
        return float(d["data"]["result"][0]["value"][1])
    except (TypeError, KeyError, IndexError, ValueError):
        return None


def nombre(n):
    """1234567 -> « 1,2 M » ; 12345 -> « 12 k »."""
    if n is None:
        return "?"
    for seuil, suffixe in ((1e9, " G"), (1e6, " M"), (1e3, " k")):
        if n >= seuil:
            v = n / seuil
            return (f"{v:.1f}".replace(".", ",") if v < 10 else f"{v:.0f}") + suffixe
    return str(int(n))


# ================================================================ collecte

def utilisation(jours):
    conso = http_json(f"{ROUTEUR}/conso?jours={jours}")
    if conso is None:
        return {"disponible": False}
    cles, total = [], {"requetes": 0, "entree": 0, "sortie": 0, "erreurs": 0}
    modeles = {}
    for cle, r in conso.items():
        p = r.get("periode") or {}
        for k in total:
            total[k] += p.get(k, 0)
        cles.append({"cle": cle, "requetes": p.get("requetes", 0), "tokens": p.get("entree", 0) + p.get("sortie", 0)})
        for m, t in (r.get("modeles") or {}).items():
            modeles[m] = modeles.get(m, 0) + t
    cles.sort(key=lambda c: -c["tokens"])
    return {"disponible": True, **total, "cles": cles, "modeles": dict(sorted(modeles.items(), key=lambda x: -x[1]))}


def mesures(jours):
    """Disponibilite du moteur, energie et temperature des cartes (statistiques Grafana/Prometheus)."""
    p = f"{jours}d"
    dispo = prometheus(f'avg_over_time(up{{job="vllm",instance="127.0.0.1:8000"}}[{p}])')
    energie = prometheus(f"sum(sum_over_time(ia_gpu_power_watts[{p}])) * {INTERVALLE_PROMETHEUS} / 3600000")
    couverture = prometheus(f"max(count_over_time(ia_gpu_power_watts[{p}])) * {INTERVALLE_PROMETHEUS} / 3600")
    return {
        "disponible": dispo is not None or energie is not None,
        "moteur_dispo_pct": round(dispo * 100, 1) if dispo is not None else None,
        "energie_kwh": round(energie, 1) if energie is not None else None,
        "heures_mesurees": round(couverture) if couverture is not None else None,
        "puissance_moy_w": round(prometheus(f"sum(avg_over_time(ia_gpu_power_watts[{p}]))") or 0) or None,
        "temp_max": prometheus(f"max(max_over_time(ia_gpu_temperature_celsius[{p}]))"),
        "utilisation_pct": (lambda u: round(u * 100) if u is not None else None)(
            prometheus(f"avg(avg_over_time(ia_gpu_utilization_ratio[{p}]))")),
        "tokens_par_s": (lambda t: round(t) if t is not None else None)(prometheus(
            f"max(max_over_time((sum(rate(vllm:generation_tokens_total[5m])) or sum(rate(sglang:generation_tokens_total[5m])))[{p}:5m]))")),
    }


def lignes_apt():
    """Lignes de l'historique d'apt, fichiers tournes compris (les plus anciens d'abord)."""
    fichiers = sorted(glob.glob(HISTORIQUE_APT + ".*"), key=lambda f: -os.path.getmtime(f)) + [HISTORIQUE_APT]
    for chemin in fichiers:
        try:
            ouvrir = gzip.open if chemin.endswith(".gz") else open
            with ouvrir(chemin, "rt", encoding="utf-8", errors="replace") as f:
                yield from f
        except OSError:
            continue


def mises_a_jour(depuis):
    paquets, sessions, notables = 0, 0, []
    date = None
    for ligne in lignes_apt():
        if ligne.startswith("Start-Date:"):
            try:
                date = time.mktime(time.strptime(ligne.split(":", 1)[1].strip(), "%Y-%m-%d  %H:%M:%S"))
            except ValueError:
                date = None
            if date and date >= depuis:
                sessions += 1
        elif date and date >= depuis and ligne.startswith(("Upgrade:", "Install:")):
            noms = re.findall(r"(?:^|\), )([A-Za-z0-9.+-]+):\S+ \(", ligne.split(":", 1)[1].strip())
            paquets += len(noms)
            notables += [n for n in noms if re.match(r"(linux-image|nvidia-driver|nvidia-kernel|docker|containerd)", n)]
    attente = subprocess.run(["sh", "-c", "apt list --upgradable 2>/dev/null | tail -n +2 | wc -l"],
                             capture_output=True, text=True).stdout.strip()
    maj_vllm = None
    try:
        chemin = f"{ETAT_DIR}/maj-vllm.etat"
        if os.path.getmtime(chemin) >= depuis:
            maj_vllm = open(chemin, encoding="utf-8").read().strip()
    except OSError:
        pass
    return {"sessions": sessions, "paquets": paquets, "notables": sorted(set(notables)),
            "en_attente": int(attente) if attente.isdigit() else None,
            "redemarrage": os.path.exists(os.environ.get("IA_REBOOT_FLAG", "/var/run/reboot-required")),
            "vllm": maj_vllm, "outils": (open("/opt/ia-station/VERSION").read().strip() if os.path.exists("/opt/ia-station/VERSION") else None)}


def alertes(depuis):
    etat = lire_json(f"{ETAT_DIR}/alertes/etat.json", {}) or {}
    semaine = []
    for h in etat.get("historique") or []:
        try:
            if time.mktime(time.strptime(h["date"], "%Y-%m-%d %H:%M")) >= depuis:
                semaine.append(h)
        except (KeyError, ValueError):
            continue
    en_cours = [p.get("titre") for p in (etat.get("problemes") or {}).values() if p.get("envoye")]
    return {"envoyees": len([h for h in semaine if h.get("gravite") != "retour"]),
            "critiques": len([h for h in semaine if h.get("gravite") == "critique"]),
            "titres": [h.get("titre") for h in semaine if h.get("gravite") != "retour"][:6],
            "en_cours": en_cours}


def collecter(jours=7):
    maintenant = time.time()
    depuis = maintenant - jours * 86400
    vllm = lire_conf(f"{ETC}/vllm.conf")
    disque = shutil.disk_usage("/")
    try:
        demarre = time.time() - float(open("/proc/uptime").read().split()[0])
    except (OSError, ValueError):
        demarre = None
    return {
        "machine": socket.gethostname(), "jours": jours,
        "du": time.strftime("%d/%m/%Y", time.localtime(depuis)), "au": time.strftime("%d/%m/%Y", time.localtime(maintenant)),
        "modele": vllm.get("VLLM_MODELE", "?"), "moteur": vllm.get("VLLM_MOTEUR", "vllm"),
        "allume_depuis": time.strftime("%d/%m/%Y %H:%M", time.localtime(demarre)) if demarre else None,
        "utilisation": utilisation(jours), "mesures": mesures(jours), "maj": mises_a_jour(depuis),
        "sauvegarde": outil("ia-sauvegarde-auto", "etat", "--json", timeout=20),
        "disques": outil("ia-disques", "etat", "--json", "--cache", "3600", timeout=120),
        "espace": {"libre_go": round(disque.free / 1e9), "libre_pct": round(100 * disque.free / disque.total)},
        "alertes": alertes(depuis),
    }


# ================================================================ mise en forme

def texte(r, prix_kwh=None):
    L = [f"Semaine du {r['du']} au {r['au']} · {r['modele']} ({r['moteur']})"]
    u = r["utilisation"]
    L.append("")
    if u.get("disponible"):
        L.append(f"Utilisation : {nombre(u['requetes'])} requêtes, {nombre(u['entree'])} tokens lus, "
                 f"{nombre(u['sortie'])} tokens écrits" + (f", {u['erreurs']} erreur(s)" if u["erreurs"] else ""))
        for c in u["cles"][:5]:
            L.append(f"  - {c['cle']} : {nombre(c['requetes'])} requêtes, {nombre(c['tokens'])} tokens")
    else:
        L.append("Utilisation : routeur injoignable (sudo systemctl status ia-routeur)")
    m = r["mesures"]
    if m.get("disponible"):
        if m["moteur_dispo_pct"] is not None:
            L.append(f"Moteur disponible {str(m['moteur_dispo_pct']).replace('.', ',')} % du temps"
                     + (f", pointe à {m['tokens_par_s']} tokens/s" if m.get("tokens_par_s") else ""))
        if m["energie_kwh"] is not None:
            cout = f" (≈ {m['energie_kwh'] * prix_kwh:.2f} €)".replace(".", ",") if prix_kwh else ""
            mesure = f" sur {m['heures_mesurees']} h mesurées" if m.get("heures_mesurees") and m["heures_mesurees"] < r["jours"] * 24 - 6 else ""
            ligne = f"Cartes graphiques : {str(m['energie_kwh']).replace('.', ',')} kWh{cout}{mesure}"
            if m.get("puissance_moy_w"):
                ligne += f", {m['puissance_moy_w']} W en moyenne"
            if m.get("utilisation_pct") is not None:
                ligne += f", utilisation {m['utilisation_pct']} %"
            if m.get("temp_max") is not None:
                ligne += f", {m['temp_max']:.0f} °C au plus"
            L.append(ligne)
    else:
        L.append("Disponibilité et consommation : activez les statistiques (console, onglet Tableau de bord)")
    j = r["maj"]
    L.append("")
    maj = f"Mises à jour : {j['paquets']} paquet(s) en {j['sessions']} fois" if j["paquets"] else "Mises à jour : aucune cette semaine"
    if j["notables"]:
        maj += f" (dont {', '.join(j['notables'][:4])})"
    L.append(maj)
    if j.get("vllm"):
        L.append(f"  - vLLM : {j['vllm']}")
    if j.get("en_attente"):
        L.append(f"  - {j['en_attente']} en attente (console, onglet Mises à jour)")
    if j.get("redemarrage"):
        L.append("  - redémarrage nécessaire pour finir une mise à jour")
    s = r.get("sauvegarde") or {}
    if s.get("active"):
        L.append(f"Sauvegarde : dernière le {s.get('derniere', '?')} : " + ("réussie" if s.get("ok") else f"ÉCHEC ({s.get('message', '')})"))
    else:
        L.append("Sauvegarde automatique : désactivée (console, onglet Mises à jour)")
    d = r.get("disques") or {}
    for x in d.get("disques") or []:
        graves = [p["texte"] for p in x.get("problemes") or [] if p.get("gravite") != "info"]
        etat = "EN ÉCHEC" if x.get("smart_ok") is False else ("à surveiller : " + "; ".join(graves) if graves else "bon état")
        usure = f", usure {x['usure']} %" if x.get("usure") is not None else ""
        L.append(f"Disque {x['disque']} : {etat}{usure}")
    L.append(f"Espace libre : {r['espace']['libre_go']} Go ({r['espace']['libre_pct']} %)")
    a = r["alertes"]
    L.append("")
    if a["envoyees"]:
        L.append(f"Alertes : {a['envoyees']} cette semaine" + (f" dont {a['critiques']} critique(s)" if a["critiques"] else ""))
        L += [f"  - {t}" for t in a["titres"]]
    else:
        L.append("Alertes : aucune cette semaine")
    if a["en_cours"]:
        L.append("Toujours en cours : " + " ; ".join(a["en_cours"][:4]))
    return "\n".join(L)


def gravite(r):
    d = r.get("disques") or {}
    if any(p.get("gravite") == "critique" for x in d.get("disques") or [] for p in x.get("problemes") or []) \
            or r["alertes"]["en_cours"] or ((r.get("sauvegarde") or {}).get("active") and not (r.get("sauvegarde") or {}).get("ok")):
        return "alerte"
    return "info"


def archiver(r, corps):
    os.makedirs(DOSSIER, exist_ok=True)
    nom = os.path.join(DOSSIER, time.strftime("%Y-%m-%d"))
    with open(nom + ".txt", "w", encoding="utf-8") as f:
        f.write(corps + "\n")
    with open(nom + ".json", "w", encoding="utf-8") as f:
        json.dump(r, f, ensure_ascii=False)
    for ancien in sorted(glob.glob(os.path.join(DOSSIER, "*.txt")))[:-GARDES]:
        for ext in (".txt", ".json"):
            try:
                os.remove(ancien[:-4] + ext)
            except OSError:
                pass


def module_alertes():
    chemin = os.environ.get("IA_ALERTES_MODULE", f"{BIN}/ia-alertes")
    chargeur = importlib.machinery.SourceFileLoader("ia_alertes", chemin)
    spec = importlib.util.spec_from_loader("ia_alertes", chargeur)
    m = importlib.util.module_from_spec(spec)
    chargeur.exec_module(m)
    return m


def envoyer(si_active):
    conf = lire_conf(f"{ETC}/alertes.conf")
    if si_active and conf.get("IA_RAPPORT_HEBDO", "oui") != "oui":
        print("Rapport hebdomadaire désactivé (IA_RAPPORT_HEBDO dans /etc/ia/alertes.conf).")
        return 0
    prix = conf.get("IA_RAPPORT_PRIX_KWH", "").replace(",", ".")
    r = collecter(7)
    corps = texte(r, float(prix) if re.fullmatch(r"\d+(\.\d+)?", prix) else None)
    archiver(r, corps)
    al = module_alertes()
    resultats = al.envoyer("Rapport de la semaine", corps, gravite(r), webhooks=False)
    al.webhook("rapport.hebdomadaire", f"IA-Station {r['machine']} : rapport de la semaine", corps, "info",
               {k: r[k] for k in ("du", "au", "modele", "utilisation", "mesures", "maj", "espace", "alertes")})
    if not resultats:
        print("Aucun canal d'alerte configuré : rapport gardé dans " + DOSSIER)
        return 0
    return 0 if all(v == "ok" for v in resultats.values()) else 1


def main(argv):
    if not argv or argv[0] in ("-h", "--help", "aide"):
        print(__doc__.strip())
        return 0 if argv else 1
    if argv[0] == "apercu":
        jours = int(argv[argv.index("--jours") + 1]) if "--jours" in argv else 7
        r = collecter(max(1, min(jours, 90)))
        if "--json" in argv:
            print(json.dumps(r, ensure_ascii=False))
        else:
            prix = lire_conf(f"{ETC}/alertes.conf").get("IA_RAPPORT_PRIX_KWH", "").replace(",", ".")
            print(texte(r, float(prix) if re.fullmatch(r"\d+(\.\d+)?", prix) else None))
        return 0
    if argv[0] == "envoyer":
        return envoyer("--si-active" in argv)
    print(__doc__.strip(), file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
