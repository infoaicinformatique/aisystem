#!/usr/bin/env bash
# Mises a jour d'IA-Station (appele par la console web ou a la main).
#
#   ia-maj-systeme --verifier   liste ce qui peut etre mis a jour (ecrit /var/lib/ia/maj-disponibles.json)
#   ia-maj-systeme --systeme    paquets Ubuntu (noyau, Docker, NVIDIA Container Toolkit, utilitaires...)
#   ia-maj-systeme --pilote     passe a la branche la plus recente du pilote NVIDIA « open »
#   ia-maj-systeme --vllm       derniere version stable de vLLM (testee, retour arriere si echec)
#   ia-maj-systeme --webui      derniere version d'Open WebUI
#   ia-maj-systeme --sdk        SDK Python d'Anthropic (commande « ia »)
#   ia-maj-systeme --stats      statistiques : Grafana, Prometheus (historique conserve)
#   ia-maj-systeme --sglang     derniere version stable de SGLang (testee s'il est en service)
#   ia-maj-systeme --services   services annexes : documents (embeddings, reranker), voix, images
#   ia-maj-systeme --materiel   firmwares Linux, microcode AMD, micrologiciels des peripheriques (fwupd)
#   ia-maj-systeme --outils [VERSION]  outils et console d'IA-Station (derniere version publiee),
#                               sans reinstaller : ni le modele, ni vLLM, ni le pilote ne sont touches ;
#                               sans VERSION, jamais vers plus ancien que les outils installes (par
#                               exemple un commit plus recent que la derniere version publiee)
#   ia-maj-systeme --outils-retour     revient aux outils d'avant la derniere mise a jour
#   ia-maj-systeme --tout       tout ce qui precede, dans le bon ordre (sauf les outils)
#
# Le pilote et le noyau ne sont actifs qu'apres un redemarrage : dans ce cas, la mise a jour
# de vLLM est repoussee (vLLM ne peut pas redemarrer tant que l'ancien pilote est charge).
set -euo pipefail
# shellcheck source=ia-commun.sh
. "${IA_LIB:-/usr/local/lib/ia}/ia-commun.sh"
DOSSIER=${IA_ETAT_DIR:-/var/lib/ia}
BIN=${IA_BIN:-/usr/local/bin}
export DEBIAN_FRONTEND=noninteractive
mkdir -p "$DOSSIER"
[ "$(id -u)" = 0 ] || { echo "Lancez avec sudo." >&2; exit 1; }

etape() { printf '\n== %s\n' "$*"; }
paquets_nvidia() { dpkg-query -W -f='${db:Status-Abbrev} ${Package} ${Version}\n' 'nvidia-*' 'libnvidia-*' 2>/dev/null | grep '^ii' | sort; }
pilote_installe() { dpkg-query -W -f='${db:Status-Abbrev} ${Package}\n' 'nvidia-driver-*' 2>/dev/null \
  | awk '$1=="ii" && $2 ~ /^nvidia-driver-[0-9]+-open$/ {print $2}' | sort -V | tail -1; }
# Branche proposee : la plus recente qui a des modules signes pour le noyau (Secure Boot, comme a
# l'installation) ; une branche sans modules signes (DKMS) seulement si Secure Boot est inactif et
# qu'aucune branche signee n'existe
saveur_noyau() { if dpkg -s linux-generic-hwe-24.04 >/dev/null 2>&1; then echo generic-hwe-24.04; else echo generic; fi; }
pilote_dispo() {
  local b saveur plus=""; saveur=$(saveur_noyau)
  for b in $(apt-cache pkgnames nvidia-driver- 2>/dev/null | sed -nE 's/^nvidia-driver-([0-9]+)-open$/\1/p' | sort -rn); do
    if apt-cache show "linux-modules-nvidia-$b-open-$saveur" >/dev/null 2>&1; then echo "nvidia-driver-$b-open"; return; fi
    [ -z "$plus" ] && plus=$b
  done
  [ -n "$plus" ] && ! mokutil --sb-state 2>/dev/null | grep -qi enabled && echo "nvidia-driver-$plus-open"
  return 0
}
branche() { grep -Eo '[0-9]+' <<< "${1:-0}" | head -1; }
redemarrage_requis() { [ -f /var/run/reboot-required ]; }
marquer_redemarrage() { touch /var/run/reboot-required; echo "IA-Station : $1" >> /var/run/reboot-required.pkgs; }
gpu_utilisable() { nvidia-smi >/dev/null 2>&1; }   # echoue si pilote et module noyau ne correspondent plus

