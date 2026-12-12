#!/usr/bin/env python3
"""Memoire des utilisateurs d'Open WebUI : chaque personne a ses propres souvenirs (poste, service, sites,
projets, preferences de reponse), retenus automatiquement au fil des conversations et rappeles au modele
quand ils servent. Chacun les voit, les corrige ou les efface dans Open WebUI : Reglages > Personnalisation
> Memoire (interrupteur pour la couper). Personne d'autre ne les voit.

  ia-memoire etat                      reglages, modeles concernes, nombre de souvenirs par personne
  ia-memoire activer                   memoire automatique en service (IA_MEMOIRE=oui), puis appliquer
  ia-memoire desactiver                plus de rappel ni de nouveaux souvenirs (ceux existants sont gardes)
  ia-memoire appliquer                 remet Open WebUI en conformite avec /etc/ia/station.conf
  ia-memoire oublier PERSONNE [--oui]  efface tous les souvenirs d'une personne (adresse, identifiant ou nom),
                                       par exemple a son depart ; sans --oui, montre seulement ce qui serait efface

Reglages (/etc/ia/station.conf) :
  IA_MEMOIRE="oui"                              memoire automatique en service
  IA_MEMOIRE_MODELES="local assistant-documents"   modeles ou elle joue (les autres : coupee)
  IA_MEMOIRE_INTERVALLE="1"                     relecture toutes les N questions d'une conversation

La memoire est celle d'Open WebUI (v0.14 et suivantes). Ce qui est retenu est decide par le modele local
apres la reponse ; le routeur de la station ajoute a cette relecture ses regles : que du professionnel, jamais
de mot de passe, de sante, de vie privee, d'opinion, de banque ni d'information sur d'autres personnes.
"""
import json
import os
import shutil
import subprocess
import sys

ETC = os.environ.get("IA_ETC", "/etc/ia")
STATION = os.path.join(ETC, "station.conf")
TEST = bool(os.environ.get("IA_TEST"))
CONTENEUR = "open-webui"
MARQUE = "You are Open WebUI's private memory reviewer"   # reconnue par ia-routeur (regles ajoutees)


class Erreur(Exception):
    pass


def lire_conf(chemin):
    valeurs = {}
    try:
        with open(chemin) as f:
            for ligne in f:
                ligne = ligne.strip()
                if ligne and not ligne.startswith("#") and "=" in ligne:
                    k, v = ligne.split("=", 1)
                    valeurs[k.strip()] = v.strip().strip('"')
    except OSError:
        pass
    return valeurs


def fixer(chemin, valeurs):
    try:
        with open(chemin) as f:
            lignes = f.read().splitlines()
    except OSError:
        lignes = []
    restantes = dict(valeurs)
    for i, ligne in enumerate(lignes):
        k = ligne.split("=", 1)[0].strip()
        if "=" in ligne and not ligne.lstrip().startswith("#") and k in restantes:
            lignes[i] = f'{k}="{restantes.pop(k)}"'
    lignes += [f'{k}="{v}"' for k, v in restantes.items()]
    tmp = chemin + ".tmp"
    with open(tmp, "w") as f:
        f.write("\n".join(lignes) + "\n")
    if os.path.exists(chemin):
        shutil.copymode(chemin, tmp)
    os.replace(tmp, chemin)


def racine():
    if os.geteuid() != 0 and not TEST:
        raise Erreur("A lancer avec sudo.")


def reglages():
    s = lire_conf(STATION)
    n = s.get("IA_MEMOIRE_INTERVALLE", "1")
    return {"actif": s.get("IA_MEMOIRE", "oui") == "oui",
            "modeles": (s.get("IA_MEMOIRE_MODELES") or "local assistant-documents").split(),
            "intervalle": max(1, min(20, int(n))) if n.isdigit() else 1,
            "webui": s.get("IA_WEBUI", "oui") == "oui"}


