#!/usr/bin/env bash
# IA-Station : poste d'inference vLLM pour Ubuntu 24.04, concu pour 2 x NVIDIA RTX 5090.
#
#   sudo ./install.sh                         installation complete
#   sudo ./install.sh --dry-run               affiche ce qui serait fait, sans rien changer
#   options :
#     --profil rapide|equilibre|qualite       modele de depart (defaut : equilibre)
#     --limite-puissance <watts>              plafond de consommation par carte (ex. 450)
#     --sans-webui                            pas d'interface web
#     --sans-stats                            pas de statistiques Grafana
#     --noyau-standard                        garder le noyau d'origine (defaut : noyau HWE, plus recent)
#     --redemarrer-auto                       redemarre seul si le pilote vient d'etre installe
#
# Installe : pilote NVIDIA « open » (obligatoire pour Blackwell), Docker + NVIDIA Container
# Toolkit, vLLM (image officielle, version stable la plus recente) reparti sur les 2 cartes,
# la commande « ia » (local + cloud Claude), Open WebUI, la mise a jour automatique de vLLM,
# les optimisations systeme et la console web d'administration (https://<machine>:8443).
#
# Si le pilote doit etre installe, un redemarrage est necessaire : l'installation
# reprend alors toute seule au demarrage suivant (service ia-station-reprise).
set -Eeuo pipefail
# Pas de point de retour automatique (crochet apt d'ia-instantane) pendant l'installation
export IA_SANS_POINT=1

DRY=0 OUTILS=0 WEBUI=1 STATS=1 PROFIL=equilibre LIMITE_W="" AUTO_REBOOT=0 REPRISE=0 HWE=oui
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY=1 ;;
    --sans-webui) WEBUI=0 ;;
    --sans-stats) STATS=0 ;;
    --noyau-standard) HWE=non ;;
    --profil) PROFIL="${2:?profil manquant}"; shift ;;
    --limite-puissance) LIMITE_W="${2:?nombre de watts manquant}"; shift ;;
    --redemarrer-auto) AUTO_REBOOT=1 ;;
    --reprise) REPRISE=1 ;;
    --outils) OUTILS=1 ;;
    -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
    *) echo "Option inconnue : $1" >&2; exit 1 ;;
  esac
  shift
done

ICI="$(cd "$(dirname "$0")" && pwd)"
SOURCES=(install.sh ia.py ia-console.py ia-commun.sh ia-modele.sh ia-vllm-lancer.sh ia-maj-vllm.sh
         ia-appliquer-vllm.sh ia-optimiser.sh ia-maj-systeme.sh ia-api.sh ia-audit.sh ia-instantane.sh ia-recette.sh
         ia-parefeu.sh ia-alertes.py ia-stats.sh ia-metriques.py ia-grafana-tableau.json ia-prereglages.py
         ia-modeles.py ia-sauvegarde.py ia-ssh.sh ia-onduleur.sh ia-comparer.sh ia-diagnostic.sh ia-regler.py
         ia-routeur.py ia-services.sh ia-deux-modeles.sh ia-sauvegarde-auto.py ia-evaluer.py ia-vpn.sh ia-materiel.sh ia-claude-distance.sh
         ia-webhooks.py ia-reseau.py ia-rapport.py ia-images.py ia-combinaisons.py ia-archive.py ia-studio.py ia-base.py ia-n8n.py ia-indexation.py ia-nuit.py ia-memoire.py ia-comptage.py ia-bascule.py ia-comptage-moteur.py comptage.Dockerfile comfyui.Dockerfile ia-disques.py ia-mcp.py ia-mcp-serveur.py ia-lora.py ia-lora-entrainer.py ia-certificat.sh)