# Point de retour avant toute mise a jour du systeme, du noyau ou du pilote
point_de_retour() {
  [ "${POINT_FAIT:-0}" = 1 ] && return 0
  etape "Point de retour avant la mise a jour"
  if "$BIN/ia-instantane" creer "avant la mise à jour du $(date '+%F %H:%M')"; then
    echo "En cas de probleme : console, onglet Mises a jour, « Revenir a l'etat d'avant »."
  else
    echo "ATTENTION : pas de point de retour possible, la mise a jour continue sans filet."
  fi
  POINT_FAIT=1
  export IA_SANS_POINT=1   # le crochet apt d'ia-instantane n'a pas a en refaire un
}

# Le noyau du prochain demarrage doit avoir son module NVIDIA (Ubuntu publie parfois l'un avant l'autre)
controler_noyau() {
  "$BIN/ia-materiel" noyau-gpu >/dev/null 2>&1 && return 0
  etape "Module NVIDIA du nouveau noyau"
  "$BIN/ia-materiel" reparer-noyau || echo "Le redemarrage depuis la console reste bloque jusque-la."
}

maj_systeme() {
  etape "Paquets Ubuntu"
  apt-get update -q
  local avant nombre; avant=$(paquets_nvidia)
  nombre=$(apt-get -s -o Dpkg::Options::=--force-confold full-upgrade 2>/dev/null | grep -c '^Inst ' || true)
  if [ "${nombre:-0}" = 0 ]; then
    echo "Aucun paquet a mettre a jour."
    controler_noyau
    return 0
  fi
  echo "$nombre paquet(s) a mettre a jour."
  point_de_retour
  apt-get -y -q -o Dpkg::Options::=--force-confold full-upgrade
  apt-get -y -q autoremove --purge
  if [ "$avant" != "$(paquets_nvidia)" ]; then
    marquer_redemarrage "pilote NVIDIA mis a jour"
    echo "Le pilote NVIDIA a ete mis a jour : redemarrage necessaire."
  fi
  controler_noyau
  redemarrage_requis && echo "Redemarrage necessaire (noyau ou pilote)." || true
}

maj_pilote() {
  etape "Pilote NVIDIA"
  apt-get update -qq
  local actuel dispo; actuel=$(pilote_installe); dispo=$(pilote_dispo)
  echo "Installe : ${actuel:-aucun}   Plus recent disponible : ${dispo:-aucun}"
  if [ -n "$dispo" ] && [ "$(branche "$dispo")" -gt "$(branche "$actuel")" ]; then
    point_de_retour
    # Modules signes pour le noyau en place (Secure Boot), sinon DKMS
    local saveur modules
    saveur=$(saveur_noyau)
    modules="linux-modules-nvidia-$(branche "$dispo")-open-$saveur"
    if apt-cache show "$modules" >/dev/null 2>&1; then apt-get install -y -q "$modules" "$dispo"
    else apt-get install -y -q "$dispo"; fi
    marquer_redemarrage "pilote NVIDIA $dispo"
    echo "$dispo installe : redemarrage necessaire pour l'activer."
    controler_noyau
  else
    echo "Deja sur la branche la plus recente (les correctifs arrivent avec « --systeme »)."
  fi
}

maj_vllm() {
  etape "vLLM"
  if ! gpu_utilisable; then
    echo "Le nouveau pilote n'est pas encore actif : mise a jour de vLLM repoussee apres le redemarrage."
    return 0
  fi
  "$BIN/ia-maj-vllm" --forcer
}

maj_webui() {
  etape "Open WebUI"
  # shellcheck source=/dev/null
  [ -f /etc/ia/station.conf ] && . /etc/ia/station.conf
  if [ "${IA_WEBUI:-oui}" != oui ]; then echo "Interface web desactivee."; return 0; fi
  docker pull -q ghcr.io/open-webui/open-webui:main
  docker rm -f open-webui >/dev/null 2>&1 || true
  docker run -d --name open-webui --network host --restart always \
    -e PORT=3000 -e ENABLE_OLLAMA_API=false \
    -e OPENAI_API_BASE_URL=http://127.0.0.1:8100/v1 -e OPENAI_API_KEY=local \
    -v open-webui:/app/backend/data ghcr.io/open-webui/open-webui:main >/dev/null
  # Premier demarrage : compte administrateur cree tout de suite (sinon le premier inscrit le devient)
  "$BIN/ia-services" admin-webui || true
  echo "Open WebUI a jour (conversations conservees)."
}