# Execute dans le conteneur Open WebUI (memes modeles de donnees que l'application)
SCRIPT = r'''import asyncio, json, os, sys
for f in (os.environ.get("WEBUI_SECRET_KEY_FILE") or ".webui_secret_key", "/app/backend/.webui_secret_key"):
    if not os.environ.get("WEBUI_SECRET_KEY") and os.path.isfile(f):   # comme ia-base agent (cle creee au 1er lancement)
        os.environ["WEBUI_SECRET_KEY"] = open(f).read().strip()


async def principal():
    from open_webui.models.config import Config
    from open_webui.models.memories import Memories
    from open_webui.models.models import Models, ModelForm, ModelMeta, ModelParams
    from open_webui.models.users import Users
    p = json.loads(sys.stdin.read())
    sortie = {}
    if p["action"] == "appliquer":
        actif = p["actif"]
        # memories.enable reste vrai : chacun garde l'acces a ses souvenirs (les voir, les effacer)
        await Config.upsert({"memories.enable": True, "memories.system_context.enable": actif,
                             "memories.background_review.enable": actif,
                             "memories.review_interval_turns": p["intervalle"]})
        perms = await Config.get("user.permissions") or {}
        if actif and not (perms.get("features") or {}).get("memories"):
            perms.setdefault("features", {})["memories"] = True
            await Config.upsert({"user.permissions": perms})
        changes = []
        # Seuls les modeles enregistres sont modifies (un modele sans fiche n'est pas ouvert aux utilisateurs) ;
        # droits d'acces et etat actif inchanges
        for m in await Models.get_all_models():
            meta = m.meta.model_dump(exclude_none=True)
            cap = dict(meta.get("capabilities") or {})
            voulu = m.id in p["modeles"]
            if cap.get("memory", True) == voulu:
                continue
            cap["memory"] = voulu
            meta["capabilities"] = cap
            await Models.update_model_by_id(m.id, ModelForm(
                id=m.id, base_model_id=m.base_model_id, name=m.name, meta=ModelMeta(**meta),
                params=m.params, commit_message="ia-memoire : memoire " + ("activee" if voulu else "coupee")))
            changes.append(f"{m.name} ({m.id}) : " + ("oui" if voulu else "non"))
        sortie["changes"] = changes
    if p["action"] in ("appliquer", "etat"):
        c = await Config.get_many("memories.enable", "memories.system_context.enable",
                                  "memories.background_review.enable", "memories.review_interval_turns",
                                  "user.permissions")
        sortie["config"] = {k: v for k, v in c.items() if k != "user.permissions"}
        sortie["permission"] = bool(((c.get("user.permissions") or {}).get("features") or {}).get("memories"))
        sortie["modeles"] = [{"id": m.id, "nom": m.name, "memoire": (m.meta.capabilities or {}).get("memory", True)}
                             for m in await Models.get_all_models()]
        par = {}
        for x in await Memories.get_memories():
            par[x.user_id] = par.get(x.user_id, 0) + 1
        noms = {}
        for uid in par:
            u = await Users.get_user_by_id(uid)
            noms[uid] = (u.name + " <" + u.email + ">") if u else uid
        sortie["souvenirs"] = sorted(((noms[u], n) for u, n in par.items()), key=lambda x: -x[1])
        import inspect
        import open_webui.utils.memory as mem
        sortie["marque"] = p["marque"] in inspect.getsource(mem)
    if p["action"] == "oublier":
        qui = p["qui"].strip().lower()
        r = await Users.get_users()
        trouves = [u for u in (r.get("users") if isinstance(r, dict) else r) or []
                   if qui in ((u.email or "").lower(), (getattr(u, "username", None) or "").lower(), (u.name or "").lower())]
        sortie["trouves"] = [{"id": u.id, "nom": u.name, "email": u.email} for u in trouves]
        if len(trouves) == 1:
            u = trouves[0]
            sortie["nombre"] = len(await Memories.get_memories_by_user_id(u.id) or [])
            if p["confirmer"] and sortie["nombre"]:
                await Memories.delete_memories_by_user_id(u.id)
                try:
                    from open_webui.retrieval.vector.async_client import ASYNC_VECTOR_DB_CLIENT
                    await ASYNC_VECTOR_DB_CLIENT.delete_collection(f"user-memory-{u.id}")
                except Exception as e:
                    sortie["avertissement"] = f"index des souvenirs : {e}"
                sortie["efface"] = True
    print("IA-RESULTAT " + json.dumps(sortie, ensure_ascii=False, default=str))

asyncio.run(principal())
'''


def webui(p):
    if TEST:
        print("[test] docker exec open-webui", p["action"])
        return {}
    etat = subprocess.run(["docker", "inspect", "-f", "{{.State.Status}}", CONTENEUR], capture_output=True, text=True)
    if etat.stdout.strip() != "running":
        raise Erreur("Open WebUI n'est pas demarre.")
    s = subprocess.run(["docker", "exec", "-i", "-w", "/app/backend", CONTENEUR, "python3", "-c", SCRIPT],
                       input=json.dumps({**p, "marque": MARQUE}), capture_output=True, text=True, timeout=180)
    for l in s.stdout.splitlines():
        if l.startswith("IA-RESULTAT "):
            return json.loads(l[12:])
    derniere = ([l for l in (s.stderr or s.stdout).strip().splitlines() if l.strip()][-1:] or ["?"])[0]
    raise Erreur(f"Open WebUI : {derniere}")


