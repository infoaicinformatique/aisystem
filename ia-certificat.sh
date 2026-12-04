#!/usr/bin/env bash
# Certificat HTTPS reconnu par les navigateurs (plus d'avertissement de securite), en plus du
# certificat auto-signe qui reste utilise pour l'adresse IP et le nom <machine>.local.
#
#   ia-certificat etat [--json]
#   ia-certificat tailscale [--cle-auth <cle> | --cle-auth-fichier <fichier>]
#        installe Tailscale (reseau prive : acces a distance sans ouvrir de port) et obtient un
#        certificat pour <machine>.<reseau>.ts.net ; sans cle d'authentification, affiche le lien de
#        connexion a ouvrir, puis relancer la commande une fois connecte
#   ia-certificat letsencrypt <domaine> --email <adresse> --dns cloudflare|ovh
#        certificat Let's Encrypt pour votre propre nom de domaine, verifie par le DNS (aucun port a
#        ouvrir) ; acces au DNS : /etc/ia/certbot-<fournisseur>.ini (droits 600, voir README)
#   ia-certificat renouveler    renouvelle si besoin (chaque jour, ia-certificat.timer)
#   ia-certificat retirer       revient au seul certificat auto-signe
#
# Le certificat reconnu sert au nom choisi (SNI) : console (port 8443) et API distante (port 443).
# Fichiers : /etc/ia/public.crt, /etc/ia/public.key, reglages dans /etc/ia/certificat.conf.
set -euo pipefail
ETC=${IA_ETC:-/etc/ia}
BIN=${IA_BIN:-/usr/local/bin}
CONF=$ETC/certificat.conf
CRT=$ETC/public.crt
CLE=$ETC/public.key
LE_NOM=ia-station

valeur() { [ -f "$CONF" ] || return 0; sed -n "s/^$1=\"\{0,1\}\([^\"]*\)\"\{0,1\}$/\1/p" "$CONF" | tail -1; }
racine() { [ "$(id -u)" = 0 ] || [ -n "${IA_TEST:-}" ] || { echo "Lancez avec sudo." >&2; exit 1; }; }

ecrire_conf() { # ecrire_conf <source> <domaine> [dns] [email]
  umask 022
  cat > "$CONF" <<EOF
# Certificat HTTPS reconnu (genere par ia-certificat)
IA_CERT_SOURCE="$1"
IA_CERT_DOMAINE="$2"
IA_CERT_DNS="${3:-}"
IA_CERT_EMAIL="${4:-}"
EOF
}

# Recharge les services qui presentent le certificat (nginx pour l'API, la console)
recharger() {
  [ -n "${IA_TEST:-}" ] && { echo "[test] rechargement de nginx et de la console"; return 0; }
  if [ -x "$BIN/ia-api" ] && grep -q '^IA_API="\{0,1\}oui' "$ETC/station.conf" 2>/dev/null; then
    "$BIN/ia-api" appliquer >/dev/null 2>&1 || echo "API distante : configuration nginx non rechargee (sudo ia-api appliquer)." >&2
  fi
  systemctl --no-block restart ia-console 2>/dev/null || true
}

# Copie un certificat (chaine complete) et sa cle s'ils sont valides ; 0 si quelque chose a change
installer_fichiers() { # installer_fichiers <crt> <cle>
  openssl x509 -in "$1" -noout >/dev/null 2>&1 || { echo "Certificat illisible : $1" >&2; return 2; }
  if cmp -s "$1" "$CRT" && cmp -s "$2" "$CLE"; then return 1; fi
  install -m 644 "$1" "$CRT.tmp" && install -m 600 "$2" "$CLE.tmp"
  mv -f "$CRT.tmp" "$CRT"; mv -f "$CLE.tmp" "$CLE"
  return 0
}

expiration() { openssl x509 -in "$CRT" -noout -enddate 2>/dev/null | cut -d= -f2; }

# ------------------------------------------------------------------ Tailscale
installer_tailscale() {
  command -v tailscale >/dev/null && return 0
  echo "Installation de Tailscale (depot officiel pkgs.tailscale.com)..."
  . /etc/os-release
  curl -fsSL "https://pkgs.tailscale.com/stable/ubuntu/$VERSION_CODENAME.noarmor.gpg" -o /usr/share/keyrings/tailscale-archive-keyring.gpg
  echo "deb [signed-by=/usr/share/keyrings/tailscale-archive-keyring.gpg] https://pkgs.tailscale.com/stable/ubuntu $VERSION_CODENAME main" \
    > /etc/apt/sources.list.d/tailscale.list
  apt-get update -qq -o Dir::Etc::sourcelist=sources.list.d/tailscale.list -o Dir::Etc::sourceparts=- -o APT::Get::List-Cleanup=0
  DEBIAN_FRONTEND=noninteractive apt-get install -y -q tailscale >/dev/null
  systemctl enable --now tailscaled >/dev/null
}

