#!/usr/bin/env python3
"""Disque d'archives USB : y ranger les modeles de langage dont on ne se sert pas, pour liberer le disque
de la machine, et les ramener quand on en a besoin (sans les retelecharger).

  ia-archive etat [--json]                    disques USB branches, disque d'archives, modeles ranges
  ia-archive preparer DISQUE --confirmer CODE efface DISQUE (sdb...) et le prepare : une partition ext4
                                              « IA-ARCHIVE » ; CODE : indique par « etat » (fin du numero
                                              de serie), pour ne jamais effacer le mauvais disque
  ia-archive ranger DEPOT                     copie le modele sur le disque d'archives, verifie la copie,
                                              puis le supprime de la machine
  ia-archive ramener DEPOT                    recopie le modele sur la machine (la copie d'archives reste :
                                              le ranger de nouveau est alors immediat)
  ia-archive supprimer DEPOT                  supprime la copie d'archives d'un modele
  ia-archive ranger-images                    modeles d'images ComfyUI (ia-images) inutilises : copies sur le
                                              disque d'archives, verifies, puis supprimes de la machine ; a
                                              la prochaine activation des images, ia-images les reprend sur
                                              le disque d'archives au lieu de les retelecharger
  ia-archive ramener-images                   recopie tous les modeles d'images sur la machine
  ia-archive ejecter                          demonte le disque : on peut alors le debrancher

Le disque d'archives est reconnu a son etiquette (IA-ARCHIVE) : il peut etre debranche, rebranche sur un
autre port ou sur une autre station IA-Station. Il est monte sur /mnt/ia-archive a la demande. Seuls les
disques USB peuvent etre prepares, jamais un disque monte ni celui du systeme. Un modele en service (ou
son brouillon, ou les modeles des documents) n'est jamais range. Une copie interrompue reprend la ou
elle s'etait arretee (rsync) ; le modele n'est supprime de la machine qu'apres verification de la copie.
"""
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import time

HUB = os.path.join(os.environ.get("IA_HF_HOME", "/opt/ia/huggingface"), "hub")
BIN = os.environ.get("IA_BIN", "/usr/local/bin")
MONTAGE = os.environ.get("IA_ARCHIVE_MONTAGE", "/mnt/ia-archive")
ETIQUETTE = "IA-ARCHIVE"
VERROU = os.environ.get("IA_ARCHIVE_VERROU", "/run/ia-archive.lock")
# Tests : dossier tenant lieu de disque d'archives deja monte (ni lsblk, ni mount)
TEST = os.environ.get("IA_TEST") == "1"
DEPOT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}/[A-Za-z0-9][A-Za-z0-9._-]{0,95}")
MARGE = 5 * 10 ** 9   # place laissee libre sur la machine en ramenant un modele
IMAGES = os.path.join(os.environ.get("IA_IMAGES_DIR", "/opt/ia/comfyui"), "models")   # modeles de ComfyUI
STATION = os.path.join(os.environ.get("IA_ETC", "/etc/ia"), "station.conf")


class Erreur(Exception):
    pass


def dire(*morceaux):
    print(time.strftime("%F %T"), *morceaux, flush=True)


def fr(octets):
    return f"{octets / 1e9:.1f}".replace(".", ",") + " Go"


def executer(*cmd, check=True):
    r = subprocess.run(cmd, capture_output=True, text=True)
    if check and r.returncode:
        raise Erreur(f"{os.path.basename(cmd[0])} : {(r.stderr or r.stdout).strip()[-400:] or 'echec'}")
    return r.stdout


def outil(*cmd):
    return executer(*(["/usr/sbin/" + cmd[0]] if os.path.exists("/usr/sbin/" + cmd[0]) else [cmd[0]]), *cmd[1:])


# ------------------------------------------------------------------------- disques
def disques():
    """Disques entiers (lsblk), avec leurs partitions."""
    if TEST:
        return json.loads(os.environ.get("IA_TEST_DISQUES", "[]"))
    sortie = executer("lsblk", "-J", "-b", "-o", "NAME,PATH,TYPE,TRAN,SIZE,MODEL,SERIAL,VENDOR,RM,FSTYPE,LABEL,UUID,MOUNTPOINTS")
    return [d for d in json.loads(sortie).get("blockdevices", []) if d.get("type") == "disk"]


