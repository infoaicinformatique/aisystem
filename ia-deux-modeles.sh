#!/usr/bin/env bash
# Deux modeles en meme temps, une carte chacun (option, desactivee par defaut).
#
#   ia-deux-modeles activer <depot> [nom] [contexte]   second modele sur la carte 2, servi sous <nom>
#   ia-deux-modeles desactiver                          retour a un seul modele sur les deux cartes
#   ia-deux-modeles etat [--json]
#
# Exemple : le modele principal (« local ») pour la discussion sur la carte 1, et Qwen3 Coder sous le
# nom « code » sur la carte 2. Les deux modeles doivent tenir chacun sur une carte (32 Go) : profils
# « rapide », « equilibre-4bits », ou tout modele dont le prereglage « Debit » propose une copie par carte.
# Le routeur (127.0.0.1:8100) envoie chaque requete au bon modele selon le champ « model » :
# Open WebUI les propose tous les deux, et l'API distante les accepte par leur nom.
# En cas d'echec au demarrage, la configuration a un seul modele est retablie.
set -euo pipefail
# shellcheck source=ia-commun.sh
. "${IA_LIB:-/usr/local/lib/ia}/ia-commun.sh"
ETC=${IA_ETC:-/etc/ia}
STATION=$ETC/station.conf
CONF2=${IA_VLLM2_CONF:-$ETC/vllm2.conf}
BIN=${IA_BIN:-/usr/local/bin}
URL2=${IA_VLLM2:-http://127.0.0.1:8001}

actif() { grep -q '^IA_DEUX_MODELES="oui"' "$STATION" 2>/dev/null; }
valeur() { sed -n "s/^$1=\"\{0,1\}\([^\"]*\)\"\{0,1\}$/\1/p" "$2" 2>/dev/null | tail -1; }

# Infos d'un modele installe (calculees par ia-prereglages) : tient-il sur une carte, ses options
infos() { # infos <depot> -> lignes CLE=valeur ; vide si le modele n'est pas installe
  "$BIN/ia-prereglages" --json | python3 -c '
import json, sys
inv = json.load(sys.stdin)
m = next((x for x in inv.get("modeles", []) if x["depot"] == sys.argv[1]), None)
if not m:
    sys.exit(0)
pre = {p["nom"]: p.get("reglages", {}) for p in (m.get("prereglages") or [])}
r = pre.get("equilibre") or next(iter(pre.values()), {})
une_carte = any(v.get("VLLM_REPARTITION") == "dp" for v in pre.values())
print("UNE_CARTE=" + ("oui" if une_carte else "non"))
for k in ("VLLM_ARGS_SUP", "VLLM_KV_DTYPE", "VLLM_SPECULATIF", "VLLM_SPEC_BROUILLON", "VLLM_SPEC_TOKENS", "VLLM_MAX_BATCH_TOKENS"):
    print(k + "=" + str(r.get(k, "")))
print("TAILLE=" + str(m.get("taille_go", "")))
' "$1"
}

attendre_second() { # charge le modele puis repond a une question test
  local fin=$(( $(date +%s) + ${IA_DELAI_CHARGEMENT:-1800} )) depart nom
  nom=$(valeur VLLM_NOM_SERVI "$CONF2")
  depart=$(systemctl show -p NRestarts --value vllm2 2>/dev/null || echo 0)
  while [ "$(date +%s)" -lt "$fin" ]; do
    if curl -sf -m 5 "$URL2/health" >/dev/null; then
      curl -sf -m 120 "$URL2/v1/chat/completions" -H 'Content-Type: application/json' \
        -d "{\"model\":\"$nom\",\"max_tokens\":10,\"messages\":[{\"role\":\"user\",\"content\":\"Reponds juste : OK\"}],\"chat_template_kwargs\":{\"enable_thinking\":false}}" \
        | jq -e '(.choices[0].message.content // "") | length > 0' >/dev/null
      return
    fi
    [ $(( $(systemctl show -p NRestarts --value vllm2 2>/dev/null || echo 0) - depart )) -ge 2 ] && { journal "Le second modele plante au demarrage"; return 1; }
    sleep "${IA_PAUSE:-15}"
  done
  return 1
}

un_seul_modele() { # retour a la configuration d'origine (un modele sur toutes les cartes)
  systemctl disable --now vllm2 >/dev/null 2>&1 || true
  fixer IA_DEUX_MODELES non "$STATION"
  fixer VLLM_GPUS all
  fixer VLLM_TP "$(valeur VLLM_TP_AVANT "$CONF")"
  fixer VLLM_REPARTITION "$(valeur VLLM_REPARTITION_AVANT "$CONF")"
}

case "${1:-}" in
  activer)
    DEPOT=${2:?depot du second modele manquant}
    NOM=${3:-}
    CTX=${4:-32768}
    [ "$(id -u)" = 0 ] || [ -n "${IA_TEST:-}" ] || { echo "Lancez avec sudo." >&2; exit 1; }
    [[ "$DEPOT" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || { echo "Depot invalide." >&2; exit 1; }
    [[ "$CTX" =~ ^[0-9]{4,7}$ ]] || { echo "Contexte invalide." >&2; exit 1; }
    if [ -z "$NOM" ]; then NOM=$(tr '[:upper:]' '[:lower:]' <<< "${DEPOT##*/}" | tr -c 'a-z0-9._\n-' '-'); fi
    [[ "$NOM" =~ ^[a-z0-9][a-z0-9._-]{0,40}$ ]] && [ "$NOM" != local ] || { echo "Nom invalide (lettres minuscules, chiffres, . _ -, pas « local »)." >&2; exit 1; }
    verrou_moteur || { echo "Une autre operation sur le moteur est en cours." >&2; exit 1; }
    CARTES=${IA_NB_CARTES:-$(nvidia-smi -L 2>/dev/null | grep -c '^GPU' || echo 0)}
    [ "$CARTES" -ge 2 ] || { echo "Il faut deux cartes graphiques." >&2; exit 1; }
    grep -q '^IA_IMAGES="oui"' "$STATION" 2>/dev/null && { echo "La generation d'images occupe deja la seconde carte : desactivez-la d'abord (ia-images desactiver)." >&2; exit 1; }
    # shellcheck source=/dev/null
    . "$CONF"
    [ "${VLLM_MOTEUR:-vllm}" = vllm ] || { echo "Le mode deux modeles fonctionne avec vLLM : repassez d'abord le moteur principal sur vLLM." >&2; exit 1; }
    PRINCIPAL=$(infos "$VLLM_MODELE")
    SECOND=$(infos "$DEPOT")
    [ -n "$SECOND" ] || { echo "$DEPOT n'est pas installe : telechargez-le d'abord (Gestion des modeles)." >&2; exit 1; }
    grep -q '^UNE_CARTE=oui' <<< "$PRINCIPAL" || { echo "Le modele principal ($VLLM_MODELE) ne tient pas sur une carte : choisissez d'abord un modele plus petit ou en 4 bits (profil « rapide » ou « equilibre-4bits »)." >&2; exit 1; }
    grep -q '^UNE_CARTE=oui' <<< "$SECOND" || { echo "$DEPOT ne tient pas sur une carte (32 Go) : choisissez une version plus petite ou en 4 bits." >&2; exit 1; }
    s() { sed -n "s/^$1=//p" <<< "$SECOND"; }

    actif || { fixer VLLM_TP_AVANT "${VLLM_TP:-2}"; fixer VLLM_REPARTITION_AVANT "${VLLM_REPARTITION:-tp}"; }
    cp "$CONF" "$CONF.avant-deux-modeles"
    umask 022
    cat > "$CONF2" <<EOF
# Second modele (option « deux modeles ») : complete /etc/ia/vllm.conf, sur la seconde carte.
# Genere par ia-deux-modeles ; pour changer de modele : ia-deux-modeles activer <depot> [nom].
VLLM_MODELE="$DEPOT"
VLLM_NOM_SERVI="$NOM"
VLLM_MAX_LEN="$CTX"
VLLM_GPUS="device=1"
VLLM_PORT="8001"
VLLM_CONTENEUR="vllm2"
VLLM_TP="1"
VLLM_REPARTITION="tp"
VLLM_MOTEUR="vllm"
VLLM_KV_RAM="non"
VLLM_MAX_SEQS=""
VLLM_KV_DTYPE="$(s VLLM_KV_DTYPE)"
VLLM_ARGS_SUP="$(s VLLM_ARGS_SUP)"
VLLM_SPECULATIF="$(s VLLM_SPECULATIF)"
VLLM_SPEC_BROUILLON="$(s VLLM_SPEC_BROUILLON)"
VLLM_SPEC_TOKENS="$(s VLLM_SPEC_TOKENS)"
VLLM_MAX_BATCH_TOKENS="$(s VLLM_MAX_BATCH_TOKENS)"
EOF
    fixer VLLM_GPUS "device=0"; fixer VLLM_TP 1; fixer VLLM_REPARTITION tp
    fixer IA_DEUX_MODELES oui "$STATION"
    journal "Deux modeles : ${VLLM_MODELE##*/} (« local », carte 1) et ${DEPOT##*/} (« $NOM », carte 2). Demarrage (quelques minutes)..."
    systemctl enable vllm2 >/dev/null 2>&1 || true
    systemctl stop vllm2 >/dev/null 2>&1 || true
    if redemarrer_et_verifier && systemctl start vllm2 && attendre_second; then
      journal "OK : les deux modeles repondent. Dans Open WebUI et l'API : « local » et « $NOM »."
      exit 0
    fi
    journal "ECHEC : un des modeles ne demarre pas sur une seule carte. Retour a un seul modele..."
    un_seul_modele
    if redemarrer_et_verifier; then journal "Configuration a un seul modele retablie."; else journal "Le modele principal ne repond pas : journalctl -u vllm"; fi
    exit 1 ;;
  desactiver)
    [ "$(id -u)" = 0 ] || [ -n "${IA_TEST:-}" ] || { echo "Lancez avec sudo." >&2; exit 1; }
    actif || { echo "Le mode deux modeles n'est pas actif."; exit 0; }
    verrou_moteur || { echo "Une autre operation sur le moteur est en cours." >&2; exit 1; }
    journal "Retour a un seul modele sur toutes les cartes (quelques minutes)..."
    un_seul_modele
    if redemarrer_et_verifier; then journal "OK : un seul modele, reparti sur les cartes."; exit 0; fi
    journal "Le modele principal ne repond pas : journalctl -u vllm"; exit 1 ;;
  etat)
    if actif; then A=oui; else A=non; fi
    PRET=non; curl -sf -m 3 "$URL2/health" >/dev/null 2>&1 && PRET=oui
    if [ "${2:-}" = --json ]; then
      printf '{"actif": %s, "modele": "%s", "nom": "%s", "contexte": "%s", "pret": %s, "principal": "%s"}\n' \
        "$( [ "$A" = oui ] && echo true || echo false)" "$(valeur VLLM_MODELE "$CONF2")" "$(valeur VLLM_NOM_SERVI "$CONF2")" \
        "$(valeur VLLM_MAX_LEN "$CONF2")" "$( [ "$PRET" = oui ] && echo true || echo false)" "$(valeur VLLM_MODELE "$CONF")"
    elif [ "$A" = oui ]; then
      echo "Deux modeles : $(valeur VLLM_MODELE "$CONF") (local, carte 1) et $(valeur VLLM_MODELE "$CONF2") ($(valeur VLLM_NOM_SERVI "$CONF2"), carte 2, $( [ "$PRET" = oui ] && echo pret || echo "pas pret"))"
    else
      echo "Un seul modele : $(valeur VLLM_MODELE "$CONF") sur toutes les cartes."
    fi ;;
  *) sed -n '2,15p' "$0"; exit 1 ;;
esac
