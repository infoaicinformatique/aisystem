#!/usr/bin/env python3
"""Indexation de nuit des documents (RAG) : un dossier Nextcloud est lu par WebDAV, en lecture seule,
sans copie gardee sur la station. Chaque fichier nouveau ou modifie est lu par Docling (texte,
tableaux, OCR des scans), decoupe en morceaux avec titres et pages, transforme en vecteurs
(Qwen3-Embedding) et range dans la base (docs.morceaux). Un fichier supprime sur Nextcloud
disparait de la base.

  ia-indexation etat [--json]           reglages, derniere passe, fichiers indexes, en attente, en erreur
  ia-indexation configurer --url URL --compte COMPTE --dossier DOSSIER [--debut HH:MM] [--fin HH:MM]
  ia-indexation mot-de-passe            lit le mot de passe (de preference un mot de passe d'application
                                        Nextcloud) sur l'entree standard ; garde par root seulement
  ia-indexation inventaire              compare Nextcloud et la base, sans rien changer
  ia-indexation activer | desactiver    passe de chaque nuit (IA_INDEXATION_DEBUT, 00:30 par defaut)
  ia-indexation lancer [--nuit] [--fichiers N] [--minutes M]
                                        une passe. --nuit : le modele de texte est mis en pause et Docling
                                        prend une carte graphique entiere jusqu'a IA_INDEXATION_FIN (02:00),
                                        puis le modele redemarre et est verifie. Sans --nuit : Docling sur
                                        le processeur, le modele de texte reste en service (essais de jour).
  ia-indexation retablir                remet Docling sur le processeur et redemarre le modele s'il avait
                                        ete mis en pause (automatique en fin de passe)
  ia-indexation retenter                les fichiers en erreur sont retentes a la prochaine passe (apres une
                                        correction), meme s'ils ont deja ete essayes 3 fois
  ia-indexation rapport apercu | envoyer [--si-active]
                                        rapport des documents (base, nuit passee, 24 dernieres heures, erreurs)
                                        par e-mail, chaque matin si IA_RAPPORT_RAG="oui" (/etc/ia/alertes.conf)
  ia-indexation oublier                 retire de la base tous les documents de cette source (reindexation)

Pris en compte : PDF (scans compris), Word, Excel, PowerPoint, texte, images (texte reconnu par OCR) et
archives zip (ouvertes dans un dossier temporaire, efface aussitot). Anciens formats Office (.doc, .xls,
.ppt) et OpenDocument : convertis d'abord par LibreOffice (sans interface), que Docling ne lit pas seul.
Fichiers vides (0 octet) sur Nextcloud : notes « vide », sans etre telecharges. Ignores : plans (dwg), videos...
En passe de nuit, plusieurs fichiers sont traites en meme temps (IA_INDEXATION_PARALLELE, 4 par defaut).
Passe de nuit sautee pendant une seance du studio d'images ou en mode deux modeles / images (ComfyUI) :
Docling reste alors sur le processeur et le modele de texte n'est pas arrete.
"""
import base64
import concurrent.futures
import threading
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
import zipfile

ETC = os.environ.get("IA_ETC", "/etc/ia")
STATION = os.path.join(ETC, "station.conf")
MDP = os.path.join(ETC, "indexation.mdp")
ETAT_DIR = os.environ.get("IA_INDEXATION_ETAT", "/var/lib/ia/indexation")
ETAT = os.path.join(ETAT_DIR, "etat.json")
PAUSE = "/run/ia-indexation.pause"          # present : le modele de texte a ete arrete par la passe de nuit
VERROU = "/run/lock/ia-indexation.lock"
VERROU_MOTEUR = os.environ.get("IA_VERROU_MOTEUR", "/run/lock/ia-moteur.lock")
UNITES = os.environ.get("IA_SYSTEMD_DIR", "/etc/systemd/system")
BIN = os.environ.get("IA_BIN", "/usr/local/bin")
TEST = bool(os.environ.get("IA_TEST"))

CONTENEUR_BASE = "ia-base"
ROUTEUR = "http://127.0.0.1:8100/v1"
EMBEDDINGS = "Qwen/Qwen3-Embedding-0.6B"
DOCLING_JOUR = "http://127.0.0.1:5001"
DOCLING_NUIT = "http://127.0.0.1:5002"
CONTENEUR_NUIT = "ia-docling-nuit"
IMAGE_NUIT = os.environ.get("IA_IMAGE_DOCLING_GPU", "ghcr.io/docling-project/docling-serve-cu128:v1.38.2")
MAX_TOKENS = 512                 # taille d'un morceau (tokens du modele d'embeddings)
LOT_EMBEDDINGS = 32              # textes par requete d'embeddings : le service en refuse davantage (max-client-batch-size)
# Fichiers traites en meme temps quand Docling a une carte entiere (autant de travailleurs Docling) : pendant
# qu'un fichier se telecharge ou s'ecrit dans la base, les autres occupent la carte. Docling de jour (processeur,
# un travailleur) : un fichier a la fois.


def parallele_carte():
    """IA_INDEXATION_PARALLELE (station.conf), 4 par defaut, entre 1 et 8."""
    v = os.environ.get("IA_INDEXATION_PARALLELE") or lire_conf(STATION).get("IA_INDEXATION_PARALLELE") or "4"
    return max(1, min(8, int(v))) if v.isdigit() else 4
ESSAIS_MAX = 3                   # un fichier en erreur est retente aux passes suivantes, 3 fois au plus
RELANCES_DOCLING = 5             # Docling de nuit arrete en cours de passe (memoire) : relance au plus 5 fois
MARGE_FIN_S = 12 * 60            # temps garde avant la fin de la fenetre pour redemarrer le modele

DOCUMENTS = {"pdf", "docx", "doc", "xlsx", "xls", "pptx", "ppt", "odt", "ods", "odp", "rtf", "html", "htm", "md", "csv",
             "txt", "eml"}
IMAGES = {"jpg", "jpeg", "png", "bmp", "tif", "tiff", "webp"}
ARCHIVES = {"zip"}
ZIP_MAX_OCTETS = 4 * 1024 ** 3   # contenu decompresse au plus (archive piegee : refusee au-dela)
ZIP_MAX_FICHIERS = 3000
SEPARATEUR_ZIP = " › "
# Formats que Docling n'ouvre pas : convertis par LibreOffice avant lecture
CONVERTIS = {"doc": "docx", "rtf": "docx", "odt": "docx", "xls": "xlsx", "ods": "xlsx", "ppt": "pptx", "odp": "pptx"}
TEXTE_IMAGE_MIN = 80             # une image n'est gardee que si l'OCR y lit un vrai texte           # « archive.zip › dossier/fichier.pdf »


class Erreur(Exception):
    pass


class DoclingArrete(Erreur):
    """Docling ne repond plus du tout (conteneur arrete, en general faute de memoire) : le fichier n'y est pour rien
    ou n'est que suspect ; il n'est pas compte en erreur."""


def dire(texte):
    print(f"{datetime.datetime.now():%F %T} {texte}", flush=True)


# ------------------------------------------------------------------------- reglages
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
    os.replace(tmp, chemin)


