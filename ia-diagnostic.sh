#!/usr/bin/env bash
# Rapport de diagnostic d'IA-Station : tout ce qu'il faut pour comprendre un probleme, en un fichier.
#
#   ia-diagnostic                  rapport complet (recette rapide comprise, environ 2 minutes)
#   ia-diagnostic --sans-recette   sans relancer la recette (reprend la derniere)
#   ia-diagnostic --liste          rapports disponibles
#
# Contenu : machine, cartes graphiques (pilote, PCIe, erreurs Xid), moteur d'inference (reglages,
# version, modele servi, mesures), services, journaux, pare-feu, mises a jour, recette.
# Les secrets sont masques : mots de passe, cles d'API (sk-ia-, sk-ant-), jetons Hugging Face,
# jetons d'alerte. Les adresses IP du reseau local restent visibles (utiles au diagnostic).
# Archive : /var/lib/ia/diagnostics/ia-diagnostic-<machine>-<date>.tar.gz (les 5 derniers sont gardes).
set -uo pipefail
export LC_ALL=C no_proxy='*' NO_PROXY='*'
ETC=${IA_ETC:-/etc/ia}
ETAT=${IA_ETAT_DIR:-/var/lib/ia}
DOSSIER=${IA_DIAGNOSTIC_DIR:-$ETAT/diagnostics}
BIN=${IA_BIN:-/usr/local/bin}
VLLM=${IA_VLLM:-http://127.0.0.1:8000}
RECETTE=1
case "${1:-}" in
  --sans-recette) RECETTE=0 ;;
  --liste) ls -1t "$DOSSIER"/ia-diagnostic-*.tar.gz 2>/dev/null || echo "Aucun rapport."; exit 0 ;;
  "") ;;
  *) sed -n '2,13p' "$0"; exit 1 ;;
esac
[ "$(id -u)" = 0 ] || [ -n "${IA_DIAGNOSTIC_DIR:-}" ] || { echo "Lancez avec sudo." >&2; exit 1; }

NOM="ia-diagnostic-$(hostname -s)-$(date +%Y%m%d-%H%M%S)"
TRAVAIL=$(mktemp -d)
trap 'rm -rf "$TRAVAIL"' EXIT
R="$TRAVAIL/$NOM"
mkdir -p "$R/journaux"
RAPPORT="$R/rapport.txt"

# Masque les secrets dans tout ce qui entre dans le rapport
masquer() {
  sed -E \
    -e 's/sk-ia-[A-Za-z0-9]{8,}/sk-ia-***/g' \
    -e 's/sk-ant-[A-Za-z0-9_-]{8,}/sk-ant-***/g' \
    -e 's/hf_[A-Za-z0-9]{8,}/hf_***/g' \
    -e 's/(Bearer +)[A-Za-z0-9._-]{8,}/\1***/g' \
    -e 's/^([A-Z_]*(MDP|PASS|MOT_DE_PASSE|TOKEN|JETON|SECRET|HASH|CLE|KEY|SUJET|CHAT_ID|WEBHOOK)[A-Z_]*=).*/\1"***"/'
}
titre() { printf '\n\n======================================== %s\n' "$1" >> "$RAPPORT"; }
# cmd <titre> <commande...> : ajoute la sortie (masquee) au rapport, avec un delai maximal
cmd() {
  local t=$1; shift
  printf '\n--- %s\n$ %s\n' "$t" "$*" >> "$RAPPORT"
  timeout 60 "$@" 2>&1 | masquer | head -c 400000 >> "$RAPPORT" || true
}
# fichier <nom dans l'archive> <commande...> : sortie complete dans un fichier a part
fichier() {
  local f=$1; shift
  timeout 120 "$@" 2>&1 | masquer | head -c 20000000 > "$R/$f" || true
  [ -s "$R/$f" ] || rm -f "$R/$f"
}
conf() { [ -f "$1" ] && { printf '\n--- %s\n' "$1" >> "$RAPPORT"; masquer < "$1" >> "$RAPPORT"; }; }

echo "Rapport de diagnostic en cours (environ 2 minutes)..."
{
  echo "IA-Station : rapport de diagnostic"
  echo "Machine : $(hostname)    Date : $(date '+%F %T %Z')"
  echo "Installation : $(stat -c %y /opt/ia-station/install.sh 2>/dev/null | cut -d. -f1 || echo inconnue)"
} > "$RAPPORT"

