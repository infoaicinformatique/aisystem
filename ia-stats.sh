#!/usr/bin/env bash
# Statistiques d'IA-Station : Grafana (tableaux de bord) + Prometheus (historique des mesures).
#
#   ia-stats appliquer      installe ou met en conformite selon /etc/ia/station.conf (IA_STATS)
#   ia-stats maj            telecharge les dernieres versions et recree les conteneurs (donnees conservees)
#   ia-stats certificat     reprend le certificat HTTPS de la machine (apres « ia-api certificat »)
#   ia-stats mot-de-passe   nouveau mot de passe pour le compte « admin » de Grafana
#   ia-stats etat [--json]  conteneurs, adresse, mot de passe
#
# Grafana : https://<machine>:3001 (compte admin, mot de passe dans la console ou ci-dessus).
# Sources : vLLM (son point /metrics), node-exporter (processeur, memoire, disque, reseau) et
# ia-metriques (cartes graphiques, alertes, point de retour, mesures). Seul Grafana est joignable
# depuis le reseau (et le pare-feu le reserve aux reseaux autorises) ; Prometheus et les
# exportateurs n'ecoutent que sur la boucle locale. Historique : 90 jours, 5 Go au plus.
set -euo pipefail
ETC=${IA_ETC:-/etc/ia}
DOSSIER=$ETC/stats
DONNEES=${IA_STATS_DONNEES:-/opt/ia}
SOURCES=${IA_STATS_SOURCES:-/opt/ia-station}
PORT=3001
GRAFANA=grafana/grafana-oss:latest
PROMETHEUS=prom/prometheus:v3
NOEUD=prom/node-exporter:v1
UID_GRAFANA=472 UID_PROMETHEUS=65534

[ "$(id -u)" = 0 ] || { echo "Lancez avec sudo." >&2; exit 1; }
umask 022   # Prometheus et Grafana tournent sous leur propre compte : configuration lisible par tous
# shellcheck source=/dev/null
[ -f "$ETC/station.conf" ] && . "$ETC/station.conf"
IA_STATS=${IA_STATS:-oui}

mot_de_passe() { cat "$DOSSIER/grafana-admin" 2>/dev/null; }

configurer() {
  mkdir -p "$DOSSIER/provisioning/datasources" "$DOSSIER/provisioning/dashboards" "$DOSSIER/provisioning/plugins" \
           "$DOSSIER/provisioning/alerting" "$DOSSIER/tableaux" "$DOSSIER/tls" \
           "$DONNEES/grafana" "$DONNEES/prometheus"
  chown "$UID_GRAFANA" "$DONNEES/grafana"; chown "$UID_PROMETHEUS" "$DONNEES/prometheus"
  chmod 755 "$DOSSIER" "$DOSSIER/tls"
  if [ ! -s "$DOSSIER/grafana-admin" ]; then
    (umask 077; head -c 18 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 20 > "$DOSSIER/grafana-admin")
  fi
  chown "$UID_GRAFANA" "$DOSSIER/grafana-admin"; chmod 400 "$DOSSIER/grafana-admin"
  certificat_copie

  cat > "$DOSSIER/prometheus.yml" <<'EOF'
# IA-Station (genere par ia-stats)
global:
  scrape_interval: 15s
  evaluation_interval: 15s
scrape_configs:
  - job_name: vllm
    static_configs: [{targets: ["127.0.0.1:8000", "127.0.0.1:8001"]}]
  - job_name: routeur
    static_configs: [{targets: ["127.0.0.1:8100"]}]
  - job_name: systeme
    static_configs: [{targets: ["127.0.0.1:9100"]}]
  - job_name: ia-station
    static_configs: [{targets: ["127.0.0.1:9835"]}]
  - job_name: studio
    static_configs: [{targets: ["127.0.0.1:8090"]}]
EOF
  cat > "$DOSSIER/provisioning/datasources/ia-station.yaml" <<'EOF'
apiVersion: 1
datasources:
  - name: Prometheus
    uid: prometheus
    type: prometheus
    access: proxy
    url: http://127.0.0.1:9090
    isDefault: true
    editable: false
    jsonData: {timeInterval: 15s}
EOF
  cat > "$DOSSIER/provisioning/dashboards/ia-station.yaml" <<'EOF'
apiVersion: 1
providers:
  - name: IA-Station
    folder: IA-Station
    type: file
    allowUiUpdates: true
    options: {path: /etc/grafana/tableaux-ia}
EOF
  install -m 644 "$SOURCES/ia-grafana-tableau.json" "$DOSSIER/tableaux/ia-station.json"
}