# Avancement, lu par la console (carte « Installation ») : /var/lib/ia/installation.json
ETAPE_NUM=0 ETAPE_NOM=""
ETAPES_TOTAL=$(grep -c '^ *etape "' "${BASH_SOURCE[0]}" 2>/dev/null || true)
[ "${ETAPES_TOTAL:-0}" -gt 0 ] 2>/dev/null || ETAPES_TOTAL=20
avancement() { # avancement <statut> : en_cours | redemarrage | termine | echec
  [ "$DRY" = 1 ] || [ "$OUTILS" = 1 ] && return 0
  mkdir -p /var/lib/ia
  local nom=${ETAPE_NOM//\\/\\\\}; nom=${nom//\"/\\\"}
  printf '{"statut": "%s", "etape": "%s", "numero": %d, "total": %d, "maj": %d}\n' \
    "$1" "$nom" "$ETAPE_NUM" "$ETAPES_TOTAL" "$(date +%s)" > /var/lib/ia/installation.json.tmp \
    && mv /var/lib/ia/installation.json.tmp /var/lib/ia/installation.json
}
PAQUETS_BUREAUTIQUE="libreoffice-writer-nogui libreoffice-calc-nogui libreoffice-impress-nogui"
PAQUETS_BASE="curl ca-certificates gnupg git jq rsync gdisk pciutils htop btop nvtop python3 python3-venv ubuntu-drivers-common
  mokutil nginx nftables nut-server nut-client rclone wireguard-tools qrencode avahi-daemon libnss-mdns python3-yaml poppler-utils"
etape() {
  printf '\n\033[1;36m==> %s\033[0m\n' "$*"
  ETAPE_NUM=$((ETAPE_NUM + 1)); [ "$ETAPE_NUM" -le "$ETAPES_TOTAL" ] || ETAPES_TOTAL=$ETAPE_NUM
  ETAPE_NOM=$*; avancement en_cours || true
}
note()  { printf '    %s\n' "$*"; }
run()   { if [ "$DRY" = 1 ]; then printf '    [simulation] %s\n' "$*"; else "$@"; fi; }
ecrire() { # ecrire <fichier> [mode] : contenu sur l'entree standard
  if [ "$DRY" = 1 ]; then printf '    [simulation] ecrire %s\n' "$1"; cat >/dev/null; return; fi
  mkdir -p "$(dirname "$1")"; cat >"$1"; [ -z "${2:-}" ] || chmod "$2" "$1"
}

[ "$DRY" = 1 ] || [ "$(id -u)" = 0 ] || { echo "Lancez avec sudo." >&2; exit 1; }
# Fichiers et services lisibles par tous (les secrets sont proteges un par un)
umask 022
# shellcheck source=/dev/null
. /etc/os-release
[ "$ID" = ubuntu ] || { echo "Ubuntu 24.04 requis (systeme detecte : $ID)." >&2; exit 1; }
export DEBIAN_FRONTEND=noninteractive

# Reglages memorises (utilisateur, options) pour la reprise apres redemarrage
# shellcheck source=/dev/null
[ -f /etc/ia/station.conf ] && . /etc/ia/station.conf
# Utilisateur principal : celui qui lance sudo, sinon le premier compte cree (installation par ISO)
UTIL="${IA_UTILISATEUR:-${SUDO_USER:-$(logname 2>/dev/null || id -nu 1000 2>/dev/null || echo root)}}"
LIMITE_W="${LIMITE_W:-${IA_LIMITE_W:-}}"
[ "$REPRISE" = 1 ] && note "Reprise de l'installation apres redemarrage"

banniere() { # message affiche sur l'ecran de connexion de la machine (\4 = son adresse IP)
  [ "$DRY" = 1 ] || [ "$OUTILS" = 1 ] && return 0
  mkdir -p /etc/issue.d
  printf '%s\n' "IA-Station : $1" "Console d'administration : https://\\4:8443" "" > /etc/issue.d/ia-station.issue
}
banniere "installation en cours (suivi : sudo tail -f /var/log/ia-station.log)"
echec_installation() {
  [ "$OUTILS" = 1 ] && return 0   # mise a jour des outils : ia-maj-systeme gere l'echec (retour)
  avancement echec || true
  banniere "ECHEC de l installation (voir /var/log/ia-station.log). Nouvel essai au prochain demarrage, ou : sudo /opt/ia-station/install.sh"
  [ -x /usr/local/bin/ia-webhooks ] && /usr/local/bin/ia-webhooks emettre installation.terminee "Installation en échec" \
    "L'installation d'IA-Station s'est arrêtée (journal : /var/log/ia-station.log)." --gravite critique >/dev/null 2>&1 || true
}
trap echec_installation ERR

# ------------------------------------------------------------------ fichiers d'IA-Station
etape "Copie d'IA-Station dans /opt/ia-station"
if [ "$ICI" != /opt/ia-station ]; then
  run mkdir -p /opt/ia-station
  for f in "${SOURCES[@]}"; do run install -m 755 "$ICI/$f" "/opt/ia-station/$f"; done
  # Version publiee (ISO ou mise a jour des outils)
  if [ -f "$ICI/VERSION" ]; then run install -m 644 "$ICI/VERSION" /opt/ia-station/VERSION; fi
fi
if [ ! -f /etc/ia/station.conf ]; then
  ecrire /etc/ia/station.conf <<EOF
# Reglages de la machine (modifiables dans la console web, onglet Optimisation)
IA_UTILISATEUR="$UTIL"
IA_LIMITE_W="$LIMITE_W"
IA_NOYAU_OPTI="oui"
IA_SWAP="non"
IA_ALLEGER="oui"
IA_WEBUI="$( [ "$WEBUI" = 1 ] && echo oui || echo non )"
IA_NOYAU_HWE="$HWE"
IA_TUNED_PROFIL="accelerator-performance"
IA_MITIGATIONS="oui"
# API distante (passerelle HTTPS + cles) : fermee tant qu'aucune cle n'est creee
IA_API="oui"
IA_API_PORT="443"
IA_API_HTTP="non"
# Pare-feu : SSH, console, API et Open WebUI accessibles depuis les reseaux prives seulement
IA_PAREFEU="oui"
IA_PAREFEU_RESEAUX="local"
IA_PAREFEU_API_PARTOUT="non"
# Statistiques Grafana (https://<machine>:3001)
IA_STATS="$( [ "$STATS" = 1 ] && echo oui || echo non )"
# SSH : connexion par cle uniquement (a activer apres avoir ajoute une cle, console Securite & alertes)
IA_SSH_CLES_SEULEMENT="non"
# Onduleur : arret propre apres ce nombre de minutes sur batterie (0 = a la batterie faible)
IA_ONDULEUR_DELAI="5"
# Documents (embeddings + reranker sur le processeur) et voix (dictee + lecture) : oui | non
IA_RAG="oui"
# Embeddings et reranker sur les cartes graphiques (le moteur cede 3 Go par carte) : sudo ia-services rag-gpu oui|non
IA_RAG_GPU="non"
IA_VOIX="non"
# Deux modeles en meme temps, une carte chacun (ia-deux-modeles) : oui | non
IA_DEUX_MODELES="non"
# Open WebUI : lecture des documents (Docling), recherche web (SearXNG), execution du code (bac a sable)
IA_DOCLING="oui"
# Docling sur la seconde carte quand les documents sont sur les cartes : sudo ia-services docling-gpu oui|non
IA_DOCLING_GPU="oui"
IA_RECHERCHE_WEB="oui"
IA_CODE="oui"
# Indexation de nuit d'un dossier Nextcloud dans la base (ia-indexation) : oui | non
IA_INDEXATION="non"
IA_INDEXATION_URL=""
IA_INDEXATION_COMPTE=""
IA_INDEXATION_DOSSIER=""
IA_INDEXATION_DEBUT="00:30"
IA_INDEXATION_FIN="02:00"
# Nuit d'indexation (ia-nuit) : cartes reservees a l'indexation d'Atlas, sans service de discussion : oui | non
IA_NUIT="non"
IA_NUIT_DEBUT="00:30"
IA_NUIT_FIN="06:30"
IA_NUIT_MODELE=""
IA_NUIT_REPARTITION=""
IA_NUIT_SEQUENCES="64"
# Memoire de chaque utilisateur dans Open WebUI (ia-memoire) : oui | non
IA_MEMOIRE="oui"
IA_MEMOIRE_MODELES="local assistant-documents"
# Acces a distance par VPN WireGuard (ia-vpn) : oui | non
IA_VPN="non"
IA_VPN_PORT="51820"
IA_VPN_ADRESSE=""
# Generation d'images ComfyUI (ia-images) : oui | non ; place carte (seconde carte entiere) | partage
IA_IMAGES="non"
IA_IMAGES_PLACE="carte"
IA_IMAGES_MODELES="z-image-turbo"
IA_IMAGES_INTERFACE="non"
IA_IMAGES_MEMOIRE="14"
EOF
elif [ -n "$LIMITE_W" ] && [ "$DRY" = 0 ]; then
  sed -i "s/^IA_LIMITE_W=.*/IA_LIMITE_W=\"$LIMITE_W\"/" /etc/ia/station.conf
fi
# Mise a niveau d'une installation anterieure : reglages ajoutes depuis
if [ "$DRY" = 0 ] && ! grep -q '^IA_PAREFEU=' /etc/ia/station.conf; then
  printf '%s\n' '# Pare-feu : SSH, console, API et Open WebUI accessibles depuis les reseaux prives seulement' \
    'IA_PAREFEU="oui"' 'IA_PAREFEU_RESEAUX="local"' 'IA_PAREFEU_API_PARTOUT="non"' >> /etc/ia/station.conf
fi
if [ "$DRY" = 0 ] && ! grep -q '^IA_SSH_CLES_SEULEMENT=' /etc/ia/station.conf; then
  printf '%s\n' 'IA_SSH_CLES_SEULEMENT="non"' 'IA_ONDULEUR_DELAI="5"' >> /etc/ia/station.conf
fi
if [ "$DRY" = 0 ] && ! grep -q '^IA_RAG=' /etc/ia/station.conf; then
  printf '%s\n' '# Documents (embeddings + reranker sur le processeur) et voix (dictee + lecture) : oui | non' \
    'IA_RAG="oui"' 'IA_VOIX="non"' '# Deux modeles en meme temps, une carte chacun (ia-deux-modeles) : oui | non' \
    'IA_DEUX_MODELES="non"' >> /etc/ia/station.conf
fi
if [ "$DRY" = 0 ] && ! grep -q '^IA_RAG_GPU=' /etc/ia/station.conf; then
  printf '%s\n' '# Embeddings et reranker sur les cartes graphiques (le moteur cede 3 Go par carte) : sudo ia-services rag-gpu oui|non' \
    'IA_RAG_GPU="non"' >> /etc/ia/station.conf
fi
if [ "$DRY" = 0 ] && ! grep -q '^IA_DOCLING=' /etc/ia/station.conf; then
  printf '%s\n' '# Open WebUI : lecture des documents (Docling), recherche web (SearXNG), execution du code (bac a sable)' \
    'IA_DOCLING="oui"' 'IA_RECHERCHE_WEB="oui"' 'IA_CODE="oui"' >> /etc/ia/station.conf
fi
if [ "$DRY" = 0 ] && ! grep -q '^IA_DOCLING_GPU=' /etc/ia/station.conf; then
  # Installation anterieure : le reglage est ajoute, la bascule (moteur redemarre) se fait par ia-services docling-gpu oui
  printf '%s\n' '# Docling sur la seconde carte quand les documents sont sur les cartes : sudo ia-services docling-gpu oui|non' \
    'IA_DOCLING_GPU="non"' >> /etc/ia/station.conf
fi
if [ "$DRY" = 0 ] && ! grep -q '^IA_INDEXATION=' /etc/ia/station.conf; then
  printf '%s\n' "# Indexation de nuit d'un dossier Nextcloud dans la base (ia-indexation) : oui | non" \
    'IA_INDEXATION="non"' 'IA_INDEXATION_URL=""' 'IA_INDEXATION_COMPTE=""' 'IA_INDEXATION_DOSSIER=""' \
    'IA_INDEXATION_DEBUT="00:30"' 'IA_INDEXATION_FIN="02:00"' >> /etc/ia/station.conf
fi
if [ "$DRY" = 0 ] && ! grep -q '^IA_NUIT=' /etc/ia/station.conf; then
  printf '%s\n' "# Nuit d'indexation (ia-nuit) : cartes reservees a l'indexation d'Atlas, sans service de discussion : oui | non" \
    'IA_NUIT="non"' 'IA_NUIT_DEBUT="00:30"' 'IA_NUIT_FIN="06:30"' 'IA_NUIT_MODELE=""' 'IA_NUIT_REPARTITION=""' \
    'IA_NUIT_SEQUENCES="64"' >> /etc/ia/station.conf
fi
if [ "$DRY" = 0 ] && ! grep -q '^IA_MEMOIRE=' /etc/ia/station.conf; then
  printf '%s\n' "# Memoire de chaque utilisateur dans Open WebUI (ia-memoire) : oui | non" \
    'IA_MEMOIRE="oui"' 'IA_MEMOIRE_MODELES="local assistant-documents"' >> /etc/ia/station.conf
fi
if [ "$DRY" = 0 ] && ! grep -q '^IA_VPN=' /etc/ia/station.conf; then
  printf '%s\n' '# Acces a distance par VPN WireGuard (ia-vpn) : oui | non' 'IA_VPN="non"' 'IA_VPN_PORT="51820"' 'IA_VPN_ADRESSE=""' >> /etc/ia/station.conf
fi
if [ "$DRY" = 0 ] && ! grep -q '^IA_IMAGES=' /etc/ia/station.conf; then
  printf '%s\n' "# Generation d'images ComfyUI (ia-images) : oui | non ; place carte (seconde carte entiere) | partage" \
    'IA_IMAGES="non"' 'IA_IMAGES_PLACE="carte"' 'IA_IMAGES_MODELES="z-image-turbo"' 'IA_IMAGES_INTERFACE="non"' 'IA_IMAGES_MEMOIRE="14"' >> /etc/ia/station.conf
fi
if [ "$DRY" = 0 ] && ! grep -q '^IA_STATS=' /etc/ia/station.conf; then
  printf '%s\n' '# Statistiques Grafana (https://<machine>:3001)' "IA_STATS=\"$( [ "$STATS" = 1 ] && echo oui || echo non )\"" >> /etc/ia/station.conf
fi
if [ ! -f /etc/ia/alertes.conf ]; then
  ecrire /etc/ia/alertes.conf 600 <<'EOF'
# Alertes (ntfy, Telegram, e-mail) : a renseigner dans la console, onglet Securite & alertes
IA_ALERTES_NTFY_SERVEUR="https://ntfy.sh"
IA_ALERTES_NTFY_SUJET=""
IA_ALERTES_TEMP_MAX="85"
IA_ALERTES_DISQUE_MIN="10"
# Rapport de la semaine, le lundi a 8 h, sur les memes canaux ; prix du kWh pour estimer le cout (ex. 0.25)
IA_RAPPORT_HEBDO="oui"
IA_RAPPORT_PRIX_KWH=""
EOF
fi
if [ "$DRY" = 0 ] && [ -f /etc/ia/alertes.conf ] && ! grep -q '^IA_RAPPORT_HEBDO=' /etc/ia/alertes.conf; then
  printf '%s\n' '# Rapport de la semaine, le lundi a 8 h, sur les memes canaux ; prix du kWh pour estimer le cout (ex. 0.25)' \
    'IA_RAPPORT_HEBDO="oui"' 'IA_RAPPORT_PRIX_KWH=""' >> /etc/ia/alertes.conf
fi

# ------------------------------------------------------------------ outils et console (tot)
# Installes avant tout le reste : la console web suit l'installation (avancement, journal) des les
# premieres minutes, y compris pendant le redemarrage pour le pilote NVIDIA.
etape "Outils d'IA-Station et console web (suivi de l'installation : https://<machine>:8443)"
CONSOLE_CHANGEE=0
cmp -s /opt/ia-station/ia-console.py /usr/local/bin/ia-console 2>/dev/null || CONSOLE_CHANGEE=1
run install -D -m 644 /opt/ia-station/ia-commun.sh /usr/local/lib/ia/ia-commun.sh
for outil in ia-vllm-lancer ia-modele ia-maj-vllm ia-appliquer-vllm ia-optimiser ia-maj-systeme ia-api ia-audit ia-instantane ia-recette ia-parefeu ia-stats ia-ssh ia-onduleur ia-comparer ia-diagnostic ia-services ia-deux-modeles ia-vpn ia-materiel ia-claude-distance ia-certificat; do
  run install -m 755 "/opt/ia-station/$outil.sh" "/usr/local/bin/$outil"
done
run install -m 755 /opt/ia-station/ia-console.py /usr/local/bin/ia-console
run install -m 755 /opt/ia-station/ia-alertes.py /usr/local/bin/ia-alertes
run install -m 755 /opt/ia-station/ia-metriques.py /usr/local/bin/ia-metriques
run install -m 755 /opt/ia-station/ia-prereglages.py /usr/local/bin/ia-prereglages
run install -m 755 /opt/ia-station/ia-modeles.py /usr/local/bin/ia-modeles
run install -m 755 /opt/ia-station/ia-sauvegarde.py /usr/local/bin/ia-sauvegarde
run install -m 755 /opt/ia-station/ia-regler.py /usr/local/bin/ia-regler
run install -m 755 /opt/ia-station/ia-routeur.py /usr/local/bin/ia-routeur
run install -m 755 /opt/ia-station/ia-sauvegarde-auto.py /usr/local/bin/ia-sauvegarde-auto
run install -m 755 /opt/ia-station/ia-evaluer.py /usr/local/bin/ia-evaluer
run install -m 755 /opt/ia-station/ia-webhooks.py /usr/local/bin/ia-webhooks
run install -m 755 /opt/ia-station/ia-reseau.py /usr/local/bin/ia-reseau
run install -m 755 /opt/ia-station/ia-rapport.py /usr/local/bin/ia-rapport
run install -m 755 /opt/ia-station/ia-images.py /usr/local/bin/ia-images
run install -m 755 /opt/ia-station/ia-combinaisons.py /usr/local/bin/ia-combinaisons
run install -m 755 /opt/ia-station/ia-archive.py /usr/local/bin/ia-archive
run install -m 755 /opt/ia-station/ia-studio.py /usr/local/bin/ia-studio
run install -m 755 /opt/ia-station/ia-base.py /usr/local/bin/ia-base
run install -m 755 /opt/ia-station/ia-n8n.py /usr/local/bin/ia-n8n
run install -m 755 /opt/ia-station/ia-indexation.py /usr/local/bin/ia-indexation
run install -m 755 /opt/ia-station/ia-nuit.py /usr/local/bin/ia-nuit
# Nuit d'indexation deja active : unites reecrites (nouvelle version de l'outil)
if [ "$DRY" = 0 ] && grep -q '^IA_NUIT="oui"' /etc/ia/station.conf; then
  run /usr/local/bin/ia-nuit configurer >/dev/null || note "Nuit d'indexation : a verifier (sudo ia-nuit etat)"
fi
run install -m 755 /opt/ia-station/ia-memoire.py /usr/local/bin/ia-memoire
run install -D -m 644 /opt/ia-station/comfyui.Dockerfile /usr/local/lib/ia/comfyui.Dockerfile
run install -m 755 /opt/ia-station/ia-comptage.py /usr/local/bin/ia-comptage
run install -m 755 /opt/ia-station/ia-bascule.py /usr/local/bin/ia-bascule
# Bascule des cartes vers le comptage : jamais active au demarrage. ExecStopPost remet le modele de discussion
# dans tous les cas ; la reprise remet le comptage ordinaire si la machine a redemarre pendant une bascule.
ecrire /etc/systemd/system/ia-bascule.service <<'EOF'
[Unit]
Description=IA-Station : cartes graphiques donnees au comptage de personnes
# Pas de After=vllm.service : ExecStopPost relance vllm, qui attendrait alors la fin de cet arret (blocage)
After=docker.service

[Service]
ExecStart=/usr/local/bin/ia-bascule veiller
ExecStopPost=/usr/local/bin/ia-bascule retablir
KillMode=mixed
RuntimeMaxSec=25h
TimeoutStopSec=95min
EOF
ecrire /etc/systemd/system/ia-bascule-reprise.service <<'EOF'
[Unit]
Description=IA-Station : fin d'une bascule comptage interrompue par un redemarrage
After=docker.service vllm.service
ConditionPathExists=/var/lib/ia/bascule-avant.json

[Service]
Type=oneshot
ExecStart=/usr/local/bin/ia-bascule retablir --demarrage
TimeoutStartSec=95min

[Install]
WantedBy=multi-user.target
EOF
run systemctl daemon-reload
run systemctl enable ia-bascule-reprise.service
run install -D -m 644 /opt/ia-station/ia-comptage-moteur.py /usr/local/lib/ia/ia-comptage-moteur.py
run install -D -m 644 /opt/ia-station/comptage.Dockerfile /usr/local/lib/ia/comptage.Dockerfile
# Images de mesure du comptage oubliees : effacees apres 30 jours, meme si l'outil n'est plus utilise
ecrire /etc/tmpfiles.d/ia-comptage.conf <<'EOF'
e /var/lib/ia/comptage/echantillons - - - 30d
EOF
run install -m 755 /opt/ia-station/ia-disques.py /usr/local/bin/ia-disques
run install -m 755 /opt/ia-station/ia-mcp.py /usr/local/bin/ia-mcp
run install -D -m 644 /opt/ia-station/ia-mcp-serveur.py /usr/local/lib/ia/ia-mcp-serveur.py
run install -m 755 /opt/ia-station/ia-lora.py /usr/local/bin/ia-lora
run install -D -m 644 /opt/ia-station/ia-lora-entrainer.py /usr/local/lib/ia/ia-lora-entrainer.py
if [ ! -f /etc/ia/console.crt ]; then
  # Certificat auto-signe (nom et adresses IP de la machine), partage par la console et l'API
  run /usr/local/bin/ia-api certificat
fi
if [ "$DRY" = 1 ]; then
  note "[simulation] definition du mot de passe de la console"
elif ! grep -q '^IA_CONSOLE_HASH="scrypt' /etc/ia/console.conf 2>/dev/null; then
  if [ -n "${IA_CONSOLE_HASH:-}" ]; then
    HASH=$IA_CONSOLE_HASH
  elif [ -t 0 ]; then
    until HASH=$(/usr/local/bin/ia-console --definir-mot-de-passe-sortie); do :; done
  else
    MDP=$(python3 -c 'import secrets; print(secrets.token_urlsafe(12))')
    HASH=$(printf '%s\n' "$MDP" | /usr/local/bin/ia-console --hacher)
    (umask 077; echo "$MDP" > /root/ia-console-mot-de-passe.txt)
    note "Mot de passe genere : voir /root/ia-console-mot-de-passe.txt (changez-le : sudo ia-console --definir-mot-de-passe)"
  fi
  ecrire /etc/ia/console.conf 600 <<EOF
# Console web d'IA-Station
IA_CONSOLE_PORT="8443"
IA_CONSOLE_ECOUTE="0.0.0.0"
IA_CONSOLE_TLS="oui"
IA_CONSOLE_HASH="$HASH"
EOF
  rm -f /etc/ia/console.hash
fi
ecrire /etc/systemd/system/ia-console.service <<'EOF'
[Unit]
Description=IA-Station : console web d'administration
After=network-online.target

[Service]
ExecStart=/usr/bin/python3 /usr/local/bin/ia-console
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
# Rapport de la semaine (ici : la mise a jour des outils seule le met aussi en place)
ecrire /etc/systemd/system/ia-rapport.service <<'EOF'
[Unit]
Description=IA-Station : rapport de la semaine
After=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/bin/ia-rapport envoyer --si-active
TimeoutStartSec=10min
EOF
# Rapport quotidien des documents (RAG) : envoye seulement si IA_RAPPORT_RAG="oui" (console, alertes)
ecrire /etc/systemd/system/ia-indexation-rapport.service <<'EOF'
[Unit]
Description=IA-Station : rapport quotidien des documents (RAG)
After=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/bin/ia-indexation rapport envoyer --si-active
TimeoutStartSec=10min
EOF
ecrire /etc/systemd/system/ia-indexation-rapport.timer <<'EOF'
[Unit]
Description=IA-Station : rapport quotidien des documents, chaque matin a 7 h 40

[Timer]
OnCalendar=*-*-* 07:40:00
Persistent=true
RandomizedDelaySec=2min

[Install]
WantedBy=timers.target
EOF
ecrire /etc/systemd/system/ia-rapport.timer <<'EOF'
[Unit]
Description=IA-Station : rapport de la semaine, le lundi a 8 h

[Timer]
OnCalendar=Mon *-*-* 08:00:00
Persistent=true
RandomizedDelaySec=5min

[Install]
WantedBy=timers.target
EOF
# Renouvellement du certificat reconnu (Tailscale ; Let's Encrypt a son propre minuteur, certbot.timer)
ecrire /etc/systemd/system/ia-certificat.service <<'EOF'
[Unit]
Description=IA-Station : renouvellement du certificat HTTPS reconnu
After=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/bin/ia-certificat renouveler
EOF
ecrire /etc/systemd/system/ia-certificat.timer <<'EOF'
[Unit]
Description=IA-Station : renouvellement du certificat HTTPS reconnu (chaque jour)

[Timer]
OnCalendar=daily
RandomizedDelaySec=2h
Persistent=true

[Install]
WantedBy=timers.target
EOF
# Studio images (ia-studio) : vLLM-Omni sur les deux cartes, a la place du modele de texte pendant une
# seance. Jamais active au demarrage ; le nettoyage remet le texte, ComfyUI et les documents si la machine
# a redemarre pendant une seance.
ecrire /etc/systemd/system/ia-studio.service <<'EOF'
[Unit]
Description=IA-Station : studio images (vLLM-Omni sur les deux cartes)
After=docker.service vllm.service vllm2.service
Requires=docker.service
Conflicts=vllm.service vllm2.service

[Service]
ExecStartPre=-/usr/bin/docker rm -f ia-studio
ExecStart=/usr/local/bin/ia-studio lancer
ExecStop=/usr/bin/docker stop -t 30 ia-studio
ExecStopPost=/usr/local/bin/ia-studio retablir
TimeoutStartSec=infinity
TimeoutStopSec=40min
EOF
ecrire /etc/systemd/system/ia-studio-nettoyage.service <<'EOF'
[Unit]
Description=IA-Station : fin d'une seance de studio images interrompue par un redemarrage
After=docker.service
Requires=docker.service

[Service]
Type=oneshot
ExecStart=/usr/local/bin/ia-studio retablir --demarrage
TimeoutStartSec=40min

[Install]
WantedBy=multi-user.target
EOF
run systemctl daemon-reload
run systemctl enable ia-console
run systemctl enable ia-studio-nettoyage.service
run systemctl enable --now ia-rapport.timer
run systemctl enable --now ia-indexation-rapport.timer
run systemctl enable --now ia-certificat.timer
# Redemarree seulement si elle a change (sinon les personnes connectees seraient deconnectees)
if [ "${IA_CONSOLE_RELANCE:-oui}" = oui ] && { [ "$CONSOLE_CHANGEE" = 1 ] || ! systemctl is-active -q ia-console; }; then
  run systemctl restart ia-console
fi
if [ -f /root/ia-console-mot-de-passe.txt ]; then
  banniere "installation en cours. Suivi dans la console ; mot de passe initial : sudo cat /root/ia-console-mot-de-passe.txt"
fi

# Mise a jour des outils seule (ia-maj-systeme --outils) : ni disque, ni noyau, ni pilote, ni Docker,
# ni modele ; seuls les services d'IA-Station qui tournent en permanence sont relances (quelques secondes)
if [ "$OUTILS" = 1 ]; then
  etape "Paquets utiles aux nouveaux outils"
  run apt-get update -q >/dev/null 2>&1 || note "Liste des paquets non rafraichie (reseau ?)"
  # shellcheck disable=SC2086
  run apt-get install -y -q --no-upgrade $PAQUETS_BASE >/dev/null 2>&1 \
    || note "Certains paquets n'ont pas pu etre installes (sudo apt-get update, puis nouvel essai)"
  # smartmontools : sante des disques (ia-disques, alertes) ; sans les paquets recommandes (serveur de courrier)
  run apt-get install -y -q --no-upgrade --no-install-recommends smartmontools >/dev/null 2>&1 \
    || note "smartmontools indisponible : pas d'alerte sur la sante des disques"
  # LibreOffice sans interface : conversion des anciens .doc/.xls/.ppt avant lecture (ia-indexation)
  # shellcheck disable=SC2086
  run apt-get install -y -q --no-upgrade --no-install-recommends $PAQUETS_BUREAUTIQUE >/dev/null 2>&1 \
    || note "LibreOffice indisponible : les anciens fichiers .doc/.xls/.ppt ne seront pas indexes"
  systemctl is-enabled -q avahi-daemon 2>/dev/null || run systemctl enable --now avahi-daemon 2>/dev/null || true
  if [ -d /opt/ia/venv ]; then run install -m 755 /opt/ia-station/ia.py /opt/ia/ia.py; fi
  run systemctl daemon-reload
  for s in ia-routeur ia-metriques; do
    if systemctl is-active -q "$s"; then run systemctl restart "$s"; fi
  done
  if [ -f /etc/ia/mcp.json ] && command -v docker >/dev/null; then
    run /usr/local/bin/ia-mcp appliquer >/dev/null || note "Outils MCP : a verifier (sudo ia-mcp appliquer)"
  fi
  if command -v docker >/dev/null && [ "$(docker inspect -f '{{.State.Status}}' open-webui 2>/dev/null)" = running ]; then
    run /usr/local/bin/ia-memoire appliquer >/dev/null || note "Memoire des utilisateurs : a verifier (sudo ia-memoire etat)"
  fi
  # Gabarits des nouveaux outils : passerelle nginx et unites de demarrage (ia-optimiser les reecrit
  # seulement s'ils ont change)
  if [ -f /etc/ia/station.conf ]; then
    run /usr/local/bin/ia-api appliquer >/dev/null || note "API distante : a verifier (sudo ia-api appliquer)"
    run /usr/local/bin/ia-optimiser >/dev/null || note "Optimisations : a verifier (sudo ia-optimiser)"
  fi
  if systemctl is-enabled -q ia-parefeu 2>/dev/null; then
    run /usr/local/bin/ia-parefeu appliquer --force >/dev/null || note "Pare-feu : regles non rechargees"
  fi
  etape "Termine"
  note "Outils d'IA-Station a jour ($(cat /opt/ia-station/VERSION 2>/dev/null || echo version inconnue))."
  exit 0
fi

# ------------------------------------------------------------------ espace disque
# L'installeur d'Ubuntu ne donne a la partition systeme (LVM) que la moitie du disque. Les modeles
# (33 a 70 Go chacun) et les images Docker ont besoin de place : on l'agrandit, en gardant une
# reserve (10 % du disque, entre 8 et 40 Go) pour le point de retour pris avant les mises a jour.
etape "Espace disque : partition systeme agrandie, reserve pour le retour arriere"
RACINE=$(findmnt -no SOURCE / 2>/dev/null || true)
if [ "$DRY" = 1 ]; then
  note "[simulation] lvextend -r -L +<espace libre - reserve> <volume racine>"
elif [ -n "$RACINE" ] && lvs "$RACINE" >/dev/null 2>&1; then
  VG=$(lvs --noheadings -o vg_name "$RACINE" | tr -d ' ')
  # LC_ALL=C : sinon LVM ecrit « 40,00 » en francais
  TOTAL=$(LC_ALL=C vgs --noheadings --units g --nosuffix -o vg_size "$VG" | tr -d ' ' | cut -d. -f1)
  LIBRE=$(LC_ALL=C vgs --noheadings --units g --nosuffix -o vg_free "$VG" | tr -d ' ' | cut -d. -f1)
  RESERVE=$(( TOTAL / 10 )); [ "$RESERVE" -gt 40 ] && RESERVE=40; [ "$RESERVE" -lt 8 ] && RESERVE=8
  AJOUT=$(( LIBRE - RESERVE ))
  if [ "$AJOUT" -gt 1 ]; then
    lvextend -r -L "+${AJOUT}G" "$RACINE" >/dev/null && note "Partition systeme agrandie de ${AJOUT} Go ($(df -h --output=size / | tail -1 | tr -d ' ') au total), ${RESERVE} Go reserves au retour arriere"
  else
    note "Partition systeme deja agrandie ($(df -h --output=size / | tail -1 | tr -d ' ')), ${LIBRE} Go libres pour le retour arriere"
  fi
else
  note "Partition systeme hors LVM : retour arriere systeme indisponible ($(df -h --output=avail / | tail -1 | tr -d ' ') libres)"
fi

# ------------------------------------------------------------------ acces Internet
if [ "$DRY" = 0 ] && ! curl -fsS -m 20 -o /dev/null http://archive.ubuntu.com/ubuntu/; then
  echo "Pas d'acces Internet : necessaire pour le pilote, Docker, vLLM et le modele." >&2
  banniere "en attente d'Internet (cable reseau ?). Nouvel essai au prochain demarrage, ou : sudo /opt/ia-station/install.sh"
  exit 1
fi

# ------------------------------------------------------------------ paquets de base
etape "Paquets de base"
run apt-get update -q
# shellcheck disable=SC2086
run apt-get install -y -q $PAQUETS_BASE
# avahi : la machine repond au nom <machine>.local sur le reseau local (sans toucher a la box)
run systemctl enable --now avahi-daemon || note "avahi-daemon : nom .local indisponible"
# tuned : profils d'optimisation systeme maintenus (accelerator-performance pour les GPU)
run apt-get install -y -q tuned || note "tuned indisponible : optimisations manuelles seulement"
# smartmontools : sante des disques (ia-disques, alertes) ; sans les paquets recommandes (serveur de courrier)
run apt-get install -y -q --no-install-recommends smartmontools || note "smartmontools indisponible : pas d'alerte sur la sante des disques"
# LibreOffice sans interface : conversion des anciens .doc/.xls/.ppt avant lecture (ia-indexation)
# shellcheck disable=SC2086
run apt-get install -y -q --no-install-recommends $PAQUETS_BUREAUTIQUE \
  || note "LibreOffice indisponible : les anciens fichiers .doc/.xls/.ppt ne seront pas indexes"

# ------------------------------------------------------------------ materiel
etape "Detection des cartes graphiques"
NB_GPU=$(lspci 2>/dev/null | grep -Ei 'vga|3d controller' | grep -ci nvidia || true)
note "Cartes NVIDIA detectees : $NB_GPU"
lspci 2>/dev/null | grep -Ei 'vga|3d controller' | grep -i nvidia | sed 's/^/      /' || true
if [ "$NB_GPU" -eq 0 ]; then
  if [ "$DRY" = 0 ]; then
    echo "Aucune carte NVIDIA detectee : IA-Station exige des GPU NVIDIA." >&2
    banniere "ARRET : aucune carte NVIDIA detectee (cartes bien enfichees et alimentees ?)"
    exit 1
  fi
  note "(simulation : on continue comme s'il y avait 2 cartes)"; NB_GPU=2
fi
case "$NB_GPU" in
  1|2|4|8) TP=$NB_GPU ;;
  *) TP=1; note "ATTENTION : $NB_GPU cartes ; vLLM exige 1, 2, 4 ou 8 cartes pour le partage. Utilisation d'une seule." ;;
