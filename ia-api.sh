#!/usr/bin/env bash
# Acces a l'API (compatible OpenAI) depuis d'autres machines, via une passerelle nginx.
#
#   ia-api appliquer             (re)genere la configuration nginx depuis /etc/ia/station.conf
#   ia-api cles                  liste les cles (noms et debut de la cle)
#   ia-api cle-creer <nom> [--expire <jours>] [--limite lente|normale|rapide|illimitee]
#                          [--quota-jour <tokens>|aucun] [--quota-mois <tokens>|aucun]
#                                cree une cle et l'affiche (une seule fois)
#   ia-api cle-modifier <nom> [--expire <jours>|jamais] [--limite ...] [--quota-jour ...] [--quota-mois ...]
#   ia-api usage [--json]        requetes par cle (24 h, 30 jours, derniere utilisation, refus)
#   ia-api conso                 tokens consommes par cle (jour, mois, 30 jours) et quotas
#   ia-api verifier              desactive les cles expirees (lance chaque heure)
#   ia-api cle-supprimer <nom>   revoque une cle immediatement
#   ia-api certificat            regenere le certificat HTTPS (adresses IP actuelles incluses)
#
# La passerelle n'expose que /v1/* et /health, uniquement avec une cle valide
# (en-tete « Authorization: Bearer <cle> »), en streaming, et journalise le nom de la cle.
# Elle transmet au routeur local (127.0.0.1:8100, ia-routeur) le nom de la cle : il choisit le modele
# ou le service (embeddings, reranker, voix), compte les tokens et applique les quotas.
# Chaque cle peut avoir une date d'expiration et une limite de requetes par minute :
#   lente 10/min, normale 60/min, rapide 600/min, illimitee (par defaut). Au-dela : erreur 429.
# Quotas de tokens (question + reponse) par jour et par mois : au-dela, erreur 429 « quota_exceeded ».
# Fichier des cles (api-cles.tsv) : nom, cle, date de creation, expiration (AAAA-MM-JJ ou « jamais »), limite,
# quota par jour, quota par mois (nombre de tokens ou « aucun »).
#
# Reglages (/etc/ia/station.conf) :
#   IA_API         oui | non   passerelle active (defaut : oui ; sans cle creee, tout est refuse)
#   IA_API_PORT    port HTTPS  (defaut : 443)
#   IA_API_HTTP    oui | non   ecoute aussi en HTTP non chiffre sur le port 8080 (defaut : non)
set -euo pipefail
umask 077   # cles d'API et fichiers temporaires : root seulement (droits plus larges poses explicitement)
ETC=${IA_ETC:-/etc/ia}
SITE=${IA_NGINX_SITE:-/etc/nginx/conf.d/ia-station-api.conf}
CLES=$ETC/api-cles.tsv
CARTE=$ETC/api-cles.map
# shellcheck source=/dev/null
[ -f "$ETC/station.conf" ] && . "$ETC/station.conf"
IA_API=${IA_API:-oui}
IA_API_PORT=${IA_API_PORT:-443}
IA_API_HTTP=${IA_API_HTTP:-non}

recharger_nginx() {
  if [ -n "${IA_NGINX_TEST:-}" ]; then "$IA_NGINX_TEST" || return 1; sleep 1; return 0; fi   # utilise par les tests
  # Configuration refusee : nginx garde l'ancienne en service (un redemarrage l'arreterait)
  nginx -t -q 2>/dev/null || { echo "Configuration nginx refusee (nginx -t)." >&2; return 1; }
  systemctl reload nginx 2>/dev/null || systemctl restart nginx
  sleep 1   # le rechargement est asynchrone : la cle creee ou revoquee est effective au retour
}

parefeu() { # les ports ouverts suivent la configuration de l'API
  local bin=${IA_BIN:-/usr/local/bin}
  if [ -z "${IA_NGINX_TEST:-}" ] && [ -x "$bin/ia-parefeu" ] && [ "${IA_PAREFEU:-non}" = oui ]; then
    "$bin/ia-parefeu" appliquer --force >/dev/null || echo "ATTENTION : pare-feu non mis a jour (sudo ia-parefeu appliquer)." >&2
  fi
  return 0
}