def montages(d):
    vus = [m for m in d.get("mountpoints") or [] if m]
    for c in d.get("children") or []:
        vus += montages(c)
    return vus


def code_confirmation(d):
    base = re.sub(r"[^A-Za-z0-9]", "", d.get("serial") or "") or str(d.get("size") or "")
    return base[-6:].upper()


def partition_archive(d):
    return next((c for c in d.get("children") or [] if c.get("label") == ETIQUETTE and c.get("fstype") == "ext4"), None)


def vitesse_usb(nom):
    """Debit du lien USB en Mb/s (480 = USB 2, 5000 et plus = USB 3), lu dans /sys ; None si inconnu."""
    chemin = os.path.realpath(f"/sys/block/{nom}/device")
    while chemin.startswith("/sys/devices") and chemin != "/sys/devices":
        try:
            with open(os.path.join(chemin, "speed")) as f:
                return int(float(f.read().strip()))
        except (OSError, ValueError):
            chemin = os.path.dirname(chemin)
    return None


def disques_usb():
    sortie = []
    for d in disques():
        if d.get("tran") != "usb":
            continue
        p = partition_archive(d)
        sortie.append({
            "nom": d["name"], "chemin": d.get("path") or f"/dev/{d['name']}", "taille": int(d.get("size") or 0),
            "modele": " ".join(x for x in ((d.get("vendor") or "").strip(), (d.get("model") or "").strip()) if x) or "Disque USB",
            "serie": d.get("serial") or "", "code": code_confirmation(d), "archive": bool(p),
            "vitesse_usb": vitesse_usb(d["name"]),
            "partition": (p or {}).get("path") or "", "montages": montages(d),
            "partitions": [{"nom": c["name"], "taille": int(c.get("size") or 0), "type": c.get("fstype") or "",
                            "etiquette": c.get("label") or ""} for c in d.get("children") or []],
        })
    return sortie


def monte():
    if TEST:
        return os.path.isdir(MONTAGE)
    return subprocess.run(["findmnt", "-rn", "-M", MONTAGE], capture_output=True).returncode == 0


def monter():
    """Monte le disque d'archives s'il est branche ; rend False s'il n'y en a pas."""
    if monte():
        return True
    d = next((x for x in disques_usb() if x["archive"]), None)
    if not d:
        return False
    if d["montages"]:
        # Deja monte ailleurs (par exemple par le bureau) : on ne touche a rien
        raise Erreur(f"Le disque d'archives est deja monte sur {', '.join(d['montages'])} : demontez-le d'abord.")
    os.makedirs(MONTAGE, exist_ok=True)
    executer("mount", "-o", "noatime", d["partition"], MONTAGE)
    os.makedirs(os.path.join(MONTAGE, "hub"), exist_ok=True)
    return True


def dossier_archive():
    return os.path.join(MONTAGE, "hub")


def images_archive():
    return os.path.join(MONTAGE, "comfyui", "models")


def fichiers_images(chemin):
    """{chemin relatif : octets} des modeles d'images (les telechargements interrompus ne comptent pas)."""
    if not os.path.isdir(chemin):
        return {}
    return {k: v for k, v in inventaire(chemin).items() if v != "absent" and not k.endswith(".partiel")
            and k != ".ia-copie-en-cours"}


def nom_dossier(depot):
    return "models--" + depot.replace("/", "--")


def depot_de(nom):
    return nom[len("models--"):].replace("--", "/", 1)


def taille(chemin):
    """Octets reels du modele. Les liens sont suivis : huggingface_hub range les gros fichiers dans un
    magasin partage (hub/blobs/xx/...), hors du dossier du modele ; chaque fichier compte une fois."""
    vus, total = set(), 0
    for racine, _, fichiers in os.walk(chemin):
        for f in fichiers:
            r = os.path.realpath(os.path.join(racine, f))
            if r not in vus and os.path.isfile(r):
                vus.add(r)
                total += os.path.getsize(r)
    return total


