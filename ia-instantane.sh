#!/usr/bin/env bash
# Point de retour systeme : instantane LVM pris avant les mises a jour du systeme, du noyau
# et du pilote NVIDIA, pour revenir en arriere si la machine fonctionne moins bien apres.
#
#   ia-instantane creer [libelle]   cree le point de retour (remplace le precedent)
#   ia-instantane etat [--json]     y a-t-il un point de retour ? date, remplissage
#   ia-instantane retour            revient a l'etat du point de retour (puis redemarrer)
#   ia-instantane supprimer         supprime le point de retour (mise a jour validee)
#   ia-instantane surveiller        lance au demarrage puis chaque heure : termine un retour arriere,
#                                   supprime un point de retour presque plein (il deviendrait
#                                   inutilisable) ou trop ancien
#   ia-instantane avant-apt         appele par apt avant d'installer des paquets (liste sur l'entree
#                                   standard) : point de retour si le noyau ou le pilote change
#
# L'instantane couvre la partition systeme (LVM). /boot et /boot/efi, hors LVM, sont sauvegardes
# a cote et restaures avec lui : sinon le noyau recent resterait sans ses modules et la machine
# ne demarrerait plus. Il faut de l'espace libre dans le groupe de volumes : install.sh en reserve.
# Tout ce qui a ete ecrit apres l'instantane (modeles telecharges, journaux, conversations) est
# perdu lors d'un retour.
set -euo pipefail
if [ "${1:-}" = avant-apt ]; then
  PAQUETS=$(cat 2>/dev/null || true)   # lire toute la liste envoyee par apt, quoi qu'il arrive
  trap 'exit 0' EXIT                    # ne jamais faire echouer une installation
fi
# Les outils LVM ecrivent les nombres selon la langue (« 40,00 » en francais) : format neutre impose
export LC_ALL=C
NOM=ia-avant-maj
DOSSIER=${IA_INSTANTANE_DIR:-/var/lib/ia/instantane}
JOURS=${IA_INSTANTANE_JOURS:-7}
SEUIL=80
MARQUEUR=/boot/ia-retour-effectue

[ "$(id -u)" = 0 ] || { echo "Lancez avec sudo." >&2; exit 1; }
RACINE=$(findmnt -no SOURCE /)
if ! lvs "$RACINE" >/dev/null 2>&1; then
  [ "${1:-}" = etat ] && [ "${2:-}" = --json ] && { echo '{"possible": false, "raison": "partition systeme hors LVM"}'; exit 0; }
  echo "La partition systeme n'est pas sur LVM : point de retour impossible." >&2; exit 2
fi
VG=$(lvs --noheadings -o vg_name "$RACINE" | tr -d ' ')
LV=$(lvs --noheadings -o lv_name "$RACINE" | tr -d ' ')
SNAP="$VG/$NOM"

existe() { lvs "$SNAP" >/dev/null 2>&1; }
# Retour demande : la partition systeme est marquee « O » jusqu'a la fin de la fusion
fusion_en_attente() { [ "$(lvs --noheadings -o lv_attr "$VG/$LV" | tr -d ' ' | cut -c1)" = O ]; }
# Apres le redemarrage, LVM termine la fusion en arriere-plan : plus rien a faire
fusion_en_cours() {
  local quand; quand=$(cut -c1-16 "$MARQUEUR" 2>/dev/null) || return 1
  [ -n "$quand" ] && [ "$(date -d "$(uptime -s)" +%s)" -gt "$(date -d "$quand" +%s 2>/dev/null || echo 0)" ]
}
remplissage() { lvs --noheadings -o snap_percent "$SNAP" 2>/dev/null | tr -d ' ' | cut -d. -f1; }
invalide() { [ "$(lvs --noheadings -o lv_attr "$SNAP" 2>/dev/null | tr -d ' ' | cut -c5)" = I ]; }
libre_go() { vgs --noheadings --units g --nosuffix -o vg_free "$VG" | tr -d ' ' | cut -d. -f1; }
info() { sed -n "s/^$1=//p" "$DOSSIER/info" 2>/dev/null; }
reboot_requis() { touch /var/run/reboot-required; echo "IA-Station : $1" >> /var/run/reboot-required.pkgs; }

supprimer() {
  existe && lvremove -f "$SNAP" >/dev/null
  rm -f "$DOSSIER"/boot.tar "$DOSSIER"/efi.tar "$DOSSIER"/info
}