statut_ts() { tailscale status --json 2>/dev/null || echo '{}'; }

cmd_tailscale() {
  racine
  local cle="" fichier_cle="" etat domaine lien tmp
  # La cle ne passe jamais en argument de tailscale (visible par tous dans « ps ») : par un fichier
  # root seulement, detruit a la fin. --cle-auth-fichier : fichier ecrit par la console.
  case "${1:-}" in
    --cle-auth) cle=${2:?cle d\'authentification manquante} ;;
    --cle-auth-fichier) fichier_cle=${2:?fichier manquant}; cle=x ;;
  esac
  if [ -n "$cle" ] && [ -z "$fichier_cle" ]; then
    fichier_cle=$(mktemp); chmod 600 "$fichier_cle"; printf '%s' "$cle" > "$fichier_cle"
  fi
  [ -n "$fichier_cle" ] && trap 'rm -f "$fichier_cle"' EXIT
  installer_tailscale
  etat=$(statut_ts | jq -r '.BackendState // "?"')
  if [ "$etat" != Running ]; then
    if [ -n "$cle" ]; then
      tailscale up --authkey "file:$fichier_cle" --hostname "$(hostname)" --timeout 60s >/dev/null
    else
      # Connexion interactive : le lien s'affiche dans l'etat de Tailscale
      timeout 15 tailscale up --hostname "$(hostname)" --timeout 10s >/dev/null 2>&1 || true
      lien=$(statut_ts | jq -r '.AuthURL // empty')
      if [ "$(statut_ts | jq -r '.BackendState // "?"')" != Running ]; then
        echo "Connectez la machine a votre reseau Tailscale en ouvrant ce lien :"
        echo "  ${lien:-(lien indisponible : sudo tailscale up)}"
        echo "Puis relancez : sudo ia-certificat tailscale (ou le bouton de la console)."
        exit 3
      fi
    fi
  fi
  [ -n "$fichier_cle" ] && rm -f "$fichier_cle"   # connexion faite : la cle n'a plus a rester sur le disque
  domaine=$(statut_ts | jq -r '.Self.DNSName // empty' | sed 's/\.$//')
  [ -n "$domaine" ] || { echo "Nom Tailscale introuvable (MagicDNS desactive ?)." >&2; exit 1; }
  tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
  if ! tailscale cert --cert-file "$tmp/crt" --key-file "$tmp/cle" "$domaine" >"$tmp/journal" 2>&1; then
    cat "$tmp/journal" >&2
    echo "Activez « HTTPS Certificates » dans la console d'administration Tailscale (page DNS), puis relancez." >&2
    exit 1
  fi
  installer_fichiers "$tmp/crt" "$tmp/cle" || true
  ecrire_conf tailscale "$domaine"
  recharger
  echo "Certificat reconnu installe pour $domaine (valable jusqu'au $(expiration))."
  echo "Console : https://$domaine:8443 · API : https://$domaine/v1 (depuis les appareils de votre reseau Tailscale)"
}

# ------------------------------------------------------------------ Let's Encrypt (DNS)
cmd_letsencrypt() {
  racine
  local domaine=${1:?domaine manquant} email="" dns="" ini paquet
  shift
  while [ $# -gt 0 ]; do
    case "$1" in
      --email) email=${2:-}; shift ;;
      --dns) dns=${2:-}; shift ;;
      *) echo "Option inconnue : $1" >&2; exit 1 ;;
    esac
    shift
  done
  [[ "$domaine" =~ ^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$ ]] || { echo "Domaine invalide : $domaine" >&2; exit 1; }
  [[ "$email" =~ ^[^@[:space:]]+@[^@[:space:]]+\.[^@[:space:]]+$ ]] || { echo "Adresse e-mail invalide (Let's Encrypt previent avant l'expiration)." >&2; exit 1; }
  case "$dns" in
    cloudflare) paquet=python3-certbot-dns-cloudflare ;;
    ovh)        paquet=python3-certbot-dns-ovh ;;
    *) echo "Fournisseur DNS : cloudflare ou ovh." >&2; exit 1 ;;
  esac
  ini=$ETC/certbot-$dns.ini
  [ -s "$ini" ] || { echo "Acces au DNS manquant : $ini (voir README, ou la console)." >&2; exit 1; }
  chmod 600 "$ini"
  if ! command -v certbot >/dev/null || ! dpkg -s "$paquet" >/dev/null 2>&1; then
    echo "Installation de certbot et du module $dns..."
    DEBIAN_FRONTEND=noninteractive apt-get install -y -q --no-install-recommends certbot "$paquet" >/dev/null
  fi
  echo "Demande du certificat pour $domaine (verification par le DNS, 1 a 2 minutes)..."
  certbot certonly --non-interactive --agree-tos -m "$email" --cert-name "$LE_NOM" -d "$domaine" \
    --authenticator "dns-$dns" "--dns-$dns-credentials" "$ini" "--dns-$dns-propagation-seconds" 60 \
    --deploy-hook "$BIN/ia-certificat installer-letsencrypt" --keep-until-expiring
  # Premier certificat : le crochet n'a tourne que s'il a ete delivre a l'instant
  ecrire_conf letsencrypt "$domaine" "$dns" "$email"
  installer_fichiers "/etc/letsencrypt/live/$LE_NOM/fullchain.pem" "/etc/letsencrypt/live/$LE_NOM/privkey.pem" || true
  recharger
  echo "Certificat Let's Encrypt installe pour $domaine (valable jusqu'au $(expiration)), renouvele automatiquement."
  echo "Faites pointer $domaine vers l'adresse de la machine (DNS local, box, ou VPN) : console https://$domaine:8443"
}