def inventaire(chemin):
    """{chemin relatif : taille du fichier reel (liens suivis), ou « absent » pour un lien sans fichier} :
    sert a verifier qu'une copie est complete, contenu compris."""
    vus = {}
    for racine, _, fichiers in os.walk(chemin):
        for f in fichiers:
            p = os.path.join(racine, f)
            vus[os.path.relpath(p, chemin)] = os.path.getsize(p) if os.path.isfile(p) else "absent"
    return vus


def liens_morts(chemin):
    return [k for k, v in inventaire(chemin).items() if v == "absent"]


def modeles_machine():
    """Modeles du cache de la machine (ia-modeles), avec ceux en service."""
    try:
        d = json.loads(executer(f"{BIN}/ia-modeles", "liste", "--json") or "{}")
    except (Erreur, ValueError, OSError):
        d = {}
    return d.get("modeles") or [], d.get("disque") or {}


def modeles_archives():
    if not os.path.isdir(dossier_archive()):
        return []
    sortie = []
    for nom in sorted(os.listdir(dossier_archive())):
        p = os.path.join(dossier_archive(), nom)
        if nom.startswith("models--") and os.path.isdir(p):
            # Copie faite avant la correction des liens : des liens vers des fichiers jamais copies
            morts = liens_morts(p)
            sortie.append({"depot": depot_de(nom), "octets": taille(p), "inutilisable": bool(morts),
                           "complet": not morts and not os.path.exists(os.path.join(p, ".ia-copie-en-cours"))})
    return sortie


# ------------------------------------------------------------------------- etat
def etat():
    usb = [] if TEST and not os.environ.get("IA_TEST_DISQUES") else disques_usb()
    present = TEST or any(d["archive"] for d in usb)
    erreur = ""
    try:
        # Monte a la demande (root) ; sinon on regarde seulement
        est_monte = monter() if (present and os.geteuid() == 0) or TEST else monte()
    except Erreur as e:
        est_monte, erreur = False, str(e)
    archives = modeles_archives() if est_monte else []
    machine, disque_machine = modeles_machine()
    ranges = {a["depot"] for a in archives if a["complet"]}
    place = shutil.disk_usage(MONTAGE) if est_monte else None
    images_m = fichiers_images(IMAGES)
    images_a = fichiers_images(images_archive()) if est_monte else {}
    return {
        "disques_usb": usb,
        "archive": {"present": present, "monte": est_monte, "chemin": MONTAGE, "erreur": erreur,
                    "libre": place.free if place else 0, "total": place.total if place else 0,
                    "modeles": [dict(a, sur_machine=any(m["depot"] == a["depot"] for m in machine)) for a in archives]},
        "machine": [{"depot": m["depot"], "octets": m.get("octets", 0), "en_service": bool(m.get("en_service")),
                     "telechargement": bool(m.get("telechargement")), "complet": m.get("complet", True),
                     "archive": m["depot"] in ranges} for m in machine],
        "disque_machine": disque_machine,
        "images": {"machine": sum(images_m.values()), "archive": sum(images_a.values()),
                   "fichiers_machine": len(images_m), "fichiers_archive": len(images_a),
                   "en_service": images_en_service()},
    }


