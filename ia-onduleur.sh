#!/usr/bin/env bash
# Onduleur (UPS) d'IA-Station, via NUT (Network UPS Tools).
#
#   ia-onduleur detecter                 cherche un onduleur USB et le configure s'il y en a un
#   ia-onduleur configurer --pilote <p> --port <port>   onduleur serie ou reseau (SNMP...), a la main
#   ia-onduleur etat [--json]            charge, autonomie, charge electrique, secteur ou batterie
#   ia-onduleur appliquer                reprend le delai de /etc/ia/station.conf (IA_ONDULEUR_DELAI)
#   ia-onduleur desactiver               arrete la surveillance
#   ia-onduleur arreter                  arret propre (appele par NUT, ne pas lancer a la main)
#
# En cas de coupure de courant : apres IA_ONDULEUR_DELAI minutes sur batterie (5 par defaut ;
# 0 = attendre « batterie faible »), vLLM est arrete proprement puis la machine s'eteint, avant que
# la batterie ne soit vide. Si le courant revient avant, rien ne se passe. Les alertes (ia-alertes)
# previennent du passage sur batterie, de la batterie faible et de la perte de communication.
# Pour que la machine redemarre seule au retour du courant : dans le BIOS, « Restore on AC power loss »
# (ou « AC Back ») sur « Power On ».
set -euo pipefail
ETC=${IA_ETC:-/etc/ia}
NUT=${NUT_CONFPATH:-/etc/nut}
BIN=${IA_BIN:-/usr/local/bin}
UPS=onduleur@localhost

# Appele par upssched (sous l'utilisateur « nut ») quand le delai sur batterie est ecoule
if [ "${1:-}" = coupure ]; then
  logger -t ia-onduleur "Coupure de courant prolongee : arret de la machine demande" 2>/dev/null || true
  exec upsmon -c fsd
fi

[ "$(id -u)" = 0 ] || { echo "Lancez avec sudo." >&2; exit 1; }
# shellcheck source=/dev/null
[ -f "$ETC/station.conf" ] && . "$ETC/station.conf"
DELAI=${IA_ONDULEUR_DELAI:-5}

configure() { grep -q '^\[onduleur\]' "$NUT/ups.conf" 2>/dev/null; }

services() { # services <start|stop>
  [ -n "${IA_ONDULEUR_TEST:-}" ] && return 0
  if [ "$1" = start ]; then
    systemctl restart nut-driver-enumerator.service 2>/dev/null || true
    systemctl enable nut.target nut-driver.target nut-server.service nut-monitor.service >/dev/null 2>&1 || true
    systemctl restart nut-driver.target nut-server.service nut-monitor.service 2>/dev/null || true
  else
    systemctl disable --now nut-monitor.service nut-server.service nut-driver.target nut.target >/dev/null 2>&1 || true
  fi
}

ecrire_config() { # ecrire_config <lignes de la section [onduleur]>
  local section=$1 mdp
  mkdir -p "$NUT"
  mdp=$(head -c 24 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 24)
  umask 027
  echo "MODE=standalone" > "$NUT/nut.conf"
  printf '%s\n' "# IA-Station (genere par ia-onduleur)" "maxretry = 3" "" "[onduleur]" "$section" '    desc = "Onduleur IA-Station"' > "$NUT/ups.conf"
  printf '%s\n' "LISTEN 127.0.0.1 3493" > "$NUT/upsd.conf"
  printf '%s\n' "[ia-station]" "    password = $mdp" "    upsmon primary" > "$NUT/upsd.users"
  cat > "$NUT/upsmon.conf" <<EOF
# IA-Station (genere par ia-onduleur)
MONITOR $UPS 1 ia-station $mdp primary
MINSUPPLIES 1
SHUTDOWNCMD "$BIN/ia-onduleur arreter"
NOTIFYCMD /usr/sbin/upssched
POLLFREQ 5
POLLFREQALERT 5
DEADTIME 15
FINALDELAY 5
NOTIFYFLAG ONBATT SYSLOG+EXEC
NOTIFYFLAG ONLINE SYSLOG+EXEC
NOTIFYFLAG LOWBATT SYSLOG+EXEC
NOTIFYFLAG COMMBAD SYSLOG
NOTIFYFLAG COMMOK SYSLOG
NOTIFYFLAG SHUTDOWN SYSLOG
NOTIFYFLAG REPLBATT SYSLOG
EOF
  ecrire_upssched
}

