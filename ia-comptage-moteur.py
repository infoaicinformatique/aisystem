#!/usr/bin/env python3
"""Moteur de comptage de personnes (dans le conteneur ia-comptage, lance par « ia-comptage »).

  tourner   compte en continu les personnes de la zone
  image     enregistre une seule image de la camera (/donnees/image.jpg), pour dessiner la zone

Une personne est dans la zone si le bas de son cadre (ses pieds) est dans le polygone. Aucune
reconnaissance ni suivi des personnes : seuls des nombres sont gardes, sauf pendant une mesure de
precision (« ia-comptage echantillonner »), ou des images sont enregistrees pour un comptage a la main.
"""
import collections
import csv
import json
import os
import statistics
import sys
import threading
import time
from urllib.parse import quote

os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp")
os.environ.setdefault("OPENCV_LOG_LEVEL", "OFF")
import cv2  # noqa: E402
import numpy as np  # noqa: E402

REGLAGES = os.environ.get("IA_COMPTAGE_REGLAGES", "/reglages.json")
DONNEES = os.environ.get("IA_COMPTAGE_DONNEES", "/donnees")
PERSONNE = 1              # classe « person » de RF-DETR (numerotation COCO d'origine)
SEUIL_BAS = 0.2           # detections gardees dans les echantillons, pour comparer d'autres seuils
IMAGE_PERIMEE_S = 10      # image plus ancienne : la camera ne repond plus, on ne compte pas


def lire_reglages():
    with open(REGLAGES, encoding="utf-8") as f:
        return {"seuil": 0.4, "tuiles": 1, "intervalle": 1.0, "materiel": "cpu", **json.load(f)}


def ecrire(chemin, texte):
    with open(chemin + ".tmp", "w", encoding="utf-8") as f:
        f.write(texte)
    os.replace(chemin + ".tmp", chemin)


def decodeur_carte():
    """Verifie le decodeur video de la carte (NVDEC), sans toucher a la camera. Renvoie None, ou la raison du refus."""
    try:
        from av.codec.hwaccel import HWDevice
        HWDevice("cuda")
        return None
    except Exception as e:   # bibliotheque absente, pilote sans la fonction « video »...
        return type(e).__name__


class Camera(threading.Thread):
    """Lit le flux en continu et ne garde que la derniere image ; se reconnecte toute seule.
    Comptage sur une carte : la video y est aussi decodee (sinon, par le processeur, et etat.json le dit)."""

    def __init__(self, r):
        super().__init__(daemon=True)
        self.url = (f"rtsp://{quote(r['utilisateur'], safe='')}:{quote(r['mot_de_passe'], safe='')}@"
                    f"{r['adresse']}:{r['port']}/Streaming/Channels/{r['canal']}")
        self.verrou, self.image, self.date, self.echecs = threading.Lock(), None, 0, 0
        self.carte = r["materiel"] != "cpu"
        if self.carte and (raison := decodeur_carte()):
            self.vers_processeur(raison)

    def vers_processeur(self, raison):
        self.carte = False
        print(f"Decodage video sur la carte impossible ({raison}) : decodage par le processeur.", file=sys.stderr, flush=True)

    def garder(self, image):
        with self.verrou:
            self.image, self.date = image, time.time()
        self.echecs = 0

    def lire_processeur(self):
        flux = cv2.VideoCapture(self.url, cv2.CAP_FFMPEG,
                                [cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 10000, cv2.CAP_PROP_READ_TIMEOUT_MSEC, 10000])
        while flux.isOpened():
            ok, image = flux.read()
            if not ok:
                break
            self.garder(image)
        flux.release()

    def lire_carte(self):
        import av
        from av.codec.hwaccel import HWAccel
        rates, recue = 0, False
        try:
            with av.open(self.url, options={"rtsp_transport": "tcp"}, timeout=(10, 10),
                         hwaccel=HWAccel("cuda", allow_software_fallback=False)) as flux:
                for paquet in flux.demux(flux.streams.video[0]):
                    try:
                        for image in paquet.decode():
                            self.garder(image)   # convertie seulement si elle est analysee
                            recue, rates = True, 0
                    except Exception as e:       # image abimee, ou format que la carte ne sait pas decoder
                        rates += 1
                        if rates >= 50:
                            if not recue:
                                self.vers_processeur(type(e).__name__)
                            return
        except (OSError, av.error.FFmpegError) as e:   # camera injoignable, refus... Jamais le message complet : il contient le mot de passe
            print(f"Camera : {type(e).__name__}", file=sys.stderr, flush=True)
        except Exception as e:   # flux ouvert, mais refuse par le decodeur
            self.vers_processeur(type(e).__name__)

    def run(self):
        while True:
            (self.lire_carte if self.carte else self.lire_processeur)()
            self.echecs += 1
            # Essais de plus en plus espaces : Hikvision verrouille le compte apres plusieurs refus de suite
            time.sleep(min(3 * 4 ** (self.echecs - 1), 300) if self.echecs < 6 else 300)

    def derniere(self):
        with self.verrou:
            image, date = self.image, self.date
        if time.time() - date >= IMAGE_PERIMEE_S:
            return None, date
        return (image if isinstance(image, np.ndarray) else image.to_ndarray(format="bgr24")), date


