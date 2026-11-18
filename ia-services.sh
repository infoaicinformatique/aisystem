#!/usr/bin/env bash
# Services annexes d'IA-Station, sur le processeur (aucune memoire graphique prise au modele) :
#   documents : embeddings Qwen3-Embedding-0.6B et reranker bge-reranker-v2-m3 (recherche dans les
#               fichiers et bases de connaissances d'Open WebUI, /v1/embeddings et /v1/rerank de l'API) ;
#   voix      : dictee (Whisper large-v3-turbo) et lecture a voix haute (Kokoro, voix francaise),
#               /v1/audio/transcriptions et /v1/audio/speech de l'API.
#
#   ia-services appliquer        demarre ou arrete selon /etc/ia/station.conf (IA_RAG, IA_VOIX),
#                                puis regle Open WebUI pour s'en servir
#   ia-services etat [--json]    etat des services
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
IA_VOIX=${IA_VOIX:-non}
IA_WEBUI=${IA_WEBUI:-oui}
IMAGE_TEI=${IA_IMAGE_TEI:-ghcr.io/huggingface/text-embeddings-inference:cpu-1.9}
IMAGE_VOIX=${IA_IMAGE_VOIX:-ghcr.io/speaches-ai/speaches:0.8.3-cpu}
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

etat_conteneur() { docker inspect -f '{{.State.Status}}' "$1" 2>/dev/null || echo absent; }
sain() { curl -sf -m 3 "http://127.0.0.1:$1/health" >/dev/null; }
attendre() { # attendre <nom> <port> <secondes>
  local fin=$(( $(date +%s) + $3 ))
  while [ "$(date +%s)" -lt "$fin" ]; do
    sain "$2" && return 0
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
  docker image inspect "$image" >/dev/null 2>&1 || { echo "  telechargement de l'image $image..."; docker pull -q "$image" >/dev/null; }
  sig=$(printf '%s ' "$(docker image inspect -f '{{.Id}}' "$image")" "$CPUS" "${opts[@]}" "${args[@]}" | sha256sum | cut -c1-16)
  if [ "$(etat_conteneur "$nom")" = running ] && [ "$(docker inspect -f '{{index .Config.Labels "ia.signature"}}' "$nom")" = "$sig" ]; then
    return 0
  fi
  docker rm -f "$nom" >/dev/null 2>&1 || true
  docker run -d --name "$nom" --restart unless-stopped --cpus "$CPUS" --label "ia.signature=$sig" \
    -p "127.0.0.1:$port:$interne" "${opts[@]}" "$image" "${args[@]}" >/dev/null
}

arreter() { for n in "$@"; do docker rm -f "$n" >/dev/null 2>&1 || true; done; }

# Reglages d'Open WebUI ecrits dans sa base (ses variables d'environnement ne comptent qu'au tout
# premier demarrage), avec son propre code, puis redemarrage pour qu'il les relise.
regler_webui() {
  [ "$IA_WEBUI" = oui ] || return 0
  [ "$(etat_conteneur open-webui)" = running ] || { echo "  Open WebUI n'est pas demarre : reglages appliques a son prochain demarrage (ia-services appliquer)."; return 0; }
  local json memo="$ETAT/webui-services.json"
  # Premier demarrage : Open WebUI cree sa base avant de repondre ; on attend qu'il soit pret
  for _ in $(seq 1 60); do curl -sf -m 3 http://127.0.0.1:3000/health >/dev/null && break; sleep 5; done
  json=$(python3 - "$IA_RAG" "$IA_VOIX" <<EOF
import json, sys
rag, voix = sys.argv[1] == "oui", sys.argv[2] == "oui"
r = {}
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
print(json.dumps(r, sort_keys=True))
EOF
)
  [ -f "$memo" ] && [ "$(cat "$memo")" = "$json" ] && return 0
  if docker exec -i -w /app/backend open-webui python3 - "$json" > /dev/null 2>&1 <<'EOF'
import asyncio, json, os, sys
for f in (os.environ.get("WEBUI_SECRET_KEY_FILE") or ".webui_secret_key", "/app/backend/.webui_secret_key"):
    if not os.environ.get("WEBUI_SECRET_KEY") and os.path.isfile(f):
        os.environ["WEBUI_SECRET_KEY"] = open(f).read().strip()
from open_webui.models.config import Config
reglages = json.loads(sys.argv[1])
async def main():
    # Connexion enregistree vers le moteur (127.0.0.1:8000) : elle passe desormais par le routeur,
    # qui propose aussi le second modele ; les autres connexions de l'utilisateur ne sont pas touchees.
    urls = await Config.get("openai.api_base_urls") or []
    if isinstance(urls, list) and "http://127.0.0.1:8000/v1" in urls:
        await Config.upsert({"openai.api_base_urls": ["http://127.0.0.1:8100/v1" if u == "http://127.0.0.1:8000/v1" else u for u in urls]})
    await Config.upsert(reglages)
    lus = await Config.get_many(*reglages)
    sys.exit(0 if all(lus.get(k) == v for k, v in reglages.items()) else 1)
asyncio.run(main())
EOF
  then
    echo "$json" > "$memo"
    docker restart open-webui >/dev/null
    echo "  Open WebUI regle (documents : $IA_RAG, voix : $IA_VOIX)."
  else
    echo "  ATTENTION : Open WebUI n'a pas pu etre regle automatiquement (version differente ?)."
    echo "  A regler a la main dans Open WebUI, Administration :"
    [ "$IA_RAG" = oui ] && echo "    Documents : moteur OpenAI, URL $ROUTEUR, cle local, modele $EMBEDDINGS ; reranking externe $ROUTEUR/rerank"
    [ "$IA_VOIX" = oui ] && echo "    Audio : OpenAI, URL $ROUTEUR, cle local, dictee $STT, voix $TTS ($VOIX_FR)"
    return 1
  fi
}