# ------------------------------------------------------------------ machine
titre "Machine"
cmd "Systeme" sh -c 'lsb_release -ds 2>/dev/null; uname -a; uptime'
cmd "Processeur" sh -c "lscpu | grep -E '^(Model name|Socket|Core|Thread|CPU\\(s\\)|NUMA node\\(s\\))'"
cmd "Memoire" free -h
cmd "Disques" df -hT -x tmpfs -x devtmpfs -x squashfs -x overlay
cmd "Volumes LVM" sh -c 'lvs 2>/dev/null; vgs 2>/dev/null'
cmd "Ligne de demarrage du noyau" cat /proc/cmdline
cmd "Profil tuned / gouverneur" sh -c 'tuned-adm active 2>/dev/null; cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_governor 2>/dev/null'
cmd "Temperatures" sh -c 'sensors 2>/dev/null | head -60'

# ------------------------------------------------------------------ cartes graphiques
titre "Cartes graphiques"
cmd "nvidia-smi" nvidia-smi
cmd "Topologie" nvidia-smi topo -m
cmd "Liaisons PCIe" sh -c "nvidia-smi --query-gpu=index,name,pcie.link.gen.current,pcie.link.gen.max,pcie.link.width.current,pcie.link.width.max,power.limit,power.max_limit,clocks.max.sm,temperature.gpu --format=csv"
cmd "Pilote" sh -c 'cat /proc/driver/nvidia/version 2>/dev/null; modinfo -F version nvidia 2>/dev/null; dpkg -l | grep -E "nvidia-(driver|open|kernel)|nvidia-container-toolkit" | awk "{print \$2, \$3}"'
cmd "Erreurs Xid et NVRM (noyau)" sh -c 'journalctl -k -b --no-pager -o short-iso 2>/dev/null | grep -Ei "xid|nvrm|pcie bus error|aer" | tail -100'
cmd "Persistence / mode" sh -c "nvidia-smi -q | grep -Ei 'persistence|compute mode|ecc mode|throttle|slowdown' | sort | uniq -c"
fichier cartes-nvidia-smi-q.txt nvidia-smi -q
fichier cartes-lspci.txt sh -c 'lspci -vvv -d 10de: 2>/dev/null'

# ------------------------------------------------------------------ moteur d'inference
titre "Moteur d'inference"
conf "$ETC/vllm.conf"
conf "$ETC/vllm2.conf"
cmd "Version (vLLM)" curl -s -m 5 "$VLLM/version"
cmd "Version (SGLang)" curl -s -m 5 "$VLLM/get_server_info"
cmd "Modele servi" curl -s -m 5 "$VLLM/v1/models"
cmd "Mesures instantanees" sh -c "curl -s -m 5 $VLLM/metrics | grep -E '^(vllm|sglang):(num_requests|num_running|num_queue|kv_cache_usage|gpu_cache_usage|token_usage|spec|prefix_cache|cache_hit|num_preemptions)' | head -60"
cmd "Conteneurs" docker ps -a --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}\t{{.Ports}}'
cmd "Images" docker images --format 'table {{.Repository}}:{{.Tag}}\t{{.Size}}\t{{.CreatedSince}}'
cmd "Docker" sh -c 'docker version --format "{{.Server.Version}}"; docker info 2>/dev/null | grep -iE "runtimes|default runtime|storage driver|docker root"'
for c in vllm vllm2; do
  cmd "Lancement du conteneur $c" docker inspect --format '{{.Config.Image}} {{join .Args " "}}' "$c"
done
[ -f "$ETAT/mesures.tsv" ] && cmd "Mesures des performances (20 dernieres)" tail -20 "$ETAT/mesures.tsv"
[ -f "$ETAT/reglage/dernier.txt" ] && cmd "Dernier reglage automatique" cat "$ETAT/reglage/dernier.txt"
fichier prereglages.json "$BIN/ia-prereglages" --json
fichier modeles.json "$BIN/ia-modeles" liste --json
cmd "Services annexes (documents, voix, deux modeles)" sh -c "grep -E '^IA_(RAG|VOIX|DEUX_MODELES|DOCLING|RECHERCHE_WEB|CODE)=' $ETC/station.conf 2>/dev/null; curl -s -m 5 http://127.0.0.1:8100/sante 2>/dev/null"

# ------------------------------------------------------------------ services
titre "Services"
cmd "Services en echec" systemctl --failed --no-pager
cmd "Etat des services d'IA-Station" sh -c 'for s in vllm vllm2 ia-routeur ia-console ia-metriques ia-parefeu nginx docker nut-monitor; do printf "%-16s %s\n" "$s" "$(systemctl is-active "$s" 2>/dev/null)"; done'
cmd "Minuteries" sh -c 'systemctl list-timers --all --no-pager | grep -E "ia-|apt|NEXT"'
cmd "Ports en ecoute" ss -ltnp
cmd "Adresses" ip -br address
conf "$ETC/station.conf"
conf "$ETC/ia.conf"
[ -f "$ETC/api-cles.tsv" ] && cmd "Cles de l'API (noms seulement)" sh -c "cut -f1,3,4,5,6,7 $ETC/api-cles.tsv"
fichier parefeu-nftables.txt nft list ruleset

