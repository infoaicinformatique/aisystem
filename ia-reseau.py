#!/usr/bin/env python3
"""Adresse reseau d'IA-Station : adresse fixe ou automatique (DHCP), nom <machine>.local.

  ia-reseau etat [--json]                       interface, adresse, passerelle, DNS, mode, nom .local
  ia-reseau fixe [ADRESSE/PREFIXE] [--passerelle IP] [--dns IP,IP] [--delai S]
                                                 adresse fixe (par defaut : l'adresse actuelle)
  ia-reseau dhcp [--delai S]                    adresse donnee par la box (DHCP)
  ia-reseau confirmer                           garde le nouveau reglage
  ia-reseau retour                              revient au reglage d'avant

Securite : apres « fixe » ou « dhcp », l'ancien reglage revient tout seul au bout de 5 minutes
(--delai) si personne ne confirme : une erreur ne coupe jamais la machine du reseau pour de bon.
Le reglage est un fichier netplan a part (/etc/netplan/90-ia-station.yaml) : le supprimer suffit
a revenir au reglage de l'installation.
"""
import ipaddress
import json
import os
import shutil
import socket
import subprocess
import sys

NETPLAN = os.environ.get("IA_NETPLAN", "/etc/netplan")
FICHIER = os.path.join(NETPLAN, "90-ia-station.yaml")
ETAT = os.environ.get("IA_ETAT_DIR", "/var/lib/ia")
SAUVEGARDE = os.path.join(ETAT, "reseau-avant.yaml")
AUCUN = os.path.join(ETAT, "reseau-avant.aucun")
UNITE = "ia-reseau-retour"
BIN = os.environ.get("IA_BIN", "/usr/local/bin")


class Erreur(Exception):
    pass


def run(*cmd, check=True):
    r = subprocess.run(cmd, capture_output=True, text=True)
    if check and r.returncode:
        raise Erreur((r.stderr or r.stdout).strip() or f"{cmd[0]} a echoue")
    return r.stdout


def route_defaut():
    try:
        routes = json.loads(run("ip", "-j", "-4", "route", "show", "default"))
    except (Erreur, ValueError, FileNotFoundError):
        return {}
    return routes[0] if routes else {}


def adresses(interface):
    try:
        infos = json.loads(run("ip", "-j", "-4", "addr", "show", "dev", interface))
    except (Erreur, ValueError, FileNotFoundError):
        return []
    return [a for i in infos for a in i.get("addr_info", []) if a.get("family") == "inet"]


def dns(interface):
    try:
        sortie = run("resolvectl", "dns", interface, check=False)
    except FileNotFoundError:
        return []
    return [x for x in sortie.split(":", 1)[-1].split() if "." in x]


def mdns_actif():
    try:
        return run("systemctl", "is-active", "avahi-daemon", check=False).strip() == "active"
    except FileNotFoundError:
        return False


def retour_programme():
    try:
        return run("systemctl", "is-active", f"{UNITE}.timer", check=False).strip() == "active"
    except FileNotFoundError:
        return False


def etat():
    r = route_defaut()
    interface = r.get("dev", "")
    a = adresses(interface) if interface else []
    principale = a[0] if a else {}
    machine = socket.gethostname()
    return {
        "interface": interface,
        "adresse": f"{principale['local']}/{principale['prefixlen']}" if principale else "",
        "ip": principale.get("local", ""),
        "passerelle": r.get("gateway", ""),
        "dns": dns(interface) if interface else [],
        "mode": "fixe" if os.path.exists(FICHIER) else ("dhcp" if principale.get("dynamic") else "installation"),
        "machine": machine,
        "nom_local": f"{machine}.local",
        "mdns": mdns_actif(),
        "a_confirmer": os.path.exists(SAUVEGARDE) or os.path.exists(AUCUN) or retour_programme(),
    }


