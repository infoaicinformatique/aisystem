#!/usr/bin/env bash
# Acces a l'API (compatible OpenAI) depuis d'autres machines, via une passerelle nginx.
#
#   ia-api appliquer             (re)genere la configuration nginx depuis /etc/ia/station.conf
#   ia-api cles                  liste les cles (noms et debut de la cle)
#   ia-api cle-creer <nom>       cree une cle et l'affiche (une seule fois)
#   ia-api cle-supprimer <nom>   revoque une cle immediatement
#   ia-api certificat            regenere le certificat HTTPS (adresses IP actuelles incluses)
#
# vLLM reste en ecoute sur 127.0.0.1:8000 (commande ia, Open WebUI, scripts locaux).
# La passerelle n'expose que /v1/* et /health, uniquement avec une cle valide
# (en-tete « Authorization: Bearer <cle> »), en streaming, et journalise le nom de la cle.
#
# Reglages (/etc/ia/station.conf) :
#   IA_API         oui | non   passerelle active (defaut : oui ; sans cle creee, tout est refuse)
#   IA_API_PORT    port HTTPS  (defaut : 443)
#   IA_API_HTTP    oui | non   ecoute aussi en HTTP non chiffre sur le port 8080 (defaut : non)
set -euo pipefail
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
  if [ -n "${IA_NGINX_TEST:-}" ]; then "$IA_NGINX_TEST"; sleep 1; return; fi   # utilise par les tests
  nginx -t -q && systemctl reload nginx 2>/dev/null || systemctl restart nginx
  sleep 1   # le rechargement est asynchrone : la cle creee ou revoquee est effective au retour
}

parefeu() { # les ports ouverts suivent la configuration de l'API
  local bin=${IA_BIN:-/usr/local/bin}
  if [ -z "${IA_NGINX_TEST:-}" ] && [ -x "$bin/ia-parefeu" ] && [ "${IA_PAREFEU:-non}" = oui ]; then
    "$bin/ia-parefeu" appliquer --force >/dev/null || echo "ATTENTION : pare-feu non mis a jour (sudo ia-parefeu appliquer)." >&2
  fi
  return 0
}

ecrire_carte() { # table « en-tete Authorization -> nom de la cle » lue par nginx
  local nom cle
  umask 077
  : > "$CARTE.tmp"
  if [ -f "$CLES" ]; then
    while IFS=$'\t' read -r nom cle _; do
      [ -n "$nom" ] && printf '"Bearer %s" "%s";\n' "$cle" "$nom" >> "$CARTE.tmp"
    done < "$CLES"
  fi
  mv "$CARTE.tmp" "$CARTE"
}

appliquer() {
  ecrire_carte
  if [ "$IA_API" != oui ]; then
    rm -f "$SITE"; recharger_nginx; parefeu; echo "API distante desactivee."; return
  fi
  local http=""
  [ "$IA_API_HTTP" = oui ] && http="    listen 8080;"
  umask 022
  cat > "$SITE" <<EOF
# IA-Station : passerelle API (genere par ia-api, ne pas modifier a la main)
# Les cles (« Bearer sk-ia-... », 53 caracteres) depassent la taille par defaut de la table
map_hash_bucket_size 128;
map \$http_authorization \$ia_cle_nom {
    default "";
    include $CARTE;
}
log_format ia_api '\$time_iso8601 \$remote_addr cle=\$ia_cle_nom "\$request" \$status \$body_bytes_sent \$request_time';

server {
    listen $IA_API_PORT ssl http2;
$http
    server_name _;
    ssl_certificate     $ETC/console.crt;
    ssl_certificate_key $ETC/console.key;
    ssl_protocols TLSv1.2 TLSv1.3;
    access_log /var/log/nginx/ia-api.log ia_api;
    client_max_body_size 64m;
    default_type application/json;

    location = /health { proxy_pass http://127.0.0.1:8000/health; }

    location /v1/ {
        if (\$ia_cle_nom = "") {
            return 401 '{"error":{"message":"Cle API absente ou invalide (en-tete Authorization: Bearer <cle>)","type":"invalid_request_error","code":"invalid_api_key"}}';
        }
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Connection "";
        proxy_set_header Authorization "";
        proxy_set_header X-Forwarded-For \$remote_addr;
        # Streaming : chaque morceau de reponse est transmis immediatement
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 3600s;
        proxy_send_timeout 3600s;
    }

    location / { return 404 '{"error":{"message":"Seules les routes /v1/ sont disponibles"}}'; }
}
EOF
  recharger_nginx
  parefeu
  echo "API distante active : https://<adresse>:$IA_API_PORT/v1$( [ "$IA_API_HTTP" = oui ] && echo " (et http://<adresse>:8080/v1)")"
}

nom_valide() { [[ "${1:-}" =~ ^[A-Za-z0-9_-]{1,32}$ ]] || { echo "Nom invalide : lettres, chiffres, - et _ (32 max)." >&2; exit 1; }; }

case "${1:-}" in
  appliquer) appliquer ;;
  cles)
    [ -s "$CLES" ] || { echo "Aucune cle."; exit 0; }
    while IFS=$'\t' read -r nom cle date; do printf '%-32s %s...  creee le %s\n' "$nom" "${cle:0:12}" "$date"; done < "$CLES" ;;
  cle-creer)
    nom_valide "${2:-}"
    if [ -f "$CLES" ] && cut -f1 "$CLES" | grep -qxF "$2"; then echo "Une cle porte deja ce nom." >&2; exit 1; fi
    cle="sk-ia-$(head -c 32 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 40)"
    umask 077; printf '%s\t%s\t%s\n' "$2" "$cle" "$(date '+%F %H:%M')" >> "$CLES"
    if ! appliquer >/dev/null; then
      # nginx a refuse la configuration : la cle est annulee (la passerelle reste fermee)
      awk -F'\t' -v n="$2" '$1 != n' "$CLES" > "$CLES.tmp" && cat "$CLES.tmp" > "$CLES" && rm -f "$CLES.tmp"
      ecrire_carte; echo "Echec de la configuration nginx : cle non creee." >&2; exit 1
    fi
    echo "$cle" ;;
  cle-supprimer)
    nom_valide "${2:-}"
    [ -f "$CLES" ] && cut -f1 "$CLES" | grep -qxF "$2" || { echo "Cle introuvable." >&2; exit 1; }
    awk -F'\t' -v n="$2" '$1 != n' "$CLES" > "$CLES.tmp" && cat "$CLES.tmp" > "$CLES" && rm -f "$CLES.tmp"
    appliquer >/dev/null
    echo "Cle « $2 » revoquee." ;;
  certificat)
    # Valable pour le nom de la machine, localhost et toutes ses adresses IP actuelles
    san="DNS:$(hostname),DNS:localhost,IP:127.0.0.1"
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
  *) sed -n '2,17p' "$0"; exit 1 ;;
esac