maj_materiel() {
  etape "Firmwares et micrologiciels du materiel"
  POINT_FAIT=${POINT_FAIT:-0} "$BIN/ia-materiel" maj firmwares microcode peripheriques || echo "Firmwares : voir les messages ci-dessus."
}

maj_services() {
  etape "Services annexes (documents, voix)"
  "$BIN/ia-services" maj || echo "Services annexes : voir les messages ci-dessus."
  # Images : ComfyUI a la version fixee par les outils d'IA-Station (reconstruit si elle a change)
  if grep -q '^IA_IMAGES="oui"' /etc/ia/station.conf 2>/dev/null && [ -x "$BIN/ia-images" ]; then
    etape "Images (ComfyUI)"
    "$BIN/ia-images" appliquer || echo "Images : voir les messages ci-dessus."
  fi
}

maj_sglang() {
  etape "SGLang (second moteur d'inference)"
  # shellcheck source=/dev/null
  . "$CONF"
  local version image actuelle=${SGLANG_IMAGE:-}
  version=$(curl -sf -m 20 https://pypi.org/pypi/sglang/json | jq -r '.info.version' 2>/dev/null || true)
  [[ "$version" =~ ^[0-9]+(\.[0-9]+)+$ ]] || { echo "Version de SGLang introuvable (PyPI injoignable ?) : rien n'est change."; return 0; }
  # Image construite pour CUDA 13 (cartes Blackwell RTX 50xx)
  image="lmsysorg/sglang:v$version-cu130"
  if [ "$image" = "$actuelle" ]; then echo "SGLang deja a jour ($version)."; return 0; fi
  if ! curl -sf -m 20 "https://hub.docker.com/v2/repositories/lmsysorg/sglang/tags/v$version-cu130" >/dev/null; then
    echo "Image $image pas encore publiee : nouvel essai a la prochaine mise a jour."; return 0
  fi
  # 15 Go : telechargee seulement si SGLang sert ou a deja servi (sinon au premier choix de ce moteur)
  if [ "${VLLM_MOTEUR:-vllm}" = sglang ] || docker image inspect "$actuelle" >/dev/null 2>&1; then
    docker pull -q "$image" >/dev/null
  fi
  fixer SGLANG_IMAGE_PRECEDENTE "$actuelle"; fixer SGLANG_IMAGE "$image"
  if [ "${VLLM_MOTEUR:-vllm}" = sglang ] && gpu_utilisable; then
    local avant="" apres="" raison=""
    if [ "${VLLM_MAJ_CONTROLE:-oui}" = oui ] && curl -sf -m 5 "$VLLM_URL/health" >/dev/null; then
      echo "Mesure de la version actuelle (débit et justesse des réponses)..."
      avant=$(controle_moteur || true); echo "  avant : $(resume_controle "$avant")"
    fi
    if redemarrer_et_verifier; then
      if [ -n "$avant" ]; then
        apres=$(controle_moteur || true); echo "  après : $(resume_controle "$apres")"
        raison=$(comparer_controles "$avant" "$apres" "${VLLM_MAJ_TOLERANCE:-10}") || true
      fi
    else
      raison="modèle non chargé ou test raté"
    fi
    if [ -z "$raison" ]; then echo "SGLang $version en service."
    else
      fixer SGLANG_IMAGE "$actuelle"; redemarrer_et_verifier || true
      echo "SGLang $version refusé ($raison) : retour a ${actuelle##*:}."
      webhook maj.echec "Mise à jour de SGLang refusée" "SGLang $version refusé ($raison) : retour à ${actuelle##*:}." alerte
      docker rmi "$image" >/dev/null 2>&1 || true
      return 1
    fi
  else
    echo "SGLang $version pret (sera utilise des que vous choisirez ce moteur)."
  fi
  [ -n "$actuelle" ] && [ "$actuelle" != "$image" ] && docker rmi "$actuelle" >/dev/null 2>&1 || true
}

maj_stats() {
  etape "Statistiques (Grafana, Prometheus)"
  "$BIN/ia-stats" maj
}

maj_sdk() {
  etape "SDK Anthropic (commande ia)"
  /opt/ia/venv/bin/pip install -q --upgrade anthropic
  /opt/ia/venv/bin/pip show anthropic | grep -i '^version'
}

DEPOT=${IA_DEPOT:-infoaicinformatique/aisystem}
OUTILS=${IA_OUTILS_DIR:-/opt/ia-station}
PRECEDENT=$DOSSIER/outils-precedent

derniere_version_outils() {
  curl -sf -m 30 "https://api.github.com/repos/$DEPOT/releases/latest" | jq -r '.tag_name // empty' 2>/dev/null || true
}

# position_outils <installee> <publiee> : ou en sont les outils installes par rapport a la version publiee,
# d'apres l'historique du depot : behind (plus anciens), identical (meme code), ahead (plus recents),
# diverged (autre branche) ou inconnu (GitHub injoignable, version introuvable)
position_outils() {
  local p=""
  [[ "$1" =~ ^[A-Za-z0-9._/-]{1,80}$ ]] && [[ "$2" =~ ^[A-Za-z0-9._/-]{1,80}$ ]] \
    && p=$(curl -sf -m 30 "https://api.github.com/repos/$DEPOT/compare/$2...$1" | jq -r '.status // empty' 2>/dev/null || true)
  case "$p" in behind|identical|ahead|diverged) echo "$p" ;; *) echo inconnu ;; esac
}

