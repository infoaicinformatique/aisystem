#!/usr/bin/env python3
"""Generation d'images avec ComfyUI (option) : dans Open WebUI (bouton « Image » des discussions) et
dans l'interface ComfyUI elle-meme.

  ia-images etat [--json]                       etat, place sur les cartes, modeles installes
  ia-images catalogue [--json]                  modeles d'images proposes
  ia-images activer [--place carte|partage] [--modeles a,b] [--interface oui|non] [--memoire GO]
                                                installe et demarre ComfyUI, regle Open WebUI
  ia-images desactiver                          arrete ComfyUI et rend la carte au modele de texte
  ia-images modele ajouter|retirer NOM          ajoute ou retire un modele d'images
  ia-images interface oui|non                   interface ComfyUI sur le reseau local (port 8188)
  ia-images appliquer                           (re)cree le conteneur et regle Open WebUI
  ia-images maj                                 reconstruit ComfyUI (version fixee par IA-Station)

Deux places possibles :
  carte    la seconde carte entiere pour les images (recommande) ; le modele de texte passe sur la
           premiere carte, il doit donc y tenir (32 Go : profils « rapide », 4 bits, MoE) ;
  partage  le modele de texte garde les deux cartes mais laisse de la place sur chacune
           (IA_IMAGES_MEMOIRE ou --memoire, 14 Go par defaut) ; seuls les modeles « legers » sont
           utilisables. Avant de toucher au moteur, ia-images verifie que le modele de texte garde
           assez de place et indique, sinon, la memoire maximale possible pour les images.
Si le modele de texte ne redemarre pas avec la nouvelle place, la configuration d'avant revient.

Modeles sous licence Apache 2.0, utilisables commercialement : Z-Image Turbo (rapide,
photo-realiste, texte dans l'image), Qwen-Image 2512 (le meilleur pour le texte, affiches, schemas),
Qwen-Image-Edit 2511 (retouche d'une image envoyee dans la discussion).
FLUX 3 Image Klein (flux3-klein, Black Forest Labs) : licence FLUX Kommunity, usage non commercial ;
depot verrouille, il faut accepter la licence sur Hugging Face et enregistrer un jeton de ce compte.
Ming-Image 0.2 Design (ming-image, inclusionAI, licence MIT) : graphisme et mises en page riches en
texte ; seconde carte entiere seulement (26 Go).
"""
import fcntl
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid

ETC = os.environ.get("IA_ETC", "/etc/ia")
STATION = os.path.join(ETC, "station.conf")
VLLM_CONF = os.environ.get("IA_VLLM_CONF", os.path.join(ETC, "vllm.conf"))
LIB = os.environ.get("IA_LIB", "/usr/local/lib/ia")
BIN = os.environ.get("IA_BIN", "/usr/local/bin")
DOSSIER = os.environ.get("IA_IMAGES_DIR", "/opt/ia/comfyui")
VERROU = os.environ.get("IA_VERROU_MOTEUR", "/run/lock/ia-moteur.lock")
VLLM_URL = os.environ.get("IA_VLLM", "http://127.0.0.1:8000")
TEST = bool(os.environ.get("IA_TEST"))

COMFYUI_VERSION = "v0.47.2"
IMAGE = f"ia-station/comfyui:{COMFYUI_VERSION}"
CONTENEUR = "ia-images"
PORT = 8188
URL = f"http://127.0.0.1:{PORT}"
CARTE_IMAGES = 1           # la seconde carte
PREFIXE_CONNEXION = "ia-"  # connexions d'images d'Open WebUI gerees par IA-Station
ACCES_PUBLIC = [{"principal_type": "user", "principal_id": "*", "permission": "read"}]


class Erreur(Exception):
    pass


def dire(*morceaux):
    print(time.strftime("%F %T"), *morceaux, flush=True)


# ------------------------------------------------------------------------- catalogue et workflows
def _z_image(diffusion, encodeur):
    """Z-Image Turbo : 8 etapes, sans guidage (cfg 1), echantillonneur res_multistep."""
    return {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": diffusion, "weight_dtype": "default"}},
        "2": {"class_type": "CLIPLoader", "inputs": {"clip_name": encodeur, "type": "lumina2", "device": "default"}},
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": "ae.safetensors"}},
        "4": {"class_type": "ModelSamplingAuraFlow", "inputs": {"model": ["1", 0], "shift": 3.0}},
        "5": {"class_type": "CLIPTextEncode", "inputs": {"text": "", "clip": ["2", 0]}},
        "6": {"class_type": "ConditioningZeroOut", "inputs": {"conditioning": ["5", 0]}},
        "7": {"class_type": "EmptySD3LatentImage", "inputs": {"width": 1024, "height": 1024, "batch_size": 1}},
        "8": {"class_type": "KSampler", "inputs": {
            "model": ["4", 0], "positive": ["5", 0], "negative": ["6", 0], "latent_image": ["7", 0],
            "seed": 0, "steps": 8, "cfg": 1.0, "sampler_name": "res_multistep", "scheduler": "simple", "denoise": 1.0}},
        "9": {"class_type": "VAEDecode", "inputs": {"samples": ["8", 0], "vae": ["3", 0]}},
        "10": {"class_type": "SaveImage", "inputs": {"images": ["9", 0], "filename_prefix": "ia-station/z-image"}},
    }


def _flux3_klein(diffusion, encodeur):
    """FLUX 3 Image Klein (distille) : 15 etapes, sans guidage (cfg 1), echantillonneur er_sde, comme le
    modele de chaine officiel de ComfyUI. Klein attend une description complete de la scene : Open WebUI
    la fait ecrire par le modele de texte (generation de la consigne d'image), d'ou l'absence ici du
    reecrivain de consignes de BFL (Qwen3.5 9B, 7 a 19 Go de plus)."""
    return {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": diffusion, "weight_dtype": "default"}},
        "2": {"class_type": "CLIPLoader", "inputs": {"clip_name": encodeur, "type": "flux3", "device": "default"}},
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": "flux2-vae.safetensors"}},
        "5": {"class_type": "CLIPTextEncode", "inputs": {"text": "", "clip": ["2", 0]}},
        "6": {"class_type": "CLIPTextEncode", "inputs": {"text": "", "clip": ["2", 0]}},
        "7": {"class_type": "EmptyFlux2LatentImage", "inputs": {"width": 1024, "height": 1024, "batch_size": 1}},
        "8": {"class_type": "KSampler", "inputs": {
            "model": ["1", 0], "positive": ["5", 0], "negative": ["6", 0], "latent_image": ["7", 0],
            "seed": 0, "steps": 15, "cfg": 1.0, "sampler_name": "er_sde", "scheduler": "simple", "denoise": 1.0}},
        "9": {"class_type": "VAEDecode", "inputs": {"samples": ["8", 0], "vae": ["3", 0]}},
        "10": {"class_type": "SaveImage", "inputs": {"images": ["9", 0], "filename_prefix": "ia-station/flux3-klein"}},
    }


NOEUDS_GENERATION = [
    {"type": "prompt", "key": "text", "node_ids": ["5"]},
    {"type": "width", "key": "width", "node_ids": ["7"]},
    {"type": "height", "key": "height", "node_ids": ["7"]},
    {"type": "n", "key": "batch_size", "node_ids": ["7"]},
    {"type": "steps", "key": "steps", "node_ids": ["8"]},
    {"type": "seed", "key": "seed", "node_ids": ["8"]},
]


