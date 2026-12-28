#!/usr/bin/env bash
# Recette d'IA-Station : verifie de bout en bout que la machine fonctionne.
#
#   ia-recette              recette complete, mesure des performances comprise (quelques minutes)
#   ia-recette --rapide     sans la mesure des performances
#   ia-recette --attendre   attend d'abord que vLLM soit pret (premier demarrage : jusqu'a 45 min)
#   ia-recette --banniere   affiche aussi le resultat sur l'ecran de connexion de la machine
#
# Chaque verification donne OK, ATTENTION, ECHEC ou INFO. Rapport : /var/lib/ia/recette/
# (derniere.txt et derniere.json, lu par la console). Code de sortie 0 s'il n'y a aucun ECHEC.
set -uo pipefail
export LC_ALL=C
# Toutes les verifications sont locales : un proxy configure sur la machine ne doit pas s'en meler
export no_proxy='*' NO_PROXY='*'

ETC=${IA_ETC:-/etc/ia}
DOSSIER=${IA_RECETTE_DIR:-/var/lib/ia/recette}
VLLM=${IA_VLLM:-http://127.0.0.1:8000}
BIN=${IA_BIN:-/usr/local/bin}
RAPIDE=0 ATTENDRE=0 BANNIERE=0
for a in "$@"; do case "$a" in --rapide) RAPIDE=1 ;; --attendre) ATTENDRE=1 ;; --banniere) BANNIERE=1 ;; esac; done
[ "$(id -u)" = 0 ] || { echo "Lancez avec sudo." >&2; exit 1; }
mkdir -p "$DOSSIER"
# shellcheck source=/dev/null
[ -f "$ETC/vllm.conf" ] && . "$ETC/vllm.conf"
# shellcheck source=/dev/null
[ -f "$ETC/station.conf" ] && . "$ETC/station.conf"
# console.conf n'est pas charge par le shell : l'empreinte du mot de passe contient des « $ »
IA_CONSOLE_PORT=$(sed -n 's/^IA_CONSOLE_PORT="\{0,1\}\([0-9]*\).*/\1/p' "$ETC/console.conf" 2>/dev/null)

RESULTATS=$(mktemp)
trap 'rm -f "$RESULTATS"' EXIT
note() { # note <STATUT> <verification> <detail>
  printf '%s\t%s\t%s\n' "$1" "$2" "$3" >> "$RESULTATS"
  printf '  %-9s %-34s %s\n' "$1" "$2" "$3"
}
section() { printf '\n== %s\n' "$1"; }
http_code() { # http_code <url> <delai> [options curl] : code HTTP, ou 000 si la connexion echoue
  local c; c=$(curl -s -o /dev/null -w '%{http_code}' -m "${2:-10}" "${@:3}" "$1" 2>/dev/null); echo "${c:-000}"; }

echo "Recette IA-Station du $(date '+%F %H:%M') sur $(hostname)"

# ------------------------------------------------------------------ systeme
section "Systeme"
. /etc/os-release
[ "${VERSION_ID:-}" = 24.04 ] && note OK "Ubuntu" "$PRETTY_NAME" || note ATTENTION "Ubuntu" "$PRETTY_NAME (24.04 attendu)"
note INFO "Noyau" "$(uname -r)"
LIBRE=$(df -BG --output=avail / | tail -1 | tr -dc 0-9)
if [ "$LIBRE" -ge 60 ]; then note OK "Disque libre" "${LIBRE} Go"
elif [ "$LIBRE" -ge 20 ]; then note ATTENTION "Disque libre" "${LIBRE} Go : peu de place pour d'autres modeles"
else note ECHEC "Disque libre" "${LIBRE} Go : insuffisant"; fi
if command -v ia-instantane >/dev/null || [ -x "$BIN/ia-instantane" ]; then
  ETAT_INST=$("$BIN/ia-instantane" etat 2>&1 | tail -1)
  case "$ETAT_INST" in
    *"Espace reserve disponible : 0"*|*"impossible"*|*"hors LVM"*) note ATTENTION "Retour arriere systeme" "$ETAT_INST" ;;
    *) note OK "Retour arriere systeme" "$ETAT_INST" ;;
  esac
fi
[ -f /var/run/reboot-required ] && note ATTENTION "Redemarrage" "en attente : $(sort -u /var/run/reboot-required.pkgs 2>/dev/null | tr '\n' ' ')"

