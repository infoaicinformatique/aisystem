#!/usr/bin/env bash
# Services annexes d'IA-Station, sur le processeur (aucune memoire graphique prise au modele) :
# (option IA_RAG_GPU=oui : embeddings et reranker sur les cartes graphiques, voir rag-gpu)
#   documents : embeddings Qwen3-Embedding-0.6B et reranker bge-reranker-v2-m3 (recherche dans les
#               fichiers et bases de connaissances d'Open WebUI, /v1/embeddings et /v1/rerank de l'API) ;
#   voix      : dictee (Whisper large-v3-turbo) et lecture a voix haute (Kokoro, voix francaise),
#               /v1/audio/transcriptions et /v1/audio/speech de l'API ;
#   lecture   : Docling lit les PDF, Word, PowerPoint, images (tableaux, colonnes, scans par OCR) ;
#   recherche : SearXNG, moteur de recherche web local et sans pistage, pour Open WebUI ;
#   code      : bac a sable Jupyter (Python, pandas, graphiques) pour executer le code du modele,
#               sans aucun acces au reseau ni a la machine.
#
#   ia-services appliquer        demarre ou arrete selon /etc/ia/station.conf (IA_RAG, IA_VOIX,
#                                IA_DOCLING, IA_RECHERCHE_WEB, IA_CODE), puis regle Open WebUI
#   ia-services webui            regle seulement Open WebUI (compte administrateur, inscriptions...)
#   ia-services pare-feu         regles d'isolement du bac a sable (au demarrage de la machine)
#   ia-services etat [--json]    etat des services
#   ia-services rag-gpu oui|non  embeddings et reranker sur les cartes graphiques (bien plus rapide pour
#                                indexer) ou sur le processeur ; le moteur laisse 3 Go par carte, il est
#                                redemarre et verifie, avec retour a l'etat d'avant en cas d'echec
#   ia-services docling-gpu oui|non  Docling sur la seconde carte (lecture des PDF, tableaux et scans bien
#                                plus rapide ; demande rag-gpu oui) : la part des documents passe a 5 Go par
#                                carte, le moteur est redemarre et verifie, retour a l'etat d'avant en cas d'echec
#   ia-services maj              met a jour les images, puis appliquer
#
# Tout passe par le routeur local (127.0.0.1:8100) : Open WebUI et l'API distante utilisent les memes
# services. Premier demarrage : 1 a 4 Go de modeles a telecharger, quelques minutes.
set -euo pipefail
ETC=${IA_ETC:-/etc/ia}
ETAT=${IA_ETAT_DIR:-/var/lib/ia}
# shellcheck source=/dev/null
[ -f "$ETC/station.conf" ] && . "$ETC/station.conf"
IA_RAG=${IA_RAG:-oui}
IA_RAG_GPU=${IA_RAG_GPU:-non}
IA_VOIX=${IA_VOIX:-non}
IA_DOCLING=${IA_DOCLING:-oui}
IA_DOCLING_GPU=${IA_DOCLING_GPU:-non}
IA_RECHERCHE_WEB=${IA_RECHERCHE_WEB:-oui}
IA_CODE=${IA_CODE:-oui}
IA_WEBUI=${IA_WEBUI:-oui}
IA_WEBUI_INSCRIPTIONS=${IA_WEBUI_INSCRIPTIONS:-non}
ADMIN_WEBUI=$ETC/webui-admin
IMAGE_TEI=${IA_IMAGE_TEI:-ghcr.io/huggingface/text-embeddings-inference:cpu-1.9}
VERSION_TEI_GPU=1.9
IMAGE_VOIX=${IA_IMAGE_VOIX:-ghcr.io/speaches-ai/speaches:0.8.3-cpu}
IMAGE_DOCLING=${IA_IMAGE_DOCLING:-ghcr.io/docling-project/docling-serve-cpu:v1.38.2}
# CUDA 12.8 : necessaire aux cartes Blackwell (RTX 50xx), valable aussi pour les plus anciennes
IMAGE_DOCLING_GPU=${IA_IMAGE_DOCLING_GPU:-ghcr.io/docling-project/docling-serve-cu128:v1.38.2}
# Part des documents par carte quand Docling est sur une carte : embeddings ou reranker (~1,7 Go) + Docling
# (modeles de mise en page, tableaux et OCR, un document a la fois : ~3 Go)
GO_DOCLING_GPU=5
IMAGE_RECHERCHE=${IA_IMAGE_RECHERCHE:-ghcr.io/searxng/searxng:latest}
IMAGE_CODE=${IA_IMAGE_CODE:-quay.io/jupyter/scipy-notebook:latest}
RESEAU_BAC=ia-bac-a-sable
JETON_CODE=$ETC/code.jeton
DOSSIER_RECHERCHE=$ETC/searxng
EMBEDDINGS=Qwen/Qwen3-Embedding-0.6B
RERANKER=BAAI/bge-reranker-v2-m3
STT=deepdml/faster-whisper-large-v3-turbo-ct2
TTS=speaches-ai/Kokoro-82M-v1.0-ONNX
VOIX_FR=ff_siwis
HUB=/opt/ia/huggingface/hub
DOSSIER_VOIX=/opt/ia/voix
ROUTEUR=http://127.0.0.1:8100/v1
export no_proxy='127.0.0.1,localhost' NO_PROXY='127.0.0.1,localhost'

