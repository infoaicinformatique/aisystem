#!/usr/bin/env bash
# Pare-feu d'IA-Station (nftables) : SSH, la console, l'API, Open WebUI et Grafana ne sont accessibles
# que depuis les reseaux autorises, comme n8n (ia-n8n) ; la base de donnees (ia-base) seulement depuis ses clients declares ;
# tous les autres ports sont fermes.
#
#   ia-parefeu appliquer [--client IP] [--force]   (re)charge les regles depuis /etc/ia/station.conf
#   ia-parefeu etat [--json]                       regles en place, ports ouverts, connexions refusees
#   ia-parefeu desactiver                          retire les regles (tout redevient accessible)
#
# Reglages (/etc/ia/station.conf, modifiables dans la console) :
#   IA_PAREFEU               oui | non
#   IA_PAREFEU_RESEAUX       local : reseaux prives (box, entreprise, VPN type Tailscale)
#                            tout  : n'importe quelle adresse
#                            ou une liste d'adresses et de reseaux separes par des espaces
#   IA_PAREFEU_API_PARTOUT   oui | non : l'API (protegee par cle) reste accessible depuis n'importe ou
#   IA_VPN, IA_VPN_PORT      VPN WireGuard (ia-vpn) : port UDP ouvert, appareils du VPN autorises
#
# Securite contre l'enfermement dehors : « appliquer » refuse des regles qui couperaient l'adresse
# donnee par --client (la console passe celle du navigateur) ou, sans --client, celle des sessions
# SSH en cours. --force passe outre. Les connexions deja etablies ne sont jamais coupees.
# Ni la boucle locale, ni les conteneurs Docker, ni les connexions sortantes ne sont filtres.
# Les listes de reseaux sont volontairement decoupees par le shell (un argument par reseau)
# shellcheck disable=SC2046
set -euo pipefail
ETC=${IA_ETC:-/etc/ia}
TABLE=ia_station
LOCAL4="10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 100.64.0.0/10 169.254.0.0/16"
LOCAL6="fe80::/10 fc00::/7"

[ "$(id -u)" = 0 ] || { echo "Lancez avec sudo." >&2; exit 1; }
# shellcheck source=/dev/null
[ -f "$ETC/station.conf" ] && . "$ETC/station.conf"
IA_PAREFEU=${IA_PAREFEU:-oui}
IA_PAREFEU_RESEAUX=${IA_PAREFEU_RESEAUX:-local}
IA_PAREFEU_API_PARTOUT=${IA_PAREFEU_API_PARTOUT:-non}

reseaux() { # liste des reseaux autorises, separes par des espaces
  case "$IA_PAREFEU_RESEAUX" in
    local) echo "$LOCAL4 $LOCAL6" ;;
    tout)  echo "0.0.0.0/0 ::/0" ;;
    *)     echo "$IA_PAREFEU_RESEAUX" ;;
  esac
}

# classer <reseaux...> : 2 lignes (IPv4 puis IPv6, separes par des virgules) ; refuse une adresse invalide
classer() {
  python3 -I - "$@" <<'EOF'
import ipaddress, sys
v4, v6 = [], []
for x in sys.argv[1:]:
    try:
        n = ipaddress.ip_network(x, strict=False)
    except ValueError:
        sys.exit(f"Adresse ou reseau invalide : {x}")
    (v4 if n.version == 4 else v6).append(str(n))
print(", ".join(v4)); print(", ".join(v6))
EOF
}

# hors_reseaux <ip> <reseaux...> : vrai si l'adresse n'est dans aucun des reseaux
hors_reseaux() {
  python3 -I - "$@" <<'EOF'
import ipaddress, sys
ip = ipaddress.ip_address(sys.argv[1].split("%")[0])
if ip.version == 6 and ip.ipv4_mapped:
    ip = ip.ipv4_mapped
if ip.is_loopback:   # la boucle locale (tunnel SSH, navigateur sur la machine) n'est jamais filtree
    sys.exit(1)
reseaux = [ipaddress.ip_network(r, strict=False) for r in sys.argv[2:]]
sys.exit(0 if not any(ip.version == r.version and ip in r for r in reseaux) else 1)
EOF
}

ports_ssh() {
  local p; p=$(sshd -T 2>/dev/null | awk '$1 == "port" {print $2}' | sort -un | paste -sd, - | sed 's/,/, /g')
  echo "${p:-22}"
}
port_console() {
  local p; p=$(sed -n 's/^IA_CONSOLE_PORT="\{0,1\}\([0-9]*\).*/\1/p' "$ETC/console.conf" 2>/dev/null)
  echo "${p:-8443}"
}

