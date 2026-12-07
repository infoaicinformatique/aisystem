#!/usr/bin/env python3
"""Combinaisons de modeles sur les cartes graphiques : texte seul, texte + images...

  ia-combinaisons                 combinaisons possibles avec les modeles installes
  ia-combinaisons --json          la meme chose pour la console web (avec l'occupation estimee de chaque carte)
  ia-combinaisons appliquer ID    bascule la station sur cette combinaison (modele de texte indisponible
                                  quelques minutes ; chaque etape revient en arriere si elle echoue)

Trois sortes de combinaisons, pour chaque modele de texte installe :
  texte     le modele sur les deux cartes (prereglage Equilibre), sans images ;
  images    le modele seul sur la carte 0 (prereglage Debit), la carte 1 pour ComfyUI (seulement si
            le modele tient sur une carte) ;
  partage   le modele sur les deux cartes, quelques Go laisses aux images sur la carte 1 (Z-Image Turbo
            leger seulement ; seulement s'il reste au moins 6 Go).
Embeddings et reranker sont toujours sur les cartes de preference (IA_RAG_GPU=oui : embeddings carte 0,
reranker carte 1, IA_RAG_GPU_GO Go chacun) : « appliquer » les y remet s'ils etaient sur le processeur
(retour au processeur automatique si le moteur ne fonctionne pas avec moins de memoire).
Les estimations viennent d'ia-prereglages (mesures reelles des demarrages precedents quand il y en a),
recalculees pour chaque situation (memoire laissee aux documents et aux images).
"""
import json
import os
import re
import subprocess
import sys
import tempfile

ETC = os.environ.get("IA_ETC", "/etc/ia")
VLLM_CONF = os.environ.get("IA_VLLM_CONF", f"{ETC}/vllm.conf")
STATION = os.environ.get("IA_STATION_CONF", f"{ETC}/station.conf")
BIN = os.environ.get("IA_BIN", "/usr/local/bin")
RESERVE_ACTIVATIONS = 2560   # Mio par carte, comme ia-prereglages (activations, graphes CUDA)
MIN_PARTAGE = 6              # Go : en dessous, les images en partage ne valent pas la peine
MAX_PARTAGE = 10
KV_MINIMUM = 4096            # Mio de cache garde au modele de texte en partage (comme ia-images)


class Erreur(Exception):
    pass


def lire_conf(chemin):
    d = {}
    try:
        with open(chemin, encoding="utf-8") as f:
            for ligne in f:
                m = re.match(r'^([A-Z0-9_]+)="?(.*?)"?\s*$', ligne)
                if m:
                    d[m[1]] = m[2]
    except OSError:
        pass
    return d


def outil_json(*cmd, env=None, timeout=180):
    try:
        r = subprocess.run([f"{BIN}/{cmd[0]}", *cmd[1:]], capture_output=True, text=True, timeout=timeout,
                           env={**os.environ, **(env or {})})
        return json.loads(r.stdout or "null")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def conf_temporaire(chemin, changes):
    d = lire_conf(chemin)
    d.update(changes)
    f = tempfile.NamedTemporaryFile("w", suffix=".conf", delete=False, encoding="utf-8")
    f.write("".join(f'{k}="{v}"\n' for k, v in d.items()))
    f.close()
    return f.name


def prereglages_avec(station=None, vllm=None, une_carte=False):
    """Inventaire d'ia-prereglages avec des reglages modifies (copies temporaires), ou tels quels ;
    une_carte : estimations pour le modele seul sur la premiere carte (images sur la seconde)."""
    env, fichiers = {"IA_UNE_CARTE": "1" if une_carte else "0"}, []
    try:
        for chemin, changes, cle in ((STATION, station, "IA_STATION_CONF"), (VLLM_CONF, vllm, "IA_VLLM_CONF")):
            if not changes:
                continue
            fichiers.append(conf_temporaire(chemin, changes))
            env[cle] = fichiers[-1]
        return outil_json("ia-prereglages", "--json", env=env) or {}
    finally:
        for f in fichiers:
            os.unlink(f)


def preset(m, nom):
    return next((p for p in m.get("prereglages") or [] if p["nom"] == nom and p.get("moteur", "vllm") == "vllm"), None)


