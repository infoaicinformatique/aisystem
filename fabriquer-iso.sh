#!/usr/bin/env bash
# Fabrique l'ISO d'installation d'IA-Station a partir de l'ISO officielle d'Ubuntu Server 24.04.
#
#   ./fabriquer-iso.sh <ubuntu-24.04.x-live-server-amd64.iso> [sortie.iso]
#
# L'ISO de depart peut aussi etre une ISO IA-Station existante : ses fichiers sont remplaces.
#
# L'ISO produite :
#   - demarre en UEFI et en BIOS, sur cle USB ou DVD (memes secteurs de demarrage que l'originale) ;
#   - installe Ubuntu Server automatiquement : seuls le compte utilisateur (nom, mot de passe)
#     et le disque sont demandes, puis une confirmation avant d'effacer le disque ;
#   - au premier demarrage, installe IA-Station (pilote NVIDIA, redemarrage automatique, Docker,
#     vLLM, modele, console web, optimisations). Le mot de passe initial de la console est dans
#     /root/ia-console-mot-de-passe.txt ; l'adresse de la console s'affiche sur l'ecran de connexion.
#   - ne contient aucun mot de passe ni aucune cle : elle peut etre partagee.
#
# Dependances : xorriso
set -euo pipefail
SOURCE=${1:?usage : $0 <ubuntu-24.04.x-live-server-amd64.iso> [sortie.iso]}
SORTIE=${2:-ia-station-$(date +%Y%m%d).iso}
ICI="$(cd "$(dirname "$0")" && pwd)"
FICHIERS=(install.sh ia.py ia-console.py ia-commun.sh ia-modele.sh ia-vllm-lancer.sh ia-maj-vllm.sh
          ia-appliquer-vllm.sh ia-optimiser.sh ia-maj-systeme.sh ia-api.sh ia-audit.sh ia-instantane.sh ia-recette.sh ia-parefeu.sh ia-alertes.py ia-stats.sh ia-metriques.py ia-grafana-tableau.json ia-prereglages.py ia-modeles.py ia-sauvegarde.py ia-ssh.sh ia-onduleur.sh ia-comparer.sh ia-diagnostic.sh ia-regler.py ia-routeur.py ia-services.sh ia-deux-modeles.sh ia-sauvegarde-auto.py ia-evaluer.py ia-vpn.sh ia-materiel.sh ia-claude-distance.sh ia-webhooks.py ia-reseau.py ia-rapport.py ia-images.py ia-combinaisons.py ia-archive.py ia-studio.py comfyui.Dockerfile comptage.Dockerfile ia-comptage.py ia-bascule.py ia-comptage-moteur.py ia-disques.py ia-mcp.py ia-mcp-serveur.py ia-lora.py ia-lora-entrainer.py ia-certificat.sh ia-base.py ia-n8n.py ia-indexation.py ia-nuit.py ia-memoire.py
          fabriquer-iso.sh README.md)
command -v xorriso >/dev/null || { echo "xorriso requis : sudo apt install xorriso" >&2; exit 1; }
[ -f "$SOURCE" ] || { echo "ISO introuvable : $SOURCE" >&2; exit 1; }

TRAVAIL=$(mktemp -d); trap 'rm -rf "$TRAVAIL"' EXIT
echo "== Lecture de l'ISO d'origine"
xorriso -osirrox on -indev "$SOURCE" -extract /boot/grub/grub.cfg "$TRAVAIL/grub.cfg" \
  -extract /md5sum.txt "$TRAVAIL/md5sum.txt" 2>/dev/null