# Relance de la console APRES la fin de cette tache (elle tourne dans le groupe de la console :
# la relancer tout de suite couperait cette mise a jour en plein milieu)
relancer_console_plus_tard() {
  systemctl reset-failed ia-console-relance.service >/dev/null 2>&1 || true
  systemd-run --quiet --unit=ia-console-relance --on-active=5 /bin/systemctl restart ia-console \
    || systemctl restart --no-block ia-console
  echo "La console redemarre dans quelques secondes : rechargez la page et reconnectez-vous."
}

# installer_outils <dossier> : installe les outils d'un dossier source (install.sh --outils)
installer_outils() {
  local avant apres
  avant=$(sha256sum "$BIN/ia-console" 2>/dev/null | cut -d' ' -f1)
  IA_CONSOLE_RELANCE=non bash "$1/install.sh" --outils || return 1
  apres=$(sha256sum "$BIN/ia-console" 2>/dev/null | cut -d' ' -f1)
  [ "$avant" = "$apres" ] || relancer_console_plus_tard
}

# Etat affiche par la console, sans attendre la prochaine recherche des mises a jour
noter_outils() {
  local f="$DOSSIER/maj-disponibles.json"
  [ -f "$f" ] || return 0
  jq --arg v "$1" --argjson p "$2" '.outils = ((.outils // {}) + {installe: $v, precedent: $p})' "$f" > "$f.tmp" \
    && mv "$f.tmp" "$f" || rm -f "$f.tmp"
}

