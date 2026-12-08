#!/usr/bin/env bash
# Lance le moteur d'inference (image Docker officielle) avec les reglages de /etc/ia/vllm.conf.
# Appele par le service systemd « vllm » : sudo systemctl restart vllm
#
# Deux moteurs, au choix (VLLM_MOTEUR) : vllm (par defaut) ou sglang. Les memes reglages servent
# aux deux ; seules les options avancees sont propres a chacun (VLLM_ARGS_SUP, SGLANG_ARGS_SUP).
# Dans les deux cas : API compatible OpenAI sur 127.0.0.1:8000, modele servi sous le nom « local »,
# mesures Prometheus sur /metrics, conteneur nomme « vllm » (service, alertes et statistiques inchanges).
set -euo pipefail
# shellcheck source=/dev/null
. "${IA_VLLM_CONF:-/etc/ia/vllm.conf}"
# Second modele (option « deux modeles », service vllm2) : ses reglages s'ajoutent a ceux du principal
# (meme image, memes mises a jour) et le placent sur la seconde carte, port 8001.
# Image et options propres au modele principal (ia-prereglages) : pas transmises au second modele
if [ -n "${IA_VLLM_INSTANCE:-}" ]; then unset VLLM_IMAGE_MODELE VLLM_IMAGE_MODELE_POUR VLLM_MTP_INDEX_PARTAGE; fi
# shellcheck source=/dev/null
[ -n "${IA_VLLM_INSTANCE:-}" ] && . "$IA_VLLM_INSTANCE"
MOTEUR=${VLLM_MOTEUR:-vllm}
CONTENEUR=${VLLM_CONTENEUR:-vllm}
PORT_HOTE=${VLLM_PORT:-8000}
NOM_SERVI=${VLLM_NOM_SERVI:-local}
GPUS=${VLLM_GPUS:-all}   # all, ou device=0 / device=1 en mode deux modeles

# Embeddings et reranker sur les cartes (IA_RAG_GPU=oui dans station.conf, ia-services rag-gpu) :
# le moteur laisse IA_RAG_GPU_GO (3 par defaut) Go de plus par carte (le double avec une seule carte,
# qui porte alors les deux services ; 5 avec Docling sur la seconde carte, ia-services docling-gpu).
# Calcule ici pour suivre tous les modes (deux modeles, images...).
VLLM_GPU_MEM=${VLLM_GPU_MEM:-0.92}
STATION=${IA_STATION_CONF:-/etc/ia/station.conf}
station_val() { sed -n "s/^$1=\"\{0,1\}\([^\"]*\)\"\{0,1\}$/\1/p" "$STATION" 2>/dev/null | tail -1; }
if [ "$(station_val IA_RAG)" != non ] && [ "$(station_val IA_RAG_GPU)" = oui ]; then
  INFO_CARTES=$(nvidia-smi --query-gpu=memory.total --format=csv,noheader,nounits 2>/dev/null || true)
  NB_CARTES=$(printf '%s\n' "$INFO_CARTES" | grep -c '[0-9]' || true)
  MIO=$(printf '%s\n' "$INFO_CARTES" | awk 'NF {v = int($1); if (m == "" || v < m) m = v} END {print m + 0}')
  if [ "$MIO" -gt 0 ]; then
    GO=$(station_val IA_RAG_GPU_GO); case "$GO" in ''|*[!0-9]*) GO=3 ;; esac
    [ "$NB_CARTES" -lt 2 ] && GO=$(( GO * 2 ))
    VLLM_GPU_MEM=$(awk -v u="$VLLM_GPU_MEM" -v g="$GO" -v m="$MIO" \
      'BEGIN {p = int((u - g * 1024 / m) * 100) / 100; if (p < 0.3) p = 0.3; printf "%.2f", p}')
    echo "Documents sur les cartes graphiques : ${GO} Go par carte laisses aux embeddings et au reranker (memoire du moteur : $VLLM_GPU_MEM)." >&2
  fi
fi

ENV_FICHIER=()
[ -f /etc/ia/vllm.env ] && ENV_FICHIER=(--env-file /etc/ia/vllm.env)   # HF_TOKEN eventuel

# Repartition sur les cartes :
#   tp : le modele est coupe en deux (grands modeles) ; les cartes se synchronisent a chaque couche
#   dp : une copie complete par carte (le modele doit tenir dans une carte) : debit total double,
#        aucune synchronisation entre cartes
CARTES=${VLLM_TP:-1}
DP=0; [ "${VLLM_REPARTITION:-tp}" = dp ] && [ "$CARTES" -gt 1 ] && DP=1