esac
[ "$NB_GPU" = 2 ] || note "Note : IA-Station est regle pour 2 cartes ; les profils de modeles supposent 64 Go au total."

# ------------------------------------------------------------------ noyau
REDEMARRAGE=0
# shellcheck source=/dev/null
[ -f /etc/ia/station.conf ] && . /etc/ia/station.conf
if [ "${IA_NOYAU_HWE:-$HWE}" = oui ]; then
  etape "Noyau HWE (plus recent : meilleur support des processeurs, cartes meres et PCIe 5 recents)"
  SAVEUR=generic-hwe-24.04
  run apt-get install -y -q linux-generic-hwe-24.04
else
  SAVEUR=generic
fi
if [ "$DRY" = 0 ]; then
  NOYAU_RECENT=$(find /boot -maxdepth 1 -name 'vmlinuz-*' -printf '%f\n' | sed 's/^vmlinuz-//' | sort -V | tail -1)
  if [ -n "$NOYAU_RECENT" ] && [ "$(uname -r)" != "$NOYAU_RECENT" ]; then
    note "Noyau $NOYAU_RECENT installe : actif apres redemarrage (actuel : $(uname -r))"; REDEMARRAGE=1
  fi
fi

# ------------------------------------------------------------------ pilote NVIDIA
etape "Pilote NVIDIA (version « open », 570 ou plus, obligatoire pour les RTX 50xx)"
# Modules precompiles et signes par Canonical (linux-modules-nvidia-*) : compatibles Secure Boot,
# rien a compiler, toujours alignes sur le noyau. Repli sur DKMS s'ils n'existent pas.
if command -v nvidia-smi >/dev/null && nvidia-smi >/dev/null 2>&1; then
  VERSION_PILOTE=$(nvidia-smi --query-gpu=driver_version --format=csv,noheader | head -1)
  BRANCHE=${VERSION_PILOTE%%.*}
  note "Pilote actif : $VERSION_PILOTE"
  [ "$BRANCHE" -ge 570 ] || note "ATTENTION : pilote trop ancien pour les RTX 5090 (570 minimum)."