# ------------------------------------------------------------------ mises a jour
titre "Mises a jour"
cmd "Paquets en attente" sh -c 'apt list --upgradable 2>/dev/null | tail -n +2 | head -50'
cmd "Paquets bloques" apt-mark showhold
cmd "Dernieres installations" sh -c 'grep -E "^(Start-Date|Commandline|Upgrade|Install)" /var/log/apt/history.log 2>/dev/null | tail -40'
cmd "Redemarrage necessaire" sh -c 'cat /var/run/reboot-required 2>/dev/null || echo non'
cmd "Points de retour" "$BIN/ia-instantane" liste
cmd "Materiel et pilotes" "$BIN/ia-materiel" etat
cmd "Sante des disques (SMART)" "$BIN/ia-disques" etat
cmd "Prise en main a distance (Claude)" "$BIN/ia-claude-distance" etat
cmd "Reseau (adresse, mode, nom .local)" "$BIN/ia-reseau" etat
cmd "Images (ComfyUI)" sh -c "\"$BIN/ia-images\" etat; docker logs --tail 30 ia-images 2>&1"
cmd "Outils MCP (sans adresses secretes)" "$BIN/ia-mcp" etat
cmd "Adaptateurs LoRA" "$BIN/ia-lora" etat
cmd "Certificat HTTPS reconnu" "$BIN/ia-certificat" etat
cmd "Services actifs (ia-audit)" "$BIN/ia-audit"
cmd "Webhooks" "$BIN/ia-webhooks" liste
cmd "Webhooks : derniers envois" "$BIN/ia-webhooks" journal -n 15
cmd "Sauvegarde automatique" "$BIN/ia-sauvegarde-auto" etat
cmd "VPN" sh -c "$BIN/ia-vpn etat; wg show wg-ia 2>/dev/null | grep -v -i 'private'"
cmd "Double authentification de la console" sh -c "grep -q '^IA_CONSOLE_TOTP=\"..*\"' $ETC/console.conf && echo active || echo desactivee"
cmd "Dernieres actions d'administration" tail -n 40 /var/log/ia/console-actions.log
fichier "journaux/lora.log" tail -n 400 /var/log/ia/lora.log
cmd "Evaluations de la qualite" "$BIN/ia-evaluer" --historique
cmd "Isolement du bac a sable" sh -c 'nft list table inet ia_bac_a_sable 2>&1 | grep -E "drop|table"'

# ------------------------------------------------------------------ journaux
journal() { fichier "journaux/$1.log" journalctl --no-pager -o short-iso "${@:2}"; }
journal vllm -u vllm -n 5000
journal vllm2 -u vllm2 -n 3000
journal routeur -u ia-routeur -n 2000
journal console -u ia-console -n 1000
journal maj-vllm -u ia-maj-vllm -n 1000
journal alertes -u ia-alertes -n 500
journal avertissements -b -p warning -n 3000
journal demarrage-precedent -b -1 -p err -n 1000
for c in ia-embeddings ia-reranker ia-voix ia-docling ia-recherche ia-code ia-images ia-mcp ia-lora open-webui; do fichier "journaux/$c.log" sh -c "docker logs --tail 1000 $c"; done
fichier journaux/installation.log tail -n 3000 /var/log/ia-station.log
fichier journaux/nginx-erreurs.log tail -n 1000 /var/log/nginx/error.log
fichier journaux/kern-dmesg.log dmesg -T

# ------------------------------------------------------------------ recette
titre "Recette"
if [ "$RECETTE" = 1 ] && [ -x "$BIN/ia-recette" ]; then
  echo "  recette rapide..."
  cmd "Recette rapide (maintenant)" "$BIN/ia-recette" --rapide
else
  cmd "Derniere recette" cat "$ETAT/recette/derniere.txt"
fi

# ------------------------------------------------------------------ archive
mkdir -p "$DOSSIER"; chmod 700 "$DOSSIER"
ARCHIVE="$DOSSIER/$NOM.tar.gz"
tar -czf "$ARCHIVE" -C "$TRAVAIL" "$NOM"
chmod 600 "$ARCHIVE"
# shellcheck disable=SC2012  # noms produits par ce script, sans caractere special
ls -1t "$DOSSIER"/ia-diagnostic-*.tar.gz 2>/dev/null | tail -n +6 | xargs -r rm -f
echo "Rapport cree : $ARCHIVE ($(du -h "$ARCHIVE" | cut -f1))"
echo "Telechargez-le depuis la console (onglet Journaux) et envoyez-le : les secrets y sont masques."