# La moitie des coeurs au plus : le moteur d'inference garde de quoi ordonnancer les cartes
CPUS=$(( $(nproc) / 2 )); [ "$CPUS" -lt 2 ] && CPUS=2
ENV_HF=(); [ -f "$ETC/vllm.env" ] && ENV_HF=(--env-file "$ETC/vllm.env")
REPLI_RAG=$ETAT/rag-gpu.repli   # present : le demarrage sur les cartes a echoue, services sur le processeur
REPLI_DOCLING=$ETAT/docling-gpu.repli
go_documents() { local g=${IA_RAG_GPU_GO:-3}; case "$g" in ''|*[!0-9]*) g=3 ;; esac; echo "$g"; }
# Docling peut aller sur une carte : option choisie, documents sur les cartes et place reservee par le moteur
docling_sur_carte() {
  [ "$IA_DOCLING_GPU" = oui ] && [ "$IA_RAG" = oui ] && [ "$IA_RAG_GPU" = oui ] && [ ! -f "$REPLI_RAG" ] \
    && [ "$(go_documents)" -ge "$GO_DOCLING_GPU" ] && [ "$(nb_cartes)" -ge 1 ]
}

# Image TEI compilee pour l'architecture des cartes (RTX 5090 = Blackwell grand public, capacite 12.0 :
# tag 120-) ; IA_IMAGE_TEI_GPU l'impose. Rien si aucune carte n'est reconnue.
image_tei_gpu() {
  [ -n "${IA_IMAGE_TEI_GPU:-}" ] && { echo "$IA_IMAGE_TEI_GPU"; return 0; }
  local cc tag
  cc=$(nvidia-smi --query-gpu=compute_cap --format=csv,noheader 2>/dev/null | head -1 | tr -d ' ')
  case "$cc" in
    7.5) tag=turing-$VERSION_TEI_GPU ;;
    8.0) tag=$VERSION_TEI_GPU ;;
    8.6|8.7) tag=86-$VERSION_TEI_GPU ;;
    8.9) tag=89-$VERSION_TEI_GPU ;;
    9.0) tag=hopper-$VERSION_TEI_GPU ;;
    10.*) tag=100-$VERSION_TEI_GPU ;;
    12.1) tag=121-$VERSION_TEI_GPU ;;
    12.*) tag=120-$VERSION_TEI_GPU ;;
    *) return 1 ;;
  esac
  echo "ghcr.io/huggingface/text-embeddings-inference:$tag"
}
nb_cartes() { nvidia-smi -L 2>/dev/null | grep -c '^GPU' || true; }
# Ou tourne un service TEI : cartes (graphique) ou processeur
materiel() {
  local d; d=$(docker inspect -f '{{.HostConfig.DeviceRequests}}' "$1" 2>/dev/null || true)
  case "$d" in ''|'[]'|'<no value>') echo processeur ;; *) echo graphique ;; esac
}

etat_conteneur() { local e; e=$(docker inspect -f '{{.State.Status}}' "$1" 2>/dev/null | head -1); echo "${e:-absent}"; }
sain() { # sain <port> [chemin] : le service repond (Jupyter refuse sans jeton : 403 suffit)
  local c; c=$(curl -s -o /dev/null -w '%{http_code}' -m 3 "http://127.0.0.1:$1${2:-/health}" 2>/dev/null)
  [ "$c" = 200 ] || { [ "${2:-}" = /api/status ] && [ "$c" = 403 ]; }
}
attendre() { # attendre <nom> <port> <secondes> [chemin de sante]
  local fin=$(( $(date +%s) + $3 ))
  while [ "$(date +%s)" -lt "$fin" ]; do
    sain "$2" "${4:-/health}" && return 0
    [ "$(etat_conteneur "$1")" = running ] || { echo "  $1 s'est arrete :"; docker logs --tail 15 "$1" 2>&1 | sed 's/^/    /'; return 1; }
    sleep 5
  done
  echo "  $1 ne repond pas apres $3 s (docker logs $1)"; return 1
}

