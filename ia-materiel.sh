#!/usr/bin/env bash
# Pilotes et micrologiciels du materiel : carte mere (ASRock X870E Taichi Lite et autres AM5),
# processeur AMD, reseau, capteurs, SSD, et cartes graphiques NVIDIA (RTX 5090).
#
#   ia-materiel etat [--json]     ce qui est detecte, les pilotes en service, ce qui manque
#   ia-materiel installer         installe tout ce qu'il faut pour ce materiel
#   ia-materiel verifier [--json] mises a jour disponibles (pilote NVIDIA, firmwares, BIOS)
#   ia-materiel maj [tout|ELEMENTS...]   met a jour tout le materiel, ou seulement les elements choisis :
#                    firmwares      firmwares Linux (reseau, USB4, cartes graphiques...)
#                    microcode      microcode du processeur AMD
#                    peripheriques  micrologiciels des peripheriques (fwupd / LVFS : SSD NVMe...)
#                    nvidia         pilote NVIDIA : correctifs, puis branche la plus recente
#                    noyau          noyau HWE (cartes meres, processeurs, reseaux recents)
#                    ex. : sudo ia-materiel maj nvidia firmwares
#   ia-materiel maj-nvidia        passe a la branche la plus recente du pilote NVIDIA « open »
#   ia-materiel bloquer-nouveau   empeche le pilote libre « nouveau » de prendre les cartes NVIDIA
#   ia-materiel bios-uefi         redemarre directement dans le BIOS (mise a jour par Internet Flash)
#
# Sous Linux, il n'y a pas de « pilotes ASRock » a installer comme sous Windows : chipset AMD,
# USB4, SATA, NVMe et reseau 5 GbE (Realtek RTL8126, pilote r8169) sont pris en charge par le noyau
# (noyau HWE, recent), ses firmwares (linux-firmware) et le microcode du processeur (amd64-microcode).
# Les capteurs de la carte (puce Nuvoton) passent par le module nct6775. Le pilote NVIDIA est la
# branche « open », obligatoire pour les RTX 50xx. Le BIOS ne se met pas a jour depuis Linux :
# « bios-uefi » ouvre le BIOS, ou « Instant Flash » telecharge la derniere version (Internet Flash).
set -uo pipefail
export LC_ALL=C DEBIAN_FRONTEND=noninteractive

BIN=${IA_BIN:-/usr/local/bin}
JSON=0; for a in "$@"; do [ "$a" = --json ] && JSON=1; done
racine() { [ "$(id -u)" = 0 ] || { echo "Lancez avec sudo." >&2; exit 1; }; }
dmi() { cat "/sys/class/dmi/id/$1" 2>/dev/null | tr -d '\n' || true; }
paquet() { dpkg-query -W -f='${Version}' "$1" 2>/dev/null || true; }
pilote_dispo() { apt-cache pkgnames nvidia-driver- 2>/dev/null | grep -E '^nvidia-driver-[0-9]+-open$' | sort -V | tail -1; }
pilote_installe() { dpkg-query -W -f='${db:Status-Abbrev} ${Package}\n' 'nvidia-driver-*' 2>/dev/null \
  | awk '$1=="ii" && $2 ~ /^nvidia-driver-[0-9]+-open$/ {print $2}' | sort -V | tail -1; }
url_asrock() { # page de la carte chez ASRock (BIOS, telechargements)
  local m; m=$(dmi board_name); echo "https://www.asrock.com/mb/AMD/${m// /%20}/index.asp#BIOS"; }

# ---------------------------------------------------------------- detection
reseau() { # interface<TAB>pilote<TAB>vitesse<TAB>puce
  local i drv v puce
  for i in /sys/class/net/*; do
    i=${i##*/}; [ -e "/sys/class/net/$i/device" ] || continue
    drv=$(basename "$(readlink -f "/sys/class/net/$i/device/driver")" 2>/dev/null)
    v=$(cat "/sys/class/net/$i/speed" 2>/dev/null || echo "?"); [ "$v" = -1 ] && v="?"
    puce=$(lspci -s "$(basename "$(readlink -f "/sys/class/net/$i/device")")" 2>/dev/null | cut -d: -f3- | sed 's/^ //')
    printf '%s\t%s\t%s\t%s\n' "$i" "${drv:-aucun}" "$v" "$puce"
  done
}
sans_pilote() { # peripheriques PCI reseau ou audio sans pilote charge
  lspci -k 2>/dev/null | awk '
    /^[0-9a-f]/ {if (dev != "" && !pilote) print dev; dev=""; pilote=0}
    /^[0-9a-f].*(Network controller|Ethernet controller|USB controller)/ {dev=$0}
    /Kernel driver in use/ {pilote=1}
    END {if (dev != "" && !pilote) print dev}' | cut -d' ' -f2- | cut -c1-90
}
firmwares_manquants() {
  journalctl -k -b --no-pager -o cat 2>/dev/null | grep -Ei 'firmware: failed|Direct firmware load for .* failed|failed to load firmware' \
    | sed -E 's/.*(firmware load for|firmware:) //' | sort -u | head -10
}