if NOYAU_GPU=$("$BIN/ia-materiel" noyau-gpu 2>&1); then note OK "Noyau du prochain demarrage" "$NOYAU_GPU"
else note ECHEC "Noyau du prochain demarrage" "$NOYAU_GPU"; fi

# ------------------------------------------------------------------ cartes graphiques
section "Cartes graphiques"
lsmod | grep -q '^nouveau' && note ECHEC "Pilote nouveau" "charge : il prend les cartes au pilote NVIDIA (sudo ia-materiel bloquer-nouveau puis redemarrer)"
ATTENDUES=${VLLM_TP:-2}
if ! nvidia-smi >/dev/null 2>&1; then
  note ECHEC "Pilote NVIDIA" "nvidia-smi ne repond pas (pilote absent ou redemarrage necessaire)"
else
  NB=$(nvidia-smi -L | grep -c '^GPU')
  [ "$NB" -ge "$ATTENDUES" ] && note OK "Nombre de cartes" "$NB (attendu : $ATTENDUES)" \
    || note ECHEC "Nombre de cartes" "$NB detectee(s), $ATTENDUES attendue(s)"
  while IFS=, read -r idx nom pilote largeur largeur_max gen temp persistance; do
    nom=$(echo "$nom" | xargs); pilote=$(echo "$pilote" | xargs); largeur=$(echo "$largeur" | xargs)
    largeur_max=$(echo "$largeur_max" | xargs); gen=$(echo "$gen" | xargs); temp=$(echo "$temp" | xargs)
    persistance=$(echo "$persistance" | xargs); temp=${temp%%.*}   # les pilotes recents donnent 38.32
    [ "${pilote%%.*}" -ge 570 ] && note OK "GPU $idx pilote" "$nom, pilote $pilote" \
      || note ECHEC "GPU $idx pilote" "$nom, pilote $pilote (570 minimum pour les RTX 50xx)"
    if [ "$largeur" -ge 8 ]; then note OK "GPU $idx liaison PCIe" "Gen $gen x$largeur (max x$largeur_max)"
    else note ATTENTION "GPU $idx liaison PCIe" "x$largeur seulement : changez de slot (x8 minimum conseille)"; fi
    [ "$temp" -lt 85 ] && note OK "GPU $idx temperature" "$temp C" || note ATTENTION "GPU $idx temperature" "$temp C : ventilation insuffisante ?"
    [ "$persistance" = Enabled ] && note OK "GPU $idx mode persistant" "actif" || note ATTENTION "GPU $idx mode persistant" "inactif (sudo ia-optimiser)"
  done < <(nvidia-smi --query-gpu=index,name,driver_version,pcie.link.width.current,pcie.link.width.max,pcie.link.gen.max,temperature.gpu,persistence_mode --format=csv,noheader)
  if [ -n "${VLLM_IMAGE:-}" ] && command -v docker >/dev/null; then
    VUES=$(timeout 120 docker run --rm --gpus all --entrypoint nvidia-smi "$VLLM_IMAGE" -L 2>/dev/null | grep -c '^GPU')
    [ "$VUES" -ge "$ATTENDUES" ] && note OK "Cartes vues par Docker" "$VUES" \
      || note ECHEC "Cartes vues par Docker" "$VUES (NVIDIA Container Toolkit mal configure ?)"
  fi
fi

# ------------------------------------------------------------------ vLLM
MOTEUR=${VLLM_MOTEUR:-vllm}; NOM_MOTEUR=vLLM; [ "$MOTEUR" = sglang ] && NOM_MOTEUR=SGLang
section "Moteur d'inference ($NOM_MOTEUR)"
if [ "$ATTENDRE" = 1 ]; then
  echo "  Attente du chargement du modele (45 min au plus)..."
  for _ in $(seq 1 180); do curl -sf -m 5 "$VLLM/health" >/dev/null && break; sleep 15; done
