#!/usr/bin/env bash
# Deux modeles (option, desactivee par defaut), de deux facons :
#   - une carte chacun : les deux modeles repondent en meme temps (chacun doit tenir dans 32 Go) ;
#   - bascule (--veille) : les deux modeles utilisent toutes les cartes, un seul est eveille ; l'autre
#     garde ses poids en memoire vive (vLLM « sleep mode ») et le routeur le reveille en quelques
#     secondes des qu'on le demande. N'importe quels modeles, mais pas en meme temps.
#
#   ia-deux-modeles activer <depot> [nom] [contexte] [--veille]   second modele, servi sous <nom>
#   ia-deux-modeles desactiver                                     retour a un seul modele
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
mode() { local m; m=$(sed -n 's/^IA_DEUX_MODELES_MODE="\{0,1\}\([a-z]*\)"\{0,1\}$/\1/p' "$STATION" 2>/dev/null | tail -1); echo "${m:-cartes}"; }
endormi() { curl -sf -m 5 "$1/is_sleeping" 2>/dev/null | grep -q '"is_sleeping": *true'; }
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
  fixer IA_DEUX_MODELES_MODE cartes "$STATION"
  fixer VLLM_VEILLE non
  fixer VLLM_GPUS all
  fixer VLLM_TP "$(valeur VLLM_TP_AVANT "$CONF")"
  fixer VLLM_REPARTITION "$(valeur VLLM_REPARTITION_AVANT "$CONF")"
  local kv; kv=$(valeur VLLM_KV_RAM_AVANT "$CONF"); fixer VLLM_KV_RAM "${kv:-auto}"
}

