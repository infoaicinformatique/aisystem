#!/usr/bin/env python3
"""Moteur de comptage de personnes (dans le conteneur ia-comptage, lance par « ia-comptage »).

  tourner   compte en continu les personnes de la zone
  image     enregistre une seule image de la camera (/donnees/image.jpg), pour dessiner la zone
  comparer  passe les images de mesure dans RF-DETR Large et D-FINE X (/donnees/comparaison.json)

Une personne est dans la zone si le bas de son cadre (ses pieds) est dans le polygone. Aucune
reconnaissance ni suivi des personnes : seuls des nombres sont gardes, sauf pendant une mesure de
precision (« ia-comptage echantillonner »), ou des images sont enregistrees pour un comptage a la main.
L'image de comptage (tetes encadrees) n'est dessinee que si quelqu'un la regarde, puis elle est effacee.
"""
import collections
import csv
import json
import logging
import os
import statistics
import sys
import threading
import time
import warnings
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
VUE, VUE_DEMANDEE = f"{DONNEES}/vue.jpg", f"{DONNEES}/vue-demandee"   # image de comptage, et date de la derniere demande
VUE_S, VUE_OUBLIEE_S = 3, 15   # une image toutes les 3 s au plus ; effacee 15 s apres la derniere demande


def lire_reglages():
    with open(REGLAGES, encoding="utf-8") as f:
        r = {"seuil": 0.4, "tuiles": 1, "intervalle": 1.0, "materiel": "cpu", **json.load(f)}
    # Point clique tout pres d'un bord : ramene au bord, sinon une personne coupee par le bas de l'image
    # (pieds invisibles, donc cadre arrete au bord) serait hors de la zone
    if r.get("zone"):
        r["zone"] = [[0.0 if v < 0.03 else 1.0 if v > 0.97 else v for v in p] for p in r["zone"]]
    return r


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


class RFDETR:
    def __init__(self, r):
        from rfdetr import RFDETRLarge, RFDETRMedium
        self.modele = (RFDETRLarge if r.get("detecteur") == "large" else RFDETRMedium)(device="cpu" if r["materiel"] == "cpu" else "cuda")

    def personnes(self, rvb):
        d = self.modele.predict(rvb, threshold=SEUIL_BAS)
        return [(*c, s) for c, s, classe in zip(d.xyxy, d.confidence, d.class_id) if int(classe) == PERSONNE]


class DFINE:
    """D-FINE X (Apache 2.0), poids Objects365 puis COCO."""
    POIDS = {"pretrained_model_name_or_path": "ustc-community/dfine-xlarge-obj2coco",
             "revision": "15f18d917eaddcedf9e3ffb082adcfb97a0b2d4d"}

    def __init__(self, r):
        import torch
        from transformers import AutoImageProcessor, DFineForObjectDetection
        from transformers.utils import logging as journal_transformers
        journal_transformers.disable_progress_bar()
        self.torch, self.materiel = torch, "cpu" if r["materiel"] == "cpu" else "cuda"
        self.preparer = AutoImageProcessor.from_pretrained(**self.POIDS)
        self.modele = DFineForObjectDetection.from_pretrained(**self.POIDS).eval().to(self.materiel)
        self.personne = next(int(i) for i, nom in self.modele.config.id2label.items() if nom == "person")

    def personnes(self, rvb):
        with self.torch.inference_mode():
            sortie = self.modele(**self.preparer(images=rvb, return_tensors="pt").to(self.materiel))
            d = self.preparer.post_process_object_detection(sortie, threshold=SEUIL_BAS, target_sizes=[rvb.shape[:2]])[0]
        return [(*c, s) for c, s, classe in zip(d["boxes"].tolist(), d["scores"].tolist(), d["labels"].tolist())
                if classe == self.personne]