ports_reseaux() { # ports ouverts aux seuls reseaux autorises
  local p; p="$(ports_ssh), $(port_console)"
  [ "${IA_WEBUI:-oui}" = oui ] && p="$p, 3000"
  [ "${IA_STATS:-non}" = oui ] && p="$p, 3001"
  [ "${IA_N8N:-non}" = oui ] && p="$p, ${IA_N8N_PORT:-5678}"
  [ "${IA_IMAGES:-non}" = oui ] && [ "${IA_IMAGES_INTERFACE:-non}" = oui ] && p="$p, 8188"
  [ "$IA_PAREFEU_API_PARTOUT" = oui ] || p="$p$(ports_api)"
  echo "$p"
}
ports_api() { # ", 443" ou ", 443, 8080", vide si l'API est desactivee
  [ "${IA_API:-oui}" = oui ] || return 0
  printf ', %s' "${IA_API_PORT:-443}"
  [ "${IA_API_HTTP:-non}" = oui ] && printf ', 8080'
  return 0
}

regles() {
  local v4 v6 partout vpn
  { read -r v4; read -r v6; } < <(classer $(reseaux))
  partout=""; [ "$IA_PAREFEU_API_PARTOUT" = oui ] && partout=$(ports_api | sed 's/^, //')
  [ -n "$partout" ] && partout="tcp dport { $partout } accept"
  # VPN WireGuard (ia-vpn) : son port UDP ouvert a tous (sans cle, il ne repond meme pas), et les
  # appareils du VPN accedent aux memes services que le reseau local
  vpn=""
  if [ "${IA_VPN:-non}" = oui ]; then
    vpn="udp dport ${IA_VPN_PORT:-51820} accept
    iifname \"wg-ia\" tcp dport { $(ports_reseaux)$( [ "$IA_PAREFEU_API_PARTOUT" != oui ] || ports_api) } accept"
  fi
  # Base de donnees (ia-base) : ouverte seulement aux clients declares (n8n...), quel que soit le reseau
  local base="" b4 b6
  if [ "${IA_BASE:-non}" = oui ] && [ -n "${IA_BASE_CLIENTS:-}" ]; then
    { read -r b4; read -r b6; } < <(classer $IA_BASE_CLIENTS)
    [ -n "$b4" ] && base="ip saddr { $b4 } tcp dport ${IA_BASE_PORT:-5432} accept"
    [ -n "$b6" ] && base="$base
    ip6 saddr { $b6 } tcp dport ${IA_BASE_PORT:-5432} accept"
  fi
  [ -n "$v4" ] && v4=" elements = { $v4 };"
  [ -n "$v6" ] && v6=" elements = { $v6 };"
  cat <<EOF
table inet $TABLE
delete table inet $TABLE
table inet $TABLE {
  counter refuses { }
  counter ssh_freines { }
  set reseaux4 { type ipv4_addr; flags interval; auto-merge;$v4 }
  set reseaux6 { type ipv6_addr; flags interval; auto-merge;$v6 }

  chain entree {
    type filter hook input priority filter; policy drop;
    iif "lo" accept
    ct state established,related accept
    ct state invalid drop
    iifname "docker0" accept
    iifname "br-*" accept
    meta l4proto { icmp, ipv6-icmp } accept
    udp sport 67 udp dport 68 accept
    ip6 saddr fe80::/10 udp dport 546 accept
    # SSH : au-dela de 6 nouvelles connexions par minute depuis une meme adresse, les suivantes
    # sont refusees (devinette de mots de passe) ; les connexions etablies ne sont pas concernees
    tcp dport { $(ports_ssh) } ct state new meter ia_ssh4 size 65535 { ip saddr timeout 2m limit rate over 6/minute burst 4 packets } counter name "ssh_freines" drop
    tcp dport { $(ports_ssh) } ct state new meter ia_ssh6 size 65535 { ip6 saddr timeout 2m limit rate over 6/minute burst 4 packets } counter name "ssh_freines" drop
    ip saddr @reseaux4 tcp dport { $(ports_reseaux) } accept
    # mDNS : nom <machine>.local (avahi) pour les reseaux autorises
    ip saddr @reseaux4 udp dport 5353 accept
    ip6 saddr @reseaux6 udp dport 5353 accept
    ip6 saddr @reseaux6 tcp dport { $(ports_reseaux) } accept
    $partout
    $base
    $vpn
    counter name "refuses" drop
  }

  # Un port publie par Docker sur 127.0.0.1 ne doit pas etre joignable depuis le reseau
  chain avant {
    type filter hook prerouting priority raw; policy accept;
    iif != "lo" ip daddr 127.0.0.0/8 drop
  }
}
EOF
}