chmod u+w "$TRAVAIL"/*
grep -q "casper/vmlinuz" "$TRAVAIL/grub.cfg" || { echo "Ce n'est pas une ISO Ubuntu Server (live-server)." >&2; exit 1; }

echo "== Fichiers d'IA-Station"
mkdir -p "$TRAVAIL/ia-station"
for f in "${FICHIERS[@]}"; do install -m 755 "$ICI/$f" "$TRAVAIL/ia-station/$f"; done
# Numero de version (ecrit par le workflow de publication) : affiche dans la console, sert aux mises a jour
[ -f "$ICI/VERSION" ] && install -m 644 "$ICI/VERSION" "$TRAVAIL/ia-station/VERSION"
chmod 644 "$TRAVAIL/ia-station/README.md"
cat > "$TRAVAIL/ia-station/ia-station-premier-demarrage.service" <<'EOF'
[Unit]
Description=IA-Station : installation au premier demarrage
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/bin/sh -c 'IA_UTILISATEUR=$$(id -nu 1000) exec /opt/ia-station/install.sh --redemarrer-auto'
# Desactive seulement en cas de reussite : sinon (pas d'Internet...), nouvel essai au demarrage
# suivant. Apres l'installation du pilote, ia-station-reprise prend le relais.
ExecStartPost=/bin/systemctl disable ia-station-premier-demarrage.service
StandardOutput=append:/var/log/ia-station.log
StandardError=append:/var/log/ia-station.log
TimeoutStartSec=infinity

[Install]
WantedBy=multi-user.target
EOF

echo "== Configuration d'installation automatique (autoinstall.yaml)"
# Place a la racine du support : detectee par l'installeur d'Ubuntu 24.04, qui demande
# confirmation avant d'effacer le disque (pas d'option « autoinstall » sur la ligne du noyau).
cat > "$TRAVAIL/autoinstall.yaml" <<'EOF'
#cloud-config
autoinstall:
  version: 1
  # Demandes a l'ecran : compte utilisateur et disque (qui sera efface)
  interactive-sections: [identity, storage]
  locale: fr_FR.UTF-8
  keyboard: {layout: fr}
  timezone: Europe/Paris
  storage: {layout: {name: lvm, sizing-policy: all}}
  ssh: {install-server: true, allow-pw: true}
  # Le pilote NVIDIA « open » (obligatoire pour les RTX 50xx) est installe par IA-Station
  drivers: {install: false}
  # Noyau HWE (present sur l'ISO, installe sans Internet) : celui d'origine (6.8) ne reconnait pas les
  # cartes reseau recentes des cartes meres AM5 (Realtek RTL8126 5 GbE) : pas de reseau au premier demarrage
  kernel: {flavor: hwe}
  late-commands:
    - mkdir -p /target/opt/ia-station
    - cp -r /cdrom/ia-station/. /target/opt/ia-station/
    - chmod 755 /target/opt/ia-station/*.sh /target/opt/ia-station/*.py
    - cp /cdrom/ia-station/ia-station-premier-demarrage.service /target/etc/systemd/system/
    - curtin in-target --target=/target -- systemctl enable ia-station-premier-demarrage.service
    - mkdir -p /target/etc/issue.d
    - "printf 'IA-Station : installation au premier demarrage (environ 30 min, redemarrage automatique).\\nSuivi : sudo tail -f /var/log/ia-station.log\\n\\n' > /target/etc/issue.d/ia-station.issue"
EOF

echo "== Menu de demarrage"
sed -i -e 's/^set timeout=.*/set timeout=10/' \
       -e '0,/menuentry "[^"]*"/s//menuentry "Installer IA-Station (Ubuntu Server 24.04)"/' "$TRAVAIL/grub.cfg"
# L'installeur lui-meme demarre aussi sur le noyau HWE (reseau des cartes recentes des l'installation)
if grep -q "/casper/hwe-vmlinuz" "$TRAVAIL/grub.cfg"; then
  sed -i -e '0,\#/casper/vmlinuz#s##/casper/hwe-vmlinuz#' -e '0,\#/casper/initrd#s##/casper/hwe-initrd#' "$TRAVAIL/grub.cfg"
fi
grep -m1 '^menuentry' "$TRAVAIL/grub.cfg"

echo "== Sommes de controle"
( cd "$TRAVAIL"
  sed -i -e '\#\./boot/grub/grub.cfg$#d' -e '\#\./autoinstall.yaml$#d' -e '\#\./ia-station/#d' md5sum.txt
  { md5sum grub.cfg | sed 's#  grub.cfg#  ./boot/grub/grub.cfg#'
    md5sum autoinstall.yaml | sed 's#  autoinstall.yaml#  ./autoinstall.yaml#'
    find ia-station -type f -exec md5sum {} \; | sed 's#  ia-station#  ./ia-station#'; } >> md5sum.txt )

echo "== Ecriture de $SORTIE"
rm -f "$SORTIE"
# Sur une ISO IA-Station existante, l'ancien dossier /ia-station est d'abord vide
REMPLACER=()
xorriso -indev "$SOURCE" -ls /ia-station >/dev/null 2>&1 && REMPLACER=(-rm_r /ia-station --)
# -return_with FAILURE : les avertissements habituels de l'ISO d'Ubuntu (gravite SORRY, code 32) ne
# comptent pas comme un echec ; une vraie erreur, si, et l'ecriture doit avoir abouti
xorriso -return_with FAILURE 32 -indev "$SOURCE" -outdev "$SORTIE" "${REMPLACER[@]}" \
  -map "$TRAVAIL/grub.cfg" /boot/grub/grub.cfg \
  -map "$TRAVAIL/md5sum.txt" /md5sum.txt \
  -map "$TRAVAIL/autoinstall.yaml" /autoinstall.yaml \
  -map "$TRAVAIL/ia-station" /ia-station \
  -boot_image any replay > "$TRAVAIL/xorriso.log" 2>&1 || { tail -20 "$TRAVAIL/xorriso.log" >&2; rm -f "$SORTIE"; echo "Echec de l'ecriture de l'ISO." >&2; exit 1; }
grep -E "^xorriso : (UPDATE|NOTE|FAILURE|WARNING).*(Writing|written|FAIL|WARN)" "$TRAVAIL/xorriso.log" || true
grep -q "completed successfully" "$TRAVAIL/xorriso.log" && [ -s "$SORTIE" ] \
  || { tail -20 "$TRAVAIL/xorriso.log" >&2; rm -f "$SORTIE"; echo "Echec de l'ecriture de l'ISO." >&2; exit 1; }
( cd "$(dirname "$SORTIE")" && sha256sum "$(basename "$SORTIE")" > "$(basename "$SORTIE").sha256" )
echo "== Termine : $SORTIE ($(du -h "$SORTIE" | cut -f1))"
echo "   Empreinte : $(cut -d' ' -f1 "$SORTIE.sha256")"
echo "   Gravure sur cle USB : Balena Etcher, Rufus (mode DD) ou : sudo dd if=$SORTIE of=/dev/sdX bs=4M status=progress oflag=sync"
