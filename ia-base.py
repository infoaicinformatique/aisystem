#!/usr/bin/env python3
"""Base de donnees d'IA-Station : PostgreSQL + pgvector, socle de la recherche dans les documents (RAG)
et des donnees chiffrees (Excel importes par n8n). Le texte y est range en vecteurs, les chiffres en
tables SQL, dans une seule base « ia ».

  ia-base etat [--json]            base, taille, tables, derniere sauvegarde, clients autorises
  ia-base activer                  installe et demarre la base (IA_BASE=oui), cree schemas et comptes
  ia-base desactiver               arrete la base (les donnees sont gardees)
  ia-base appliquer                remet la base en conformite avec /etc/ia/station.conf
  ia-base clients [ADRESSE...]     adresses ou reseaux autorises a se connecter depuis le reseau (n8n...) ;
                                   sans adresse : connexions locales seulement
  ia-base identifiants             adresse, port, comptes et mots de passe (pour n8n et l'agent)
  ia-base sauvegarder              copie de la base (pg_dump), gardee 7 jours ; chaque nuit a 00:15
  ia-base restaurer FICHIER        remplace le contenu de la base par une copie (une copie de l'etat
                                   actuel est faite avant)
  ia-base sql                      console SQL (psql) en administrateur
  ia-base agent [retirer]          installe dans Open WebUI l'outil « Base IA » (recherche dans les
                                   documents, requetes SQL en lecture seule) et le modele « Assistant
                                   documents » qui l'utilise ; un essai suit l'installation

Comptes :
  ia_ecriture  n8n et l'ingestion de nuit : cree et remplit les tables des schemas finance, capex, docs, meta ;
  ia_lecture   l'agent qui repond : lecture seule, requetes limitees a 15 s.
Schemas : finance (tables Excel), capex (projets), docs (morceaux de texte et vecteurs), meta (fiches
descriptives des tables, journal d'import). Vecteurs : 1024 dimensions (Qwen3-Embedding-0.6B, le
modele d'embeddings de la station : le meme doit servir a l'ingestion et aux questions).

Reseau : la base ecoute sur la machine seulement, sauf pour les clients autorises (ia-base clients),
en connexion chiffree (TLS, certificat de la console) et par mot de passe ; le pare-feu de la station
n'ouvre le port qu'a ces adresses.
"""
import datetime
import glob
import json
import os
import secrets
import shutil
import subprocess
import sys
import time

ETC = os.environ.get("IA_ETC", "/etc/ia")
STATION = os.path.join(ETC, "station.conf")
BIN = os.environ.get("IA_BIN", "/usr/local/bin")
DOSSIER_ETC = os.path.join(ETC, "base")
# Hors du dossier monte dans le conteneur : lisible par root seulement
SECRET = os.path.join(ETC, "base.secret")
MDP_ADMIN = os.path.join(DOSSIER_ETC, "postgres.mdp")
HBA = os.path.join(DOSSIER_ETC, "pg_hba.conf")
TLS = os.path.join(DOSSIER_ETC, "tls")
DONNEES = os.environ.get("IA_BASE_DONNEES", "/opt/ia/base")
COPIES = os.environ.get("IA_BASE_COPIES", "/var/lib/ia/base")
UNITES = os.environ.get("IA_SYSTEMD_DIR", "/etc/systemd/system")
TEST = bool(os.environ.get("IA_TEST"))

IMAGE = os.environ.get("IA_IMAGE_BASE", "pgvector/pgvector:pg17")
CONTENEUR = "ia-base"
BASE = "ia"
UID_PG = 999                 # utilisateur postgres de l'image (Debian)
DIMENSIONS = 1024            # Qwen3-Embedding-0.6B
GARDER = 7                   # copies gardees


class Erreur(Exception):
    pass


def dire(*m):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *m, flush=True)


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


def reglages():
    s = lire_conf(STATION)
    port = s.get("IA_BASE_PORT", "5432")
    return {"actif": s.get("IA_BASE", "non") == "oui", "port": int(port) if port.isdigit() else 5432,
            "clients": s.get("IA_BASE_CLIENTS", "").split(), "parefeu": s.get("IA_PAREFEU", "oui") == "oui"}


def executer(*cmd, check=True, entree=None, timeout=600):
    if TEST:
        print("[test]", " ".join(cmd), flush=True)
        return ""
    r = subprocess.run(cmd, capture_output=True, text=True, input=entree, timeout=timeout)
    if check and r.returncode:
        raise Erreur(f"{os.path.basename(cmd[0])} : {(r.stderr or r.stdout).strip()[-800:] or 'echec'}")
    return r.stdout


def racine():
    if os.geteuid() != 0 and not TEST:
        raise Erreur("A lancer avec sudo.")


