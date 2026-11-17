#!/usr/bin/env bash
# Lance vLLM (image Docker officielle) avec les reglages de /etc/ia/vllm.conf.
# Appele par le service systemd « vllm » : sudo systemctl restart vllm
set -euo pipefail
# shellcheck source=/dev/null
. "${IA_VLLM_CONF:-/etc/ia/vllm.conf}"

ENV_FICHIER=()
[ -f /etc/ia/vllm.env ] && ENV_FICHIER=(--env-file /etc/ia/vllm.env)   # HF_TOKEN eventuel

# Reglages de performance optionnels (console web, onglet « Modele & inference »)
OPTS=()
# Cache KV en FP8 : moitie moins de memoire par token (contextes plus longs, plus de
# requetes simultanees), au prix d'une tres legere perte de precision.
[ "${VLLM_KV_DTYPE:-auto}" != auto ] && OPTS+=(--kv-cache-dtype "$VLLM_KV_DTYPE")
[ -n "${VLLM_MAX_SEQS:-}" ] && OPTS+=(--max-num-seqs "$VLLM_MAX_SEQS")
[ -n "${VLLM_MAX_BATCH_TOKENS:-}" ] && OPTS+=(--max-num-batched-tokens "$VLLM_MAX_BATCH_TOKENS")
# Decodage speculatif (resultat identique, generation plus rapide) :
#   ngram  : recopie de passages du texte fourni (resumes, corrections), sans modele en plus
#   eagle3 : petit modele « brouillon » entraine pour le modele principal (~x1,5 a x2 en solo)
#   mtp    : prediction multi-tokens integree au modele (seulement les modeles qui l'ont)
SPEC=${VLLM_SPECULATIF:-non}; [ "$SPEC" = oui ] && SPEC=ngram   # ancienne valeur « oui »
N=${VLLM_SPEC_TOKENS:-3}
case "$SPEC" in
  ngram)  OPTS+=(--speculative-config "{\"method\":\"ngram\",\"num_speculative_tokens\":$N,\"prompt_lookup_max\":4}") ;;
  eagle3) [ -n "${VLLM_SPEC_BROUILLON:-}" ] && \
          OPTS+=(--speculative-config "{\"method\":\"eagle3\",\"model\":\"$VLLM_SPEC_BROUILLON\",\"num_speculative_tokens\":$N}") ;;
  mtp)    OPTS+=(--speculative-config "{\"method\":\"mtp\",\"num_speculative_tokens\":$N}") ;;
esac
# Ordonnancement asynchrone : actif par defaut depuis vLLM 0.14 ; « non » le coupe
[ "${VLLM_ASYNC:-auto}" = non ] && OPTS+=(--no-async-scheduling)

# Repartition sur les cartes :
#   tp : le modele est coupe en deux (grands modeles) ; les cartes se synchronisent a chaque couche
#   dp : une copie complete par carte (le modele doit tenir dans une carte) : debit total double,
#        aucune synchronisation entre cartes
CARTES=${VLLM_TP:-1}
if [ "${VLLM_REPARTITION:-tp}" = dp ] && [ "$CARTES" -gt 1 ]; then
  REPARTITION=(--tensor-parallel-size 1 --data-parallel-size "$CARTES")
else
  REPARTITION=(--tensor-parallel-size "$CARTES")
fi

# NCCL_P2P_DISABLE=1 et --disable-custom-all-reduce : les RTX 5090 (cartes grand public)
# n'ont ni NVLink ni acces direct d'une carte a l'autre ; les echanges passent par la
# memoire de l'ordinateur. Sans ces reglages, le demarrage peut rester bloque.
# shellcheck disable=SC2086  # VLLM_ARGS_SUP contient plusieurs options
# --ulimit : memoire verrouillable illimitee (tampons « pinned » de CUDA et NCCL), pile large.
# Caches persistants : la compilation torch.compile / Triton / FlashInfer
# ne sont refaits qu'au changement de modele ou de version -> redemarrages bien plus rapides.
exec docker run --rm --name vllm --gpus all --ipc=host \
  --ulimit memlock=-1 --ulimit stack=67108864 \
  -p 127.0.0.1:8000:8000 \
  -e NCCL_P2P_DISABLE=1 \
  "${ENV_FICHIER[@]}" \
  -v /opt/ia/huggingface:/root/.cache/huggingface \
  -v /opt/ia/cache/vllm:/root/.cache/vllm \
  -v /opt/ia/cache/flashinfer:/root/.cache/flashinfer \
  -v /opt/ia/cache/triton:/root/.triton \
  --entrypoint vllm "$VLLM_IMAGE" serve "$VLLM_MODELE" \
  --host 0.0.0.0 --port 8000 \
  --served-model-name local \
  "${REPARTITION[@]}" \
  --max-model-len "$VLLM_MAX_LEN" \
  --gpu-memory-utilization "$VLLM_GPU_MEM" \
  --enable-prefix-caching \
  --disable-custom-all-reduce \
  "${OPTS[@]}" \
  $VLLM_ARGS_SUP