certificat_copie() { # Grafana tourne sous son propre utilisateur : copie lisible par lui seul
  mkdir -p "$DOSSIER/tls"
  install -m 400 -o "$UID_GRAFANA" "$ETC/console.crt" "$DOSSIER/tls/ia-station.crt"
  install -m 400 -o "$UID_GRAFANA" "$ETC/console.key" "$DOSSIER/tls/ia-station.key"
}

lancer() {
  local image
  for image in "$GRAFANA" "$PROMETHEUS" "$NOEUD"; do
    docker image inspect "$image" >/dev/null 2>&1 || docker pull -q "$image" >/dev/null
  done
  docker rm -f ia-prometheus ia-grafana ia-noeud >/dev/null 2>&1 || true
  local montage
  # « rslave » : voir aussi les disques montes apres le demarrage (impossible si / n'est pas partage)
  for montage in ro,rslave ro; do
    docker rm -f ia-noeud >/dev/null 2>&1 || true
    docker run -d --name ia-noeud --network host --pid host --restart unless-stopped \
      -v "/:/host:$montage" "$NOEUD" --path.rootfs=/host --web.listen-address=127.0.0.1:9100 \
      --collector.filesystem.mount-points-exclude='^/(dev|proc|run|sys|var/lib/docker/.+|host/.+)($|/)' >/dev/null 2>&1 && break
  done
  # Lisibles par les comptes de Prometheus et de Grafana (une installation ancienne a pu les creer en 600)
  chmod 644 "$DOSSIER/prometheus.yml"; chmod -R a+rX "$DOSSIER/provisioning" "$DOSSIER/tableaux"
  docker run -d --name ia-prometheus --network host --restart unless-stopped \
    -v "$DOSSIER/prometheus.yml:/etc/prometheus/prometheus.yml:ro" -v "$DONNEES/prometheus:/prometheus" \
    "$PROMETHEUS" --config.file=/etc/prometheus/prometheus.yml --storage.tsdb.path=/prometheus \
    --storage.tsdb.retention.time=90d --storage.tsdb.retention.size=5GB --web.listen-address=127.0.0.1:9090 >/dev/null
  docker run -d --name ia-grafana --network host --restart unless-stopped \
    -v "$DONNEES/grafana:/var/lib/grafana" \
    -v "$DOSSIER/provisioning:/etc/grafana/provisioning:ro" -v "$DOSSIER/tableaux:/etc/grafana/tableaux-ia:ro" \
    -v "$DOSSIER/tls:/etc/grafana/tls:ro" -v "$DOSSIER/grafana-admin:/etc/grafana/admin:ro" \
    -e GF_SERVER_HTTP_PORT=$PORT -e GF_SERVER_PROTOCOL=https \
    -e GF_SERVER_CERT_FILE=/etc/grafana/tls/ia-station.crt -e GF_SERVER_CERT_KEY=/etc/grafana/tls/ia-station.key \
    -e GF_SECURITY_ADMIN_USER=admin -e GF_SECURITY_ADMIN_PASSWORD__FILE=/etc/grafana/admin \
    -e GF_SECURITY_COOKIE_SECURE=true -e GF_USERS_ALLOW_SIGN_UP=false -e GF_AUTH_ANONYMOUS_ENABLED=false \
    -e GF_USERS_DEFAULT_LANGUAGE=fr-FR \
    -e GF_DASHBOARDS_DEFAULT_HOME_DASHBOARD_PATH=/etc/grafana/tableaux-ia/ia-station.json \
    -e GF_ANALYTICS_REPORTING_ENABLED=false -e GF_ANALYTICS_CHECK_FOR_UPDATES=false \
    -e GF_ANALYTICS_CHECK_FOR_PLUGIN_UPDATES=false -e GF_NEWS_NEWS_FEED_ENABLED=false \
    -e GF_PLUGINS_PREINSTALL_DISABLED=true -e GF_LOG_LEVEL=warn \
    "$GRAFANA" >/dev/null
}