def etat_conteneur():
    if TEST:
        return os.environ.get("IA_TEST_BASE_ETAT", "")
    r = subprocess.run(["docker", "inspect", "-f", "{{.State.Status}}", CONTENEUR], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else ""


def valider_clients(clients):
    import ipaddress
    sortie = []
    for c in clients:
        try:
            n = ipaddress.ip_network(c, strict=False)
        except ValueError:
            raise Erreur(f"Adresse ou reseau invalide : {c}")
        if n.prefixlen == 0:
            raise Erreur("Ouvrir la base a toutes les adresses est refuse : indiquez l'adresse de n8n.")
        sortie.append(str(n))
    return sortie


# ------------------------------------------------------------------------- secrets et fichiers
def comptes():
    """Mots de passe des comptes (crees une fois, gardes ensuite) : lisibles par root seulement."""
    # Traversable par PostgreSQL (monte dans le conteneur) ; chaque fichier y garde ses propres droits
    os.makedirs(DOSSIER_ETC, exist_ok=True)
    os.chmod(DOSSIER_ETC, 0o711)
    c = lire_conf(SECRET)
    nouveau = False
    for k in ("ADMIN", "ECRITURE", "LECTURE"):
        if not c.get(k):
            c[k] = secrets.token_urlsafe(24).replace("-", "x").replace("_", "y")
            nouveau = True
    if nouveau:
        ancien = os.umask(0o077)
        try:
            fixer(SECRET, c)
        finally:
            os.umask(ancien)
        os.chmod(SECRET, 0o600)
    # Fichier lu par PostgreSQL lui-meme au premier demarrage (mot de passe de l'administrateur)
    with open(MDP_ADMIN, "w") as f:
        f.write(c["ADMIN"])
    os.chmod(MDP_ADMIN, 0o400)
    if not TEST:
        os.chown(MDP_ADMIN, UID_PG, 0)
    return c


def certificat():
    """Copie du certificat de la console, lisible par PostgreSQL seul (cle en 0600 exigee)."""
    os.makedirs(TLS, mode=0o700, exist_ok=True)
    for src, dst in ((f"{ETC}/console.crt", "serveur.crt"), (f"{ETC}/console.key", "serveur.key")):
        if not os.path.exists(src):
            return False
        shutil.copyfile(src, os.path.join(TLS, dst))
        os.chmod(os.path.join(TLS, dst), 0o600)
        if not TEST:
            os.chown(os.path.join(TLS, dst), UID_PG, 0)
    if not TEST:
        os.chown(TLS, UID_PG, 0)
    return True


def ecrire_hba(clients, tls):
    lignes = ["# Genere par ia-base : ne pas modifier a la main (ia-base clients)",
              "local   all  postgres                 peer",
              "local   all  all                      scram-sha-256",
              "host    all  all  127.0.0.1/32        scram-sha-256",
              "host    all  all  ::1/128             scram-sha-256"]
    for c in clients:
        # Depuis le reseau : comptes de l'application seulement, connexion chiffree obligatoire
        lignes.append(f"{'hostssl' if tls else 'host   '} {BASE}   ia_ecriture,ia_lecture  {c:20} scram-sha-256")
    with open(HBA, "w") as f:
        f.write("\n".join(lignes) + "\n")
    os.chmod(HBA, 0o644)


def unite_sauvegarde(actif):
    with open(f"{UNITES}/ia-base-sauvegarde.service", "w") as f:
        f.write(f"""[Unit]
Description=IA-Station : copie de la base de donnees (pg_dump)

[Service]
Type=oneshot
ExecStart={BIN}/ia-base sauvegarder
""")
    with open(f"{UNITES}/ia-base-sauvegarde.timer", "w") as f:
        f.write("""[Unit]
Description=IA-Station : copie de la base chaque nuit (avant la sauvegarde automatique)

[Timer]
OnCalendar=*-*-* 00:15:00
Persistent=true

[Install]
WantedBy=timers.target
""")
    executer("systemctl", "daemon-reload", check=False)
    executer("systemctl", "enable" if actif else "disable", "--now", "ia-base-sauvegarde.timer", check=False)


# ------------------------------------------------------------------------- SQL
def psql(sql, base=BASE, timeout=600):
    """SQL envoye par l'entree standard (jamais en argument : pas de mot de passe visible dans ps)."""
    return executer("docker", "exec", "-i", "-u", "postgres", CONTENEUR, "psql", "-X", "-q", "-v", "ON_ERROR_STOP=1",
                    "-d", base, "-At", entree=sql, timeout=timeout)


def litteral(texte):
    return "'" + texte.replace("'", "''") + "'"


def sql_initial(c):
    """Idempotent : relance a chaque « appliquer », ne detruit jamais rien."""
    return f"""
DO $$ BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'ia_ecriture') THEN CREATE ROLE ia_ecriture LOGIN; END IF;
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'ia_lecture') THEN CREATE ROLE ia_lecture LOGIN; END IF;
END $$;
ALTER ROLE ia_ecriture PASSWORD {litteral(c['ECRITURE'])};
ALTER ROLE ia_lecture PASSWORD {litteral(c['LECTURE'])};
-- L'agent ne peut rien modifier et ses requetes sont bornees
ALTER ROLE ia_lecture SET default_transaction_read_only = on;
ALTER ROLE ia_lecture SET statement_timeout = '15s';
ALTER ROLE ia_lecture SET idle_in_transaction_session_timeout = '60s';
REVOKE ALL ON DATABASE {BASE} FROM PUBLIC;
GRANT CONNECT ON DATABASE {BASE} TO ia_ecriture, ia_lecture;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS unaccent;
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE SCHEMA IF NOT EXISTS finance AUTHORIZATION ia_ecriture;
CREATE SCHEMA IF NOT EXISTS capex AUTHORIZATION ia_ecriture;
CREATE SCHEMA IF NOT EXISTS docs AUTHORIZATION ia_ecriture;
CREATE SCHEMA IF NOT EXISTS meta AUTHORIZATION ia_ecriture;
GRANT USAGE ON SCHEMA finance, capex, docs, meta TO ia_lecture;
GRANT SELECT ON ALL TABLES IN SCHEMA finance, capex, docs, meta TO ia_lecture;
-- Toute table creee plus tard par n8n ou l'ingestion est lisible par l'agent
ALTER DEFAULT PRIVILEGES FOR ROLE ia_ecriture IN SCHEMA finance, capex, docs, meta GRANT SELECT ON TABLES TO ia_lecture;

SET ROLE ia_ecriture;
-- Morceaux de texte des documents, avec leurs metadonnees (filtres avant la recherche semantique)
CREATE TABLE IF NOT EXISTS docs.morceaux (
  id          bigserial PRIMARY KEY,
  fichier     text NOT NULL,
  page        int,
  section     text,
  type        text,          -- doc_technique, facture, plan, obsidian, fiche...
  site        text,
  groupe      text,          -- droits d'acces : qui peut voir ce morceau
  date_doc    date,
  contenu     text NOT NULL,
  meta        jsonb NOT NULL DEFAULT '{{}}',
  empreinte   text,          -- empreinte du fichier source : reindexer seulement ce qui change
  indexe_le   timestamptz NOT NULL DEFAULT now(),
  recherche   tsvector GENERATED ALWAYS AS (to_tsvector('french', contenu)) STORED,
  embedding   vector({DIMENSIONS}) NOT NULL
);
CREATE INDEX IF NOT EXISTS morceaux_embedding ON docs.morceaux USING hnsw (embedding vector_cosine_ops);
CREATE INDEX IF NOT EXISTS morceaux_recherche ON docs.morceaux USING gin (recherche);
CREATE INDEX IF NOT EXISTS morceaux_filtres ON docs.morceaux (type, site, date_doc);
CREATE INDEX IF NOT EXISTS morceaux_fichier ON docs.morceaux (fichier);

-- Projets CAPEX extraits par le modele (fichiers ponctuels)
CREATE TABLE IF NOT EXISTS capex.projets (
  id           bigserial PRIMARY KEY,
  projet       text NOT NULL,
  site         text,
  groupe       text,
  montant_ht   numeric(14,2),
  date_projet  date,
  fournisseur  text,
  statut       text,
  fichier_source text NOT NULL,
  extrait_le   timestamptz NOT NULL DEFAULT now(),
  UNIQUE (fichier_source, projet)
);

-- Fiche descriptive de chaque table, vectorisee : l'agent y trouve quelle table interroger
CREATE TABLE IF NOT EXISTS meta.fiches (
  table_nom    text PRIMARY KEY,           -- ex. finance.ventes
  description  text NOT NULL,
  colonnes     jsonb NOT NULL DEFAULT '[]', -- [{{"nom", "sens", "unite"}}]
  exemples     text,
  mis_a_jour   timestamptz NOT NULL DEFAULT now(),
  embedding    vector({DIMENSIONS})
);

-- Journal des imports (n8n) et de l'ingestion de nuit
CREATE TABLE IF NOT EXISTS meta.journal (
  id        bigserial PRIMARY KEY,
  quand     timestamptz NOT NULL DEFAULT now(),
  source    text NOT NULL,       -- n8n, ingestion...
  fichier   text,
  statut    text NOT NULL,       -- importe, rejete, erreur
  lignes    int,
  message   text
);
RESET ROLE;
GRANT SELECT ON ALL TABLES IN SCHEMA finance, capex, docs, meta TO ia_lecture;
"""


# ------------------------------------------------------------------------- conteneur
def lancer_conteneur(r, tls):
    os.makedirs(DONNEES, exist_ok=True)
    executer("docker", "rm", "-f", CONTENEUR, check=False)
    ecoute = "*" if r["clients"] else "127.0.0.1"
    reglages_pg = [
        f"listen_addresses={ecoute}", f"port={r['port']}", "hba_file=/etc/ia-base/pg_hba.conf",
        "password_encryption=scram-sha-256",
        # 123 Go de memoire vive, partages avec le moteur et les services : valeurs moderees
        "shared_buffers=2GB", "effective_cache_size=8GB", "maintenance_work_mem=1GB", "work_mem=32MB",
        "max_connections=100", "log_connections=on", "log_disconnections=on",
    ]
    if tls:
        reglages_pg += ["ssl=on", "ssl_cert_file=/etc/ia-base/tls/serveur.crt",
                        "ssl_key_file=/etc/ia-base/tls/serveur.key", "ssl_min_protocol_version=TLSv1.2"]
    # Reseau de la machine : le pare-feu de la station (nftables, entree) filtre bien le port, ce qu'il
    # ne ferait pas avec un port publie par Docker
    executer("docker", "run", "-d", "--name", CONTENEUR, "--restart", "unless-stopped", "--network", "host",
             "--shm-size", "1g", "-e", f"POSTGRES_DB={BASE}", "-e", "POSTGRES_PASSWORD_FILE=/etc/ia-base/postgres.mdp",
             "-e", "POSTGRES_INITDB_ARGS=--locale=C.UTF-8 --encoding=UTF8",
             "-v", f"{DONNEES}:/var/lib/postgresql/data", "-v", f"{DOSSIER_ETC}:/etc/ia-base:ro",
             IMAGE, "postgres", *[x for p in reglages_pg for x in ("-c", p)])


def attendre_pret(limite=120):
    if TEST:
        return
    fin = time.time() + limite
    while time.time() < fin:
        r = subprocess.run(["docker", "exec", "-u", "postgres", CONTENEUR, "pg_isready", "-q", "-d", BASE],
                           capture_output=True)
        if r.returncode == 0:
            # Le premier demarrage redemarre une fois le serveur apres l'initialisation : bien attendre la fin
            time.sleep(2)
            if subprocess.run(["docker", "exec", "-u", "postgres", CONTENEUR, "pg_isready", "-q", "-d", BASE],
                              capture_output=True).returncode == 0:
                return
        if etat_conteneur() not in ("running", "restarting", "created"):
            break
        time.sleep(2)
    journal = subprocess.run(["docker", "logs", "--tail", "20", CONTENEUR], capture_output=True, text=True)
    raise Erreur("La base ne demarre pas :\n" + (journal.stdout + journal.stderr).strip()[-1500:])


def appliquer(args=None):
    racine()
    r = reglages()
    if not r["actif"]:
        if etat_conteneur():
            executer("docker", "stop", "-t", "60", CONTENEUR, check=False)
            executer("docker", "rm", CONTENEUR, check=False)
        unite_sauvegarde(False)
        dire(f"Base de donnees arretee (donnees gardees dans {DONNEES}).")
        return 0
    clients = valider_clients(r["clients"])
    c = comptes()
    tls = certificat()
    if clients and not tls:
        raise Erreur(f"Certificat introuvable ({ETC}/console.crt) : connexion chiffree impossible depuis le reseau.")
    ecrire_hba(clients, tls)
    if not TEST and subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True).returncode:
        dire(f"Telechargement de {IMAGE}...")
        executer("docker", "pull", "-q", IMAGE, timeout=1800)
    dire("Demarrage de PostgreSQL + pgvector...")
    lancer_conteneur(r, tls)
    attendre_pret()
    psql(sql_initial(c))
    unite_sauvegarde(True)
    if r["parefeu"] and os.path.exists(f"{BIN}/ia-parefeu"):
        p = subprocess.run([f"{BIN}/ia-parefeu", "appliquer"], capture_output=True, text=True) if not TEST else None
        if p is not None and p.returncode:
            dire("ATTENTION : pare-feu non mis a jour : " + (p.stderr or p.stdout).strip()[-300:])
    dire(f"OK : base « {BASE} » prete, port {r['port']}, "
         + (f"ouverte a {', '.join(clients)} (connexion chiffree)." if clients else "connexions locales seulement."))
    return 0