# ------------------------------------------------------------------ etat
cmd_etat() {
  local source domaine fin jours="" emetteur=""
  source=$(valeur IA_CERT_SOURCE); domaine=$(valeur IA_CERT_DOMAINE)
  if [ -n "$source" ] && [ -f "$CRT" ]; then
    fin=$(expiration)
    jours=$(( ( $(date -d "$fin" +%s) - $(date +%s) ) / 86400 ))
    emetteur=$(openssl x509 -in "$CRT" -noout -issuer 2>/dev/null | sed 's/.*O *= *\([^,]*\).*/\1/; s/^issuer=//')
  fi
  if [ "${1:-}" = --json ]; then
    jq -n --arg s "$source" --arg d "$domaine" --arg f "${fin:-}" --arg j "$jours" --arg e "$emetteur" \
      --arg dns "$(valeur IA_CERT_DNS)" --arg mail "$(valeur IA_CERT_EMAIL)" \
      --argjson ts "$(command -v tailscale >/dev/null && statut_ts | jq -c '{etat: .BackendState, nom: (.Self.DNSName // "" | rtrimstr(".")), lien: (.AuthURL // "")}' || echo null)" \
      '{source: $s, domaine: $d, expire: $f, jours_restants: ($j | tonumber? // null), emetteur: $e, dns: $dns, email: $mail, tailscale: $ts}'
  elif [ -n "$source" ]; then
    echo "Certificat reconnu ($source, $emetteur) pour $domaine : valable jusqu'au $fin ($jours jours)"
  else
    echo "Certificat auto-signe seulement (avertissement du navigateur). Voir : ia-certificat tailscale | letsencrypt"
  fi
}

case "${1:-}" in
  etat) shift; cmd_etat "$@" ;;
  tailscale) shift; cmd_tailscale "$@" ;;
  letsencrypt) shift; cmd_letsencrypt "$@" ;;
  installer-letsencrypt)   # crochet de certbot (premier certificat et renouvellements)
    racine
    if installer_fichiers "/etc/letsencrypt/live/$LE_NOM/fullchain.pem" "/etc/letsencrypt/live/$LE_NOM/privkey.pem"; then recharger; fi ;;
  renouveler)
    racine
    case "$(valeur IA_CERT_SOURCE)" in
      tailscale)
        tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
        if tailscale cert --cert-file "$tmp/crt" --key-file "$tmp/cle" "$(valeur IA_CERT_DOMAINE)" >/dev/null 2>&1 \
           && installer_fichiers "$tmp/crt" "$tmp/cle"; then
          recharger; echo "Certificat Tailscale renouvele (jusqu'au $(expiration))."
        fi ;;
      letsencrypt) certbot renew -q || echo "Renouvellement Let's Encrypt en echec : sudo certbot renew" >&2 ;;
      *) : ;;
    esac ;;
  retirer)
    racine
    [ "$(valeur IA_CERT_SOURCE)" = letsencrypt ] && command -v certbot >/dev/null && certbot delete --non-interactive --cert-name "$LE_NOM" >/dev/null 2>&1 || true
    rm -f "$CRT" "$CLE" "$CONF"
    recharger
    echo "Retour au seul certificat auto-signe. (Tailscale reste installe : sudo tailscale down pour le deconnecter.)" ;;
  *) sed -n '2,20p' "$0"; exit 1 ;;
esac