# lancer <nom> <port> <image> <port interne> [options docker...] -- [arguments...] : (re)cree le conteneur
# seulement si l'image ou les reglages ont change (signature gardee en etiquette)
lancer() {
  local nom=$1 port=$2 image=$3 interne=$4; shift 4
  local opts=() args=() sig
  while [ $# -gt 0 ] && [ "$1" != -- ]; do opts+=("$1"); shift; done
  [ "${1:-}" = -- ] && shift
  args=("$@")
  # Un echec (reseau, registre) n'arrete pas les autres services : attendre() le signale ensuite
  if ! docker image inspect "$image" >/dev/null 2>&1; then
    echo "  telechargement de l'image $image..."
    docker pull -q "$image" >/dev/null || { echo "  telechargement impossible : $image" >&2; return 0; }
  fi
  sig=$(printf '%s ' "$(docker image inspect -f '{{.Id}}' "$image")" "$CPUS" "${opts[@]}" "${args[@]}" | sha256sum | cut -c1-16)
  if [ "$(etat_conteneur "$nom")" = running ] && [ "$(docker inspect -f '{{index .Config.Labels "ia.signature"}}' "$nom")" = "$sig" ]; then
    return 0
  fi
  docker rm -f "$nom" >/dev/null 2>&1 || true
  docker run -d --name "$nom" --restart unless-stopped --cpus "$CPUS" --label "ia.signature=$sig" \
    -p "127.0.0.1:$port:$interne" "${opts[@]}" "$image" "${args[@]}" >/dev/null || echo "  demarrage impossible : $nom" >&2
}

arreter() { for n in "$@"; do docker rm -f "$n" >/dev/null 2>&1 || true; done; }

# Bac a sable du code : reseau Docker sans traduction d'adresse (pas d'Internet) et regles nftables qui
# refusent toute connexion lancee depuis le conteneur, vers Internet comme vers la machine et le reseau
# local. Seule la machine peut ouvrir une connexion vers lui (Open WebUI, par le port 127.0.0.1:8890).
pare_feu_bac() {
  command -v nft >/dev/null || { echo "  nftables absent : bac a sable du code non isole." >&2; return 1; }
  nft -f - <<'EOF'
table inet ia_bac_a_sable
delete table inet ia_bac_a_sable
table inet ia_bac_a_sable {
  chain entree {
    type filter hook input priority filter - 10; policy accept;
    iifname "ia-bac" ct state established,related accept
    iifname "ia-bac" counter drop
  }
  chain transit {
    type filter hook forward priority filter - 10; policy accept;
    iifname "ia-bac" counter drop
  }
}
EOF
}
reseau_bac() {
  docker network inspect "$RESEAU_BAC" >/dev/null 2>&1 && return 0
  docker network create -d bridge -o com.docker.network.bridge.name=ia-bac \
    -o com.docker.network.bridge.enable_ip_masquerade=false -o com.docker.network.bridge.enable_icc=false "$RESEAU_BAC" >/dev/null
}

reglages_recherche() { # SearXNG : format JSON pour Open WebUI, francais, sans limiteur (usage local)
  mkdir -p "$DOSSIER_RECHERCHE"
  [ -f "$DOSSIER_RECHERCHE/settings.yml" ] && return 0
  umask 077
  cat > "$DOSSIER_RECHERCHE/settings.yml" <<EOF
# SearXNG d'IA-Station (genere par ia-services ; vos modifications sont conservees)
use_default_settings: true
general:
  instance_name: "IA-Station"
server:
  secret_key: "$(head -c 32 /dev/urandom | base64 | tr -dc 'A-Za-z0-9')"
  limiter: false
  image_proxy: false
  public_instance: false
search:
  safe_search: 1
  default_lang: "fr"
  formats: [html, json]
ui:
  default_locale: "fr"
EOF
  chmod 755 "$DOSSIER_RECHERCHE"; chmod 644 "$DOSSIER_RECHERCHE/settings.yml"
}

# Reglages d'Open WebUI ecrits dans sa base (ses variables d'environnement ne comptent qu'au tout
# premier demarrage), avec son propre code, puis redemarrage pour qu'il les relise.
# Premier demarrage d'Open WebUI : aucun compte. Le premier inscrit devient administrateur ; on le cree
# nous-memes (sinon n'importe qui sur le reseau pourrait le devenir) et on garde ses identifiants
# dans $ADMIN_WEBUI (root seulement), affiches dans la console.
creer_admin_webui() {
  curl -sf -m 5 http://127.0.0.1:3000/api/config | jq -e '.onboarding == true' >/dev/null 2>&1 || return 0
  local courriel="admin@ia-station.local" mdp corps
  mdp=$(head -c 48 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 16)
  corps=$(jq -nc --arg e "$courriel" --arg m "$mdp" '{name: "Administrateur", email: $e, password: $m}')
  # Corps par l'entree standard : le mot de passe n'apparait pas dans la liste des processus
  if printf '%s' "$corps" | curl -sf -m 30 -H 'Content-Type: application/json' --data-binary @- \
       http://127.0.0.1:3000/api/v1/auths/signup >/dev/null; then
    (umask 077; printf 'IDENTIFIANT="%s"\nMOT_DE_PASSE="%s"\n' "$courriel" "$mdp" > "$ADMIN_WEBUI")
    echo "  Open WebUI : compte administrateur cree ($courriel, mot de passe dans $ADMIN_WEBUI et dans la console)."
  else
    echo "  Open WebUI : compte administrateur non cree ; le premier qui s'inscrit le deviendra."
  fi
}

# Le compte administrateur est cree des qu'Open WebUI repond, avant tout le reste (telechargements de
# plusieurs Go) : sinon le premier venu sur le reseau pourrait le devenir pendant ce temps
securiser_webui() {
  [ "$IA_WEBUI" = oui ] && [ "$(etat_conteneur open-webui)" = running ] || return 0
  for _ in $(seq 1 60); do curl -sf -m 3 http://127.0.0.1:3000/health >/dev/null && break; sleep 3; done
  creer_admin_webui
}

regler_webui() {
  [ "$IA_WEBUI" = oui ] || return 0
  [ "$(etat_conteneur open-webui)" = running ] || { echo "  Open WebUI n'est pas demarre : reglages appliques a son prochain demarrage (ia-services appliquer)."; return 0; }
  local json memo="$ETAT/webui-services.json"
  # Premier demarrage : Open WebUI cree sa base avant de repondre ; on attend qu'il soit pret
  for _ in $(seq 1 60); do curl -sf -m 3 http://127.0.0.1:3000/health >/dev/null && break; sleep 5; done
  creer_admin_webui
  local jeton=""; [ -f "$JETON_CODE" ] && jeton=$(cat "$JETON_CODE")
  json=$(python3 - "$IA_RAG" "$IA_VOIX" "$IA_DOCLING" "$IA_RECHERCHE_WEB" "$IA_CODE" "$jeton" "$IA_WEBUI_INSCRIPTIONS" <<EOF
import json, sys
rag, voix, docling, recherche, code = (x == "oui" for x in sys.argv[1:6])
jeton = sys.argv[6]
# Pret a l'emploi : modele local choisi d'office ; inscriptions fermees (l'administrateur cree les
# comptes) sauf si IA_WEBUI_INSCRIPTIONS=oui (nouveaux comptes en attente de validation)
r = {"ui.default_models": "local", "ui.enable_signup": sys.argv[7] == "oui", "ui.default_user_role": "pending"}
if docling:
    # Lecture des documents par Docling : tableaux, colonnes, OCR des scans (francais puis anglais)
    r.update({"rag.content_extraction_engine": "docling", "rag.docling_server_url": "http://127.0.0.1:5001",
              "rag.docling_params": {"do_ocr": True, "ocr_lang": ["fr", "en"], "table_mode": "accurate"}})
else:
    r.update({"rag.content_extraction_engine": ""})
if recherche:
    r.update({"web.search.enable": True, "web.search.engine": "searxng",
              "web.search.searxng_query_url": "http://127.0.0.1:8888/search", "web.search.searxng_language": "fr",
              "web.search.result_count": 5})
else:
    r.update({"web.search.enable": False})
if code and jeton:
    for k in ("code_execution", "code_interpreter"):
        r.update({f"{k}.enable": True, f"{k}.engine": "jupyter", f"{k}.jupyter.url": "http://127.0.0.1:8890",
                  f"{k}.jupyter.auth": "token", f"{k}.jupyter.auth_token": jeton, f"{k}.jupyter.timeout": 120})
else:
    # Sans le bac a sable : execution dans le navigateur (Pyodide), le reglage d'origine d'Open WebUI
    r.update({"code_execution.engine": "pyodide", "code_interpreter.engine": "pyodide"})
if rag:
    r.update({"rag.embedding_engine": "openai", "rag.embedding_model": "$EMBEDDINGS",
              "rag.openai.api_base_url": "$ROUTEUR", "rag.openai.api_key": "local",
              "rag.reranking_engine": "external", "rag.reranking_model": "$RERANKER",
              "rag.external_reranker_url": "$ROUTEUR/rerank", "rag.external_reranker_api_key": "local",
              "rag.enable_hybrid_search": True})
else:
    r.update({"rag.embedding_engine": "", "rag.embedding_model": "sentence-transformers/all-MiniLM-L6-v2",
              "rag.reranking_engine": "", "rag.reranking_model": "", "rag.enable_hybrid_search": False})
if voix:
    r.update({"audio.stt.engine": "openai", "audio.stt.openai.api_base_url": "$ROUTEUR", "audio.stt.openai.api_key": "local",
              "audio.stt.model": "$STT", "audio.tts.engine": "openai", "audio.tts.openai.api_base_url": "$ROUTEUR",
              "audio.tts.openai.api_key": "local", "audio.tts.model": "$TTS", "audio.tts.voice": "$VOIX_FR"})
else:
    r.update({"audio.stt.engine": "", "audio.tts.engine": ""})
# Pas d'Ollama sur cette machine : connexion inutile (et message d'erreur a chaque chargement)
r.update({"ollama.enable": False})
print(json.dumps(r, sort_keys=True))
EOF
)
  [ -f "$memo" ] && [ "$(cat "$memo")" = "$json" ] && return 0
  local adresses; adresses=$(hostname -I 2>/dev/null; hostname 2>/dev/null)
  if docker exec -i -w /app/backend open-webui python3 - "$json" "$adresses" > /dev/null 2>&1 <<'EOF'
import asyncio, json, os, sys
for f in (os.environ.get("WEBUI_SECRET_KEY_FILE") or ".webui_secret_key", "/app/backend/.webui_secret_key"):
    if not os.environ.get("WEBUI_SECRET_KEY") and os.path.isfile(f):
        os.environ["WEBUI_SECRET_KEY"] = open(f).read().strip()
from open_webui.models.config import Config
reglages = json.loads(sys.argv[1])
async def main():
    # Le modele local passe toujours par le routeur (127.0.0.1:8100, sans cle). Une connexion vers
    # cette machine elle-meme (moteur 127.0.0.1:8000, ou passerelle https://<adresse>/v1 qui exige une
    # cle d'API) est remplacee par le routeur ; les connexions vers d'autres services sont gardees.
    from urllib.parse import urlsplit
    routeur = "http://127.0.0.1:8100/v1"
    locales = {"127.0.0.1", "localhost", "::1", "host.docker.internal"} | set(sys.argv[2].split())
    urls = await Config.get("openai.api_base_urls") or []
    cles = await Config.get("openai.api_keys") or []
    urls = urls if isinstance(urls, list) else []
    cles = (cles if isinstance(cles, list) else []) + [""] * (len(urls) - len(cles if isinstance(cles, list) else []))
    trouve = False
    for i, u in enumerate(urls):
        if (urlsplit(u).hostname or "") in locales:
            urls[i], cles[i], trouve = routeur, "local", True
    if not trouve:
        urls.insert(0, routeur); cles.insert(0, "local")
        configs = await Config.get("openai.api_configs") or {}
        if isinstance(configs, dict) and configs:   # indices decales d'un cran
            await Config.upsert({"openai.api_configs": {str(int(k) + 1): v for k, v in configs.items() if str(k).isdigit()}})
    # doublons vers cette machine : retires (sinon le meme modele apparait deux fois)
    garder = [i for i, u in enumerate(urls) if u != routeur or i == urls.index(routeur)]
    urls, cles = [urls[i] for i in garder], [cles[i] for i in garder][:len(garder)]
    await Config.upsert({"openai.enable": True, "openai.api_base_urls": urls, "openai.api_keys": cles[:len(urls)]})
    await Config.upsert(reglages)
    lus = await Config.get_many(*reglages)
    sys.exit(0 if all(lus.get(k) == v for k, v in reglages.items()) else 1)
asyncio.run(main())
EOF
  then
    echo "$json" > "$memo"
    docker restart open-webui >/dev/null
    echo "  Open WebUI regle (inscriptions : $IA_WEBUI_INSCRIPTIONS, documents : $IA_RAG, lecture Docling : $IA_DOCLING, recherche web : $IA_RECHERCHE_WEB, code : $IA_CODE, voix : $IA_VOIX)."
  else
    echo "  ATTENTION : Open WebUI n'a pas pu etre regle automatiquement (version differente ?)."
    echo "  A regler a la main dans Open WebUI, Administration :"
    [ "$IA_RAG" = oui ] && echo "    Documents : moteur OpenAI, URL $ROUTEUR, cle local, modele $EMBEDDINGS ; reranking externe $ROUTEUR/rerank"
    [ "$IA_VOIX" = oui ] && echo "    Audio : OpenAI, URL $ROUTEUR, cle local, dictee $STT, voix $TTS ($VOIX_FR)"
    [ "$IA_DOCLING" = oui ] && echo "    Documents, extraction : Docling, URL http://127.0.0.1:5001"
    [ "$IA_RECHERCHE_WEB" = oui ] && echo "    Recherche web : SearXNG, URL http://127.0.0.1:8888/search"
    [ "$IA_CODE" = oui ] && echo "    Execution du code : Jupyter, URL http://127.0.0.1:8890, jeton dans $JETON_CODE"
    return 1
  fi
}

# Embeddings (et reranker) : memes modeles, memes noms servis et memes ports sur le processeur ou sur
# les cartes ; un index construit avec l'un reste valable avec l'autre (vecteurs calcules en float16
# sur les cartes, en float32 sur le processeur : ecarts negligeables pour la recherche).
#   lancer_tei <nom> <port> <modele> <lots processeur> <carte | vide pour le processeur>
lancer_tei() {
  local nom=$1 port=$2 modele=$3 lots=$4 carte=$5 image
  if [ -n "$carte" ] && image=$(image_tei_gpu); then
    # Lots plus grands sur la carte : le debit d'indexation compte, la memoire est reservee par le moteur
    lancer "$nom" "$port" "$image" 80 --gpus "device=$carte" "${ENV_HF[@]}" -v "$HUB:/data" -e HUGGINGFACE_HUB_CACHE=/data -- \
      --model-id "$modele" --max-batch-tokens 16384 --auto-truncate --served-model-name "$modele"
    if attendre "$nom" "$port" 1200 && [ "$(materiel "$nom")" = graphique ]; then
      echo "  $nom : carte graphique $carte ($image)"
      return 0
    fi
    echo "  $nom : demarrage impossible sur la carte $carte, retour au processeur." >&2
    mkdir -p "$ETAT"; date '+%F %T' > "$REPLI_RAG"
    docker rm -f "$nom" >/dev/null 2>&1 || true
  elif [ -n "$carte" ]; then
    echo "  $nom : aucune carte NVIDIA reconnue (nvidia-smi), processeur." >&2
    mkdir -p "$ETAT"; date '+%F %T' > "$REPLI_RAG"
  fi
  # Lots limites : le prechauffage reserve de la memoire en proportion (la RAM reste pour le cache KV)
  lancer "$nom" "$port" "$IMAGE_TEI" 80 "${ENV_HF[@]}" -v "$HUB:/data" -e HUGGINGFACE_HUB_CACHE=/data -- \
    --model-id "$modele" --max-batch-tokens "$lots" --auto-truncate --served-model-name "$modele"
  attendre "$nom" "$port" 1200
}

# Docling : sur la seconde carte (celle du reranker) si docling_sur_carte, sinon sur le processeur.
# Un seul document a la fois sur la carte : la memoire reste dans la part reservee aux documents.
lancer_docling() {
  if docling_sur_carte; then
    local carte=0; [ "$(nb_cartes)" -ge 2 ] && carte=1
    echo "Lecture des documents : Docling sur la carte graphique $carte (premier demarrage : image d'environ 12 Go)"
    lancer ia-docling 5001 "$IMAGE_DOCLING_GPU" 5001 --gpus "device=$carte" --memory 12g -e DOCLING_SERVE_ENABLE_UI=false \
      -e DOCLING_SERVE_MAX_SYNC_WAIT=900 -e DOCLING_DEVICE=cuda -e DOCLING_SERVE_ENG_LOC_NUM_WORKERS=1 --
    if attendre ia-docling 5001 900 && [ "$(materiel ia-docling)" = graphique ]; then
      rm -f "$REPLI_DOCLING"
      return 0
    fi
    echo "  ia-docling : demarrage impossible sur la carte $carte, retour au processeur." >&2
    mkdir -p "$ETAT"; date '+%F %T' > "$REPLI_DOCLING"
    docker rm -f ia-docling >/dev/null 2>&1 || true
  else
    if [ "$IA_DOCLING_GPU" = oui ] && [ "$IA_RAG_GPU" != oui ]; then
      echo "  Docling reste sur le processeur : les documents ne sont pas sur les cartes (ia-services rag-gpu oui)."
    elif [ "$IA_DOCLING_GPU" = oui ] && [ "$(go_documents)" -lt "$GO_DOCLING_GPU" ]; then
      echo "  Docling reste sur le processeur : le moteur ne lui a pas encore laisse de place (sudo ia-services docling-gpu oui)."
    fi
    echo "Lecture des documents : Docling sur le processeur (premier demarrage : image d'environ 8 Go)"
  fi
  # Un gros PDF scanne peut demander plusieurs minutes d'OCR sur le processeur
  lancer ia-docling 5001 "$IMAGE_DOCLING" 5001 --memory 12g -e DOCLING_SERVE_ENABLE_UI=false \
    -e DOCLING_SERVE_MAX_SYNC_WAIT=900 --
  attendre ia-docling 5001 900
}

services_documents() {
  local ok=0 c1="" c2=""
  if [ "$IA_RAG_GPU" = oui ]; then
    # Une carte chacun (la memoire laissee par le moteur est la meme sur chaque carte)
    c1=0; c2=0; [ "$(nb_cartes)" -ge 2 ] && c2=1
    rm -f "$REPLI_RAG"
    echo "Documents : embeddings et reranker sur les cartes graphiques"
  else
    rm -f "$REPLI_RAG"
    echo "Documents : embeddings et reranker sur le processeur (premier demarrage : telechargement d'environ 3,5 Go)"
  fi
  mkdir -p "$HUB"
  lancer_tei ia-embeddings 8002 "$EMBEDDINGS" 4096 "$c1" || ok=1
  # Demarre apres le premier : deux prechauffages simultanes peuvent manquer de memoire
  lancer_tei ia-reranker 8003 "$RERANKER" 8192 "$c2" || ok=1
  return "$ok"
}

appliquer() {
  local ok=0
  securiser_webui
  if [ "$IA_RAG" = oui ]; then
    services_documents || ok=1
  else
    arreter ia-embeddings ia-reranker
    rm -f "$REPLI_RAG"
    echo "Documents : services arretes (Open WebUI revient a son modele interne)."
  fi
  if [ "$IA_VOIX" = oui ]; then
    echo "Voix : dictee et lecture a voix haute (premier demarrage : telechargement d'environ 2 Go)"
    mkdir -p "$DOSSIER_VOIX"; chown 1000:1000 "$DOSSIER_VOIX"   # le conteneur tourne en utilisateur 1000
    lancer ia-voix 8004 "$IMAGE_VOIX" 8000 -v "$DOSSIER_VOIX:/home/ubuntu/.cache/huggingface/hub" \
      -e WHISPER__COMPUTE_TYPE=int8 -e STT_MODEL_TTL=-1 -e TTS_MODEL_TTL=-1 -e ENABLE_UI=false -e LOG_LEVEL=info --
    if attendre ia-voix 8004 600; then
      for m in "$STT" "$TTS"; do
        curl -s -m 1800 -X POST "http://127.0.0.1:8004/v1/models/$m" >/dev/null || true
        curl -sf -m 10 http://127.0.0.1:8004/v1/models | grep -qF "\"$m\"" || { echo "  modele $m non telecharge"; ok=1; }
      done
    else ok=1; fi
  else
    arreter ia-voix
    echo "Voix : service arrete (Open WebUI revient a la dictee et a la lecture du navigateur)."
  fi
  if [ "$IA_DOCLING" = oui ]; then
    lancer_docling || ok=1
  else
    arreter ia-docling
    echo "Lecture des documents : Docling arrete (Open WebUI revient a son extraction simple)."
  fi
  if [ "$IA_RECHERCHE_WEB" = oui ]; then
    echo "Recherche web : SearXNG"
    reglages_recherche
    # GRANIAN_HOST : ecoute en IPv4 (certaines machines n'ont pas d'IPv6)
    lancer ia-recherche 8888 "$IMAGE_RECHERCHE" 8080 -v "$DOSSIER_RECHERCHE:/etc/searxng" -e GRANIAN_HOST=0.0.0.0 \
      -e SEARXNG_BASE_URL=http://127.0.0.1:8888/ --
    attendre ia-recherche 8888 300 /healthz || ok=1
  else
    arreter ia-recherche
    echo "Recherche web : SearXNG arrete."
  fi
  if [ "$IA_CODE" = oui ]; then
    echo "Execution du code : bac a sable Jupyter isole (premier demarrage : image d'environ 4 Go)"
    if pare_feu_bac; then
      [ -s "$JETON_CODE" ] || { umask 077; head -c 32 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' > "$JETON_CODE"; }
      reseau_bac
      lancer ia-code 8890 "$IMAGE_CODE" 8888 --network "$RESEAU_BAC" --memory 8g --pids-limit 512 \
        --security-opt no-new-privileges --cap-drop ALL --env-file <(printf 'JUPYTER_TOKEN=%s\n' "$(cat "$JETON_CODE")") -- \
        start-notebook.py --MappingKernelManager.cull_idle_timeout=900 --MappingKernelManager.cull_interval=120
      attendre ia-code 8890 300 /api/status || ok=1
    else
      arreter ia-code; ok=1
    fi
  else
    arreter ia-code
    echo "Execution du code : bac a sable arrete (Open WebUI execute le code dans le navigateur)."
  fi
  regler_webui || ok=1
  [ "$ok" = 0 ] && echo "Services annexes a jour." || echo "Services annexes : voir les messages ci-dessus."
  return "$ok"
}

# Bascule des embeddings et du reranker entre processeur et cartes graphiques, sans risque pour le modele :
# vers les cartes, le moteur redemarre d'abord avec 3 Go de moins par carte et doit repondre (sinon
# retour a l'etat d'avant) ; vers le processeur, les services quittent les cartes avant que le moteur
# ne reprenne sa memoire. Les adresses, ports et modeles servis ne changent pas.
rag_gpu() {
  local voulu=${1:-} avant=$IA_RAG_GPU moteur=0
  case "$voulu" in oui|non) ;; *) echo "usage : ia-services rag-gpu oui|non" >&2; return 1 ;; esac
  # shellcheck source=ia-commun.sh
  . "${IA_LIB:-/usr/local/lib/ia}/ia-commun.sh"
  if [ "${IA_VERROU_TENU:-}" != 1 ] && ! verrou_moteur; then
    echo "Une autre operation sur le moteur est en cours (entrainement, reglage, mise a jour) : reessayez apres." >&2
    return 1
  fi
  if [ "$voulu" = oui ] && ! image_tei_gpu >/dev/null; then
    echo "Aucune carte NVIDIA reconnue (nvidia-smi) : embeddings et reranker restent sur le processeur." >&2
    return 1
  fi
  fixer IA_RAG_GPU "$voulu" "$ETC/station.conf"
  IA_RAG_GPU=$voulu
  if [ "$voulu" = oui ] && [ "$IA_DOCLING_GPU" = oui ] && [ "$(go_documents)" -lt "$GO_DOCLING_GPU" ]; then
    fixer IA_RAG_GPU_GO "$GO_DOCLING_GPU" "$ETC/station.conf"; IA_RAG_GPU_GO=$GO_DOCLING_GPU
  fi
  if [ "$IA_RAG" != oui ]; then
    echo "Reglage enregistre (cartes graphiques : $voulu) ; il servira quand la recherche dans les documents sera activee."
    return 0
  fi
  systemctl is-active --quiet vllm 2>/dev/null && moteur=1
  if [ "$voulu" = oui ]; then
    if [ "$moteur" = 1 ] && [ "$avant" != oui ]; then
      journal "Le moteur laisse 3 Go par carte aux documents : redemarrage et verification (quelques minutes)..."
      if ! redemarrer_et_verifier; then
        journal "ECHEC : le moteur ne fonctionne pas avec moins de memoire. Retour a l'etat d'avant..."
        fixer IA_RAG_GPU "$avant" "$ETC/station.conf"; IA_RAG_GPU=$avant
        redemarrer_et_verifier && journal "Etat d'avant retabli, le moteur fonctionne." \
          || journal "Le moteur ne repond pas non plus : journalctl -u vllm"
        return 1
      fi
    fi
    services_documents || true
    if [ -f "$REPLI_RAG" ]; then
      # Rien ne tourne sur les cartes : le moteur reprend sa memoire
      journal "Les services n'ont pas demarre sur les cartes : retour au processeur (docker logs ia-embeddings)."
      fixer IA_RAG_GPU non "$ETC/station.conf"; IA_RAG_GPU=non
      services_documents || true
      if [ "$moteur" = 1 ] && [ "$avant" != oui ]; then
        redemarrer_et_verifier || journal "Le moteur ne repond pas : journalctl -u vllm"
      fi
      return 1
    fi
    journal "OK : embeddings et reranker sur les cartes graphiques, moteur verifie."
  else
    services_documents || true
    if [ "$moteur" = 1 ] && [ "$avant" = oui ]; then
      journal "Le moteur reprend sa memoire : redemarrage et verification (quelques minutes)..."
      redemarrer_et_verifier || { journal "Le moteur ne repond pas : journalctl -u vllm"; return 1; }
    fi
    journal "OK : embeddings et reranker sur le processeur."
  fi
}

