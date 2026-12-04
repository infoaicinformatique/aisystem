#!/usr/bin/env bash
# Verifie que seuls les services utiles au fonctionnement des LLM sont actifs.
#
#   ia-audit     rapport ; code de sortie 0 si tout est conforme, 1 sinon
#
# Classe chaque service en cours, timer actif et socket en ecoute :
#   - socle systeme indispensable (journal, reseau, SSH, LVM...)
#   - IA-Station (vLLM, Docker, nginx, console, tuned, pilote NVIDIA...)
#   - « a verifier » : tout le reste, qui n'a rien a faire sur une machine d'inference
# Controle aussi les ports ouverts et les conteneurs Docker.
set -uo pipefail

# Motifs (syntaxe des « case » du shell)
SOCLE='cron.service|dbus.service|getty@*|serial-getty@*|ssh.service|ssh.socket|systemd-*|polkit.service|user@*|irqbalance.service|unattended-upgrades.service|dm-event.socket|dm-event.service|lvm2-*|uuidd.socket|dbus.socket|apt-daily.timer|apt-daily-upgrade.timer|dpkg-db-backup.timer|logrotate.timer|fstrim.timer|bolt.service'   # bolt : ports USB4/Thunderbolt des cartes meres recentes
IA='docker.service|docker.socket|containerd.service|vllm.service|vllm2.service|wg-quick@wg-ia.service|nginx.service|ia-*|tuned.service|nvidia-persistenced.service|nut-*|nut.target|avahi-daemon.service|avahi-daemon.socket|tailscaled.service|certbot.timer|smartmontools.service|smartd.service'   # avahi : nom <machine>.local ; tailscale, certbot : certificat reconnu ; smartd : sante des disques

conforme() { # conforme <unite> -> "socle", "ia" ou "" (a verifier)
  local u=$1
  eval "case \"\$u\" in $SOCLE) echo socle ;; $IA) echo ia ;; *) echo '' ;; esac"
}

A_VERIFIER=()
echo "== Services, timers et sockets actifs"
while read -r u; do
  [ -n "$u" ] || continue
  case "$(conforme "$u")" in
    socle) printf '   %-45s socle systeme\n' "$u" ;;
    ia)    printf '   %-45s IA-Station\n' "$u" ;;
    *)     printf '   %-45s A VERIFIER\n' "$u"; A_VERIFIER+=("$u") ;;
  esac
done < <( { systemctl list-units --type=service --state=running --no-legend --plain
            systemctl list-units --type=timer --state=active --no-legend --plain
            systemctl list-units --type=socket --state=listening --no-legend --plain; } | awk '{print $1}' | sort -u )

echo
echo "== Ports ouverts sur le reseau"
# Attendus : 22 (SSH), 443 et 8080 (API), 8443 (console), 3000 (Open WebUI), 3001 (Grafana), 68 (DHCP),
# 51820 (VPN), 8188 (interface ComfyUI, si ouverte)
PORTS_OK=' 22 443 8080 8443 3000 3001 68 51820 8188 '
# Clients systeme dont le port local change a chaque requete (horloge NTP, DNS, DHCP)
PROCESSUS_SOCLE=' systemd-timesyn systemd-resolve systemd-network '
# avahi-daemon : nom <machine>.local (mDNS, port 5353 et un port de reponse qui change a chaque demarrage)
PROCESSUS_IA=' avahi-daemon tailscaled '
while read -r proto adresse processus; do
  port=${adresse##*:}; hote=${adresse%:*}
  case "$hote" in 127.*|"[::1]"|*%lo) continue ;; esac   # boucle locale : invisible du reseau
  nom=$(sed -n 's/^users:(("\([^"]*\)".*/\1/p' <<< "$processus")
  if [[ "$PORTS_OK" == *" $port "* ]]; then printf '   %-4s %-24s attendu (%s)\n' "$proto" "$adresse" "${nom:-?}"
  elif [ -n "$nom" ] && [[ "$PROCESSUS_IA" == *" $nom "* ]]; then
    printf '   %-4s %-24s attendu (%s, service IA-Station)\n' "$proto" "$adresse" "$nom"
  elif [ -n "$nom" ] && [[ "$PROCESSUS_SOCLE" == *" $nom "* ]]; then
    printf '   %-4s %-24s client systeme (%s)\n' "$proto" "$adresse" "$nom"
  else printf '   %-4s %-24s A VERIFIER (%s)\n' "$proto" "$adresse" "${nom:-?}"; A_VERIFIER+=("port $proto $adresse (${nom:-?})"); fi
done < <(ss -tulnpH 2>/dev/null | awk '{print $1, $5, $7}' | sort -u)

if command -v docker >/dev/null; then
  echo
  echo "== Conteneurs Docker"
  while read -r nom; do
    case "$nom" in
      vllm) printf '   %-45s moteur d inference\n' "$nom" ;;
      vllm2) printf '   %-45s second modele (option deux modeles)\n' "$nom" ;;
      ia-embeddings|ia-reranker) printf '   %-45s documents : embeddings et reranker\n' "$nom" ;;
      ia-voix) printf '   %-45s voix : dictee et lecture (optionnelle)\n' "$nom" ;;
      ia-docling) printf '   %-45s lecture des documents (Docling)\n' "$nom" ;;
      ia-recherche) printf '   %-45s recherche web (SearXNG)\n' "$nom" ;;
      ia-code) printf '   %-45s bac a sable du code (isole du reseau)\n' "$nom" ;;
      ia-images) printf '   %-45s images : ComfyUI (optionnel)\n' "$nom" ;;
      ia-mcp) printf '   %-45s outils MCP (fichiers, agendas, bases)\n' "$nom" ;;
      ia-lora) printf '   %-45s entrainement d un adaptateur LoRA (temporaire)\n' "$nom" ;;
      open-webui) printf '   %-45s interface de discussion (optionnelle)\n' "$nom" ;;
      ia-grafana|ia-prometheus|ia-noeud) printf '   %-45s statistiques (optionnelles)\n' "$nom" ;;
      *) printf '   %-45s A VERIFIER\n' "$nom"; A_VERIFIER+=("conteneur $nom") ;;
    esac
  done < <(docker ps --format '{{.Names}}' 2>/dev/null)
fi

echo
echo "== Ressources"
free -m | awk 'NR==2 {printf "   memoire utilisee hors cache : %s Mo sur %s Mo\n", $3, $2}'
echo "   processus : $(ps -e --no-headers | wc -l)"
command -v tuned-adm >/dev/null && echo "   profil tuned : $(tuned-adm active 2>/dev/null | sed 's/.*: //')"

echo
if [ ${#A_VERIFIER[@]} -eq 0 ]; then
  echo "CONFORME : seuls le socle systeme et IA-Station sont actifs."
  exit 0
fi
echo "${#A_VERIFIER[@]} element(s) a verifier :"
printf '   - %s\n' "${A_VERIFIER[@]}"
echo "Pour arreter les services inutiles connus : sudo ia-optimiser (ou console, onglet Optimisation)."
exit 1