class Detecteur:
    def __init__(self, r):
        import torch
        self.torch, self.tuiles = torch, r["tuiles"]
        if r["materiel"] != "cpu" and not torch.cuda.is_available():
            raise RuntimeError("carte graphique demandee mais inaccessible")
        torch.set_num_threads(max(1, int(os.environ.get("IA_COMPTAGE_COEURS", "4"))))
        self.modele = (DFINE if r.get("detecteur") == "dfine" else RFDETR)(r)

    def personnes(self, image):
        """Cadres (x1, y1, x2, y2, score) des personnes de l'image, sans doublon entre les tuiles."""
        from torchvision.ops import nms
        hauteur, largeur = image.shape[:2]
        rvb = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
        cadres = []
        for x1, y1, x2, y2 in decoupe(largeur, hauteur, self.tuiles):
            for a, b, c, e, score in self.modele.personnes(rvb[y1:y2, x1:x2].copy()):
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
    """Cadres des personnes dont les pieds sont dans la zone (polygone en fractions de l'image)."""
    polygone = np.array([[x * largeur, y * hauteur] for x, y in zone], dtype=np.float32)
    return [c for c in cadres
            if cv2.pointPolygonTest(polygone, ((c[0] + c[2]) / 2, min(c[3], hauteur - 1)), False) >= 0]


def tete(cadre, points, scores):
    """Cadre de la tete, d'apres les points du corps (numerotation COCO : 0-4 nez, yeux, oreilles ;
    5-6 epaules ; 11-12 hanches). Tete non reperee : estimee en haut du corps."""
    x1, y1, x2, y2 = cadre[:4]
    l, h = x2 - x1, y2 - y1
    vus = [i for i in range(5) if points is not None and scores[i] > 2]
    if len(vus) < 2:
        c = min(l, max(h / 7, min(l * 0.45, h / 3)))
        return (x1 + x2 - c) / 2, y1, (x1 + x2 + c) / 2, min(y2, y1 + 1.2 * c)
    cx, cy = points[vus].mean(0)
    tailles = [1.7 * np.ptp(points[vus][:, 0])]
    if min(scores[5:7]) > 2:
        tailles.append(0.62 * np.hypot(*(points[5] - points[6])))
        if min(scores[11:13]) > 2:   # de profil, les epaules se confondent : longueur du buste
            tailles.append(0.42 * np.hypot(*((points[5] + points[6] - points[11] - points[12]) / 2)))
    if len(tailles) == 1:
        tailles.append(h / 8)
    c = max(6, min(max(tailles), l, 0.9 * h))
    return max(x1, cx - c / 2), max(y1 - 0.05 * c, cy - 0.72 * c), min(x2, cx + c / 2), min(y2, cy + 0.62 * c)


class Tetes:
    """Repere la tete de chaque personne deja detectee (Keypoint R-CNN de torchvision, licence BSD).
    Charge a la premiere image demandee : le comptage seul n'en a pas besoin."""

    def __init__(self, r):
        import torch
        from torchvision.models.detection import KeypointRCNN_ResNet50_FPN_Weights, keypointrcnn_resnet50_fpn
        self.torch, self.materiel = torch, "cpu" if r["materiel"] == "cpu" else "cuda"
        self.modele = keypointrcnn_resnet50_fpn(weights=KeypointRCNN_ResNet50_FPN_Weights.DEFAULT, progress=False)
        self.modele.eval().to(self.materiel)

    def cadres(self, image, personnes):
        from torchvision.models.detection.roi_heads import keypointrcnn_inference
        if not personnes:
            return []
        m, torch = self.modele, self.torch
        with torch.inference_mode():
            x = torch.from_numpy(cv2.cvtColor(image, cv2.COLOR_BGR2RGB)).to(self.materiel).permute(2, 0, 1).float() / 255
            reduite, _ = m.transform([x])
            (h, l), tetes = reduite.image_sizes[0], m.roi_heads
            echelle = torch.tensor([l / x.shape[2], h / x.shape[1]] * 2, device=self.materiel)
            cadres = [torch.tensor([p[:4] for p in personnes], device=self.materiel) * echelle]
            zones = tetes.keypoint_roi_pool(m.backbone(reduite.tensors), cadres, reduite.image_sizes)
            points, scores = keypointrcnn_inference(tetes.keypoint_predictor(tetes.keypoint_head(zones)), cadres)
            points, scores = (points[0][:, :, :2] / echelle[:2]).cpu().numpy(), scores[0].cpu().numpy()
        return [tete(p, points[i], scores[i]) for i, p in enumerate(personnes)]