# Docling sur la carte ou sur le processeur. Vers la carte : la part des documents passe a 5 Go par carte,
# le moteur redemarre et doit repondre, puis Docling doit demarrer sur la carte ; sinon tout revient comme avant.
docling_gpu() {
  local voulu=${1:-} avant=$IA_DOCLING_GPU go_avant moteur=0
  case "$voulu" in oui|non) ;; *) echo "usage : ia-services docling-gpu oui|non" >&2; return 1 ;; esac
  # shellcheck source=ia-commun.sh
  . "${IA_LIB:-/usr/local/lib/ia}/ia-commun.sh"
  if [ "${IA_VERROU_TENU:-}" != 1 ] && ! verrou_moteur; then
    echo "Une autre operation sur le moteur est en cours (entrainement, reglage, mise a jour) : reessayez apres." >&2
    return 1
  fi
  go_avant=$(go_documents)
  fixer IA_DOCLING_GPU "$voulu" "$ETC/station.conf"; IA_DOCLING_GPU=$voulu
  if [ "$voulu" = oui ] && { [ "$IA_RAG" != oui ] || [ "$IA_RAG_GPU" != oui ]; }; then
    echo "Reglage enregistre : Docling ira sur une carte quand les documents y seront (sudo ia-services rag-gpu oui)."
    return 0
  fi
  if [ "$IA_DOCLING" != oui ]; then
    echo "Reglage enregistre ; il servira quand la lecture des documents (Docling) sera activee."
    return 0
  fi
  systemctl is-active --quiet vllm 2>/dev/null && moteur=1
  if [ "$voulu" = oui ]; then
    if [ "$go_avant" -lt "$GO_DOCLING_GPU" ]; then
      fixer IA_RAG_GPU_GO "$GO_DOCLING_GPU" "$ETC/station.conf"; IA_RAG_GPU_GO=$GO_DOCLING_GPU
      if [ "$moteur" = 1 ]; then
        journal "Le moteur laisse $GO_DOCLING_GPU Go par carte aux documents (Docling compris) : redemarrage et verification..."
        if ! redemarrer_et_verifier; then
          journal "ECHEC : le moteur ne fonctionne pas avec moins de memoire. Retour a l'etat d'avant..."
          fixer IA_RAG_GPU_GO "$go_avant" "$ETC/station.conf"; IA_RAG_GPU_GO=$go_avant
          fixer IA_DOCLING_GPU "$avant" "$ETC/station.conf"; IA_DOCLING_GPU=$avant
          redemarrer_et_verifier && journal "Etat d'avant retabli, le moteur fonctionne." \
            || journal "Le moteur ne repond pas non plus : journalctl -u vllm"
          return 1
        fi
      fi
    fi
    lancer_docling || true
    if [ -f "$REPLI_DOCLING" ] || [ "$(materiel ia-docling)" != graphique ]; then
      journal "Docling n'a pas demarre sur la carte (docker logs ia-docling) : retour au processeur."
      fixer IA_DOCLING_GPU non "$ETC/station.conf"; IA_DOCLING_GPU=non
      if [ "$go_avant" -lt "$GO_DOCLING_GPU" ]; then
        fixer IA_RAG_GPU_GO "$go_avant" "$ETC/station.conf"; IA_RAG_GPU_GO=$go_avant
        lancer_docling || true
        [ "$moteur" = 1 ] && { redemarrer_et_verifier || journal "Le moteur ne repond pas : journalctl -u vllm"; }
      else
        lancer_docling || true
      fi
      return 1
    fi
    journal "OK : Docling sur la carte graphique, moteur verifie."
  else
    lancer_docling || true
    rm -f "$REPLI_DOCLING"
    if [ "$go_avant" = "$GO_DOCLING_GPU" ]; then
      fixer IA_RAG_GPU_GO 3 "$ETC/station.conf"; IA_RAG_GPU_GO=3
      if [ "$moteur" = 1 ]; then
        journal "Le moteur reprend sa memoire : redemarrage et verification (quelques minutes)..."
        redemarrer_et_verifier || { journal "Le moteur ne repond pas : journalctl -u vllm"; return 1; }
      fi
    fi
    journal "OK : Docling sur le processeur."
  fi
}