def heure(texte, defaut):
    try:
        h, m = (int(x) for x in (texte or defaut).split(":"))
        if 0 <= h < 24 and 0 <= m < 60:
            return h, m
    except ValueError:
        pass
    return heure(defaut, defaut) if texte != defaut else (0, 30)


def reglages():
    s = lire_conf(STATION)
    return {"actif": s.get("IA_INDEXATION") == "oui", "url": s.get("IA_INDEXATION_URL", "").rstrip("/"),
            "compte": s.get("IA_INDEXATION_COMPTE", ""), "dossier": s.get("IA_INDEXATION_DOSSIER", "").strip("/"),
            "debut": heure(s.get("IA_INDEXATION_DEBUT"), "00:30"), "fin": heure(s.get("IA_INDEXATION_FIN"), "02:00"),
            "groupe": s.get("IA_INDEXATION_GROUPE") or "tous"}


def racine():
    if os.geteuid() != 0 and not TEST:
        raise Erreur("A lancer avec sudo.")


def executer(*cmd, check=True, entree=None, timeout=600):
    if TEST:
        print("[test]", " ".join(cmd[:6]), flush=True)
        return ""
    r = subprocess.run(cmd, capture_output=True, text=True, input=entree, timeout=timeout)
    if check and r.returncode:
        raise Erreur(f"{os.path.basename(cmd[0])} : {(r.stderr or r.stdout).strip()[-600:] or 'echec'}")
    return r.stdout


def webhook(evenement, titre, texte="", gravite="info"):
    outil = os.path.join(BIN, "ia-webhooks")
    if os.access(outil, os.X_OK) and not TEST:
        subprocess.run([outil, "emettre", evenement, titre, texte, "--gravite", gravite],
                       capture_output=True, timeout=60)


# ------------------------------------------------------------------------- Nextcloud (WebDAV)
class Nextcloud:
    NS = {"d": "DAV:", "oc": "http://owncloud.org/ns"}

    def __init__(self, r):
        if not (r["url"] and r["compte"] and r["dossier"]):
            raise Erreur("Source non reglee : ia-indexation configurer --url ... --compte ... --dossier ...")
        try:
            mdp = open(MDP).read().strip("\n")
        except OSError:
            raise Erreur("Mot de passe absent : ia-indexation mot-de-passe")
        self.url, self.dossier = r["url"], r["dossier"]
        self.auth = "Basic " + base64.b64encode(f"{r['compte']}:{mdp}".encode()).decode()
        # Identifiant interne du compte (comptes LDAP : un UUID, pas le nom de connexion)
        d = self._json("/ocs/v2.php/cloud/user?format=json")
        self.uid = d["ocs"]["data"]["id"]
        self.base = f"/remote.php/dav/files/{self.uid}/"

    def _requete(self, chemin, methode="GET", entetes=None, corps=None, timeout=120):
        h = {"Authorization": self.auth, "OCS-APIRequest": "true", **(entetes or {})}
        r = urllib.request.Request(self.url + chemin, data=corps, method=methode, headers=h)
        try:
            return urllib.request.urlopen(r, timeout=timeout)
        except urllib.error.HTTPError as e:
            if e.code == 401:
                raise Erreur("Nextcloud refuse le compte ou le mot de passe (401).")
            raise Erreur(f"Nextcloud : HTTP {e.code} sur {urllib.parse.unquote(chemin)[-120:]}")
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise Erreur(f"Nextcloud injoignable : {e}")

    def _json(self, chemin):
        return json.load(self._requete(chemin, timeout=30))

    def lister(self):
        """Tous les fichiers du dossier : {chemin relatif: {etag, taille, modifie}} (un niveau par requete)."""
        corps = (b'<?xml version="1.0"?><d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns"><d:prop>'
                 b'<d:resourcetype/><d:getetag/><oc:size/><d:getlastmodified/></d:prop></d:propfind>')
        racine = self.base + self.dossier + "/"
        a_voir, fichiers = [racine], {}

        def lire(dossier):
            rep = self._requete(urllib.parse.quote(dossier), "PROPFIND", {"Depth": "1"}, corps)
            return ET.fromstring(rep.read()).findall("d:response", self.NS)[1:]

        with concurrent.futures.ThreadPoolExecutor(6) as groupe:   # plusieurs dossiers a la fois
            while a_voir:
                reponses, a_voir = list(groupe.map(lire, a_voir)), []
                for x in (x for rep in reponses for x in rep):
                    chemin = urllib.parse.unquote(x.find("d:href", self.NS).text)
                    if x.find(".//d:collection", self.NS) is not None:
                        a_voir.append(chemin)
                        continue
                    rel = chemin.split(racine, 1)[1]
                    fichiers[rel] = {"etag": (x.findtext(".//d:getetag", default="", namespaces=self.NS) or "").strip('"'),
                                     "taille": int(x.findtext(".//oc:size", default="0", namespaces=self.NS) or 0),
                                     "modifie": x.findtext(".//d:getlastmodified", default="", namespaces=self.NS)}
        return fichiers

    def telecharger(self, rel, destination):
        rep = self._requete(urllib.parse.quote(self.base + self.dossier + "/" + rel), timeout=600)
        with open(destination, "wb") as f:
            shutil.copyfileobj(rep, f, 1024 * 1024)


# ------------------------------------------------------------------------- base
def psql(sql, timeout=600):
    """En administrateur dans le conteneur, puis SET ROLE ia_ecriture : tables et lignes appartiennent au
    compte d'ecriture, comme pour n8n. SQL par l'entree standard."""
    return executer("docker", "exec", "-i", "-u", "postgres", CONTENEUR_BASE, "psql", "-X", "-q", "-v", "ON_ERROR_STOP=1",
                    "-d", "ia", "-At", "-F", "\t", entree="SET ROLE ia_ecriture;\n" + sql, timeout=timeout)


def litteral(texte):
    return "'" + str(texte).replace("'", "''") + "'"


SCHEMA = """
CREATE TABLE IF NOT EXISTS docs.fichiers (
  source     text NOT NULL,          -- adresse Nextcloud + dossier
  chemin     text NOT NULL,          -- chemin relatif au dossier
  etag       text,                   -- empreinte Nextcloud : change quand le fichier change
  taille     bigint,
  modifie    text,
  statut     text NOT NULL,          -- indexe, vide, ignore, erreur
  morceaux   int NOT NULL DEFAULT 0,
  pages      int,
  essais     int NOT NULL DEFAULT 0,
  message    text,
  duree_s    real,
  indexe_le  timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (source, chemin)
);
CREATE INDEX IF NOT EXISTS morceaux_fichier ON docs.morceaux (fichier);
"""


def etat_base():
    """{chemin: (etag, statut, essais)} pour la source courante."""
    r = reglages()
    lignes = psql(SCHEMA + f"SELECT chemin, coalesce(etag, ''), statut, essais FROM docs.fichiers WHERE source = {litteral(source(r))};")
    sortie = {}
    for l in lignes.splitlines():
        p = l.split("\t")
        if len(p) == 4:
            sortie[p[0]] = (p[1], p[2], int(p[3] or 0))
    return sortie