etat() {
  local carte bios bios_date cpu micro noyau hwe nv nvb dispo
  carte="$(dmi board_vendor) $(dmi board_name)"; bios=$(dmi bios_version); bios_date=$(dmi bios_date)
  cpu=$(awk -F': ' '/^model name/ {print $2; exit}' /proc/cpuinfo)
  micro=$(awk -F': ' '/^microcode/ {print $2; exit}' /proc/cpuinfo)
  noyau=$(uname -r); hwe=non; dpkg -s linux-generic-hwe-24.04 >/dev/null 2>&1 && hwe=oui
  nv=$(nvidia-smi --query-gpu=driver_version --format=csv,noheader 2>/dev/null | head -1)
  nvb=$(pilote_installe); dispo=$(pilote_dispo)
  local capteurs=non; lsmod 2>/dev/null | grep -q '^nct6775' && capteurs=oui
  if [ "$JSON" = 1 ]; then
    python3 - "$carte" "$bios" "$bios_date" "$cpu" "$micro" "$noyau" "$hwe" "$nv" "$nvb" "$dispo" "$capteurs" \
      "$(paquet linux-firmware)" "$(paquet amd64-microcode)" "$(url_asrock)" "$(reseau)" "$(sans_pilote)" "$(firmwares_manquants)" \
      "$(nvidia-smi --query-gpu=index,name,vbios_version,pcie.link.gen.max,pcie.link.width.current --format=csv,noheader 2>/dev/null)" <<'EOF'
import json, sys
a = sys.argv[1:]
lignes = lambda t: [l for l in t.splitlines() if l.strip()]
print(json.dumps({
    "carte": a[0].strip(), "bios": a[1], "bios_date": a[2], "processeur": a[3], "microcode": a[4],
    "noyau": a[5], "noyau_hwe": a[6] == "oui", "nvidia_version": a[7], "nvidia_paquet": a[8], "nvidia_dispo": a[9],
    "capteurs_carte": a[10] == "oui", "linux_firmware": a[11], "amd64_microcode": a[12], "page_asrock": a[13],
    "reseau": [dict(zip(("interface", "pilote", "vitesse", "puce"), l.split("\t"))) for l in lignes(a[14])],
    "sans_pilote": lignes(a[15]), "firmwares_manquants": lignes(a[16]),
    "cartes_graphiques": [dict(zip(("index", "nom", "vbios", "pcie_gen", "pcie_largeur"), [x.strip() for x in l.split(",")])) for l in lignes(a[17])],
}, ensure_ascii=False))
EOF
    return
  fi
  echo "Carte mere      : $carte (BIOS $bios du $bios_date)"
  echo "Processeur      : $cpu (microcode $micro)"
  echo "Noyau           : $noyau$( [ "$hwe" = oui ] && echo " (HWE, recent)" || echo " (d'origine : sudo ia-materiel installer pour le noyau HWE)")"
  echo "Firmwares       : linux-firmware $(paquet linux-firmware), amd64-microcode $(paquet amd64-microcode)"
  echo "Capteurs carte  : $( [ "$capteurs" = oui ] && echo "nct6775 charge (temperatures, ventilateurs)" || echo "module nct6775 non charge")"
  echo "Pilote NVIDIA   : ${nv:-absent ou inactif} (${nvb:-aucun paquet}) $( [ -z "$dispo" ] || [ "$dispo" = "$nvb" ] && echo " : branche la plus recente" || echo " ; branche plus recente disponible : $dispo")"
  nvidia-smi --query-gpu=index,name,vbios_version --format=csv,noheader 2>/dev/null | sed 's/^/  GPU /'
  echo "Reseau :"
  reseau | awk -F'\t' '{printf "  %-12s pilote %-10s %s Mb/s  %s\n", $1, $2, $3, $4}'
  local s; s=$(sans_pilote); [ -n "$s" ] && { echo "Sans pilote (inutile pour IA-Station si c'est le Wi-Fi) :"; sed 's/^/  /' <<< "$s"; }
  s=$(firmwares_manquants); [ -n "$s" ] && { echo "Firmwares manquants signales par le noyau :"; sed 's/^/  /' <<< "$s"; }
  echo "BIOS : page ASRock $(url_asrock)"
}

# ---------------------------------------------------------------- installation
installer() {
  racine
  echo "== Paquets : firmwares, microcode AMD, capteurs, outils materiel"
  apt-get update -q
  apt-get install -y -q linux-firmware amd64-microcode lm-sensors fwupd ethtool nvme-cli pciutils dmidecode
  if ! dpkg -s linux-generic-hwe-24.04 >/dev/null 2>&1; then
    echo "== Noyau HWE (plus recent : AM5, reseau 5 GbE RTL8126, PCIe 5)"
    "$BIN/ia-instantane" creer "avant le noyau HWE" >/dev/null 2>&1 || true
    apt-get install -y -q linux-generic-hwe-24.04 && echo "IA-Station : noyau HWE" >> /var/run/reboot-required.pkgs \
      && touch /var/run/reboot-required
  fi
  echo "== Pilote libre « nouveau » bloque (les cartes vont au pilote NVIDIA)"
  bloquer_nouveau
  echo "== Capteurs de la carte mere (puce Nuvoton : temperatures, ventilateurs)"
  echo nct6775 > /etc/modules-load.d/ia-capteurs.conf
  modprobe nct6775 2>/dev/null || true
  if [ -z "$(pilote_installe)" ]; then
    echo "== Pilote NVIDIA « open » (RTX 50xx)"
    "$BIN/ia-maj-systeme" --pilote
  fi
  echo
  etat
  [ -f /var/run/reboot-required ] && echo "Redemarrage necessaire pour activer le nouveau noyau ou pilote."
  return 0
}

# ---------------------------------------------------------------- mises a jour
bloquer_nouveau() { # le pilote libre « nouveau » ne doit jamais prendre les cartes NVIDIA
  racine
  printf '%s\n' '# IA-Station : les RTX 50xx utilisent le pilote NVIDIA « open »' 'blacklist nouveau' 'options nouveau modeset=0' \
    > /etc/modprobe.d/ia-sans-nouveau.conf
  mkdir -p /etc/default/grub.d
  echo 'GRUB_CMDLINE_LINUX_DEFAULT="$GRUB_CMDLINE_LINUX_DEFAULT modprobe.blacklist=nouveau nouveau.modeset=0"' \
    > /etc/default/grub.d/ia-sans-nouveau.cfg
  update-grub >/dev/null 2>&1 || true
  update-initramfs -u -k all >/dev/null 2>&1 || { echo "update-initramfs a echoue" >&2; return 1; }
  if lsmod | grep -q '^nouveau'; then
    echo "nouveau est bloque pour les prochains demarrages : redemarrez pour que le pilote NVIDIA prenne les cartes."
    echo "IA-Station : pilote NVIDIA (nouveau bloque)" >> /var/run/reboot-required.pkgs; touch /var/run/reboot-required
  else
    echo "nouveau est bloque (liste noire, ligne du noyau, initramfs)."
  fi
}

fwupd_temporaire() { # fwupd est masque par ia-optimiser (service inutile en temps normal)
  # fwupd reveille upower par D-Bus (etat de la batterie) : on l'arrete ensuite s'il ne tournait pas avant
  local upower_avant; upower_avant=$(systemctl is-active upower.service 2>/dev/null)
  systemctl unmask fwupd.service >/dev/null 2>&1 || true
  "$@"; local c=$?
  systemctl stop fwupd.service >/dev/null 2>&1 || true
  systemctl mask fwupd.service >/dev/null 2>&1 || true
  [ "$upower_avant" = active ] || systemctl stop upower.service >/dev/null 2>&1 || true
  return $c
}
verifier() {
  local actuel dispo fw lfw
  apt-get update -q >/dev/null 2>&1 || true
  actuel=$(pilote_installe); dispo=$(pilote_dispo)
  lfw=$(apt list --upgradable 2>/dev/null | grep -E '^(linux-firmware|amd64-microcode)/' | cut -d/ -f1 | tr '\n' ' ')
  fw=""
  if command -v fwupdmgr >/dev/null; then
    fw=$(fwupd_temporaire sh -c 'fwupdmgr refresh --force >/dev/null 2>&1; fwupdmgr get-updates --json 2>/dev/null' \
      | python3 -c 'import json,sys
try: d=json.load(sys.stdin)
except ValueError: sys.exit()
for x in d.get("Devices", []):
    for r in x.get("Releases", [])[:1]:
        nom, avant, apres = x.get("Name"), x.get("Version"), r.get("Version")
        print(f"{nom} : {avant} -> {apres}")' 2>/dev/null)
  fi
  if [ "$JSON" = 1 ]; then
    python3 - "$actuel" "$dispo" "$lfw" "$fw" "$(dmi bios_version)" "$(url_asrock)" <<'EOF'
import json, re, sys
a = sys.argv[1:]
b = lambda p: int(re.search(r"\d+", p).group()) if re.search(r"\d+", p or "") else 0
print(json.dumps({"nvidia_installe": a[0], "nvidia_dispo": a[1], "nvidia_nouvelle_branche": b(a[1]) > b(a[0]),
                  "paquets": a[2].split(), "micrologiciels": [l for l in a[3].splitlines() if l.strip()],
                  "bios": a[4], "page_asrock": a[5], "date": __import__("time").strftime("%Y-%m-%d %H:%M")}, ensure_ascii=False))
EOF
  else
    echo "Pilote NVIDIA : installe ${actuel:-aucun}, plus recent ${dispo:-?}"
    echo "Paquets firmwares/microcode a mettre a jour : ${lfw:-aucun}"
    echo "Micrologiciels (fwupd : SSD, peripheriques) : ${fw:-aucune mise a jour}"
    echo "BIOS $(dmi bios_version) : comparez avec $(url_asrock) (ou Instant Flash > Internet Flash dans le BIOS)"
  fi
}
ELEMENTS="firmwares microcode peripheriques nvidia noyau"
maj() { # maj [tout | firmwares microcode peripheriques nvidia noyau...] [--installation]
  racine
  local choix=() installation=0 e redemarrer=0 avant apres sortie
  for e in "$@"; do
    case "$e" in
      --installation) installation=1 ;;
      tout) read -r -a choix <<< "$ELEMENTS" ;;
      firmwares|microcode|peripheriques|nvidia|noyau) choix+=("$e") ;;
      *) echo "Element inconnu : $e (tout, $ELEMENTS)" >&2; exit 1 ;;
    esac
  done
  [ ${#choix[@]} -gt 0 ] || read -r -a choix <<< "$ELEMENTS"
  echo "Mise a jour : ${choix[*]}"
  # Point de retour juste avant le premier paquet vraiment change ; aucun pendant l'installation
  # (rien a proteger) ni quand ia-maj-systeme en a deja fait un (il remplacerait celui d'avant
  # la mise a jour). Inutile pour fwupd : un instantane du disque ne protege pas un micrologiciel.
  local point=0 rr_avant
  [ "$installation" = 1 ] && point=1
  [ "${POINT_FAIT:-0}" = 1 ] && point=1
  point_si() { # point_si ARGUMENTS-APT... : point de retour si apt-get install changerait quelque chose
    [ "$point" = 1 ] && return 0
    apt-get -s install "$@" 2>/dev/null | grep -q '^Inst ' || return 0
    echo "Point de retour avant la mise a jour du materiel."
    "$BIN/ia-instantane" creer "avant la mise a jour du materiel du $(date '+%F %H:%M')" >/dev/null 2>&1 || true
    point=1
  }
  apt-get update -q >/dev/null
  for e in "${choix[@]}"; do
    case "$e" in
      firmwares)
        echo "== Firmwares Linux (reseau, Wi-Fi, USB4, cartes graphiques...)"
        avant=$(paquet linux-firmware); point_si --only-upgrade linux-firmware; apt-get install -y -q --only-upgrade linux-firmware >/dev/null; apres=$(paquet linux-firmware)
        [ "$avant" != "$apres" ] && { echo "linux-firmware : $avant -> $apres"; redemarrer=1; } || echo "linux-firmware a jour ($apres)" ;;
      microcode)
        echo "== Microcode du processeur AMD"
        avant=$(paquet amd64-microcode); point_si amd64-microcode; apt-get install -y -q amd64-microcode >/dev/null; apres=$(paquet amd64-microcode)
        [ "$avant" != "$apres" ] && { echo "amd64-microcode : ${avant:-absent} -> $apres"; redemarrer=1; } || echo "amd64-microcode a jour ($apres)" ;;
      peripheriques)
        echo "== Micrologiciels des peripheriques (fwupd / LVFS : SSD NVMe, peripheriques USB...)"
        if command -v fwupdmgr >/dev/null; then
          # Sans le bruit de progression (« Idle?: 0% »...) ni l'avertissement ESP du greffon UEFI
          # (les mises a jour du BIOS passent par Instant Flash, pas par fwupd)
          sortie=$(fwupd_temporaire sh -c 'fwupdmgr refresh --force >/dev/null 2>&1; LC_ALL=C.UTF-8 fwupdmgr update -y --no-reboot-check 2>&1' \
            | grep -vE "^(Downloading|Decompressing|Authenticating|Waiting|Idle|Loading|Writing|Verifying|Restarting|Scheduling)|ESP partition|esp-not-found|^[[:space:]]*$" | sed -e 's/•/-/g' -e 's/^ ? / - /' | tail -15) || true
          echo "${sortie:-Aucune mise a jour de micrologiciel.}"
          # Redemarrage seulement si un micrologiciel a vraiment ete installe
          if grep -qiE "successfully installed|installed successfully|requires a reboot|restart" <<< "$sortie"; then redemarrer=1; fi
        else echo "fwupd absent (sudo ia-materiel installer)"; fi ;;
      nvidia)
        echo "== Pilote NVIDIA « open » (RTX 50xx) : correctifs de la branche, puis branche la plus recente"
        avant=$(nvidia-smi --query-gpu=driver_version --format=csv,noheader 2>/dev/null | head -1)
        rr_avant=$(stat -c %Y /var/run/reboot-required 2>/dev/null || echo 0)
        point_si --only-upgrade 'nvidia-*' 'libnvidia-*'
        apt-get install -y -q --only-upgrade 'nvidia-*' 'libnvidia-*' >/dev/null 2>&1 || true
        # Changement de branche : ia-maj-systeme fait le point de retour s'il n'y en a pas encore
        POINT_FAIT=$point IA_SANS_POINT=1 "$BIN/ia-maj-systeme" --pilote
        # Redemarrage seulement si cette mise a jour l'a demande (pas un ancien avis)
        if [ "$(stat -c %Y /var/run/reboot-required 2>/dev/null || echo 0)" != "$rr_avant" ]; then
          redemarrer=1
          echo "Pilote en service : ${avant:-aucun} (le nouveau s'active au redemarrage)"
        else
          echo "Pilote en service : ${avant:-aucun}"
        fi ;;
      noyau)
        echo "== Noyau HWE (prise en charge des cartes meres, processeurs et reseaux recents)"
        avant=$(paquet linux-generic-hwe-24.04)
        point_si linux-generic-hwe-24.04
        apt-get install -y -q linux-generic-hwe-24.04 >/dev/null; apres=$(paquet linux-generic-hwe-24.04)
        [ "$avant" != "$apres" ] && { echo "Noyau HWE : ${avant:-absent} -> $apres"; redemarrer=1; } || echo "Noyau HWE a jour ($apres)" ;;
    esac
  done
  if [ "$redemarrer" = 1 ]; then
    echo "IA-Station : materiel (${choix[*]})" >> /var/run/reboot-required.pkgs; touch /var/run/reboot-required
    echo "Termine : redemarrez pour activer les nouvelles versions."
  else
    echo "Termine : tout etait deja a jour."
  fi
  echo "BIOS de la carte mere : il se met a jour depuis le BIOS lui-meme (sudo ia-materiel bios-uefi)."
}

case "${1:-}" in
  etat) etat ;;
  installer) installer ;;
  verifier) verifier ;;
  maj) shift; maj "$@" ;;
  bloquer-nouveau) bloquer_nouveau ;;
  maj-nvidia) racine; "$BIN/ia-maj-systeme" --pilote ;;
  bios-uefi)
    racine
    echo "Redemarrage dans le BIOS. Mise a jour : onglet « Tool », « Instant Flash » (fichier sur cle USB FAT32)"
    echo "ou « Internet Flash » (telechargement direct, cable reseau branche). Les reglages du BIOS peuvent revenir"
    echo "aux valeurs d'usine apres la mise a jour : reverifiez EXPO, Above 4G Decoding et Resizable BAR."
    systemctl stop vllm vllm2 >/dev/null 2>&1 || true
    systemctl reboot --firmware-setup ;;
  *) sed -n '2,27p' "$0"; exit 1 ;;
esac