def decoupe(largeur, hauteur, tuiles):
    """Image entiere, plus une grille tuiles x tuiles qui se chevauche de 20 % (personnes eloignees)."""
    zones = [(0, 0, largeur, hauteur)]
    if tuiles > 1:
        l, h = int(largeur / (tuiles - 0.2 * (tuiles - 1))), int(hauteur / (tuiles - 0.2 * (tuiles - 1)))
        for j in range(tuiles):
            for i in range(tuiles):
                x, y = min(int(i * l * 0.8), largeur - l), min(int(j * h * 0.8), hauteur - h)
                zones.append((x, y, x + l, y + h))
    return zones


class Detecteur:
    def __init__(self, r):
        import torch
        from rfdetr import RFDETRLarge, RFDETRMedium
        self.torch, self.tuiles = torch, r["tuiles"]
        if r["materiel"] != "cpu" and not torch.cuda.is_available():
            raise RuntimeError("carte graphique demandee mais inaccessible")
        torch.set_num_threads(max(1, int(os.environ.get("IA_COMPTAGE_COEURS", "4"))))
        self.modele = (RFDETRLarge if r.get("detecteur") == "large" else RFDETRMedium)(device="cpu" if r["materiel"] == "cpu" else "cuda")

    def personnes(self, image):
        """Cadres (x1, y1, x2, y2, score) des personnes de l'image, sans doublon entre les tuiles."""
        from torchvision.ops import nms
        hauteur, largeur = image.shape[:2]
        rvb = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
        cadres = []
        for x1, y1, x2, y2 in decoupe(largeur, hauteur, self.tuiles):
            d = self.modele.predict(rvb[y1:y2, x1:x2].copy(), threshold=SEUIL_BAS)
            for (a, b, c, e), score, classe in zip(d.xyxy, d.confidence, d.class_id):
                if int(classe) != PERSONNE:
                    continue
                # Cadre coupe par un bord interieur de tuile : la tuile voisine ou l'image entiere le voit mieux
                if ((x1 > 0 and a < 3) or (y1 > 0 and b < 3) or (x2 < largeur and c > x2 - x1 - 3)
                        or (y2 < hauteur and e > y2 - y1 - 3)):
                    continue
                cadres.append((float(a + x1), float(b + y1), float(c + x1), float(e + y1), float(score)))
        if not cadres:
            return []
        t = self.torch.tensor(cadres)
        return [cadres[i] for i in nms(t[:, :4], t[:, 4], 0.6).tolist()]


def dans_zone(cadres, zone, largeur, hauteur):
    """Scores des personnes dont les pieds sont dans la zone (polygone en fractions de l'image)."""
    polygone = np.array([[x * largeur, y * hauteur] for x, y in zone], dtype=np.float32)
    return sorted((round(s, 3) for x1, _, x2, y2, s in cadres
                   if cv2.pointPolygonTest(polygone, ((x1 + x2) / 2, min(y2, hauteur - 1)), False) >= 0), reverse=True)