NIVEAUX="lente normale rapide"
debit() { case "$1" in lente) echo 10r/m ;; normale) echo 60r/m ;; rapide) echo 600r/m ;; esac; }
rafale() { case "$1" in lente) echo 5 ;; normale) echo 20 ;; rapide) echo 100 ;; esac; }

carte_attendue() { # table « en-tete Authorization -> nom de la cle », sans les cles expirees
  local nom cle _date expire _lim _qj _qm aujourdhui
  aujourdhui=$(date +%F)
  [ -f "$CLES" ] || return 0
  while IFS=$'\t' read -r nom cle _date expire _lim _qj _qm; do
    [ -n "$nom" ] || continue
    # « jamais » (ou ancien format sans colonne) : pas d'expiration ; sinon valable jusqu'au jour inclus
    if [[ "$expire" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] && [[ "$expire" < "$aujourdhui" ]]; then continue; fi
    printf '"Bearer %s" "%s";\n' "$cle" "$nom"
  done < "$CLES"
}

ecrire_carte() {
  umask 077
  carte_attendue > "$CARTE.tmp"
  mv "$CARTE.tmp" "$CARTE"
}

limites_nginx() { # une table et une zone de limitation par niveau ; une variable vide n'est jamais limitee
  local n nom _cle _date _exp lim _qj _qm
  for n in $NIVEAUX; do
    printf 'map $ia_cle_nom $ia_lim_%s {\n    default "";\n' "$n"
    if [ -f "$CLES" ]; then
      while IFS=$'\t' read -r nom _cle _date _exp lim _qj _qm; do
        [ -n "$nom" ] && [ "${lim:-illimitee}" = "$n" ] && printf '    "%s" $ia_cle_nom;\n' "$nom"
      done < "$CLES"
    fi
    printf '}\nlimit_req_zone $ia_lim_%s zone=ia_%s:1m rate=%s;\n' "$n" "$n" "$(debit "$n")"
  done
}

# Outils MCP (ia-mcp) ouverts a distance : https://<machine>/mcp avec une cle d'API ; nginx presente au
# service local son propre jeton (le fichier de configuration est alors lisible par root seulement)
location_mcp() {
  local jeton
  [ -s "$ETC/mcp.jeton" ] || return 0
  python3 -c 'import json,sys; c=json.load(open(sys.argv[1])); sys.exit(0 if c.get("actif", True) and c.get("distant") else 1)' \
    "$ETC/mcp.json" 2>/dev/null || return 0
  jeton=$(tr -dc 'A-Za-z0-9_-' < "$ETC/mcp.jeton")
  cat <<FIN
    location = /mcp {
        if (\$ia_cle_nom = "") {
            return 401 '{"error":{"message":"Cle API absente ou invalide (en-tete Authorization: Bearer <cle>)","type":"invalid_request_error","code":"invalid_api_key"}}';
        }
        proxy_pass http://127.0.0.1:8300/mcp;
        proxy_http_version 1.1;
        proxy_set_header Connection "";
        proxy_set_header Authorization "Bearer $jeton";
        proxy_set_header X-Forwarded-For \$remote_addr;
        proxy_buffering off;
        proxy_read_timeout 600s;
    }
FIN
}

# Corps commun aux blocs server (certificat auto-signe, et certificat reconnu s'il y en a un)
corps_serveur() {
  cat <<EOF
    ssl_protocols TLSv1.2 TLSv1.3;
    access_log /var/log/nginx/ia-api.log ia_api;
    client_max_body_size 64m;
    default_type application/json;

    location = /health { proxy_pass http://127.0.0.1:8100/health; }
    error_page 429 /trop-de-requetes;
    location = /trop-de-requetes {
        internal;
        return 429 '{"error":{"message":"Trop de requetes pour cette cle : reessayez dans un instant","type":"rate_limit_error","code":"rate_limit_exceeded"}}';
    }

    location /v1/ {
        if (\$ia_cle_nom = "") {
            return 401 '{"error":{"message":"Cle API absente ou invalide (en-tete Authorization: Bearer <cle>)","type":"invalid_request_error","code":"invalid_api_key"}}';
        }
$(for n in $NIVEAUX; do printf '        limit_req zone=ia_%s burst=%s nodelay;\n' "$n" "$(rafale "$n")"; done)
        # Routeur local : choix du modele ou du service, comptage des tokens et quotas par cle
        proxy_pass http://127.0.0.1:8100;
        proxy_http_version 1.1;
        proxy_set_header Connection "";
        proxy_set_header Authorization "";
        proxy_set_header X-IA-Cle \$ia_cle_nom;
        proxy_set_header X-Forwarded-For \$remote_addr;
        # Streaming : chaque morceau de reponse est transmis immediatement
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 3600s;
        proxy_send_timeout 3600s;
    }

$(location_mcp)
    location / { return 404 '{"error":{"message":"Seules les routes /v1/ sont disponibles"}}'; }
EOF
}

# Certificat reconnu (ia-certificat : Tailscale ou Let's Encrypt) : servi pour son nom (SNI)
bloc_public() {
  local domaine
  domaine=$(sed -n 's/^IA_CERT_DOMAINE="\{0,1\}\([^"]*\)"\{0,1\}$/\1/p' "$ETC/certificat.conf" 2>/dev/null | tail -1)
  [ -n "$domaine" ] && [ -s "$ETC/public.crt" ] && [ -s "$ETC/public.key" ] || return 0
  printf 'server {\n    listen %s ssl http2;\n    server_name %s;\n    ssl_certificate     %s/public.crt;\n    ssl_certificate_key %s/public.key;\n' \
    "$IA_API_PORT" "$domaine" "$ETC" "$ETC"
  corps_serveur
  printf '}\n'
}

appliquer() {
  ecrire_carte
  if [ "$IA_API" != oui ]; then
    rm -f "$SITE"; recharger_nginx; parefeu; echo "API distante desactivee."; return
  fi
  local http=""
  [ "$IA_API_HTTP" = oui ] && http="    listen 8080;"
  [ -f "$SITE" ] && cp -p "$SITE" "$SITE.precedent"
  cat > "$SITE" <<EOF
# IA-Station : passerelle API (genere par ia-api, ne pas modifier a la main)
# Les cles (« Bearer sk-ia-... », 53 caracteres) depassent la taille par defaut de la table
map_hash_bucket_size 128;
map \$http_authorization \$ia_cle_nom {
    default "";
    include $CARTE;
}
log_format ia_api '\$time_iso8601 \$remote_addr cle=\$ia_cle_nom "\$request" \$status \$body_bytes_sent \$request_time';
$(limites_nginx)
limit_req_status 429;

server {
    listen $IA_API_PORT ssl http2 default_server;
$http
    server_name _;
    ssl_certificate     $ETC/console.crt;
    ssl_certificate_key $ETC/console.key;
$(corps_serveur)
}
$(bloc_public)
EOF
  if grep -q 'location = /mcp' "$SITE"; then chmod 600 "$SITE"; else chmod 644 "$SITE"; fi
  if ! recharger_nginx; then
    # La configuration d'avant est remise sur le disque (sinon nginx ne redemarrerait plus)
    if [ -f "$SITE.precedent" ]; then mv "$SITE.precedent" "$SITE"; else rm -f "$SITE"; fi
    return 1
  fi
  rm -f "$SITE.precedent"
  parefeu
  echo "API distante active : https://<adresse>:$IA_API_PORT/v1$( [ "$IA_API_HTTP" = oui ] && echo " (et http://<adresse>:8080/v1)")"
}

options_cle() { # options_cle <args...> -> EXPIRE, LIMITE, QJ et QM (valeurs validees)
  EXPIRE=${EXPIRE-} LIMITE=${LIMITE-} QJ=${QJ-aucun} QM=${QM-aucun}
  while [ $# -gt 0 ]; do
    case "$1" in
      --expire)
        case "${2:-}" in
          jamais|0) EXPIRE=jamais ;;
          *) [[ "${2:-}" =~ ^[0-9]{1,4}$ ]] || { echo "Expiration : nombre de jours ou « jamais »." >&2; exit 1; }
             EXPIRE=$(date -d "+$2 days" +%F) ;;
        esac; shift ;;
      --limite)
        case "${2:-}" in lente|normale|rapide|illimitee) LIMITE=$2 ;;
          *) echo "Limite : lente, normale, rapide ou illimitee." >&2; exit 1 ;; esac; shift ;;
      --quota-jour|--quota-mois)
        local q=${2:-}
        [ "$q" = 0 ] && q=aucun
        [[ "$q" =~ ^([1-9][0-9]{0,11}|aucun)$ ]] || { echo "Quota : nombre de tokens ou « aucun »." >&2; exit 1; }
        if [ "$1" = --quota-jour ]; then QJ=$q; else QM=$q; fi; shift ;;
      *) echo "Option inconnue : $1" >&2; exit 1 ;;
    esac
    shift
  done
}

