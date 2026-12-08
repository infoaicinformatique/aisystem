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


COMMANDES = {"etat": etat, "activer": activer, "desactiver": desactiver, "appliquer": appliquer, "clients": clients,
             "identifiants": identifiants, "sauvegarder": sauvegarder, "restaurer": restaurer, "sql": sql}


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