def source(r):
    return f"{r['url']}/{r['dossier']}"


def copie_texte(v):
    """Valeur pour COPY ... FROM STDIN (format texte)."""
    if v is None:
        return r"\N"
    # Caractere nul (certains PDF) : psql couperait la ligne a cet endroit (« missing data for column »)
    return (str(v).replace("\x00", "").replace("\\", "\\\\").replace("\t", "\\t").replace("\n", "\\n")
            .replace("\r", "\\r"))


def enregistrer(r, rel, info, morceaux, statut, message="", duree=0.0, pages=None):
    """Remplace les morceaux d'un fichier (et ceux des fichiers de son archive) en une transaction."""
    src = source(r)
    rubrique = rel.split("/", 1)[0] if "/" in rel else ""
    lignes = []
    for m in morceaux:
        meta = {"source": src, "pages": m["pages"], "titres": m["titres"]}
        if m.get("archive"):
            meta["archive"] = rel
        lignes.append("\t".join(copie_texte(x) for x in (
            m["fichier"], m["pages"][0] if m["pages"] else None, " > ".join(m["titres"])[:500] or None, m["type"],
            rubrique or None, r["groupe"], m["texte"], json.dumps(meta, ensure_ascii=False), info["etag"],
            "[" + ",".join(f"{x:.7g}" for x in m["vecteur"]) + "]")))
    like = rel.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + SEPARATEUR_ZIP + "%"
    sql = f"""BEGIN;
DELETE FROM docs.morceaux WHERE fichier = {litteral(rel)} OR fichier LIKE {litteral(like)};
COPY docs.morceaux (fichier, page, section, type, site, groupe, contenu, meta, empreinte, embedding) FROM STDIN;
""" + "".join(l + "\n" for l in lignes) + "\\.\n" + f"""
INSERT INTO docs.fichiers (source, chemin, etag, taille, modifie, statut, morceaux, pages, essais, message, duree_s, indexe_le)
VALUES ({litteral(src)}, {litteral(rel)}, {litteral(info['etag'])}, {int(info['taille'])}, {litteral(info['modifie'])},
        {litteral(statut)}, {len(morceaux)}, {pages if pages is not None else 'NULL'}, {1 if statut == 'erreur' else 0},
        {litteral(message[:500])}, {duree:.1f}, now())
ON CONFLICT (source, chemin) DO UPDATE SET etag = excluded.etag, taille = excluded.taille, modifie = excluded.modifie,
  statut = excluded.statut, morceaux = excluded.morceaux, pages = excluded.pages, message = excluded.message,
  duree_s = excluded.duree_s, indexe_le = now(),
  essais = CASE WHEN excluded.statut = 'erreur' AND docs.fichiers.etag IS NOT DISTINCT FROM excluded.etag
                THEN docs.fichiers.essais + 1 WHEN excluded.statut = 'erreur' THEN 1 ELSE 0 END;
COMMIT;
"""
    psql(sql, timeout=900)


def supprimer(r, chemins):
    if not chemins:
        return
    src = source(r)
    parties = []
    for rel in chemins:
        like = rel.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + SEPARATEUR_ZIP + "%"
        parties.append(f"DELETE FROM docs.morceaux WHERE fichier = {litteral(rel)} OR fichier LIKE {litteral(like)};\n"
                       f"DELETE FROM docs.fichiers WHERE source = {litteral(src)} AND chemin = {litteral(rel)};\n")
    psql("BEGIN;\n" + "".join(parties) + "COMMIT;\n", timeout=900)


def journal_base(statut, fichier, lignes, message):
    try:
        psql(f"INSERT INTO meta.journal (source, fichier, statut, lignes, message) VALUES "
             f"('ingestion', {litteral(fichier)}, {litteral(statut)}, {int(lignes)}, {litteral(message[:1000])});")
    except Erreur:
        pass


# ------------------------------------------------------------------------- Docling et embeddings
def multipart(champs, nom_fichier, contenu, type_mime):
    b = uuid.uuid4().hex
    corps = b"".join(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode() for k, v in champs)
    corps += (f'--{b}\r\nContent-Disposition: form-data; name="files"; filename="{nom_fichier}"\r\n'
              f"Content-Type: {type_mime}\r\n\r\n").encode() + contenu + f"\r\n--{b}--\r\n".encode()
    return corps, f"multipart/form-data; boundary={b}"


def decouper(docling, chemin, nom, delai):
    """Morceaux d'un fichier par Docling (HybridChunker, tokens du modele d'embeddings)."""
    ext = nom.rsplit(".", 1)[-1].lower()
    if ext == "txt":
        nom = nom[:-4] + ".md"     # texte brut : lu comme du Markdown
    champs = [("convert_do_ocr", "true"), ("convert_ocr_lang", "fr"), ("convert_ocr_lang", "en"),
              ("convert_table_mode", "accurate"), ("convert_image_export_mode", "placeholder"),
              ("convert_include_images", "false"), ("convert_document_timeout", str(int(delai))),
              ("chunking_max_tokens", str(MAX_TOKENS)), ("chunking_tokenizer", EMBEDDINGS),
              ("chunking_merge_peers", "true"), ("chunking_use_markdown_tables", "true")]
    with open(chemin, "rb") as f:
        corps, type_corps = multipart(champs, nom, f.read(), "application/octet-stream")
    r = urllib.request.Request(docling + "/v1/chunk/hybrid/file", corps, {"Content-Type": type_corps})
    try:
        rep = json.load(urllib.request.urlopen(r, timeout=delai + 120))
    except urllib.error.HTTPError as e:
        raise Erreur(f"Docling : HTTP {e.code} {e.read()[:300].decode(errors='replace')}")
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        if not sain(docling):
            raise DoclingArrete(f"Docling ne repond plus ({e})")
        raise Erreur(f"Docling : {e}")
    docs = rep.get("documents") or []
    if docs and (docs[0].get("status") or "success") not in ("success", "partial_success"):
        raise Erreur(f"Docling : {docs[0].get('status')} {str(docs[0].get('errors'))[:300]}")
    # Sans caractere nul : PostgreSQL le refuse dans le texte comme dans le JSON (\u0000)
    propre = lambda t: (t or "").replace("\x00", "").strip()
    return [{"texte": propre(c.get("text")), "titres": [propre(h) for h in c.get("headings") or [] if propre(h)],
             "pages": sorted(set(c.get("page_numbers") or []))}
            for c in rep.get("chunks") or [] if propre(c.get("text"))]


def vecteurs(textes):
    sortie = []
    for i in range(0, len(textes), LOT_EMBEDDINGS):
        corps = json.dumps({"model": EMBEDDINGS, "input": textes[i:i + LOT_EMBEDDINGS]}).encode()
        r = urllib.request.Request(ROUTEUR + "/embeddings", corps, {"Content-Type": "application/json",
                                                                    "Authorization": "Bearer local"})
        try:
            d = json.load(urllib.request.urlopen(r, timeout=300))
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise Erreur(f"Embeddings : {e}")
        sortie += [x["embedding"] for x in sorted(d["data"], key=lambda x: x["index"])]
    return sortie


