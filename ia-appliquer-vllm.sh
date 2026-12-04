#!/usr/bin/env bash
# Applique une nouvelle configuration vLLM en toute securite (utilise par la console web).
#
#   ia-appliquer-vllm <fichier de configuration propose>
#
# La configuration actuelle est sauvegardee ; si vLLM ne charge pas le modele ou ne
# repond pas a la question test avec la nouvelle, l'ancienne est retablie automatiquement.
set -euo pipefail
# shellcheck source=ia-commun.sh
. "${IA_LIB:-/usr/local/lib/ia}/ia-commun.sh"
PROPOSEE=${1:?fichier de configuration manquant}
[ -f "$PROPOSEE" ] || { echo "Fichier introuvable : $PROPOSEE" >&2; exit 1; }
# Une seule operation sur le moteur a la fois (entrainement LoRA, reglage, mise a jour...) ; les outils
# qui tiennent deja le verrou et appellent celui-ci le signalent par IA_VERROU_TENU=1
if [ "${IA_VERROU_TENU:-}" != 1 ] && ! verrou_moteur; then
  rm -f "$PROPOSEE"
  echo "Une autre operation sur le moteur est en cours (entrainement, reglage, mise a jour) : reessayez apres." >&2
  exit 1
fi

cp "$CONF" "$CONF.precedente"
modele_de() { sed -n 's/^VLLM_MODELE="\{0,1\}\([^"]*\)"\{0,1\}$/\1/p' "$1" | tail -1; }
AVANT=$(modele_de "$CONF")
cat "$PROPOSEE" > "$CONF"
rm -f "$PROPOSEE"
journal "Nouvelle configuration vLLM appliquee, redemarrage et verification (quelques minutes)..."
if redemarrer_et_verifier; then
  journal "OK : vLLM fonctionne avec la nouvelle configuration."
  APRES=$(modele_de "$CONF")
  if [ "$APRES" != "$AVANT" ]; then
    webhook modele.change "Nouveau modèle en service" "$APRES remplace $AVANT (même adresse et même nom « local » pour l'API)." info
  fi
  exit 0
fi
journal "ECHEC : vLLM ne fonctionne pas avec cette configuration. Retour a la precedente..."
cat "$CONF.precedente" > "$CONF"
if redemarrer_et_verifier; then
  journal "Configuration precedente retablie, vLLM fonctionne."
else
  journal "La configuration precedente ne repond pas non plus : consultez le journal vLLM."
fi
exit 1
