#!/usr/bin/env bash
# Optimisations systeme d'IA-Station : la machine ne sert qu'a l'inference.
# Idempotent : relance par la console web a chaque changement de reglage.
#
#   ia-optimiser              applique toute la configuration (lit /etc/ia/station.conf)
#   ia-optimiser --materiel   reglages volatils seulement (processeur, GPU) : lance a chaque demarrage
#
# Reglages (/etc/ia/station.conf) :
#   IA_LIMITE_W     plafond de consommation par carte en watts (vide = valeur d'usine)
#   IA_NOYAU_OPTI   oui : pcie_aspm=off iommu=pt (latence PCIe et transferts entre cartes) - redemarrage
#   IA_SWAP         non : swap desactive (aucune pause due a la pagination)
#   IA_ALLEGER      oui : arret des services inutiles (snapd, ModemManager, multipathd...)
#   IA_TUNED_PROFIL profil tuned : accelerator-performance (defaut, concu pour les GPU),
#                   throughput-performance, latency-performance, ou aucun
#   IA_MITIGATIONS  non : mitigations=off (protections Spectre/Meltdown desactivees, quelques %
#                   de CPU en plus ; a reserver a une machine dediee sur un reseau de confiance)
set -euo pipefail
STATION=${IA_STATION_CONF:-/etc/ia/station.conf}
# shellcheck source=/dev/null
[ -f "$STATION" ] && . "$STATION"
IA_LIMITE_W=${IA_LIMITE_W:-}
IA_NOYAU_OPTI=${IA_NOYAU_OPTI:-oui}
IA_SWAP=${IA_SWAP:-non}
IA_ALLEGER=${IA_ALLEGER:-oui}
IA_TUNED_PROFIL=${IA_TUNED_PROFIL:-accelerator-performance}
IA_MITIGATIONS=${IA_MITIGATIONS:-oui}
REDEMARRAGE=""

etape() { echo "== $*"; }
ecrire_si_change() { # ecrire_si_change <fichier> : contenu sur l'entree standard ; code 0 si modifie
  local tmp; tmp=$(mktemp); cat > "$tmp"
  if [ -f "$1" ] && cmp -s "$tmp" "$1"; then rm -f "$tmp"; return 1; fi
  mkdir -p "$(dirname "$1")"; mv "$tmp" "$1"; chmod 644 "$1"; return 0
}

# ------------------------------------------------------------------ reglages volatils
materiel() {
  etape "Processeur en mode performance"
  for f in /sys/devices/system/cpu/cpu*/cpufreq/scaling_governor; do
    [ -w "$f" ] && echo performance > "$f" 2>/dev/null || true
  done
  for f in /sys/devices/system/cpu/cpu*/cpufreq/energy_performance_preference; do
    [ -w "$f" ] && echo performance > "$f" 2>/dev/null || true
  done
  command -v nvidia-smi >/dev/null && nvidia-smi >/dev/null 2>&1 || { echo "   (pas de GPU NVIDIA actif)"; return 0; }
  etape "GPU : mode persistant et limite de consommation"
  nvidia-smi -pm 1 >/dev/null 2>&1 || true
  while IFS=', ' read -r idx defaut mini maxi; do
    cible=${IA_LIMITE_W:-${defaut%.*}}
    # Le plafond demande est borne par ce que la carte accepte
    [ "$cible" -lt "${mini%.*}" ] && cible=${mini%.*}
    [ "$cible" -gt "${maxi%.*}" ] && cible=${maxi%.*}
    nvidia-smi -i "$idx" -pl "$cible" >/dev/null 2>&1 \
      && echo "   GPU $idx : $cible W (usine ${defaut%.*} W)" || echo "   GPU $idx : limite non modifiable"
  done < <(nvidia-smi --query-gpu=index,power.default_limit,power.min_limit,power.max_limit --format=csv,noheader,nounits)
}

if [ "${1:-}" = --materiel ]; then materiel; exit 0; fi
[ "$(id -u)" = 0 ] || { echo "Lancez avec sudo." >&2; exit 1; }

# ------------------------------------------------------------------ noyau et memoire
etape "Parametres du noyau"
ecrire_si_change /etc/sysctl.d/90-ia-station.conf <<'EOF' || true
# IA-Station : garder les poids des modeles en RAM, pas de reequilibrage NUMA
vm.swappiness=1
vm.max_map_count=1048576
kernel.numa_balancing=0
# Reseau : beaucoup de clients simultanes et reponses en streaming (API vLLM, Open WebUI)
net.core.somaxconn=4096
net.core.netdev_max_backlog=16384
net.core.default_qdisc=fq
net.ipv4.tcp_congestion_control=bbr
net.ipv4.tcp_slow_start_after_idle=0
net.ipv4.tcp_fastopen=3
EOF
echo tcp_bbr | ecrire_si_change /etc/modules-load.d/ia-station.conf || true
modprobe tcp_bbr 2>/dev/null || true
sysctl --system -q >/dev/null 2>&1 || true