def identifiant_netplan(interface):
    """Nom de l'interface dans la configuration netplan existante (souvent l'interface elle-meme,
    parfois un nom avec « match: macaddress ») : il faut le meme, sinon netplan voit deux reglages."""
    try:
        import yaml
        conf = yaml.safe_load(run("netplan", "get", "ethernets", check=False) or "") or {}
    except (ImportError, FileNotFoundError, Exception):
        return interface
    if not isinstance(conf, dict):
        return interface
    if interface in conf:
        return interface
    mac = ""
    try:
        with open(f"/sys/class/net/{interface}/address") as f:
            mac = f.read().strip().lower()
    except OSError:
        pass
    for nom, reglage in conf.items():
        m = (reglage or {}).get("match") or {}
        if (reglage or {}).get("set-name") == interface or m.get("name") == interface \
                or (mac and str(m.get("macaddress", "")).lower() == mac):
            return nom
    return interface


def ecrire(contenu):
    os.makedirs(ETAT, exist_ok=True)
    # Sauvegarde du reglage d'avant (une seule fois tant que le nouveau n'est pas confirme)
    if not (os.path.exists(SAUVEGARDE) or os.path.exists(AUCUN)):
        if os.path.exists(FICHIER):
            shutil.copy2(FICHIER, SAUVEGARDE)
        else:
            open(AUCUN, "w").close()
    if contenu is None:
        if os.path.exists(FICHIER):
            os.remove(FICHIER)
    else:
        tmp = FICHIER + ".tmp"
        with open(tmp, "w") as f:
            os.chmod(tmp, 0o600)   # netplan refuse les fichiers lisibles par tous
            f.write(contenu)
        os.replace(tmp, FICHIER)