def activer(args):
    racine()
    fixer(STATION, {"IA_BASE": "oui"})
    return appliquer()


def desactiver(args):
    racine()
    fixer(STATION, {"IA_BASE": "non"})
    return appliquer()


def clients(args):
    racine()
    valides = valider_clients(args)
    fixer(STATION, {"IA_BASE_CLIENTS": " ".join(valides)})
    if reglages()["actif"]:
        return appliquer()
    dire("Reglage enregistre ; la base n'est pas active (ia-base activer).")
    return 0


# ------------------------------------------------------------------------- copies
def sauvegarder(args=None):
    racine()
    if etat_conteneur() != "running":
        raise Erreur("La base n'est pas demarree.")
    os.makedirs(COPIES, mode=0o700, exist_ok=True)
    nom = os.path.join(COPIES, time.strftime(f"{BASE}-%Y%m%d-%H%M%S.dump"))
    if TEST:
        open(nom, "w").close()
    else:
        with open(nom + ".tmp", "wb") as f:
            p = subprocess.run(["docker", "exec", "-u", "postgres", CONTENEUR, "pg_dump", "-Fc", "-d", BASE],
                               stdout=f, stderr=subprocess.PIPE, timeout=6 * 3600)
        if p.returncode:
            os.remove(nom + ".tmp")
            raise Erreur("pg_dump : " + p.stderr.decode(errors="replace").strip()[-500:])
        os.replace(nom + ".tmp", nom)
    os.chmod(nom, 0o600)
    for ancien in sorted(glob.glob(os.path.join(COPIES, f"{BASE}-*.dump")))[:-GARDER]:
        os.remove(ancien)
    dire(f"Copie de la base : {nom} ({os.path.getsize(nom) / 1e6:.1f} Mo).")
    return 0


