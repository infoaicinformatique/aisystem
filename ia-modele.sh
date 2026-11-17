#!/usr/bin/env bash
# Choisit le modele servi par vLLM.
#
#   ia-modele                         liste les profils et le modele actuel
#   ia-modele <profil>                rapide | equilibre | qualite
#   ia-modele <depot HF> [contexte] [options vLLM...]
#                                     n'importe quel modele de huggingface.co
#   ia-modele --liste-brute           profils au format machine (utilise par la console web)
#
# Profils prevus pour 2 x RTX 5090 (64 Go de memoire graphique au total).
set -euo pipefail
CONF=${IA_VLLM_CONF:-/etc/ia/vllm.conf}

# profil|depot Hugging Face|contexte|cache KV|options vLLM|brouillon EAGLE-3|tient sur une carte|description
# Tous les depots ont ete verifies sur huggingface.co (publics, sans restriction d'acces).
PROFILS="rapide|Qwen/Qwen3-30B-A3B-FP8|32768|auto|--reasoning-parser qwen3||non|MoE 30B (3B actifs) en FP8 : très rapide, idéal pour beaucoup de requêtes en parallèle
rapide-4bits|RedHatAI/Qwen3-30B-A3B-Instruct-2507-quantized.w4a16|32768|auto||RedHatAI/Qwen3-30B-A3B-Instruct-2507-speculator.eagle3|oui|MoE 30B (version 2507) en 4 bits, environ 17 Go : tient sur une carte, idéal en « une copie par carte » ; sans mode réflexion
equilibre|Qwen/Qwen3-32B-FP8|32768|auto|--reasoning-parser qwen3|RedHatAI/Qwen3-32B-speculator.eagle3|non|32B en FP8 : bon compromis qualité / vitesse (par défaut)
equilibre-4bits|RedHatAI/Qwen3-32B-quantized.w4a16|32768|fp8|--reasoning-parser qwen3|RedHatAI/Qwen3-32B-speculator.eagle3|serre|32B en 4 bits, environ 19 Go : plus rapide que le FP8, légère perte de qualité ; tient de justesse sur une carte
equilibre-nvfp4|RedHatAI/Qwen3-32B-NVFP4|32768|fp8|--reasoning-parser qwen3|RedHatAI/Qwen3-32B-speculator.eagle3|serre|32B au format 4 bits natif des RTX 50xx (expérimental : à valider avec la mesure des performances)
qualite|Qwen/Qwen2.5-72B-Instruct-AWQ|32768|fp8|||non|72B quantifié 4 bits : meilleure qualité, plus lent (cache KV FP8 obligatoire pour tenir 32k)"

fixer() {
  local tmp; tmp=$(mktemp)
  awk -v k="$1" -v v="$2" 'BEGIN{f=0} $0 ~ "^"k"=" {print k"=\""v"\""; f=1; next} {print} END{if(!f) print k"=\""v"\""}' \
    "$CONF" > "$tmp" && cat "$tmp" > "$CONF" && rm -f "$tmp"
}

if [ "${1:-}" = --liste-brute ]; then echo "$PROFILS"; exit 0; fi

if [ $# -eq 0 ]; then
  # shellcheck source=/dev/null
  [ -f "$CONF" ] && . "$CONF"
  echo "Modele actuel : ${VLLM_MODELE:-aucun} (contexte ${VLLM_MAX_LEN:-?}, cache KV ${VLLM_KV_DTYPE:-auto}, image ${VLLM_IMAGE:-?})"
  echo
  echo "Profils :"
  while IFS='|' read -r nom depot ctx _ _ _ _ desc; do
    printf '  %-10s %-32s %6s tokens  %s\n' "$nom" "$depot" "$ctx" "$desc"
  done <<< "$PROFILS"
  echo
  echo "Usage : sudo ia-modele <profil>   ou   sudo ia-modele <depot HF> [contexte] [options vLLM]"
  echo "Plus simple : la console web, onglet « Modele & inference »."
  echo "Reglages calcules pour les modeles deja telecharges : ia-prereglages"
  exit 0
fi

[ "$(id -u)" = 0 ] || [ -n "${IA_VLLM_CONF:-}" ] || { echo "Lancez avec sudo." >&2; exit 1; }
[ -f "$CONF" ] || { echo "$CONF introuvable : lancez d'abord install.sh" >&2; exit 1; }

ligne=$(grep -E "^$1\|" <<< "$PROFILS" || true)
if [ -n "$ligne" ]; then
  IFS='|' read -r _ depot ctx kv opts brouillon _ _ <<< "$ligne"
elif [[ "$1" == */* ]]; then
  depot=$1; ctx=${2:-32768}; kv=auto; brouillon=""; shift; [ $# -gt 0 ] && shift; opts="$*"
else
  echo "Profil inconnu : $1 (profils : rapide, equilibre, qualite)" >&2; exit 1
fi

fixer VLLM_MODELE "$depot"
fixer VLLM_MAX_LEN "$ctx"
fixer VLLM_KV_DTYPE "$kv"
fixer VLLM_ARGS_SUP "$opts"
# Le modele brouillon EAGLE-3 est propre a chaque modele : il suit le profil
fixer VLLM_SPEC_BROUILLON "$brouillon"
if [ -z "$brouillon" ] && grep -q '^VLLM_SPECULATIF="eagle3"' "$CONF"; then
  fixer VLLM_SPECULATIF non; echo "EAGLE-3 desactive : pas de modele brouillon connu pour ce modele."
fi
echo "Modele : $depot (contexte $ctx tokens, cache KV $kv)"
if [ -z "${IA_VLLM_CONF:-}" ] && systemctl is-enabled vllm >/dev/null 2>&1; then
  systemctl restart vllm
  echo "vLLM redemarre. Premier lancement d'un modele : telechargement puis chargement (plusieurs minutes)."
  echo "Suivi : journalctl -u vllm -f      Etat : ia statut"
fi