fi
systemctl is-active -q vllm && note OK "Service vllm" "actif" || note ECHEC "Service vllm" "$(systemctl is-active vllm 2>/dev/null) (journalctl -u vllm)"
if curl -sf -m 5 "$VLLM/health" >/dev/null; then
  ROUTE_VERSION=/version; [ "$MOTEUR" = sglang ] && ROUTE_VERSION=/get_server_info
  note OK "$NOM_MOTEUR pret" "$(curl -s -m 5 "$VLLM$ROUTE_VERSION" | python3 -c 'import json,sys; print("version " + json.load(sys.stdin).get("version", "?"))' 2>/dev/null)"
  SERVI=$(curl -s -m 5 "$VLLM/v1/models" | python3 -c 'import json,sys; m=json.load(sys.stdin)["data"][0]; print(m.get("root") or m["id"], m.get("max_model_len"))' 2>/dev/null)
  # SGLang annonce le modele sous son nom de service (« local ») : le depot est celui de la configuration
  [ "${SERVI%% *}" = local ] && SERVI="${VLLM_MODELE:-?} ${SERVI#* }"
  if [ "${SERVI%% *}" = "${VLLM_MODELE:-}" ]; then note OK "Modele servi" "$SERVI tokens de contexte"
  else note ATTENTION "Modele servi" "$SERVI (configure : ${VLLM_MODELE:-?})"; fi
  SORTIE=$(curl -s -m 120 -w '\n%{time_total}' "$VLLM/v1/chat/completions" -H 'Content-Type: application/json' \
    -d '{"model":"local","max_tokens":20,"messages":[{"role":"user","content":"Reponds uniquement par le mot OK."}],"chat_template_kwargs":{"enable_thinking":false}}')
  DUREE=${SORTIE##*$'\n'}
  REPONSE=$(printf '%s' "${SORTIE%$'\n'*}" | python3 -c 'import json,sys; print(json.load(sys.stdin)["choices"][0]["message"]["content"].strip()[:40])' 2>/dev/null)
  if [ -n "$REPONSE" ]; then note OK "Reponse complete" "« $REPONSE » en $DUREE s"
  else note ECHEC "Reponse complete" "aucune reponse"; fi
  PREMIER=$(curl -sN -m 60 -o /dev/null -w '%{time_starttransfer}' "$VLLM/v1/chat/completions" -H 'Content-Type: application/json' \
    -d '{"model":"local","stream":true,"max_tokens":30,"messages":[{"role":"user","content":"Bonjour"}],"chat_template_kwargs":{"enable_thinking":false}}' 2>/dev/null)
  [ -n "$PREMIER" ] && [ "$PREMIER" != 0.000000 ] && note OK "Streaming" "premier morceau en ${PREMIER%????} s" || note ECHEC "Streaming" "pas de flux"
  if [ "$RAPIDE" = 0 ] && [ -x "$BIN/ia" ]; then
    echo "  Mesure des performances..."
    BENCH=$("$BIN/ia" bench 2>&1)
    UN=$(echo "$BENCH" | sed -n 's/.*1 requete.* \([0-9.]*\) tokens\/s.*/\1/p')
    PAR=$(echo "$BENCH" | sed -n 's/.*en parallele : *\([0-9.]*\) tokens\/s.*/\1/p')
    [ -n "$UN" ] && note OK "Performances" "$UN tokens/s (1 requete), $PAR tokens/s (16 en parallele)" \
      || note ATTENTION "Performances" "mesure impossible"
  fi
else
  note ECHEC "$NOM_MOTEUR pret" "ne repond pas sur $VLLM (chargement en cours ? journalctl -u vllm -f)"
fi

# ------------------------------------------------------------------ routeur et services annexes
section "Routeur, second modele, documents, voix"
SANTE=$(curl -s -m 20 http://127.0.0.1:8100/sante 2>/dev/null)
if [ -z "$SANTE" ]; then
  note ECHEC "Routeur local" "ne repond pas (systemctl status ia-routeur) : API distante et Open WebUI sans modele"
else
  note OK "Routeur local" "127.0.0.1:8100"
  for s in "second:Second modele" "embeddings:Embeddings" "reranker:Reranker" "voix:Voix"; do
    e=$(python3 -c 'import json,sys; print(json.loads(sys.argv[1]).get(sys.argv[2], "?"))' "$SANTE" "${s%%:*}" 2>/dev/null)
    case "$e" in
      ok) note OK "${s#*:}" "pret" ;;
      desactive) note INFO "${s#*:}" "desactive" ;;
      *) note ATTENTION "${s#*:}" "$e (premier demarrage : telechargement en cours ?)" ;;
    esac
  done
  if [ "$(python3 -c 'import json,sys; print(json.loads(sys.argv[1]).get("embeddings"))' "$SANTE")" = ok ]; then
    DIM=$(curl -s -m 60 http://127.0.0.1:8100/v1/embeddings -H 'Content-Type: application/json' -d '{"input":"essai"}' \
      | python3 -c 'import json,sys; print(len(json.load(sys.stdin)["data"][0]["embedding"]))' 2>/dev/null)
    [ -n "$DIM" ] && note OK "Embeddings : essai" "vecteur de $DIM dimensions" || note ECHEC "Embeddings : essai" "pas de reponse valide"
  fi