def echantillonner(image, scores, seuil, zone, etat_ech):
    """Enregistre une image (contour de la zone seulement : le compte du detecteur n'y figure pas)."""
    hauteur, largeur = image.shape[:2]
    copie = image.copy()
    points = np.array([[int(x * largeur), int(y * hauteur)] for x, y in zone], dtype=np.int32)
    cv2.polylines(copie, [points], True, (0, 255, 255), max(2, largeur // 800))
    if largeur > 1920:
        copie = cv2.resize(copie, (1920, int(hauteur * 1920 / largeur)), interpolation=cv2.INTER_AREA)
    dossier = f"{DONNEES}/echantillons"
    os.makedirs(dossier, mode=0o700, exist_ok=True)
    nom = time.strftime("%Y%m%d-%H%M%S")
    cv2.imwrite(f"{dossier}/{nom}.jpg", copie, [cv2.IMWRITE_JPEG_QUALITY, 85])
    ecrire(f"{dossier}/{nom}.json", json.dumps({"nom": nom, "seuil": seuil, "scores": scores,
                                                "compte": sum(s >= seuil for s in scores)}))
    etat_ech["restants"] -= 1
    ecrire(f"{DONNEES}/echantillonnage.json", json.dumps(etat_ech))


def lire_echantillonnage():
    try:
        with open(f"{DONNEES}/echantillonnage.json", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def image_unique(r):
    camera = Camera(r)
    camera.start()
    fin = time.time() + 30
    while time.time() < fin:
        image, _ = camera.derniere()
        if image is not None:
            cv2.imwrite(f"{DONNEES}/image.jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 90])
            print(f"{image.shape[1]}x{image.shape[0]}")
            return 0
        if camera.echecs:   # un seul essai (compte verrouille apres plusieurs refus)
            break
        time.sleep(0.2)
    print("Aucune image de la camera : verifiez l'adresse, le port RTSP et le canal.", file=sys.stderr)
    return 1


def noter_minute(minute, valeurs):
    chemin = f"{DONNEES}/mesures.csv"
    neuf = not os.path.exists(chemin)
    with open(chemin, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f, delimiter=";")
        if neuf:
            w.writerow(["minute", "personnes", "minimum", "maximum", "images"])
        w.writerow([minute, round(statistics.median(valeurs)), min(valeurs), max(valeurs), len(valeurs)])


def tourner(r):
    camera = Camera(r)
    camera.start()
    detecteur = Detecteur(r)
    recents = collections.deque()      # (date, compte) des 10 dernieres secondes
    minute, valeurs, durees, vue = None, [], collections.deque(maxlen=30), 0
    while True:
        debut = time.time()
        image, date = camera.derniere()
        if image is None:
            recents.clear()
            ecrire(f"{DONNEES}/etat.json", json.dumps({"ok": False, "date": debut, "erreur": "la camera n'envoie plus d'image",
                                                      "derniere_image": date or None}))
        elif date > vue:
            vue = date
            scores = dans_zone(detecteur.personnes(image), r["zone"], image.shape[1], image.shape[0])
            compte = sum(s >= r["seuil"] for s in scores)
            durees.append(time.time() - debut)
            recents.append((debut, compte))
            while recents and recents[0][0] < debut - 10:
                recents.popleft()
            ecrire(f"{DONNEES}/etat.json", json.dumps({
                "ok": True, "date": debut, "personnes": round(statistics.median(c for _, c in recents)), "brut": compte,
                "ms_par_image": round(1000 * statistics.median(durees)), "materiel": r["materiel"],
                "decodage": "carte" if camera.carte else "processeur",
                "detecteur": r.get("detecteur", "medium"),
                "image": f"{image.shape[1]}x{image.shape[0]}"}))
            m = time.strftime("%Y-%m-%d %H:%M", time.localtime(debut))
            if m != minute:
                if valeurs:
                    noter_minute(minute, valeurs)
                minute, valeurs = m, []
            valeurs.append(compte)
            ech = lire_echantillonnage()
            if ech.get("restants", 0) > 0 and debut >= ech.get("prochain", 0):
                ech["prochain"] = debut + ech["intervalle"]
                echantillonner(image, scores, r["seuil"], r["zone"], ech)
        time.sleep(max(0.05, r["intervalle"] - (time.time() - debut)))


if __name__ == "__main__":
    reglages = lire_reglages()
    if sys.argv[1:] == ["image"]:
        code = image_unique(reglages)
        sys.stdout.flush()
        os._exit(code)   # sans attendre le fil qui lit encore le flux
    tourner(reglages)
