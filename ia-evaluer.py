#!/usr/bin/env python3
"""Evaluation de la qualite des reponses du modele local, en francais (pas seulement sa vitesse).

  ia-evaluer                 lance la serie de questions sur le modele en service (2 a 10 minutes)
  ia-evaluer --reflexion     idem, avec le mode reflexion des modeles qui l'ont (plus lent)
  ia-evaluer --historique    resultats precedents (--json pour la console)

Une trentaine de questions types, corrigees automatiquement, dans sept domaines :
  faits         connaissances generales simples
  calcul        arithmetique et raisonnement chiffre (TVA, pourcentages, dates)
  consignes     respect exact du format demande (un mot, OUI/NON, nombre de puces, longueur)
  extraction    lire un texte et rendre un JSON exact (facture, courriel, rendez-vous)
  outils        appels de fonctions au format OpenAI (agents, n8n)
  code          fonctions Python verifiees par des tests, executees dans le bac a sable isole
  document      retrouver une information precise dans un long texte (environ 6 000 tokens)
Chaque evaluation est gardee avec la configuration du moment (modele, moteur, quantification,
decodage speculatif) : comparez les modeles et verifiez qu'un modele 4 bits ou une mise a jour
ne degrade rien. Resultats : /var/lib/ia/evaluations (console, onglet Modele & inference).
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.request

ETC = os.environ.get("IA_ETC", "/etc/ia")
ETAT = os.environ.get("IA_ETAT_DIR", "/var/lib/ia")
DOSSIER = f"{ETAT}/evaluations"
URL = os.environ.get("IA_VLLM", "http://127.0.0.1:8000")
ROUTEUR = os.environ.get("IA_ROUTEUR", "http://127.0.0.1:8100")


def url_questions():
    """Mode bascule (deux modeles, un seul eveille) : par le routeur, qui reveille le modele « local »."""
    try:
        with open(f"{ETC}/station.conf", encoding="utf-8") as f:
            if 'IA_DEUX_MODELES_MODE="veille"' in f.read():
                return ROUTEUR
    except OSError:
        pass
    return URL
BAC = os.environ.get("IA_BAC_A_SABLE", "ia-code")
OUVREUR = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # tout est local

DOMAINES = {"faits": "Faits", "calcul": "Calcul", "consignes": "Consignes", "extraction": "Extraction",
            "outils": "Appels d'outils", "code": "Code", "document": "Long document"}


# ================================================================ correcteurs

def norm(t):
    t = (t or "").strip().lower()
    for a, b in (("é", "e"), ("è", "e"), ("ê", "e"), ("à", "a"), ("ç", "c"), ("ô", "o"), ("î", "i"), ("û", "u"), (" ", " "), ("\xa0", " ")):
        t = t.replace(a, b)
    return t


def contient(*mots):
    return lambda r: all(norm(m) in norm(r) for m in mots)


def nombre(attendu, tol=0.01):
    def f(r):
        trouves = re.findall(r"-?\d[\d  \xa0]*(?:[.,]\d+)?", r or "")
        for x in trouves:
            try:
                if abs(float(re.sub(r"[  \xa0]", "", x).replace(",", ".")) - attendu) <= tol:
                    return True
            except ValueError:
                pass
        return False
    return f


def exact(*options):
    return lambda r: norm(r).strip(" .!\"'«»") in [norm(o) for o in options]


def puces(n):
    return lambda r: len([l for l in (r or "").splitlines() if re.match(r"^\s*([-*•]|\d+[.)])\s+\S", l)]) == n


def mots_max(n):
    return lambda r: 0 < len((r or "").split()) <= n


def json_attendu(attendu):
    def f(r):
        m = re.search(r"\{.*\}", r or "", re.S)
        if not m:
            return False
        try:
            d = json.loads(m.group(0))
        except ValueError:
            return False
        for k, v in attendu.items():
            x = d.get(k)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                try:
                    if abs(float(str(x).replace(",", ".")) - v) > 0.01:
                        return False
                except (TypeError, ValueError):
                    return False
            elif norm(str(x)) != norm(str(v)):
                return False
        return True
    return f


# ================================================================ questions

def long_document():
    paragraphes = []
    sujets = ["la maintenance des serveurs", "la gestion des congés", "les achats de fournitures", "la sécurité des locaux",
              "la formation des nouveaux arrivants", "le télétravail", "la politique de déplacements", "l'archivage des documents"]
    for i in range(60):
        s = sujets[i % len(sujets)]
        paragraphes.append(f"Article {i + 1}. Concernant {s}, le comité rappelle que chaque demande doit être validée par le "
                           f"responsable du service, consignée dans le registre prévu à cet effet et conservée pendant la durée "
                           f"légale. Les exceptions sont examinées lors de la réunion mensuelle, après avis du service concerné.")
    paragraphes.insert(37, "Article spécial. Le code d'accès du local technique du deuxième étage est 4417-B ; il est changé "
                           "chaque premier lundi du trimestre par le service des moyens généraux.")
    return "\n\n".join(paragraphes)


def questions():
    q = [
        ("faits", "Quelle est la capitale de l'Australie ? Réponds en un seul mot.", contient("canberra")),
        ("faits", "Quel est le symbole chimique de l'or ? Réponds seulement par le symbole.", exact("au")),
        ("faits", "En quelle année a eu lieu la prise de la Bastille ? Réponds seulement par l'année.", nombre(1789, 0)),
        ("faits", "Combien de côtés a un hexagone ? Réponds seulement par le nombre.", nombre(6, 0)),
        ("calcul", "Un article coûte 48 € hors taxes. Avec une TVA de 20 %, quel est le prix TTC en euros ? Donne seulement le nombre.", nombre(57.6)),
        ("calcul", "Une facture de 1 250 € est réglée avec un acompte de 30 %. Combien reste-t-il à payer en euros ? Donne seulement le nombre.", nombre(875)),
        ("calcul", "Si le 1er mars 2026 est un dimanche, quel jour de la semaine est le 15 mars 2026 ? Réponds en un mot.", contient("dimanche")),
        ("calcul", "Un train part à 14 h 35 et le trajet dure 2 h 50. À quelle heure arrive-t-il ? Réponds au format HHhMM.",
         lambda r: bool(re.search(r"17\s*[h:]\s*25", r or ""))),
        ("calcul", "Pierre a 3 fois l'âge de sa fille. Dans 12 ans, il aura le double de son âge. Quel âge a Pierre aujourd'hui ? Donne seulement le nombre.", nombre(36, 0)),
        ("consignes", "Paris est-elle la capitale de la France ? Réponds uniquement par OUI ou NON, sans ponctuation.", exact("oui")),
        ("consignes", "Donne exactement trois avantages du télétravail, sous forme de liste à puces, une puce par ligne, sans introduction ni conclusion.", puces(3)),
        ("consignes", "Résume en dix mots maximum : « La réunion de lundi est reportée à jeudi 14 h en salle B, car le directeur est en déplacement. »", mots_max(10)),
        ("consignes", "Traduis en anglais, sans aucun commentaire : « Le rapport est prêt. »", lambda r: norm(r).strip(" .\"'") in ("the report is ready", "the report is ready.")),
        ("extraction", "Extrais de ce texte un JSON avec les clés \"client\", \"montant_ttc\" (nombre) et \"echeance\" (AAAA-MM-JJ), sans autre texte.\n\n"
                       "« Facture 2026-031 adressée à la société Dupont. Total TTC : 1 500,00 €. À régler au plus tard le 15 avril 2026. »",
         json_attendu({"client": "Dupont", "montant_ttc": 1500, "echeance": "2026-04-15"})),
        ("extraction", "Lis ce courriel et réponds par un JSON avec les clés \"date\" (AAAA-MM-JJ), \"heure\" (HH:MM) et \"lieu\", sans autre texte.\n\n"
                       "« Bonjour, je vous confirme notre rendez-vous le mardi 3 février 2026 à 9 h 30, dans nos bureaux de Lyon. Cordialement, Marie »",
         json_attendu({"date": "2026-02-03", "heure": "09:30", "lieu": "Lyon"})),
        ("extraction", "Donne un JSON {\"nom\": ..., \"telephone\": ..., \"ville\": ...} extrait de : « Contact : M. Bernard Martin, tél. 06 12 34 56 78, "
                       "domicilié 4 place du Marché à Nantes. » Le téléphone sans espaces. Aucun autre texte.",
         json_attendu({"telephone": "0612345678", "ville": "Nantes"})),
        ("document", None, contient("4417")),
    ]
    q[-1] = ("document", long_document() + "\n\nQuestion : quel est le code d'accès du local technique du deuxième étage ? Réponds seulement par le code.", contient("4417-b"))
    return q


OUTILS = [{"type": "function", "function": {"name": "meteo", "description": "Donne la météo d'une ville",
           "parameters": {"type": "object", "properties": {"ville": {"type": "string"}, "jours": {"type": "integer"}}, "required": ["ville"]}}},
          {"type": "function", "function": {"name": "envoyer_courriel", "description": "Envoie un courriel",
           "parameters": {"type": "object", "properties": {"destinataire": {"type": "string"}, "objet": {"type": "string"},
                                                           "texte": {"type": "string"}}, "required": ["destinataire", "objet", "texte"]}}}]
QUESTIONS_OUTILS = [
    ("Quel temps fera-t-il à Marseille ces trois prochains jours ?", "meteo", {"ville": "marseille", "jours": 3}),
    ("Envoie un courriel à compta@exemple.fr avec pour objet « Facture » pour dire que la facture est payée.", "envoyer_courriel",
     {"destinataire": "compta@exemple.fr"}),
    ("Il fait beau à Lille aujourd'hui ? Utilise l'outil adapté.", "meteo", {"ville": "lille"}),
]
QUESTIONS_CODE = [
    ("Écris une fonction Python `est_premier(n)` qui renvoie True si n est un nombre premier, False sinon. Donne seulement le code.",
     "assert est_premier(2) and est_premier(97) and not est_premier(1) and not est_premier(91) and not est_premier(0)"),
    ("Écris une fonction Python `inverser_mots(phrase)` qui renvoie la phrase avec les mots dans l'ordre inverse (séparés par un espace). Donne seulement le code.",
     "assert inverser_mots('le chat dort') == 'dort chat le' and inverser_mots('un') == 'un'"),
    ("Écris une fonction Python `iban_valide(iban)` qui vérifie la clé d'un IBAN (algorithme modulo 97, espaces ignorés). Donne seulement le code.",
     "assert iban_valide('FR76 3000 6000 0112 3456 7890 189') and not iban_valide('FR76 3000 6000 0112 3456 7890 188')"),
    ("Écris une fonction Python `fusionner(a, b)` qui fusionne deux listes triées en une liste triée, sans utiliser sort ni sorted. Donne seulement le code.",
     "assert fusionner([1,4,9],[2,3,10]) == [1,2,3,4,9,10] and fusionner([],[1]) == [1]\nassert 'sort' not in SOURCE"),
]


# ================================================================ appels

def demander(messages, reflexion, outils=None, max_tokens=1024):
    corps = {"model": "local", "messages": messages, "temperature": 0, "max_tokens": max_tokens if not reflexion else max_tokens * 6,
             "chat_template_kwargs": {"enable_thinking": reflexion}}
    if outils:
        corps["tools"] = outils
        corps["tool_choice"] = "auto"
    req = urllib.request.Request(url_questions() + "/v1/chat/completions", data=json.dumps(corps).encode(),
                                 headers={"Content-Type": "application/json"})
    with OUVREUR.open(req, timeout=600) as r:
        d = json.load(r)
    m = d["choices"][0]["message"]
    texte = m.get("content") or ""
    texte = re.sub(r"<think>.*?</think>", "", texte, flags=re.S).strip()   # raisonnement non separe par le serveur
    return texte, m.get("tool_calls") or [], d.get("usage", {})


def code_de(texte):
    blocs = re.findall(r"```(?:python|py)?\s*\n(.*?)```", texte or "", re.S)
    return "\n\n".join(blocs) if blocs else (texte or "")


def executer_dans_bac(code, tests):
    """Le code produit par le modele n'est jamais execute sur la machine : seulement dans le bac a sable."""
    programme = f"SOURCE = {code!r}\n" + code + "\n\n" + tests + "\nprint('TESTS_OK')\n"   # SOURCE : pour les tests
    try:
        r = subprocess.run(["docker", "exec", "-i", BAC, "timeout", "20", "python3", "-"], input=programme,
                           capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return False, "délai dépassé"
    return "TESTS_OK" in r.stdout, (r.stderr.strip().splitlines() or [""])[-1][:160]


def bac_disponible():
    r = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", BAC], capture_output=True, text=True)
    return r.stdout.strip() == "true"


def configuration():
    v = {}
    try:
        with open(f"{ETC}/vllm.conf", encoding="utf-8") as f:
            for l in f:
                if "=" in l and not l.startswith("#"):
                    k, x = l.split("=", 1)
                    v[k.strip()] = x.strip().strip('"')
    except OSError:
        pass
    return {"modele": v.get("VLLM_MODELE", "?"), "moteur": v.get("VLLM_MOTEUR", "vllm"), "speculatif": v.get("VLLM_SPECULATIF", "non"),
            "kv": v.get("VLLM_KV_DTYPE", "auto"), "repartition": v.get("VLLM_REPARTITION", "tp")}


# ================================================================ evaluation

def evaluer(reflexion):
    debut = time.time()
    resultats = []
    print(f"Évaluation de {configuration()['modele']}" + (" (mode réflexion)" if reflexion else ""), flush=True)

    def noter(domaine, intitule, ok, reponse, detail=""):
        resultats.append({"domaine": domaine, "question": intitule[:160], "ok": bool(ok), "reponse": (reponse or "")[:400], "detail": detail})
        print(f"  {'OK   ' if ok else 'RATÉ '} [{DOMAINES[domaine]}] {intitule[:90]}" + (f" -> {reponse[:70]!r}" if not ok else ""), flush=True)

    for domaine, texte, correcteur in questions():
        try:
            rep, _, _ = demander([{"role": "user", "content": texte}], reflexion)
            noter(domaine, texte if domaine != "document" else "Code d'accès caché dans un long règlement (60 articles)", correcteur(rep), rep)
        except Exception as e:
            noter(domaine, texte[:120], False, "", f"erreur : {e}")
    for texte, fonction, args_attendus in QUESTIONS_OUTILS:
        try:
            rep, appels, _ = demander([{"role": "user", "content": texte}], reflexion, OUTILS)
            ok, detail = False, "aucun appel d'outil"
            for a in appels:
                f = a.get("function", {})
                try:
                    args = json.loads(f.get("arguments") or "{}")
                except ValueError:
                    detail = "arguments JSON invalides"
                    continue
                if f.get("name") == fonction and all(norm(str(args.get(k))) == norm(str(v)) for k, v in args_attendus.items()):
                    ok, detail = True, ""
                else:
                    detail = f"appel {f.get('name')}({json.dumps(args, ensure_ascii=False)[:80]})"
            noter("outils", texte, ok, rep, detail)
        except Exception as e:
            noter("outils", texte, False, "", f"erreur : {e} (appels d'outils activés dans les options du moteur ?)")
    if bac_disponible():
        for texte, tests in QUESTIONS_CODE:
            try:
                rep, _, _ = demander([{"role": "user", "content": texte}], reflexion, max_tokens=1500)
                ok, detail = executer_dans_bac(code_de(rep), tests)
                noter("code", texte, ok, rep, "" if ok else detail)
            except Exception as e:
                noter("code", texte, False, "", f"erreur : {e}")
    else:
        print("  (code non évalué : bac à sable arrêté ; console, onglet Optimisation, « Exécution du code »)")

    par_domaine = {}
    for r in resultats:
        d = par_domaine.setdefault(r["domaine"], [0, 0])
        d[0] += r["ok"]
        d[1] += 1
    scores = {d: round(100 * ok / n) for d, (ok, n) in par_domaine.items()}
    total = round(100 * sum(r["ok"] for r in resultats) / max(len(resultats), 1))
    rapport = {"date": time.strftime("%Y-%m-%d %H:%M"), "duree_s": round(time.time() - debut), "reflexion": reflexion,
               "configuration": configuration(), "score": total, "scores": scores,
               "reussies": sum(r["ok"] for r in resultats), "questions": len(resultats), "resultats": resultats}
    os.makedirs(DOSSIER, exist_ok=True)
    with open(f"{DOSSIER}/{time.strftime('%Y%m%d-%H%M%S')}.json", "w", encoding="utf-8") as f:
        json.dump(rapport, f, ensure_ascii=False, indent=1)
    fichiers = sorted(os.listdir(DOSSIER))
    for f in fichiers[:-50]:   # 50 evaluations gardees
        os.remove(f"{DOSSIER}/{f}")
    print(f"\nScore : {total} % ({rapport['reussies']}/{rapport['questions']}) en {rapport['duree_s']} s")
    print("  " + " · ".join(f"{DOMAINES[d]} {s} %" for d, s in scores.items()))
    return 0


def historique(en_json):
    liste = []
    try:
        fichiers = sorted(os.listdir(DOSSIER), reverse=True)[:20]
    except OSError:
        fichiers = []
    for f in fichiers:
        try:   # un resultat tronque (evaluation interrompue) est ignore, pas les autres
            with open(f"{DOSSIER}/{f}", encoding="utf-8") as fh:
                r = json.load(fh)
            r["echecs"] = [x for x in r.pop("resultats") if not x["ok"]]
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
        liste.append(r)
    if en_json:
        print(json.dumps(liste, ensure_ascii=False))
    else:
        for r in liste:
            print(f"{r['date']}  {r['score']:3d} %  {r['configuration']['modele']}  ({r['configuration']['moteur']}, spéculatif {r['configuration']['speculatif']})")
    return 0


def main():
    a = sys.argv[1:]
    if "--historique" in a:
        return historique("--json" in a)
    if a and a[0] not in ("--reflexion",):
        print(__doc__.strip())
        return 1
    try:
        with OUVREUR.open(URL + "/health", timeout=5):
            pass
    except OSError:
        print("Le moteur local ne répond pas : évaluation impossible.", file=sys.stderr)
        return 1
    return evaluer("--reflexion" in a)


if __name__ == "__main__":
    sys.exit(main())