def dessiner(image, comptes, tetes, zone, date):
    """Image de comptage : zone, tetes encadrees (vert : comptee ; gris : hors de la zone), compteur en haut a gauche."""
    hauteur, largeur = image.shape[:2]
    e = min(1.0, 1920 / largeur)
    copie = cv2.resize(image, None, fx=e, fy=e, interpolation=cv2.INTER_AREA) if e < 1 else image.copy()
    hauteur, largeur = copie.shape[:2]
    u = max(largeur, hauteur) / 1000
    trait = max(2, round(2.5 * u))
    points = np.array([[int(x * largeur), int(y * hauteur)] for x, y in zone], dtype=np.int32)
    cv2.polylines(copie, [points], True, (0, 220, 255), max(1, trait // 2), cv2.LINE_AA)
    for compte, t in sorted(zip(comptes, tetes), key=lambda c: c[0]):   # les comptees par-dessus
        a, b, c, d = (round(v * e) for v in t)
        epais = trait if compte else max(1, trait // 2)
        cv2.rectangle(copie, (a, b), (c, d), (0, 60, 0) if compte else (40, 40, 40), epais + 2)
        cv2.rectangle(copie, (a, b), (c, d), (60, 230, 60) if compte else (200, 200, 200), epais)
    n = sum(comptes)
    nombre, legende, heure = str(n), "personnes" if n > 1 else "personne", time.strftime("%d/%m/%Y %H:%M:%S", time.localtime(date))
    police, blanc = cv2.FONT_HERSHEY_DUPLEX, (255, 255, 255)
    (ln, hn), _ = cv2.getTextSize(nombre, police, 2.2 * u, max(1, round(3 * u)))
    droite = max(cv2.getTextSize(t, police, k * u, 1)[0][0] for t, k in ((legende, 0.9), (heure, 0.5)))
    m = round(14 * u)
    x2, y2 = m * 4 + ln + droite, m * 3 + hn
    copie[m:y2, m:x2] = (copie[m:y2, m:x2] * 0.25).astype(np.uint8)
    cv2.putText(copie, nombre, (2 * m, 2 * m + hn), police, 2.2 * u, (60, 230, 60), max(1, round(3 * u)), cv2.LINE_AA)
    cv2.putText(copie, legende, (3 * m + ln, 2 * m + round(22 * u)), police, 0.9 * u, blanc, max(1, round(1.3 * u)), cv2.LINE_AA)
    cv2.putText(copie, heure, (3 * m + ln, 2 * m + hn), police, 0.5 * u, blanc, max(1, round(0.8 * u)), cv2.LINE_AA)
    return copie


class Vue:
    """Image de comptage, seulement tant que quelqu'un la demande."""

    def __init__(self, r):
        self.r, self.tetes, self.derniere = r, None, 0

    def demandee(self):
        try:
            return time.time() - os.path.getmtime(VUE_DEMANDEE) < VUE_OUBLIEE_S
        except OSError:
            return False

    def suivre(self, image, cadres, comptees, date):
        if not self.demandee():
            if os.path.exists(VUE):
                os.remove(VUE)
            return
        if image is None or time.time() - self.derniere < VUE_S:
            return
        self.derniere = time.time()
        try:
            cadres = [c for c in cadres if round(c[4], 3) >= self.r["seuil"]]
            try:
                self.tetes = self.tetes or Tetes(self.r)
                tetes = self.tetes.cadres(image, cadres)
            except Exception as e:   # memoire de la carte pleine... : position estimee
                print(f"Reperage des tetes : {type(e).__name__}", file=sys.stderr, flush=True)
                tetes = [tete(c, None, None) for c in cadres]
            comptes = [c in comptees for c in cadres]
            ok, jpg = cv2.imencode(".jpg", dessiner(image, comptes, tetes, self.r["zone"], date), [cv2.IMWRITE_JPEG_QUALITY, 88])
            with open(VUE + ".tmp", "wb") as f:
                f.write(jpg.tobytes())
            os.utime(VUE + ".tmp", (date, date))   # date de l'image, reprise dans le nom du fichier telecharge
            os.replace(VUE + ".tmp", VUE)
        except Exception as e:   # l'image ne doit jamais arreter le comptage
            print(f"Image de comptage : {type(e).__name__}: {e}", file=sys.stderr, flush=True)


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
    # Image d'origine, pleine taille et sans contour : pour comparer des detecteurs (« ia-comptage comparer »)
    cv2.imwrite(f"{dossier}/{nom}-origine.jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 95])
    ecrire(f"{dossier}/{nom}.json", json.dumps({"nom": nom, "seuil": seuil, "scores": scores, "zone": zone,
                                                "compte": sum(s >= seuil for s in scores)}))
    etat_ech["restants"] -= 1
    ecrire(f"{DONNEES}/echantillonnage.json", json.dumps(etat_ech))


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


def lire_json(chemin):
    try:
        with open(chemin, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def comparer(r):
    """Passe les images comptees a la main dans chaque detecteur, image entiere puis decoupee en 3 x 3.
    Reprend ou elle s'etait arretee : le resultat est ecrit apres chaque image."""
    noms, dossier, sortie = sorted(lire_json(f"{DONNEES}/verite.json")), f"{DONNEES}/echantillons", f"{DONNEES}/comparaison.json"
    warnings.filterwarnings("ignore")   # avertissements des bibliotheques, sans interet dans la console
    logging.disable(logging.WARNING)
    fait = lire_json(sortie)
    if fait.get("materiel") != r["materiel"]:   # durees non comparables
        fait = {"materiel": r["materiel"], "resultats": {}}
    for detecteur in ("large", "dfine"):
        faits = {t: fait["resultats"].setdefault(f"{detecteur}-{t}", {}) for t in (1, 3)}
        reste = [n for n in noms if any(n not in f for f in faits.values())]
        if not reste:
            continue
        print(f"{'RF-DETR Large' if detecteur == 'large' else 'D-FINE X'} : {len(reste)} image(s)...", flush=True)
        d, debut = Detecteur({**r, "detecteur": detecteur}), time.time()
        d.personnes(np.zeros((640, 640, 3), dtype=np.uint8))   # mise en route, hors mesure des durees
        for i, nom in enumerate(reste, 1):
            image = cv2.imread(f"{dossier}/{nom}-origine.jpg")
            if image is None:   # mesure faite par une version plus ancienne : image reduite, avec le contour
                image = cv2.imread(f"{dossier}/{nom}.jpg")
            if image is None:
                print(f"Image illisible : {nom}", file=sys.stderr, flush=True)
                continue
            zone = lire_json(f"{dossier}/{nom}.json").get("zone") or r["zone"]
            for d.tuiles in (1, 3):
                t0 = time.time()
                cadres = dans_zone(d.personnes(image), zone, image.shape[1], image.shape[0])
                faits[d.tuiles][nom] = {"scores": sorted((round(c[4], 3) for c in cadres), reverse=True),
                                        "ms": round(1000 * (time.time() - t0))}
            ecrire(sortie, json.dumps(fait))
            if i in (1, 5) or i % 10 == 0 or i == len(reste):
                print(f"  {i}/{len(reste)}, encore {(time.time() - debut) / i * (len(reste) - i) / 60:.0f} min pour ce detecteur", flush=True)
        del d
    return 0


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
    detecteur, vue_image = Detecteur(r), Vue(r)
    recents = collections.deque()      # (date, compte) des 10 dernieres secondes
    minute, valeurs, durees, vue = None, [], collections.deque(maxlen=30), 0
    while True:
        debut = time.time()
        image, date = camera.derniere()
        if image is None:
            recents.clear()
            vue_image.suivre(None, [], [], 0)
            ecrire(f"{DONNEES}/etat.json", json.dumps({"ok": False, "date": debut, "erreur": "la camera n'envoie plus d'image",
                                                      "derniere_image": date or None}))
        elif date > vue:
            vue = date
            cadres = detecteur.personnes(image)
            comptees = dans_zone(cadres, r["zone"], image.shape[1], image.shape[0])
            scores = sorted((round(c[4], 3) for c in comptees), reverse=True)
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
            ech = lire_json(f"{DONNEES}/echantillonnage.json")
            if ech.get("restants", 0) > 0 and debut >= ech.get("prochain", 0):
                ech["prochain"] = debut + ech["intervalle"]
                echantillonner(image, scores, r["seuil"], r["zone"], ech)
            vue_image.suivre(image, cadres, comptees, date)
        time.sleep(max(0.05, r["intervalle"] - (time.time() - debut)))


if __name__ == "__main__":
    reglages = lire_reglages()
    if sys.argv[1:] == ["image"]:
        code = image_unique(reglages)
        sys.stdout.flush()
        os._exit(code)   # sans attendre le fil qui lit encore le flux
    if sys.argv[1:] == ["comparer"]:
        sys.exit(comparer(reglages))
    tourner(reglages)