fi

if [ -x "$BIN/ia-services" ]; then
  SV=$("$BIN/ia-services" etat --json 2>/dev/null)
  for s in "docling:Lecture (Docling)" "recherche_web:Recherche web" "code:Bac a sable du code"; do
    voulu=$(python3 -c 'import json,sys; print(json.loads(sys.argv[1]).get(sys.argv[2], "?"))' "$SV" "${s%%:*}" 2>/dev/null)
    e=$(python3 -c 'import json,sys; d=json.loads(sys.argv[1]); print(d.get({"recherche_web": "recherche_service"}.get(sys.argv[2], sys.argv[2] + "_service"), "?"))' "$SV" "${s%%:*}" 2>/dev/null)
    if [ "$voulu" != oui ]; then note INFO "${s#*:}" "desactive"
    elif [ "$e" = pret ]; then note OK "${s#*:}" "pret"
    else note ATTENTION "${s#*:}" "$e (sudo ia-services appliquer)"; fi
  done
  RG=$(python3 -c 'import json,sys; d=json.loads(sys.argv[1]); print(d.get("rag"), d.get("rag_gpu"), d.get("embeddings_materiel"), d.get("reranker_materiel"))' "$SV" 2>/dev/null)
  case "$RG" in
    "oui oui graphique graphique") note OK "Documents sur les cartes graphiques" "embeddings et reranker sur les cartes" ;;
    "oui oui "*) note ATTENTION "Documents sur les cartes graphiques" "services sur le processeur ($RG ; docker logs ia-embeddings)" ;;
  esac
  if [ "$(python3 -c 'import json,sys; print(json.loads(sys.argv[1]).get("code"))' "$SV" 2>/dev/null)" = oui ]; then
    nft list table inet ia_bac_a_sable >/dev/null 2>&1 && note OK "Isolement du bac a sable" "regles nftables en place" \
      || note ECHEC "Isolement du bac a sable" "regles absentes (sudo ia-services pare-feu)"
  fi
fi
if [ "${IA_VPN:-non}" = oui ]; then
  ip link show wg-ia >/dev/null 2>&1 && note OK "VPN" "actif ($IA_VPN_ADRESSE, UDP $IA_VPN_PORT)" \
    || note ECHEC "VPN" "active mais interface absente (journalctl -u wg-quick@wg-ia)"
fi
if grep -q '^IA_CONSOLE_TOTP="..*"' "$ETC/console.conf" 2>/dev/null; then note OK "Double authentification" "active"
else note INFO "Double authentification" "desactivee (console, Securite & alertes)"; fi
if grep -q '^IA_SAUV_AUTO="oui"' "$ETC/sauvegarde-auto.conf" 2>/dev/null; then
  SA=$(python3 -c 'import json; e=json.load(open("/var/lib/ia/sauvegarde-auto.json")); print(("OK" if e.get("ok") else "ATTENTION") + "\t" + e.get("derniere", "?") + " : " + e.get("message", "")[:120])' 2>/dev/null)
  if [ -n "$SA" ]; then note "${SA%%$'\t'*}" "Sauvegarde automatique" "${SA#*$'\t'}"
  else note INFO "Sauvegarde automatique" "active, pas encore lancee"; fi
fi