else
  BRANCHE=""
  for b in $(apt-cache pkgnames nvidia-driver- 2>/dev/null | sed -nE 's/^nvidia-driver-([0-9]+)-open$/\1/p' | sort -rn); do
    if apt-cache show "linux-modules-nvidia-$b-open-$SAVEUR" >/dev/null 2>&1; then BRANCHE=$b; break; fi
    [ -z "$BRANCHE" ] && BRANCHE=$b   # a defaut, la plus recente (DKMS)
  done
  [ -n "$BRANCHE" ] || { [ "$DRY" = 1 ] && BRANCHE=615; }
  [ -n "$BRANCHE" ] || { echo "Aucun paquet nvidia-driver-*-open disponible dans les depots." >&2
                         banniere "ARRET : aucun pilote NVIDIA disponible dans les depots Ubuntu"; exit 1; }
  if [ "$DRY" = 0 ] && [ "$BRANCHE" -lt 570 ]; then
    echo "Le pilote disponible ($BRANCHE) est trop ancien pour les RTX 5090 (570 minimum). Mettez Ubuntu a jour." >&2
    banniere "ARRET : pilote NVIDIA disponible trop ancien ($BRANCHE, 570 minimum)"; exit 1
  fi
fi
PAQUETS_PILOTE=("nvidia-driver-$BRANCHE-open")
if apt-cache show "linux-modules-nvidia-$BRANCHE-open-$SAVEUR" >/dev/null 2>&1 || [ "$DRY" = 1 ]; then
  PAQUETS_PILOTE=("linux-modules-nvidia-$BRANCHE-open-$SAVEUR" "${PAQUETS_PILOTE[@]}")
  note "Branche $BRANCHE, modules signes pour le noyau $SAVEUR"