def restaurer(args):
    racine()
    if len(args) != 1 or not os.path.isfile(args[0]):
        raise Erreur("Usage : ia-base restaurer FICHIER.dump")
    if etat_conteneur() != "running":
        raise Erreur("La base n'est pas demarree (ia-base activer).")
    dire("Copie de l'etat actuel avant restauration...")
    sauvegarder()
    with open(args[0], "rb") as f:
        # Les schemas de donnees seulement (les extensions restent celles de la base) ; objets a ia_ecriture
        p = subprocess.run(["docker", "exec", "-i", "-u", "postgres", CONTENEUR, "pg_restore", "--clean", "--if-exists",
                            "--no-owner", "--role=ia_ecriture", "-n", "finance", "-n", "capex", "-n", "docs", "-n", "meta",
                            "-d", BASE], stdin=f, capture_output=True, timeout=6 * 3600)
    erreurs = p.stderr.decode(errors="replace").strip()
    psql(sql_initial(comptes()))   # droits de l'agent et comptes remis en place
    dire("OK : base restauree." + (f" Avertissements de pg_restore :\n{erreurs[-1200:]}" if erreurs else ""))
    return 0


# ------------------------------------------------------------------------- etat
def informations():
    r = reglages()
    e = {"actif": r["actif"], "conteneur": etat_conteneur(), "port": r["port"], "clients": r["clients"],
         "image": IMAGE, "base": BASE, "dimensions": DIMENSIONS}
    copies = sorted(glob.glob(os.path.join(COPIES, f"{BASE}-*.dump")))
    e["derniere_copie"] = os.path.basename(copies[-1]) if copies else None
    e["copies"] = len(copies)
    if e["conteneur"] == "running" and not TEST:
        try:
            lignes = psql(f"""
SELECT pg_database_size('{BASE}');
SELECT extversion FROM pg_extension WHERE extname = 'vector';
SELECT count(*) FROM docs.morceaux;
SELECT n.nspname || '.' || c.relname || '|' || c.reltuples::bigint
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE c.relkind = 'r' AND n.nspname IN ('finance', 'capex', 'docs', 'meta') ORDER BY 1;
SELECT quand || '|' || source || '|' || coalesce(fichier, '') || '|' || statut
  FROM meta.journal ORDER BY id DESC LIMIT 1;
""", timeout=30).splitlines()
            e["taille"] = int(lignes[0])
            e["pgvector"] = lignes[1]
            e["morceaux"] = int(lignes[2])
            e["tables"] = [{"nom": x.split("|")[0], "lignes": max(int(x.split("|")[1]), 0)} for x in lignes[3:] if x.count("|") == 1]
            dernier = [x for x in lignes[3:] if x.count("|") == 3]
            e["dernier_import"] = dernier[0] if dernier else None
        except (Erreur, ValueError, IndexError) as err:
            e["erreur"] = str(err)[-300:]
    return e


