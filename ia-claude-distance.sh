#!/usr/bin/env bash
# Prise en main a distance d'IA-Station par Claude (Claude Code « Remote Control »).
#
#   ia-claude-distance installer [--acces limite|complet]   installe Claude Code pour le compte claude-ia
#   ia-claude-distance connecter     premiere connexion (une fois, dans un terminal : ssh) : compte claude.ai
#                                    puis acceptation de Remote Control et du dossier de travail
#   ia-claude-distance connexion     reconnexion du compte sans terminal, utilisee par la console web : affiche
#                                    l'adresse a ouvrir, lit le code sur l'entree standard, relance le service
#   ia-claude-distance activer       service permanent : la machine apparait dans claude.ai/code et
#                                    l'application Claude (onglet Code), prete a etre prise en main ;
#                                    met aussi a jour les reglages du service
#   ia-claude-distance desactiver    coupe le service (plus aucune prise en main possible)
#   ia-claude-distance acces limite|complet
#   ia-claude-distance etat [--json]
#
# Fonctionnement : la machine ouvre elle-meme une connexion HTTPS sortante vers Anthropic, aucun port
# n'est ouvert. Depuis claude.ai/code, l'application Claude ou une autre session Claude, vous ouvrez une
# session sur la machine : Claude y lit les journaux, lance les outils d'IA-Station et vous demande
# confirmation avant chaque action sensible (les demandes s'affichent sur votre telephone).
# Compte requis : abonnement claude.ai (Pro, Max, Team, Enterprise ; pour Team et Enterprise, un
# proprietaire doit autoriser Remote Control). Une cle d'API ne suffit pas.
#
# Droits du compte claude-ia :
#   limite  (defaut) : outils d'IA-Station (sudo ia-*), journaux, etat des services, cartes, conteneurs ;
#                      jamais ses propres droits, le mot de passe ou la double authentification de la console,
#                      l'ajout d'une cle SSH (compte membre du groupe docker) ni le partage d'un dossier aux modeles ;
#   complet : administrateur (sudo sans mot de passe) ; a reserver au depannage, puis revenir a limite.
set -uo pipefail
ETC=${IA_ETC:-/etc/ia}
COMPTE=claude-ia
MAISON=/var/lib/claude-ia
DOSSIER=$MAISON/ia-station          # dossier de travail des sessions (CLAUDE.md : mode d'emploi de la machine)
CLAUDE=$MAISON/.local/bin/claude
SUDOERS=/etc/sudoers.d/ia-claude-distance
UNITE=/etc/systemd/system/ia-claude-distance.service
racine() { [ "$(id -u)" = 0 ] || { echo "Lancez avec sudo." >&2; exit 1; }; }
en_compte() { sudo -u "$COMPTE" -H env -u ANTHROPIC_API_KEY -u ANTHROPIC_AUTH_TOKEN -u CLAUDE_CODE_OAUTH_TOKEN \
  HOME="$MAISON" PATH="$MAISON/.local/bin:/usr/local/bin:/usr/bin:/bin" "$@"; }
fixer_station() { local f="$ETC/station.conf"
  if grep -q "^$1=" "$f" 2>/dev/null; then sed -i "s|^$1=.*|$1=\"$2\"|" "$f"; else echo "$1=\"$2\"" >> "$f"; fi; }

ecrire_acces() { # ecrire_acces limite|complet
  local regles
  if [ "$1" = complet ]; then
    regles="$COMPTE ALL=(ALL) NOPASSWD: ALL"
  else
    regles="$COMPTE ALL=(root) NOPASSWD: /usr/local/bin/ia-*, /usr/bin/journalctl, /usr/bin/systemctl status *, /usr/bin/systemctl restart vllm, /usr/bin/systemctl restart vllm2, /usr/bin/systemctl restart ia-*, /usr/bin/systemctl restart open-webui, /usr/bin/nvidia-smi, /usr/bin/docker ps, /usr/bin/docker ps *, /usr/bin/docker logs *, /usr/bin/docker inspect *, /usr/bin/dmesg, /usr/bin/cat /etc/ia/vllm.conf, /usr/bin/cat /etc/ia/station.conf, !/usr/local/bin/ia-claude-distance, !/usr/local/bin/ia-claude-distance *, !/usr/local/bin/ia-console, !/usr/local/bin/ia-console *, !/usr/local/bin/ia-ssh cle-ajouter *, !/usr/local/bin/ia-mcp ajouter *"
  fi
  printf '# IA-Station : droits du compte de prise en main a distance (%s)\n%s\n' "$1" "$regles" > "$SUDOERS.tmp"
  chmod 440 "$SUDOERS.tmp"
  visudo -cf "$SUDOERS.tmp" >/dev/null || { rm -f "$SUDOERS.tmp"; echo "Regles sudo refusees." >&2; exit 1; }
  mv "$SUDOERS.tmp" "$SUDOERS"
  fixer_station IA_CLAUDE_ACCES "$1"
}