else
  note "Pas de modules signes pour la branche $BRANCHE : compilation DKMS"
  if mokutil --sb-state 2>/dev/null | grep -qi enabled; then
    note "ATTENTION : Secure Boot actif. Un module DKMS non signe ne se chargera pas :"
    note "            desactivez le Secure Boot dans le BIOS, ou enregistrez la cle MOK au redemarrage."
  fi
fi
if ! dpkg -s "${PAQUETS_PILOTE[@]}" >/dev/null 2>&1; then
  run apt-get install -y -q "${PAQUETS_PILOTE[@]}"
  command -v nvidia-smi >/dev/null && nvidia-smi >/dev/null 2>&1 || REDEMARRAGE=1
fi
# Le pilote libre « nouveau » ne doit jamais prendre les cartes avant le pilote NVIDIA (sinon :
# « NVRM: GPU ... is already bound to nouveau » et cartes inutilisables) : liste noire, ligne du noyau
# et initramfs regeneres pour tous les noyaux installes (dont le noyau HWE)
if [ "$DRY" = 1 ]; then note "[simulation] liste noire de nouveau"
else
  bash /opt/ia-station/ia-materiel.sh bloquer-nouveau || note "ATTENTION : nouveau non bloque (sudo ia-materiel bloquer-nouveau)"
  lsmod | grep -q '^nouveau' && REDEMARRAGE=1