def etat(args):
    e = informations()
    if "--json" in args:
        print(json.dumps(e, ensure_ascii=False))
        return 0
    if not e["actif"]:
        print("Base de donnees : desactivee (sudo ia-base activer).")
        return 0
    print(f"Base de donnees « {e['base']} » (PostgreSQL + pgvector {e.get('pgvector', '?')}) : "
          f"{'demarree' if e['conteneur'] == 'running' else e['conteneur'] or 'absente'}, port {e['port']}.")
    print("Acces reseau : " + (", ".join(e["clients"]) + " (TLS + mot de passe)" if e["clients"] else "aucun (machine seulement)"))
    if "taille" in e:
        print(f"Taille : {e['taille'] / 1e6:.1f} Mo ; morceaux de documents : {e['morceaux']}.")
        for t in e["tables"]:
            print(f"  {t['nom']:40} ~{t['lignes']} lignes")
    if e.get("erreur"):
        print("ATTENTION : " + e["erreur"])
    print(f"Copies : {e['copies']} (derniere : {e['derniere_copie'] or 'aucune'}), chaque nuit a 00:15.")
    return 0


def identifiants(args):
    racine()
    r = reglages()
    c = lire_conf(SECRET)
    if not c:
        raise Erreur("Base pas encore installee (ia-base activer).")
    adresse = subprocess.run(["hostname", "-I"], capture_output=True, text=True).stdout.split()
    print(f"Hote : {adresse[0] if adresse and r['clients'] else '127.0.0.1'}   Port : {r['port']}   Base : {BASE}")
    print(f"SSL : {'require (obligatoire depuis le reseau)' if r['clients'] else 'disable (connexion locale)'}")
    print(f"n8n et ingestion (ecriture) : ia_ecriture / {c['ECRITURE']}")
    print(f"Agent (lecture seule)       : ia_lecture / {c['LECTURE']}")
    print("Gardez ces mots de passe pour vous (ils sont aussi dans les sauvegardes chiffrees de la station).")
    return 0


def sql(args):
    racine()
    os.execvp("docker", ["docker", "exec", "-it", "-u", "postgres", CONTENEUR, "psql", "-d", BASE])

# ------------------------------------------------------------------------- agent Open WebUI
ID_OUTIL = "base_ia"
ID_AGENT = "assistant-documents"
CONSIGNE_AGENT = """Tu es l'assistant documentaire de l'entreprise. Tu reponds en francais, avec precision.
- Question sur le contenu des documents internes (procedures, documentation technique, factures, plans, notes) :
  appelle recherche_docs avec une question complete, puis reponds a partir des passages rendus et cite leurs
  sources sous la forme [1], [2]. Si les passages ne repondent pas, dis-le simplement.
- Question chiffree (montants, totaux, comparaisons, evolutions, CAPEX, budgets) : appelle d'abord decrire_base,
  puis requete_sql avec une requete SELECT PostgreSQL ; en cas d'erreur, corrige la requete et reessaie.
  Donne les chiffres tels que la base les rend, avec leur unite, et dis sur quelle table ils reposent.
- Ne jamais inventer un chiffre, un nom ou une source : ce qui n'est ni dans les documents ni dans la base,
  tu dis que tu ne l'as pas trouve."""