def extraire_zip(chemin, dossier):
    """Archive ouverte dans un dossier temporaire : seulement les fichiers pris en compte, sans sortir du
    dossier (noms en ../ refuses), avec des limites contre les archives piegees."""
    sortie = []
    with zipfile.ZipFile(chemin) as z:
        membres = [m for m in z.infolist() if not m.is_dir()]
        if len(membres) > ZIP_MAX_FICHIERS:
            raise Erreur(f"archive de {len(membres)} fichiers (plus de {ZIP_MAX_FICHIERS})")
        if sum(m.file_size for m in membres) > ZIP_MAX_OCTETS:
            raise Erreur("archive de plus de 4 Go une fois decompressee")
        for i, m in enumerate(membres):
            nom = m.filename.replace("\\", "/")
            ext = nom.rsplit(".", 1)[-1].lower() if "." in nom.rsplit("/", 1)[-1] else ""
            if ext not in DOCUMENTS | IMAGES or ".." in nom.split("/") or nom.startswith("/"):
                continue
            cible = os.path.join(dossier, f"{i:05d}.{ext}")
            with z.open(m) as src, open(cible, "wb") as dst:
                shutil.copyfileobj(src, dst, 1024 * 1024)
            sortie.append((nom, cible))
    return sortie


def convertir(chemin, nom, tmp):
    """Ancien format Office ou OpenDocument -> format recent, par LibreOffice. Rend (chemin, nom) a lire."""
    ext = nom.rsplit(".", 1)[-1].lower() if "." in nom else ""
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if ext not in CONVERTIS or not soffice:
        return chemin, nom
    sortie = tempfile.mkdtemp(dir=tmp)
    try:
        subprocess.run([soffice, "--headless", "--norestore", "--nolockcheck", "--nodefault",
                        f"-env:UserInstallation=file://{sortie}/profil", "--convert-to", CONVERTIS[ext],
                        "--outdir", sortie, chemin], capture_output=True, timeout=300, check=False,
                       env={**os.environ, "HOME": sortie})
    except subprocess.TimeoutExpired:
        raise Erreur(f"conversion de .{ext} trop longue (LibreOffice)")
    converti = os.path.join(sortie, os.path.splitext(os.path.basename(chemin))[0] + "." + CONVERTIS[ext])
    if not os.path.isfile(converti) or not os.path.getsize(converti):
        raise Erreur(f"LibreOffice n'a pas pu convertir ce fichier .{ext}")
    return converti, nom[:-len(ext)] + CONVERTIS[ext]


def traiter(nc, docling, r, rel, info, limite):
    """Indexe un fichier. Rend (statut, nombre de morceaux, message)."""
    ext = rel.rsplit(".", 1)[-1].lower() if "." in rel.rsplit("/", 1)[-1] else ""
    t0 = time.time()
    if not info["taille"]:
        enregistrer(r, rel, info, [], "vide", "fichier vide (0 octet) sur Nextcloud")
        return "vide", 0, "fichier vide (0 octet) sur Nextcloud"
    with tempfile.TemporaryDirectory(dir=os.path.join(ETAT_DIR, "tmp")) as tmp:
        local = os.path.join(tmp, "source." + (ext or "bin"))
        nc.telecharger(rel, local)
        if ext in ARCHIVES:
            dossier = os.path.join(tmp, "archive")
            os.makedirs(dossier)
            elements = [(rel + SEPARATEUR_ZIP + nom, chemin, nom) for nom, chemin in extraire_zip(local, dossier)]
            os.remove(local)
        else:
            elements = [(rel, local, rel.rsplit("/", 1)[-1])]
        morceaux, erreurs = [], []
        for fichier, chemin, nom in elements:
            reste = limite - time.time()
            if reste < 60:
                raise Erreur("fin de la fenetre atteinte pendant le fichier (repris la prochaine fois)")
            try:
                # Docling de jour : il abandonne une requete apres 900 s (DOCLING_SERVE_MAX_SYNC_WAIT)
                plafond = 840 if docling == DOCLING_JOUR else 1800
                type_origine = nom.rsplit(".", 1)[-1].lower()
                chemin, nom = convertir(chemin, nom, tmp)
                trouves = decouper(docling, chemin, nom, min(plafond, reste - 30))
                if nom.rsplit(".", 1)[-1].lower() in IMAGES and sum(len(m["texte"]) for m in trouves) < TEXTE_IMAGE_MIN:
                    trouves = []          # photo, logo : quelques lettres reconnues ne font pas un document
                for m in trouves:
                    m.update(fichier=fichier, type=type_origine, archive=fichier != rel)
                    morceaux.append(m)
            except Erreur as e:
                if fichier == rel or isinstance(e, DoclingArrete):
                    raise
                erreurs.append(f"{nom} : {e}")   # un fichier illisible n'empeche pas le reste de l'archive
    if not morceaux:
        enregistrer(r, rel, info, [], "vide", "; ".join(erreurs)[:500] or "aucun texte trouve", time.time() - t0)
        return "vide", 0, "aucun texte"
    for m, v in zip(morceaux, vecteurs([m["texte"] for m in morceaux])):
        m["vecteur"] = v
    pages = max((p for m in morceaux for p in m["pages"]), default=None)
    enregistrer(r, rel, info, morceaux, "indexe", "; ".join(erreurs)[:500], time.time() - t0, pages)
    return "indexe", len(morceaux), f"{len(morceaux)} morceaux" + (f", {len(erreurs)} element(s) illisible(s)" if erreurs else "")


def pris_en_compte(rel):
    ext = rel.rsplit(".", 1)[-1].lower() if "." in rel.rsplit("/", 1)[-1] else ""
    return ext in DOCUMENTS | IMAGES | ARCHIVES


def a_faire(distant, base):
    """Fichiers a (re)indexer, les plus petits d'abord : chaque nuit avance le plus possible."""
    liste = []
    for rel, info in distant.items():
        if not pris_en_compte(rel):
            continue
        connu = base.get(rel)
        if connu is None or connu[0] != info["etag"] or (connu[1] == "erreur" and (connu[2] < ESSAIS_MAX or not info["taille"])):
            liste.append(rel)
    return sorted(liste, key=lambda x: distant[x]["taille"])


# ------------------------------------------------------------------------- moteur et Docling de nuit
def service_actif(nom):
    return not TEST and subprocess.run(["systemctl", "is-active", "--quiet", nom]).returncode == 0


def conteneur_actif(nom):
    if TEST:
        return False
    r = subprocess.run(["docker", "inspect", "-f", "{{.State.Status}}", nom], capture_output=True, text=True)
    return r.stdout.strip() == "running"


def sain(url, chemin="/health", delai=5):
    try:
        return urllib.request.urlopen(url + chemin, timeout=delai).status == 200
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


def mode_ordinaire():
    """La pause du modele n'est faite que dans la configuration ordinaire (un modele sur les cartes)."""
    if os.path.exists(os.environ.get("IA_NUIT_ACTIF", "/run/ia-nuit.json")):
        return "nuit d'indexation (ia-nuit) : les cartes sont reservees a Atlas"
    if service_actif("ia-studio"):
        return "seance du studio d'images en cours"
    if service_actif("vllm2"):
        return "mode deux modeles"
    if conteneur_actif("ia-images"):
        return "generation d'images (ComfyUI) en service"
    if not service_actif("vllm"):
        return "modele de texte arrete"
    return ""


