# Fonctions partagees par les scripts d'IA-Station (ce fichier est « source », pas execute).
# shellcheck shell=bash
CONF=${IA_VLLM_CONF:-/etc/ia/vllm.conf}
VLLM_URL=${IA_VLLM:-http://127.0.0.1:8000}

journal() { echo "$(date '+%F %T') $*"; }

# fixer CLE VALEUR [fichier] : remplace ou ajoute la ligne CLE="VALEUR"
fixer() {
  local fichier=${3:-$CONF} tmp
  tmp=$(mktemp)
  awk -v k="$1" -v v="$2" 'BEGIN{f=0} $0 ~ "^"k"=" {print k"=\""v"\""; f=1; next} {print} END{if(!f) print k"=\""v"\""}' \
    "$fichier" > "$tmp" && cat "$tmp" > "$fichier" && rm -f "$tmp"
}

# Attend que vLLM ait charge le modele ; echoue vite si le conteneur plante en boucle.
attendre_pret() {
  local limite=$(( $(date +%s) + ${1:-1800} )) depart redemarrages
  depart=$(systemctl show -p NRestarts --value vllm 2>/dev/null || echo 0)
  while [ "$(date +%s)" -lt "$limite" ]; do
    curl -sf -m 5 "$VLLM_URL/health" >/dev/null && return 0
    redemarrages=$(systemctl show -p NRestarts --value vllm 2>/dev/null || echo 0)
    if [ $((redemarrages - depart)) -ge 2 ]; then journal "vLLM plante au demarrage"; return 1; fi
    sleep "${IA_PAUSE:-15}"
  done
  journal "vLLM n'est pas pret apres ${1:-1800} s"; return 1
}

# Question test : le modele doit produire du texte.
tester() {
  curl -sf -m 120 "$VLLM_URL/v1/chat/completions" -H 'Content-Type: application/json' \
    -d '{"model":"local","max_tokens":10,"messages":[{"role":"user","content":"Reponds juste : OK"}],
         "chat_template_kwargs":{"enable_thinking":false}}' \
    | jq -e '(.choices[0].message.content // "") | length > 0' >/dev/null
}

# Redemarre vLLM et verifie qu'il charge le modele puis repond.
redemarrer_et_verifier() {
  systemctl restart vllm
  attendre_pret "${IA_DELAI_CHARGEMENT:-1800}" && tester
}

# Une seule operation longue a la fois sur le moteur (reglage automatique, comparaison,
# mise a jour de vLLM) : verrou_moteur echoue si une autre est en cours.
VERROU_MOTEUR=${IA_VERROU_MOTEUR:-/run/lock/ia-moteur.lock}
verrou_moteur() {
  exec 9>"$VERROU_MOTEUR"
  flock -n 9
}

# Previent les webhooks abonnes (ia-webhooks rend la main tout de suite ; jamais bloquant)
# webhook EVENEMENT TITRE [TEXTE] [GRAVITE]
webhook() {
  local outil=${IA_WEBHOOKS:-/usr/local/bin/ia-webhooks}
  [ -x "$outil" ] || return 0
  "$outil" emettre "$1" "$2" "${3:-}" --gravite "${4:-info}" >/dev/null 2>&1 || true
}
