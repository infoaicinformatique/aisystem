#!/usr/bin/env bash
# Choisit le modele servi par vLLM.
#
#   ia-modele                         liste les profils et le modele actuel
#   ia-modele <profil>                rapide | equilibre | equilibre-4bits | qualite | code
#   ia-modele <depot HF> [contexte] [options vLLM...]
#                                     n'importe quel modele de huggingface.co
#   ia-modele --liste-brute           profils au format machine (utilise par la console web)
#
# Profils prevus pour 2 x RTX 5090 (64 Go de memoire graphique au total).
set -euo pipefail
CONF=${IA_VLLM_CONF:-/etc/ia/vllm.conf}

# profil|depot Hugging Face|contexte|cache KV|options vLLM|brouillon|tient sur une carte|description|decodage speculatif
# Tous les depots ont ete verifies sur huggingface.co (publics, sans restriction d'acces, novembre 2026).
# Les options de SGLang et les reglages fins par moteur : ia-prereglages (calcules d'apres le modele).
PROFILS="rapide|nvidia/Qwen3.6-35B-A3B-NVFP4|32768|auto|--reasoning-parser qwen3 --enable-auto-tool-choice --tool-call-parser qwen3_xml --quantization modelopt --kernel-config.enable_flashinfer_autotune=false|incoai/Qwen3.6-35B-A3B-DFlash2|oui|Qwen 3.6 MoE 35B (3B actifs) en 4 bits natif : très rapide, tient sur une carte|dflash
equilibre|Qwen/Qwen3.8-27B-FP8|32768|auto|--reasoning-parser qwen3 --enable-auto-tool-choice --tool-call-parser qwen3_xml|incoai/Qwen3.8-27B-DFlash2|non|Qwen 3.8 27B en FP8 (2026) : la meilleure qualité pour 2 cartes, accéléré par DFlash (par défaut)|dflash
equilibre-4bits|nvidia/Qwen3.8-27B-NVFP4|32768|auto|--reasoning-parser qwen3 --enable-auto-tool-choice --tool-call-parser qwen3_xml --quantization modelopt --kernel-config.enable_flashinfer_autotune=false|incoai/Qwen3.8-27B-DFlash2|oui|Qwen 3.8 27B en 4 bits natif RTX 50xx : plus rapide, tient sur une carte (une copie par carte)|dflash
qualite|nvidia/Gemma-4-31B-IT-NVFP4|32768|auto|--reasoning-parser gemma4 --enable-auto-tool-choice --tool-call-parser gemma4 --quantization modelopt --kernel-config.enable_flashinfer_autotune=false||non|Gemma 4 31B de Google : multilingue, comprend les images|non
code|Qwen/Qwen3-Coder-30B-A3B-Instruct-FP8|65536|auto|--enable-auto-tool-choice --tool-call-parser qwen3_coder||non|Qwen3 Coder 30B : programmation et agents (appels d'outils)|non"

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
  while IFS='|' read -r nom depot ctx _ _ _ _ desc _; do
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
  IFS='|' read -r _ depot ctx kv opts brouillon _ _ spec <<< "$ligne"
elif [[ "$1" == */* ]]; then
  depot=$1; ctx=${2:-32768}; kv=auto; brouillon=""; spec=non; shift; [ $# -gt 0 ] && shift; opts="$*"
else
  echo "Profil inconnu : $1 (profils : rapide, equilibre, equilibre-4bits, qualite, code)" >&2; exit 1
fi

# Le mode « deux modeles » et la place « carte » des images reduisent le modele a une carte : ces profils,
# calcules pour deux cartes, n'y tiendraient pas
STATION=$(dirname "$CONF")/station.conf
if grep -q '^IA_DEUX_MODELES="oui"' "$STATION" 2>/dev/null || grep -q '^VLLM_IMAGES_AVANT="[^"]' "$CONF"; then
  echo "Le modele n'a qu'une carte (deux modeles ou images actifs) : choisissez-le dans la console (ia-prereglages), qui en tient compte." >&2
  exit 1
fi
# La nouvelle configuration est preparee a part, puis appliquee avec verification (ancienne remise si echec)
REEL=$CONF
if [ -z "${IA_VLLM_CONF:-}" ] && systemctl is-enabled vllm >/dev/null 2>&1; then
  CONF=$(mktemp /tmp/vllm-modele-XXXXXX.conf); cat "$REEL" > "$CONF"
fi
fixer VLLM_MODELE "$depot"
# Reglages fins du modele precedent (repartition, lots, adaptateurs LoRA) : remis aux valeurs sures
fixer VLLM_REPARTITION tp
fixer VLLM_MAX_SEQS ""
fixer VLLM_MAX_BATCH_TOKENS ""
fixer VLLM_LORA ""
fixer VLLM_LORA_MODELE ""
fixer VLLM_MAX_LEN "$ctx"
fixer VLLM_KV_DTYPE "$kv"
fixer VLLM_ARGS_SUP "$opts"
# Reglages propres a un modele ecrits par ia-prereglages (image vLLM, MTP de Qwen 4) : remis a zero
fixer VLLM_IMAGE_MODELE ""
fixer VLLM_IMAGE_MODELE_POUR ""
fixer VLLM_MTP_INDEX_PARTAGE ""
# Le decodage speculatif (DFlash, EAGLE-3) depend du modele : il suit le profil.
# Un profil choisi revient au moteur vLLM (les reglages SGLang : ia-prereglages ou la console).
fixer VLLM_MOTEUR vllm
fixer VLLM_SPEC_BROUILLON "$brouillon"
fixer VLLM_SPECULATIF "${spec:-non}"
case "${spec:-non}" in dflash) fixer VLLM_SPEC_TOKENS 7 ;; *) fixer VLLM_SPEC_TOKENS 3 ;; esac
echo "Modele : $depot (contexte $ctx tokens, cache KV $kv)"
if [ "$CONF" != "$REEL" ]; then
  echo "vLLM redemarre et se verifie. Premier lancement d'un modele : telechargement puis chargement (plusieurs minutes)."
  echo "Suivi : journalctl -u vllm -f      Etat : ia statut"
  exec /usr/local/bin/ia-appliquer-vllm "$CONF"
fi