CODE_OUTIL = r'''"""
title: Base IA (documents et chiffres)
author: IA-Station
version: 1.0
description: Recherche dans les documents indexes et requetes en lecture seule sur les tables chiffrees de la base de la station.
"""
import re

import aiohttp
import psycopg
from pydantic import BaseModel, Field

PREFIXE = "Instruct: Given a question in French, retrieve the passages of internal documents that answer it\nQuery: "
SCHEMAS = ("finance", "capex", "docs", "meta")


class Tools:
    class Valves(BaseModel):
        hote: str = Field("127.0.0.1", description="Adresse de la base")
        port: int = Field(5432, description="Port de la base")
        base: str = Field("ia", description="Nom de la base")
        utilisateur: str = Field("ia_lecture", description="Compte en lecture seule")
        mot_de_passe: str = Field("", description="Mot de passe du compte (pose par sudo ia-base agent)")
        routeur: str = Field("http://127.0.0.1:8100/v1", description="API de la station (embeddings et reranker)")
        modele_embeddings: str = "Qwen/Qwen3-Embedding-0.6B"
        modele_reranker: str = "BAAI/bge-reranker-v2-m3"
        passages: int = Field(6, description="Passages rendus par recherche_docs")
        candidats: int = Field(40, description="Candidats par methode (vecteurs, mots) avant le reranker")
        lignes_max: int = Field(100, description="Lignes rendues au plus par requete_sql")

    def __init__(self):
        self.valves = self.Valves()
        self.citation = False   # sources envoyees par l'outil lui-meme (fichier, page)

    async def _connexion(self):
        v = self.valves
        c = await psycopg.AsyncConnection.connect(host=v.hote, port=v.port, dbname=v.base, user=v.utilisateur,
                                                  password=v.mot_de_passe, connect_timeout=5,
                                                  application_name="open-webui-agent")
        await c.set_read_only(True)
        return c

    async def _post(self, chemin, corps):
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as s:
            async with s.post(self.valves.routeur.rstrip("/") + chemin, json=corps,
                              headers={"Authorization": "Bearer local"}) as r:
                if r.status != 200:
                    raise RuntimeError(f"{chemin} : HTTP {r.status} {(await r.text())[:200]}")
                return await r.json()

    @staticmethod
    async def _statut(emetteur, texte, fini=False):
        if emetteur:
            await emetteur({"type": "status", "data": {"description": texte, "done": fini}})

    async def recherche_docs(self, question: str, __event_emitter__=None) -> str:
        """
        Cherche dans les documents internes indexes (documentation technique, factures, plans, notes...)
        les passages qui repondent a une question, et rend ces passages numerotes avec leur source.
        A utiliser pour toute question sur le contenu des documents. Citer les sources sous la forme [1], [2].
        :param question: la question de l'utilisateur, reformulee de facon complete et autonome, en francais
        """
        v = self.valves
        await self._statut(__event_emitter__, "Recherche dans les documents...")
        try:
            e = (await self._post("/embeddings", {"model": v.modele_embeddings, "input": [PREFIXE + question]}))
            vecteur = "[" + ",".join(f"{x:.7g}" for x in e["data"][0]["embedding"]) + "]"
            async with await self._connexion() as c:
                cur = await c.execute("""
WITH v AS (SELECT id, row_number() OVER (ORDER BY embedding <=> %(e)s::vector) AS r
             FROM docs.morceaux ORDER BY embedding <=> %(e)s::vector LIMIT %(n)s),
     q AS (SELECT websearch_to_tsquery('french', %(q)s) AS q),
     t AS (SELECT m.id, row_number() OVER (ORDER BY ts_rank_cd(m.recherche, q.q) DESC) AS r
             FROM docs.morceaux m, q WHERE m.recherche @@ q.q
            ORDER BY ts_rank_cd(m.recherche, q.q) DESC LIMIT %(n)s)
SELECT m.fichier, m.page, m.section, m.type, m.site, m.date_doc, m.contenu,
       coalesce(1.0 / (60 + v.r), 0) + coalesce(1.0 / (60 + t.r), 0) AS score
  FROM (SELECT id FROM v UNION SELECT id FROM t) u
  JOIN docs.morceaux m USING (id) LEFT JOIN v USING (id) LEFT JOIN t USING (id)
 ORDER BY score DESC LIMIT %(n)s""", {"e": vecteur, "q": question, "n": v.candidats})
                lignes = await cur.fetchall()
        except Exception as err:
            await self._statut(__event_emitter__, "Recherche impossible", True)
            return f"Recherche impossible : {err}"
        if not lignes:
            await self._statut(__event_emitter__, "Aucun document trouve", True)
            return "Aucun passage trouve dans les documents indexes (la base de documents est peut-etre encore vide)."
        try:
            await self._statut(__event_emitter__, f"Classement de {len(lignes)} passages...")
            r = await self._post("/rerank", {"model": v.modele_reranker, "query": question,
                                             "documents": [l[6][:4000] for l in lignes], "top_n": v.passages})
            choisis = [lignes[x["index"]] for x in r["results"]][:v.passages]
        except Exception:
            choisis = lignes[:v.passages]   # sans reranker : ordre de la recherche hybride
        sortie = []
        for i, (fichier, page, section, typ, site, date_doc, contenu, _) in enumerate(choisis, 1):
            source = fichier + (f", page {page}" if page else "") + (f", {section}" if section else "")
            infos = ", ".join(str(x) for x in (typ, site, date_doc) if x)
            sortie.append(f"[{i}] {source}" + (f" ({infos})" if infos else "") + f"\n{contenu.strip()}")
            if __event_emitter__:
                await __event_emitter__({"type": "citation", "data": {
                    "document": [contenu], "metadata": [{"source": source}], "source": {"name": f"[{i}] {source}"}}})
        await self._statut(__event_emitter__, f"{len(choisis)} passages trouves", True)
        return "\n\n".join(sortie)

    async def decrire_base(self, __event_emitter__=None) -> str:
        """
        Decrit les tables chiffrees de la base (finance, CAPEX, journal des imports) : nom de chaque table,
        a quoi elle sert, ses colonnes et leur sens. A appeler avant d'ecrire une requete pour requete_sql.
        """
        await self._statut(__event_emitter__, "Lecture de la structure de la base...")
        try:
            async with await self._connexion() as c:
                fiches = await (await c.execute(
                    "SELECT table_nom, description, colonnes::text, coalesce(exemples, '') FROM meta.fiches ORDER BY 1")).fetchall()
                colonnes = await (await c.execute("""
SELECT table_schema || '.' || table_name, string_agg(column_name || ' ' || data_type, ', ' ORDER BY ordinal_position)
  FROM information_schema.columns
 WHERE table_schema = ANY(%s) AND column_name NOT IN ('embedding', 'recherche')
 GROUP BY 1 ORDER BY 1""", (list(SCHEMAS),))).fetchall()
        except Exception as err:
            return f"Base injoignable : {err}"
        finally:
            await self._statut(__event_emitter__, "Structure de la base lue", True)
        sortie = ["Tables (PostgreSQL ; colonnes et types) :"] + [f"- {t} : {c}" for t, c in colonnes]
        if fiches:
            sortie.append("\nFiches descriptives :")
            for t, d, cols, ex in fiches:
                sortie.append(f"- {t} : {d}\n  colonnes : {cols}" + (f"\n  exemples : {ex}" if ex else ""))
        sortie.append("\nRappels : docs.morceaux contient le texte des documents (utiliser plutot recherche_docs) ; "
                      "meta.journal trace les imports.")
        return "\n".join(sortie)

    async def requete_sql(self, requete: str, __event_emitter__=None) -> str:
        """
        Execute une requete SQL en lecture seule (PostgreSQL) sur les tables chiffrees et rend le resultat
        sous forme de tableau. Une seule instruction SELECT (ou WITH ... SELECT), avec les noms de tables
        complets (ex. capex.projets). Appeler decrire_base d'abord pour connaitre les tables et colonnes.
        N'utiliser que les chiffres rendus : ne jamais en inventer.
        :param requete: la requete SQL SELECT a executer
        """
        q = requete.strip().rstrip(";").strip()
        if ";" in q:
            return "Refuse : une seule instruction SQL a la fois."
        if not re.match(r"(?is)^\s*(select|with)\b", q):
            return "Refuse : seules les requetes de lecture (SELECT ou WITH ... SELECT) sont permises."
        await self._statut(__event_emitter__, "Interrogation de la base...")
        n = self.valves.lignes_max
        try:
            c = await self._connexion()
        except Exception as err:
            await self._statut(__event_emitter__, "Base injoignable", True)
            return f"Base injoignable : {err}"
        try:
            async with c:
                cur = await c.execute(q)
                noms = [d.name for d in cur.description or []]
                lignes = await cur.fetchmany(n + 1)
        except Exception as err:
            await self._statut(__event_emitter__, "Erreur SQL", True)
            return f"Erreur SQL : {str(err).strip()[:800]}\nCorriger la requete (voir decrire_base) et reessayer."
        await self._statut(__event_emitter__, f"{min(len(lignes), n)} ligne(s)", True)
        if not noms:
            return "La requete n'a rien rendu."
        if not lignes:
            return "Aucune ligne (resultat vide)."

        def cellule(x):
            return ("" if x is None else str(x)).replace("|", "/").replace("\n", " ")[:200]
        tableau = ["| " + " | ".join(noms) + " |", "|" + "---|" * len(noms)]
        tableau += ["| " + " | ".join(cellule(x) for x in l) + " |" for l in lignes[:n]]
        if len(lignes) > n:
            tableau.append(f"\n(Resultat tronque a {n} lignes : affiner la requete ou utiliser GROUP BY / SUM.)")
        return "\n".join(tableau)
'''