maj_outils() {
  etape "Outils d'IA-Station"
  local version=${1:-} actuelle tmp src f demandee
  actuelle=$(cat "$OUTILS/VERSION" 2>/dev/null || echo inconnue)
  if [ -n "$version" ]; then
    demandee=oui
  else
    demandee=non; version=$(derniere_version_outils)
  fi
  [ -n "$version" ] || { echo "Derniere version introuvable sur GitHub ($DEPOT)." >&2; return 1; }
  [[ "$version" =~ ^[A-Za-z0-9._/-]{1,80}$ ]] || { echo "Version invalide : $version" >&2; return 1; }
  if [ "$version" = "$actuelle" ] && [ "${IA_FORCER:-non}" != oui ]; then
    echo "Outils deja a jour ($actuelle)."; return 0
  fi
  # Sans version demandee : jamais vers plus ancien que les outils installes (un commit plus recent que
  # la derniere version publiee, installe avec --outils <commit>, serait sinon remplace sans prevenir)
  if [ "$demandee" = non ] && [ "$actuelle" != inconnue ] && [ "${IA_FORCER:-non}" != oui ]; then
    case "$(position_outils "$actuelle" "$version")" in
      identical) echo "Outils deja a jour ($actuelle, meme code que $version)."; return 0 ;;
      ahead) echo "Outils installes ($actuelle) plus recents que la derniere version publiee ($version) : rien a faire."
             echo "Pour revenir quand meme a la version publiee : sudo ia-maj-systeme --outils $version"; return 0 ;;
      diverged) echo "Outils installes ($actuelle) d'une autre branche que la derniere version publiee ($version) : rien a faire."
                echo "Pour installer la version publiee : sudo ia-maj-systeme --outils $version"; return 0 ;;
      inconnu) if ! [[ "$actuelle" =~ ^v[0-9] ]]; then
                 echo "Impossible de comparer les outils installes ($actuelle) a la derniere version publiee ($version) :" >&2
                 echo "rien n'est change. Pour l'installer quand meme : sudo ia-maj-systeme --outils $version" >&2
                 return 1
               fi ;;
    esac
  fi
  echo "Version installee : $actuelle ; nouvelle version : $version"
  tmp=$(mktemp -d)
  # shellcheck disable=SC2064
  trap "rm -rf '$tmp'" RETURN
  curl -sfL -m 600 -o "$tmp/src.tar.gz" "https://codeload.github.com/$DEPOT/tar.gz/$version" \
    || { echo "Telechargement impossible : $version" >&2; return 1; }
  mkdir "$tmp/src"; tar -xzf "$tmp/src.tar.gz" -C "$tmp/src"
  src=$(dirname "$(find "$tmp/src" -maxdepth 2 -name install.sh | head -1)")
  [ -f "$src/install.sh" ] || { echo "Archive sans install.sh : refusee." >&2; return 1; }
  grep -q -- '--outils)' "$src/install.sh" || { echo "La version $version ne sait pas se mettre a jour ainsi : reinstallez." >&2; return 1; }
  # Rien n'est installe si un seul fichier est casse
  for f in "$src"/*.sh; do bash -n "$f" || { echo "Fichier invalide : $(basename "$f")" >&2; return 1; }; done
  PYTHONPYCACHEPREFIX="$tmp/pyc" python3 -m py_compile "$src"/*.py || { echo "Fichier Python invalide." >&2; return 1; }
  echo "$version" > "$src/VERSION"
  rm -rf "$PRECEDENT"; cp -a "$OUTILS" "$PRECEDENT"
  if installer_outils "$src"; then
    echo "Outils d'IA-Station : $actuelle -> $version (retour possible : ia-maj-systeme --outils-retour)."
    noter_outils "$version" true
  else
    echo "Echec de la mise a jour des outils : retour a la version $actuelle." >&2
    retour_outils >/dev/null 2>&1 || true
    return 1
  fi
}

retour_outils() {
  etape "Retour aux outils precedents"
  [ -f "$PRECEDENT/install.sh" ] || { echo "Aucune version precedente des outils." >&2; return 1; }
  local version tmp
  version=$(cat "$PRECEDENT/VERSION" 2>/dev/null || echo inconnue)
  tmp=$(mktemp -d); cp -a "$PRECEDENT/." "$tmp/"
  if grep -q -- '--outils)' "$tmp/install.sh"; then
    installer_outils "$tmp" || { rm -rf "$tmp"; return 1; }
  else
    # Version d'avant cette fonction : on remet seulement les fichiers d'origine
    cp -a "$tmp/." "$OUTILS/"
    echo "Fichiers remis dans $OUTILS ; pour les reinstaller : sudo $OUTILS/install.sh"
  fi
  rm -rf "$tmp"
  noter_outils "$version" false
  echo "Outils revenus a la version $version."
}

verifier() {
  etape "Recherche des mises a jour"
  apt-get update -q >/dev/null
  local paquets nb sensibles actuel dispo vllm pilote_maj=false
  paquets=$(apt list --upgradable 2>/dev/null | grep / | cut -d/ -f1 || true)
  nb=$(grep -c . <<< "$paquets" || true)
  # Noyau et pilote : exclus des mises a jour automatiques de nuit, installes d'ici seulement
  sensibles=$(grep -E '^(linux-|nvidia-|libnvidia-)' <<< "$paquets" || true)
  actuel=$(pilote_installe); dispo=$(pilote_dispo)
  [ -n "$dispo" ] && [ "$(branche "$dispo")" -gt "$(branche "$actuel")" ] && pilote_maj=true
  vllm=$("$BIN/ia-maj-vllm" --verifier 2>&1 | tail -1 || true)
  local outils outils_dispo
  outils=$(cat "$OUTILS/VERSION" 2>/dev/null || echo inconnue); outils_dispo=$(derniere_version_outils)
  # La version publiee n'est « nouvelle » que si les outils installes sont plus anciens
  outils_nouvelle=false
  if [ -n "$outils_dispo" ] && [ "$outils_dispo" != "$outils" ]; then
    case "$(position_outils "$outils" "$outils_dispo")" in
      behind) outils_nouvelle=true ;;
      inconnu) [[ "$outils" =~ ^v[0-9] ]] || [ "$outils" = inconnue ] && outils_nouvelle=true ;;
    esac
  fi
  jq -n --arg date "$(date '+%F %H:%M')" --argjson nb "${nb:-0}" --arg paquets "$paquets" \
     --arg sensibles "$sensibles" --arg pilote "${actuel:-aucun}" --arg pilote_dispo "${dispo:-aucun}" --argjson pilote_maj "$pilote_maj" \
     --arg vllm "$vllm" --arg outils "$outils" --arg outils_dispo "${outils_dispo:-inconnue}" --argjson outils_nouvelle "$outils_nouvelle" \
     --argjson precedent "$([ -f "$PRECEDENT/install.sh" ] && echo true || echo false)" --argjson redemarrage "$(redemarrage_requis && echo true || echo false)" \
     '{date:$date, paquets:{nombre:$nb, liste:($paquets|split("\n")|map(select(length>0))),
                sensibles:($sensibles|split("\n")|map(select(length>0)))},
       pilote:{installe:$pilote, disponible:$pilote_dispo, nouvelle_branche:$pilote_maj},
       vllm:$vllm, redemarrage:$redemarrage,
       outils:{installe:$outils, disponible:$outils_dispo, nouvelle:$outils_nouvelle, precedent:$precedent}}' > "$DOSSIER/maj-disponibles.json"
  echo "Paquets Ubuntu a mettre a jour : ${nb:-0}"
  echo "Pilote NVIDIA : ${actuel:-aucun} (plus recent : ${dispo:-aucun})"
  echo "vLLM : $vllm"
  echo "Outils d'IA-Station : $outils (derniere publiee : ${outils_dispo:-inconnue}$([ "$outils_nouvelle" = true ] && echo ", a installer"))"
}

case "${1:-}" in
  --verifier) verifier ;;
  --systeme) maj_systeme ;;
  --pilote) maj_pilote ;;
  --vllm) maj_vllm ;;
  --webui) maj_webui ;;
  --sdk) maj_sdk ;;
  --stats) maj_stats ;;
  --sglang) maj_sglang ;;
  --services) maj_services ;;
  --materiel) maj_materiel ;;
  --systeme-materiel-pilote) maj_systeme; maj_materiel; maj_pilote ;;
  --outils) maj_outils "${2:-}" ;;
  --outils-retour) retour_outils ;;
  --tout)
    # D'abord ce qui a son propre retour arriere (et dont les images Docker rempliraient le point
    # de retour), puis le point de retour et le systeme, le noyau et le pilote
    # Un element en echec (version de vLLM refusee, telechargement impossible) n'empeche pas les suivants,
    # en particulier les correctifs de securite du systeme
    # Chaque element dans son propre processus (« f || ... » couperait set -e dans f) ; systeme, materiel
    # et pilote ensemble : ils partagent le meme point de retour
    ECHECS=()
    for m in sdk webui stats services vllm sglang systeme-materiel-pilote; do
      "$0" "--$m" || ECHECS+=("$m")
    done
    verifier >/dev/null || true
    etape "Termine"
    [ "${#ECHECS[@]}" -eq 0 ] || echo "A revoir (voir les messages ci-dessus) : ${ECHECS[*]}"
    redemarrage_requis && echo "Redemarrez la machine pour activer le nouveau noyau ou pilote." || echo "Tout est a jour."
    ;;
  *) sed -n '2,19p' "$0"; exit 1 ;;
esac