def afficher():
    e = etat()
    a = e["archive"]
    if not e["disques_usb"] and not TEST:
        print("Aucun disque USB branche.")
    for d in e["disques_usb"]:
        parts = ", ".join(f"{p['nom']} {fr(p['taille'])} {p['type'] or 'vide'}{' « ' + p['etiquette'] + ' »' if p['etiquette'] else ''}"
                          for p in d["partitions"]) or "aucune partition"
        print(f"{d['nom']:6} {d['modele']} ({fr(d['taille'])}) : {parts}" + (" — disque d'archives" if d["archive"] else
              f" — pour le preparer (TOUT sera efface) : sudo ia-archive preparer {d['nom']} --confirmer {d['code']}"))
        if d.get("vitesse_usb") and d["vitesse_usb"] <= 480:
            print(f"       ATTENTION : branche en USB 2 ({d['vitesse_usb']} Mb/s, environ 35 Mo/s) : sur un port USB 3 "
                  "(souvent bleu, ou USB-C), les copies sont 10 a 20 fois plus rapides. « sudo ia-archive ejecter », "
                  "puis changez de port.")
    if a["erreur"]:
        print(f"ATTENTION : {a['erreur']}")
    if a["monte"]:
        print(f"\nDisque d'archives monte sur {a['chemin']} : {fr(a['libre'])} libres sur {fr(a['total'])}.")
        for m in a["modeles"]:
            print(f"  {m['depot']:60} {fr(m['octets']):>9}"
                  + ("  (copie INUTILISABLE : fichiers des poids absents, modele a retelecharger)" if m.get("inutilisable")
                     else "" if m["complet"] else "  (copie interrompue)")
                  + ("  (aussi sur la machine)" if m["sur_machine"] else ""))
        if not a["modeles"]:
            print("  (aucun modele range)")
    print(f"\nSur la machine ({fr(e['disque_machine'].get('libre', 0))} libres) :")
    for m in e["machine"]:
        print(f"  {m['depot']:60} {fr(m['octets']):>9}" + ("  en service" if m["en_service"] else "")
              + ("  (aussi sur le disque d'archives)" if m["archive"] else ""))
    i = e["images"]
    if i["fichiers_machine"] or i["fichiers_archive"]:
        print(f"\nModeles d'images (ComfyUI) : {fr(i['machine'])} sur la machine ({i['fichiers_machine']} fichiers), "
              f"{fr(i['archive'])} sur le disque d'archives ({i['fichiers_archive']} fichiers)"
              + ("  - en service" if i["en_service"] else
                 "  - inutilises : sudo ia-archive ranger-images" if i["fichiers_machine"] and a["monte"] else ""))