def nom_court(depot):
    return depot.split("/")[-1]


def est_llm(m):
    return not re.search(r"(?i)embed|rerank", m["depot"]) and m.get("prereglages")


def situation():
    v, s = lire_conf(VLLM_CONF), lire_conf(STATION)
    avant = v.get("VLLM_IMAGES_AVANT", "")
    mem = float((avant.split(";") + ["", "", "", ""])[3] or v.get("VLLM_GPU_MEM") or 0.92) if avant else float(v.get("VLLM_GPU_MEM") or 0.92)
    return {"modele": v.get("VLLM_MODELE", ""), "util": mem, "images": s.get("IA_IMAGES") == "oui",
            "place": s.get("IA_IMAGES_PLACE", "carte"), "rag": s.get("IA_RAG", "oui") != "non",
            "rag_gpu": s.get("IA_RAG", "oui") != "non" and s.get("IA_RAG_GPU") == "oui",
            "rag_go": int(s["IA_RAG_GPU_GO"]) if s.get("IA_RAG_GPU_GO", "").isdigit() else 3}


def combinaisons():
    st = situation()
    base = prereglages_avec()
    cartes = [int(go * 1024) for go in base.get("cartes") or []]
    if len(cartes) < 2:
        return {"cartes_mio": cartes, "combinaisons": [], "remarque": "Il faut deux cartes graphiques."}
    total = min(cartes)
    images = outil_json("ia-images", "etat", "--json", timeout=60) or {}
    modeles_images = [x for x in images.get("modeles") or [] if x.get("installe")]
    # Embeddings et reranker toujours sur les cartes de preference (IA_RAG_GPU=oui) : chaque combinaison
    # est estimee ainsi, et « appliquer » les y remet s'ils etaient sur le processeur.
    if st["rag"] and not st["rag_gpu"]:
        base = prereglages_avec(station={"IA_RAG_GPU": "oui"})
    par_depot = lambda inv: {m["depot"]: m for m in inv.get("modeles") or []}
    base_m = par_depot(base)
    # Modele seul sur la carte 0 (combinaison images) : prereglages calcules pour une carte. Le mode « une
    # copie par carte » ne convient pas : pour un modele MoE, vLLM y repartit les experts sur les deux cartes.
    rag_mio = st["rag_go"] * 1024 if st["rag"] else 0
    station_rag = {"IA_RAG_GPU": "oui"} if st["rag"] else None
    une_m = par_depot(prereglages_avec(station=station_rag, une_carte=True))
    sortie = []

    def barre_texte(besoin, kv):
        """Segments d'une carte portant (une part de) un modele : poids, activations, cache KV."""
        return [{"type": "poids", "nom": "Poids du modèle", "mio": max(0, besoin - RESERVE_ACTIVATIONS)},
                {"type": "activ", "nom": "Activations, graphes CUDA", "mio": RESERVE_ACTIVATIONS},
                {"type": "kv", "nom": "Cache KV (contexte)", "mio": max(0, kv)}]

    for depot, m in sorted(base_m.items()):
        if not est_llm(m):
            continue
        court = nom_court(depot)
        besoin = m.get("besoin_carte_mio") or {}
        # 1) Texte seul, deux cartes
        p = preset(m, "equilibre")
        if p and besoin.get("tp"):
            # La part du moteur est la part reglee moins la reserve des documents (ia-vllm-lancer)
            seg = barre_texte(besoin["tp"], int(total * st["util"]) - rag_mio - besoin["tp"])
            cartes_seg = []
            for i in range(2):
                c = [dict(x) for x in seg]
                if rag_mio:
                    c.append({"type": "docs", "nom": "Embeddings" if i == 0 else "Reranker", "mio": rag_mio})
                cartes_seg.append(c)
            r, e = p["reglages"], p["estimation"]
            sortie.append({
                "id": f"{court.lower()}-texte", "sorte": "texte", "modele": depot, "prereglage": "equilibre",
                "titre": f"{court} sur les deux cartes",
                "description": "Texte seul, prérèglage Équilibré" + (f" (décodage {r['VLLM_SPECULATIF']})" if r["VLLM_SPECULATIF"] != "non" else "")
                               + ". Pas de génération d'images. Documents " + ("sur les cartes." if rag_mio else "désactivés."),
                "cartes": cartes_seg, "contexte": int(r["VLLM_MAX_LEN"]), "tokens": e["tokens_cache"],
                "origine": e.get("origine", "calcul"), "images": [],
                "actuelle": st["modele"] == depot and not st["images"],
            })
        # 2) Texte sur la carte 0, images sur la carte 1
        mu = une_m.get(depot) or {}
        # « Equilibre » d'abord : contexte de 32k, il faut de la place pour les photos envoyees (une photo de
        # telephone lue par le modele : jusqu'a 20 000 tokens) ; « Debit » (16k) a defaut
        p = preset(mu, "equilibre") or preset(mu, "debit")
        besoin_une = (mu.get("besoin_carte_mio") or {}).get("une")
        carte_imgs = [x for x in modeles_images]
        if p and carte_imgs and besoin_une:
            r, e = p["reglages"], p["estimation"]
            tokens = e["tokens_cache"]
            c0 = barre_texte(besoin_une, int(total * st["util"]) - rag_mio - besoin_une)
            vram_img = min(int(total * 0.9) - rag_mio, int(max(x.get("taille_go", 12) for x in carte_imgs) * 1024 * 0.9))
            c1 = [{"type": "images", "nom": "ComfyUI (images, au plus fort)", "mio": vram_img}]
            if rag_mio:
                c0.append({"type": "docs", "nom": "Embeddings", "mio": rag_mio})
                c1.insert(0, {"type": "docs", "nom": "Reranker", "mio": rag_mio})
            sortie.append({
                "id": f"{court.lower()}-images", "sorte": "images", "modele": depot, "prereglage": p["nom"],
                "titre": f"{court} sur la carte 0, images sur la carte 1",
                "description": f"Texte seul sur la carte 0 (prérèglage {p['titre']}), carte 1 entière pour les images : "
                               + ", ".join(x["titre"] for x in carte_imgs) + ". Documents "
                               + ("sur les cartes (embeddings carte 0, reranker carte 1)." if rag_mio else "désactivés."),
                "cartes": [c0, c1], "contexte": int(r["VLLM_MAX_LEN"]), "tokens": tokens,
                "origine": e.get("origine", "calcul"), "images": [x["nom"] for x in carte_imgs],
                "actuelle": st["modele"] == depot and st["images"] and st["place"] == "carte",
            })
        # 3) Texte sur les deux cartes, un peu de place pour les images (partage)
        if besoin.get("tp") and any(x["nom"] == "z-image-turbo" for x in images.get("modeles") or []):
            maximum = int(total * (st["util"] - 0.01)) - rag_mio - besoin["tp"] - KV_MINIMUM
            go = min(MAX_PARTAGE, maximum // 1024)
            if go >= MIN_PARTAGE:
                part = min(st["util"], int((total * st["util"] - go * 1024) / total * 100) / 100)
                inv = par_depot(prereglages_avec(station=station_rag, vllm={"VLLM_GPU_MEM": f"{part:.2f}"}))
                p = preset(inv.get(depot) or {}, "equilibre")
                if p:
                    r, e = p["reglages"], p["estimation"]
                    kv = int(total * part) - rag_mio - besoin["tp"]
                    cartes_seg = []
                    for i in range(2):
                        c = barre_texte(besoin["tp"], kv)
                        if rag_mio:
                            c.append({"type": "docs", "nom": "Embeddings" if i == 0 else "Reranker", "mio": rag_mio})
                        if i == 1:
                            c.append({"type": "images", "nom": "ComfyUI (images)", "mio": go * 1024})
                        cartes_seg.append(c)
                    sortie.append({
                        "id": f"{court.lower()}-partage", "sorte": "partage", "modele": depot, "prereglage": "equilibre",
                        "titre": f"{court} sur les deux cartes, {go} Go pour les images",
                        "description": f"Texte sur les deux cartes (prérèglage Équilibré), {go} Go laissés à ComfyUI sur la carte 1 : "
                                       "Z-Image Turbo en version légère seulement, images plus lentes. La carte 0 garde la même place libre.",
                        "cartes": cartes_seg, "contexte": int(r["VLLM_MAX_LEN"]), "tokens": e["tokens_cache"],
                        "origine": e.get("origine", "calcul"), "images": ["z-image-turbo"], "memoire_images": go,
                        "actuelle": st["modele"] == depot and st["images"] and st["place"] == "partage",
                    })
    return {"cartes_mio": cartes, "combinaisons": sortie}


def executer(*cmd, env=None):
    print(f"\n$ {' '.join(cmd)}", flush=True)
    code = subprocess.run([f"{BIN}/{cmd[0]}", *cmd[1:]], env={**os.environ, **(env or {})}).returncode
    if code:
        raise Erreur(f"{cmd[0]} a echoue (code {code}) ; les etapes suivantes ne sont pas faites.")


def appliquer(ident):
    liste = combinaisons()["combinaisons"]
    c = next((x for x in liste if x["id"] == ident), None)
    if not c:
        raise Erreur(f"Combinaison inconnue : {ident} (voir : ia-combinaisons)")
    st = situation()
    print(f"Combinaison : {c['titre']}", flush=True)
    if st["rag"] and not st["rag_gpu"]:
        # Preference : documents sur les cartes. ia-services verifie le moteur et revient au processeur
        # tout seul en cas d'echec ; la combinaison se poursuit alors quand meme.
        print("\n$ ia-services rag-gpu oui", flush=True)
        if subprocess.run([f"{BIN}/ia-services", "rag-gpu", "oui"]).returncode:
            print("ATTENTION : embeddings et reranker restent sur le processeur (voir ci-dessus).", flush=True)
    if st["images"] and (c["sorte"] == "texte" or st["place"] != ("carte" if c["sorte"] == "images" else "partage")):
        executer("ia-images", "desactiver")
    if c["sorte"] in ("images", "partage"):
        avant = open(VLLM_CONF).read()
        try:
            if c["sorte"] == "images":
                # Prereglage calcule pour le modele seul sur une carte (voir combinaisons)
                executer("ia-prereglages", "appliquer", c["modele"], c["prereglage"], env={"IA_UNE_CARTE": "1"})
                executer("ia-images", "activer", "--place", "carte", "--modeles", ",".join(c["images"]))
            else:
                executer("ia-prereglages", "appliquer", c["modele"], c["prereglage"], env={"IA_UNE_CARTE": "0"})
                executer("ia-images", "activer", "--place", "partage", "--memoire", str(c["memoire_images"]),
                         "--modeles", "z-image-turbo")
        except Erreur:
            # Les images n'ont pas pu etre activees : le modele de texte reprend ses reglages d'avant
            # (sinon il resterait avec un prereglage prevu pour une seule carte)
            if open(VLLM_CONF).read() != avant:
                print("\nRetour du modele de texte a ses reglages d'avant...", flush=True)
                proposee = VLLM_CONF + ".combinaison"
                with open(proposee, "w") as f:
                    f.write(avant)
                subprocess.run([f"{BIN}/ia-appliquer-vllm", proposee])
            raise
    else:
        executer("ia-prereglages", "appliquer", c["modele"], c["prereglage"], env={"IA_UNE_CARTE": "0"})
    print(f"\nOK : combinaison « {c['titre']} » en place.", flush=True)


def afficher():
    d = combinaisons()
    if not d["combinaisons"]:
        print(d.get("remarque") or "Aucune combinaison possible avec les modeles installes.")
    for c in d["combinaisons"]:
        etat = " (en place)" if c["actuelle"] else ""
        print(f"{c['id']:32} {c['titre']}{etat}")
        print(f"{'':32} contexte {c['contexte']:,} tokens, cache {c['tokens']:,} tokens ({c['origine']})".replace(",", " "))
    print("\nPour basculer : sudo ia-combinaisons appliquer ID")


def main():
    args = sys.argv[1:]
    try:
        if args == ["--json"]:
            print(json.dumps(combinaisons(), ensure_ascii=False))
        elif len(args) == 2 and args[0] == "appliquer" and re.fullmatch(r"[a-z0-9._-]+", args[1]):
            if os.geteuid() != 0:
                raise Erreur("A lancer avec sudo.")
            appliquer(args[1])
        elif not args:
            afficher()
        else:
            print(__doc__.strip())
            sys.exit(1)
    except Erreur as e:
        print(f"ECHEC : {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