# Cache KV etendu a la memoire vive : les blocs de contexte qui ne tiennent plus dans les cartes
# sont gardes en RAM au lieu d'etre recalcules (longues conversations, documents relus, prefixes
# communs). auto = la moitie de la RAM, en laissant toujours 24 Go au systeme.
KV_RAM=${VLLM_KV_RAM:-non}
if [ "$KV_RAM" != non ]; then
  RAM_GO=$(awk '/^MemTotal/ {print int($2 / 1048576)}' /proc/meminfo)
  if [ "$KV_RAM" = auto ]; then
    KV_RAM=$(( RAM_GO / 2 )); [ "$KV_RAM" -gt $(( RAM_GO - 24 )) ] && KV_RAM=$(( RAM_GO - 24 ))
  fi
  [ "$KV_RAM" -lt 4 ] && KV_RAM=non
fi

# Decodage speculatif (resultat identique, generation plus rapide) :
#   dflash : brouillon « par blocs » qui propose plusieurs tokens d'un coup (le plus rapide en 2026)
#   eagle3 : petit modele « brouillon » entraine pour le modele principal (~x1,5 a x2 en solo)
#   mtp    : prediction multi-tokens integree au modele (seulement les modeles qui l'ont)
#   ngram  : recopie de passages du texte fourni (resumes, corrections), sans modele en plus
SPEC=${VLLM_SPECULATIF:-non}; [ "$SPEC" = oui ] && SPEC=ngram   # ancienne valeur « oui »
N=${VLLM_SPEC_TOKENS:-3}
BROUILLON=${VLLM_SPEC_BROUILLON:-}
case "$SPEC" in eagle3|dflash) [ -n "$BROUILLON" ] || SPEC=non ;; esac

OPTS=()
if [ "$MOTEUR" = sglang ]; then
  # ---------------------------------------------------------------- SGLang
  if [ "$DP" = 1 ]; then OPTS+=(--tp-size 1 --dp-size "$CARTES"); else OPTS+=(--tp-size "$CARTES"); fi
  # SGLang reserve d'avance poids + cache (fraction « statique ») ; les activations viennent en plus
  OPTS+=(--mem-fraction-static "$(awk -v g="${VLLM_GPU_MEM:-0.92}" 'BEGIN {printf "%.2f", g - 0.04}')")
  [ "${VLLM_KV_DTYPE:-auto}" = fp8 ] && OPTS+=(--kv-cache-dtype fp8_e4m3)
  [ -n "${VLLM_MAX_SEQS:-}" ] && OPTS+=(--max-running-requests "$VLLM_MAX_SEQS")
  [ -n "${VLLM_MAX_BATCH_TOKENS:-}" ] && OPTS+=(--chunked-prefill-size "$VLLM_MAX_BATCH_TOKENS")
  case "$SPEC" in
    dflash) OPTS+=(--speculative-algorithm DFLASH --speculative-draft-model-path "$BROUILLON" --speculative-num-draft-tokens $((N + 1))) ;;
    eagle3) OPTS+=(--speculative-algorithm EAGLE3 --speculative-draft-model-path "$BROUILLON" --speculative-num-steps "$N"
                   --speculative-eagle-topk 1 --speculative-num-draft-tokens $((N + 1))) ;;
    mtp)    OPTS+=(--speculative-algorithm NEXTN --speculative-num-steps "$N" --speculative-eagle-topk 1
                   --speculative-num-draft-tokens $((N + 1))) ;;
    ngram)  OPTS+=(--speculative-algorithm NGRAM --speculative-num-draft-tokens $((N + 1))) ;;
  esac
  # Cache hierarchique : la memoire vive prolonge le cache de prefixes (taille par carte en Go)
  [ "$KV_RAM" != non ] && OPTS+=(--enable-hierarchical-cache --hicache-size $(( KV_RAM / CARTES )))
  # shellcheck disable=SC2086  # SGLANG_ARGS_SUP contient plusieurs options
  exec docker run --rm --name "$CONTENEUR" --gpus "$GPUS" --ipc=host \
    --ulimit memlock=-1 --ulimit stack=67108864 \
    -p "127.0.0.1:$PORT_HOTE:8000" \
    -e NCCL_P2P_DISABLE=1 \
    "${ENV_FICHIER[@]}" \
    -v /opt/ia/huggingface:/root/.cache/huggingface \
    -v /opt/ia/cache/sglang:/root/.cache/sglang \
    -v /opt/ia/cache/flashinfer:/root/.cache/flashinfer \
    -v /opt/ia/cache/triton:/root/.triton \
    --entrypoint python3 "${SGLANG_IMAGE:-lmsysorg/sglang:v0.5.23-cu130}" -m sglang.launch_server \
    --model-path "$VLLM_MODELE" \
    --host 0.0.0.0 --port 8000 \
    --served-model-name "$NOM_SERVI" \
    --context-length "$VLLM_MAX_LEN" \
    --enable-metrics \
    --disable-custom-all-reduce \
    "${OPTS[@]}" \
    ${SGLANG_ARGS_SUP:-}