SCRIPT_AGENT = r'''import asyncio, json, os, sys
for f in (os.environ.get("WEBUI_SECRET_KEY_FILE") or ".webui_secret_key", "/app/backend/.webui_secret_key"):
    if not os.environ.get("WEBUI_SECRET_KEY") and os.path.isfile(f):   # comme ia-studio (cle creee au 1er lancement)
        os.environ["WEBUI_SECRET_KEY"] = open(f).read().strip()

PUBLIC = [{"principal_type": "user", "principal_id": "*", "permission": "read"}]


async def principal():
    from open_webui.models.access_grants import AccessGrants
    from open_webui.models.models import Models, ModelForm, ModelMeta, ModelParams
    from open_webui.models.tools import Tools, ToolForm, ToolMeta
    from open_webui.models.users import Users
    from open_webui.utils.plugin import load_tool_module_by_id
    from open_webui.utils.tools import get_tool_specs
    p = json.loads(sys.stdin.read())
    tid, mid = p["outil"], p["agent"]
    if p["action"] == "retirer":
        if await Tools.get_tool_by_id(tid):
            await Tools.update_tool_by_id(tid, {"is_active": False})
        if await Models.get_model_by_id(mid):
            await Models.delete_model_by_id(mid)
        print("IA-RESULTAT retire")
        return
    admin = await Users.get_super_admin_user()
    if not admin:
        raise SystemExit("aucun administrateur dans Open WebUI")
    code = p["code"]
    module, frontmatter, _ = await load_tool_module_by_id(tid, content=code)
    specs = get_tool_specs(module)
    meta = ToolMeta(description=p["description_outil"], manifest=frontmatter or {})
    if await Tools.get_tool_by_id(tid):
        await Tools.update_tool_by_id(tid, {"name": p["nom_outil"], "content": code, "meta": meta.model_dump(),
                                            "specs": specs, "is_active": True}, user_id=admin.id, module=module)
        await AccessGrants.set_access_grants("tool", tid, PUBLIC)
    else:
        await Tools.insert_new_tool(admin.id, ToolForm(id=tid, name=p["nom_outil"], content=code, meta=meta,
                                                       access_grants=PUBLIC), specs, module=module)
    await Tools.update_tool_valves_by_id(tid, p["valves"])

    # Mise a jour : on garde ce que l'administrateur a ajoute dans Open WebUI (bases de connaissances,
    # autres outils, image, etiquettes, temperature...) et ses droits d'acces ; seuls la consigne,
    # la description, l'outil Base IA et l'appel d'outils natif sont remis
    ancien = await Models.get_model_by_id(mid)
    meta = ancien.meta.model_dump(exclude_none=True) if ancien else {}
    params = ancien.params.model_dump(exclude_none=True) if ancien else {"temperature": 0.2}
    meta["description"] = p["description_agent"]
    meta["toolIds"] = [tid] + [x for x in meta.get("toolIds") or [] if x != tid]
    meta["capabilities"] = {**{"citations": True, "status_updates": True, "file_upload": True, "web_search": False,
                               "image_generation": False, "code_interpreter": False, "builtin_tools": False},
                            **(meta.get("capabilities") or {}), "citations": True, "status_updates": True}
    params.update({"system": p["consigne"], "function_calling": "native"})
    form = ModelForm(id=mid, base_model_id=p["modele_base"], name=p["nom_agent"], is_active=True,
                     params=ModelParams(**params), meta=ModelMeta(**meta), access_grants=PUBLIC)
    if ancien:
        await Models.update_model_by_id(mid, form)   # droits d'acces inchanges
    else:
        await Models.insert_new_model(form, admin.id)
    print("IA-CONNAISSANCES " + str(len(meta.get("knowledge") or [])))

    # Essai : l'outil tel qu'Open WebUI va l'executer (memes reglages)
    module.valves = module.Valves(**p["valves"])
    base = await module.decrire_base()
    docs = await module.recherche_docs("essai de recherche")
    sql = await module.requete_sql("SELECT count(*) AS morceaux FROM docs.morceaux")
    print("IA-ESSAI " + json.dumps({"base": base[:600], "docs": docs[:300], "sql": sql[:300]}, ensure_ascii=False))
    print("IA-RESULTAT installe")

asyncio.run(principal())
'''


