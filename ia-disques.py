#!/usr/bin/env python3
"""Sante des disques (SMART) : usure des SSD, reserve, erreurs, temperature.

  ia-disques etat [--json] [--cache SECONDES]   etat de chaque disque (lecture SMART)
  ia-disques test [court|long]                  lance l'autotest SMART de chaque disque

Lu par les alertes (ia-alertes, toutes les 2 minutes, avec un cache de 30 minutes) et la console.
Un disque est signale :
  critique  SMART en echec, avertissement critique du SSD, reserve sous le seuil, erreurs de lecture
            (media errors), secteurs realloues ou en attente en hausse depuis la lecture precedente ;
  alerte    usure du SSD a 90 % ou plus, temperature au-dessus du seuil du fabricant ;
  info      usure du SSD a 80 % ou plus, anciennes erreurs (stables).
"""
import glob
import json
import os
import subprocess
import sys
import time

ETAT_DIR = os.environ.get("IA_ETAT_DIR", "/var/lib/ia")
CACHE = os.path.join(ETAT_DIR, "disques.json")
SMARTCTL = os.environ.get("IA_SMARTCTL", "smartctl")


def smartctl(*args, timeout=60):
    try:
        r = subprocess.run([SMARTCTL, "-j", *args], capture_output=True, text=True, timeout=timeout)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    try:
        return json.loads(r.stdout or "{}")
    except ValueError:
        return None


def disques():
    scan = smartctl("--scan-open")
    if scan is None:
        return None
    return [(d["name"], d.get("type", "")) for d in scan.get("devices") or [] if d.get("name")]


def lire(nom, type_):
    d = smartctl("-a", "-d", type_, nom) if type_ else smartctl("-a", nom)
    if not d:
        return None
    statut = (d.get("smart_status") or {}).get("passed")
    temp = (d.get("temperature") or {}).get("current")
    e = {
        "disque": nom, "modele": d.get("model_name") or d.get("model_family") or "?", "serie": d.get("serial_number", ""),
        "capacite_go": round(((d.get("user_capacity") or {}).get("bytes") or 0) / 1e9),
        "type": "nvme" if "nvme" in (type_ or nom) else ("ssd" if d.get("rotation_rate") == 0 else "hdd"),
        "smart_ok": statut, "temperature": temp,
        "heures": (d.get("power_on_time") or {}).get("hours"),
    }
    nv = d.get("nvme_smart_health_information_log")
    if nv:
        e.update({
            "usure": nv.get("percentage_used"),
            "reserve": nv.get("available_spare"), "reserve_seuil": nv.get("available_spare_threshold"),
            "avertissement": nv.get("critical_warning", 0),
            "erreurs_media": nv.get("media_errors", 0),
            "ecrit_to": round((nv.get("data_units_written") or 0) * 512000 / 1e12, 1),
            "temp_max": (d.get("nvme_temperature_threshold") or {}).get("warning") or d.get("nvme_warning_temperature") or 70,
            "arrets_brutaux": nv.get("unsafe_shutdowns"),
        })
    else:
        attrs = {a.get("id"): a for a in (d.get("ata_smart_attributes") or {}).get("table") or []}
        brut = lambda i: ((attrs.get(i) or {}).get("raw") or {}).get("value")
        # Usure des SSD SATA : selon le fabricant, 231/233 (vie restante), 202 ou 177 (normalise, 100 = neuf)
        reste = next(((attrs[i].get("value")) for i in (231, 233, 202, 177) if i in attrs), None)
        e.update({
            "usure": (100 - reste) if isinstance(reste, int) and e["type"] == "ssd" else None,
            "realloues": brut(5), "en_attente": brut(197), "illisibles": brut(198),
            "temp_max": 60 if e["type"] == "hdd" else 70,
        })
    return e