etat() {
  local e r v d w c me mr md
  e=$(etat_conteneur ia-embeddings); r=$(etat_conteneur ia-reranker); v=$(etat_conteneur ia-voix)
  d=$(etat_conteneur ia-docling); w=$(etat_conteneur ia-recherche); c=$(etat_conteneur ia-code)
  sain 8002 && e=pret; sain 8003 && r=pret; sain 8004 && v=pret
  sain 5001 && d=pret; sain 8888 /healthz && w=pret; sain 8890 /api/status && c=pret
  me=$(materiel ia-embeddings); mr=$(materiel ia-reranker); md=$(materiel ia-docling)
  if [ "${1:-}" = --json ]; then
    printf '{"rag": "%s", "rag_gpu": "%s", "rag_repli": %s, "voix": "%s", "docling": "%s", "docling_gpu": "%s", "docling_materiel": "%s", "recherche_web": "%s", "code": "%s", "embeddings": "%s", "reranker": "%s", "embeddings_materiel": "%s", "reranker_materiel": "%s", "voix_service": "%s", "docling_service": "%s", "recherche_service": "%s", "code_service": "%s", "modeles": {"embeddings": "%s", "reranker": "%s", "dictee": "%s", "lecture": "%s"}}\n' \
      "$IA_RAG" "$IA_RAG_GPU" "$([ -f "$REPLI_RAG" ] && echo true || echo false)" "$IA_VOIX" "$IA_DOCLING" "$IA_DOCLING_GPU" "$md" "$IA_RECHERCHE_WEB" "$IA_CODE" \
      "$e" "$r" "$me" "$mr" "$v" "$d" "$w" "$c" "$EMBEDDINGS" "$RERANKER" "$STT" "$TTS"
  else
    printf 'Documents (%s, cartes graphiques : %s) : embeddings %s (%s), reranker %s (%s)\nLecture Docling (%s) : %s (%s)\nRecherche web (%s) : %s\nCode (%s) : %s\nVoix (%s) : %s\n' \
      "$IA_RAG" "$IA_RAG_GPU" "$e" "$me" "$r" "$mr" "$IA_DOCLING" "$d" "$md" "$IA_RECHERCHE_WEB" "$w" "$IA_CODE" "$c" "$IA_VOIX" "$v"
    [ -f "$REPLI_RAG" ] && echo "  Attention : demarrage sur les cartes impossible ($(cat "$REPLI_RAG")), services sur le processeur."
    [ -f "$REPLI_DOCLING" ] && echo "  Attention : Docling n'a pas demarre sur la carte ($(cat "$REPLI_DOCLING")), il est sur le processeur."
  fi
}