if fusion_en_attente && [ "${1:-}" != etat ]; then
  if [ "${1:-}" = surveiller ]; then
    # Ubuntu active les volumes au demarrage sans suivre les fusions : le noyau recopie les donnees
    # mais personne ne termine l'operation, et l'instantane occuperait la reserve indefiniment
    if fusion_en_cours; then
      lvchange -q --poll y "$VG/$LV" >/dev/null 2>&1 || true
      for _ in $(seq 1 60); do fusion_en_attente || break; sleep 5; done
      fusion_en_attente || { rm -f "$DOSSIER"/boot.tar "$DOSSIER"/efi.tar "$DOSSIER"/info; echo "Retour arriere termine."; }
    fi
    exit 0
  fi
  if fusion_en_cours; then echo "Retour arriere en cours de finalisation (quelques minutes) : patientez." >&2
  else echo "Un retour arriere est en attente : redemarrez la machine pour le terminer." >&2; fi
  exit 4
fi

case "${1:-}" in
  creer)
    LIBELLE=${2:-"point de retour manuel"}
    existe && { echo "Remplacement du point de retour precedent."; supprimer; }
    LIBRE=$(libre_go)
    if [ "${LIBRE:-0}" -lt 3 ]; then
      echo "Pas assez d'espace libre dans le groupe de volumes $VG (${LIBRE:-0} Go) : point de retour impossible." >&2
      exit 3
    fi
    mkdir -p "$DOSSIER"
    echo "Sauvegarde de /boot et /boot/efi..."
    tar -C /boot --one-file-system -cpf "$DOSSIER/boot.tar" .
    if mountpoint -q /boot/efi; then tar -C /boot/efi -cpf "$DOSSIER/efi.tar" .; fi
    printf 'date=%s\nlibelle=%s\nnoyau=%s\n' "$(date '+%F %H:%M')" "$LIBELLE" "$(uname -r)" > "$DOSSIER/info"
    sync
    # Toute la reserve libre sert a l'instantane (moins 1 Go de marge)
    if ! lvcreate -q -s -n "$NOM" -L "$((LIBRE - 1))G" "$VG/$LV" >/dev/null; then
      rm -f "$DOSSIER"/boot.tar "$DOSSIER"/efi.tar "$DOSSIER"/info
      echo "Echec de la creation de l'instantane." >&2; exit 3
    fi
    echo "Point de retour cree : $LIBELLE ($((LIBRE - 1)) Go reserves aux modifications)."
    ;;

  etat)
    if [ "${2:-}" = --json ]; then
      retour_fait=""; [ -f "$MARQUEUR" ] && retour_fait=$(cat "$MARQUEUR")
      if fusion_en_attente && fusion_en_cours; then
        printf '{"possible": true, "existe": false, "finalisation": true, "retour_effectue": "%s"}\n' "$retour_fait"
      elif fusion_en_attente; then
        printf '{"possible": true, "existe": false, "en_attente": true, "retour_effectue": "%s"}\n' "$retour_fait"
      elif existe; then
        printf '{"possible": true, "existe": true, "date": "%s", "libelle": "%s", "noyau": "%s", "remplissage": %s, "invalide": %s, "retour_effectue": "%s"}\n' \
          "$(info date)" "$(info libelle)" "$(info noyau)" "$(remplissage || echo 0)" "$(invalide && echo true || echo false)" "$retour_fait"
      else
        printf '{"possible": true, "existe": false, "reserve_go": %s, "retour_effectue": "%s"}\n' "$(libre_go)" "$retour_fait"
      fi
      exit 0
    fi
    [ -f "$MARQUEUR" ] && echo "Dernier retour arriere : $(cat "$MARQUEUR")"
    if fusion_en_attente && fusion_en_cours; then
      echo "Retour arriere en cours de finalisation (fusion en arriere-plan, quelques minutes) : rien a faire."
    elif fusion_en_attente; then
      echo "Retour arriere en attente : redemarrez la machine pour le terminer."
    elif existe; then
      echo "Point de retour : $(info libelle), cree le $(info date) (noyau $(info noyau)), rempli a $(remplissage) %."
      invalide && echo "ATTENTION : il est plein et ne peut plus servir."
    else
      echo "Aucun point de retour. Espace reserve disponible : $(libre_go) Go."
    fi
    ;;

  retour)
    existe || { echo "Aucun point de retour." >&2; exit 1; }
    if invalide || [ "$(remplissage)" -ge 100 ]; then
      echo "Le point de retour est plein : il ne peut plus servir." >&2; exit 1
    fi
    [ -f "$DOSSIER/boot.tar" ] || { echo "Sauvegarde de /boot introuvable." >&2; exit 1; }
    tar -tf "$DOSSIER/boot.tar" >/dev/null || { echo "Sauvegarde de /boot illisible." >&2; exit 1; }
    DATE=$(info date); LIBELLE=$(info libelle)
    # D'abord la fusion (programmee pour le prochain demarrage) : si elle est refusee, rien n'a change.
    # /boot ensuite, sinon l'ancien noyau irait avec la partition systeme recente.
    if ! SORTIE=$(lvconvert -q --merge "$SNAP" 2>&1); then
      echo "$SORTIE" >&2
      echo "Retour impossible : la fusion du point de retour est refusee. Rien n'a ete change." >&2
      exit 1
    fi
    grep -v -i -e "delaying merge" -e "will occur on next activation" <<< "$SORTIE" || true
    echo "Restauration de /boot (noyau $(info noyau))..."
    find /boot -xdev -mindepth 1 -maxdepth 1 ! -name efi -exec rm -rf {} +
    tar -C /boot -xpf "$DOSSIER/boot.tar"
    if [ -f "$DOSSIER/efi.tar" ] && mountpoint -q /boot/efi; then
      find /boot/efi -mindepth 1 -maxdepth 1 -exec rm -rf {} +
      tar -C /boot/efi --no-same-owner --no-same-permissions -xf "$DOSSIER/efi.tar"
    fi
    # Le marqueur est sur /boot (hors LVM) : il survit au retour de la partition systeme
    echo "$(date '+%F %H:%M') vers l'etat du $DATE ($LIBELLE)" > "$MARQUEUR"
    sync
    reboot_requis "retour a l'etat du $DATE"
    echo "Retour programme vers l'etat du $DATE. REDEMARREZ pour le terminer."
    ;;

  supprimer)
    if existe; then supprimer; echo "Point de retour supprime (mise a jour validee)."
    else echo "Aucun point de retour."; fi
    ;;

  surveiller)
    if existe; then
      if invalide; then supprimer; echo "Point de retour plein, supprime."
      elif [ "$(remplissage)" -ge "$SEUIL" ]; then
        P=$(remplissage); supprimer; echo "Point de retour rempli a ${P} %, supprime avant qu'il ne devienne inutilisable."
      elif [ -f "$DOSSIER/info" ]; then
        # Compte a partir du dernier demarrage s'il a suivi la creation : un noyau ou un pilote
        # n'est reellement eprouve qu'une fois la machine redemarree dessus
        DEBUT=$(date -d "$(info date)" +%s); BOOT=$(date -d "$(uptime -s)" +%s)
        [ "$BOOT" -gt "$DEBUT" ] && DEBUT=$BOOT
        if [ $(( ( $(date +%s) - DEBUT ) / 86400 )) -ge "$JOURS" ]; then
          supprimer; echo "Point de retour en service depuis plus de $JOURS jours, supprime (mise a jour consideree comme validee)."
        fi
      fi
    else
      # Apres un retour termine (ou un instantane disparu), on nettoie les sauvegardes restantes
      rm -f "$DOSSIER"/boot.tar "$DOSSIER"/efi.tar "$DOSSIER"/info
    fi
    ;;

  avant-apt)
    # Deja fait par ia-maj-systeme, ou installation d'IA-Station en cours
    [ "${IA_SANS_POINT:-0}" = 1 ] && exit 0
    SENSIBLES=$(sed 's#.*/##; s/_.*//' <<< "$PAQUETS" | grep -E '^(linux-(image|modules|headers)|nvidia-|libnvidia-)' \
      | sort -u | head -4 | paste -sd' ' - || true)
    [ -n "$SENSIBLES" ] || exit 0
    # Un point de retour de moins de 24 h couvre deja cette serie de mises a jour
    if existe && ! invalide && [ -f "$DOSSIER/info" ] \
       && [ $(( $(date +%s) - $(date -d "$(info date)" +%s 2>/dev/null || echo 0) )) -lt 86400 ]; then exit 0; fi
    echo "IA-Station : point de retour avant l'installation de : $SENSIBLES"
    "$0" creer "avant l'installation de $SENSIBLES" || echo "IA-Station : point de retour impossible, l'installation continue."
    ;;

  *) sed -n '2,19p' "$0"; exit 1 ;;
esac