def gravite(e, precedent):
    """Problemes d'un disque : liste de (gravite, code, texte)."""
    p = []
    if e.get("smart_ok") is False:
        p.append(("critique", "smart", "le disque annonce lui-même une panne (SMART en échec)"))
    if e.get("avertissement"):
        p.append(("critique", "avertissement", f"avertissement critique du SSD (code {e['avertissement']})"))
    if e.get("reserve") is not None and e.get("reserve_seuil") is not None and e["reserve"] < e["reserve_seuil"]:
        p.append(("critique", "reserve", f"réserve de cellules épuisée ({e['reserve']} %, seuil {e['reserve_seuil']} %)"))
    for cle, libelle in (("erreurs_media", "erreurs de lecture"), ("realloues", "secteurs réalloués"),
                         ("en_attente", "secteurs en attente"), ("illisibles", "secteurs illisibles")):
        avant = (precedent or {}).get(cle)
        if e.get(cle) and avant is not None and e[cle] > avant:
            p.append(("critique", f"hausse_{cle}", f"{libelle} en hausse : {e[cle]} (avant : {avant})"))
        elif e.get(cle):
            p.append(("info", f"ancien_{cle}", f"{libelle} : {e[cle]} (à surveiller ; une hausse sera signalée)"))
    u = e.get("usure")
    if u is not None and u >= 90:
        p.append(("alerte", "usure", f"usure à {u} % de la durée de vie prévue"))
    elif u is not None and u >= 80:
        p.append(("info", "usure", f"usure à {u} % de la durée de vie prévue"))
    if e.get("temperature") and e.get("temp_max") and e["temperature"] >= e["temp_max"]:
        p.append(("alerte", "temperature", f"température {e['temperature']} °C (seuil {e['temp_max']} °C)"))
    return p


def etat(cache=0):
    try:
        with open(CACHE) as f:
            ancien = json.load(f)
    except (OSError, ValueError):
        ancien = {}
    if cache and time.time() - ancien.get("horodatage", 0) < cache:
        return ancien
    liste = disques()
    if liste is None:
        return {"horodatage": time.time(), "disponible": False, "disques": [],
                "message": "smartctl absent (sudo apt-get install --no-install-recommends smartmontools)"}
    precedents = {x.get("serie") or x.get("disque"): x for x in ancien.get("disques", [])}
    resultat, series = [], set()
    for nom, type_ in liste:
        e = lire(nom, type_)
        # Un SSD NVMe peut apparaitre deux fois (/dev/nvme0 et /dev/nvme0n1) : un seul suffit
        if not e or (e["serie"] and e["serie"] in series):
            continue
        series.add(e["serie"])
        precedent = precedents.get(e["serie"] or e["disque"])
        e["problemes"] = [{"gravite": g, "code": c, "texte": t} for g, c, t in gravite(e, precedent)]
        resultat.append(e)
    e = {"horodatage": time.time(), "disponible": True, "disques": resultat}
    try:
        os.makedirs(ETAT_DIR, exist_ok=True)
        with open(CACHE + ".tmp", "w") as f:
            json.dump(e, f)
        os.replace(CACHE + ".tmp", CACHE)
    except OSError:
        pass
    return e


def afficher(e):
    if not e.get("disponible"):
        print(e.get("message", "SMART indisponible"))
        return
    for d in e["disques"]:
        details = [f"{d['capacite_go']} Go", d["type"].upper()]
        if d.get("usure") is not None:
            details.append(f"usure {d['usure']} %")
        if d.get("reserve") is not None:
            details.append(f"réserve {d['reserve']} %")
        if d.get("temperature") is not None:
            details.append(f"{d['temperature']} °C")
        if d.get("ecrit_to") is not None:
            details.append(f"{d['ecrit_to']} To écrits")
        if d.get("heures") is not None:
            details.append(f"{d['heures']} h")
        sante = "EN ÉCHEC" if d.get("smart_ok") is False else "OK"
        print(f"{d['disque']:14} {d['modele']} ({', '.join(details)}) : SMART {sante}")
        for p in d.get("problemes", []):
            print(f"   [{p['gravite']}] {p['texte']}")


def main(argv):
    if not argv or argv[0] in ("-h", "--help", "aide"):
        print(__doc__.strip())
        return 0 if argv else 1
    if argv[0] == "etat":
        cache = 0
        if "--cache" in argv:
            i = argv.index("--cache")
            try:
                cache = int(argv[i + 1])
            except (IndexError, ValueError):
                print("--cache attend un nombre de secondes.", file=sys.stderr)
                return 1
        e = etat(cache)
        if "--json" in argv:
            print(json.dumps(e, ensure_ascii=False))
        else:
            afficher(e)
        return 0
    if argv[0] == "test":
        if os.geteuid() != 0:
            print("A lancer en root (sudo).", file=sys.stderr)
            return 1
        genre = argv[1] if len(argv) > 1 and argv[1] in ("court", "long") else "court"
        for nom, type_ in disques() or []:
            r = smartctl("-t", "short" if genre == "court" else "long", *(["-d", type_] if type_ else []), nom)
            print(f"{nom} : autotest {genre} lancé" if r is not None else f"{nom} : impossible")
        print("Résultat dans quelques minutes (court) ou quelques heures (long) : sudo smartctl -a <disque>")
        return 0
    print(__doc__.strip(), file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