fi

# ---------------------------------------------------------------- vLLM
if [ "$DP" = 1 ]; then OPTS+=(--tensor-parallel-size 1 --data-parallel-size "$CARTES"); else OPTS+=(--tensor-parallel-size "$CARTES"); fi
# Cache KV en FP8 : moitie moins de memoire par token (contextes plus longs, plus de
# requetes simultanees), au prix d'une tres legere perte de precision.
[ "${VLLM_KV_DTYPE:-auto}" != auto ] && OPTS+=(--kv-cache-dtype "$VLLM_KV_DTYPE")
[ -n "${VLLM_MAX_SEQS:-}" ] && OPTS+=(--max-num-seqs "$VLLM_MAX_SEQS")
[ -n "${VLLM_MAX_BATCH_TOKENS:-}" ] && OPTS+=(--max-num-batched-tokens "$VLLM_MAX_BATCH_TOKENS")
case "$SPEC" in
  ngram)  OPTS+=(--speculative-config "{\"method\":\"ngram\",\"num_speculative_tokens\":$N,\"prompt_lookup_max\":4}") ;;
  eagle3|dflash) OPTS+=(--speculative-config "{\"method\":\"$SPEC\",\"model\":\"$BROUILLON\",\"num_speculative_tokens\":$N}") ;;
  mtp)    # Qwen 4 : l'index de l'attention creuse est partage entre les etapes MTP (recette vLLM)
          PARTAGE=""
          [ "${VLLM_MTP_INDEX_PARTAGE:-}" = oui ] && { [ -z "${VLLM_IMAGE_MODELE_POUR:-}" ] || [ "$VLLM_IMAGE_MODELE_POUR" = "$VLLM_MODELE" ]; } \
            && PARTAGE=',"index_share_for_mtp_iteration":true'
          OPTS+=(--speculative-config "{\"method\":\"mtp\",\"num_speculative_tokens\":$N$PARTAGE}") ;;
esac
# Ordonnancement asynchrone : actif par defaut depuis vLLM 0.14 ; « non » le coupe
[ "${VLLM_ASYNC:-auto}" = non ] && OPTS+=(--no-async-scheduling)
# Mode veille (option « deux modeles », bascule) : les deux modeles occupent toutes les cartes, un seul
# est eveille ; l'autre garde ses poids en memoire vive et se reveille en quelques secondes (le routeur
# s'en charge selon le modele demande). Avant de demarrer, cette instance endort l'autre pour avoir
# toute la memoire des cartes.
VEILLE_ENV=()
if [ "${VLLM_VEILLE:-non}" = oui ]; then
  OPTS+=(--enable-sleep-mode)
  VEILLE_ENV=(-e VLLM_SERVER_DEV_MODE=1)
  AUTRE=8001; [ "$PORT_HOTE" = 8001 ] && AUTRE=8000
  # Le second modele suit chaque redemarrage du principal (PartOf) et demarrerait en meme temps que lui :
  # il attend que le principal reponde (ou s'arrete) pour l'endormir, sinon les deux chargeraient
  # leurs poids sur les memes cartes
  if [ -n "${IA_VLLM_INSTANCE:-}" ]; then
    # (au plus 1 h ; le conteneur du principal peut mettre quelques secondes a apparaitre)
    for i in $(seq 1 720); do
      curl -sf -m 5 "http://127.0.0.1:$AUTRE/health" >/dev/null 2>&1 && break
      [ "$i" -gt 12 ] && [ "$(docker inspect -f '{{.State.Running}}' vllm 2>/dev/null)" != true ] && break
      sleep 5
    done
  fi
  if curl -sf -m 5 "http://127.0.0.1:$AUTRE/is_sleeping" 2>/dev/null | grep -q '"is_sleeping": *false'; then
    curl -sf -m 180 -X POST "http://127.0.0.1:$AUTRE/sleep?level=1" >/dev/null 2>&1 || true
  fi
fi
# Taille en Go : totale pour un modele coupe ; avec une copie par carte, chaque copie a sa part.
if [ "$KV_RAM" != non ]; then
  COPIES=1; [ "$DP" = 1 ] && COPIES=$CARTES
  [ $(( KV_RAM / COPIES )) -ge 4 ] && OPTS+=(--kv-offloading-size $(( KV_RAM / COPIES )) --kv-offloading-backend native)
fi