# ------------------------------------------------------------------ services
section "Services"
PORT_CONSOLE=${IA_CONSOLE_PORT:-8443}
CODE=$(http_code "https://127.0.0.1:$PORT_CONSOLE/" 10 -k)
[ "$CODE" = 200 ] && note OK "Console web" "https://<machine>:$PORT_CONSOLE" || note ECHEC "Console web" "code HTTP $CODE (systemctl status ia-console)"
if [ "${IA_API:-oui}" = oui ]; then
  PORT_API=${IA_API_PORT:-443}
  systemctl is-active -q nginx && note OK "Passerelle nginx" "active" || note ECHEC "Passerelle nginx" "inactive"
  SANS=$(http_code "https://127.0.0.1:$PORT_API/v1/models" 10 --cacert "$ETC/console.crt" --resolve "$(hostname):$PORT_API:127.0.0.1")
  [ "$SANS" = 401 ] && note OK "API : refus sans cle" "401" || note ECHEC "API : refus sans cle" "code $SANS (401 attendu)"
  NOM_CLE="recette-$(date +%s)"
  CLE=$("$BIN/ia-api" cle-creer "$NOM_CLE" 2>/dev/null | tail -1)
  if [ -n "$CLE" ]; then
    # Appel par le nom de la machine, avec verification du certificat comme le ferait un client
    AVEC=$(http_code "https://$(hostname):$PORT_API/v1/models" 10 --cacert "$ETC/console.crt" --resolve "$(hostname):$PORT_API:127.0.0.1" -H "Authorization: Bearer $CLE")
    [ "$AVEC" = 200 ] && note OK "API : acces avec cle" "200, certificat valide" || note ECHEC "API : acces avec cle" "code $AVEC"
    "$BIN/ia-api" cle-supprimer "$NOM_CLE" >/dev/null 2>&1
  else
    note ECHEC "API : acces avec cle" "creation d'une cle de test impossible"
  fi
else
  note INFO "API distante" "desactivee"
fi
if [ "${IA_WEBUI:-oui}" = oui ]; then
  CODE=$(http_code "http://127.0.0.1:3000/" 10)
  case "$CODE" in 200|30*) note OK "Open WebUI" "http://<machine>:3000" ;; *) note ECHEC "Open WebUI" "code HTTP $CODE (docker ps)" ;; esac
fi
if [ "${IA_PAREFEU:-non}" = oui ]; then
  if [ -x "$BIN/ia-parefeu" ] && nft list table inet ia_station >/dev/null 2>&1; then
    note OK "Pare-feu" "actif, reseaux autorises : ${IA_PAREFEU_RESEAUX:-local}"
    # vLLM ne doit jamais etre joignable depuis le reseau, seulement par la passerelle
    IP_RESEAU=$(hostname -I 2>/dev/null | awk '{print $1}')
    if [ -n "$IP_RESEAU" ]; then
      C8000=$(http_code "http://$IP_RESEAU:8000/health" 3)
      [ "$C8000" = 000 ] && note OK "vLLM ferme au reseau" "port 8000 injoignable par $IP_RESEAU" \
        || note ECHEC "vLLM ferme au reseau" "port 8000 joignable par $IP_RESEAU (code $C8000)"
    fi
  else
    note ECHEC "Pare-feu" "inactif alors qu'il est demande (sudo ia-parefeu appliquer)"
  fi
else
  note ATTENTION "Pare-feu" "desactive : tous les ports en ecoute sont accessibles"
fi
if [ -x "$BIN/ia-alertes" ]; then
  CANAUX=$("$BIN/ia-alertes" etat 2>/dev/null | python3 -c 'import json,sys; print(", ".join(json.load(sys.stdin)["canaux"]))' 2>/dev/null)
  [ -n "$CANAUX" ] && note OK "Alertes" "canaux : $CANAUX" \
    || note ATTENTION "Alertes" "aucun canal : vous ne serez pas prevenu d'une panne (console, onglet Securite & alertes)"
fi
if [ "${IA_STATS:-non}" = oui ]; then
  CG=$(http_code "https://127.0.0.1:3001/api/health" 10 -k)
  [ "$CG" = 200 ] && note OK "Statistiques (Grafana)" "https://<machine>:3001" || note ECHEC "Statistiques (Grafana)" "code HTTP $CG (sudo ia-stats appliquer)"
  # Le second moteur (port 8001) n'est attendu que si « deux modeles » est actif
  CIBLES=$(curl -s -m 10 "http://127.0.0.1:9090/api/v1/targets" 2>/dev/null | python3 -c '
import json, sys
t = json.load(sys.stdin)["data"]["activeTargets"]
deux = sys.argv[1] == "oui"
t = [x for x in t if deux or not x["labels"].get("instance", "").endswith(":8001")]
print(" ".join(x["labels"]["job"] + ":" + x["health"] for x in t))' "${IA_DEUX_MODELES:-non}" 2>/dev/null)
  case "$CIBLES" in
    "") note ECHEC "Statistiques (Prometheus)" "injoignable (docker logs ia-prometheus)" ;;
    *down*|*unknown*) note ATTENTION "Statistiques (Prometheus)" "sources : $CIBLES" ;;
    *) note OK "Statistiques (Prometheus)" "sources : $CIBLES" ;;
  esac