def _ming_image():
    """Ming-Image 0.2 Design (inclusionAI) : 12 etapes, echantillonneur euler, sans guidage (BasicGuider),
    decalage ModelSamplingFlux calcule sur la taille de l'image, comme le modele de chaine officiel de
    ComfyUI. Encodeur Ling-mini-2.0 en int8 (19,5 Go) : ComfyUI le decharge apres l'encodage du texte."""
    return {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": "ming_image_0.2_design_int8_convrot.safetensors", "weight_dtype": "default"}},
        "2": {"class_type": "CLIPLoader", "inputs": {"clip_name": "ming_image_0.2_ling_mini_2.0_int8_convrot.safetensors", "type": "qwen_image", "device": "default"}},
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": "ming_image_vae_bf16.safetensors"}},
        "4": {"class_type": "ModelSamplingFlux", "inputs": {"model": ["1", 0], "max_shift": 1.15, "base_shift": 0.5, "width": 1024, "height": 1024}},
        "5": {"class_type": "CLIPTextEncode", "inputs": {"text": "", "clip": ["2", 0]}},
        "7": {"class_type": "EmptyLatentImage", "inputs": {"width": 1024, "height": 1024, "batch_size": 1}},
        "11": {"class_type": "RandomNoise", "inputs": {"noise_seed": 0}},
        "12": {"class_type": "BasicGuider", "inputs": {"model": ["4", 0], "conditioning": ["5", 0]}},
        "13": {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "euler"}},
        "14": {"class_type": "BasicScheduler", "inputs": {"model": ["4", 0], "scheduler": "simple", "steps": 12, "denoise": 1.0}},
        "8": {"class_type": "SamplerCustomAdvanced", "inputs": {
            "noise": ["11", 0], "guider": ["12", 0], "sampler": ["13", 0], "sigmas": ["14", 0], "latent_image": ["7", 0]}},
        "9": {"class_type": "VAEDecode", "inputs": {"samples": ["8", 0], "vae": ["3", 0]}},
        "10": {"class_type": "SaveImage", "inputs": {"images": ["9", 0], "filename_prefix": "ia-station/ming-image"}},
    }


NOEUDS_MING = [
    {"type": "prompt", "key": "text", "node_ids": ["5"]},
    {"type": "width", "key": "width", "node_ids": ["7", "4"]},
    {"type": "height", "key": "height", "node_ids": ["7", "4"]},
    {"type": "n", "key": "batch_size", "node_ids": ["7"]},
    {"type": "steps", "key": "steps", "node_ids": ["14"]},
    {"type": "seed", "key": "noise_seed", "node_ids": ["11"]},
]


def _qwen_image():
    """Qwen-Image 2512 : 30 etapes, guidage 4."""
    return {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": "qwen_image_2512_fp8_e4m3fn.safetensors", "weight_dtype": "default"}},
        "2": {"class_type": "CLIPLoader", "inputs": {"clip_name": "qwen_2.5_vl_7b_fp8_scaled.safetensors", "type": "qwen_image", "device": "default"}},
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": "qwen_image_vae.safetensors"}},
        "4": {"class_type": "ModelSamplingAuraFlow", "inputs": {"model": ["1", 0], "shift": 3.1}},
        "5": {"class_type": "CLIPTextEncode", "inputs": {"text": "", "clip": ["2", 0]}},
        "6": {"class_type": "CLIPTextEncode", "inputs": {"text": "", "clip": ["2", 0]}},
        "7": {"class_type": "EmptySD3LatentImage", "inputs": {"width": 1328, "height": 1328, "batch_size": 1}},
        "8": {"class_type": "KSampler", "inputs": {
            "model": ["4", 0], "positive": ["5", 0], "negative": ["6", 0], "latent_image": ["7", 0],
            "seed": 0, "steps": 30, "cfg": 4.0, "sampler_name": "euler", "scheduler": "simple", "denoise": 1.0}},
        "9": {"class_type": "VAEDecode", "inputs": {"samples": ["8", 0], "vae": ["3", 0]}},
        "10": {"class_type": "SaveImage", "inputs": {"images": ["9", 0], "filename_prefix": "ia-station/qwen-image"}},
    }


def _qwen_image_edit():
    """Qwen-Image-Edit 2511 : l'image envoyee (ramenee a 1 megapixel) est retouchee selon la consigne."""
    return {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": "qwen_image_edit_2511_fp8mixed.safetensors", "weight_dtype": "default"}},
        "2": {"class_type": "CLIPLoader", "inputs": {"clip_name": "qwen_2.5_vl_7b_fp8_scaled.safetensors", "type": "qwen_image", "device": "default"}},
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": "qwen_image_vae.safetensors"}},
        "4": {"class_type": "ModelSamplingAuraFlow", "inputs": {"model": ["1", 0], "shift": 3.0}},
        "11": {"class_type": "LoadImage", "inputs": {"image": "exemple.png"}},
        "12": {"class_type": "ImageScaleToTotalPixels", "inputs": {
            "image": ["11", 0], "upscale_method": "lanczos", "megapixels": 1.0, "resolution_steps": 8}},
        "5": {"class_type": "TextEncodeQwenImageEditPlus", "inputs": {
            "clip": ["2", 0], "prompt": "", "vae": ["3", 0], "image1": ["12", 0]}},
        "6": {"class_type": "TextEncodeQwenImageEditPlus", "inputs": {
            "clip": ["2", 0], "prompt": "", "vae": ["3", 0], "image1": ["12", 0]}},
        "13": {"class_type": "VAEEncode", "inputs": {"pixels": ["12", 0], "vae": ["3", 0]}},
        "8": {"class_type": "KSampler", "inputs": {
            "model": ["4", 0], "positive": ["5", 0], "negative": ["6", 0], "latent_image": ["13", 0],
            "seed": 0, "steps": 30, "cfg": 4.0, "sampler_name": "euler", "scheduler": "simple", "denoise": 1.0}},
        "9": {"class_type": "VAEDecode", "inputs": {"samples": ["8", 0], "vae": ["3", 0]}},
        "10": {"class_type": "SaveImage", "inputs": {"images": ["9", 0], "filename_prefix": "ia-station/qwen-edit"}},
    }


NOEUDS_RETOUCHE = [
    {"type": "image", "key": "image", "node_ids": ["11"]},
    {"type": "prompt", "key": "prompt", "node_ids": ["5"]},
    {"type": "steps", "key": "steps", "node_ids": ["8"]},
    {"type": "seed", "key": "seed", "node_ids": ["8"]},
]

ZI = "Comfy-Org/z_image_turbo"
QI = "Comfy-Org/Qwen-Image_ComfyUI"
QE = "Comfy-Org/Qwen-Image-Edit_ComfyUI"
FK = "black-forest-labs/flux-3-image-klein-comfy"
MI = "Comfy-Org/Ming-Image"   # depot verrouille : licence a accepter sur Hugging Face
# fichier : (depot Hugging Face, chemin dans le depot, dossier de ComfyUI, taille approximative en Go)
FICHIERS = {
    "z_image_turbo_bf16.safetensors": (ZI, "split_files/diffusion_models/z_image_turbo_bf16.safetensors", "diffusion_models", 12.3),
    "z_image_turbo_int8_convrot.safetensors": (ZI, "split_files/diffusion_models/z_image_turbo_int8_convrot.safetensors", "diffusion_models", 6.2),
    "qwen_3_4b.safetensors": (ZI, "split_files/text_encoders/qwen_3_4b.safetensors", "text_encoders", 8.0),
    "qwen_3_4b_fp8_mixed.safetensors": (ZI, "split_files/text_encoders/qwen_3_4b_fp8_mixed.safetensors", "text_encoders", 5.6),
    "ae.safetensors": (ZI, "split_files/vae/ae.safetensors", "vae", 0.3),
    "qwen_image_2512_fp8_e4m3fn.safetensors": (QI, "split_files/diffusion_models/qwen_image_2512_fp8_e4m3fn.safetensors", "diffusion_models", 20.4),
    "qwen_2.5_vl_7b_fp8_scaled.safetensors": (QI, "split_files/text_encoders/qwen_2.5_vl_7b_fp8_scaled.safetensors", "text_encoders", 9.4),
    "qwen_image_vae.safetensors": (QI, "split_files/vae/qwen_image_vae.safetensors", "vae", 0.3),
    "qwen_image_edit_2511_fp8mixed.safetensors": (QE, "split_files/diffusion_models/qwen_image_edit_2511_fp8mixed.safetensors", "diffusion_models", 20.5),
    "flux3-image-klein-bf16.safetensors": (FK, "diffusion_models/flux3-image-klein-bf16.safetensors", "diffusion_models", 11.1),
    "flux3-image-klein-int8-convrot.safetensors": (FK, "diffusion_models/flux3-image-klein-int8-convrot.safetensors", "diffusion_models", 5.8),
    "qwen3vl_4b_bf16.safetensors": (FK, "text_encoders/qwen3vl_4b_bf16.safetensors", "text_encoders", 8.9),
    "qwen3vl_4b_int8_convrot.safetensors": (FK, "text_encoders/qwen3vl_4b_int8_convrot.safetensors", "text_encoders", 4.9),
    "flux2-vae.safetensors": (FK, "vae/flux2-vae.safetensors", "vae", 0.3),
    "ming_image_0.2_design_int8_convrot.safetensors": (MI, "diffusion_models/ming_image_0.2_design_int8_convrot.safetensors", "diffusion_models", 6.2),
    "ming_image_0.2_ling_mini_2.0_int8_convrot.safetensors": (MI, "text_encoders/ming_image_0.2_ling_mini_2.0_int8_convrot.safetensors", "text_encoders", 19.5),
    "ming_image_vae_bf16.safetensors": (MI, "vae/ming_image_vae_bf16.safetensors", "vae", 0.3),
}

