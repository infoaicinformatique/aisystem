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
#   - modele servi par une image publiee pour lui (VLLM_IMAGE_MODELE, ex. Qwen 4) : chaque nouvelle
#     version stable est essayee AVEC ce modele, sans son image ; si elle le sert, le modele revient sur
#     la version stable (et ses mises a jour), sinon il garde son image et la version est notee comme
#     refusee pour ce modele seulement.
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
STABLES_OK=$DOSSIER/vllm-image-modele-inutile   # lu par ia-prereglages : « depot version »

ACTUELLE=${VLLM_IMAGE##*:}
# Image propre au modele en service (meme regle qu'ia-vllm-lancer)
IMAGE_MODELE=""
if [ -n "${VLLM_IMAGE_MODELE:-}" ] && { [ -z "${VLLM_IMAGE_MODELE_POUR:-}" ] || [ "$VLLM_IMAGE_MODELE_POUR" = "${VLLM_MODELE:-}" ]; }; then
  IMAGE_MODELE=$VLLM_IMAGE_MODELE
fi
# basculer <image stable> [image du modele] : la seconde est vide pour essayer le modele sur la stable
basculer() {
  fixer VLLM_IMAGE "$1"
  if [ -n "$IMAGE_MODELE" ]; then
    fixer VLLM_IMAGE_MODELE "${2:-}"
    fixer VLLM_IMAGE_MODELE_POUR "${2:+$VLLM_MODELE}"
  fi
  redemarrer_et_verifier
}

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
  # Le modele avait quitte son image avec cette mise a jour : il la retrouve
  if [ -n "${VLLM_IMAGE_MODELE_PRECEDENTE:-}" ]; then
    IMAGE_MODELE=$VLLM_IMAGE_MODELE_PRECEDENTE; fixer VLLM_IMAGE_MODELE_PRECEDENTE ""
  fi
  if basculer "$VLLM_IMAGE_PRECEDENTE" "$IMAGE_MODELE"; then etat "retour manuel a ${VLLM_IMAGE_PRECEDENTE##*:} reussi"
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
SUR_IMAGE=${IMAGE_MODELE:+ ; ${VLLM_MODELE:-le modele} tourne sur son image $IMAGE_MODELE}
if [ "$TAG" = "$ACTUELLE" ] || [ "$PLUS_RECENTE" = "$ACTUELLE" ]; then
  etat "à jour ($ACTUELLE$SUR_IMAGE)"; exit 0
fi
if [ "$MODE" = --verifier ]; then
  echo "Nouvelle version disponible : $TAG (installee : $ACTUELLE, parue le ${PUBLIEE%%T*})$SUR_IMAGE"
  [ -n "$IMAGE_MODELE" ] && echo "Elle sera essayee avec ce modele, sans son image ; retour a l'image en cas d'echec."
  exit 0
fi
# Un refus avec une image de modele ne vaut que pour ce modele : « version depot »
CLE_REJET=$TAG${IMAGE_MODELE:+ ${VLLM_MODELE:-}}
if [ "$MODE" != --forcer ] && [ -f "$REJETS" ] && grep -qxF -e "$TAG" -e "$CLE_REJET" "$REJETS"; then
  etat "$TAG a echoue au test precedemment, on reste en $ACTUELLE$SUR_IMAGE"; exit 0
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
journal "Bascule de $ACTUELLE vers $TAG${IMAGE_MODELE:+ (essai de ${VLLM_MODELE:-} sans son image $IMAGE_MODELE)} (vLLM indisponible quelques minutes ; « ia » passe par le cloud entre-temps)"
OK=0
if basculer "$DEPOT_IMAGE:$TAG" ""; then
  OK=1
  if [ -n "$AVANT" ]; then
    APRES=$(controle_moteur || true)
    journal "Après : $(resume_controle "$APRES")"
    if ! RAISON=$(comparer_controles "$AVANT" "$APRES" "$VLLM_MAJ_TOLERANCE"); then OK=0; fi
  fi
fi
if [ "$OK" = 1 ]; then
  fixer VLLM_IMAGE_PRECEDENTE "$ANCIENNE"
  fixer VLLM_IMAGE_MODELE_PRECEDENTE "$IMAGE_MODELE"   # pour --retour
  if [ -n "$IMAGE_MODELE" ]; then
    # Le modele n'a plus besoin de son image : ia-prereglages ne la remettra plus
    { grep -vF "${VLLM_MODELE:-} " "$STABLES_OK" 2>/dev/null || true; echo "${VLLM_MODELE:-} $TAG"; } > "$STABLES_OK.tmp"
    mv "$STABLES_OK.tmp" "$STABLES_OK"
    journal "${VLLM_MODELE:-} passe sur la version stable $TAG : image $IMAGE_MODELE abandonnee"
  fi
  etat "mise à jour réussie : $ACTUELLE -> $TAG${IMAGE_MODELE:+ (sans son image $IMAGE_MODELE)}${APRES:+ ($(resume_controle "$APRES"))}"
  webhook maj.terminee "vLLM mis à jour" "vLLM $ACTUELLE -> $TAG : modèle rechargé et testé${APRES:+ ; $(resume_controle "$APRES")}." retour
  # Garde seulement la version actuelle, la precedente (pour --retour) et l'image de modele (idem)
  docker images --format '{{.Repository}}:{{.Tag}}' "$DEPOT_IMAGE" \
    | grep -vxF -e "$DEPOT_IMAGE:$TAG" -e "$ANCIENNE" -e "${IMAGE_MODELE:-$ANCIENNE}" -e "${VLLM_IMAGE_MODELE:-$ANCIENNE}" \
    | xargs -r docker rmi >/dev/null 2>&1 || true
else
  echo "$CLE_REJET" >> "$REJETS"
  CAUSE=${RAISON:-modèle non chargé ou test raté}
  journal "$TAG refusée ($CAUSE) : retour a $ACTUELLE"
  if basculer "$ANCIENNE" "$IMAGE_MODELE"; then
    etat "ÉCHEC de $TAG ($CAUSE) : retour à $ACTUELLE réussi"
    webhook maj.echec "Mise à jour de vLLM ratée" "$TAG refusée ($CAUSE) : retour à $ACTUELLE réussi." alerte
  else
    etat "ECHEC de $TAG puis du retour a $ACTUELLE : intervention necessaire (journalctl -u vllm)"
    webhook maj.echec "Mise à jour de vLLM ratée" "Échec de $TAG puis du retour à $ACTUELLE : intervention nécessaire." critique
  fi
  exit 1
fi