fi
if [ -x "$BIN/ia-ssh" ]; then
  if [ -f /etc/ssh/sshd_config.d/10-ia-station.conf ]; then
    [ "${IA_SSH_CLES_SEULEMENT:-non}" = oui ] && note OK "SSH" "protege, connexion par cle uniquement" \
      || note INFO "SSH" "protege (root interdit, essais limites) ; mot de passe encore accepte"
  else note ATTENTION "SSH" "protection non appliquee (sudo ia-ssh appliquer)"; fi
fi
if [ -x "$BIN/ia-onduleur" ]; then
  ETAT_UPS=$("$BIN/ia-onduleur" etat 2>/dev/null | sed -n 2p)
  if grep -q '^\[onduleur\]' /etc/nut/ups.conf 2>/dev/null; then
    case "$ETAT_UPS" in *secteur*) note OK "Onduleur" "$ETAT_UPS" ;; *) note ATTENTION "Onduleur" "${ETAT_UPS:-injoignable}" ;; esac
  else note INFO "Onduleur" "aucun : une coupure de courant eteint la machine brutalement"; fi
fi
for t in ia-maj-vllm.timer ia-instantane-surveiller.timer ia-alertes.timer ia-api-verifier.timer; do
  systemctl is-active -q "$t" && note OK "Tache $t" "active" || note ATTENTION "Tache $t" "inactive"
done
if [ -x "$BIN/ia-audit" ]; then
  if "$BIN/ia-audit" >/dev/null 2>&1; then note OK "Services actifs" "conformes (ia-audit)"
  else note ATTENTION "Services actifs" "$("$BIN/ia-audit" 2>/dev/null | grep -c 'A VERIFIER') element(s) a verifier (sudo ia-audit)"; fi
fi
UTIL=${IA_UTILISATEUR:-root}; MAISON=$(getent passwd "$UTIL" | cut -d: -f6)
grep -q '^ANTHROPIC_API_KEY=' "$MAISON/.config/ia/ia.conf" 2>/dev/null && note INFO "Cloud (Claude)" "cle configuree" \
  || note INFO "Cloud (Claude)" "pas de cle : le local repond seul"

# ------------------------------------------------------------------ bilan
OK=$(grep -c '^OK' "$RESULTATS"); ATT=$(grep -c '^ATTENTION' "$RESULTATS"); ECH=$(grep -c '^ECHEC' "$RESULTATS")
BILAN="$OK OK, $ATT attention, $ECH echec(s)"
printf '\n== Bilan : %s\n' "$BILAN"
DATE=$(date '+%F %H:%M')
python3 - "$RESULTATS" "$DATE" "$OK" "$ATT" "$ECH" > "$DOSSIER/derniere.json" <<'PY'
import json, sys
fichier, date, ok, att, ech = sys.argv[1:6]
lignes = [dict(zip(("statut", "verification", "detail"), l.rstrip("\n").split("\t", 2))) for l in open(fichier, encoding="utf-8") if l.strip()]
print(json.dumps({"date": date, "ok": int(ok), "attention": int(att), "echec": int(ech), "lignes": lignes}, ensure_ascii=False))
PY
{ echo "Recette du $DATE : $BILAN"; cut -f1-3 "$RESULTATS" | tr '\t' '|'; } > "$DOSSIER/derniere.txt"
cp "$DOSSIER/derniere.txt" "$DOSSIER/recette-$(date +%Y%m%d-%H%M).txt"
if [ "$BANNIERE" = 1 ]; then
  mkdir -p /etc/issue.d
  if [ "$ECH" = 0 ]; then ETAT="prete. Recette : $BILAN"; else ETAT="recette : $BILAN (detail : sudo ia-recette)"; fi
  printf '%s\n' "IA-Station : $ETAT" "Console d'administration : https://\\4:${PORT_CONSOLE}" "" > /etc/issue.d/ia-station.issue
fi
[ "$ECH" = 0 ]