CATALOGUE = {
    "z-image-turbo": {
        "nom": "Z-Image Turbo",
        "description": "Rapide (quelques secondes), photo-réaliste, écrit du texte dans l'image (français, anglais, chinois).",
        "fichiers": ["z_image_turbo_bf16.safetensors", "qwen_3_4b.safetensors", "ae.safetensors"],
        "workflow": lambda: _z_image("z_image_turbo_bf16.safetensors", "qwen_3_4b.safetensors"),
        "fichiers_leger": ["z_image_turbo_int8_convrot.safetensors", "qwen_3_4b_fp8_mixed.safetensors", "ae.safetensors"],
        "workflow_leger": lambda: _z_image("z_image_turbo_int8_convrot.safetensors", "qwen_3_4b_fp8_mixed.safetensors"),
        "taille": "1024x1024", "retouche": False,
    },
    "qwen-image": {
        "nom": "Qwen-Image 2512",
        "description": "Le plus précis pour le texte, les affiches, les schémas et les consignes détaillées (environ 30 s par image).",
        "fichiers": ["qwen_image_2512_fp8_e4m3fn.safetensors", "qwen_2.5_vl_7b_fp8_scaled.safetensors", "qwen_image_vae.safetensors"],
        "workflow": _qwen_image,
        "taille": "1328x1328", "retouche": False,
    },
    "qwen-image-edit": {
        "nom": "Qwen-Image-Edit 2511",
        "description": "Retouche une image envoyée dans la discussion : changer un objet, le fond, le style, ajouter du texte...",
        "fichiers": ["qwen_image_edit_2511_fp8mixed.safetensors", "qwen_2.5_vl_7b_fp8_scaled.safetensors", "qwen_image_vae.safetensors"],
        "workflow": _qwen_image_edit,
        "taille": "", "retouche": True,
    },
    "flux3-klein": {
        "nom": "FLUX 3 Image Klein",
        "description": "Black Forest Labs, très détaillé et photo-réaliste (une dizaine de secondes). Licence FLUX Kommunity : "
                       "usage non commercial (à accepter sur Hugging Face avant l'installation).",
        "fichiers": ["flux3-image-klein-bf16.safetensors", "qwen3vl_4b_bf16.safetensors", "flux2-vae.safetensors"],
        "workflow": lambda: _flux3_klein("flux3-image-klein-bf16.safetensors", "qwen3vl_4b_bf16.safetensors"),
        "fichiers_leger": ["flux3-image-klein-int8-convrot.safetensors", "qwen3vl_4b_int8_convrot.safetensors", "flux2-vae.safetensors"],
        "workflow_leger": lambda: _flux3_klein("flux3-image-klein-int8-convrot.safetensors", "qwen3vl_4b_int8_convrot.safetensors"),
        "taille": "1024x1024", "retouche": False,
    },
    "ming-image": {
        "nom": "Ming-Image 0.2 Design",
        "description": "Graphisme (inclusionAI) : affiches, pages web, cartes, logos, mises en page avec beaucoup de texte "
                       "(environ 30 s par image). Seconde carte entière seulement.",
        "fichiers": ["ming_image_0.2_design_int8_convrot.safetensors", "ming_image_0.2_ling_mini_2.0_int8_convrot.safetensors",
                     "ming_image_vae_bf16.safetensors"],
        "workflow": _ming_image, "noeuds": NOEUDS_MING,
        "taille": "1024x1024", "retouche": False,
    },
}
DEFAUT = "z-image-turbo"


def fichiers_de(nom, place):
    m = CATALOGUE[nom]
    return m["fichiers_leger"] if place == "partage" else m["fichiers"]


def workflow_de(nom, place):
    m = CATALOGUE[nom]
    return (m["workflow_leger"] if place == "partage" else m["workflow"])()


def utilisable(nom, place):
    return place != "partage" or "fichiers_leger" in CATALOGUE[nom]


# ------------------------------------------------------------------------- fichiers de reglages
def lire_conf(chemin):
    valeurs = {}
    try:
        with open(chemin) as f:
            for ligne in f:
                ligne = ligne.strip()
                if "=" in ligne and not ligne.startswith("#"):
                    k, v = ligne.split("=", 1)
                    valeurs[k.strip()] = v.strip().strip('"')
    except OSError:
        pass
    return valeurs


def fixer(chemin, valeurs):
    try:
        with open(chemin) as f:
            lignes = f.read().splitlines()
    except OSError:
        lignes = []
    restantes = dict(valeurs)
    for i, ligne in enumerate(lignes):
        k = ligne.split("=", 1)[0].strip()
        if "=" in ligne and not ligne.lstrip().startswith("#") and k in restantes:
            lignes[i] = f'{k}="{restantes.pop(k)}"'
    lignes += [f'{k}="{v}"' for k, v in restantes.items()]
    tmp = chemin + ".tmp"
    with open(tmp, "w") as f:
        f.write("\n".join(lignes) + "\n")
    if os.path.exists(chemin):
        shutil.copymode(chemin, tmp)
    os.replace(tmp, chemin)


def reglages():
    s = lire_conf(STATION)
    modeles = [m for m in s.get("IA_IMAGES_MODELES", DEFAUT).replace(",", " ").split() if m in CATALOGUE]
    return {
        "actif": s.get("IA_IMAGES", "non") == "oui",
        "place": s.get("IA_IMAGES_PLACE", "carte") if s.get("IA_IMAGES_PLACE") in ("carte", "partage") else "carte",
        "modeles": modeles or [DEFAUT],
        "interface": s.get("IA_IMAGES_INTERFACE", "non") == "oui",
        "memoire": int(s.get("IA_IMAGES_MEMOIRE", "14") or 14),
        "deux_modeles": s.get("IA_DEUX_MODELES", "non") == "oui",
    }


# ------------------------------------------------------------------------- outils systeme
def executer(*cmd, check=True, timeout=None, sortie=True):
    r = subprocess.run(cmd, capture_output=sortie, text=True, timeout=timeout)
    if check and r.returncode:
        raise Erreur(((r.stderr or r.stdout or "") if sortie else "").strip()[-800:] or f"{cmd[0]} a echoue")
    return (r.stdout or "") if sortie else ""


