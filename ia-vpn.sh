#!/usr/bin/env bash
# Acces a distance par VPN WireGuard : Open WebUI, l'API, la console et SSH depuis l'exterieur,
# sans rien ouvrir d'autre sur Internet qu'un port UDP (chiffre, invisible sans cle).
#
#   ia-vpn activer [--adresse <nom ou IP publique>] [--port 51820]
#   ia-vpn desactiver
#   ia-vpn ajouter <nom>            nouvel appareil (telephone, portable) : affiche son QR code
#   ia-vpn supprimer <nom>          revoque l'appareil immediatement
#   ia-vpn qr <nom> [--svg]         QR code a scanner dans l'application WireGuard
#   ia-vpn conf <nom>               fichier de configuration de l'appareil (ordinateurs)
#   ia-vpn liste [--json]           appareils, derniere connexion, volume echange
#   ia-vpn etat [--json]
#
# Reseau du VPN : 10.88.0.0/24, la machine est 10.88.0.1 (https://10.88.0.1:8443 pour la console,
# http://10.88.0.1:3000 pour Open WebUI). Les appareils ne joignent que la machine, pas le reste du
# reseau local, et leur trafic Internet ne passe pas par le VPN.
# A faire une fois sur la box : rediriger le port UDP (51820) vers cette machine.
# Cles et appareils dans /etc/ia/vpn (compris dans les sauvegardes) ; /etc/wireguard/wg-ia.conf en est
# regenere.
set -euo pipefail
ETC=${IA_ETC:-/etc/ia}
WG=${IA_WG_DIR:-/etc/wireguard}
DOSSIER=$ETC/vpn
CLIENTS=$DOSSIER/clients.tsv
INTERFACE=wg-ia
RESEAU=10.88.0
# shellcheck source=/dev/null
[ -f "$ETC/station.conf" ] && . "$ETC/station.conf"
IA_VPN=${IA_VPN:-non}
IA_VPN_PORT=${IA_VPN_PORT:-51820}
IA_VPN_ADRESSE=${IA_VPN_ADRESSE:-}
TEST=${IA_VPN_TEST:-}

fixer_station() { # fixer_station CLE VALEUR
  local f="$ETC/station.conf"
  if grep -q "^$1=" "$f" 2>/dev/null; then sed -i "s|^$1=.*|$1=\"$2\"|" "$f"; else echo "$1=\"$2\"" >> "$f"; fi
}
racine() { [ "$(id -u)" = 0 ] || [ -n "$TEST" ] || { echo "Lancez avec sudo." >&2; exit 1; }; }
nom_valide() { [[ "${1:-}" =~ ^[A-Za-z0-9_-]{1,32}$ ]] || { echo "Nom : lettres, chiffres, - et _ (32 au plus)." >&2; exit 1; }; }
existe() { [ -f "$CLIENTS" ] && cut -f1 "$CLIENTS" | grep -qxF "$1"; }

cles_serveur() {
  mkdir -p "$WG" "$DOSSIER"; chmod 700 "$WG" "$DOSSIER"
  if [ ! -s "$DOSSIER/serveur.cle" ]; then (umask 077; wg genkey > "$DOSSIER/serveur.cle"); fi
  wg pubkey < "$DOSSIER/serveur.cle"
}

ecrire_serveur() { # configuration de l'interface, regeneree depuis la liste des appareils
  local nom ip pub psk _date
  (umask 077
   {
     echo "# Genere par ia-vpn : ne pas modifier a la main"
     echo "[Interface]"
     echo "Address = $RESEAU.1/24"
     echo "ListenPort = $IA_VPN_PORT"
     echo "PrivateKey = $(cat "$DOSSIER/serveur.cle")"
     if [ -f "$CLIENTS" ]; then
       while IFS=$'\t' read -r nom ip pub psk _date; do
         [ -n "$nom" ] || continue
         printf '\n# %s\n[Peer]\nPublicKey = %s\nPresharedKey = %s\nAllowedIPs = %s/32\n' "$nom" "$pub" "$psk" "$ip"
       done < "$CLIENTS"
     fi
   } > "$WG/$INTERFACE.conf")
}

recharger() { # appareils ajoutes ou retires sans couper les connexions en cours
  [ -n "$TEST" ] && return 0
  if ip link show "$INTERFACE" >/dev/null 2>&1; then
    wg syncconf "$INTERFACE" <(wg-quick strip "$INTERFACE")
  fi
}

