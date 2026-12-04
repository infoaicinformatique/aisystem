#!/usr/bin/env bash
# Protection de l'acces SSH d'IA-Station.
#
#   ia-ssh appliquer [--force]          applique les reglages de /etc/ia/station.conf
#   ia-ssh etat [--json]                reglages en vigueur, cles autorisees, tentatives echouees
#   ia-ssh cles                         cles publiques autorisees (empreinte et commentaire)
#   ia-ssh cle-ajouter "<cle publique>" autorise une cle (ssh-ed25519, ssh-rsa, ecdsa...)
#   ia-ssh cle-supprimer <empreinte>    retire une cle (SHA256:...)
#
# Toujours appliques (fichier /etc/ssh/sshd_config.d/10-ia-station.conf) : connexion directe en
# root interdite, 3 essais par connexion, 30 s pour s'identifier, pas de transfert graphique.
# Reglage (/etc/ia/station.conf, modifiable dans la console) :
#   IA_SSH_CLES_SEULEMENT  oui | non   connexion par cle uniquement (mots de passe refuses)
# Securite contre l'enfermement dehors : « cles uniquement » est refuse tant qu'aucune cle n'est
# autorisee pour l'utilisateur de la machine (sauf --force). Les essais repetes depuis une meme
# adresse sont en plus freines par le pare-feu (ia-parefeu).
set -euo pipefail
ETC=${IA_ETC:-/etc/ia}
DROPIN=${IA_SSHD_DROPIN:-/etc/ssh/sshd_config.d/10-ia-station.conf}
[ "$(id -u)" = 0 ] || { echo "Lancez avec sudo." >&2; exit 1; }
# shellcheck source=/dev/null
[ -f "$ETC/station.conf" ] && . "$ETC/station.conf"
IA_SSH_CLES_SEULEMENT=${IA_SSH_CLES_SEULEMENT:-non}
UTIL=${IA_UTILISATEUR:-root}
MAISON=$(getent passwd "$UTIL" | cut -d: -f6)
CLES=${IA_SSH_CLES:-$MAISON/.ssh/authorized_keys}

# grep -c affiche 0 et rend 1 quand rien ne correspond : pas de second « 0 » (le test suivant echouerait)
nb_cles() { [ -f "$CLES" ] || { echo 0; return; }; ssh-keygen -l -f "$CLES" 2>/dev/null | grep -c . || true; }

recharger() {
  if [ -n "${IA_SSH_TEST:-}" ]; then return 0; fi   # tests : pas de service a recharger
  systemctl reload ssh 2>/dev/null || systemctl reload sshd 2>/dev/null || true
}

appliquer() {
  local force=0; [ "${1:-}" = --force ] && force=1
  if [ "$IA_SSH_CLES_SEULEMENT" = oui ] && [ "$(nb_cles)" -eq 0 ] && [ "$force" = 0 ]; then
    echo "Refuse : aucune cle SSH autorisee pour $UTIL. Ajoutez-en une d'abord, sinon plus personne ne pourrait se connecter." >&2
    exit 3
  fi
  local mdp=yes; [ "$IA_SSH_CLES_SEULEMENT" = oui ] && mdp=no
  local precedent=""; [ -f "$DROPIN" ] && precedent=$(cat "$DROPIN")
  mkdir -p "$(dirname "$DROPIN")"
  # « 10- » : lu avant 50-cloud-init.conf, et pour sshd la premiere valeur trouvee l'emporte
  cat > "$DROPIN" <<EOF
# IA-Station (genere par ia-ssh, ne pas modifier a la main : console, onglet Securite & alertes)
PermitRootLogin no
MaxAuthTries 3
LoginGraceTime 30
MaxStartups 10:30:60
PermitEmptyPasswords no
X11Forwarding no
ClientAliveInterval 300
ClientAliveCountMax 2
PasswordAuthentication $mdp
KbdInteractiveAuthentication no
EOF
  chmod 644 "$DROPIN"
  if command -v sshd >/dev/null && [ -z "${IA_SSH_TEST:-}" ] && ! sshd -t 2>/tmp/ia-ssh.err; then
    if [ -n "$precedent" ]; then printf '%s\n' "$precedent" > "$DROPIN"; else rm -f "$DROPIN"; fi
    echo "Configuration SSH refusee par sshd ($(cat /tmp/ia-ssh.err)) : rien n'a change." >&2; rm -f /tmp/ia-ssh.err; exit 1
  fi
  recharger
  echo "SSH : root interdit, 3 essais par connexion, $( [ "$mdp" = no ] && echo "connexion par cle uniquement" || echo "mot de passe ou cle") ($(nb_cles) cle(s) autorisee(s) pour $UTIL)."
}