# ------------------------------------------------------------------------- actions
def verrou():
    os.makedirs(os.path.dirname(VERROU), exist_ok=True)
    f = open(VERROU, "w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise Erreur("Une autre operation sur le disque d'archives est en cours.")
    return f


def racine():
    if os.geteuid() != 0 and not TEST:
        raise Erreur("A lancer avec sudo.")


def exiger_archive():
    if not monter():
        raise Erreur("Aucun disque d'archives branche (disque USB prepare par « ia-archive preparer »).")


def preparer(nom, code):
    racine()
    if not re.fullmatch(r"[a-z][a-z0-9]{1,15}", nom or ""):
        raise Erreur("Disque : un nom comme sdb (voir : ia-archive etat).")
    d = next((x for x in disques() if x["name"] == nom), None)
    if not d:
        raise Erreur(f"Disque introuvable : {nom}.")
    if d.get("tran") != "usb":
        raise Erreur(f"{nom} n'est pas un disque USB : refuse (seuls les disques USB peuvent etre prepares ici).")
    if montages(d):
        raise Erreur(f"{nom} est monte ({', '.join(montages(d))}) : ejectez-le ou demontez-le d'abord. Rien n'est efface.")
    if (code or "").strip().upper() != code_confirmation(d):
        raise Erreur(f"Code de confirmation incorrect : rien n'est efface (le code de {nom} est indique par « ia-archive etat »).")
    chemin = d.get("path") or f"/dev/{nom}"
    dire(f"Preparation de {chemin} ({(d.get('model') or '').strip()}, {fr(int(d.get('size') or 0))}) : effacement...")
    outil("wipefs", "-a", "-f", chemin)
    for c in d.get("children") or []:
        outil("wipefs", "-a", "-f", c.get("path") or f"/dev/{c['name']}")
    outil("sgdisk", "--zap-all", chemin)
    dire("Partition unique (GPT)...")
    outil("sgdisk", "-n", "1:0:0", "-t", "1:8300", "-c", f"1:{ETIQUETTE}", chemin)
    outil("partprobe", chemin)
    executer("udevadm", "settle")
    part = None
    for _ in range(20):
        d = next((x for x in disques() if x["name"] == nom), {})
        enfants = d.get("children") or []
        if enfants:
            part = enfants[0].get("path") or f"/dev/{enfants[0]['name']}"
            break
        time.sleep(0.5)
    if not part:
        raise Erreur("La nouvelle partition n'apparait pas : debranchez et rebranchez le disque, puis recommencez.")
    dire(f"Systeme de fichiers ext4 « {ETIQUETTE} » sur {part} (quelques minutes pour un gros disque)...")
    # Peu de gros fichiers : peu d'inodes (largefile4) et pas de reserve root (-m 0)
    outil("mkfs.ext4", "-F", "-L", ETIQUETTE, "-m", "0", "-T", "largefile4", part)
    executer("udevadm", "settle")
    os.makedirs(MONTAGE, exist_ok=True)
    executer("mount", "-o", "noatime", part, MONTAGE)
    os.makedirs(os.path.join(MONTAGE, "hub"), exist_ok=True)
    with open(os.path.join(MONTAGE, "ia-archive.json"), "w", encoding="utf-8") as f:
        json.dump({"cree": time.strftime("%F %T"), "machine": os.uname().nodename}, f)
    libre = shutil.disk_usage(MONTAGE).free
    dire(f"OK : disque d'archives pret ({fr(libre)} libres), monte sur {MONTAGE}.")


def copier(source, dest):
    """rsync avec progression par paliers de 10 % ; reprend une copie interrompue."""
    os.makedirs(dest, exist_ok=True)
    # --delete : copie exacte (anciens fichiers d'une version precedente retires), sauf la marque de copie en cours
    # --copy-links : les gros fichiers sont des liens vers le magasin partage de huggingface_hub ; la copie
    # doit contenir les fichiers eux-memes (un lien sans fichier fait echouer rsync : rien n'est supprime)
    p = subprocess.Popen(["rsync", "-a", "--copy-links", "--delete", "--exclude=.ia-copie-en-cours", "--partial", "--inplace",
                          "--no-inc-recursive", "--info=progress2",
                          source.rstrip("/") + "/", dest.rstrip("/") + "/"],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
    palier, tampon = -1, ""
    while True:
        c = p.stdout.read(1)
        if not c:
            break
        if c in "\r\n":
            m = re.search(r"\s(\d{1,3})%\s", tampon)
            if m and int(m[1]) // 10 > palier:
                palier = int(m[1]) // 10
                dire(f"  copie : {palier * 10} %")
            tampon = ""
        else:
            tampon += c
    erreurs = p.stderr.read()
    if p.wait():
        raise Erreur(f"Copie interrompue : {erreurs.strip()[-400:] or 'rsync a echoue'} (relancez : la copie reprendra)")


def ranger(depot):
    racine()
    if not DEPOT.fullmatch(depot or ""):
        raise Erreur("Nom de depot invalide.")
    v = verrou()
    exiger_archive()
    machine, _ = modeles_machine()
    m = next((x for x in machine if x["depot"] == depot), None)
    if not m:
        raise Erreur(f"{depot} n'est pas sur la machine.")
    if m.get("en_service"):
        raise Erreur(f"{depot} est en service : choisissez d'abord un autre modele.")
    if m.get("telechargement") or not m.get("complet", True):
        raise Erreur(f"{depot} est en cours de telechargement ou incomplet : rien n'est range.")
    src = os.path.join(HUB, nom_dossier(depot))
    dst = os.path.join(dossier_archive(), nom_dossier(depot))
    if liens_morts(src):
        raise Erreur(f"{depot} est incomplet sur la machine (fichiers manquants) : rien n'est range.")
    besoin = taille(src) - (taille(dst) if os.path.isdir(dst) else 0)
    libre = shutil.disk_usage(MONTAGE).free
    if besoin > libre:
        raise Erreur(f"Pas assez de place sur le disque d'archives : {fr(besoin)} necessaires, {fr(libre)} libres.")
    dire(f"Rangement de {depot} ({fr(taille(src))}) sur le disque d'archives...")
    marque = os.path.join(dst, ".ia-copie-en-cours")
    os.makedirs(dst, exist_ok=True)
    open(marque, "w").close()
    copier(src, dst)
    os.sync()
    attendu, obtenu = inventaire(src), inventaire(dst)
    obtenu.pop(".ia-copie-en-cours", None)
    manquants = [k for k, x in attendu.items() if obtenu.get(k) != x]
    # Garde-fou : la copie doit contenir les octets du modele, pas seulement des liens
    if not manquants and (liens_morts(dst) or any(os.path.islink(os.path.join(r, f)) for r, _, fs in os.walk(dst) for f in fs)):
        manquants = ["(liens au lieu des fichiers)"]
    if manquants:
        raise Erreur(f"Copie incomplete ({len(manquants)} fichier(s) differents, ex. {manquants[0]}) : le modele reste sur la machine.")
    os.remove(marque)
    os.sync()
    dire("Copie verifiee : suppression sur la machine...")
    # Par ia-modeles : memes garde-fous (modele en service) et nettoyage des fichiers partages
    r = subprocess.run([f"{BIN}/ia-modeles", "supprimer", depot], capture_output=True, text=True)
    if r.returncode:
        raise Erreur(f"Copie faite, mais suppression sur la machine refusee : {(r.stderr or r.stdout).strip()[-300:]}")
    dire(f"OK : {depot} range sur le disque d'archives. {r.stdout.strip()}")
    v.close()


def ramener(depot):
    racine()
    if not DEPOT.fullmatch(depot or ""):
        raise Erreur("Nom de depot invalide.")
    v = verrou()
    exiger_archive()
    src = os.path.join(dossier_archive(), nom_dossier(depot))
    if not os.path.isdir(src):
        raise Erreur(f"{depot} n'est pas sur le disque d'archives.")
    if os.path.exists(os.path.join(src, ".ia-copie-en-cours")):
        raise Erreur(f"La copie de {depot} sur le disque d'archives est incomplete (rangement interrompu) : "
                     "rangez-le de nouveau depuis la machine, ou supprimez cette copie.")
    if liens_morts(src):
        raise Erreur(f"La copie de {depot} sur le disque d'archives ne contient pas les poids du modele (rangee avant "
                     "la correction de ia-archive) : supprimez-la et retelechargez le modele.")
    dst = os.path.join(HUB, nom_dossier(depot))
    besoin = taille(src) - (taille(dst) if os.path.isdir(dst) else 0)
    libre = shutil.disk_usage(HUB).free
    if besoin + MARGE > libre:
        raise Erreur(f"Pas assez de place sur la machine : {fr(besoin)} necessaires (+5 Go de marge), {fr(libre)} libres. "
                     "Rangez d'abord un autre modele.")
    dire(f"Retour de {depot} ({fr(taille(src))}) sur la machine...")
    copier(src, dst)
    os.sync()
    attendu, obtenu = inventaire(src), inventaire(dst)
    manquants = [k for k, x in attendu.items() if obtenu.get(k) != x]
    if manquants:
        raise Erreur(f"Copie incomplete ({len(manquants)} fichier(s) differents, ex. {manquants[0]}) : relancez, la copie reprendra.")
    dire(f"OK : {depot} est de nouveau sur la machine (la copie d'archives est gardee). Choisissez-le dans la console "
         "(Modele & inference) pour le mettre en service.")
    v.close()


def supprimer(depot):
    racine()
    if not DEPOT.fullmatch(depot or ""):
        raise Erreur("Nom de depot invalide.")
    v = verrou()
    exiger_archive()
    p = os.path.join(dossier_archive(), nom_dossier(depot))
    if not os.path.isdir(p):
        raise Erreur(f"{depot} n'est pas sur le disque d'archives.")
    sur_machine = os.path.isdir(os.path.join(HUB, nom_dossier(depot)))
    octets = taille(p)
    shutil.rmtree(p)
    dire(f"OK : copie d'archives de {depot} supprimee ({fr(octets)} liberes)."
         + ("" if sur_machine else " Ce modele n'est plus nulle part : il faudra le retelecharger."))
    v.close()


def images_en_service():
    """Images ComfyUI activees ou conteneur en marche : leurs modeles ne sont pas ranges."""
    try:
        with open(STATION) as f:
            if any(l.strip().replace('"', "") == "IA_IMAGES=oui" for l in f):
                return True
    except OSError:
        pass
    if TEST:
        return False
    r = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", "ia-images"], capture_output=True, text=True)
    return r.stdout.strip() == "true"


def ranger_images():
    racine()
    v = verrou()
    exiger_archive()
    if images_en_service():
        raise Erreur("Les images (ComfyUI) sont en service : desactivez-les d'abord (sudo ia-images desactiver).")
    src, dst = IMAGES, images_archive()
    attendu = fichiers_images(src)
    if not attendu:
        raise Erreur("Aucun modele d'images sur la machine.")
    deja = fichiers_images(dst)
    besoin = sum(x for k, x in attendu.items() if deja.get(k) != x)
    if besoin > shutil.disk_usage(MONTAGE).free:
        raise Erreur(f"Pas assez de place sur le disque d'archives : {fr(besoin)} necessaires.")
    dire(f"Rangement des modeles d'images ({fr(sum(attendu.values()))}, {len(attendu)} fichiers) sur le disque d'archives...")
    os.makedirs(dst, exist_ok=True)
    marque = os.path.join(dst, ".ia-copie-en-cours")
    open(marque, "w").close()
    # Sans --delete : des modeles deja ranges avant (et absents de la machine) restent sur le disque d'archives
    p = subprocess.run(["rsync", "-a", "--copy-links", "--partial", "--inplace", "--exclude=*.partiel",
                        src.rstrip("/") + "/", dst.rstrip("/") + "/"], capture_output=True, text=True)
    if p.returncode:
        raise Erreur(f"Copie interrompue : {p.stderr.strip()[-400:]} (relancez : la copie reprendra)")
    os.sync()
    obtenu = fichiers_images(dst)
    manquants = [k for k, x in attendu.items() if obtenu.get(k) != x]
    if manquants:
        raise Erreur(f"Copie incomplete ({len(manquants)} fichier(s), ex. {manquants[0]}) : rien n'est supprime de la machine.")
    os.remove(marque)
    os.sync()
    for k in attendu:
        os.remove(os.path.join(src, k))
    dire(f"OK : {fr(sum(attendu.values()))} liberes sur la machine. A la prochaine activation des images, ia-images "
         "reprend ces modeles sur le disque d'archives (branche) au lieu de les retelecharger.")
    v.close()


def ramener_images():
    racine()
    v = verrou()
    exiger_archive()
    src, dst = images_archive(), IMAGES
    if os.path.exists(os.path.join(src, ".ia-copie-en-cours")):
        raise Erreur("Le rangement des modeles d'images a ete interrompu : relancez « ia-archive ranger-images ».")
    attendu = fichiers_images(src)
    if not attendu:
        raise Erreur("Aucun modele d'images sur le disque d'archives.")
    os.makedirs(dst, exist_ok=True)
    deja = fichiers_images(dst)
    besoin = sum(x for k, x in attendu.items() if deja.get(k) != x)
    libre = shutil.disk_usage(dst).free
    if besoin + MARGE > libre:
        raise Erreur(f"Pas assez de place sur la machine : {fr(besoin)} necessaires (+5 Go de marge), {fr(libre)} libres.")
    dire(f"Retour des modeles d'images ({fr(besoin)}) sur la machine...")
    p = subprocess.run(["rsync", "-a", "--partial", "--inplace", "--exclude=.ia-copie-en-cours",
                        src.rstrip("/") + "/", dst.rstrip("/") + "/"], capture_output=True, text=True)
    if p.returncode or any(fichiers_images(dst).get(k) != x for k, x in attendu.items()):
        raise Erreur(f"Copie incomplete : {p.stderr.strip()[-300:]} (relancez : la copie reprendra)")
    dire("OK : modeles d'images de nouveau sur la machine (la copie d'archives est gardee).")
    v.close()


def ejecter():
    racine()
    v = verrou()
    if not monte():
        dire("Le disque d'archives n'est pas monte : vous pouvez le debrancher.")
        return
    os.sync()
    if not TEST:
        executer("umount", MONTAGE)
    dire("OK : disque d'archives demonte, vous pouvez le debrancher.")
    v.close()


def main():
    a = sys.argv[1:]
    try:
        if not a or a == ["etat"]:
            afficher()
        elif a == ["etat", "--json"]:
            print(json.dumps(etat(), ensure_ascii=False))
        elif a[0] == "preparer" and len(a) == 4 and a[2] == "--confirmer":
            preparer(a[1], a[3])
        elif a[0] == "ranger" and len(a) == 2:
            ranger(a[1])
        elif a[0] == "ramener" and len(a) == 2:
            ramener(a[1])
        elif a[0] == "supprimer" and len(a) == 2:
            supprimer(a[1])
        elif a == ["ranger-images"]:
            ranger_images()
        elif a == ["ramener-images"]:
            ramener_images()
        elif a == ["ejecter"]:
            ejecter()
        else:
            print(__doc__.strip(), file=sys.stderr)
            return 2
    except Erreur as e:
        print(f"ERREUR : {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