ecrire_mode_emploi() {
  mkdir -p "$DOSSIER"
  cat > "$DOSSIER/CLAUDE.md" <<'EOF'
# IA-Station : mode d'emploi pour Claude

Tu es connecte a distance (Remote Control) a une station d'inference IA : Ubuntu Server 24.04,
2 x RTX 5090, moteur vLLM ou SGLang, console web https://<machine>:8443. Tu travailles sous le compte
`claude-ia`. Les outils d'IA-Station se lancent avec `sudo` (sans mot de passe) ; selon le reglage, le
reste peut etre refuse. Explique en francais ce que tu fais et demande avant toute action qui
redemarre un service, change un reglage ou supprime quelque chose.

## Pour comprendre un probleme
- `sudo ia-recette --rapide` : verification complete de la machine (OK / ATTENTION / ECHEC)
- `sudo ia-diagnostic --sans-recette` : rapport complet (archive dans /var/lib/ia/diagnostics)
- `sudo journalctl -u vllm -n 200 --no-pager` : journal du moteur ; `-u vllm2`, `-u ia-routeur`, `-u ia-console`
- `sudo nvidia-smi` : cartes ; `sudo ia-materiel etat` : carte mere, BIOS, noyau, pilotes, reseau
- `sudo ia-services etat`, `sudo docker logs --tail 100 <ia-embeddings|ia-docling|ia-code|open-webui>`
- Reglages : /etc/ia/vllm.conf et /etc/ia/station.conf (lecture : `sudo cat`)

## Pour agir (toujours apres accord)
- Moteur : `sudo systemctl restart vllm` ; prereglages : `sudo ia-prereglages` puis `appliquer <depot> <nom>`
- Reglage automatique : `sudo ia-regler --planifier 02:30` ; evaluation : `sudo ia-evaluer`
- Mises a jour : `sudo ia-maj-systeme --verifier`, puis `--tout` ; retour arriere : `sudo ia-instantane retour`
- Services annexes : `sudo ia-services appliquer` ; sauvegarde : `sudo ia-sauvegarde-auto lancer`
- Chaque commande `ia-*` sans argument affiche son aide.
EOF
  chown -R "$COMPTE:$COMPTE" "$DOSSIER"
}