def demarrer_docling_nuit():
    """Docling sur la seconde carte, entiere (le modele de texte est arrete ; les embeddings restent sur la premiere) ; supprime a la fin, jamais relance seul."""
    executer("docker", "rm", "-f", CONTENEUR_NUIT, check=False)
    if not TEST and subprocess.run(["docker", "image", "inspect", IMAGE_NUIT], capture_output=True).returncode:
        dire(f"Telechargement de l'image Docling pour carte graphique ({IMAGE_NUIT})...")
        executer("docker", "pull", "-q", IMAGE_NUIT, timeout=3600)
    executer("docker", "run", "-d", "--name", CONTENEUR_NUIT, "--gpus", "device=1", "--memory", "48g",
             "-p", "127.0.0.1:5002:5001", "-e", "DOCLING_SERVE_ENABLE_UI=false", "-e", "DOCLING_DEVICE=cuda",
             "-e", "DOCLING_SERVE_MAX_SYNC_WAIT=1900", "-e", f"DOCLING_SERVE_ENG_LOC_NUM_WORKERS={parallele_carte()}",
             "-e", "DOCLING_PERF_PAGE_BATCH_SIZE=16", IMAGE_NUIT)
    fin = time.time() + 900
    while time.time() < fin and not TEST:
        if sain(DOCLING_NUIT):
            return True
        if not conteneur_actif(CONTENEUR_NUIT):
            break
        time.sleep(5)
    return TEST


def arreter_docling_nuit():
    executer("docker", "rm", "-f", CONTENEUR_NUIT, check=False)


def moteur_verifie(limite=1800):
    """Le modele de texte repond (sante, puis une vraie reponse)."""
    fin = time.time() + limite
    while time.time() < fin:
        if sain("http://127.0.0.1:8000"):
            corps = json.dumps({"model": "local", "max_tokens": 10, "messages": [{"role": "user", "content": "Reponds juste : OK"}],
                                "chat_template_kwargs": {"enable_thinking": False}}).encode()
            try:
                d = json.load(urllib.request.urlopen(urllib.request.Request(
                    "http://127.0.0.1:8000/v1/chat/completions", corps, {"Content-Type": "application/json"}), timeout=120))
                if (d["choices"][0]["message"].get("content") or "").strip():
                    return True
            except (urllib.error.URLError, TimeoutError, OSError, KeyError, ValueError):
                pass
        if not service_actif("vllm"):
            executer("systemctl", "start", "vllm", check=False)
        time.sleep(15)
    return False


def retablir(args=None):
    """Fin de la passe de nuit (aussi ExecStopPost du service) : Docling de nuit supprime, modele relance."""
    racine()
    arreter_docling_nuit()
    if not os.path.exists(PAUSE):
        return 0
    dire("Redemarrage du modele de texte...")
    executer("systemctl", "start", "vllm", check=False)
    if TEST or moteur_verifie():
        os.remove(PAUSE)
        dire("Modele de texte pret.")
        webhook("moteur.pret", "Modèle de texte de retour après l'indexation de nuit")
        return 0
    dire("ATTENTION : le modele de texte ne repond pas apres l'indexation (journalctl -u vllm).")
    webhook("alerte.nouvelle", "Le modèle de texte ne redémarre pas après l'indexation de nuit",
            "Voir journalctl -u vllm ; relancer : sudo systemctl restart vllm", "critique")
    return 1


# ------------------------------------------------------------------------- commandes
ETAT_NUIT = os.path.join(ETAT_DIR, "nuit.json")   # derniere passe de nuit (les essais de jour ne l'ecrasent pas)


def lire_etat(chemin=ETAT):
    try:
        with open(chemin) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def ecrire_etat(e, chemin=ETAT):
    os.makedirs(ETAT_DIR, exist_ok=True)
    with open(chemin + ".tmp", "w") as f:
        json.dump(e, f, ensure_ascii=False, indent=1)
    os.replace(chemin + ".tmp", chemin)


def compter():
    r = reglages()
    try:
        lignes = psql(SCHEMA + f"SELECT statut, count(*), coalesce(sum(morceaux), 0) FROM docs.fichiers "
                      f"WHERE source = {litteral(source(r))} GROUP BY 1;")
    except Erreur as e:
        return {"erreur": str(e)[-200:]}
    c = {}
    for l in lignes.splitlines():
        p = l.split("\t")
        if len(p) == 3:
            c[p[0]] = {"fichiers": int(p[1]), "morceaux": int(p[2])}
    return c


def etat(args):
    r = reglages()
    e = {"actif": r["actif"], "url": r["url"], "compte": r["compte"], "dossier": r["dossier"],
         "fenetre": f"{r['debut'][0]:02d}:{r['debut'][1]:02d}-{r['fin'][0]:02d}:{r['fin'][1]:02d}",
         "mot_de_passe": os.path.exists(MDP), "derniere_passe": lire_etat(), "base": compter() if os.geteuid() == 0 else {}}
    if "--json" in args:
        print(json.dumps(e, ensure_ascii=False))
        return 0
    print(f"Indexation de nuit : {'activee' if r['actif'] else 'desactivee'}, fenetre {e['fenetre']}.")
    print(f"Source : {r['url'] or '?'} , dossier « {r['dossier'] or '?'} », compte {r['compte'] or '?'}"
          f" (mot de passe {'present' if e['mot_de_passe'] else 'ABSENT'}).")
    for statut, c in sorted(e["base"].items()):
        if isinstance(c, dict):
            print(f"  {statut:8} {c['fichiers']:6} fichiers  {c['morceaux']:8} morceaux")
    d = e["derniere_passe"]
    if d:
        print(f"Derniere passe : {d.get('debut', '?')} -> {d.get('fin', 'en cours')}, {d.get('resume', '')}")
    return 0


def configurer(args):
    racine()
    valeurs, i = {}, 0
    cles = {"--url": "IA_INDEXATION_URL", "--compte": "IA_INDEXATION_COMPTE", "--dossier": "IA_INDEXATION_DOSSIER",
            "--debut": "IA_INDEXATION_DEBUT", "--fin": "IA_INDEXATION_FIN", "--groupe": "IA_INDEXATION_GROUPE"}
    while i < len(args):
        if args[i] not in cles or i + 1 >= len(args):
            raise Erreur(f"Option inconnue ou sans valeur : {args[i]}")
        v = args[i + 1].strip()
        if any(c in v for c in '"\n\\$`'):
            raise Erreur(f"Caractere refuse dans {args[i]}.")
        if args[i] in ("--debut", "--fin") and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", v):
            raise Erreur(f"Heure invalide : {v} (HH:MM).")
        if args[i] == "--url" and not v.startswith("https://"):
            raise Erreur("Adresse en https:// seulement.")
        valeurs[cles[args[i]]] = v.rstrip("/") if args[i] == "--url" else v
        i += 2
    if not valeurs:
        raise Erreur("Rien a regler (voir l'aide).")
    fixer(STATION, valeurs)
    if reglages()["actif"]:
        ecrire_unites()
    print("Reglages enregistres.")
    return 0