case "${1:-}" in
  appliquer) shift; appliquer "$@" ;;
  cles)
    if [ "$(nb_cles)" -eq 0 ]; then echo "Aucune cle autorisee pour $UTIL."; else ssh-keygen -l -f "$CLES"; fi ;;
  cle-ajouter)
    cle=${2:-}
    [[ "$cle" =~ ^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521)|sk-ssh-ed25519@openssh\.com|sk-ecdsa-sha2-nistp256@openssh\.com)\ [A-Za-z0-9+/=]{40,}(\ [^[:cntrl:]]{0,100})?$ ]] \
      || { echo "Cle publique invalide (attendu : « ssh-ed25519 AAAA... commentaire »)." >&2; exit 1; }
    empreinte=$(ssh-keygen -l -f - <<< "$cle" 2>/dev/null | awk '{print $2}') || true
    [ -n "$empreinte" ] || { echo "Cle publique illisible." >&2; exit 1; }
    if [ -f "$CLES" ] && ssh-keygen -l -f "$CLES" 2>/dev/null | awk '{print $2}' | grep -qxF "$empreinte"; then
      echo "Cette cle est deja autorisee ($empreinte)."; exit 0
    fi
    install -d -m 700 -o "$UTIL" -g "$(id -gn "$UTIL")" "$(dirname "$CLES")"
    printf '%s\n' "$cle" >> "$CLES"
    chown "$UTIL:$(id -gn "$UTIL")" "$CLES"; chmod 600 "$CLES"
    echo "Cle autorisee pour $UTIL : $empreinte" ;;
  cle-supprimer)
    empreinte=${2:-}
    [[ "$empreinte" =~ ^SHA256:[A-Za-z0-9+/]{20,}$ ]] || { echo "Empreinte invalide (SHA256:...)." >&2; exit 1; }
    [ -f "$CLES" ] || { echo "Aucune cle." >&2; exit 1; }
    tmp=$(mktemp); trouve=0
    while IFS= read -r ligne; do
      if [ -n "$ligne" ] && [ "$(ssh-keygen -l -f - <<< "$ligne" 2>/dev/null | awk '{print $2}')" = "$empreinte" ]; then trouve=1; continue; fi
      printf '%s\n' "$ligne" >> "$tmp"
    done < "$CLES"
    [ "$trouve" = 1 ] || { rm -f "$tmp"; echo "Cle introuvable." >&2; exit 1; }
    if [ "$IA_SSH_CLES_SEULEMENT" = oui ] && ! ssh-keygen -l -f "$tmp" >/dev/null 2>&1; then
      rm -f "$tmp"; echo "Refuse : c'est la derniere cle et la connexion par mot de passe est desactivee." >&2; exit 3
    fi
    cat "$tmp" > "$CLES"; rm -f "$tmp"
    echo "Cle retiree : $empreinte" ;;
  etat)
    echecs=$(journalctl -u ssh -u sshd --since "-24h" --no-pager -q 2>/dev/null | grep -cE "Failed password|Invalid user|authentication failure" || true)
    if [ "${2:-}" = --json ]; then
      python3 -I - "$UTIL" "$IA_SSH_CLES_SEULEMENT" "$( [ -f "$DROPIN" ] && echo true || echo false)" "${echecs:-0}" \
        "$( [ -f "$CLES" ] && ssh-keygen -l -f "$CLES" 2>/dev/null || true)" <<'EOF'
import json, sys
util, seul, actif, echecs, liste = sys.argv[1:6]
cles = []
for l in liste.splitlines():
    p = l.split(None, 2)
    if len(p) >= 2:
        reste = p[2] if len(p) > 2 else ""
        commentaire, _, type_ = reste.rpartition(" (")
        cles.append({"bits": p[0], "empreinte": p[1], "commentaire": commentaire or reste, "type": type_.rstrip(")")})
print(json.dumps({"utilisateur": util, "cles_seulement": seul == "oui", "protection": actif == "true",
                  "echecs_24h": int(echecs or 0), "cles": cles}, ensure_ascii=False))
EOF
      exit 0
    fi
    echo "Utilisateur : $UTIL ; cles autorisees : $(nb_cles) ; connexion : $( [ "$IA_SSH_CLES_SEULEMENT" = oui ] && echo "cle uniquement" || echo "mot de passe ou cle")"
    echo "Protection : $( [ -f "$DROPIN" ] && echo "active ($DROPIN)" || echo "non appliquee (sudo ia-ssh appliquer)")"
    echo "Tentatives echouees sur 24 h : ${echecs:-0}" ;;
  *) sed -n '2,16p' "$0"; exit 1 ;;
esac