ecrire_unite() {
  cat > "$UNITE" <<EOF
[Unit]
Description=IA-Station : prise en main a distance par Claude (Remote Control)
After=network-online.target
Wants=network-online.target

[Service]
User=$COMPTE
Environment=HOME=$MAISON
Environment=PATH=$MAISON/.local/bin:/usr/local/bin:/usr/bin:/bin
# Certificat de la station reconnu : Claude joint en HTTPS les services locaux (n8n, console...)
Environment=NODE_EXTRA_CA_CERTS=$ETC/console.crt
WorkingDirectory=$DOSSIER
# Un pseudo-terminal (script) : Claude Code s'attend a en avoir un
ExecStart=/usr/bin/script -qefc "$CLAUDE remote-control --name 'IA-Station $(hostname -s)' --spawn same-dir" /dev/null
Restart=always
RestartSec=30

[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
}

case "${1:-}" in
  installer)
    racine
    ACCES=limite; [ "${2:-}" = --acces ] && ACCES=${3:-limite}
    [[ "$ACCES" =~ ^(limite|complet)$ ]] || { echo "Acces : limite ou complet." >&2; exit 1; }
    id "$COMPTE" >/dev/null 2>&1 || useradd --system --create-home --home-dir "$MAISON" --shell /bin/bash \
      --comment "IA-Station : prise en main a distance par Claude" "$COMPTE"
    usermod -aG systemd-journal,adm "$COMPTE" 2>/dev/null || true
    chmod 750 "$MAISON"
    if [ ! -x "$CLAUDE" ]; then
      echo "Installation de Claude Code (installeur officiel, mises a jour automatiques)..."
      en_compte bash -c 'curl -fsSL https://claude.ai/install.sh | bash' || { echo "Installation de Claude Code impossible." >&2; exit 1; }
    fi
    ecrire_acces "$ACCES"
    ecrire_mode_emploi
    ecrire_unite
    echo "Claude Code installe ($(en_compte "$CLAUDE" --version 2>/dev/null | head -1)), droits : $ACCES."
    echo "Etape suivante, une seule fois, dans un terminal (ssh) : sudo ia-claude-distance connecter" ;;
  connecter)
    racine
    [ -x "$CLAUDE" ] || { echo "Installez d'abord : sudo ia-claude-distance installer" >&2; exit 1; }
    [ -t 0 ] || { echo "A lancer dans un terminal (ssh), pas depuis la console web." >&2; exit 1; }
    systemctl stop ia-claude-distance 2>/dev/null || true
    echo "1/2 Connexion a votre compte claude.ai : ouvrez l'adresse affichee sur un autre appareil,"
    echo "    connectez-vous, puis collez le code ici (touche c pour copier l'adresse)."
    en_compte "$CLAUDE" auth login || exit 1
    echo
    echo "2/2 Premier lancement : acceptez « Enable Remote Control » et faites confiance au dossier"
    echo "    $DOSSIER. Quand l'adresse ou le QR code s'affiche, appuyez sur Ctrl+C."
    (cd "$DOSSIER" && en_compte "$CLAUDE" remote-control --name "IA-Station $(hostname -s)" --spawn same-dir) || true
    echo
    echo "Termine. Pour garder la machine joignable en permanence : sudo ia-claude-distance activer" ;;
  connexion)
    racine
    [ -x "$CLAUDE" ] || { echo "Claude Code n'est pas installe." >&2; exit 1; }
    en_compte timeout 900 "$CLAUDE" auth login || exit 1
    echo "== CONNECTE =="
    # Le service n'est relance que si la prise en main etait activee (jamais remise en route apres « desactiver »)
    if ! grep -q '^IA_CLAUDE_DISTANCE="\?oui' "$ETC/station.conf" 2>/dev/null; then
      echo "Compte reconnecte. La prise en main a distance est coupee : cliquez sur « Activer » pour la remettre en route."; exit 0
    fi
    "$0" activer >/dev/null && systemctl restart ia-claude-distance || { echo "Compte reconnecte, mais le service n'a pas redemarre : journalctl -u ia-claude-distance"; exit 0; }
    sleep 5
    if ! systemctl is-active --quiet ia-claude-distance; then
      echo "Compte reconnecte, mais le service s'arrete : lancez une fois « sudo ia-claude-distance connecter » dans un terminal (ssh)."
    else
      echo "Compte reconnecte et service relance : la machine revient dans claude.ai/code."
    fi ;;
  activer)
    racine
    [ -f "$UNITE" ] || { echo "Installez d'abord : sudo ia-claude-distance installer" >&2; exit 1; }
    avant=$(cat "$UNITE")
    ecrire_unite   # unite a jour (nouveaux reglages) ; le service en marche n'est pas coupe
    systemctl enable --now ia-claude-distance >/dev/null 2>&1 || { echo "Demarrage impossible : journalctl -u ia-claude-distance" >&2; exit 1; }
    if [ "$avant" != "$(cat "$UNITE")" ] && systemctl is-active --quiet ia-claude-distance; then
      echo "Reglages du service mis a jour : ils s'appliqueront au prochain redemarrage du service"
      echo "  (sudo systemctl restart ia-claude-distance : coupe les sessions Claude en cours)."
    fi
    fixer_station IA_CLAUDE_DISTANCE oui
    echo "Prise en main a distance active : « IA-Station $(hostname -s) » dans claude.ai/code et l'application Claude." ;;
  desactiver)
    racine
    systemctl disable --now ia-claude-distance >/dev/null 2>&1 || true
    fixer_station IA_CLAUDE_DISTANCE non
    echo "Prise en main a distance coupee." ;;
  acces)
    racine
    [[ "${2:-}" =~ ^(limite|complet)$ ]] || { echo "Acces : limite ou complet." >&2; exit 1; }
    ecrire_acces "$2"; echo "Droits du compte $COMPTE : $2." ;;
  etat)
    inst=false; [ -x "$CLAUDE" ] && inst=true
    actif=$(systemctl is-active ia-claude-distance 2>/dev/null); actif=${actif:-inactive}
    connexion=""; compte=inconnu; fin=""   # compte : ok, expire, absent ou inconnu ; fin : date de fin de la connexion (ISO, UTC)
    if [ "$inst" = true ] && [ "$(id -u)" = 0 ]; then
      statut=$(en_compte timeout 25 "$CLAUDE" auth status --text 2>/dev/null)
      connexion=$(head -3 <<< "$statut" | tr '\n' ' ')
      case "$statut" in
        *"Login: Expired"*) compte=expire ;;
        *"Not logged in"*) compte=absent ;;
        *"Login method:"*) compte=ok; fin=$(sed -n 's/^Sign-in ends:.*(\([0-9TZ:.-]*\)).*/\1/p' <<< "$statut" | head -1) ;;
      esac
    fi
    version=""; [ "$inst" = true ] && version=$(en_compte "$CLAUDE" --version 2>/dev/null | head -1)
    acces=$(sed -n 's/^IA_CLAUDE_ACCES="\(.*\)"/\1/p' "$ETC/station.conf" 2>/dev/null)
    if [ "${2:-}" = --json ]; then
      python3 -c 'import json,sys; a=sys.argv[1:]; print(json.dumps({"installe": a[0] == "true", "service": a[1], "connexion": a[2].strip(), "version": a[3], "acces": a[4] or "limite", "nom": a[5], "compte": a[6], "fin": a[7]}, ensure_ascii=False))' \
        "$inst" "$actif" "$connexion" "$version" "$acces" "IA-Station $(hostname -s)" "$compte" "$fin"
    else
      echo "Claude Code : $( [ "$inst" = true ] && echo "installe ($version)" || echo "non installe")"
      echo "Service     : $actif ; droits : ${acces:-limite}"
      [ -n "$connexion" ] && echo "Compte      : $connexion"
      [[ "$compte" =~ ^(expire|absent)$ ]] && echo "A faire     : console web, « Reconnecter le compte » ; ou sudo ia-claude-distance connecter, puis sudo ia-claude-distance activer"
      true
    fi ;;
  *) sed -n '2,26p' "$0"; exit 1 ;;
esac