def mot_de_passe(args):
    racine()
    mdp = sys.stdin.readline().strip("\r\n")
    if not mdp or "\n" in mdp:
        raise Erreur("Mot de passe vide (il est lu sur l'entree standard).")
    ancien = os.umask(0o077)
    try:
        with open(MDP + ".tmp", "w") as f:
            f.write(mdp)
        os.chmod(MDP + ".tmp", 0o600)
        os.replace(MDP + ".tmp", MDP)
    finally:
        os.umask(ancien)
    nc = Nextcloud(reglages())
    print(f"Mot de passe enregistre ; connexion a Nextcloud verifiee (compte {nc.uid}).")
    return 0


def inventaire(args):
    racine()
    r = reglages()
    distant = Nextcloud(r).lister()
    base = etat_base()
    faire = a_faire(distant, base)
    disparus = [x for x in base if x not in distant]
    ignores = [x for x in distant if not pris_en_compte(x)]
    print(f"Nextcloud : {len(distant)} fichiers ({sum(x['taille'] for x in distant.values()) / 1e9:.2f} Go), "
          f"dont {len(ignores)} non pris en compte (plans, videos...).")
    print(f"Base : {len(base)} fichiers connus.")
    print(f"A indexer : {len(faire)} ({sum(distant[x]['taille'] for x in faire) / 1e9:.2f} Go) ; "
          f"a retirer (supprimes sur Nextcloud) : {len(disparus)}.")
    return 0


