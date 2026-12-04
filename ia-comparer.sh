#!/usr/bin/env bash
# Compare vLLM et SGLang sur votre machine, avec le modele et le prereglage en service, et garde
# le plus rapide.
#
#   ia-comparer                       critere : vitesse d'une requete seule (un utilisateur)
#   ia-comparer --critere paralleles  critere : debit total avec 16 requetes en parallele (API)
#
# Deroulement : mesure du moteur en service (ia bench), bascule sur l'autre moteur avec le meme
# prereglage (retour automatique s'il ne demarre pas), mesure, puis retour au premier moteur s'il
# etait plus rapide. Plusieurs minutes ; la premiere fois, l'image de SGLang (15 Go) est telechargee.
# Les deux mesures sont gardees dans l'historique (console, onglet Modele & inference).
set -euo pipefail
# shellcheck source=ia-commun.sh
. "${IA_LIB:-/usr/local/lib/ia}/ia-commun.sh"
BIN=${IA_BIN:-/usr/local/bin}
MESURES=${IA_MESURES:-/var/lib/ia/mesures.tsv}
CRITERE=un_flux
[ "${1:-}" = --critere ] && CRITERE=${2:-un_flux}
case "$CRITERE" in un_flux) COL=6 ;; paralleles) COL=7 ;; *) echo "Critere : un_flux ou paralleles." >&2; exit 1 ;; esac
[ "$(id -u)" = 0 ] || [ -n "${IA_VLLM_CONF:-}" ] || { echo "Lancez avec sudo." >&2; exit 1; }

verrou_moteur || { echo "Une autre operation sur le moteur est en cours (reglage, comparaison ou mise a jour)." >&2; exit 1; }
export IA_VERROU_TENU=1   # ia-prereglages / ia-appliquer-vllm, appeles plus bas, ne le reprennent pas
STATION=${IA_STATION_CONF:-$(dirname "$CONF")/station.conf}
if grep -q '^IA_DEUX_MODELES="oui"' "$STATION" 2>/dev/null; then
  echo "Le mode « deux modeles » est actif : desactivez-le avant de comparer (SGLang ne gere ni la bascule ni la seconde carte)." >&2; exit 1
fi
# shellcheck source=/dev/null
. "$CONF"
A=${VLLM_MOTEUR:-vllm}; B=sglang; [ "$A" = sglang ] && B=vllm
nom() { [ "$1" = sglang ] && echo SGLang || echo vLLM; }
DEPOT=$VLLM_MODELE
if [ "$A" = vllm ] && [ -n "${VLLM_LORA:-}" ]; then
  echo "Des adaptateurs LoRA sont servis ($VLLM_LORA) : SGLang ne les sert pas. Retirez-les avant de comparer (ia-lora desactiver)." >&2; exit 1
fi
# Configuration exacte d'origine (reglages fins compris), remise si le premier moteur gagne
ORIGINE=$(mktemp); cp "$CONF" "$ORIGINE"; trap 'rm -f "$ORIGINE" "$ORIGINE.proposee"' EXIT
PREREGLAGE=$("$BIN/ia-prereglages" --json | python3 -c '
import json, sys
inv = json.load(sys.stdin)
m = next((x for x in inv["modeles"] if x["actuel"]), None)
print((m or {}).get("prereglage_actuel") or "equilibre")')
journal "Comparaison sur $DEPOT, prereglage « $PREREGLAGE », critere : $( [ "$CRITERE" = un_flux ] && echo "une requete seule" || echo "16 requetes en parallele")"

mesurer() { # mesurer <moteur> : lance ia bench et affiche la valeur du critere
  "$BIN/ia" bench >&2 || true
  local derniere; derniere=$(tail -1 "$MESURES" 2>/dev/null || true)
  if [ "$(cut -f8 <<< "$derniere")" != "$1" ] && ! { [ "$1" = vllm ] && [ -z "$(cut -f8 <<< "$derniere")" ]; }; then
    echo 0; return
  fi
  cut -f"$COL" <<< "$derniere"
}

journal "1/3 : mesure de $(nom "$A") (en service)"
VA=$(mesurer "$A")
journal "2/3 : bascule sur $(nom "$B") avec le meme prereglage (quelques minutes)"
if ! "$BIN/ia-prereglages" appliquer "$DEPOT" "$PREREGLAGE" "$B"; then
  journal "$(nom "$B") n'a pas demarre avec ce modele : $(nom "$A") est retabli et garde."
  printf '\n%-8s %10s\n%-8s %10s\n' "$(nom "$A")" "$VA tok/s" "$(nom "$B")" "echec"
  exit 1
fi
VB=$(mesurer "$B")
printf '\nResultat (%s) :\n  %-8s %8s tokens/s\n  %-8s %8s tokens/s\n' \
  "$( [ "$CRITERE" = un_flux ] && echo "une requete seule" || echo "16 requetes en parallele")" "$(nom "$A")" "$VA" "$(nom "$B")" "$VB"
if awk -v a="$VA" -v b="$VB" 'BEGIN {exit !(a > b)}'; then
  journal "3/3 : $(nom "$A") est plus rapide : retour a $(nom "$A")"
  cp "$ORIGINE" "$ORIGINE.proposee"
  "$BIN/ia-appliquer-vllm" "$ORIGINE.proposee" || journal "ATTENTION : la configuration d'origine ne redemarre pas (journalctl -u vllm)."
  journal "Garde : $(nom "$A") ($VA tokens/s contre $VB)."
else
  journal "3/3 : $(nom "$B") est plus rapide : il est garde ($VB tokens/s contre $VA)."
fi