def http(url, donnees=None, timeout=10):
    req = urllib.request.Request(url, data=json.dumps(donnees).encode() if donnees is not None else None,
                                 headers={"Content-Type": "application/json"} if donnees is not None else {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"null")


def etat_conteneur():
    try:
        return executer("docker", "inspect", "-f", "{{.State.Status}}", CONTENEUR, check=False).strip() or "absent"
    except FileNotFoundError:
        return "absent"


def pret():
    try:
        return bool(http(f"{URL}/system_stats", timeout=3))
    except (OSError, ValueError):
        return False


def nb_cartes():
    if os.environ.get("IA_NB_CARTES"):
        return int(os.environ["IA_NB_CARTES"])
    try:
        return sum(1 for ligne in executer("nvidia-smi", "-L", check=False).splitlines() if ligne.startswith("GPU"))
    except FileNotFoundError:
        return 0


def memoire_carte_mio(index=CARTE_IMAGES):
    if os.environ.get("IA_MEMOIRE_CARTE_MIO"):
        return int(os.environ["IA_MEMOIRE_CARTE_MIO"])
    sortie = executer("nvidia-smi", "-i", str(index), "--query-gpu=memory.total", "--format=csv,noheader,nounits", check=False)
    return int(sortie.strip().splitlines()[0]) if sortie.strip() else 32607


def jeton_hf():
    return lire_conf(os.path.join(ETC, "vllm.env")).get("HF_TOKEN", "")


def verrou():
    os.makedirs(os.path.dirname(VERROU), exist_ok=True)
    f = open(VERROU, "w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise Erreur("Une autre operation sur le moteur est en cours (reglage, mise a jour...) : reessayez apres.")
    return f


# Cache KV minimal laisse au modele de texte en place « partage ». Large : l'estimation des poids ne compte ni
# les brouillons de decodage speculatif (DFlash : ~2 Go par carte) ni l'encodeur d'images.
KV_MINIMUM_MIO = 4096
# Place « carte » : le modele est seul sur sa carte et son prereglage (ia-prereglages, IA_UNE_CARTE=1)
# borne deja le nombre de requetes a la memoire restante ; il faut seulement un cache utile.
KV_MINIMUM_CARTE_MIO = 2048


def part_documents_mio(total):
    """Memoire par carte laissee aux embeddings et au reranker (IA_RAG_GPU=oui), comme ia-vllm-lancer."""
    s = lire_conf(STATION)
    if s.get("IA_RAG", "oui") == "non" or s.get("IA_RAG_GPU") != "oui":
        return 0
    go = int(s["IA_RAG_GPU_GO"]) if s.get("IA_RAG_GPU_GO", "").isdigit() else 3
    return go * 1024 * (2 if nb_cartes() < 2 else 1)


def memoire_images_max_mio():
    """Memoire par carte que la place « partage » peut donner aux images sans empecher le modele de texte
    de demarrer : (memoire du moteur avant les images) - (embeddings sur les cartes) - (poids, activations
    et cache KV minimal du modele). None si l'estimation est impossible (on laisse alors faire l'essai)."""
    v = lire_conf(VLLM_CONF)
    avant = v.get("VLLM_IMAGES_AVANT") or ";".join([v.get("VLLM_GPUS", "all"), v.get("VLLM_TP", "2"),
                                                    v.get("VLLM_REPARTITION", "tp"), v.get("VLLM_GPU_MEM", "0.92")])
    _, _, rep, mem = (avant.split(";") + ["", "", "", ""])[:4]
    if TEST:
        besoin = int(os.environ["IA_TEST_BESOIN_MIO"]) if os.environ.get("IA_TEST_BESOIN_MIO") else None
    else:
        try:
            inv = json.loads(executer(f"{BIN}/ia-prereglages", "--json", timeout=120) or "{}")
        except (Erreur, ValueError, OSError, subprocess.TimeoutExpired):
            return None
        modele = v.get("VLLM_MODELE", "")
        m = next((x for x in inv.get("modeles", []) if x.get("depot") == modele), None)
        besoin = ((m or {}).get("besoin_carte_mio") or {}).get(rep or "tp")
    if not besoin:
        return None
    total = memoire_carte_mio()
    # ia-images arrondit la part du moteur au centieme inferieur : 1 % de marge
    return int(total * (float(mem or 0.92) - 0.01)) - part_documents_mio(total) - besoin - KV_MINIMUM_MIO


def principal_tient_sur_une_carte():
    """Le modele de texte actuel tient-il seul sur une carte : poids, activations, embeddings et reranker
    s'ils sont sur les cartes (IA_RAG_GPU=oui) et un cache KV minimal ? (Le mode « une copie par carte »
    ne le dit pas : pour un modele MoE, vLLM y repartit les experts sur les deux cartes.)"""
    if TEST:
        return os.environ.get("IA_TEST_UNE_CARTE", "oui") == "oui"
    try:
        inv = json.loads(executer(f"{BIN}/ia-prereglages", "--json", timeout=120) or "{}")
    except (Erreur, ValueError, subprocess.TimeoutExpired):
        return False
    v = lire_conf(VLLM_CONF)
    modele = v.get("VLLM_MODELE", "")
    m = next((x for x in inv.get("modeles", []) if x.get("actuel") or x.get("depot") == modele), None)
    if not m:
        return False
    besoin = (m.get("besoin_carte_mio") or {}).get("une") or (m.get("besoin_carte_mio") or {}).get("dp")
    if not besoin:
        return False
    avant = v.get("VLLM_IMAGES_AVANT") or ";;;" + v.get("VLLM_GPU_MEM", "0.92")
    mem = float((avant.split(";") + ["", "", "", ""])[3] or 0.92)
    total = memoire_carte_mio(0)
    return int(total * (mem - 0.01)) - part_documents_mio(total) - besoin >= KV_MINIMUM_CARTE_MIO


# ------------------------------------------------------------------------- telechargements
def depuis_archive(nom_fichier, sous, dest):
    """Fichier range sur le disque d'archives (ia-archive ranger-images) : recopie au lieu de retelecharger."""
    outil = os.path.join(BIN, "ia-archive")
    if os.access(outil, os.X_OK):    # monte le disque d'archives s'il est branche
        subprocess.run([outil, "etat", "--json"], capture_output=True, timeout=120)
    src = os.path.join(os.environ.get("IA_ARCHIVE_MONTAGE", "/mnt/ia-archive"), "comfyui", "models", sous, nom_fichier)
    if not os.path.isfile(src):
        return False
    if shutil.disk_usage(os.path.dirname(dest)).free < os.path.getsize(src) + 5e9:
        raise Erreur(f"Pas assez de place pour reprendre {nom_fichier} du disque d'archives.")
    dire(f"Reprise de {nom_fichier} sur le disque d'archives ({os.path.getsize(src) / 1e9:.1f} Go)...")
    partiel = dest + ".partiel"
    shutil.copyfile(src, partiel)
    if os.path.getsize(partiel) != os.path.getsize(src):
        os.remove(partiel)
        raise Erreur(f"Copie de {nom_fichier} depuis le disque d'archives incomplete.")
    os.replace(partiel, dest)
    return True


def telecharger(nom_fichier):
    depot, chemin, sous, taille = FICHIERS[nom_fichier]
    dest = os.path.join(DOSSIER, "models", sous, nom_fichier)
    if os.path.exists(dest):
        return False
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    if depuis_archive(nom_fichier, sous, dest):
        return True
    libre = shutil.disk_usage(os.path.dirname(dest)).free / 1e9
    if libre < taille + 5:
        raise Erreur(f"Pas assez de place pour {nom_fichier} ({taille:.0f} Go, {libre:.0f} Go libres).")
    partiel = dest + ".partiel"
    deja = os.path.getsize(partiel) if os.path.exists(partiel) else 0
    entetes = {"User-Agent": "ia-station"}
    if jeton_hf():
        entetes["Authorization"] = f"Bearer {jeton_hf()}"
    if deja:
        entetes["Range"] = f"bytes={deja}-"
    dire(f"Telechargement de {nom_fichier} ({taille:.1f} Go){' (reprise)' if deja else ''}...")
    req = urllib.request.Request(f"https://huggingface.co/{depot}/resolve/main/{chemin}", headers=entetes)
    for essai in range(1, 6):
        try:
            with urllib.request.urlopen(req, timeout=60) as r, open(partiel, "ab" if deja and r.status == 206 else "wb") as f:
                total = deja + int(r.headers.get("Content-Length") or 0) if r.status == 206 else int(r.headers.get("Content-Length") or 0)
                recu, palier = (deja if r.status == 206 else 0), 0
                while True:
                    bloc = r.read(8 << 20)
                    if not bloc:
                        break
                    f.write(bloc)
                    recu += len(bloc)
                    if total and recu * 10 // total > palier:
                        palier = recu * 10 // total
                        dire(f"  {nom_fichier} : {palier * 10} %")
            break
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise Erreur(f"Telechargement de {nom_fichier} refuse par Hugging Face ({e.code}) : ce modele est verrouille. "
                             f"Acceptez sa licence sur https://huggingface.co/{depot} avec votre compte, puis enregistrez "
                             "un jeton Hugging Face de ce compte dans la console (onglet Modele & inference).")
            if essai == 5:
                raise Erreur(f"Telechargement de {nom_fichier} impossible : {e}")
            dire(f"  coupure ({e}), nouvel essai dans {essai * 10} s")
            time.sleep(essai * 10)
            deja = os.path.getsize(partiel) if os.path.exists(partiel) else 0
            if deja:
                entetes["Range"] = f"bytes={deja}-"
            req = urllib.request.Request(req.full_url, headers=entetes)
        except (OSError, urllib.error.URLError) as e:
            if essai == 5:
                raise Erreur(f"Telechargement de {nom_fichier} impossible : {e}")
            dire(f"  coupure ({e}), nouvel essai dans {essai * 10} s")
            time.sleep(essai * 10)
            deja = os.path.getsize(partiel) if os.path.exists(partiel) else 0
            if deja:
                entetes["Range"] = f"bytes={deja}-"
            req = urllib.request.Request(req.full_url, headers=entetes)
    os.replace(partiel, dest)
    return True


def installer_modeles(modeles, place):
    for nom in modeles:
        for fichier in fichiers_de(nom, place):
            telecharger(fichier)


def installe(nom, place):
    return all(os.path.exists(os.path.join(DOSSIER, "models", FICHIERS[f][2], f)) for f in fichiers_de(nom, place))


def nettoyer_fichiers(garder):
    """Supprime les fichiers de modeles d'images que plus aucun modele choisi n'utilise."""
    for f, (_, _, sous, _) in FICHIERS.items():
        chemin = os.path.join(DOSSIER, "models", sous, f)
        if f not in garder and os.path.exists(chemin):
            os.remove(chemin)
            dire(f"Supprime : {f}")


# ------------------------------------------------------------------------- image et conteneur
def buildkit_disponible():
    try:
        return subprocess.run(["docker", "buildx", "version"], capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def assurer_buildkit():
    """Le paquet Ubuntu docker.io est livre sans buildx : « docker build » retombe alors sur l'ancien
    constructeur, qui ne connait pas --progress. On installe docker-buildx si possible."""
    if buildkit_disponible():
        return True
    if os.geteuid() == 0 and shutil.which("apt-get"):
        dire("Installation du composant docker-buildx (constructeur BuildKit de Docker)...")
        r = subprocess.run(["apt-get", "install", "-y", "-q", "docker-buildx"], capture_output=True, text=True,
                           timeout=900, env={**os.environ, "DEBIAN_FRONTEND": "noninteractive"})
        if r.returncode:
            dire("ATTENTION : docker-buildx non installe (" + (r.stderr or r.stdout or "").strip()[-300:]
                 + ") ; construction avec l'ancien constructeur de Docker.")
    return buildkit_disponible()


def construire(forcer=False):
    if not forcer and executer("docker", "image", "inspect", IMAGE, check=False).strip() not in ("", "[]"):
        return
    dockerfile = os.path.join(LIB, "comfyui.Dockerfile")
    dire(f"Construction de ComfyUI {COMFYUI_VERSION} (PyTorch pour CUDA 13 ; la premiere fois : environ 10 Go, quelques minutes)...")
    progression = ["--progress", "plain"] if assurer_buildkit() else []
    executer("docker", "build", *(["--pull"] if forcer else []), *progression, "-f", dockerfile,
             "--build-arg", f"COMFYUI_VERSION={COMFYUI_VERSION}", "-t", IMAGE, os.path.dirname(dockerfile),
             timeout=3600, sortie=False)


def preparer_dossiers():
    for sous in ("models/diffusion_models", "models/text_encoders", "models/vae", "models/loras",
                 "models/checkpoints", "output", "input", "user"):
        os.makedirs(os.path.join(DOSSIER, sous), exist_ok=True)
    if not TEST:
        for racine, dossiers, _ in os.walk(DOSSIER):
            for d in [racine] + [os.path.join(racine, x) for x in dossiers]:
                try:
                    os.chown(d, 1000, 1000)
                except OSError:
                    pass


def arguments_conteneur(r):
    ecoute = "0.0.0.0" if r["interface"] else "127.0.0.1"
    args = ["--listen", ecoute, "--port", str(PORT), "--preview-method", "none"]
    if r["place"] == "partage":
        args += ["--lowvram", "--reserve-vram", "1"]
    return args


def lancer_conteneur(r):
    preparer_dossiers()
    args = arguments_conteneur(r)
    signature = f"{IMAGE} {' '.join(args)}"
    if etat_conteneur() == "running":
        actuelle = executer("docker", "inspect", "-f", '{{index .Config.Labels "ia.signature"}}', CONTENEUR, check=False).strip()
        if actuelle == signature:
            return False
    executer("docker", "rm", "-f", CONTENEUR, check=False)
    # Reseau de la machine (ecoute 127.0.0.1, ou le reseau local si l'interface est ouverte : le
    # pare-feu d'IA-Station s'applique alors comme pour Open WebUI). Sorties effacees apres 30 jours.
    executer("docker", "run", "-d", "--name", CONTENEUR, "--restart", "unless-stopped", "--network", "host",
             "--gpus", f"device={CARTE_IMAGES}", "--label", f"ia.signature={signature}",
             "--security-opt", "no-new-privileges", "--tmpfs", "/comfyui/temp:uid=1000,gid=1000",
             "-v", f"{DOSSIER}/models:/comfyui/models", "-v", f"{DOSSIER}/output:/comfyui/output",
             "-v", f"{DOSSIER}/input:/comfyui/input", "-v", f"{DOSSIER}/user:/comfyui/user",
             IMAGE, *args)
    # Versions de ComfyUI precedentes (environ 10 Go chacune) : plus utiles
    for ancienne in executer("docker", "images", "ia-station/comfyui", "--format", "{{.Repository}}:{{.Tag}}", check=False).split():
        if ancienne != IMAGE:
            executer("docker", "rmi", ancienne, check=False)
    return True


def attendre_pret(limite=600):
    fin = time.time() + limite
    while time.time() < fin:
        if pret():
            return True
        if etat_conteneur() not in ("running", "restarting", "created"):
            break
        time.sleep(5)
    journaux = executer("docker", "logs", "--tail", "20", CONTENEUR, check=False)
    raise Erreur("ComfyUI ne demarre pas :\n" + journaux)


def essai_generation(nom, place):
    """Petite image de verification (256x256, 4 etapes) : prouve que modele, carte et workflow vont."""
    if CATALOGUE[nom]["retouche"]:
        return
    w = workflow_de(nom, place)
    valeurs = {"prompt": "a red apple on a wooden table", "width": 256, "height": 256, "steps": 4, "seed": 1}
    for n in CATALOGUE[nom].get("noeuds", NOEUDS_GENERATION):
        if n["type"] in valeurs:
            for i in n["node_ids"]:
                w[i]["inputs"][n["key"]] = valeurs[n["type"]]
    debut = time.time()
    reponse = http(f"{URL}/prompt", {"prompt": w, "client_id": str(uuid.uuid4())}, timeout=30)
    if reponse.get("node_errors"):
        raise Erreur(f"Workflow refuse par ComfyUI : {json.dumps(reponse['node_errors'])[:600]}")
    pid = reponse["prompt_id"]
    while time.time() - debut < 900:
        h = (http(f"{URL}/history/{pid}", timeout=10) or {}).get(pid)
        if h:
            statut = h.get("status") or {}
            if statut.get("status_str") == "error":
                messages = [m for m in statut.get("messages", []) if m and m[0] == "execution_error"]
                raise Erreur(f"Echec de la generation d'essai : {json.dumps(messages)[:600]}")
            if h.get("outputs"):
                dire(f"Essai {CATALOGUE[nom]['nom']} : image generee en {time.time() - debut:.0f} s (chargement compris).")
                return
        time.sleep(3)
    raise Erreur("La generation d'essai n'a pas abouti en 15 minutes.")


# ------------------------------------------------------------------------- moteur de texte
def placer_moteur(r):
    """Libere la seconde carte (« carte ») ou de la memoire sur chaque carte (« partage »).
    Rend True si la configuration du moteur a change."""
    v = lire_conf(VLLM_CONF)
    avant = v.get("VLLM_IMAGES_AVANT")
    if not avant:
        avant = ";".join([v.get("VLLM_GPUS", "all"), v.get("VLLM_TP", "2"), v.get("VLLM_REPARTITION", "tp"), v.get("VLLM_GPU_MEM", "0.92")])
    gpus, tp, rep, mem = (avant.split(";") + ["", "", "", ""])[:4]
    if r["place"] == "carte":
        voulu = {"VLLM_GPUS": "device=0", "VLLM_TP": "1", "VLLM_REPARTITION": "tp", "VLLM_GPU_MEM": mem or "0.92"}
    else:
        total = memoire_carte_mio()
        part = min(float(mem or 0.92), int((total * float(mem or 0.92) - r["memoire"] * 1024) / total * 100) / 100)
        if part < 0.3:
            raise Erreur(f"Trop peu de memoire resterait au modele de texte ({part:.0%} de chaque carte) : reduisez IA_IMAGES_MEMOIRE.")
        voulu = {"VLLM_GPUS": gpus or "all", "VLLM_TP": tp or "2", "VLLM_REPARTITION": rep or "tp", "VLLM_GPU_MEM": f"{part:.2f}"}
    if all(v.get(k) == x for k, x in voulu.items()) and v.get("VLLM_IMAGES_AVANT"):
        return False
    fixer(VLLM_CONF, {**voulu, "VLLM_IMAGES_AVANT": avant})
    return True


def rendre_moteur():
    v = lire_conf(VLLM_CONF)
    avant = v.get("VLLM_IMAGES_AVANT")
    if not avant:
        return False
    gpus, tp, rep, mem = (avant.split(";") + ["", "", "", ""])[:4]
    fixer(VLLM_CONF, {"VLLM_GPUS": gpus or "all", "VLLM_TP": tp or "2", "VLLM_REPARTITION": rep or "tp",
                      "VLLM_GPU_MEM": mem or "0.92", "VLLM_IMAGES_AVANT": ""})
    return True


def redemarrer_moteur():
    """Redemarre le modele de texte, attend qu'il reponde (comme ia-commun.sh)."""
    if TEST:
        return os.environ.get("IA_TEST_MOTEUR_OK", "oui") == "oui"
    executer("systemctl", "restart", "vllm", check=False)
    depart = int(executer("systemctl", "show", "-p", "NRestarts", "--value", "vllm", check=False).strip() or 0)
    fin = time.time() + int(os.environ.get("IA_DELAI_CHARGEMENT", "1800"))
    while time.time() < fin:
        try:
            urllib.request.urlopen(f"{VLLM_URL}/health", timeout=5)
            r = http(f"{VLLM_URL}/v1/chat/completions", {
                "model": "local", "max_tokens": 10, "chat_template_kwargs": {"enable_thinking": False},
                "messages": [{"role": "user", "content": "Reponds juste : OK"}]}, timeout=120)
            return bool(((r.get("choices") or [{}])[0].get("message") or {}).get("content"))
        except (OSError, ValueError):
            pass
        if int(executer("systemctl", "show", "-p", "NRestarts", "--value", "vllm", check=False).strip() or 0) - depart >= 2:
            return False
        time.sleep(15)
    return False


# ------------------------------------------------------------------------- Open WebUI
SCRIPT_WEBUI = r'''
import asyncio, json, os, sys
for f in (os.environ.get("WEBUI_SECRET_KEY_FILE") or ".webui_secret_key", "/app/backend/.webui_secret_key"):
    if not os.environ.get("WEBUI_SECRET_KEY") and os.path.isfile(f):
        os.environ["WEBUI_SECRET_KEY"] = open(f).read().strip()
from open_webui.models.config import Config
ia = json.loads(sys.argv[1]); prefixe = sys.argv[2]; legacy = json.loads(sys.argv[3])
async def main():
    connexions = await Config.get("images.connections")
    if connexions is None:
        try:   # premiere fois : les anciens reglages d'images deviennent des connexions (comme Open WebUI)
            from open_webui.utils.images.connections import migrate_legacy_image_config
            connexions = await migrate_legacy_image_config()
        except ImportError:
            connexions = []
    connexions = [c for c in (connexions or []) if not str(c.get("id", "")).startswith(prefixe)]
    # « ia » est global : le reaffecter ici en ferait une variable locale (UnboundLocalError a chaque appel)
    nouvelles = ia
    try:
        from open_webui.utils.images.connections import normalize_image_connection
        nouvelles = [normalize_image_connection(c) for c in ia]
    except ImportError:
        pass
    toutes = connexions + nouvelles
    maj = {"images.connections": toutes}
    # Par capacite (ComfyUI : workflow ; studio vLLM-Omni : connexion « openai » avec son modele)
    gen = [c for c in nouvelles if (c["config"].get("capabilities") or {}).get("image_generation")]
    ret = [c for c in nouvelles if (c["config"].get("capabilities") or {}).get("image_edit")]
    ref = lambda c: c["id"] + ":" + ((c["config"].get("model_ids") or [""])[0])
    defaut_gen = await Config.get("image_generation.default_model") or ""
    defaut_ret = await Config.get("images.edit.default_model") or ""
    ids = {c["id"] for c in toutes}
    if gen and (not defaut_gen or defaut_gen.split(":")[0] not in ids or defaut_gen.startswith(prefixe)):
        defaut_gen = ref(gen[0])
    if ret and (not defaut_ret or defaut_ret.split(":")[0] not in ids or defaut_ret.startswith(prefixe)):
        defaut_ret = ref(ret[0])
    if defaut_gen.split(":")[0] not in ids:
        defaut_gen = ""
    if defaut_ret.split(":")[0] not in ids:
        defaut_ret = ""
    maj.update({"image_generation.default_model": defaut_gen, "images.edit.default_model": defaut_ret,
                "image_generation.enable": bool(defaut_gen), "images.edit.enable": bool(defaut_ret)})
    # Versions d'Open WebUI d'avant les « connexions » : reglages a moteur unique
    maj.update(legacy)
    await Config.upsert(maj)
    # Marque : la ligne se retrouve meme si Open WebUI ecrit d'autres messages
    print("IA-RESULTAT " + json.dumps({"generation": defaut_gen, "retouche": defaut_ret, "connexions": len(toutes)}))
asyncio.run(main())
'''


def connexions_webui(r):
    if not r["actif"]:
        return []
    connexions = []
    for nom in r["modeles"]:
        if not utilisable(nom, r["place"]) or not installe(nom, r["place"]):
            continue
        m = CATALOGUE[nom]
        flux = json.dumps(workflow_de(nom, r["place"]))
        config = {"enable": True, "model_ids": [], "access_grants": ACCES_PUBLIC, "auth_type": "none",
                  "size": m["taille"], "steps": None}
        if m["retouche"]:
            config.update({"capabilities": {"image_generation": False, "image_edit": True},
                           "edit_workflow": flux, "edit_nodes": NOEUDS_RETOUCHE})
        else:
            config.update({"capabilities": {"image_generation": True, "image_edit": False},
                           "workflow": flux, "nodes": m.get("noeuds", NOEUDS_GENERATION)})
        connexions.append({"id": PREFIXE_CONNEXION + nom, "name": m["nom"], "type": "comfyui", "url": URL, "key": "", "config": config})
    return connexions


def anciens_reglages(connexions):
    """Reglages a moteur unique (Open WebUI d'avant les connexions d'images)."""
    gen = next((c for c in connexions if c["config"].get("workflow")), None)
    if not gen:
        return {}
    return {"image_generation.engine": "comfyui", "image_generation.comfyui.base_url": URL,
            "image_generation.comfyui.workflow": gen["config"]["workflow"],
            "image_generation.comfyui.nodes": gen["config"]["nodes"], "image_generation.size": gen["config"]["size"]}


def regler_webui(r):
    if lire_conf(STATION).get("IA_WEBUI", "oui") != "oui":
        return
    if executer("docker", "inspect", "-f", "{{.State.Status}}", "open-webui", check=False).strip() != "running":
        dire("Open WebUI n'est pas demarre : le reglage des images sera fait a son prochain demarrage (ia-images appliquer).")
        return
    connexions = connexions_webui(r)
    try:
        p = subprocess.run(["docker", "exec", "-i", "-w", "/app/backend", "open-webui", "python3", "-c", SCRIPT_WEBUI,
                            json.dumps(connexions), PREFIXE_CONNEXION, json.dumps(anciens_reglages(connexions))],
                           capture_output=True, text=True, timeout=120)
        sortie, erreurs = p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        sortie, erreurs = "", "Open WebUI n'a pas repondu en 2 minutes"
    lignes = [l[len("IA-RESULTAT "):] for l in sortie.splitlines() if l.startswith("IA-RESULTAT ")]
    try:
        resultat = json.loads(lignes[-1])
    except (ValueError, IndexError):
        dire("ATTENTION : Open WebUI n'a pas pu etre regle automatiquement.")
        # Cause (fin du message d'erreur de Python) : pour comprendre sans rejouer
        for l in [l for l in (erreurs or sortie).strip().splitlines() if l.strip()][-3:]:
            dire(f"  Open WebUI : {l.strip()[:200]}")
        dire(f"  A la main : Administration > Reglages > Images, connexion ComfyUI, URL {URL}."
             " Ou plus tard : sudo ia-images appliquer.")
        return
    executer("docker", "restart", "open-webui", check=False)
    if connexions:
        dire(f"Open WebUI regle : {len(connexions)} modele(s) d'images (bouton « Image » sous la zone de saisie).")
    else:
        dire("Open WebUI : generation d'images par ComfyUI retiree." + ("" if not resultat.get("connexions") else " (Vos autres connexions d'images sont gardees.)"))


# ------------------------------------------------------------------------- commandes
def racine():
    if os.geteuid() != 0 and not TEST:
        raise Erreur("A lancer en root (sudo).")


def verifier_place(r):
    if nb_cartes() < 2:
        raise Erreur("Il faut deux cartes graphiques : la seconde sert aux images.")
    if r["deux_modeles"]:
        raise Erreur("Le mode « deux modeles » occupe deja la seconde carte : desactivez-le d'abord (ia-deux-modeles desactiver).")
    if r["place"] == "carte" and not principal_tient_sur_une_carte():
        raise Erreur("Le modele de texte actuel ne tient pas sur une seule carte : choisissez un profil 4 bits (Rapide, "
                     "Equilibre 4 bits) ou la place « partage » (le modele garde les deux cartes, images plus lentes).")
    refuses = [CATALOGUE[n]["nom"] for n in r["modeles"] if not utilisable(n, r["place"])]
    if refuses:
        raise Erreur(f"En place « partage », seuls les modeles legers sont possibles : retirez {', '.join(refuses)} "
                     "ou choisissez la place « carte ».")
    if r["place"] == "partage":
        maximum = memoire_images_max_mio()
        if maximum is not None and r["memoire"] * 1024 > maximum:
            modele = lire_conf(VLLM_CONF).get("VLLM_MODELE", "?")
            if maximum >= 4096:
                conseil = f"relancez avec « --memoire {maximum // 1024} » (images plus lentes)"
            else:
                conseil = ("la place « partage » n'est pas possible avec ce modele : prenez un modele de texte plus "
                           "petit (4 bits, sur une carte) et la place « carte »")
                documents = part_documents_mio(memoire_carte_mio())
                if documents and maximum + documents >= 4096:
                    conseil = (f"remettez les embeddings sur le processeur (sudo ia-services rag-gpu non) : "
                               f"{(maximum + documents) // 1024} Go deviendraient possibles pour les images ; sinon " + conseil)
            raise Erreur(f"Le modele de texte ({modele}) ne garderait pas assez de place : {r['memoire']} Go demandes "
                         f"pour les images, {max(0, maximum) // 1024} Go au plus sur chaque carte ; {conseil}.")


def demarrer(r):
    """Installe les modeles, construit ComfyUI, place le moteur de texte, demarre et verifie."""
    installer_modeles(r["modeles"], r["place"])
    construire()
    if placer_moteur(r):
        dire("Le modele de texte redemarre avec sa nouvelle place (quelques minutes)...")
        executer("docker", "rm", "-f", CONTENEUR, check=False)   # la carte doit etre libre pendant ce temps
        if not redemarrer_moteur():
            raise Erreur("Le modele de texte ne redemarre pas avec cette place.")
    lancer_conteneur(r)
    attendre_pret()
    for nom in r["modeles"]:
        essai_generation(nom, r["place"])
    regler_webui(r)


def activer(args):
    racine()
    options = dict(zip(args[::2], args[1::2]))
    r = reglages()
    deja = r["actif"]
    if "--place" in options:
        if options["--place"] not in ("carte", "partage"):
            raise Erreur("Place : carte ou partage.")
        r["place"] = options["--place"]
    if "--modeles" in options:
        r["modeles"] = [m for m in options["--modeles"].replace(",", " ").split()]
        inconnus = [m for m in r["modeles"] if m not in CATALOGUE]
        if inconnus or not r["modeles"]:
            raise Erreur(f"Modele inconnu : {', '.join(inconnus) or '(aucun)'} (ia-images catalogue).")
    if "--interface" in options:
        r["interface"] = options["--interface"] == "oui"
    if "--memoire" in options:
        if not options["--memoire"].isdigit() or not 2 <= int(options["--memoire"]) <= 30:
            raise Erreur("Memoire des images : un nombre de Go entre 2 et 30.")
        r["memoire"] = int(options["--memoire"])
    verifier_place(r)
    v = verrou()
    dire(f"Images : ComfyUI {COMFYUI_VERSION}, place « {r['place']} », modeles : {', '.join(CATALOGUE[m]['nom'] for m in r['modeles'])}.")
    sauvegarde = open(VLLM_CONF).read() if os.path.exists(VLLM_CONF) else None
    station_avant = open(STATION).read() if os.path.exists(STATION) else ""
    fixer(STATION, {"IA_IMAGES": "oui", "IA_IMAGES_PLACE": r["place"], "IA_IMAGES_MODELES": " ".join(r["modeles"]),
                    "IA_IMAGES_INTERFACE": "oui" if r["interface"] else "non", "IA_IMAGES_MEMOIRE": str(r["memoire"])})
    r["actif"] = True
    try:
        demarrer(r)
    except (Erreur, OSError, subprocess.TimeoutExpired) as e:
        dire(f"ECHEC : {e}")
        executer("docker", "rm", "-f", CONTENEUR, check=False)
        moteur_modifie = sauvegarde is not None and open(VLLM_CONF).read() != sauvegarde
        if moteur_modifie:
            with open(VLLM_CONF, "w") as f:
                f.write(sauvegarde)
        if deja:
            dire("Retour aux reglages d'images d'avant...")
            with open(STATION, "w") as f:
                f.write(station_avant)
        else:
            dire("Retour a la configuration sans images...")
            fixer(STATION, {"IA_IMAGES": "non"})
        if moteur_modifie:
            dire("Modele de texte : " + ("il repond." if redemarrer_moteur() else "il ne repond pas (journalctl -u vllm)."))
        r = reglages()
        try:
            if r["actif"]:
                lancer_conteneur(r)
                attendre_pret()
            regler_webui(r)
        except (Erreur, OSError) as e2:
            dire(f"ComfyUI d'avant : {e2}")
        v.close()
        return 1
    if r["interface"]:
        executer(f"{BIN}/ia-parefeu", "appliquer", check=False)
    dire("OK : images pretes. Dans Open WebUI, bouton « Image » sous la zone de saisie"
         + (f" ; interface ComfyUI : http://{os.uname().nodename}.local:{PORT}" if r["interface"] else "") + ".")
    v.close()
    return 0


def desactiver():
    racine()
    r = reglages()
    v = verrou()
    executer("docker", "rm", "-f", CONTENEUR, check=False)
    fixer(STATION, {"IA_IMAGES": "non"})
    r["actif"] = False
    regler_webui(r)
    if rendre_moteur():
        dire("Le modele de texte reprend les deux cartes (quelques minutes)...")
        dire("OK : modele de texte pret." if redemarrer_moteur() else "Le modele de texte ne repond pas : journalctl -u vllm")
    if r["interface"]:
        executer(f"{BIN}/ia-parefeu", "appliquer", check=False)
    dire("Images desactivees (modeles gardes sur le disque : ia-images modele retirer NOM pour liberer la place).")
    v.close()
    return 0


def appliquer():
    racine()
    r = reglages()
    # Pas pendant un entrainement LoRA ou un reglage du moteur : ComfyUI reprendrait la carte
    v = verrou()
    try:
        return _appliquer(r)
    finally:
        v.close()


def _appliquer(r):
    if not r["actif"]:
        executer("docker", "rm", "-f", CONTENEUR, check=False)
        regler_webui(r)
        return 0
    installer_modeles([m for m in r["modeles"] if utilisable(m, r["place"])], r["place"])
    construire()
    lancer_conteneur(r)
    attendre_pret()
    regler_webui(r)
    dire("Images a jour.")
    return 0


def modele(args):
    racine()
    if len(args) != 2 or args[0] not in ("ajouter", "retirer") or args[1] not in CATALOGUE:
        raise Erreur(f"Usage : ia-images modele ajouter|retirer NOM ({', '.join(CATALOGUE)})")
    action, nom = args
    r = reglages()
    if action == "ajouter":
        if not utilisable(nom, r["place"]):
            raise Erreur(f"{CATALOGUE[nom]['nom']} demande la place « carte » (la seconde carte entiere).")
        if nom not in r["modeles"]:
            r["modeles"].append(nom)
        installer_modeles([nom], r["place"])
        fixer(STATION, {"IA_IMAGES_MODELES": " ".join(r["modeles"])})
        if r["actif"] and pret():
            essai_generation(nom, r["place"])
    else:
        r["modeles"] = [m for m in r["modeles"] if m != nom]
        fixer(STATION, {"IA_IMAGES_MODELES": " ".join(r["modeles"])})
        garder = {f for m in r["modeles"] for place in ("carte", "partage") if utilisable(m, place) for f in fichiers_de(m, place)}
        nettoyer_fichiers(garder)
    if r["actif"]:
        regler_webui(r)
    dire(f"{CATALOGUE[nom]['nom']} : {'ajoute' if action == 'ajouter' else 'retire'}.")
    return 0


def interface(args):
    racine()
    if not args or args[0] not in ("oui", "non"):
        raise Erreur("Usage : ia-images interface oui|non")
    v = verrou()
    try:
        fixer(STATION, {"IA_IMAGES_INTERFACE": args[0]})
        r = reglages()
        if r["actif"]:
            lancer_conteneur(r)
            attendre_pret()
    finally:
        v.close()
    pf = subprocess.run([f"{BIN}/ia-parefeu", "appliquer"], capture_output=True, text=True)
    if pf.returncode:
        dire("ATTENTION : pare-feu non mis a jour (" + ((pf.stderr or pf.stdout).strip().splitlines() or ["?"])[0]
             + ") : console, Securite, « Appliquer le pare-feu ».")
    dire("Interface ComfyUI " + (f"ouverte au reseau local : http://{os.uname().nodename}.local:{PORT} (sans mot de passe : "
                                  "reservee aux reseaux autorises du pare-feu)" if args[0] == "oui" else "fermee (Open WebUI seulement)."))
    return 0


def maj():
    racine()
    r = reglages()
    construire(forcer=True)
    if r["actif"]:
        v = verrou()   # relance de ComfyUI : pas pendant un entrainement LoRA ou un reglage du moteur
        try:
            executer("docker", "rm", "-f", CONTENEUR, check=False)
            lancer_conteneur(r)
            attendre_pret()
            essai_generation(r["modeles"][0], r["place"])
        finally:
            v.close()
    dire(f"ComfyUI {COMFYUI_VERSION} reconstruit.")
    return 0


def etat(args):
    r = reglages()
    conteneur = etat_conteneur()
    ok = pret() if conteneur == "running" else False
    modeles = [{"nom": n, "titre": m["nom"], "description": m["description"], "retouche": m["retouche"],
                "choisi": n in r["modeles"], "utilisable": utilisable(n, r["place"]),
                "installe": installe(n, r["place"]) if utilisable(n, r["place"]) else False,
                "taille_go": round(sum(FICHIERS[f][3] for f in fichiers_de(n, r["place"] if utilisable(n, r["place"]) else "carte")), 1)}
               for n, m in CATALOGUE.items()]
    e = {"actif": r["actif"], "place": r["place"], "interface": r["interface"], "memoire": r["memoire"],
         "conteneur": conteneur, "pret": ok, "version": COMFYUI_VERSION, "url": URL, "port": PORT,
         "deux_modeles": r["deux_modeles"], "modeles": modeles}
    if "--json" in args:
        print(json.dumps(e, ensure_ascii=False))
        return 0
    if not r["actif"]:
        print("Images : desactivees (ia-images activer).")
    else:
        print(f"Images : ComfyUI {COMFYUI_VERSION}, place « {r['place']} », {'pret' if ok else conteneur}"
              + (f", interface sur le port {PORT}" if r["interface"] else ""))
    for m in modeles:
        print(f"  {'[x]' if m['choisi'] else '[ ]'} {m['nom']:16} {m['titre']} ({m['taille_go']} Go"
              f"{', installe' if m['installe'] else ''}{'' if m['utilisable'] else ', place « carte » seulement'})")
    return 0


def catalogue(args):
    if "--json" in args:
        print(json.dumps({n: {k: v for k, v in m.items() if not callable(v)} for n, m in CATALOGUE.items()}, ensure_ascii=False))
    else:
        for n, m in CATALOGUE.items():
            print(f"{n:16} {m['nom']} : {m['description']}")
    return 0


def main(argv):
    if not argv or argv[0] in ("-h", "--help", "aide"):
        print(__doc__.strip())
        return 0 if argv else 1
    cmd, args = argv[0], argv[1:]
    actions = {"etat": lambda: etat(args), "catalogue": lambda: catalogue(args), "activer": lambda: activer(args),
               "desactiver": desactiver, "modele": lambda: modele(args), "interface": lambda: interface(args),
               "appliquer": appliquer, "maj": maj}
    if cmd not in actions:
        print(__doc__.strip(), file=sys.stderr)
        return 1
    return actions[cmd]()


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Erreur as e:
        print(e, file=sys.stderr)
        sys.exit(1)
