#!/usr/bin/env python3
"""Comptage des personnes dans une zone, avec une camera Hikvision (PROTOTYPE : une camera, une zone).

  ia-comptage construire                 prepare le conteneur (environ 10 Go la premiere fois)
  ia-comptage camera ADRESSE UTILISATEUR [--canal 101] [--port 554]
                                         camera ou enregistreur ; le mot de passe est demande. Canal : 101 = camera 1,
                                         flux principal ; 102 = flux secondaire ; 201 = camera 2 d'un enregistreur
  ia-comptage image                      prend une image et prepare la page ou dessiner la zone
  ia-comptage zone X,Y X,Y X,Y...        zone a compter (commande donnee toute faite par cette page)
  ia-comptage regler [--detecteur medium|large|dfine] [--seuil 0.4] [--tuiles 1|2|3] [--intervalle 1] [--materiel cpu|0|1]
                                         detecteur : RF-DETR Medium (defaut), RF-DETR Large ou D-FINE X, plus lents ;
                                         sans --seuil, changer de detecteur remet le seuil conseille pour lui ;
                                         tuiles : decoupe l'image pour voir les personnes eloignees (plus lent) ;
                                         materiel : processeur (defaut, ne touche pas au LLM) ou numero de carte
  ia-comptage demarrer | arreter
  ia-comptage etat [--json]              nombre de personnes dans la zone, maintenant
  ia-comptage vue [FICHIER.jpg]          image de comptage : tetes encadrees et nombre de personnes
  ia-comptage echantillonner N [--toutes S]   enregistre N images (une toutes les S secondes, 300 par defaut)
  ia-comptage verifier                   essaie la camera, sans garder l'image
  ia-comptage releve                     prepare la page ou compter ces images a la main
  ia-comptage bilan 3,5,-,4...           compare vos comptes a ceux du detecteur (commande donnee par la page)
  ia-comptage comparer                   apres le bilan : RF-DETR Large et D-FINE X sur ces memes images
  ia-comptage effacer                    efface les images enregistrees

Pages a ouvrir une fois connecte a la console : https://<machine>:8443/api/comptage/page?nom=zone (ou nom=releve).
Seuls des nombres sont gardes (/var/lib/ia/comptage/mesures.csv, une ligne par minute). Les images
n'existent que pour dessiner la zone et mesurer la precision : effacez-les ensuite (sinon : 30 jours).
L'image de comptage est effacee des que personne ne la regarde ; un fichier telecharge reste a votre charge.
"""
import argparse
import base64
import getpass
import glob
import json
import os
import random
import re
import statistics
import subprocess
import sys
import time

ETC = os.environ.get("IA_ETC", "/etc/ia")
DONNEES = os.path.join(os.environ.get("IA_ETAT_DIR", "/var/lib/ia"), "comptage")
LIB = os.environ.get("IA_LIB_DIR", "/usr/local/lib/ia")
REGLAGES = os.path.join(ETC, "comptage.json")
ECHANTILLONS = os.path.join(DONNEES, "echantillons")
RUN = os.environ.get("IA_RUN_DIR", "/run/ia")
CARTES = os.path.join(RUN, "bascule-comptage.json")   # present pendant une bascule des cartes (ia-bascule)
IMAGE, CONTENEUR, COMPARAISON = "ia-station/comptage", "ia-comptage", "ia-comptage-comparaison"
DEFAUTS = {"detecteur": "medium", "seuil": 0.4, "tuiles": 1, "intervalle": 1.0, "materiel": "cpu"}
DETECTEURS = {"medium": "RF-DETR Medium", "large": "RF-DETR Large", "dfine": "D-FINE X"}
# Chaque famille note ses detections a sa facon : au seuil de RF-DETR, D-FINE X compterait beaucoup trop de monde
SEUILS_CONSEILLES = {"medium": 0.4, "large": 0.4, "dfine": 0.6}
GARDE_IMAGES_J = 30
VUE, VUE_DEMANDEE = os.path.join(DONNEES, "vue.jpg"), os.path.join(DONNEES, "vue-demandee")


class Erreur(Exception):
    pass