clients_ssh() { # adresses des sessions SSH en cours
  local p
  for p in $(ports_ssh | tr -d ' ' | tr , ' '); do
    ss -Htn state established "( sport = :$p )" 2>/dev/null | awk '{print $NF}' | sed 's/:[0-9]*$//; s/^\[//; s/\]$//'
  done | sort -u
}

appliquer() {
  local client="" force=0 ip
  while [ $# -gt 0 ]; do
    case "$1" in --client) client=${2:?adresse manquante}; shift ;; --force) force=1 ;; esac; shift
  done
  if [ "$IA_PAREFEU" != oui ]; then desactiver; return; fi
  command -v nft >/dev/null || { echo "nftables absent : sudo apt install nftables" >&2; exit 1; }
  classer $(reseaux) >/dev/null
  if [ "$force" = 0 ]; then
    local a_verifier; a_verifier=${client:-$(clients_ssh)}
    for ip in $a_verifier; do
      if hors_reseaux "$ip" $(reseaux); then
        echo "Refuse : votre adresse $ip ne serait plus autorisee, vous ne pourriez plus vous reconnecter." >&2
        echo "Ajoutez-la aux reseaux autorises (ou relancez avec --force)." >&2
        exit 3
      fi
    done
  fi
  local fichier; fichier=$(mktemp)
  regles > "$fichier"
  if ! nft -f "$fichier"; then rm -f "$fichier"; echo "Regles refusees par nftables." >&2; exit 1; fi
  rm -f "$fichier"
  echo "Pare-feu actif. Reseaux autorises : $IA_PAREFEU_RESEAUX. Ports : $(ports_reseaux)$( [ "$IA_PAREFEU_API_PARTOUT" = oui ] && echo " ; API$(ports_api | sed 's/^,/ :/') ouverte a tous")."
}

desactiver() {
  nft delete table inet "$TABLE" 2>/dev/null || true
  echo "Pare-feu desactive : tous les ports en ecoute sont accessibles."
}

actif() { nft list table inet "$TABLE" >/dev/null 2>&1; }
refuses() { compteur refuses; }
compteur() { nft list counter inet "$TABLE" "$1" 2>/dev/null | awk '/packets/ {for (i = 1; i < NF; i++) if ($i == "packets") print $(i+1)}'; }

case "${1:-}" in
  appliquer) shift; appliquer "$@" ;;
  desactiver) desactiver ;;
  etat)
    if [ "${2:-}" = --json ]; then
      python3 -I - "$(actif && echo true || echo false)" "$IA_PAREFEU" "$IA_PAREFEU_RESEAUX" "$IA_PAREFEU_API_PARTOUT" \
        "$(ports_reseaux)" "$(ports_api | sed 's/^, //')" "$(refuses)" "$(command -v nft >/dev/null && echo true || echo false)" \
        "$(compteur ssh_freines)" <<'EOF'
import json, sys
actif, regle, reseaux, partout, ports, api, refuses, nft, ssh = sys.argv[1:10]
print(json.dumps({"actif": actif == "true", "souhaite": regle == "oui", "reseaux": reseaux, "api_partout": partout == "oui",
                  "ports": ports, "ports_api": api, "refuses": int(refuses or 0), "nftables": nft == "true",
                  "ssh_freines": int(ssh or 0)}, ensure_ascii=False))
EOF
      exit 0
    fi
    if actif; then
      echo "Pare-feu actif. Reseaux autorises : $IA_PAREFEU_RESEAUX ($(reseaux))."
      echo "Ports ouverts a ces reseaux : $(ports_reseaux)"
      [ "$IA_PAREFEU_API_PARTOUT" = oui ] && echo "API ouverte a tous (protegee par cle) : port(s)$(ports_api | sed 's/^,//')"
      [ "${IA_BASE:-non}" = oui ] && [ -n "${IA_BASE_CLIENTS:-}" ] && echo "Base de donnees (port ${IA_BASE_PORT:-5432}) ouverte a : $IA_BASE_CLIENTS"
      echo "Connexions refusees depuis l'activation : $(refuses) (dont SSH freine : $(compteur ssh_freines))"
    else
      echo "Pare-feu inactif$( [ "$IA_PAREFEU" = oui ] && echo " (alors qu'il devrait l'etre : sudo ia-parefeu appliquer)")."
    fi
    ;;
  *) sed -n '2,20p' "$0"; exit 1 ;;
esac