appliquer() {
  local ok=0
  if [ "$IA_RAG" = oui ]; then
    echo "Documents : embeddings et reranker (premier demarrage : telechargement d'environ 3,5 Go)"
    mkdir -p "$HUB"
    # Lots limites : le prechauffage reserve de la memoire en proportion (la RAM reste pour le cache KV)
    lancer ia-embeddings 8002 "$IMAGE_TEI" 80 "${ENV_HF[@]}" -v "$HUB:/data" -e HUGGINGFACE_HUB_CACHE=/data -- \
      --model-id "$EMBEDDINGS" --max-batch-tokens 4096 --auto-truncate --served-model-name "$EMBEDDINGS"
    attendre ia-embeddings 8002 1200 || ok=1
    # Demarre apres le premier : deux prechauffages simultanes peuvent manquer de memoire
    lancer ia-reranker 8003 "$IMAGE_TEI" 80 "${ENV_HF[@]}" -v "$HUB:/data" -e HUGGINGFACE_HUB_CACHE=/data -- \
      --model-id "$RERANKER" --max-batch-tokens 8192 --auto-truncate --served-model-name "$RERANKER"
    attendre ia-reranker 8003 1200 || ok=1
  else
    arreter ia-embeddings ia-reranker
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
  regler_webui || ok=1
  [ "$ok" = 0 ] && echo "Services annexes a jour." || echo "Services annexes : voir les messages ci-dessus."
  return "$ok"
}

etat() {
  local e r v
  e=$(etat_conteneur ia-embeddings); r=$(etat_conteneur ia-reranker); v=$(etat_conteneur ia-voix)
  sain 8002 && e=pret; sain 8003 && r=pret; sain 8004 && v=pret
  if [ "${1:-}" = --json ]; then
    printf '{"rag": "%s", "voix": "%s", "embeddings": "%s", "reranker": "%s", "voix_service": "%s", "modeles": {"embeddings": "%s", "reranker": "%s", "dictee": "%s", "lecture": "%s"}}\n' \
      "$IA_RAG" "$IA_VOIX" "$e" "$r" "$v" "$EMBEDDINGS" "$RERANKER" "$STT" "$TTS"
  else
    printf 'Documents (%s) : embeddings %s, reranker %s\nVoix (%s) : %s\n' "$IA_RAG" "$e" "$r" "$IA_VOIX" "$v"
  fi
}

case "${1:-}" in
  appliquer) appliquer ;;
  etat) etat "${2:-}" ;;
  maj)
    docker pull -q "$IMAGE_TEI" >/dev/null
    [ "$IA_VOIX" = oui ] && docker pull -q "$IMAGE_VOIX" >/dev/null
    appliquer ;;
  *) sed -n '2,15p' "$0"; exit 1 ;;
esac