parefeu() { # le port de Grafana s'ouvre ou se ferme avec les statistiques
  local bin=${IA_BIN:-/usr/local/bin}
  if [ -x "$bin/ia-parefeu" ] && [ "${IA_PAREFEU:-non}" = oui ]; then "$bin/ia-parefeu" appliquer --force >/dev/null || true; fi
}

arreter() { docker rm -f ia-prometheus ia-grafana ia-noeud >/dev/null 2>&1 || true; }

attendre_grafana() {
  local _i
  for _i in $(seq 1 60); do
    curl -sk -o /dev/null -m 3 "https://127.0.0.1:$PORT/api/health" && return 0
    sleep 2
  done
  return 1
}

appliquer() {
  if [ "$IA_STATS" != oui ]; then
    arreter; systemctl disable --now ia-metriques.service >/dev/null 2>&1 || true; parefeu
    echo "Statistiques desactivees (l'historique est conserve dans $DONNEES/prometheus)."; return
  fi
  command -v docker >/dev/null || { echo "Docker absent." >&2; exit 1; }
  configurer
  systemctl enable --now ia-metriques.service >/dev/null 2>&1 || true
  lancer
  parefeu
  if attendre_grafana; then echo "Statistiques actives : https://<machine>:$PORT (compte admin)."
  else echo "Grafana ne repond pas encore (docker logs ia-grafana)." >&2; exit 1; fi
}

case "${1:-}" in
  appliquer) appliquer ;;
  maj)
    [ "$IA_STATS" = oui ] || { echo "Statistiques desactivees."; exit 0; }
    docker pull -q "$GRAFANA" >/dev/null; docker pull -q "$PROMETHEUS" >/dev/null; docker pull -q "$NOEUD" >/dev/null
    configurer; lancer; attendre_grafana || true
    docker image prune -f >/dev/null 2>&1 || true
    echo "Statistiques a jour (historique et tableaux conserves)." ;;
  certificat)
    [ "$IA_STATS" = oui ] || exit 0
    certificat_copie; docker restart ia-grafana >/dev/null 2>&1 || true ;;
  mot-de-passe)
    [ "$IA_STATS" = oui ] || { echo "Statistiques desactivees." >&2; exit 1; }
    rm -f "$DOSSIER/grafana-admin"; configurer
    docker exec ia-grafana grafana cli --homepath /usr/share/grafana admin reset-admin-password "$(mot_de_passe)" >/dev/null
    echo "Nouveau mot de passe de Grafana (compte admin) : $(mot_de_passe)" ;;
  etat)
    etat_c() { local e; e=$(docker inspect -f '{{.State.Status}}' "$1" 2>/dev/null | head -1) || true; echo "${e:-absent}"; }
    if [ "${2:-}" = --json ]; then
      printf '{"active": %s, "port": %s, "grafana": "%s", "prometheus": "%s", "systeme": "%s", "metriques": "%s", "mot_de_passe": "%s"}\n' \
        "$( [ "$IA_STATS" = oui ] && echo true || echo false)" "$PORT" "$(etat_c ia-grafana)" "$(etat_c ia-prometheus)" \
        "$(etat_c ia-noeud)" "$(systemctl is-active ia-metriques.service 2>/dev/null || true)" "$(mot_de_passe)"
    else
      echo "Statistiques : $IA_STATS. Grafana : $(etat_c ia-grafana), Prometheus : $(etat_c ia-prometheus), systeme : $(etat_c ia-noeud), cartes : $(systemctl is-active ia-metriques.service 2>/dev/null || true)"
      echo "Adresse : https://<machine>:$PORT   compte : admin   mot de passe : $(mot_de_passe)"
    fi ;;
  *) sed -n '2,15p' "$0"; exit 1 ;;
esac