# Adaptateurs LoRA (ia-lora) : servis a cote du modele, chacun sous son nom (model: "<nom>"), sans
# second chargement du modele. Modele principal seulement ; un adaptateur absent est ignore.
LORA_VOL=()
if [ -z "${IA_VLLM_INSTANCE:-}" ] && [ -n "${VLLM_LORA:-}" ] && [ "${VLLM_LORA_MODELE:-$VLLM_MODELE}" != "$VLLM_MODELE" ]; then
  # Un adaptateur ne sert qu'au modele sur lequel il a ete entraine : apres un changement de modele, ignore
  echo "Adaptateurs LoRA ignores : entraines pour $VLLM_LORA_MODELE (reactivez-les avec ce modele : ia-lora)." >&2
elif [ -z "${IA_VLLM_INSTANCE:-}" ] && [ -n "${VLLM_LORA:-}" ]; then
  MODULES=()
  IFS=, read -ra NOMS_LORA <<< "$VLLM_LORA"
  for n in "${NOMS_LORA[@]}"; do
    [ -f "/opt/ia/lora/adaptateurs/$n/adapter_config.json" ] && MODULES+=("$n=/lora/$n")
  done
  if [ "${#MODULES[@]}" -gt 0 ]; then
    LORA_VOL=(-v /opt/ia/lora/adaptateurs:/lora:ro)
    OPTS+=(--enable-lora --max-lora-rank "${VLLM_LORA_RANG:-64}" --max-loras "${#MODULES[@]}" --lora-modules "${MODULES[@]}")
  fi
fi

# Image : celle de vLLM (VLLM_IMAGE, mises a jour par ia-maj-vllm), sauf pour un modele qui demande
# une image publiee pour lui (VLLM_IMAGE_MODELE, fixe par ia-prereglages ; ex. vllm/vllm-openai:qwen4).
IMAGE=$VLLM_IMAGE
# VLLM_IMAGE_MODELE_POUR vide : reglage ecrit avant l'ajout de cette cle, on le suit comme avant
POUR_CE_MODELE=non
[ -z "${VLLM_IMAGE_MODELE_POUR:-}" ] || [ "$VLLM_IMAGE_MODELE_POUR" = "$VLLM_MODELE" ] && POUR_CE_MODELE=oui
if [ -n "${VLLM_IMAGE_MODELE:-}" ] && [ "$POUR_CE_MODELE" = oui ]; then
  IMAGE=$VLLM_IMAGE_MODELE
  echo "Image propre au modele : $IMAGE (au lieu de $VLLM_IMAGE)." >&2
elif [ -n "${VLLM_IMAGE_MODELE:-}" ]; then
  echo "Image $VLLM_IMAGE_MODELE ignoree : prevue pour ${VLLM_IMAGE_MODELE_POUR:-un autre modele}, pas pour $VLLM_MODELE." >&2
fi

# NCCL_P2P_DISABLE=1 et --disable-custom-all-reduce : les RTX 5090 (cartes grand public)
# n'ont ni NVLink ni acces direct d'une carte a l'autre ; les echanges passent par la
# memoire de l'ordinateur. Sans ces reglages, le demarrage peut rester bloque.
# shellcheck disable=SC2086  # VLLM_ARGS_SUP contient plusieurs options
# --ulimit : memoire verrouillable illimitee (tampons « pinned » de CUDA et NCCL), pile large.
# Caches persistants : la compilation torch.compile / Triton / FlashInfer
# ne sont refaits qu'au changement de modele ou de version -> redemarrages bien plus rapides.
exec docker run --rm --name "$CONTENEUR" --gpus "$GPUS" --ipc=host \
  --ulimit memlock=-1 --ulimit stack=67108864 \
  -p "127.0.0.1:$PORT_HOTE:8000" \
  -e NCCL_P2P_DISABLE=1 \
  "${ENV_FICHIER[@]}" "${VEILLE_ENV[@]}" \
  -v /opt/ia/huggingface:/root/.cache/huggingface \
  -v /opt/ia/cache/vllm:/root/.cache/vllm \
  -v /opt/ia/cache/flashinfer:/root/.cache/flashinfer \
  -v /opt/ia/cache/triton:/root/.triton \
  "${LORA_VOL[@]}" \
  --entrypoint vllm "$IMAGE" serve "$VLLM_MODELE" \
  --host 0.0.0.0 --port 8000 \
  --served-model-name "$NOM_SERVI" \
  --max-model-len "$VLLM_MAX_LEN" \
  --gpu-memory-utilization "$VLLM_GPU_MEM" \
  --enable-prefix-caching \
  --disable-custom-all-reduce \
  "${OPTS[@]}" \
  ${VLLM_ARGS_SUP:-}