def ecrire(chemin, texte):
    fd = os.open(chemin + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(texte)
    os.replace(chemin + ".tmp", chemin)


def lire_json(chemin):
    try:
        with open(chemin, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def reglages(zone=False):
    r = {**DEFAUTS, **lire_json(REGLAGES)}
    if not r.get("adresse"):
        raise Erreur("Aucune camera : sudo ia-comptage camera ADRESSE UTILISATEUR")
    if zone and not r.get("zone"):
        raise Erreur("Aucune zone : sudo ia-comptage image, puis dessinez-la.")
    return r


def avec_cartes(r):
    """Reglages pendant une bascule des cartes. Sans seuil propre a la bascule : celui du comptage ordinaire,
    sauf si les deux detecteurs ne notent pas de la meme facon."""
    c = lire_json(CARTES)
    if c and "seuil" not in c and SEUILS_CONSEILLES[c["detecteur"]] != SEUILS_CONSEILLES[r["detecteur"]]:
        c["seuil"] = SEUILS_CONSEILLES[c["detecteur"]]
    return {**r, **c}


def docker(*args, **k):
    return subprocess.run(["docker", *args], capture_output=True, text=True, **k)


def en_marche():
    return docker("inspect", "-f", "{{.State.Running}}", CONTENEUR).stdout.strip() == "true"


def refuser_bascule():
    if os.path.exists(CARTES):
        raise Erreur("Les cartes sont donnees au comptage : rendez-les d'abord (sudo ia-bascule rendre).")


def options_conteneur(r, fichier=REGLAGES):
    # Root sans aucun privilege dans le conteneur : lit les reglages (600) sans les ouvrir aux autres comptes.
    # Le mot de passe de la camera n'est ni en argument ni en variable (visibles par « docker inspect »).
    o = ["--network", "host", "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--read-only", "--tmpfs", "/tmp",
         "--cpus", "4", "--memory", "6g" if r["materiel"] == "cpu" else "12g", "-v", f"{fichier}:/reglages.json:ro", "-v", f"{DONNEES}:/donnees",
         "-v", "/etc/localtime:/etc/localtime:ro"]
    # Toutes les cartes sont montrees au conteneur, et CUDA n'en utilise qu'une : depuis la branche 570 du pilote,
    # le decodeur video repond « aucune carte » si le conteneur ne recoit qu'une partie des cartes de la machine
    # (NVIDIA/nvidia-container-toolkit, tickets 1249 et 1415). PCI_BUS_ID : meme numerotation que nvidia-smi
    return o + (["--gpus", "all", "-e", "CUDA_DEVICE_ORDER=PCI_BUS_ID", "-e", f"CUDA_VISIBLE_DEVICES={r['materiel']}",
                 # « video » : decodeur video de la carte (NVDEC), absent par defaut des conteneurs
                 "-e", "NVIDIA_DRIVER_CAPABILITIES=compute,utility,video"] if r["materiel"] != "cpu" else [])


def version_image():
    """None : detecteur absent ; sinon son numero (LABEL ia.comptage ; 0 : tres ancien)."""
    p = docker("image", "inspect", "-f", '{{index .Config.Labels "ia.comptage"}}', IMAGE)
    return None if p.returncode else int(p.stdout) if p.stdout.strip().isdigit() else 0


def exiger_image():
    if version_image() is None:
        raise Erreur("Conteneur absent : sudo ia-comptage construire")


def exiger_image_cartes():
    exiger_image()
    if version_image() < 3:
        raise Erreur("Le detecteur installe est trop ancien pour les cartes : reinstallez-le (sudo ia-comptage construire).")


def exiger_detecteur(detecteur):
    if detecteur == "dfine" and version_image() < 5:
        raise Erreur("Le detecteur installe ne contient pas D-FINE X : reinstallez-le (sudo ia-comptage construire).")


def construire(_):
    print("Construction du conteneur de comptage (plusieurs minutes la premiere fois)...", flush=True)
    base = os.environ.get("IA_COMPTAGE_BASE")
    if subprocess.run(["docker", "build", "-f", f"{LIB}/comptage.Dockerfile", *(["--build-arg", f"BASE={base}"] if base else []),
                       "-t", IMAGE, LIB]).returncode:
        raise Erreur("Construction impossible (voir ci-dessus).")
    print("Pret. Ensuite : sudo ia-comptage camera ADRESSE UTILISATEUR")


def camera(a):
    refuser_bascule()
    if not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", a.adresse):
        raise Erreur("Adresse invalide : adresse IP ou nom, sans http://")
    if not 1 <= a.port <= 65535 or not 101 <= a.canal <= 99999:
        raise Erreur("Port ou canal invalide (canal : 101, 102, 201...).")
    mdp = getpass.getpass("Mot de passe de la camera : ") if sys.stdin.isatty() else sys.stdin.readline().rstrip("\n")
    if not mdp:
        raise Erreur("Mot de passe vide.")
    r = {**DEFAUTS, **lire_json(REGLAGES)}
    if (r.get("adresse"), r.get("canal")) != (a.adresse, a.canal):
        r.pop("zone", None)   # autre vue : l'ancienne zone n'a plus de sens
    r.update(adresse=a.adresse, utilisateur=a.utilisateur, mot_de_passe=mdp, canal=a.canal, port=a.port)
    ecrire(REGLAGES, json.dumps(r))
    if en_marche():   # le conteneur garde les anciens reglages : a relancer une fois la zone verifiee
        docker("rm", "-f", CONTENEUR)
        print("Comptage arrete (camera modifiee).")
    print("Camera enregistree. Ensuite : sudo ia-comptage image")


STYLE = """<!doctype html><html lang="fr"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<style>body{font:16px system-ui;margin:20px auto;max-width:1200px;padding:0 16px;background:#14161b;color:#eee}
img,canvas{max-width:100%;display:block;margin:12px 0}button,input{font:inherit;padding:8px 14px;margin-right:8px}
code{display:block;background:#000;padding:12px;margin:12px 0;word-break:break-all;user-select:all}</style>
<script>// Dans la console, la page est dans un cadre isole : elle transmet la saisie au lieu d'afficher une commande
const CADRE=parent!==window,dire=v=>CADRE&&parent.postMessage({comptage:v},'*');
addEventListener('DOMContentLoaded',()=>{if(CADRE)document.querySelectorAll('.ssh,h1').forEach(e=>e.hidden=true)});</script>"""

PAGE_ZONE = STYLE + """<title>Zone de comptage</title><h1>Dessiner la zone</h1>
<p>Cliquez les coins de la zone <b>au sol</b>, dans l'ordre (3 au moins). Une personne compte si ses pieds sont dedans.</p>
<canvas id="c"></canvas><button id="a">Annuler le dernier point</button><button id="r">Recommencer</button>
<div class="ssh"><p>Puis lancez cette commande sur la station (ssh) :</p><code id="k">-</code></div>
<script>const i=new Image(),c=document.getElementById('c'),x=c.getContext('2d');let p=[];
function d(){x.drawImage(i,0,0);x.lineWidth=Math.max(3,c.width/500);x.strokeStyle='#ff0';x.fillStyle='rgba(255,255,0,.2)';
x.beginPath();p.forEach(([a,b],n)=>x[n?'lineTo':'moveTo'](a*c.width,b*c.height));x.closePath();x.fill();x.stroke();
x.fillStyle='#ff0';p.forEach(([a,b])=>{x.beginPath();x.arc(a*c.width,b*c.height,x.lineWidth*2,0,7);x.fill()});
const z=p.map(q=>q.map(v=>v.toFixed(4)).join(','));dire(z);
document.getElementById('k').textContent=p.length<3?'(encore '+(3-p.length)+' point(s))':'sudo ia-comptage zone '+z.join(' ')}
i.onload=()=>{c.width=i.width;c.height=i.height;d()};i.src='data:image/jpeg;base64,@@IMAGE@@';
c.onclick=e=>{const r=c.getBoundingClientRect();p.push([(e.clientX-r.left)/r.width,(e.clientY-r.top)/r.height]);d()};
document.getElementById('a').onclick=()=>{p.pop();d()};document.getElementById('r').onclick=()=>{p=[];d()};</script>"""

PAGE_RELEVE = STYLE + """<title>Comptage a la main</title><h1>Compter a la main</h1>
<p>Comptez les personnes dont les pieds sont dans la zone jaune, puis Entr&eacute;e. Laissez vide si l'image est inexploitable.</p>
<p><b id="n"></b></p><img id="i"><button id="p">Pr&eacute;c&eacute;dente</button><input id="v" type="number" min="0" max="9999" autofocus>
<button id="s">Suivante</button><div class="ssh"><p>Une fois fini, lancez cette commande sur la station (ssh) :</p><code id="k"></code></div>
<script>const T=@@IMAGES@@,R=T.map(()=>'-');let n=0;const g=q=>document.getElementById(q);
function m(){g('i').src='data:image/jpeg;base64,'+T[n];g('n').textContent='Image '+(n+1)+' sur '+T.length;g('v').value=R[n]==='-'?'':R[n];g('v').focus();
g('k').textContent='sudo ia-comptage bilan '+R.join(',');dire(R)}
function o(e){const v=g('v').value.trim();R[n]=/^\\d+$/.test(v)?v:'-';n=Math.min(T.length-1,Math.max(0,n+e));m()}
g('s').onclick=()=>o(1);g('p').onclick=()=>o(-1);g('v').onkeydown=e=>{if(e.key==='Enter')o(1)};m();</script>"""


def b64(chemin):
    with open(chemin, "rb") as f:
        return base64.b64encode(f.read()).decode()


def capturer():
    """Prend une image (image.jpg) ; renvoie sa taille."""
    r = reglages()
    if r != lire_json(REGLAGES):   # camera enregistree par une version qui n'ecrivait pas les valeurs par defaut
        ecrire(REGLAGES, json.dumps(r))
    p = docker("run", "--rm", *options_conteneur({**r, "materiel": "cpu"}), IMAGE, "image", timeout=120)
    if p.returncode:
        if "401" in p.stderr:
            raise Erreur("La camera refuse l'utilisateur ou le mot de passe. Corrigez-les avant de reessayer : "
                         "Hikvision verrouille le compte apres plusieurs refus.")
        raise Erreur((p.stderr.strip().splitlines() or ["Echec."])[-1])
    return p.stdout.strip()


def verifier(a):
    """Avant une bascule : le comptage est pret et la camera repond."""
    reglages(zone=True)
    exiger_image_cartes()
    exiger_detecteur(a.detecteur)
    taille = capturer()
    os.remove(f"{DONNEES}/image.jpg")
    print(f"Camera prete ({taille}).")


def image(_):
    exiger_image()
    taille = capturer()
    ecrire(f"{DONNEES}/page-zone.html", PAGE_ZONE.replace("@@IMAGE@@", b64(f"{DONNEES}/image.jpg")))
    os.remove(f"{DONNEES}/image.jpg")
    print(f"Image recue ({taille}). Connectez-vous a la console puis ouvrez :\n"
          f"  https://{os.uname().nodename}:8443/api/comptage/page?nom=zone")


def zone(a):
    r = reglages()
    points = []
    for p in a.points:
        if not re.fullmatch(r"[01](\.\d+)?,[01](\.\d+)?", p):
            raise Erreur(f"Point invalide : {p} (attendu : X,Y entre 0 et 1)")
        points.append([min(1.0, float(v)) for v in p.split(",")])
    if len(points) < 3:
        raise Erreur("Trois points au moins.")
    ecrire(REGLAGES, json.dumps({**r, "zone": points}))
    appliquer(f"Zone enregistree ({len(points)} points).")


def regler(a):
    r = reglages()
    if a.detecteur == "dfine" and version_image() is not None:
        exiger_detecteur(a.detecteur)
    if a.detecteur and a.seuil is None and SEUILS_CONSEILLES[a.detecteur] != SEUILS_CONSEILLES[r["detecteur"]]:
        a.seuil = SEUILS_CONSEILLES[a.detecteur]
    for cle in DEFAUTS:
        if getattr(a, cle) is not None:
            r[cle] = getattr(a, cle)
    if not 0.2 <= r["seuil"] <= 0.95 or not 0.2 <= r["intervalle"] <= 60:
        raise Erreur("Seuil entre 0.2 et 0.95, intervalle entre 0.2 et 60 s.")
    ecrire(REGLAGES, json.dumps(r))
    appliquer(", ".join(f"{c} {r[c]}" for c in DEFAUTS))


def appliquer(texte):
    print(texte)
    if en_marche():
        demarrer(None)
    else:
        print("Ensuite : sudo ia-comptage demarrer")


def materiel(e):
    nom = DETECTEURS.get(e.get("detecteur"), "RF-DETR")
    if e["materiel"] == "cpu":
        return f"{nom}, processeur"
    return f"{nom}, carte {e['materiel']}, video decodee par " + ("la carte" if e.get("decodage") == "carte" else "le processeur")


def demarrer(_):
    r, fichier, relance = reglages(zone=True), REGLAGES, "unless-stopped"
    if os.path.exists(CARTES):
        # Bascule : reglages propres aux cartes, dans /run. Pas de relance par Docker, qui remettrait ce conteneur
        # en route avec la machine, en concurrence avec le modele de texte ; ia-bascule le surveille
        r = avec_cartes(r)
        fichier, relance = os.path.join(RUN, "comptage-cartes.json"), "no"
        ecrire(fichier, json.dumps(r))
    exiger_image() if r["materiel"] == "cpu" else exiger_image_cartes()
    exiger_detecteur(r["detecteur"])
    docker("rm", "-f", CONTENEUR)
    if os.path.exists(f"{DONNEES}/etat.json"):
        os.remove(f"{DONNEES}/etat.json")
    p = docker("run", "-d", "--name", CONTENEUR, "--restart", relance, "--log-opt", "max-size=10m",
               *options_conteneur(r, fichier), IMAGE)
    if p.returncode:
        raise Erreur(p.stderr.strip())
    fin = time.time() + 90
    while time.time() < fin:
        e = lire_json(f"{DONNEES}/etat.json")
        if e.get("ok"):
            print(f"Comptage en marche : {e['personnes']} personne(s) dans la zone, {e['ms_par_image']} ms par image ({materiel(e)}).")
            return
        time.sleep(1)
    raise Erreur("Pas encore de resultat : " + (e.get("erreur") or "le detecteur ne demarre pas") + f" (docker logs {CONTENEUR})")


def vue(a):
    """Image de comptage : le moteur ne la dessine que si elle est demandee."""
    if not en_marche():
        raise Erreur("Le comptage est arrete : sudo ia-comptage demarrer")
    if version_image() < 4:
        raise Erreur("Le detecteur installe ne sait pas encadrer les tetes : reinstallez-le (sudo ia-comptage construire), "
                     "puis relancez le comptage.")
    debut = time.time()
    ecrire(VUE_DEMANDEE, "")
    while time.time() < debut + 60:
        try:
            if os.path.getmtime(VUE) > debut:
                with open(VUE, "rb") as f:
                    contenu = f.read()
                fd = os.open(a.fichier, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "wb") as f:
                    f.write(contenu)
                if os.environ.get("SUDO_UID", "").isdigit() and os.environ.get("SUDO_GID", "").isdigit():
                    os.chown(a.fichier, int(os.environ["SUDO_UID"]), int(os.environ["SUDO_GID"]))
                print(f"Image enregistree : {a.fichier}. Elle montre des personnes : effacez-la apres usage.")
                return
        except FileNotFoundError:
            pass
        os.utime(VUE_DEMANDEE)
        time.sleep(0.5)
    raise Erreur(f"Pas d'image : la camera repond-elle ? (sudo ia-comptage etat ; docker logs {CONTENEUR})")


def oublier_vue():
    for f in (VUE, VUE_DEMANDEE):
        if os.path.exists(f):
            os.remove(f)


def arreter(_):
    refuser_bascule()
    docker("rm", "-f", CONTENEUR)
    oublier_vue()
    print("Comptage arrete.")


def etat(a):
    e = lire_json(f"{DONNEES}/etat.json")
    marche = en_marche()
    if not marche or not e or time.time() - e["date"] > 120:
        e = {"ok": False, "erreur": "arrete" if not marche else "pas de resultat recent"}
    e["echantillons"] = len(glob.glob(f"{ECHANTILLONS}/*.json"))
    e["echantillons_restants"] = lire_json(f"{DONNEES}/echantillonnage.json").get("restants", 0)
    if a.json:   # pour la console ; jamais le mot de passe de la camera
        r = {**DEFAUTS, **lire_json(REGLAGES)}
        version = version_image()
        e.update(marche=marche, construit=version is not None, vue=(version or 0) >= 4,
                 comparaison="installer" if (version or 0) < 5 else "compter" if not os.path.exists(f"{DONNEES}/verite.json") else "",
                 zone=bool(r.get("zone")),
                 reglages={c: r.get(c) for c in (*DEFAUTS, "adresse", "utilisateur", "canal", "port")},
                 mesures=os.path.exists(f"{DONNEES}/mesures.csv"))
        print(json.dumps(e))
        return
    print(f"{e['personnes']} personne(s) dans la zone ({e['ms_par_image']} ms par image, {e['image']}, {materiel(e)})." if e["ok"]
          else f"Comptage indisponible : {e['erreur']}")
    print(f"Images de mesure : {e['echantillons']} enregistree(s), {e['echantillons_restants']} a venir.")


def echantillonner(a):
    reglages(zone=True)
    if not 1 <= a.nombre <= 500 or not 1 <= a.toutes <= 86400:
        raise Erreur("De 1 a 500 images, une toutes les 1 a 86400 s.")
    effacer(None)
    ecrire(f"{DONNEES}/echantillonnage.json", json.dumps({"restants": a.nombre, "intervalle": a.toutes, "prochain": 0}))
    print(f"{a.nombre} image(s), une toutes les {a.toutes} s : environ {a.nombre * a.toutes / 3600:.1f} h. Le comptage doit etre en marche.\n"
          "Ces images montrent des personnes : effacez-les apres le bilan (sudo ia-comptage effacer).")


def releve(_):
    noms = sorted(os.path.basename(f)[:-5] for f in glob.glob(f"{ECHANTILLONS}/*.json"))
    if not noms:
        raise Erreur("Aucune image : sudo ia-comptage echantillonner 100")
    ecrire(f"{DONNEES}/releve.json", json.dumps(noms))
    ecrire(f"{DONNEES}/page-releve.html", PAGE_RELEVE.replace("@@IMAGES@@", json.dumps([b64(f"{ECHANTILLONS}/{n}.jpg") for n in noms])))
    print(f"{len(noms)} image(s). Connectez-vous a la console puis ouvrez :\n"
          f"  https://{os.uname().nodename}:8443/api/comptage/page?nom=releve")


def erreurs(couples):
    n = len(couples)
    ecarts = [c - v for v, c in couples]
    return {"images": n, "erreur_moyenne": sum(map(abs, ecarts)) / n, "biais": sum(ecarts) / n, "pire": max(map(abs, ecarts)),
            "exact": 100 * sum(e == 0 for e in ecarts) / n,
            "proche": 100 * sum(abs(e) <= max(1, 0.1 * v) for (v, _), e in zip(couples, ecarts)) / n}


SEUILS = (0.2, 0.25, 0.3, 0.35, 0.4, 0.45, 0.5, 0.55, 0.6, 0.65, 0.7, 0.75, 0.8, 0.85, 0.9)


def ecarts_regles(verites, scores):
    """Ecart (compte - verite) de chaque image, avec le seuil choisi sur toutes les AUTRES images : chaque
    detecteur a son propre reglage, sans etre juge sur les images qui ont servi a le regler. Et le seuil a retenir."""
    ecarts = {t: [sum(s >= t for s in ss) - v for v, ss in zip(verites, scores)] for t in SEUILS}
    totaux = {t: sum(map(abs, e)) for t, e in ecarts.items()}
    choisir = lambda i: min(SEUILS, key=lambda t: (totaux[t] - (abs(ecarts[t][i]) if i is not None else 0), abs(t - 0.4)))  # noqa: E731
    return [ecarts[choisir(i)][i] for i in range(len(verites))], choisir(None)


def comparer(_):
    r, verite = reglages(zone=True), lire_json(f"{DONNEES}/verite.json")
    if not verite:
        raise Erreur("Comptez d'abord les images a la main (ia-comptage releve, puis bilan).")
    exiger_image()
    exiger_detecteur("dfine")
    # Sur la carte du comptage s'il en a une (reglage ou bascule), sinon sur le processeur
    fichier = os.path.join(RUN, "comptage-comparaison.json")
    r = avec_cartes(r)
    os.makedirs(RUN, exist_ok=True)
    ecrire(fichier, json.dumps(r))
    print(f"Comparaison sur {len(verite)} image(s), {'processeur' if r['materiel'] == 'cpu' else 'carte ' + str(r['materiel'])}.", flush=True)
    docker("rm", "-f", COMPARAISON)
    try:
        code = subprocess.run(["docker", "run", "--rm", "--name", COMPARAISON, *options_conteneur(r, fichier), IMAGE, "comparer"]).returncode
    finally:
        docker("rm", "-f", COMPARAISON)
        os.remove(fichier)
    if code:
        raise Erreur("Comparaison interrompue. Relancez-la : elle reprend ou elle s'est arretee.")
    resultats = lire_json(f"{DONNEES}/comparaison.json")["resultats"]
    noms = [n for n in sorted(verite) if all(n in x for x in resultats.values())]
    if not noms:
        raise Erreur("Aucune image exploitable.")
    verites = [verite[n] for n in noms]
    print(f"\n{'Detecteur':30} {'erreur':>6} {'biais':>6} {'pire':>5} {'exact':>6} {'seuil':>6} {'s/image':>8}")

    def ligne(titre, ecarts, seuil, duree):
        x = erreurs([(v, v + e) for v, e in zip(verites, ecarts)])
        print(f"{titre:30} {x['erreur_moyenne']:6.2f} {x['biais']:+6.2f} {x['pire']:5} {x['exact']:5.0f}% {seuil:>6} {duree:>8}")
    service = [lire_json(f"{ECHANTILLONS}/{n}.json") for n in noms]
    if all(service):
        ligne("Comptage pendant la mesure", [e["compte"] - v for e, v in zip(service, verites)], service[0]["seuil"], "-")
    meilleurs = {}
    for cle, titre in (("large", "RF-DETR Large"), ("dfine", "D-FINE X")):
        for tuiles, decoupe in ((1, "image entiere"), (3, "decoupee 3 x 3")):
            x = resultats[f"{cle}-{tuiles}"]
            ecarts, seuil = ecarts_regles(verites, [x[n]["scores"] for n in noms])
            ligne(f"{titre}, {decoupe}", ecarts, seuil, f"{statistics.median(x[n]['ms'] for n in noms) / 1000:.2f}")
            absolus = [abs(e) for e in ecarts]
            if cle not in meilleurs or sum(absolus) < sum(meilleurs[cle][1]):
                meilleurs[cle] = (f"{titre} ({decoupe}, seuil {seuil})", absolus, f"--detecteur {cle} --tuiles {tuiles} --seuil {seuil}")
    # Difference image par image, et son intervalle a 95 % (reechantillonnage, tirage fixe : resultat reproductible)
    (nom_r, err_r, cmd_r), (nom_d, err_d, cmd_d) = meilleurs["large"], meilleurs["dfine"]
    diff, tirage = [d - r for r, d in zip(err_r, err_d)], random.Random(0)
    moyennes = sorted(sum(tirage.choices(diff, k=len(diff))) / len(diff) for _ in range(4000))
    bas, haut = moyennes[100], moyennes[-101]
    print(f"\nD-FINE X se trompe moins sur {sum(d < 0 for d in diff)} image(s), RF-DETR Large sur {sum(d > 0 for d in diff)}, "
          f"autant sur {sum(d == 0 for d in diff)}.\nErreur de D-FINE X moins celle de RF-DETR Large : "
          f"{sum(diff) / len(diff):+.2f} personne par image (entre {bas:+.2f} et {haut:+.2f}).")
    if len(noms) < 30:
        print(f"Conclusion : pas assez d'images ({len(noms)}) pour choisir. Visez 100, a differentes heures.")
    elif bas <= 0 <= haut:
        print("Conclusion : pas de difference nette sur vos images. Gardez le detecteur actuel.")
    else:
        print(f"Conclusion : {nom_d if haut < 0 else nom_r} compte mieux sur vos images.")
        print(f"Pour l'utiliser : console, reglages du comptage ; ou sudo ia-comptage regler {cmd_d if haut < 0 else cmd_r}"
              "\nPendant une bascule : memes options, avec sudo ia-bascule configurer")
    if not all(os.path.exists(f"{ECHANTILLONS}/{n}-origine.jpg") for n in noms):
        print("Attention : images enregistrees par une version plus ancienne, reduites et avec le contour de la zone. "
              "Refaites une mesure avant de decider.")


def bilan(a):
    noms, valeurs = lire_json(f"{DONNEES}/releve.json") or [], a.comptes.split(",")
    if not noms or len(noms) != len(valeurs):
        raise Erreur(f"{len(valeurs)} compte(s) pour {len(noms)} image(s) : refaites « ia-comptage releve ».")
    if not all(re.fullmatch(r"-|\d{1,4}", v) for v in valeurs):
        raise Erreur("Comptes attendus : nombres ou « - », separes par des virgules.")
    ecrire(f"{DONNEES}/verite.json", json.dumps({n: int(v) for n, v in zip(noms, valeurs) if v != "-"}))
    lignes = [(int(v), lire_json(f"{ECHANTILLONS}/{n}.json")) for n, v in zip(noms, valeurs) if v != "-"]
    lignes = [(v, e) for v, e in lignes if e]
    if not lignes:
        raise Erreur("Aucune image comptee.")
    print(f"{'Affluence':14} {'images':>6} {'erreur moy.':>11} {'biais':>7} {'pire':>5} {'exact':>6} {'a 1 ou 10 %':>12}")
    for nom, bas, haut in (("toutes", 0, 9999), ("0 a 5", 0, 5), ("6 a 15", 6, 15), ("16 a 40", 16, 40), ("plus de 40", 41, 9999)):
        c = [(v, e["compte"]) for v, e in lignes if bas <= v <= haut]
        if c:
            x = erreurs(c)
            print(f"{nom:14} {x['images']:6} {x['erreur_moyenne']:11.2f} {x['biais']:+7.2f} {x['pire']:5} {x['exact']:5.0f}% {x['proche']:11.0f}%")
    essais = [(erreurs([(v, sum(s >= t for s in e["scores"])) for v, e in lignes])["erreur_moyenne"], t)
              for t in SEUILS]
    err, seuil = min(essais, key=lambda x: (x[0], abs(x[1] - 0.4)))
    print(f"\nBiais negatif : des personnes sont oubliees ; positif : comptees en trop.\n"
          f"Meilleur seuil sur ces images : {seuil} (erreur moyenne {err:.2f}). A confirmer sur une nouvelle serie d'images.")
    if len(lignes) < 50:
        print(f"Attention : {len(lignes)} image(s) seulement, le resultat reste indicatif (visez 100, a differentes heures).")


def effacer(_):
    # L'enregistrement en cours s'arrete aussi, sinon de nouvelles images arriveraient aussitot
    for f in (glob.glob(f"{ECHANTILLONS}/*") + glob.glob(f"{DONNEES}/page-*.html")
              + [f"{DONNEES}/{n}.json" for n in ("echantillonnage", "releve", "verite", "comparaison")] + [ f"{DONNEES}/image.jpg"]):
        if os.path.exists(f):
            os.remove(f)
    print("Images effacees.")


def purger():
    """Images oubliees : effacees apres 30 jours (a chaque commande, et chaque jour par systemd-tmpfiles)."""
    for f in glob.glob(f"{ECHANTILLONS}/*") + glob.glob(f"{DONNEES}/page-*.html"):
        if time.time() - os.path.getmtime(f) > GARDE_IMAGES_J * 86400:
            os.remove(f)
    # Image de comptage : effacee par le moteur ; ici s'il a ete coupe entre-temps
    if os.path.exists(VUE) and time.time() - os.path.getmtime(VUE) > 120:
        os.remove(VUE)


def main():
    p = argparse.ArgumentParser(prog="ia-comptage", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    s = p.add_subparsers(dest="commande", required=True)
    for f in (construire, image, demarrer, arreter, releve, comparer, effacer):
        s.add_parser(f.__name__).set_defaults(f=f)
    c = s.add_parser("camera"); c.set_defaults(f=camera)
    c.add_argument("adresse"); c.add_argument("utilisateur")
    c.add_argument("--canal", type=int, default=101); c.add_argument("--port", type=int, default=554)
    c = s.add_parser("zone"); c.set_defaults(f=zone); c.add_argument("points", nargs="+")
    c = s.add_parser("verifier"); c.set_defaults(f=verifier); c.add_argument("--detecteur", choices=DETECTEURS)
    c = s.add_parser("regler"); c.set_defaults(f=regler); c.add_argument("--detecteur", choices=DETECTEURS)
    c.add_argument("--seuil", type=float); c.add_argument("--tuiles", type=int, choices=(1, 2, 3))
    c.add_argument("--intervalle", type=float); c.add_argument("--materiel", choices=("cpu", "0", "1"))
    c = s.add_parser("etat"); c.set_defaults(f=etat); c.add_argument("--json", action="store_true")
    c = s.add_parser("vue"); c.set_defaults(f=vue); c.add_argument("fichier", nargs="?", default="comptage.jpg")
    c = s.add_parser("echantillonner"); c.set_defaults(f=echantillonner)
    c.add_argument("nombre", type=int); c.add_argument("--toutes", type=int, default=300)
    c = s.add_parser("bilan"); c.set_defaults(f=bilan); c.add_argument("comptes")
    a = p.parse_args()
    if os.geteuid():
        sys.exit("Lancez avec sudo.")
    os.makedirs(DONNEES, mode=0o700, exist_ok=True)
    try:
        purger()
        a.f(a)
    except (Erreur, OSError, subprocess.TimeoutExpired) as e:
        sys.exit(f"Erreur : {e}")


if __name__ == "__main__":
    main()