case "${1:-}" in
  appliquer) appliquer ;;
  webui) regler_webui ;;
  admin-webui) securiser_webui ;;
  etat) etat "${2:-}" ;;
  rag-gpu) # --appliquer : puis les autres services (console : tout le formulaire en une tache)
    code=0; rag_gpu "${2:-}" || code=$?
    if [ "${3:-}" = --appliquer ]; then appliquer || code=1; fi
    exit "$code" ;;
  docling-gpu)
    code=0; docling_gpu "${2:-}" || code=$?
    if [ "${3:-}" = --appliquer ]; then appliquer || code=1; fi
    exit "$code" ;;
  pare-feu) [ "$IA_CODE" = oui ] && pare_feu_bac || true ;;
  maj)
    ig=$(image_tei_gpu 2>/dev/null) || ig=""
    [ "$IA_RAG_GPU" = oui ] && [ -n "$ig" ] && { docker pull -q "$ig" >/dev/null || echo "  mise a jour impossible : $ig"; }
    docling_sur_carte && { docker pull -q "$IMAGE_DOCLING_GPU" >/dev/null || echo "  mise a jour impossible : $IMAGE_DOCLING_GPU"; }
    for i in "$IMAGE_TEI:$IA_RAG" "$IMAGE_VOIX:$IA_VOIX" "$IMAGE_DOCLING:$IA_DOCLING" "$IMAGE_RECHERCHE:$IA_RECHERCHE_WEB" "$IMAGE_CODE:$IA_CODE"; do
      [ "${i##*:}" = oui ] && { docker pull -q "${i%:*}" >/dev/null || echo "  mise a jour impossible : ${i%:*}"; }
    done
    appliquer ;;
  *) sed -n '2,27p' "$0"; exit 1 ;;
esac