nom_valide() { [[ "${1:-}" =~ ^[A-Za-z0-9_-]{1,32}$ ]] || { echo "Nom invalide : lettres, chiffres, - et _ (32 max)." >&2; exit 1; }; }

case "${1:-}" in
  appliquer) appliquer ;;
  cles)
    [ -s "$CLES" ] || { echo "Aucune cle."; exit 0; }
    while IFS=$'\t' read -r nom cle date expire lim qj qm; do
      printf '%-32s %s...  creee le %s  expire : %-10s  limite : %-9s  quotas : %s/jour, %s/mois\n' "$nom" "${cle:0:12}" "$date" "${expire:-jamais}" "${lim:-illimitee}" "${qj:-aucun}" "${qm:-aucun}"
    done < "$CLES" ;;
  cle-creer)
    nom_valide "${2:-}"
    EXPIRE=jamais LIMITE=illimitee QJ=aucun QM=aucun; options_cle "${@:3}"
    if [ -f "$CLES" ] && cut -f1 "$CLES" | grep -qxF "$2"; then echo "Une cle porte deja ce nom." >&2; exit 1; fi
    cle="sk-ia-$(head -c 32 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 40)"
    umask 077; printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$2" "$cle" "$(date '+%F %H:%M')" "$EXPIRE" "$LIMITE" "$QJ" "$QM" >> "$CLES"; chmod 600 "$CLES"
    if ! appliquer >/dev/null; then
      # nginx a refuse la configuration : la cle est annulee (la passerelle reste fermee)
      awk -F'\t' -v n="$2" '$1 != n' "$CLES" > "$CLES.tmp" && cat "$CLES.tmp" > "$CLES" && rm -f "$CLES.tmp"
      ecrire_carte; echo "Echec de la configuration nginx : cle non creee." >&2; exit 1
    fi
    echo "$cle" ;;
  cle-modifier)
    nom_valide "${2:-}"
    [ -f "$CLES" ] && cut -f1 "$CLES" | grep -qxF "$2" || { echo "Cle introuvable." >&2; exit 1; }
    ligne=$(awk -F'\t' -v n="$2" '$1 == n' "$CLES")
    IFS=$'\t' read -r _ _ _ EXPIRE LIMITE QJ QM <<< "$ligne"
    EXPIRE=${EXPIRE:-jamais} LIMITE=${LIMITE:-illimitee} QJ=${QJ:-aucun} QM=${QM:-aucun}
    options_cle "${@:3}"
    awk -F'\t' -v OFS='\t' -v n="$2" -v e="$EXPIRE" -v l="$LIMITE" -v qj="$QJ" -v qm="$QM" \
      '$1 == n {$4 = e; $5 = l; $6 = qj; $7 = qm} {print $1, $2, $3, $4, ($5 == "" ? "illimitee" : $5), ($6 == "" ? "aucun" : $6), ($7 == "" ? "aucun" : $7)}' \
      "$CLES" > "$CLES.tmp" && cat "$CLES.tmp" > "$CLES" && rm -f "$CLES.tmp"
    appliquer >/dev/null
    echo "Cle « $2 » : expiration $EXPIRE, limite $LIMITE, quotas $QJ tokens/jour et $QM tokens/mois." ;;
  verifier)
    # Cles expirees : retirees de la table de nginx (lance chaque heure par ia-api-verifier.timer)
    [ "$IA_API" = oui ] || exit 0
    if [ "$(carte_attendue)" != "$(cat "$CARTE" 2>/dev/null)" ]; then
      appliquer >/dev/null; echo "Cles mises a jour (expiration)."
    fi ;;
  usage)
    JOURNAL=${IA_API_JOURNAL:-/var/log/nginx/ia-api.log}
    hier=$(date -d '-1 day' +%Y-%m-%dT%H:%M:%S); mois=$(date -d '-30 days' +%Y-%m-%dT%H:%M:%S)
    archives=(); for f in "$JOURNAL".*.gz; do [ -f "$f" ] && archives+=("$f"); done
    { [ ${#archives[@]} -gt 0 ] && zcat "${archives[@]}"; [ -f "$JOURNAL.1" ] && cat "$JOURNAL.1"; [ -f "$JOURNAL" ] && cat "$JOURNAL"; true; } | awk -v h="$hier" -v m="$mois" -v json="${2:-}" '
      { t = substr($1, 1, 19); if (t < m) next; c = $3; sub(/^cle=/, "", c); if (c == "") next
        n30[c]++; if (t >= h) n24[c]++; if (t > der[c]) der[c] = t
        st = $(NF - 2); if (st == 429) lim[c]++; if (st >= 500) err[c]++ }
      END {
        if (json == "--json") { printf "{"; s = ""
          for (c in n30) { printf "%s\"%s\": {\"jour\": %d, \"mois\": %d, \"derniere\": \"%s\", \"limitees\": %d, \"erreurs\": %d}", s, c, n24[c], n30[c], der[c], lim[c], err[c]; s = ", " }
          print "}" }
        else for (c in n30) printf "%-32s %6d requetes sur 24 h, %7d sur 30 jours, derniere %s, %d limitee(s)\n", c, n24[c], n30[c], der[c], lim[c] }' ;;
  conso)
    curl -sf -m 10 --noproxy '*' http://127.0.0.1:8100/conso | python3 -c '
import json, sys
d = json.load(sys.stdin)
if not d:
    print("Aucune consommation enregistree.")
def n(v):
    return f"{v:,}".replace(",", " ") if v else "aucun"
for cle, r in sorted(d.items()):
    jour, mois, qj, qm = r["jour"]["tokens"], r["mois"]["tokens"], r["quota_jour"], r["quota_mois"]
    print(f"{cle:<20} aujourd hui {n(jour):>12} tokens (quota {n(qj)})   ce mois {n(mois):>14} tokens (quota {n(qm)})")
' || { echo "Routeur injoignable (systemctl status ia-routeur)." >&2; exit 1; } ;;
  cle-supprimer)
    nom_valide "${2:-}"
    [ -f "$CLES" ] && cut -f1 "$CLES" | grep -qxF "$2" || { echo "Cle introuvable." >&2; exit 1; }
    awk -F'\t' -v n="$2" '$1 != n' "$CLES" > "$CLES.tmp" && cat "$CLES.tmp" > "$CLES" && rm -f "$CLES.tmp"
    appliquer >/dev/null
    echo "Cle « $2 » revoquee." ;;
  certificat)
    # Valable pour le nom de la machine, localhost et toutes ses adresses IP actuelles
    san="DNS:$(hostname),DNS:$(hostname).local,DNS:localhost,IP:127.0.0.1"
    for ip in $(hostname -I 2>/dev/null); do [[ "$ip" == *:* ]] || san="$san,IP:$ip"; done
    openssl req -x509 -newkey rsa:3072 -nodes -days 3650 -subj "/CN=$(hostname)" \
      -addext "subjectAltName=$san" -keyout "$ETC/console.key" -out "$ETC/console.crt" 2>/dev/null
    chmod 600 "$ETC/console.key"; chmod 644 "$ETC/console.crt"
    echo "Certificat regenere pour : $san"
    if [ -z "${IA_NGINX_TEST:-}" ]; then
      [ -f "$SITE" ] && recharger_nginx
      systemctl --no-block restart ia-console 2>/dev/null || true
      [ -x "${IA_BIN:-/usr/local/bin}/ia-stats" ] && "${IA_BIN:-/usr/local/bin}/ia-stats" certificat || true
    fi ;;
  *) sed -n '2,30p' "$0"; exit 1 ;;
esac