def lancer(args):
    racine()
    import fcntl
    nuit = "--nuit" in args
    max_fichiers = int(args[args.index("--fichiers") + 1]) if "--fichiers" in args else None
    minutes = int(args[args.index("--minutes") + 1]) if "--minutes" in args else None
    r = reglages()
    if nuit and not r["actif"]:
        dire("Indexation desactivee : rien a faire.")
        return 0
    os.makedirs(os.path.join(ETAT_DIR, "tmp"), exist_ok=True)
    verrou = open(VERROU, "w")
    try:
        fcntl.flock(verrou, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise Erreur("Une passe d'indexation est deja en cours.")
    maintenant = datetime.datetime.now()
    if nuit:
        fin = maintenant.replace(hour=r["fin"][0], minute=r["fin"][1], second=0, microsecond=0)
        if fin <= maintenant:
            fin += datetime.timedelta(days=1)
        if fin - maintenant > datetime.timedelta(hours=12):
            dire("Hors de la fenetre de nuit : rien a faire.")
            return 0
        limite = fin.timestamp() - MARGE_FIN_S
    else:
        limite = time.time() + 60 * (minutes or 60)
    e = {"debut": f"{maintenant:%F %T}", "nuit": nuit, "carte": False, "indexes": 0, "vides": 0, "erreurs": 0,
         "retires": 0, "morceaux": 0, "pages": 0}
    ecrire_etat(e)
    for s in ("ia-base",):
        if not conteneur_actif(s) and not TEST:
            raise Erreur("La base n'est pas demarree (sudo ia-base activer).")
    if not TEST and not sain("http://127.0.0.1:8002"):
        raise Erreur("Le service d'embeddings ne repond pas (ia-services etat).")
    nc = Nextcloud(r)
    dire(f"Lecture du dossier « {r['dossier']} » sur Nextcloud...")
    distant = nc.lister()
    base = etat_base()
    disparus = [x for x in base if x not in distant]
    supprimer(r, disparus)
    e["retires"] = len(disparus)
    faire = a_faire(distant, base)
    if max_fichiers:
        faire = faire[:max_fichiers]
    dire(f"{len(distant)} fichiers sur Nextcloud, {len(faire)} a indexer, {len(disparus)} retire(s) de la base.")
    docling, verrou_moteur = DOCLING_JOUR, None
    try:
        if faire and nuit:
            raison = mode_ordinaire()
            if raison:
                dire(f"Pas de pause du modele de texte ({raison}) : Docling reste sur le processeur.")
            else:
                verrou_moteur = open(VERROU_MOTEUR, "w")
                try:
                    fcntl.flock(verrou_moteur, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    verrou_moteur = None
                    dire("Une autre operation sur le moteur est en cours : Docling reste sur le processeur.")
                if verrou_moteur:
                    dire("Pause du modele de texte ; Docling sur une carte graphique entiere.")
                    open(PAUSE, "w").write(f"{datetime.datetime.now():%F %T}\n")
                    executer("systemctl", "stop", "vllm", check=False, timeout=300)
                    if demarrer_docling_nuit():
                        docling, e["carte"] = DOCLING_NUIT, True
                    else:
                        dire("Docling ne demarre pas sur la carte : processeur, et le modele de texte revient.")
                        arreter_docling_nuit()
                        retablir()
        if not TEST and not sain(docling):
            raise Erreur("Docling ne repond pas (ia-services etat).")
        paralleles = parallele_carte() if e["carte"] else 1
        if paralleles > 1:
            dire(f"{paralleles} fichiers traites en meme temps.")
        compte, garde = [0], threading.Lock()
        arrets = {}            # fichier -> nombre de fois ou Docling s'est arrete pendant sa lecture
        repris = []            # fichiers a reprendre apres la relance de Docling
        panne = [False]        # Docling s'est arrete : plus rien n'est engage avant sa relance

        def un_fichier(rel, seul=False):
            info = distant[rel]
            try:
                statut, nb, msg = traiter(nc, docling, r, rel, info, limite)
            except DoclingArrete as err:
                with garde:
                    panne[0] = True
                    arrets[rel] = arrets.get(rel, 0) + 1
                    if seul or arrets[rel] >= 2:
                        # Lu seul et Docling s'arrete encore : c'est ce fichier qui le fait tomber
                        statut, nb, msg = "erreur", 0, f"Docling s'arrete sur ce fichier (memoire) : {err}"[:400]
                    else:
                        repris.append(rel)
                        return
                try:
                    enregistrer(r, rel, info, [], "erreur", msg)
                except Erreur:
                    pass
            except (Erreur, zipfile.BadZipFile, OSError, ValueError) as err:
                statut, nb, msg = "erreur", 0, str(err)[:400]
                try:
                    enregistrer(r, rel, info, [], "erreur", msg)
                except Erreur:
                    pass
            with garde:
                compte[0] += 1
                e["indexes" if statut == "indexe" else "vides" if statut == "vide" else "erreurs"] += 1
                e["morceaux"] += nb
                dire(f"[{compte[0]}/{len(faire)}] {statut:7} {rel} : {msg}")
                if compte[0] % 10 == 0:
                    ecrire_etat(e)

        # Un nouveau fichier n'est commence que s'il reste du temps ; ceux en cours se terminent.
        # Si Docling s'arrete (memoire), plus rien n'est engage : les fichiers en cours finissent, Docling est
        # relance, puis ceux qui etaient en cours passent un par un (l'un d'eux l'a sans doute fait tomber).
        with concurrent.futures.ThreadPoolExecutor(paralleles) as groupe:
            en_cours, suivants, seuls, relances = set(), iter(faire), [], 0
            while True:
                while not panne[0] and time.time() <= limite - 60:
                    if seuls:
                        if en_cours:
                            break
                        en_cours.add(groupe.submit(un_fichier, seuls.pop(0), True))
                        break
                    if len(en_cours) >= paralleles:
                        break
                    rel = next(suivants, None)
                    if rel is None:
                        break
                    en_cours.add(groupe.submit(un_fichier, rel))
                if not en_cours:
                    if not panne[0]:
                        break
                    if not e["carte"] or relances >= RELANCES_DOCLING or time.time() > limite - 300:
                        dire(f"Docling s'est arrete ; {len(repris) + len(seuls)} fichier(s) seront repris la prochaine fois.")
                        break
                    relances += 1
                    dire(f"Docling s'est arrete (memoire probablement) : relance {relances}/{RELANCES_DOCLING}"
                         + (f", puis {len(repris)} fichier(s) repris un par un." if repris else "."))
                    if not demarrer_docling_nuit():
                        dire("Docling ne redemarre pas : la suite sera traitee la prochaine fois.")
                        break
                    seuls += repris
                    repris.clear()
                    panne[0] = False
                    continue
                _, en_cours = concurrent.futures.wait(en_cours, return_when=concurrent.futures.FIRST_COMPLETED)
            e["relances_docling"] = relances
            if compte[0] < len(faire):
                dire("Fin de la fenetre : la suite sera traitee la prochaine fois.")
    finally:
        if e["carte"] or os.path.exists(PAUSE):
            retablir()
        if verrou_moteur:
            verrou_moteur.close()
        e["fin"] = f"{datetime.datetime.now():%F %T}"
        try:
            restants = len(a_faire(distant, etat_base())) if not TEST else 0
        except Erreur:
            restants = "?"
        e["restants"] = restants
        e["resume"] = (f"{e['indexes']} indexe(s), {e['vides']} sans texte, {e['erreurs']} en erreur, "
                       f"{e['retires']} retire(s), {e['morceaux']} morceaux ; reste {restants} fichier(s)"
                       + (" ; Docling sur carte" if e["carte"] else ""))
        ecrire_etat(e)
        if nuit:
            ecrire_etat(e, ETAT_NUIT)
        journal_base("erreur" if e["erreurs"] and not e["indexes"] else "importe", r["dossier"],
                     e["morceaux"], e["resume"])
        dire("Passe terminee : " + e["resume"] + ".")
        if nuit and (e["indexes"] or e["erreurs"] or e["retires"]):
            webhook("indexation.terminee", "Indexation de nuit terminée", e["resume"], "alerte" if e["erreurs"] else "info")
    return 0


def retenter(args):
    racine()
    n = psql(SCHEMA + f"UPDATE docs.fichiers SET essais = 0 WHERE source = {litteral(source(reglages()))} "
             "AND statut = 'erreur' RETURNING 1;").split().count("1")
    print(f"{n} fichier(s) en erreur seront retentes a la prochaine passe.")
    return 0


# ------------------------------------------------------------------------- rapport quotidien
RAPPORTS = os.path.join(ETAT_DIR, "rapports")


def nombre(n):
    return f"{n:,}".replace(",", " ") if isinstance(n, int) else str(n)


def collecter_rapport():
    """Chiffres de la base pour la source, en une requete (chaque ligne porte son etiquette)."""
    src = litteral(source(reglages()))
    lignes = psql(SCHEMA + f"""
SELECT 'T', statut, count(*), coalesce(sum(morceaux), 0), coalesce(sum(pages), 0) FROM docs.fichiers WHERE source = {src} GROUP BY 2;
SELECT 'J', statut, count(*), coalesce(sum(morceaux), 0), coalesce(sum(pages), 0) FROM docs.fichiers
  WHERE source = {src} AND indexe_le > now() - interval '24 hours' GROUP BY 2;
SELECT 'R', CASE WHEN position('/' in chemin) > 0 THEN split_part(chemin, '/', 1) ELSE '(racine)' END,
  count(*) FILTER (WHERE statut = 'indexe'), coalesce(sum(morceaux), 0), 0 FROM docs.fichiers WHERE source = {src}
  GROUP BY 2 ORDER BY 4 DESC LIMIT 15;
SELECT 'N', chemin, morceaux, coalesce(pages, 0), 0 FROM docs.fichiers
  WHERE source = {src} AND statut = 'indexe' AND indexe_le > now() - interval '24 hours' ORDER BY morceaux DESC LIMIT 15;
SELECT 'E', chemin, essais, 0, regexp_replace(left(coalesce(message, ''), 160), '\\s+', ' ', 'g') FROM docs.fichiers
  WHERE source = {src} AND statut = 'erreur' ORDER BY indexe_le DESC LIMIT 20;
SELECT 'B', '', count(*), 0, pg_size_pretty(pg_total_relation_size('docs.morceaux')) FROM docs.morceaux;
""", timeout=120)
    d = {"T": {}, "J": {}, "R": [], "N": [], "E": [], "B": None}
    for l in lignes.splitlines():
        p = l.split("\t")
        if len(p) != 5 or p[0] not in d:
            continue
        if p[0] in "TJ":
            d[p[0]][p[1]] = (int(p[2]), int(p[3]), int(p[4]))
        elif p[0] == "B":
            d["B"] = (int(p[2]), p[4])
        else:
            d[p[0]].append(p[1:])
    return d


def texte_rapport():
    r, d, e = reglages(), collecter_rapport(), lire_etat()
    n = lire_etat(ETAT_NUIT) or (e if e.get("nuit") else {})
    t, j = d["T"], d["J"]
    val = lambda tab, s, i=0: tab.get(s, (0, 0, 0))[i]
    traites = sum(val(t, s) for s in t)
    restants = e.get("restants") if isinstance(e.get("restants"), int) else None
    l = [f"Documents de « {r['dossier']} » ({r['url']}) : indexation de nuit "
         f"{'activée' if r['actif'] else 'DÉSACTIVÉE'}, {r['debut'][0]:02d}:{r['debut'][1]:02d}-{r['fin'][0]:02d}:{r['fin'][1]:02d}.", ""]
    l += ["DANS LA BASE",
          f"  Fichiers indexés      : {nombre(val(t, 'indexe'))} ({nombre(val(t, 'indexe', 2))} pages, "
          f"{nombre(val(t, 'indexe', 1))} morceaux)",
          f"  Sans texte ou vides   : {nombre(val(t, 'vide'))}",
          f"  En erreur             : {nombre(val(t, 'erreur'))}"]
    if restants is not None:
        avance = 100 * traites / (traites + restants) if traites + restants else 100
        l.append(f"  Restant à indexer     : {nombre(restants)} ({avance:.0f} % fait)")
        par_nuit = n.get("indexes", 0) + n.get("vides", 0) + n.get("erreurs", 0)
        if restants and par_nuit:
            l.append(f"  Encore environ {-(-restants // par_nuit)} nuit(s) au rythme de la dernière "
                     "(les fichiers restants sont les plus gros : sans doute davantage)")
    if d["B"]:
        l.append(f"  Toute la base (toutes sources) : {nombre(d['B'][0])} morceaux, {d['B'][1]}")
    l += ["", "DERNIÈRE NUIT"]
    if n.get("debut"):
        l.append(f"  {n['debut']} -> {n.get('fin', 'en cours')} (Docling "
                 f"{'sur carte graphique' if n.get('carte') else 'sur le processeur, modèle de texte non mis en pause'})")
        l.append(f"  {n.get('resume', '')}")
    else:
        l.append("  aucune passe de nuit pour le moment")
    if e.get("debut") and not e.get("nuit") and e.get("debut", "") > n.get("debut", ""):
        l.append(f"  Puis essai de jour le {e['debut']} : {e.get('resume', '')}")
    l += ["", "CES DERNIÈRES 24 HEURES",
          f"  Indexés : {nombre(val(j, 'indexe'))} fichiers, {nombre(val(j, 'indexe', 2))} pages, {nombre(val(j, 'indexe', 1))} morceaux ; "
          f"sans texte : {nombre(val(j, 'vide'))} ; en erreur : {nombre(val(j, 'erreur'))}"]
    if d["N"]:
        l.append("  Les plus gros documents ajoutés :")
        l += [f"    - {c} ({m} morceaux{', ' + p + ' pages' if p != '0' else ''})" for c, m, p, _ in d["N"]]
    if d["R"]:
        l += ["", "PAR RUBRIQUE (fichiers indexés, morceaux)"]
        l += [f"  {nom[:60]:60} {int(n):6} {int(m):8}" for nom, n, m, _ in d["R"]]
    if d["E"]:
        l += ["", f"FICHIERS EN ERREUR ({nombre(val(t, 'erreur'))})"]
        l += [f"  - {c} ({e_} essai(s)) : {msg}" for c, e_, _, msg in d["E"]]
        l.append("  Après une correction : sudo ia-indexation retenter")
    l += ["", "Détail : sudo ia-indexation etat ; journal : journalctl -u ia-indexation"]
    return "\n".join(l), ("alerte" if val(t, "erreur") > 20 or (n.get("erreurs")
                                                                   and not n.get("indexes")) else "info")


def rapport(args):
    racine()
    action = args[0] if args else "apercu"
    corps, gravite = texte_rapport()
    if action == "apercu":
        print(corps)
        return 0
    if action != "envoyer":
        raise Erreur("rapport apercu | envoyer [--si-active]")
    conf = lire_conf(os.path.join(ETC, "alertes.conf"))
    if "--si-active" in args and conf.get("IA_RAPPORT_RAG") != "oui":
        print("Rapport des documents desactive (IA_RAPPORT_RAG dans /etc/ia/alertes.conf).")
        return 0
    os.makedirs(RAPPORTS, exist_ok=True)
    with open(os.path.join(RAPPORTS, f"documents-{datetime.date.today():%Y-%m-%d}.txt"), "w") as f:
        f.write(corps + "\n")
    for ancien in sorted(os.listdir(RAPPORTS))[:-31]:
        os.remove(os.path.join(RAPPORTS, ancien))
    dest = conf.get("IA_RAPPORT_RAG_A") or conf.get("IA_ALERTES_SMTP_A")
    if not conf.get("IA_ALERTES_SMTP_SERVEUR") or not dest:
        raise Erreur("E-mail non configure : console, onglet « Securite & alertes », section E-mail "
                     f"(rapport garde dans {RAPPORTS}).")
    from importlib.machinery import SourceFileLoader
    alertes = SourceFileLoader("ia_alertes", os.path.join(BIN, "ia-alertes")).load_module()
    titre = f"IA-Station : documents, rapport du {datetime.date.today():%d/%m/%Y}"
    try:
        alertes.envoyer_email({**conf, "IA_ALERTES_SMTP_A": dest}, titre, corps, gravite)
    except Exception as err:      # serveur, identifiants, reseau : message clair pour la console
        raise Erreur(f"Envoi refuse ({type(err).__name__} : {err})")
    print(f"Rapport envoye a {dest}.")
    return 0


def oublier(args):
    racine()
    r = reglages()
    src = source(r)
    psql(SCHEMA + f"""BEGIN;
DELETE FROM docs.morceaux WHERE meta->>'source' = {litteral(src)};
DELETE FROM docs.fichiers WHERE source = {litteral(src)};
COMMIT;""", timeout=1800)
    print(f"Documents de « {r['dossier']} » retires de la base : ils seront reindexes aux prochaines passes.")
    return 0


# ------------------------------------------------------------------------- planification
def ecrire_unites():
    r = reglages()
    h, m = r["debut"]
    service = f"""[Unit]
Description=IA-Station : indexation de nuit des documents (RAG)
After=docker.service vllm.service
[Service]
Type=oneshot
ExecStart={BIN}/ia-indexation lancer --nuit
ExecStopPost={BIN}/ia-indexation retablir
# La passe s'arrete d'elle-meme a l'heure de fin ; le delai couvre aussi une passe lancee a la main en journee
TimeoutStartSec=14h
# Fin de passe : le modele de texte redemarre et doit repondre (plusieurs minutes)
TimeoutStopSec=35min
Nice=5
"""
    minuteur = f"""[Unit]
Description=IA-Station : indexation de nuit des documents a {h:02d}:{m:02d}
[Timer]
OnCalendar=*-*-* {h:02d}:{m:02d}:00
Persistent=false
[Install]
WantedBy=timers.target
"""
    for nom, texte in (("ia-indexation.service", service), ("ia-indexation.timer", minuteur)):
        with open(os.path.join(UNITES, nom), "w") as f:
            f.write(texte)
    executer("systemctl", "daemon-reload", check=False)


def activer(args):
    racine()
    r = reglages()
    Nextcloud(r)          # source et mot de passe verifies avant d'activer
    fixer(STATION, {"IA_INDEXATION": "oui"})
    ecrire_unites()
    executer("systemctl", "enable", "--now", "ia-indexation.timer")
    if not TEST and subprocess.run(["docker", "image", "inspect", IMAGE_NUIT], capture_output=True).returncode:
        print("Telechargement de l'image Docling pour carte graphique (environ 12 Go, une fois)...", flush=True)
        executer("docker", "pull", "-q", IMAGE_NUIT, timeout=3600)
    h, m = r["debut"]
    print(f"Indexation de nuit activee : chaque nuit a {h:02d}:{m:02d}, jusqu'a {r['fin'][0]:02d}:{r['fin'][1]:02d}.")
    return 0


def desactiver(args):
    racine()
    fixer(STATION, {"IA_INDEXATION": "non"})
    executer("systemctl", "disable", "--now", "ia-indexation.timer", check=False)
    print("Indexation de nuit desactivee (les documents deja indexes restent dans la base).")
    return 0


COMMANDES = {"etat": etat, "configurer": configurer, "mot-de-passe": mot_de_passe, "inventaire": inventaire,
             "activer": activer, "desactiver": desactiver, "lancer": lancer, "retablir": retablir, "retenter": retenter, "rapport": rapport, "oublier": oublier}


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