def appliquer(delai):
    try:
        run("netplan", "generate")
    except Erreur as e:
        retour(silencieux=True)
        raise Erreur(f"Reglage refuse par netplan : {e}")
    # Retour automatique programme AVANT d'appliquer : meme si la connexion tombe, il aura lieu
    run("systemctl", "stop", f"{UNITE}.timer", check=False)
    run("systemctl", "reset-failed", f"{UNITE}.service", check=False)
    run("systemd-run", "--quiet", f"--unit={UNITE}", f"--on-active={delai}", "--timer-property=AccuracySec=1s",
        os.path.join(BIN, "ia-reseau"), "retour")
    # Detache : netplan apply peut couper un instant la connexion de celui qui l'a demande
    subprocess.Popen(["sh", "-c", "sleep 2; netplan apply"], start_new_session=True,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def fixe(args):
    e = etat()
    if not e["interface"]:
        raise Erreur("Aucune connexion reseau active : branchez le cable puis recommencez.")
    adresse = args[0] if args and not args[0].startswith("--") else e["adresse"]
    options = dict(zip(args, args[1:]))
    passerelle = options.get("--passerelle") or e["passerelle"]
    serveurs = [x for x in (options.get("--dns") or ",".join(e["dns"]) or passerelle).replace(" ", ",").split(",") if x]
    delai = int(options.get("--delai", 300))
    try:
        reseau = ipaddress.ip_interface(adresse if "/" in adresse else adresse + "/24")
        gw = ipaddress.ip_address(passerelle)
        serveurs = [str(ipaddress.ip_address(x)) for x in serveurs][:3]
    except ValueError as x:
        raise Erreur(f"Adresse invalide : {x}")
    if reseau.version != 4 or gw.version != 4:
        raise Erreur("Seules les adresses IPv4 sont prises en charge ici.")
    if gw not in reseau.network:
        raise Erreur(f"La passerelle {gw} n'est pas dans le reseau {reseau.network}.")
    if reseau.ip in (reseau.network.network_address, reseau.network.broadcast_address) or reseau.ip == gw:
        raise Erreur(f"L'adresse {reseau.ip} ne peut pas etre utilisee.")
    if not 30 <= delai <= 3600:
        raise Erreur("Delai : entre 30 et 3600 secondes.")
    nom = identifiant_netplan(e["interface"])
    contenu = (
        "# IA-Station : adresse fixe (ia-reseau). Supprimer ce fichier puis « netplan apply » pour revenir.\n"
        "network:\n  version: 2\n  ethernets:\n"
        f"    {nom}:\n      dhcp4: false\n      dhcp6: false\n"
        f"      addresses: [{reseau.with_prefixlen}]\n"
        f"      routes:\n        - to: default\n          via: {gw}\n"
        f"      nameservers:\n        addresses: [{', '.join(serveurs)}]\n"
    )
    ecrire(contenu)
    appliquer(delai)
    print(f"Adresse fixe {reseau.with_prefixlen} (passerelle {gw}, DNS {', '.join(serveurs)}) appliquee dans quelques "
          f"secondes. Reconnectez-vous a https://{reseau.ip}:8443 (ou https://{e['nom_local']}:8443) puis confirmez "
          f"dans les {delai // 60} minutes, sinon l'ancien reglage revient tout seul.")


def dhcp(args):
    options = dict(zip(args, args[1:]))
    delai = int(options.get("--delai", 300))
    if not os.path.exists(FICHIER):
        print("L'adresse est deja donnee par la box (DHCP).")
        return
    ecrire(None)
    appliquer(delai)
    print(f"Adresse automatique (DHCP) appliquee dans quelques secondes. La nouvelle adresse est donnee par la box : "
          f"reconnectez-vous a https://{socket.gethostname()}.local:8443 puis confirmez dans les {delai // 60} "
          f"minutes, sinon l'ancien reglage revient tout seul.")


def confirmer():
    run("systemctl", "stop", f"{UNITE}.timer", check=False)
    for f in (SAUVEGARDE, AUCUN):
        if os.path.exists(f):
            os.remove(f)
    print("Reglage reseau confirme.")


def retour(silencieux=False):
    run("systemctl", "stop", f"{UNITE}.timer", check=False)
    if os.path.exists(SAUVEGARDE):
        shutil.copy2(SAUVEGARDE, FICHIER)
        os.chmod(FICHIER, 0o600)
        os.remove(SAUVEGARDE)
    elif os.path.exists(AUCUN):
        if os.path.exists(FICHIER):
            os.remove(FICHIER)
        os.remove(AUCUN)
    elif not silencieux:
        print("Aucun reglage a annuler.")
        return
    run("netplan", "apply", check=False)
    if not silencieux:
        print("Reglage reseau d'avant remis.")


def main(argv):
    if not argv or argv[0] in ("-h", "--help", "aide"):
        print(__doc__.strip())
        return 0 if argv else 1
    cmd, args = argv[0], argv[1:]
    if cmd == "etat":
        e = etat()
        if "--json" in args:
            print(json.dumps(e, ensure_ascii=False))
        else:
            print(f"Interface   : {e['interface'] or '-'}\nAdresse     : {e['adresse'] or '-'} ({e['mode']})\n"
                  f"Passerelle  : {e['passerelle'] or '-'}\nDNS         : {', '.join(e['dns']) or '-'}\n"
                  f"Nom local   : {e['nom_local']} ({'publie' if e['mdns'] else 'avahi-daemon arrete'})"
                  + ("\nA CONFIRMER : ia-reseau confirmer (sinon retour automatique)" if e["a_confirmer"] else ""))
        return 0
    if os.geteuid() != 0:
        print("A lancer en root (sudo).", file=sys.stderr)
        return 1
    if cmd == "fixe":
        fixe(args)
    elif cmd == "dhcp":
        dhcp(args)
    elif cmd == "confirmer":
        confirmer()
    elif cmd == "retour":
        retour()
    else:
        print(__doc__.strip(), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Erreur as e:
        print(e, file=sys.stderr)
        sys.exit(1)