etape "Options de demarrage du noyau (IA_NOYAU_OPTI=$IA_NOYAU_OPTI, IA_MITIGATIONS=$IA_MITIGATIONS)"
# pcie_aspm=off : bus PCIe jamais en veille ; iommu=pt : DMA direct (les echanges entre les
# deux cartes passent par la memoire de l'ordinateur) ; nmi_watchdog=0 : moins d'interruptions.
GERES=(pcie_aspm=off iommu=pt nmi_watchdog=0 mitigations=off)
VOULUES=()
[ "$IA_NOYAU_OPTI" = oui ] && VOULUES+=(pcie_aspm=off iommu=pt nmi_watchdog=0)
[ "$IA_MITIGATIONS" = non ] && VOULUES+=(mitigations=off)
GRUB_IA=/etc/default/grub.d/90-ia-station.cfg
{
  echo "# IA-Station (genere par ia-optimiser)"
  echo "GRUB_TIMEOUT=1"
  echo "GRUB_RECORDFAIL_TIMEOUT=5"
  if [ ${#VOULUES[@]} -gt 0 ]; then
    echo "GRUB_CMDLINE_LINUX_DEFAULT=\"\$GRUB_CMDLINE_LINUX_DEFAULT ${VOULUES[*]}\""
  fi
} | ecrire_si_change "$GRUB_IA" && { update-grub >/dev/null 2>&1 || true; }
for o in "${GERES[@]}"; do
  voulu=non; for v in "${VOULUES[@]}"; do [ "$v" = "$o" ] && voulu=oui; done
  actif=non; grep -qw -- "$o" /proc/cmdline && actif=oui
  [ "$voulu" != "$actif" ] && REDEMARRAGE="options du noyau"
done
echo "   options : ${VOULUES[*]:-aucune}"

etape "Swap (IA_SWAP=$IA_SWAP)"
if [ "$IA_SWAP" = non ]; then
  swapoff -a 2>/dev/null || true
  sed -i -E '/^[^#].*[[:space:]]swap[[:space:]]/ s/^/#IA# /' /etc/fstab
else
  sed -i 's/^#IA# //' /etc/fstab
  swapon -a 2>/dev/null || true
fi

# ------------------------------------------------------------------ services
etape "Services inutiles pour une machine d'inference (IA_ALLEGER=$IA_ALLEGER)"
# Liste etablie en observant une installation reelle d'Ubuntu Server 24.04 (services, timers
# et sockets actifs). Rien de cela ne sert a l'inference.
INUTILES=(
  snapd.service snapd.socket snapd.seeded.service snapd.snap-repair.timer   # paquets snap
  ModemManager.service                                                      # modems 3G/4G
  multipathd.service multipathd.socket                                      # baies de disques SAN
  iscsid.socket open-iscsi.service                                          # disques reseau iSCSI
  lxd-installer.socket                                                      # conteneurs LXD
  apport.service apport-autoreport.timer                                    # rapports de plantage
  rsyslog.service                                                           # doublon de journald
  sysstat.service sysstat-collect.timer sysstat-summary.timer               # statistiques toutes les 10 min
  motd-news.timer ua-timer.timer update-notifier-download.timer update-notifier-motd.timer
  man-db.timer fwupd-refresh.timer pollinate.service
  e2scrub_all.timer e2scrub_reap.service    # ses instantanes LVM consommeraient la reserve du retour arriere
)
# Ces services se relancent a la demande via D-Bus : il faut les masquer, pas seulement les arreter
MASQUES=(packagekit.service udisks2.service fwupd.service)

for s in "${INUTILES[@]}"; do
  systemctl cat "$s" >/dev/null 2>&1 || continue
  if [ "$IA_ALLEGER" = oui ]; then systemctl disable --now "$s" >/dev/null 2>&1 || true
  else systemctl enable --now "$s" >/dev/null 2>&1 || true; fi
done
for s in "${MASQUES[@]}"; do
  if [ "$IA_ALLEGER" = oui ]; then
    systemctl cat "$s" >/dev/null 2>&1 || continue
    systemctl stop "$s" >/dev/null 2>&1 || true; systemctl mask "$s" >/dev/null 2>&1 || true
  else
    systemctl unmask "$s" >/dev/null 2>&1 || true
  fi
done
[ "$IA_ALLEGER" = oui ] && echo "   ${#INUTILES[@]} services, timers et sockets arretes ; ${#MASQUES[@]} services masques"
# PackageKit masque : son crochet apt (appele apres chaque « apt-get update ») afficherait
# « packagekit.service is masked ». Il est mis de cote par dpkg-divert, qui tient aux mises a jour du paquet.
# Extension « .disabled » : apt l'ignore sans le signaler (« .ia-desactive » donnait une note a chaque update).
CROCHET_PK=/etc/apt/apt.conf.d/20packagekit
if [ "$IA_ALLEGER" = oui ]; then
  if dpkg-divert --list "$CROCHET_PK" 2>/dev/null | grep -q '\.ia-desactive'; then
    dpkg-divert --quiet --local --rename --remove "$CROCHET_PK" || true   # ancien nom : refait ci-dessous
  fi
  if [ -e "$CROCHET_PK" ] && ! dpkg-divert --list "$CROCHET_PK" 2>/dev/null | grep -q .; then
    dpkg-divert --quiet --local --rename --divert "$CROCHET_PK.disabled" --add "$CROCHET_PK" || true
  fi
elif dpkg-divert --list "$CROCHET_PK" 2>/dev/null | grep -q .; then
  dpkg-divert --quiet --local --rename --remove "$CROCHET_PK" || true
fi
# cloud-init n'est utile qu'au premier demarrage (installation par cle USB)
if [ "$IA_ALLEGER" = oui ] && [ -f /var/lib/cloud/instance/boot-finished ]; then
  touch /etc/cloud/cloud-init.disabled 2>/dev/null || true
  systemctl disable --now cloud-init-hotplugd.socket >/dev/null 2>&1 || true
fi
systemctl enable --now nvidia-persistenced >/dev/null 2>&1 || true

etape "Profil d'optimisation tuned : $IA_TUNED_PROFIL"
if command -v tuned-adm >/dev/null; then
  if [ "$IA_TUNED_PROFIL" = aucun ]; then
    tuned-adm off >/dev/null 2>&1 || true; systemctl disable --now tuned >/dev/null 2>&1 || true
  else
    systemctl enable --now tuned >/dev/null 2>&1 || true
    tuned-adm profile "$IA_TUNED_PROFIL" >/dev/null 2>&1 && echo "   actif : $(tuned-adm active 2>/dev/null | sed 's/.*: //')" \
      || echo "   profil $IA_TUNED_PROFIL indisponible"
  fi
else
  echo "   tuned absent (sudo apt install tuned) : reglages manuels seulement"
fi

etape "Demarrage : ne pas attendre 2 minutes une interface reseau debranchee"
ecrire_si_change /etc/systemd/system/systemd-networkd-wait-online.service.d/90-ia-station.conf <<'EOF' || true
[Service]
ExecStart=
ExecStart=/usr/lib/systemd/systemd-networkd-wait-online --any --timeout=30
EOF

etape "Mises a jour automatiques d'Ubuntu : jamais le noyau, le pilote ni Docker en cours de route"
# Une mise a jour du pilote sans redemarrage casse vLLM (« driver/library version mismatch »).
# Le noyau suit le meme chemin : un nouveau noyau installe la nuit sans ses modules NVIDIA
# (le pilote etant exclu) laisserait la machine sans cartes graphiques au redemarrage suivant.
# Ces paquets sont mis a jour uniquement depuis la console, avec un point de retour ; une alerte
# previent quand il y en a en attente.
ecrire_si_change /etc/apt/apt.conf.d/51ia-station <<'EOF' || true
Unattended-Upgrade::Package-Blacklist {
    "linux-";
    "nvidia-";
    "libnvidia-";
    "docker";
    "containerd";
    "runc";
};
EOF

etape "Point de retour automatique avant toute installation du noyau ou du pilote (apt)"
# apt transmet la liste des paquets a installer ; ia-instantane cree le point de retour s'il en
# faut un (noyau ou pilote, et pas deja de point de retour de moins de 24 h). Jamais bloquant.
ecrire_si_change /etc/apt/apt.conf.d/05ia-point-de-retour <<'EOF' || true
DPkg::Pre-Install-Pkgs { "/usr/local/bin/ia-instantane avant-apt"; };
EOF

etape "Docker : journaux limites"
DAEMON=/etc/docker/daemon.json
if command -v docker >/dev/null && command -v jq >/dev/null; then
  [ -s "$DAEMON" ] || echo '{}' > "$DAEMON"
  if jq '."log-driver"="json-file" | ."log-opts"={"max-size":"50m","max-file":"3"}' "$DAEMON" \
      | ecrire_si_change "$DAEMON"; then
    systemctl restart docker || true   # vLLM est relance automatiquement par son service
  fi
fi

etape "Journal systeme limite a 1 Go"
if ecrire_si_change /etc/systemd/journald.conf.d/90-ia-station.conf <<'EOF'
[Journal]
SystemMaxUse=1G
EOF
then systemctl restart systemd-journald || true; fi

# ------------------------------------------------------------------ reglages appliques a chaque demarrage
ecrire_si_change /etc/systemd/system/ia-performance.service <<'EOF' || true
[Unit]
Description=IA-Station : processeur en mode performance, reglages GPU
# Avant le moteur (limite de puissance appliquee avant le chargement). Pas « After=multi-user.target » :
# vllm.service (After=ia-performance) fait partie de multi-user.target, ce serait un cycle
After=nvidia-persistenced.service
Before=vllm.service

[Service]
Type=oneshot
ExecStart=/usr/local/bin/ia-optimiser --materiel
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable ia-performance.service >/dev/null 2>&1 || true
materiel

if [ -n "$REDEMARRAGE" ]; then
  touch /var/run/reboot-required
  echo "IA-Station : $REDEMARRAGE" >> /var/run/reboot-required.pkgs
  echo "== Redemarrage necessaire pour : $REDEMARRAGE"
fi
echo "== Optimisations appliquees."