fi

# ------------------------------------------------------------------ Docker + NVIDIA Container Toolkit
etape "Docker et NVIDIA Container Toolkit"
run apt-get install -y -q docker.io docker-buildx
run systemctl enable --now docker
run usermod -aG docker "$UTIL"
if [ "$DRY" = 1 ]; then note "[simulation] ajout du depot nvidia-container-toolkit"
elif [ ! -f /etc/apt/sources.list.d/nvidia-container-toolkit.list ]; then
  curl -fsSL https://nvidia.github.io/libnvidia-container/gpgkey \
    | gpg --dearmor --yes -o /usr/share/keyrings/nvidia-container-toolkit.gpg
  curl -fsSL https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list \
    | sed 's#deb https://#deb [signed-by=/usr/share/keyrings/nvidia-container-toolkit.gpg] https://#' \
    > /etc/apt/sources.list.d/nvidia-container-toolkit.list
  apt-get update -q
fi
run apt-get install -y -q nvidia-container-toolkit
run nvidia-ctk runtime configure --runtime=docker
run systemctl restart docker

# ------------------------------------------------------------------ vLLM
etape "vLLM : derniere version stable publiee sur GitHub"
TAG=$(curl -fsSL -m 30 -H 'Accept: application/vnd.github+json' \
  https://api.github.com/repos/vllm-project/vllm/releases/latest 2>/dev/null | jq -r '.tag_name // empty' || true)
if [ -f /etc/ia/vllm.conf ]; then
  note "Configuration existante conservee : $(grep '^VLLM_IMAGE=' /etc/ia/vllm.conf)"
else
  [ -n "$TAG" ] || { TAG=latest; note "GitHub injoignable : image « latest » (la mise a jour automatique la remplacera)"; }
  note "Version : $TAG"
  ecrire /etc/ia/vllm.conf <<EOF
# Configuration du serveur vLLM (appliquee par : sudo systemctl restart vllm)
VLLM_IMAGE="vllm/vllm-openai:$TAG"
VLLM_IMAGE_PRECEDENTE=""
VLLM_MODELE=""
VLLM_MAX_LEN="32768"
VLLM_ARGS_SUP=""
VLLM_KV_DTYPE="auto"
# Reglages de performance (console web, onglet Modele & inference)
VLLM_MAX_SEQS=""
VLLM_MAX_BATCH_TOKENS="8192"
# Decodage speculatif : non | ngram | eagle3 | mtp
VLLM_SPECULATIF="non"
VLLM_SPEC_BROUILLON=""
VLLM_SPEC_TOKENS="3"
# Ordonnancement asynchrone : auto (actif dans vLLM >= 0.14) | non
VLLM_ASYNC="auto"
# Repartition : tp (modele coupe sur les cartes) | dp (une copie par carte)
VLLM_REPARTITION="tp"
# Moteur d'inference : vllm ou sglang (meme API ; « ia-comparer » mesure les deux)
VLLM_MOTEUR="vllm"
SGLANG_IMAGE="lmsysorg/sglang:v0.5.23-cu130"
SGLANG_IMAGE_PRECEDENTE=""
SGLANG_ARGS_SUP=""
# Cache KV etendu a la memoire vive : non | auto (la moitie de la RAM, 24 Go toujours laisses au systeme) | Go
VLLM_KV_RAM="auto"
# Nombre de cartes sur lesquelles le modele est reparti
VLLM_TP="$TP"
# Part de la memoire graphique reservee a vLLM (poids + cache KV)
VLLM_GPU_MEM="0.92"
# Mise a jour automatique depuis github.com/vllm-project/vllm : oui | non
VLLM_MAJ_AUTO="oui"
# Jours de recul apres la sortie d'une version avant de l'installer
VLLM_MAJ_DELAI_JOURS="2"
# Controle de la nouvelle version (debit, reponses justes) ; retour si elle fait moins bien
VLLM_MAJ_CONTROLE="oui"
VLLM_MAJ_TOLERANCE="10"
EOF
  ecrire /etc/ia/vllm.env 600 <<'EOF'
# Jeton Hugging Face, necessaire seulement pour les modeles a acces restreint (Llama...)
# HF_TOKEN=hf_...
EOF
fi
run mkdir -p /opt/ia/huggingface/hub /opt/ia/voix /opt/ia/cache/vllm /opt/ia/cache/sglang /opt/ia/cache/flashinfer /opt/ia/cache/triton /opt/ia/lora/donnees /opt/ia/lora/adaptateurs /var/lib/ia /var/log/ia
# Mise a niveau d'une installation anterieure : reglages du second moteur
if [ "$DRY" = 0 ] && [ -f /etc/ia/vllm.conf ] && ! grep -q '^VLLM_MOTEUR=' /etc/ia/vllm.conf; then
  printf '%s\n' 'VLLM_MOTEUR="vllm"' 'SGLANG_IMAGE="lmsysorg/sglang:v0.5.23-cu130"' 'SGLANG_IMAGE_PRECEDENTE=""' 'SGLANG_ARGS_SUP=""' >> /etc/ia/vllm.conf
fi

ecrire /etc/systemd/system/vllm.service <<'EOF'
[Unit]
Description=IA-Station : serveur d'inference vLLM
After=docker.service network-online.target ia-performance.service
Wants=network-online.target
Requires=docker.service

[Service]
ExecStartPre=-/usr/bin/docker rm -f vllm
ExecStart=/usr/local/bin/ia-vllm-lancer
ExecStop=/usr/bin/docker stop -t 30 vllm
Restart=on-failure
RestartSec=30
TimeoutStartSec=infinity

[Install]
WantedBy=multi-user.target
EOF
# Second modele (option « deux modeles ») : active par ia-deux-modeles ; suit les redemarrages de vllm
ecrire /etc/systemd/system/vllm2.service <<'EOF'
[Unit]
Description=IA-Station : second modele (option deux modeles, seconde carte)
After=docker.service vllm.service
Requires=docker.service
PartOf=vllm.service

[Service]
Environment=IA_VLLM_INSTANCE=/etc/ia/vllm2.conf
ExecStartPre=-/usr/bin/docker rm -f vllm2
ExecStart=/usr/local/bin/ia-vllm-lancer
ExecStop=/usr/bin/docker stop -t 30 vllm2
Restart=on-failure
RestartSec=30
TimeoutStartSec=infinity

[Install]
WantedBy=multi-user.target
EOF
# Isolement du bac a sable du code, avant que Docker ne relance ses conteneurs au demarrage
ecrire /etc/systemd/system/ia-bac-a-sable.service <<'EOF'
[Unit]
Description=IA-Station : isolement reseau du bac a sable du code (nftables)
Before=docker.service
After=local-fs.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/bin/ia-services pare-feu

[Install]
WantedBy=multi-user.target
EOF
# Sauvegarde automatique hors de la machine (heure : ia-sauvegarde-auto appliquer, depuis la console)
ecrire /etc/systemd/system/ia-sauvegarde-auto.service <<'EOF'
[Unit]
Description=IA-Station : sauvegarde automatique hors de la machine
After=network-online.target docker.service
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/bin/ia-sauvegarde-auto lancer
Nice=10
IOSchedulingClass=idle
EOF
# Routeur local : un point d'entree pour les modeles et services, comptage des tokens par cle
ecrire /etc/systemd/system/ia-routeur.service <<'EOF'
[Unit]
Description=IA-Station : routeur local (modeles, documents, voix, consommation par cle)
After=network.target

[Service]
ExecStart=/usr/local/bin/ia-routeur
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF
ecrire /etc/systemd/system/ia-maj-vllm.service <<'EOF'
[Unit]
Description=IA-Station : mise a jour de vLLM depuis GitHub
After=network-online.target docker.service
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/bin/ia-maj-vllm
TimeoutStartSec=2h
EOF
ecrire /etc/systemd/system/ia-maj-vllm.timer <<'EOF'
[Unit]
Description=IA-Station : verification quotidienne des nouvelles versions de vLLM

[Timer]
OnCalendar=*-*-* 04:00
RandomizedDelaySec=30min
Persistent=true

[Install]
WantedBy=timers.target
EOF
ecrire /etc/systemd/system/ia-instantane-surveiller.service <<'EOF'
[Unit]
Description=IA-Station : termine un retour arriere, supprime un point de retour presque plein ou trop ancien

[Service]
Type=oneshot
ExecStart=/usr/local/bin/ia-instantane surveiller
EOF
ecrire /etc/systemd/system/ia-instantane-surveiller.timer <<'EOF'
[Unit]
Description=IA-Station : surveillance horaire du point de retour systeme

[Timer]
OnBootSec=2min
OnUnitActiveSec=1h

[Install]
WantedBy=timers.target
EOF
ecrire /etc/systemd/system/ia-recette-initiale.service <<'EOF'
[Unit]
Description=IA-Station : recette apres l'installation (une seule fois)
After=vllm.service ia-console.service nginx.service
Wants=vllm.service

[Service]
Type=oneshot
ExecStart=/usr/local/bin/ia-recette --attendre --banniere
ExecStartPost=/bin/systemctl disable ia-recette-initiale.service
StandardOutput=append:/var/log/ia-station.log
StandardError=append:/var/log/ia-station.log
TimeoutStartSec=infinity
SuccessExitStatus=1

[Install]
WantedBy=multi-user.target
EOF
ecrire /etc/systemd/system/ia-alertes.service <<'EOF'
[Unit]
Description=IA-Station : verification et envoi des alertes
After=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/bin/ia-alertes verifier
TimeoutStartSec=5min
EOF
ecrire /etc/systemd/system/ia-alertes.timer <<'EOF'
[Unit]
Description=IA-Station : surveillance de la machine toutes les 2 minutes (alertes)

[Timer]
OnBootSec=3min
OnUnitActiveSec=2min
AccuracySec=15s

[Install]
WantedBy=timers.target
EOF
ecrire /etc/systemd/system/ia-metriques.service <<'EOF'
[Unit]
Description=IA-Station : mesures des cartes graphiques et de la machine pour les statistiques (Prometheus)
After=network.target

[Service]
ExecStart=/usr/local/bin/ia-metriques
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
ecrire /etc/systemd/system/ia-api-verifier.service <<'EOF'
[Unit]
Description=IA-Station : desactive les cles de l'API expirees

[Service]
Type=oneshot
ExecStart=/usr/local/bin/ia-api verifier
EOF
ecrire /etc/systemd/system/ia-api-verifier.timer <<'EOF'
[Unit]
Description=IA-Station : verification horaire de l'expiration des cles de l'API

[Timer]
OnBootSec=5min
OnUnitActiveSec=1h

[Install]
WantedBy=timers.target
EOF
ecrire /etc/systemd/system/ia-parefeu.service <<'EOF'
[Unit]
Description=IA-Station : pare-feu (nftables)
DefaultDependencies=no
After=local-fs.target
Before=network-pre.target shutdown.target
Wants=network-pre.target
Conflicts=shutdown.target

[Service]
Type=oneshot
RemainAfterExit=yes
# --force : au demarrage, aucune session n'est ouverte, il n'y a personne a proteger de l'enfermement
ExecStart=/usr/local/bin/ia-parefeu appliquer --force
ExecReload=/usr/local/bin/ia-parefeu appliquer --force

[Install]
WantedBy=multi-user.target
EOF
run systemctl daemon-reload
run systemctl enable --now ia-maj-vllm.timer
run systemctl enable --now ia-instantane-surveiller.timer
run systemctl enable --now ia-alertes.timer
run systemctl enable --now ia-api-verifier.timer
run systemctl enable ia-routeur.service
run systemctl restart ia-routeur.service
run systemctl enable ia-bac-a-sable.service
if [ ! -f /etc/ia/sauvegarde-auto.conf ]; then
  ecrire /etc/ia/sauvegarde-auto.conf 600 <<'EOF'
# Sauvegarde automatique hors de la machine (console, onglet Mises a jour) : oui | non
IA_SAUV_AUTO="non"
# Destination : dossier | sftp | smb | s3
IA_SAUV_TYPE="dossier"
IA_SAUV_CHEMIN=""
IA_SAUV_HEURE="03:15"
# Rotation : sauvegardes gardees par jour, par semaine et par mois
IA_SAUV_JOURS="7"
IA_SAUV_SEMAINES="4"
IA_SAUV_MOIS="6"
IA_SAUV_CONVERSATIONS="oui"
EOF
fi
run /usr/local/bin/ia-sauvegarde-auto appliquer

if [ "$DRY" = 0 ] && ! grep -q '^VLLM_MODELE="..*"' /etc/ia/vllm.conf; then
  /usr/local/bin/ia-modele "$PROFIL" >/dev/null
fi
note "Modele : profil $PROFIL ($( [ "$DRY" = 1 ] && echo simulation || grep '^VLLM_MODELE=' /etc/ia/vllm.conf))"

etape "Telechargement de l'image vLLM et du modele (plusieurs dizaines de Go)"
if [ "$DRY" = 1 ]; then
  note "[simulation] docker pull + telechargement du modele dans /opt/ia/huggingface"
else
  # shellcheck source=/dev/null
  . /etc/ia/vllm.conf
  docker pull -q "$VLLM_IMAGE" >/dev/null
  # Le modele est telecharge maintenant, pour que le premier demarrage de vLLM soit rapide
  ENV_HF=(); [ -f /etc/ia/vllm.env ] && ENV_HF=(--env-file /etc/ia/vllm.env)
  docker run --rm "${ENV_HF[@]}" -v /opt/ia/huggingface:/root/.cache/huggingface \
    --entrypoint python3 "$VLLM_IMAGE" \
    -c "from huggingface_hub import snapshot_download; snapshot_download('$VLLM_MODELE')"
fi

# ------------------------------------------------------------------ commande « ia »
etape "Commande ia (local vLLM + cloud Claude)"
run python3 -m venv /opt/ia/venv
run /opt/ia/venv/bin/pip install -q --upgrade anthropic
run install -m 755 /opt/ia-station/ia.py /opt/ia/ia.py
ecrire /usr/local/bin/ia 755 <<'EOF'
#!/bin/sh
exec /opt/ia/venv/bin/python /opt/ia/ia.py "$@"
EOF
ecrire /etc/ia/ia.conf <<'EOF'
# Configuration d'IA-Station (surchargeable dans ~/.config/ia/ia.conf)
IA_VLLM=http://127.0.0.1:8000
IA_MODELE_LOCAL=local
# Mode reflexion des modeles Qwen3 et Qwen4 : non = reponses directes et rapides
IA_REFLEXION_LOCALE=non
# Niveau de reflexion quand elle est active (Qwen4) : low | high | xhigh
IA_NIVEAU_REFLEXION=high
IA_MODELE_CLOUD=claude-opus-5-5
IA_EFFORT_CLOUD=medium
# Passage automatique au cloud quand la reponse locale est mauvaise :
#   aucun = detecteurs seuls (vide, tronquee, en boucle, esquive, autre langue)
#   local = + le modele local note sa reponse (prive, gratuit)
#   cloud = + Claude note la reponse (plus fiable ; envoie question et reponse au cloud)
IA_JUGE=local
IA_SEUIL_JUGE=3
EOF
CONF_UTIL="$(getent passwd "$UTIL" | cut -d: -f6)/.config/ia/ia.conf"
if [ ! -f "$CONF_UTIL" ]; then
  ecrire "$CONF_UTIL" 600 <<'EOF'
# Configuration personnelle d'IA-Station
# Pour activer le cloud, decommentez et collez votre cle (console.anthropic.com) :
# ANTHROPIC_API_KEY=sk-ant-...
EOF
  run chown -R "$UTIL:" "$(dirname "$CONF_UTIL")"
fi

# ------------------------------------------------------------------ interface web
if [ "$WEBUI" = 1 ]; then
  etape "Interface web Open WebUI (http://localhost:3000), branchee sur vLLM"
  run /usr/local/bin/ia-maj-systeme --webui
fi

etape "Services annexes : documents (embeddings, reranker) et voix, branches sur Open WebUI"
if [ "$DRY" = 1 ]; then
  note "[simulation] ia-services appliquer"
else
  # Un echec (reseau, Hugging Face) ne bloque pas l'installation : la console permet de reessayer
  /usr/local/bin/ia-services appliquer || note "Services annexes incomplets : console, onglet Optimisation, ou sudo ia-services appliquer"
fi

etape "Outils MCP pour les modeles : dossier partage /srv/ia/documents (lecture seule), branche sur Open WebUI"
if [ "$DRY" = 1 ]; then
  note "[simulation] ia-mcp appliquer"
else
  /usr/local/bin/ia-mcp appliquer || note "Outils MCP incomplets : console, onglet Modele, ou sudo ia-mcp appliquer"
  /usr/local/bin/ia-memoire appliquer || note "Memoire des utilisateurs : a verifier (sudo ia-memoire etat)"
fi

# ------------------------------------------------------------------ materiel
etape "Materiel : firmwares, microcode AMD, capteurs de la carte mere"
if [ "$DRY" = 1 ]; then note "[simulation] ia-materiel installer"
else
  /usr/local/bin/ia-materiel installer || note "Materiel : a verifier (sudo ia-materiel etat)"
  # Toutes les mises a jour du materiel disponibles au moment de l'installation
  /usr/local/bin/ia-materiel maj tout --installation || note "Mises a jour du materiel : a relancer (sudo ia-materiel maj)"
fi

# ------------------------------------------------------------------ optimisations
etape "Optimisations systeme (la machine ne sert qu'a l'inference)"
run /usr/local/bin/ia-optimiser

# ------------------------------------------------------------------ console web
# Installee des le debut (« Outils et console ») ; mise a jour seulement si elle a change
run systemctl enable ia-console
systemctl is-active -q ia-console || run systemctl restart ia-console

# ------------------------------------------------------------------ API distante
etape "API distante (HTTPS, cles creees dans la console)"
# La page d'accueil par defaut de nginx (port 80) ne sert a rien ici
run rm -f /etc/nginx/sites-enabled/default
run systemctl enable nginx
run /usr/local/bin/ia-api appliquer

# ------------------------------------------------------------------ statistiques
if [ "$STATS" = 1 ] || grep -q '^IA_STATS="oui"' /etc/ia/station.conf 2>/dev/null; then
  etape "Statistiques : Grafana (https://<machine>:3001) et Prometheus"
  if [ "$DRY" = 1 ]; then note "[simulation] ia-stats appliquer"
  else run /usr/local/bin/ia-stats appliquer || note "Statistiques indisponibles pour l'instant (sudo ia-stats appliquer)"; fi
fi

# ------------------------------------------------------------------ ssh et onduleur
etape "SSH protege (root interdit, essais limites) et onduleur"
if [ "$DRY" = 1 ]; then note "[simulation] ia-ssh appliquer ; ia-onduleur detecter"
else
  run /usr/local/bin/ia-ssh appliquer || note "Protection SSH non appliquee (sudo ia-ssh appliquer)"
  # NUT n'est active que si un onduleur est branche (sinon ses services restent arretes)
  systemctl disable --now nut-monitor.service nut-server.service >/dev/null 2>&1 || true
  /usr/local/bin/ia-onduleur detecter || true
fi

# ------------------------------------------------------------------ pare-feu
etape "Pare-feu : acces reserve aux reseaux prives"
if [ "$DRY" = 1 ]; then
  note "[simulation] ia-parefeu appliquer"
elif /usr/local/bin/ia-parefeu appliquer; then
  run systemctl enable ia-parefeu.service
else
  # Installation lancee par SSH depuis une adresse publique : on ne coupe pas l'acces
  sed -i 's/^IA_PAREFEU=.*/IA_PAREFEU="non"/' /etc/ia/station.conf
  run systemctl disable ia-parefeu.service 2>/dev/null || true
  # Des etapes precedentes (API, MCP, statistiques) ont pu charger les regles : on les retire
  /usr/local/bin/ia-parefeu desactiver >/dev/null || true
  note "Pare-feu NON active (il bloquerait votre adresse). Reglez les reseaux autorises dans la console."
fi

# ------------------------------------------------------------------ demarrage ou redemarrage
ecrire /etc/systemd/system/ia-station-reprise.service <<'EOF'
[Unit]
Description=IA-Station : fin de l'installation apres installation du pilote
After=network-online.target docker.service
Wants=network-online.target
ConditionPathExists=/var/lib/ia/reprise

[Service]
Type=oneshot
ExecStart=/opt/ia-station/install.sh --reprise
StandardOutput=append:/var/log/ia-station.log
StandardError=append:/var/log/ia-station.log
TimeoutStartSec=infinity

[Install]
WantedBy=multi-user.target
EOF
run systemctl daemon-reload

if [ "$REDEMARRAGE" = 1 ]; then
  run touch /var/lib/ia/reprise
  run systemctl enable ia-station-reprise.service
  banniere "installation en cours, redemarrage pour activer le pilote NVIDIA (suivi : sudo tail -f /var/log/ia-station.log)"
  etape "Redemarrage necessaire pour activer le pilote NVIDIA"
  avancement redemarrage
  note "L'installation se terminera toute seule au prochain demarrage (journal : /var/log/ia-station.log)."
  if [ "$AUTO_REBOOT" = 1 ]; then run shutdown -r +1 "IA-Station : redemarrage pour activer le pilote NVIDIA"
  else note "Redemarrez maintenant : sudo reboot"; fi
  exit 0
fi

run rm -f /var/lib/ia/reprise
run systemctl disable ia-station-reprise.service
run systemctl enable vllm
run systemctl restart vllm
# Recette complete des que vLLM a charge le modele ; resultat sur l'ecran de connexion
run systemctl enable ia-recette-initiale.service
run systemctl start --no-block ia-recette-initiale.service

IP=$(hostname -I 2>/dev/null | awk '{print $1}')
if [ -f /root/ia-console-mot-de-passe.txt ]; then
  banniere "prete. Mot de passe initial de la console : sudo cat /root/ia-console-mot-de-passe.txt"
else
  banniere "prete."
fi
etape "Termine"
ETAPE_NUM=$ETAPES_TOTAL; avancement termine
[ "$DRY" = 1 ] || /usr/local/bin/ia-webhooks emettre installation.terminee "Installation terminée" \
  "IA-Station est installée ; le modèle se charge (console : https://${IP:-<adresse>}:8443)." --gravite retour >/dev/null 2>&1 || true
note "Console d'administration : https://${IP:-<adresse-de-la-machine>}:8443"
note "                          ou https://$(hostname).local:8443 (nom sur le reseau local)"
note "vLLM charge le modele sur $TP carte(s) : comptez quelques minutes (journalctl -u vllm -f)."
note "Ensuite :  ia \"bonjour\"     ia statut     ia bench"
note "Tout se regle depuis la console : modele, performances, optimisations, mises a jour."
note "Mises a jour vLLM : automatiques chaque nuit."
note "Recette automatique des que le modele est charge (resultat sur l'ecran de connexion ; sudo ia-recette)."
[ "$WEBUI" = 1 ] && note "Interface web : http://localhost:3000"
note "API distante : https://${IP:-<adresse>}/v1 (creez une cle dans la console, onglet API distante)"
grep -q '^IA_STATS="oui"' /etc/ia/station.conf 2>/dev/null && \
  note "Statistiques : https://${IP:-<adresse>}:3001 (compte admin, mot de passe : sudo ia-stats etat, ou la console)"
note "Pare-feu : acces depuis les reseaux prives seulement. Alertes sur telephone : console, onglet Securite & alertes."
note "Cloud : ajoutez votre cle dans $CONF_UTIL"
exit 0