adresse_publique() {
  [ -n "$IA_VPN_ADRESSE" ] && { echo "$IA_VPN_ADRESSE"; return; }
  curl -s -m 10 https://api.ipify.org 2>/dev/null | grep -E '^[0-9a-f.:]+$' || true
}

conf_client() { # conf_client <nom>
  cat "$DOSSIER/$1.conf"
}

parefeu() {
  local bin=${IA_BIN:-/usr/local/bin}
  [ -n "$TEST" ] && return 0
  if [ -x "$bin/ia-parefeu" ] && [ "${IA_PAREFEU:-oui}" = oui ]; then
    "$bin/ia-parefeu" appliquer --force >/dev/null || echo "ATTENTION : pare-feu non mis a jour (sudo ia-parefeu appliquer)." >&2
  fi
}

case "${1:-}" in
  activer)
    racine; shift
    while [ $# -gt 0 ]; do
      case "$1" in
        --adresse) IA_VPN_ADRESSE=${2:-}; shift ;;
        --port) IA_VPN_PORT=${2:-}; shift ;;
      esac; shift
    done
    [[ "$IA_VPN_PORT" =~ ^[0-9]{2,5}$ ]] && [ "$IA_VPN_PORT" -le 65535 ] || { echo "Port invalide." >&2; exit 1; }
    [ -z "$IA_VPN_ADRESSE" ] && IA_VPN_ADRESSE=$(adresse_publique)
    [[ "$IA_VPN_ADRESSE" =~ ^[A-Za-z0-9.:-]{1,253}$ ]] || { echo "Adresse publique inconnue : indiquez le nom ou l'adresse IP publique de votre connexion (--adresse)." >&2; exit 1; }
    command -v wg >/dev/null || { echo "WireGuard absent : sudo apt install wireguard-tools" >&2; exit 1; }
    cles_serveur >/dev/null
    fixer_station IA_VPN oui; fixer_station IA_VPN_PORT "$IA_VPN_PORT"; fixer_station IA_VPN_ADRESSE "$IA_VPN_ADRESSE"
    ecrire_serveur
    if [ -z "$TEST" ]; then
      systemctl enable "wg-quick@$INTERFACE" >/dev/null 2>&1
      systemctl restart "wg-quick@$INTERFACE" || { echo "Le VPN ne demarre pas : journalctl -u wg-quick@$INTERFACE" >&2; exit 1; }
    fi
    IA_VPN=oui parefeu
    echo "VPN actif : $IA_VPN_ADRESSE, port UDP $IA_VPN_PORT."
    echo "Sur votre box : redirigez le port UDP $IA_VPN_PORT vers cette machine. Puis ajoutez un appareil." ;;
  desactiver)
    racine
    [ -z "$TEST" ] && systemctl disable --now "wg-quick@$INTERFACE" >/dev/null 2>&1 || true
    fixer_station IA_VPN non
    IA_VPN=non parefeu
    echo "VPN desactive (les appareils sont gardes : ils refonctionneront a la reactivation)." ;;
  ajouter)
    racine; nom_valide "${2:-}"; nom=$2
    existe "$nom" && { echo "Un appareil porte deja ce nom." >&2; exit 1; }
    [ -n "$IA_VPN_ADRESSE" ] || { echo "Activez d'abord le VPN (adresse publique)." >&2; exit 1; }
    pub_serveur=$(cles_serveur)
    pris=$( [ -f "$CLIENTS" ] && cut -f2 "$CLIENTS" | sed "s/^$RESEAU\.//" || true)
    n=2; while grep -qx "$n" <<< "$pris"; do n=$((n + 1)); done
    [ "$n" -le 254 ] || { echo "254 appareils au plus." >&2; exit 1; }
    prive=$(wg genkey); pub=$(wg pubkey <<< "$prive"); psk=$(wg genpsk)
    (umask 077
     printf '%s\t%s\t%s\t%s\t%s\n' "$nom" "$RESEAU.$n" "$pub" "$psk" "$(date '+%F %H:%M')" >> "$CLIENTS"
     cat > "$DOSSIER/$nom.conf" <<EOF
# IA-Station : appareil « $nom » (application WireGuard)
[Interface]
PrivateKey = $prive
Address = $RESEAU.$n/32

[Peer]
PublicKey = $pub_serveur
PresharedKey = $psk
Endpoint = $IA_VPN_ADRESSE:$IA_VPN_PORT
# Seule la machine passe par le VPN : le reste de votre trafic ne change pas
AllowedIPs = $RESEAU.1/32
PersistentKeepalive = 25
EOF
    )
    ecrire_serveur; recharger
    echo "Appareil « $nom » ajoute ($RESEAU.$n). Scannez ce QR code dans l'application WireGuard :"
    qrencode -t ansiutf8 < "$DOSSIER/$nom.conf" 2>/dev/null || true
    echo "Ensuite : console https://$RESEAU.1:8443, Open WebUI http://$RESEAU.1:3000, API https://$RESEAU.1/v1" ;;
  supprimer)
    racine; nom_valide "${2:-}"
    existe "$2" || { echo "Appareil introuvable." >&2; exit 1; }
    awk -F'\t' -v n="$2" '$1 != n' "$CLIENTS" > "$CLIENTS.tmp" && cat "$CLIENTS.tmp" > "$CLIENTS" && rm -f "$CLIENTS.tmp"
    rm -f "$DOSSIER/$2.conf"
    ecrire_serveur; recharger
    echo "Appareil « $2 » revoque : il ne peut plus se connecter." ;;
  qr)
    racine; nom_valide "${2:-}"; [ -f "$DOSSIER/$2.conf" ] || { echo "Appareil introuvable." >&2; exit 1; }
    if [ "${3:-}" = --svg ]; then qrencode -t SVG -o - < "$DOSSIER/$2.conf"; else qrencode -t ansiutf8 < "$DOSSIER/$2.conf"; fi ;;
  conf)
    racine; nom_valide "${2:-}"; [ -f "$DOSSIER/$2.conf" ] || { echo "Appareil introuvable." >&2; exit 1; }
    conf_client "$2" ;;
  liste)
    racine
    declare -A poignee recu envoye
    if [ -z "$TEST" ] && ip link show "$INTERFACE" >/dev/null 2>&1; then
      while IFS=$'\t' read -r pub _psk _ep _ips derniere rx tx _ka; do
        poignee[$pub]=$derniere; recu[$pub]=$rx; envoye[$pub]=$tx
      done < <(wg show "$INTERFACE" dump | tail -n +2)
    fi
    json=(); maintenant=$(date +%s)
    if [ -f "$CLIENTS" ]; then
      while IFS=$'\t' read -r nom ip pub _psk date; do
        [ -n "$nom" ] || continue
        p=${poignee[$pub]:-0}
        if [ "${2:-}" = --json ]; then
          json+=("{\"nom\": \"$nom\", \"ip\": \"$ip\", \"cree\": \"$date\", \"derniere\": $p, \"il_y_a\": $(( p > 0 ? maintenant - p : -1 )), \"recu\": ${recu[$pub]:-0}, \"envoye\": ${envoye[$pub]:-0}}")
        else
          printf '%-20s %-12s cree le %s  %s\n' "$nom" "$ip" "$date" "$( [ "$p" -gt 0 ] && echo "derniere connexion il y a $(( (maintenant - p) / 60 )) min" || echo "jamais connecte")"
        fi
      done < "$CLIENTS"
    fi
    if [ "${2:-}" = --json ]; then (IFS=,; echo "[${json[*]}]"); fi ;;
  etat)
    actif=false; [ -z "$TEST" ] && ip link show "$INTERFACE" >/dev/null 2>&1 && actif=true
    nb=0; [ -f "$CLIENTS" ] && nb=$(grep -c . "$CLIENTS" || true)
    if [ "${2:-}" = --json ]; then
      printf '{"active": %s, "interface": %s, "adresse": "%s", "port": "%s", "appareils": %s, "machine": "%s.1", "wireguard": %s}\n' \
        "$( [ "$IA_VPN" = oui ] && echo true || echo false)" "$actif" "$IA_VPN_ADRESSE" "$IA_VPN_PORT" "$nb" "$RESEAU" \
        "$(command -v wg >/dev/null && echo true || echo false)"
    else
      echo "VPN : $( [ "$IA_VPN" = oui ] && echo "actif ($IA_VPN_ADRESSE, UDP $IA_VPN_PORT), interface $( [ "$actif" = true ] && echo montee || echo absente)" || echo desactive), $nb appareil(s)."
    fi ;;
  *) sed -n '2,20p' "$0"; exit 1 ;;
esac