ecrire_upssched() {
  {
    echo "# IA-Station (genere par ia-onduleur) : arret apres $DELAI minute(s) sur batterie"
    echo "CMDSCRIPT $BIN/ia-onduleur"
    echo "PIPEFN /run/nut/upssched.pipe"
    echo "LOCKFN /run/nut/upssched.lock"
    if [ "$DELAI" -gt 0 ]; then
      echo "AT ONBATT * START-TIMER coupure $(( DELAI * 60 ))"
      echo "AT ONLINE * CANCEL-TIMER coupure"
    fi
  } > "$NUT/upssched.conf"
  chgrp nut "$NUT"/*.conf "$NUT"/upsd.users 2>/dev/null || true
  chmod 640 "$NUT"/*.conf "$NUT"/upsd.users 2>/dev/null || true
}

case "${1:-}" in
  detecter)
    command -v nut-scanner >/dev/null || { echo "NUT absent : sudo apt install nut-server nut-client" >&2; exit 1; }
    trouve=$(timeout 60 nut-scanner -U -q 2>/dev/null | awk '/^\[/ {n++} n == 1 && /=/ {print}' || true)
    if [ -z "$trouve" ]; then
      echo "Aucun onduleur USB detecte (cable USB branche ? onduleur reseau : ia-onduleur configurer)."
      configure && echo "La configuration existante est conservee."
      exit 0
    fi
    ecrire_config "$(sed 's/^[[:space:]]*/    /' <<< "$trouve")"
    services start
    echo "Onduleur detecte et surveille : $(sed -n 's/.*driver = "\{0,1\}\([^"]*\)"\{0,1\}/\1/p' <<< "$trouve" | head -1)."
    echo "Arret propre apres $DELAI minute(s) sur batterie$( [ "$DELAI" = 0 ] && echo " (en fait : a la batterie faible)")." ;;
  configurer)
    shift; pilote="" port=""
    while [ $# -gt 0 ]; do case "$1" in --pilote) pilote=${2:-}; shift ;; --port) port=${2:-}; shift ;; esac; shift; done
    [[ "$pilote" =~ ^[a-z0-9_-]{2,40}$ ]] || { echo "Pilote NUT invalide (ex. usbhid-ups, snmp-ups, blazer_ser)." >&2; exit 1; }
    [[ "$port" =~ ^[A-Za-z0-9._/:@-]{1,200}$ ]] || { echo "Port invalide (ex. auto, /dev/ttyS0, 192.168.1.50)." >&2; exit 1; }
    ecrire_config "$(printf '    driver = "%s"\n    port = "%s"' "$pilote" "$port")"
    services start
    echo "Onduleur configure (pilote $pilote, port $port). Arret propre apres $DELAI minute(s) sur batterie." ;;
  appliquer)
    [[ "$DELAI" =~ ^[0-9]{1,3}$ ]] || { echo "Delai invalide : nombre de minutes." >&2; exit 1; }
    configure || { echo "Aucun onduleur configure."; exit 0; }
    ecrire_upssched
    [ -n "${IA_ONDULEUR_TEST:-}" ] || systemctl restart nut-monitor.service 2>/dev/null || true
    echo "Arret propre apres $DELAI minute(s) sur batterie$( [ "$DELAI" = 0 ] && echo " (en fait : a la batterie faible)")." ;;
  desactiver)
    services stop
    [ -f "$NUT/nut.conf" ] && echo "MODE=none" > "$NUT/nut.conf"
    rm -f "$NUT/ups.conf" "$NUT/upsmon.conf" "$NUT/upssched.conf" "$NUT/upsd.users"
    echo "Surveillance de l'onduleur desactivee." ;;
  arreter)
    # Appele par NUT (upsmon, en root) : vLLM s'arrete proprement, puis la machine
    logger -t ia-onduleur "Batterie de l'onduleur : arret propre de la machine" 2>/dev/null || true
    if [ -n "${IA_ONDULEUR_TEST:-}" ]; then echo "$(date '+%F %T') arret demande" >> "$IA_ONDULEUR_TEST"; exit 0; fi
    systemctl stop vllm 2>/dev/null || docker stop -t 30 vllm 2>/dev/null || true
    sync
    exec shutdown -h now "IA-Station : coupure de courant, arret avant que la batterie de l'onduleur ne soit vide" ;;
  etat)
    if ! configure; then
      [ "${2:-}" = --json ] && { echo '{"configure": false}'; exit 0; }
      echo "Aucun onduleur configure (sudo ia-onduleur detecter)."; exit 0
    fi
    valeurs=$(upsc "$UPS" 2>/dev/null || true)
    if [ "${2:-}" = --json ]; then
      python3 -I -c '
import json, sys
v = dict(l.split(": ", 1) for l in sys.stdin.read().splitlines() if ": " in l)
def n(k):
    try: return float(v[k])
    except (KeyError, ValueError): return None
statut = v.get("ups.status", "").split()
print(json.dumps({"configure": True, "joignable": bool(v), "secteur": "OL" in statut, "batterie": "OB" in statut,
    "batterie_faible": "LB" in statut, "remplacer": "RB" in statut, "statut": " ".join(statut),
    "charge": n("battery.charge"), "autonomie_s": n("battery.runtime"), "charge_electrique": n("ups.load"),
    "modele": " ".join(x for x in (v.get("device.mfr") or v.get("ups.mfr"), v.get("device.model") or v.get("ups.model")) if x),
    "delai_min": int(sys.argv[1])}, ensure_ascii=False))' "$DELAI" <<< "$valeurs" 2>/dev/null || echo '{"configure": true, "joignable": false}'
      exit 0
    fi
    [ -n "$valeurs" ] || { echo "Onduleur configure mais injoignable (cable ? sudo systemctl status nut-driver@onduleur)."; exit 0; }
    statut=$(sed -n 's/^ups.status: //p' <<< "$valeurs")
    case " $statut " in *" OB "*) etat="SUR BATTERIE" ;; *" OL "*) etat="secteur" ;; *) etat="$statut" ;; esac
    echo "Onduleur : $(sed -n 's/^device.mfr: //p' <<< "$valeurs") $(sed -n 's/^device.model: //p' <<< "$valeurs")"
    echo "Alimentation : $etat ; batterie $(sed -n 's/^battery.charge: //p' <<< "$valeurs") % ; autonomie $(( $(sed -n 's/^battery.runtime: //p' <<< "$valeurs" | cut -d. -f1 | grep . || echo 0) / 60 )) min ; charge $(sed -n 's/^ups.load: //p' <<< "$valeurs") %"
    echo "Arret propre apres $DELAI minute(s) sur batterie." ;;
  *) sed -n '2,16p' "$0"; exit 1 ;;
esac