def agent(args):
    """Installe (ou retire) dans Open WebUI l'outil « Base IA » et le modele « Assistant documents »."""
    racine()
    retirer = bool(args) and args[0] == "retirer"
    if args and not retirer:
        raise Erreur("Usage : ia-base agent [retirer]")
    if subprocess.run(["docker", "inspect", "-f", "{{.State.Status}}", "open-webui"], capture_output=True,
                      text=True).stdout.strip() != "running" and not TEST:
        raise Erreur("Open WebUI n'est pas demarre.")
    p = {"action": "retirer" if retirer else "installer", "outil": ID_OUTIL, "agent": ID_AGENT}
    if not retirer:
        r = reglages()
        if not r["actif"] or (etat_conteneur() != "running" and not TEST):
            raise Erreur("La base n'est pas demarree (sudo ia-base activer).")
        c = lire_conf(SECRET)
        if not c.get("LECTURE"):
            raise Erreur("Comptes de la base absents (sudo ia-base activer).")
        p.update({"code": CODE_OUTIL, "nom_outil": "Base IA (documents et chiffres)",
                  "description_outil": "Recherche dans les documents indexes et requetes en lecture seule sur les tables chiffrees.",
                  "valves": {"port": r["port"], "mot_de_passe": c["LECTURE"]},
                  "modele_base": lire_conf(os.path.join(ETC, "vllm.conf")).get("VLLM_NOM_SERVI") or "local",
                  "nom_agent": "Assistant documents", "consigne": CONSIGNE_AGENT,
                  "description_agent": "Repond a partir des documents de l'entreprise (avec sources) et des tables chiffrees de la base (lecture seule)."})
    if TEST:
        print("[test] docker exec open-webui", p["action"], ID_OUTIL, ID_AGENT)
        return 0
    s = subprocess.run(["docker", "exec", "-i", "-w", "/app/backend", "open-webui", "python3", "-c", SCRIPT_AGENT],
                       input=json.dumps(p), capture_output=True, text=True, timeout=180)
    if "IA-RESULTAT " not in s.stdout:
        derniere = ([l for l in (s.stderr or s.stdout).strip().splitlines() if l.strip()][-1:] or ["?"])[0]
        raise Erreur(f"Open WebUI : {derniere}")
    if retirer:
        print("Outil « Base IA » desactive et modele « Assistant documents » retire d'Open WebUI.")
        return 0
    print("Open WebUI : outil « Base IA (documents et chiffres) » et modele « Assistant documents » installes,")
    print("visibles par tous les utilisateurs (base en lecture seule, compte ia_lecture).")
    for l in s.stdout.splitlines():
        if l.startswith("IA-CONNAISSANCES ") and l.split()[1] != "0":
            print(f"Bases de connaissances rattachees au modele (conservees) : {l.split()[1]}")
        if l.startswith("IA-ESSAI "):
            e = json.loads(l[9:])
            print("\nEssai de l'outil :")
            print("  structure de la base : " + ("OK" if e["base"].startswith("Tables") else e["base"][:200]))
            print("  recherche_docs       : " + e["docs"].splitlines()[0][:200])
            print("  requete_sql          : " + " ".join(e["sql"].split())[:200])
    return 0


COMMANDES = {"etat": etat, "activer": activer, "desactiver": desactiver, "appliquer": appliquer, "clients": clients,
             "identifiants": identifiants, "sauvegarder": sauvegarder, "restaurer": restaurer, "sql": sql,
             "agent": agent}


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
