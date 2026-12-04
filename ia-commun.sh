# Fonctions partagees par les scripts d'IA-Station (ce fichier est « source », pas execute).
# shellcheck shell=bash
CONF=${IA_VLLM_CONF:-/etc/ia/vllm.conf}
VLLM_URL=${IA_VLLM:-http://127.0.0.1:8000}

journal() { echo "$(date '+%F %T') $*"; }

# fixer CLE VALEUR [fichier] : remplace ou ajoute la ligne CLE="VALEUR"
fixer() {
  local fichier=${3:-$CONF} tmp
  tmp=$(mktemp)
  awk -v k="$1" -v v="$2" 'BEGIN{f=0} $0 ~ "^"k"=" {print k"=\""v"\""; f=1; next} {print} END{if(!f) print k"=\""v"\""}' \
    "$fichier" > "$tmp" && cat "$tmp" > "$fichier" && rm -f "$tmp"
}

# Attend que vLLM ait charge le modele ; echoue vite si le conteneur plante en boucle.
attendre_pret() {
  local limite=$(( $(date +%s) + ${1:-1800} )) depart redemarrages
  depart=$(systemctl show -p NRestarts --value vllm 2>/dev/null || echo 0)
  while [ "$(date +%s)" -lt "$limite" ]; do
    curl -sf -m 5 "$VLLM_URL/health" >/dev/null && return 0
    redemarrages=$(systemctl show -p NRestarts --value vllm 2>/dev/null || echo 0)
    if [ $((redemarrages - depart)) -ge 2 ]; then journal "vLLM plante au demarrage"; return 1; fi
    sleep "${IA_PAUSE:-15}"
  done
  journal "vLLM n'est pas pret apres ${1:-1800} s"; return 1
}

# Question test : le modele doit produire du texte.
tester() {
  curl -sf -m 120 "$VLLM_URL/v1/chat/completions" -H 'Content-Type: application/json' \
    -d '{"model":"local","max_tokens":10,"messages":[{"role":"user","content":"Reponds juste : OK"}],
         "chat_template_kwargs":{"enable_thinking":false}}' \
    | jq -e '(.choices[0].message.content // "") | length > 0' >/dev/null
}

# Redemarre vLLM et verifie qu'il charge le modele puis repond.
redemarrer_et_verifier() {
  systemctl restart vllm
  attendre_pret "${IA_DELAI_CHARGEMENT:-1800}" && tester
}

# Controle d'une version du moteur : debit (1 flux, 8 en parallele) et justesse (questions a reponse connue).
# Ecrit une ligne JSON : {"un_flux": tokens/s, "paralleles": tokens/s, "justes": n, "questions": n}
controle_moteur() {
  python3 - "$VLLM_URL" "${IA_CONTROLE_TOKENS:-200}" <<'PY'
import json, re, sys, threading, time, urllib.request
url, n = sys.argv[1] + "/v1/chat/completions", int(sys.argv[2])
def appel(question, max_tokens, ignore_eos=False):
    corps = {"model": "local", "max_tokens": max_tokens, "temperature": 0, "messages": [{"role": "user", "content": question}],
             "chat_template_kwargs": {"enable_thinking": False}}
    if ignore_eos:
        corps.update(ignore_eos=True, min_tokens=max_tokens)
    req = urllib.request.Request(url, json.dumps(corps).encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=300) as r:
        d = json.load(r)
    return d["choices"][0]["message"].get("content") or "", d.get("usage", {}).get("completion_tokens", 0)
TEXTE = "Raconte en détail l'histoire de la navigation à voile, du Moyen Âge à nos jours."
res = {"un_flux": 0.0, "paralleles": 0.0, "justes": 0, "questions": 0}
try:
    appel("Bonjour", 5)   # mise en route
    for _ in range(2):
        t = time.time(); _, k = appel(TEXTE, n, True)
        res["un_flux"] = max(res["un_flux"], round(k / (time.time() - t), 1))
    total, verrou = [0], threading.Lock()
    def un():
        _, k = appel(TEXTE, n, True)
        with verrou:
            total[0] += k
    t = time.time(); fils = [threading.Thread(target=un) for _ in range(8)]
    [f.start() for f in fils]; [f.join() for f in fils]
    res["paralleles"] = round(total[0] / (time.time() - t), 1)
except Exception as e:
    res["erreur"] = str(e)[:200]
QUESTIONS = [("Combien font 17 fois 23 ? Réponds seulement par le nombre.", r"\b391\b"),
             ("Quelle est la capitale de l'Australie ? Réponds en un mot.", r"(?i)canberra"),
             ('Donne uniquement ce JSON, sans texte autour : {"ville": "Lyon", "habitants": 522000}', r'"ville"\s*:\s*"Lyon"')]
for q, attendu in QUESTIONS:
    res["questions"] += 1
    try:
        if re.search(attendu, appel(q, 60)[0]):
            res["justes"] += 1
    except Exception:
        pass
print(json.dumps(res))
PY
}

# Compare deux controles (avant, apres) ; tolerance en % (defaut 10). Ecrit la raison si la nouvelle
# version est moins bonne et renvoie 1 ; renvoie 0 si elle est au moins aussi bonne (ou si l'ancienne
# n'a pas pu etre mesuree).
comparer_controles() {
  python3 - "$1" "$2" "${3:-10}" <<'PY'
import json, sys
try:
    avant, apres, tol = json.loads(sys.argv[1]), json.loads(sys.argv[2]), float(sys.argv[3])
except ValueError:
    sys.exit(0)
raisons = []
if apres.get("justes", 0) < avant.get("justes", 0):
    raisons.append(f"réponses justes {apres.get('justes')}/{apres.get('questions')} contre {avant.get('justes')}/{avant.get('questions')}")
for cle, nom in (("un_flux", "1 flux"), ("paralleles", "8 en parallèle")):
    a, b = avant.get(cle) or 0, apres.get(cle) or 0
    if a > 0 and b < a * (1 - tol / 100):
        raisons.append(f"{nom} : {b:.0f} tokens/s contre {a:.0f} ({(b - a) / a * 100:+.0f} %)")
if raisons:
    print("; ".join(raisons)); sys.exit(1)
PY
}

# resume_controle JSON -> « 1 flux 95 t/s, 8 en parallèle 610 t/s, 3/3 réponses justes »
resume_controle() {
  python3 - "$1" <<'PY'
import json, sys
try:
    d = json.loads(sys.argv[1])
except ValueError:
    sys.exit()
print(f"1 flux {d.get('un_flux', 0):.0f} t/s, 8 en parallèle {d.get('paralleles', 0):.0f} t/s, "
      f"{d.get('justes', 0)}/{d.get('questions', 0)} réponses justes" + (" (moteur injoignable)" if d.get("erreur") else ""))
PY
}

# Une seule operation longue a la fois sur le moteur (reglage automatique, comparaison,
# mise a jour de vLLM) : verrou_moteur echoue si une autre est en cours.
VERROU_MOTEUR=${IA_VERROU_MOTEUR:-/run/lock/ia-moteur.lock}
verrou_moteur() {
  exec 9>"$VERROU_MOTEUR"
  flock -n 9
}

# Previent les webhooks abonnes (ia-webhooks rend la main tout de suite ; jamais bloquant)
# webhook EVENEMENT TITRE [TEXTE] [GRAVITE]
webhook() {
  local outil=${IA_WEBHOOKS:-/usr/local/bin/ia-webhooks}
  [ -x "$outil" ] || return 0
  "$outil" emettre "$1" "$2" "${3:-}" --gravite "${4:-info}" >/dev/null 2>&1 || true
}