case "${1:-}" in
  activer)
    shift
    VEILLE=non; POS=()
    for a in "$@"; do if [ "$a" = --veille ]; then VEILLE=oui; else POS+=("$a"); fi; done
    DEPOT=${POS[0]:?depot du second modele manquant}
    NOM=${POS[1]:-}
    CTX=${POS[2]:-32768}
    [ "$(id -u)" = 0 ] || [ -n "${IA_TEST:-}" ] || { echo "Lancez avec sudo." >&2; exit 1; }
    [[ "$DEPOT" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || { echo "Depot invalide." >&2; exit 1; }
    [[ "$CTX" =~ ^[0-9]{4,7}$ ]] || { echo "Contexte invalide." >&2; exit 1; }
    if [ -z "$NOM" ]; then NOM=$(tr '[:upper:]' '[:lower:]' <<< "${DEPOT##*/}" | tr -c 'a-z0-9._\n-' '-'); fi
    [[ "$NOM" =~ ^[a-z0-9][a-z0-9._-]{0,40}$ ]] && [ "$NOM" != local ] || { echo "Nom invalide (lettres minuscules, chiffres, . _ -, pas « local »)." >&2; exit 1; }
    verrou_moteur || { echo "Une autre operation sur le moteur est en cours." >&2; exit 1; }
    CARTES=${IA_NB_CARTES:-$(nvidia-smi -L 2>/dev/null | grep -c '^GPU' || true)}
    [ "$CARTES" -ge 2 ] || [ "$VEILLE" = oui ] || { echo "Il faut deux cartes graphiques (ou la bascule : --veille)." >&2; exit 1; }
    if grep -q '^IA_IMAGES="oui"' "$STATION" 2>/dev/null; then
      echo "La generation d'images occupe deja une carte : desactivez-la d'abord (ia-images desactiver)." >&2; exit 1
    fi
    # shellcheck source=/dev/null
    . "$CONF"
    [ "${VLLM_MOTEUR:-vllm}" = vllm ] || { echo "Le mode deux modeles fonctionne avec vLLM : repassez d'abord le moteur principal sur vLLM." >&2; exit 1; }
    PRINCIPAL=$(infos "$VLLM_MODELE")
    SECOND=$(infos "$DEPOT")
    [ -n "$SECOND" ] || { echo "$DEPOT n'est pas installe : telechargez-le d'abord (Gestion des modeles)." >&2; exit 1; }
    s() { sed -n "s/^$1=//p" <<< "$SECOND"; }
    if [ "$VEILLE" = oui ]; then
      # Le modele endormi garde ses poids en memoire vive : il faut la place du plus gros, plus une marge
      RAM_GO=${IA_RAM_GO:-$(awk '/^MemTotal/ {print int($2 / 1048576)}' /proc/meminfo)}
      T1=$(sed -n 's/^TAILLE=//p' <<< "$PRINCIPAL"); T2=$(s TAILLE)
      BESOIN=$(python3 -c 'import sys; print(int(max([float(x) for x in sys.argv[1:] if x] or [0])) + 16)' "$T1" "$T2")
      [ "$RAM_GO" -ge "$BESOIN" ] || { echo "Memoire vive insuffisante pour la bascule : $RAM_GO Go, il en faut $BESOIN (le modele endormi y garde ses poids)." >&2; exit 1; }
    else
      grep -q '^UNE_CARTE=oui' <<< "$PRINCIPAL" || { echo "Le modele principal ($VLLM_MODELE) ne tient pas sur une carte : choisissez d'abord un modele plus petit ou en 4 bits (profil « rapide » ou « equilibre-4bits »), ou la bascule (--veille)." >&2; exit 1; }
      grep -q '^UNE_CARTE=oui' <<< "$SECOND" || { echo "$DEPOT ne tient pas sur une carte (32 Go) : choisissez une version plus petite ou en 4 bits, ou la bascule (--veille)." >&2; exit 1; }
    fi

    actif || { fixer VLLM_TP_AVANT "${VLLM_TP:-2}"; fixer VLLM_REPARTITION_AVANT "${VLLM_REPARTITION:-tp}"; fixer VLLM_KV_RAM_AVANT "${VLLM_KV_RAM:-auto}"; }
    TP_ORIGINE=$(valeur VLLM_TP_AVANT "$CONF"); TP_ORIGINE=${TP_ORIGINE:-$CARTES}
    cp "$CONF" "$CONF.avant-deux-modeles"
    umask 022
    if [ "$VEILLE" = oui ]; then
      GPUS2=all; TP2=$TP_ORIGINE; PLACE="toutes les cartes, en veille quand l'autre sert"
    else
      GPUS2=device=1; TP2=1; PLACE="seconde carte"
    fi
    cat > "$CONF2" <<EOF
# Second modele (option « deux modeles ») : complete /etc/ia/vllm.conf ($PLACE).
# Genere par ia-deux-modeles ; pour changer de modele : ia-deux-modeles activer <depot> [nom].
VLLM_MODELE="$DEPOT"
VLLM_NOM_SERVI="$NOM"
VLLM_MAX_LEN="$CTX"
VLLM_GPUS="$GPUS2"
VLLM_PORT="8001"
VLLM_CONTENEUR="vllm2"
VLLM_TP="$TP2"
VLLM_REPARTITION="tp"
VLLM_VEILLE="$VEILLE"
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
    if [ "$VEILLE" = oui ]; then
      # La memoire vive garde les poids du modele endormi : pas de cache KV deporte en plus
      fixer VLLM_GPUS all; fixer VLLM_TP "$TP_ORIGINE"; fixer VLLM_REPARTITION tp; fixer VLLM_VEILLE oui; fixer VLLM_KV_RAM non
      fixer IA_DEUX_MODELES_MODE veille "$STATION"
      journal "Bascule : ${VLLM_MODELE##*/} (« local ») et ${DEPOT##*/} (« $NOM »), sur toutes les cartes, un seul eveille a la fois. Demarrage (quelques minutes)..."
    else
      fixer VLLM_GPUS "device=0"; fixer VLLM_TP 1; fixer VLLM_REPARTITION tp; fixer VLLM_VEILLE non
      fixer VLLM_KV_RAM "$(valeur VLLM_KV_RAM_AVANT "$CONF")"
      fixer IA_DEUX_MODELES_MODE cartes "$STATION"
      journal "Deux modeles : ${VLLM_MODELE##*/} (« local », carte 1) et ${DEPOT##*/} (« $NOM », carte 2). Demarrage (quelques minutes)..."
    fi
    fixer IA_DEUX_MODELES oui "$STATION"
    systemctl enable vllm2 >/dev/null 2>&1 || true
    systemctl stop vllm2 >/dev/null 2>&1 || true
    if [ "$VEILLE" = oui ]; then
      # Principal charge, puis le second (qui endort le principal avant de demarrer), endormi a son
      # tour une fois teste ; le principal est reveille et sert de nouveau.
      if redemarrer_et_verifier && systemctl start vllm2 && attendre_second \
         && curl -sf -m 180 -X POST "$URL2/sleep?level=1" >/dev/null \
         && curl -sf -m 300 -X POST "$VLLM_URL/wake_up" >/dev/null && tester; then
        DEBUT=$(date +%s%N)
        if curl -sf -m 180 -X POST "$VLLM_URL/sleep?level=1" >/dev/null && curl -sf -m 300 -X POST "$URL2/wake_up" >/dev/null \
           && MILIEU=$(date +%s%N) \
           && curl -sf -m 180 -X POST "$URL2/sleep?level=1" >/dev/null && curl -sf -m 300 -X POST "$VLLM_URL/wake_up" >/dev/null; then
        journal "OK : « local » et « $NOM » prets. Bascule mesuree : $(( (MILIEU - DEBUT) / 1000000 )) ms dans un sens, $(( ($(date +%s%N) - MILIEU) / 1000000 )) ms dans l'autre."
        journal "Dans Open WebUI et l'API, choisir l'un ou l'autre suffit : le routeur reveille le bon modele."
        exit 0
        fi
        journal "La bascule d'un modele a l'autre echoue."
      fi
    elif redemarrer_et_verifier && systemctl start vllm2 && attendre_second; then
      journal "OK : les deux modeles repondent. Dans Open WebUI et l'API : « local » et « $NOM »."
      exit 0
    fi
    journal "ECHEC : un des modeles ne demarre pas. Retour a un seul modele..."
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
    M=$(mode)
    PRET=non; curl -sf -m 3 "$URL2/health" >/dev/null 2>&1 && PRET=oui
    EVEILLE=""
    if [ "$A" = oui ] && [ "$M" = veille ]; then
      if endormi "$URL2"; then EVEILLE=local; elif endormi "$VLLM_URL"; then EVEILLE=$(valeur VLLM_NOM_SERVI "$CONF2"); fi
    fi
    if [ "${2:-}" = --json ]; then
      printf '{"actif": %s, "mode": "%s", "eveille": "%s", "modele": "%s", "nom": "%s", "contexte": "%s", "pret": %s, "principal": "%s"}\n' \
        "$( [ "$A" = oui ] && echo true || echo false)" "$M" "$EVEILLE" "$(valeur VLLM_MODELE "$CONF2")" "$(valeur VLLM_NOM_SERVI "$CONF2")" \
        "$(valeur VLLM_MAX_LEN "$CONF2")" "$( [ "$PRET" = oui ] && echo true || echo false)" "$(valeur VLLM_MODELE "$CONF")"
    elif [ "$A" = oui ] && [ "$M" = veille ]; then
      echo "Bascule : $(valeur VLLM_MODELE "$CONF") (local) et $(valeur VLLM_MODELE "$CONF2") ($(valeur VLLM_NOM_SERVI "$CONF2")), sur toutes les cartes ; eveille : ${EVEILLE:-?}"
    elif [ "$A" = oui ]; then
      echo "Deux modeles : $(valeur VLLM_MODELE "$CONF") (local, carte 1) et $(valeur VLLM_MODELE "$CONF2") ($(valeur VLLM_NOM_SERVI "$CONF2"), carte 2, $( [ "$PRET" = oui ] && echo pret || echo "pas pret"))"
    else
      echo "Un seul modele : $(valeur VLLM_MODELE "$CONF") sur toutes les cartes."
    fi ;;
  *) sed -n '2,20p' "$0"; exit 1 ;;
esac
