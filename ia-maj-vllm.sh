#!/usr/bin/env bash
# Met vLLM a jour quand une nouvelle version stable parait sur github.com/vllm-project/vllm.
# Lance chaque nuit par ia-maj-vllm.timer.
#
#   ia-maj-vllm              verifie, installe et teste la nouvelle version si besoin
#   ia-maj-vllm --verifier   indique seulement s'il existe une nouvelle version
#   ia-maj-vllm --forcer     ignore le delai de recul, l'activite en cours et les versions rejetees
#   ia-maj-vllm --retour     revient a la version precedente
#
# Securites :
#   - seules les versions stables sont suivies (pas les pre-versions) ;
#   - une version n'est installee qu'apres VLLM_MAJ_DELAI_JOURS jours de recul ;
#   - la mise a jour est reportee si des requetes sont en cours ;
#   - la nouvelle version doit charger le modele ET repondre a une question test,
#     sinon retour automatique a l'ancienne, et la version est mise sur liste noire ;
#   - controle apres coup (VLLM_MAJ_CONTROLE=oui) : debit (1 flux, 8 en parallele) et questions a
#     reponse connue, mesures avant et apres ; plus lente de VLLM_MAJ_TOLERANCE % (10 par defaut)
#     ou moins juste : retour a l'ancienne version et liste noire.
set -euo pipefail
# shellcheck source=ia-commun.sh
. "${IA_LIB:-/usr/local/lib/ia}/ia-commun.sh"
DOSSIER=${IA_ETAT_DIR:-/var/lib/ia}
ETAT=$DOSSIER/maj-vllm.etat
REJETS=$DOSSIER/vllm-rejetees
API=${IA_GITHUB_API:-https://api.github.com}/repos/vllm-project/vllm/releases/latest
DEPOT_IMAGE=vllm/vllm-openai
MODE=${1:-}

mkdir -p "$DOSSIER"
# shellcheck source=/dev/null
. "$CONF"
VLLM_MAJ_AUTO=${VLLM_MAJ_AUTO:-oui}
VLLM_MAJ_DELAI_JOURS=${VLLM_MAJ_DELAI_JOURS:-2}
VLLM_MAJ_CONTROLE=${VLLM_MAJ_CONTROLE:-oui}
VLLM_MAJ_TOLERANCE=${VLLM_MAJ_TOLERANCE:-10}

etat() { echo "$(date '+%F %H:%M') : $*" > "$ETAT"; journal "$*"; }
basculer() { fixer VLLM_IMAGE "$1"; redemarrer_et_verifier; }   # basculer <image>

ACTUELLE=${VLLM_IMAGE##*:}

if [ "$MODE" != --verifier ] && ! verrou_moteur; then
  etat "réglage automatique ou comparaison en cours : mise à jour de vLLM reportée"; exit 0
fi

# SGLang en service : la nouvelle version de vLLM ne pourrait pas etre testee avec le modele
if [ "${VLLM_MOTEUR:-vllm}" = sglang ] && [ "$MODE" != --verifier ]; then
  etat "SGLang en service : mise a jour de vLLM reportee (elle reprend quand vLLM est de nouveau le moteur)"; exit 0
fi

if [ "$MODE" = --retour ]; then
  [ -n "${VLLM_IMAGE_PRECEDENTE:-}" ] || { echo "Aucune version precedente enregistree." >&2; exit 1; }
  journal "Retour manuel de $ACTUELLE a ${VLLM_IMAGE_PRECEDENTE##*:}"
  fixer VLLM_IMAGE_PRECEDENTE "$VLLM_IMAGE"
  if basculer "$VLLM_IMAGE_PRECEDENTE"; then etat "retour manuel a ${VLLM_IMAGE_PRECEDENTE##*:} reussi"
  else etat "retour manuel a ${VLLM_IMAGE_PRECEDENTE##*:} : vLLM ne repond pas"; exit 1; fi
  exit 0
fi

if [ "$VLLM_MAJ_AUTO" != oui ] && [ -z "$MODE" ]; then
  journal "Mise a jour automatique desactivee (VLLM_MAJ_AUTO=$VLLM_MAJ_AUTO dans $CONF)"; exit 0
fi

# ---- Derniere version stable publiee sur GitHub
if ! JSON=$(curl -fsSL -m 30 --retry 3 -H 'Accept: application/vnd.github+json' "$API"); then
  etat "GitHub injoignable, version actuelle $ACTUELLE conservee"; exit 0
fi
TAG=$(jq -r '.tag_name // empty' <<< "$JSON")
PUBLIEE=$(jq -r '.published_at // empty' <<< "$JSON")
if ! [[ "$TAG" =~ ^v[0-9]+\.[0-9]+ ]] || [ "$(jq -r '.prerelease' <<< "$JSON")" = true ]; then
  etat "reponse GitHub inattendue (tag « $TAG »), rien n'est change"; exit 0
fi

PLUS_RECENTE=$(printf '%s\n%s\n' "$ACTUELLE" "$TAG" | sort -V | tail -1)
if [ "$TAG" = "$ACTUELLE" ] || [ "$PLUS_RECENTE" = "$ACTUELLE" ]; then
  etat "à jour ($ACTUELLE)"; exit 0
fi
if [ "$MODE" = --verifier ]; then
  echo "Nouvelle version disponible : $TAG (installee : $ACTUELLE, parue le ${PUBLIEE%%T*})"; exit 0
fi
if [ "$MODE" != --forcer ] && [ -f "$REJETS" ] && grep -qxF "$TAG" "$REJETS"; then
  etat "$TAG a echoue au test precedemment, on reste en $ACTUELLE"; exit 0
fi

AGE_JOURS=$(( ( $(date +%s) - $(date -d "$PUBLIEE" +%s) ) / 86400 ))
if [ "$MODE" != --forcer ] && [ "$AGE_JOURS" -lt "$VLLM_MAJ_DELAI_JOURS" ]; then
  etat "$TAG parue il y a $AGE_JOURS j : installation apres $VLLM_MAJ_DELAI_JOURS j de recul (actuelle $ACTUELLE)"; exit 0
fi

EN_COURS=$(curl -sf -m 5 "$VLLM_URL/metrics" 2>/dev/null \
  | awk '/^vllm:num_requests_running/ {s += $NF} END {printf "%d", s}' || echo 0)
if [ "$MODE" != --forcer ] && [ "${EN_COURS:-0}" -gt 0 ]; then
  etat "mise à jour vers $TAG reportée : $EN_COURS requête(s) en cours"; exit 0
fi

# ---- Telechargement de l'image correspondante (elle peut paraitre quelques heures apres la version)
if ! docker pull -q "$DEPOT_IMAGE:$TAG" >/dev/null; then
  etat "image $DEPOT_IMAGE:$TAG pas encore disponible, nouvel essai a la prochaine verification"; exit 0
fi

ANCIENNE=$VLLM_IMAGE
AVANT=""; APRES=""; RAISON=""
if [ "$VLLM_MAJ_CONTROLE" = oui ] && curl -sf -m 5 "$VLLM_URL/health" >/dev/null; then
  journal "Mesure de la version actuelle ($ACTUELLE) avant la bascule"
  AVANT=$(controle_moteur || true)
  journal "Avant : $(resume_controle "$AVANT")"
fi
journal "Bascule de $ACTUELLE vers $TAG (vLLM indisponible quelques minutes ; « ia » passe par le cloud entre-temps)"
OK=0
if basculer "$DEPOT_IMAGE:$TAG"; then
  OK=1
  if [ -n "$AVANT" ]; then
    APRES=$(controle_moteur || true)
    journal "Après : $(resume_controle "$APRES")"
    if ! RAISON=$(comparer_controles "$AVANT" "$APRES" "$VLLM_MAJ_TOLERANCE"); then OK=0; fi
  fi
fi
if [ "$OK" = 1 ]; then
  fixer VLLM_IMAGE_PRECEDENTE "$ANCIENNE"
  etat "mise à jour réussie : $ACTUELLE -> $TAG${APRES:+ ($(resume_controle "$APRES"))}"
  webhook maj.terminee "vLLM mis à jour" "vLLM $ACTUELLE -> $TAG : modèle rechargé et testé${APRES:+ ; $(resume_controle "$APRES")}." retour
  # Garde seulement la version actuelle et la precedente (pour --retour)
  docker images --format '{{.Repository}}:{{.Tag}}' "$DEPOT_IMAGE" \
    | grep -vxF -e "$DEPOT_IMAGE:$TAG" -e "$ANCIENNE" | xargs -r docker rmi >/dev/null 2>&1 || true
else
  echo "$TAG" >> "$REJETS"
  CAUSE=${RAISON:-modèle non chargé ou test raté}
  journal "$TAG refusée ($CAUSE) : retour a $ACTUELLE"
  if basculer "$ANCIENNE"; then
    etat "ÉCHEC de $TAG ($CAUSE) : retour à $ACTUELLE réussi"
    webhook maj.echec "Mise à jour de vLLM ratée" "$TAG refusée ($CAUSE) : retour à $ACTUELLE réussi." alerte
  else
    etat "ECHEC de $TAG puis du retour a $ACTUELLE : intervention necessaire (journalctl -u vllm)"
    webhook maj.echec "Mise à jour de vLLM ratée" "Échec de $TAG puis du retour à $ACTUELLE : intervention nécessaire." critique
  fi
  exit 1
fi