def appliquer(args=None):
    racine()
    r = reglages()
    if not r["webui"]:
        print("Open WebUI n'est pas utilise sur cette machine (IA_WEBUI=non) : rien a faire.")
        return 0
    s = webui({"action": "appliquer", "actif": r["actif"], "modeles": r["modeles"], "intervalle": r["intervalle"]})
    print("Memoire des utilisateurs : " + ("en service" if r["actif"] else "arretee (souvenirs gardes)") +
          f" ; modeles : {', '.join(r['modeles'])} ; relecture toutes les {r['intervalle']} question(s).")
    for c in s.get("changes") or []:
        print("  memoire du modele " + c)
    if s and r["actif"] and not s.get("marque"):
        print("ATTENTION : cette version d'Open WebUI ne relit plus la memoire comme prevu ; les regles de la "
              "station (que du professionnel) ne s'appliquent peut-etre plus. Arreter : sudo ia-memoire desactiver")
    return 0


def activer(args):
    racine()
    fixer(STATION, {"IA_MEMOIRE": "oui"})
    return appliquer()


def desactiver(args):
    racine()
    fixer(STATION, {"IA_MEMOIRE": "non"})
    return appliquer()


def etat(args):
    racine()
    r = reglages()
    print(f"Memoire des utilisateurs : {'oui' if r['actif'] else 'non'} (IA_MEMOIRE) ; modeles : "
          f"{', '.join(r['modeles'])} ; relecture toutes les {r['intervalle']} question(s).")
    if not r["webui"]:
        print("Open WebUI n'est pas utilise sur cette machine.")
        return 0
    s = webui({"action": "etat"})
    if not s:
        return 0
    c = s["config"]
    oui = lambda k: "oui" if c.get(k) else "non"
    print(f"Open WebUI : memoire {oui('memories.enable')}, rappel {oui('memories.system_context.enable')}, "
          f"souvenirs automatiques {oui('memories.background_review.enable')} "
          f"(toutes les {c.get('memories.review_interval_turns')} question(s)), "
          f"permise aux utilisateurs {'oui' if s['permission'] else 'non'}.")
    print("Regles de la station appliquees a la relecture : " + ("oui" if s.get("marque") else
          "NON (version d'Open WebUI differente : a verifier)"))
    print("Modeles :")
    for m in s["modeles"]:
        print(f"  {'oui' if m['memoire'] else 'non'}  {m['nom']} ({m['id']})")
    print("Souvenirs par personne :" + ("" if s["souvenirs"] else " aucun pour l'instant"))
    for nom, n in s["souvenirs"]:
        print(f"  {n:5}  {nom}")
    return 0


def oublier(args):
    racine()
    qui = [a for a in args if a != "--oui"]
    if len(qui) != 1:
        raise Erreur("Usage : ia-memoire oublier PERSONNE [--oui]   (adresse, identifiant ou nom complet)")
    s = webui({"action": "oublier", "qui": qui[0], "confirmer": "--oui" in args})
    if not s:
        return 0
    t = s["trouves"]
    if not t:
        raise Erreur(f"Personne de ce nom dans Open WebUI : {qui[0]}")
    if len(t) > 1:
        print("Plusieurs personnes correspondent ; preciser l'adresse :")
        for u in t:
            print(f"  {u['nom']} <{u['email']}>")
        return 1
    u = t[0]
    if not s["nombre"]:
        print(f"{u['nom']} <{u['email']}> n'a aucun souvenir.")
    elif s.get("efface"):
        print(f"{s['nombre']} souvenir(s) de {u['nom']} <{u['email']}> effaces.")
        if s.get("avertissement"):
            print("ATTENTION : " + s["avertissement"])
    else:
        print(f"{u['nom']} <{u['email']}> a {s['nombre']} souvenir(s). Pour les effacer : "
              f"sudo ia-memoire oublier {qui[0]} --oui")
    return 0


COMMANDES = {"etat": etat, "activer": activer, "desactiver": desactiver, "appliquer": appliquer, "oublier": oublier}


def main():
    if len(sys.argv) < 2 or sys.argv[1] not in COMMANDES:
        print(__doc__.strip())
        return 1
    try:
        return COMMANDES[sys.argv[1]](sys.argv[2:]) or 0
    except Erreur as e:
        print(f"ERREUR : {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
