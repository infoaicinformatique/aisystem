#!/usr/bin/env python3
"""Serveur MCP d'IA-Station (dans le conteneur ia-mcp, lance par ia-mcp) : donne aux modeles l'acces a
vos fichiers, a vos agendas et a vos bases de donnees, en lecture seule sauf dossier ouvert en ecriture.

Protocole MCP « Streamable HTTP » sur http://127.0.0.1:8300/mcp, jeton exige (Authorization: Bearer).
Utilise par Open WebUI (outils des discussions) et, si l'acces distant est ouvert, par les clients MCP
(Claude Desktop, Cursor, VS Code...) via https://<machine>/mcp.

Reglages : /config/mcp.json (copie de /etc/ia/mcp.json), dossiers montes dans /donnees/<nom>,
fichiers SQLite dans /bases/<nom>/. Les outils proposes dependent de ce qui est configure.
"""
import datetime as dt
import fnmatch
import hmac
import json
import os
import re
import sqlite3
import sys
import time
import urllib.request

CONFIG = os.environ.get("IA_MCP_CONFIG", "/config/mcp.json")
DONNEES = os.environ.get("IA_MCP_DONNEES", "/donnees")
BASES = os.environ.get("IA_MCP_BASES", "/bases")
PORT = int(os.environ.get("IA_MCP_PORT", "8300"))
JETON = os.environ.get("IA_MCP_JETON", "")

LECTURE_MAX = 40000        # caracteres renvoyes par lecture (la suite avec « depuis »)
FICHIER_MAX = 50 * 2**20   # octets : au-dela, fichier non lu
LISTE_MAX = 300
RECHERCHE_MAX = 40
LIGNES_MAX = 200           # lignes renvoyees par une requete SQL
CELLULE_MAX = 500
SQL_DELAI_S = 30
AGENDA_CACHE_S = 300
TEXTE = {".txt", ".md", ".csv", ".tsv", ".json", ".xml", ".yaml", ".yml", ".html", ".htm", ".log", ".ini",
         ".conf", ".py", ".js", ".ts", ".sh", ".sql", ".rst", ".tex", ".css", ".java", ".c", ".h", ".cpp",
         ".go", ".rs", ".php", ".rb", ".toml", ".srt", ".vtt", ".eml"}


try:
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:   # hors du conteneur (tests)
    ToolError = Exception


class Refus(ToolError):
    """Erreur expliquee au modele (le message lui est transmis pour qu'il corrige sa demande)."""


def charger_config():
    try:
        with open(CONFIG, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


# ------------------------------------------------------------------------------------ fichiers
def dossier_de(conf, chemin):
    """(entree de configuration, chemin reel) pour « nom/sous/chemin », sans sortir du dossier."""
    chemin = str(chemin or "").strip().strip("/")
    if not chemin:
        raise Refus("Indiquez un dossier : " + ", ".join(d["nom"] for d in conf.get("dossiers", [])))
    nom, _, reste = chemin.partition("/")
    d = next((d for d in conf.get("dossiers", []) if d["nom"] == nom), None)
    if not d:
        raise Refus(f"Dossier inconnu « {nom} ». Dossiers : " + ", ".join(x["nom"] for x in conf.get("dossiers", [])))
    racine = os.path.realpath(os.path.join(DONNEES, nom))
    reel = os.path.realpath(os.path.join(racine, reste))
    if not dans(reel, racine):
        raise Refus("Chemin hors du dossier partagé.")
    return d, racine, reel


def dans(reel, racine):
    return reel == racine or reel.startswith(racine + os.sep)


def relatif(nom, racine, reel):
    r = os.path.relpath(reel, racine)
    return nom if r == "." else f"{nom}/{r}"


def taille_lisible(n):
    for u in ("o", "Ko", "Mo", "Go"):
        if n < 1024 or u == "Go":
            return f"{n:.0f} {u}" if u == "o" else f"{n:.1f} {u}"
        n /= 1024


def extraire_texte(reel):
    ext = os.path.splitext(reel)[1].lower()
    if os.path.getsize(reel) > FICHIER_MAX:
        raise Refus(f"Fichier trop gros ({taille_lisible(os.path.getsize(reel))}).")
    if ext == ".pdf":
        from pypdf import PdfReader
        pages = PdfReader(reel).pages
        return "\n\n".join(f"--- page {i + 1} ---\n{(p.extract_text() or '').strip()}" for i, p in enumerate(pages))
    if ext == ".docx":
        import docx
        doc = docx.Document(reel)
        morceaux = [p.text for p in doc.paragraphs]
        for t in doc.tables:
            morceaux += [" | ".join(c.text.strip() for c in ligne.cells) for ligne in t.rows]
        return "\n".join(morceaux)
    if ext in (".xlsx", ".xlsm"):
        import openpyxl
        classeur = openpyxl.load_workbook(reel, read_only=True, data_only=True)
        morceaux = []
        for feuille in classeur.worksheets:
            morceaux.append(f"--- feuille {feuille.title} ---")
            for i, ligne in enumerate(feuille.iter_rows(values_only=True)):
                if i >= 2000:
                    morceaux.append("(suite non lue)")
                    break
                morceaux.append("\t".join("" if v is None else str(v) for v in ligne))
        return "\n".join(morceaux)
    with open(reel, "rb") as f:
        brut = f.read()
    if b"\0" in brut[:4096] and ext not in TEXTE:
        raise Refus("Fichier binaire : seuls le texte, PDF, Word (.docx) et Excel (.xlsx) sont lus.")
    for codage in ("utf-8", "cp1252", "latin-1"):
        try:
            return brut.decode(codage)
        except UnicodeDecodeError:
            continue
    return brut.decode("utf-8", "replace")


def outils_fichiers(serveur, conf):
    from mcp.types import ToolAnnotations
    lecture = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
    noms = ", ".join(f"« {d['nom']} »" + (" (lecture et écriture)" if d.get("ecriture") else "")
                     for d in conf["dossiers"])

    @serveur.tool(name="fichiers_lister", annotations=lecture,
                  description=f"Liste le contenu d'un dossier partagé. Dossiers disponibles : {noms}. "
                              "Le chemin commence par le nom du dossier, par exemple « documents/factures ». "
                              "motif filtre les noms (ex. « *.pdf »).")
    def fichiers_lister(chemin: str, motif: str = "") -> str:
        d, racine, reel = dossier_de(charger_config(), chemin)
        if not os.path.isdir(reel):
            raise Refus("Ce n'est pas un dossier.")
        lignes = []
        for e in sorted(os.scandir(reel), key=lambda e: (not e.is_dir(), e.name.lower())):
            if e.is_symlink() and not dans(os.path.realpath(e.path), racine):
                continue
            if e.name.startswith(".") or (motif and not e.is_dir() and not fnmatch.fnmatch(e.name.lower(), motif.lower())):
                continue
            if len(lignes) >= LISTE_MAX:
                lignes.append(f"... (plus de {LISTE_MAX} éléments : précisez le chemin ou le motif)")
                break
            try:
                st = e.stat()
            except OSError:
                continue
            date = dt.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M")
            lignes.append(f"{e.name}/" if e.is_dir() else f"{e.name}  ({taille_lisible(st.st_size)}, {date})")
        return f"{relatif(d['nom'], racine, reel)} :\n" + ("\n".join(lignes) or "(vide)")

    @serveur.tool(name="fichiers_lire", annotations=lecture,
                  description="Lit un fichier d'un dossier partagé : texte, PDF, Word (.docx), Excel (.xlsx). "
                              f"Renvoie au plus {LECTURE_MAX} caractères ; pour la suite, rappeler avec depuis = "
                              "la position indiquée.")
    def fichiers_lire(chemin: str, depuis: int = 0) -> str:
        _, _, reel = dossier_de(charger_config(), chemin)
        if not os.path.isfile(reel):
            raise Refus("Fichier introuvable.")
        try:
            texte = extraire_texte(reel)
        except Refus:
            raise
        except Exception as e:
            raise Refus(f"Fichier illisible ({type(e).__name__}).")
        depuis = max(0, int(depuis or 0))
        morceau = texte[depuis:depuis + LECTURE_MAX]
        if depuis + LECTURE_MAX < len(texte):
            morceau += f"\n\n[... {len(texte) - depuis - LECTURE_MAX} caractères restants : rappeler avec depuis={depuis + LECTURE_MAX}]"
        return morceau or "(fichier vide)"

    @serveur.tool(name="fichiers_chercher", annotations=lecture,
                  description="Cherche des fichiers dans les dossiers partagés, par nom (motif, ex. « *devis*.pdf ») "
                              "et/ou par texte contenu (fichiers texte, PDF, Word, Excel). dossier limite la recherche "
                              "(ex. « documents/2026 »).")
    def fichiers_chercher(texte: str = "", motif: str = "", dossier: str = "") -> str:
        conf = charger_config()
        if not texte and not motif:
            raise Refus("Indiquez un texte à chercher ou un motif de nom.")
        departs = [dossier_de(conf, dossier)] if dossier else [dossier_de(conf, d["nom"]) for d in conf.get("dossiers", [])]
        aiguille, trouves, fin = texte.lower(), [], time.monotonic() + 60
        for d, racine, reel in departs:
            for rep, sous, fichiers in os.walk(reel):
                sous[:] = sorted(s for s in sous if not s.startswith("."))
                for nom in sorted(fichiers):
                    if nom.startswith(".") or (motif and not fnmatch.fnmatch(nom.lower(), motif.lower())):
                        continue
                    chemin = os.path.join(rep, nom)
                    if os.path.islink(chemin) and not dans(os.path.realpath(chemin), racine):
                        continue
                    extrait = ""
                    if aiguille:
                        ext = os.path.splitext(nom)[1].lower()
                        if ext not in TEXTE | {".pdf", ".docx", ".xlsx", ".xlsm"}:
                            continue
                        try:
                            contenu = extraire_texte(chemin)
                        except Exception:   # fichier illisible : ignore
                            continue
                        i = contenu.lower().find(aiguille)
                        if i < 0:
                            continue
                        extrait = " … " + re.sub(r"\s+", " ", contenu[max(0, i - 80):i + 120]).strip() + " …"
                    trouves.append(relatif(d["nom"], racine, chemin) + extrait)
                    if len(trouves) >= RECHERCHE_MAX or time.monotonic() > fin:
                        trouves.append("(recherche arrêtée : précisez le dossier ou le motif)")
                        return "\n".join(trouves)
        return "\n".join(trouves) or "Aucun fichier trouvé."

    if any(d.get("ecriture") for d in conf["dossiers"]):
        @serveur.tool(name="fichiers_ecrire",
                      annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False),
                      description="Écrit un fichier texte dans un dossier partagé ouvert en écriture "
                                  "(crée les sous-dossiers). ajouter=true ajoute à la fin au lieu de remplacer.")
        def fichiers_ecrire(chemin: str, contenu: str, ajouter: bool = False) -> str:
            d, racine, reel = dossier_de(charger_config(), chemin)
            if not d.get("ecriture"):
                raise Refus(f"Le dossier « {d['nom']} » est en lecture seule.")
            if reel == racine or os.path.isdir(reel):
                raise Refus("Indiquez un nom de fichier.")
            os.makedirs(os.path.dirname(reel), exist_ok=True)
            with open(reel, "a" if ajouter else "w", encoding="utf-8") as f:
                f.write(contenu)
            try:   # le fichier appartient au proprietaire du dossier partage, pas a root
                st = os.stat(racine)
                os.chown(reel, st.st_uid, st.st_gid)
            except OSError:
                pass
            return f"{relatif(d['nom'], racine, reel)} : {len(contenu)} caractères {'ajoutés' if ajouter else 'écrits'}."


# ------------------------------------------------------------------------------------ agendas
_CACHE_AGENDAS = {}


def calendrier(url):
    import icalendar
    url = re.sub(r"^webcals?://", "https://", url)
    t, cal = _CACHE_AGENDAS.get(url, (0, None))
    if cal is None or time.monotonic() - t > AGENDA_CACHE_S:
        req = urllib.request.Request(url, headers={"User-Agent": "IA-Station"})
        with urllib.request.urlopen(req, timeout=30) as r:
            cal = icalendar.Calendar.from_ical(r.read(20 * 2**20))
        _CACHE_AGENDAS[url] = (time.monotonic(), cal)
    return cal


def date_de(texte, defaut):
    if not texte:
        return defaut
    try:
        return dt.datetime.fromisoformat(str(texte))
    except ValueError:
        raise Refus(f"Date invalide « {texte} » (format AAAA-MM-JJ ou AAAA-MM-JJTHH:MM).")


def texte_date(v):
    if isinstance(v, dt.datetime):
        return v.strftime("%Y-%m-%d %H:%M") + (f" {v.tzname()}" if v.tzinfo and v.tzname() not in (None, "UTC") else "")
    return v.isoformat() if isinstance(v, dt.date) else str(v)


def outils_agendas(serveur, conf):
    from mcp.types import ToolAnnotations
    noms = ", ".join(f"« {a['nom']} »" for a in conf["agendas"])

    @serveur.tool(name="agenda_evenements", annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True),
                  description=f"Événements des agendas ({noms}) entre deux dates (AAAA-MM-JJ ou AAAA-MM-JJTHH:MM). "
                              "Par défaut : aujourd'hui et les 7 jours suivants. texte filtre titre, lieu et description.")
    def agenda_evenements(debut: str = "", fin: str = "", agenda: str = "", texte: str = "") -> str:
        import recurring_ical_events
        conf = charger_config()
        aujourdhui = dt.datetime.combine(dt.date.today(), dt.time())
        d0 = date_de(debut, aujourdhui)
        d1 = date_de(fin, d0 + dt.timedelta(days=7))
        if d1 <= d0:
            d1 = d0 + dt.timedelta(days=1)
        if (d1 - d0).days > 400:
            raise Refus("Période trop longue (400 jours au plus).")
        choisis = [a for a in conf.get("agendas", []) if not agenda or a["nom"] == agenda]
        if not choisis:
            raise Refus(f"Agenda inconnu « {agenda} ». Agendas : {noms}")
        lignes, erreurs = [], []
        for a in choisis:
            try:
                evs = recurring_ical_events.of(calendrier(a["url"])).between(d0, d1)
            except Exception as e:
                erreurs.append(f"agenda « {a['nom']} » illisible ({type(e).__name__})")
                continue
            for ev in evs:
                titre = str(ev.get("SUMMARY", "(sans titre)"))
                lieu = str(ev.get("LOCATION", "") or "")
                desc = re.sub(r"\s+", " ", str(ev.get("DESCRIPTION", "") or "")).strip()
                if texte and texte.lower() not in f"{titre} {lieu} {desc}".lower():
                    continue
                debut_ev = ev.get("DTSTART").dt
                fin_ev = ev.get("DTEND").dt if ev.get("DTEND") else None
                cle = debut_ev if isinstance(debut_ev, dt.datetime) else dt.datetime.combine(debut_ev, dt.time())
                ligne = f"{texte_date(debut_ev)}" + (f" → {texte_date(fin_ev)}" if fin_ev else "") + f" : {titre}"
                if lieu:
                    ligne += f" ({lieu})"
                if desc:
                    ligne += f" — {desc[:300]}"
                if len(choisis) > 1:
                    ligne += f" [{a['nom']}]"
                lignes.append((cle.replace(tzinfo=None), ligne))
        lignes.sort(key=lambda x: x[0])
        sortie = "\n".join(l for _, l in lignes[:300]) or "Aucun événement sur cette période."
        if erreurs:
            sortie += "\n(" + " ; ".join(erreurs) + ")"
        return f"Du {texte_date(d0)} au {texte_date(d1)} :\n{sortie}"


# ------------------------------------------------------------------------------------ bases de donnees
def connexion(base):
    """Connexion en lecture seule (garantie par la base elle-meme, pas seulement par le texte SQL)."""
    t = base["type"]
    if t == "sqlite":
        chemin = os.path.join(BASES, base["nom"], os.path.basename(base["url"].split("sqlite:///", 1)[-1]))
        try:
            c = sqlite3.connect(f"file:{chemin}?mode=ro", uri=True, timeout=SQL_DELAI_S)
            c.execute("SELECT 1 FROM sqlite_master LIMIT 1")
        except sqlite3.OperationalError:   # base en mode WAL sur un montage en lecture seule
            c = sqlite3.connect(f"file:{chemin}?mode=ro&immutable=1", uri=True)
        return c
    if t == "postgresql":
        import psycopg
        c = psycopg.connect(base["url"], connect_timeout=15, options=f"-c statement_timeout={SQL_DELAI_S * 1000}")
        c.read_only = True
        return c
    if t == "mysql":
        import pymysql
        from urllib.parse import unquote, urlsplit
        u = urlsplit(base["url"])
        c = pymysql.connect(host=u.hostname, port=u.port or 3306, user=unquote(u.username or ""),
                            password=unquote(u.password or ""), database=u.path.lstrip("/") or None,
                            connect_timeout=15, read_timeout=SQL_DELAI_S, charset="utf8mb4")
        with c.cursor() as cur:
            cur.execute("SET SESSION TRANSACTION READ ONLY")
        return c
    raise Refus(f"Type de base inconnu : {t}")


def executer_sql(base, requete, params=()):
    try:
        return _executer_sql(base, requete, params)
    except Refus:
        raise
    except Exception as e:   # erreur de syntaxe, table inconnue, base injoignable : le modele peut corriger
        raise Refus(f"Erreur de la base « {base['nom']} » : {str(e).strip()[:500]}")


def _executer_sql(base, requete, params=()):
    c = connexion(base)
    try:
        cur = c.cursor()
        # Sans parametres, la requete part telle quelle : un tuple vide ferait interpreter les % de
        # LIKE '%x%' ou DATE_FORMAT(d, '%Y') comme des marqueurs (psycopg, pymysql)
        if params:
            cur.execute(requete, params)
        else:
            cur.execute(requete)
        if cur.description is None:
            return [], []
        colonnes = [d[0] for d in cur.description]
        lignes = cur.fetchmany(LIGNES_MAX + 1)
        return colonnes, lignes
    finally:
        try:
            c.rollback()
        except Exception:
            pass
        c.close()


def tableau(colonnes, lignes):
    def cellule(v):
        s = "" if v is None else str(v)
        s = s.replace("\n", " ").replace("|", "/")
        return s[:CELLULE_MAX] + ("…" if len(s) > CELLULE_MAX else "")
    trop = len(lignes) > LIGNES_MAX
    lignes = lignes[:LIGNES_MAX]
    if not colonnes:
        return "(aucun résultat)"
    sortie = ["| " + " | ".join(colonnes) + " |", "|" + "---|" * len(colonnes)]
    sortie += ["| " + " | ".join(cellule(v) for v in l) + " |" for l in lignes]
    sortie.append(f"({len(lignes)} ligne(s)" + (f", limité à {LIGNES_MAX} : affinez la requête avec WHERE, LIMIT ou un regroupement)" if trop else ")"))
    return "\n".join(sortie)


SQL_LECTURE = re.compile(r"^\s*(\(\s*)*(select|with|show|explain|describe|desc|pragma|values|table)\b", re.I)
# La lecture seule est garantie par la base (session en lecture seule, SQLite ouvert en lecture) ; on
# refuse en plus plusieurs instructions a la fois et l'ecriture de fichiers sur le serveur MySQL
SQL_INTERDIT = re.compile(r"\binto\s+(outfile|dumpfile)\b|\bload_file\s*\(", re.I)


def outils_bases(serveur, conf):
    from mcp.types import ToolAnnotations
    lecture = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
    noms = ", ".join(f"« {b['nom']} » ({b['type']})" for b in conf["bases"])

    def base_de(nom):
        bases = charger_config().get("bases", [])
        b = next((b for b in bases if b["nom"] == nom), None) or (bases[0] if not nom and len(bases) == 1 else None)
        if not b:
            raise Refus(f"Base inconnue « {nom} ». Bases : {noms}")
        return b

    @serveur.tool(name="base_tables", annotations=lecture,
                  description=f"Liste les tables d'une base de données ({noms}) avec leurs colonnes et types. "
                              "À appeler avant d'écrire une requête.")
    def base_tables(base: str = "", table: str = "") -> str:
        b = base_de(base)
        if b["type"] == "sqlite":
            _, tables = executer_sql(b, "SELECT name FROM sqlite_master WHERE type IN ('table','view') AND name NOT LIKE 'sqlite_%' ORDER BY name")
            sortie = []
            for (t,) in tables:
                if table and t != table:
                    continue
                _, cols = executer_sql(b, f'PRAGMA table_info("{t.replace(chr(34), "")}")')
                sortie.append(f"{t} : " + ", ".join(f"{c[1]} {c[2]}" for c in cols))
            return "\n".join(sortie) or "Aucune table."
        if b["type"] == "postgresql":
            q = ("SELECT table_schema || '.' || table_name, string_agg(column_name || ' ' || data_type, ', ' ORDER BY ordinal_position) "
                 "FROM information_schema.columns WHERE table_schema NOT IN ('pg_catalog','information_schema')"
                 + (" AND table_name = %s" if table else "") + " GROUP BY 1 ORDER BY 1")
        else:
            q = ("SELECT table_name, GROUP_CONCAT(CONCAT(column_name, ' ', data_type) ORDER BY ordinal_position SEPARATOR ', ') "
                 "FROM information_schema.columns WHERE table_schema = DATABASE()"
                 + (" AND table_name = %s" if table else "") + " GROUP BY table_name ORDER BY table_name")
        _, lignes = executer_sql(b, q, (table,) if table else ())
        return "\n".join(f"{t} : {c}" for t, c in lignes[:LIGNES_MAX]) or "Aucune table."

    @serveur.tool(name="base_requete", annotations=lecture,
                  description=f"Exécute une requête SQL de lecture (SELECT) sur une base ({noms}) et renvoie au plus "
                              f"{LIGNES_MAX} lignes. Les modifications sont refusées. Préférez les agrégats "
                              "(COUNT, SUM, GROUP BY) et LIMIT pour les grandes tables.")
    def base_requete(requete: str, base: str = "") -> str:
        b = base_de(base)
        requete = requete.strip().rstrip(";")
        sans_textes = re.sub(r"'(?:[^']|'')*'", "''", requete)
        if ";" in sans_textes or not SQL_LECTURE.match(requete) or SQL_INTERDIT.search(sans_textes):
            raise Refus("Seules les requêtes de lecture (SELECT, WITH, SHOW, EXPLAIN), une à la fois, sont permises.")
        colonnes, lignes = executer_sql(b, requete)
        return tableau(colonnes, lignes)


# ------------------------------------------------------------------------------------ serveur
def creer_serveur(conf):
    from mcp.server.mcpserver import MCPServer
    parties = []
    if conf.get("dossiers"):
        parties.append("fichiers (" + ", ".join(d["nom"] for d in conf["dossiers"]) + ")")
    if conf.get("agendas"):
        parties.append("agendas")
    if conf.get("bases"):
        parties.append("bases de données")
    serveur = MCPServer(name="IA-Station", version="1",
                        instructions="Outils d'IA-Station : " + (", ".join(parties) or "aucun outil configuré") + ". "
                                     "Les chemins de fichiers commencent par le nom du dossier partagé.")
    if conf.get("dossiers"):
        outils_fichiers(serveur, conf)
    if conf.get("agendas"):
        outils_agendas(serveur, conf)
    if conf.get("bases"):
        outils_bases(serveur, conf)
    return serveur


class Garde:
    """Exige le jeton (Authorization: Bearer) ; /sante reste libre pour la surveillance locale."""

    def __init__(self, app, jeton):
        self.app, self.jeton = app, jeton.encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            if scope["path"] == "/sante":
                await self.repondre(send, 200, b'{"ok": true}')
                return
            entetes = dict(scope.get("headers") or [])
            donne = entetes.get(b"authorization", b"")
            if not (self.jeton and donne.startswith(b"Bearer ") and hmac.compare_digest(donne[7:].strip(), self.jeton)):
                await self.repondre(send, 401, b'{"error": "jeton absent ou invalide (Authorization: Bearer <jeton>)"}')
                return
        await self.app(scope, receive, send)

    @staticmethod
    async def repondre(send, code, corps):
        await send({"type": "http.response.start", "status": code,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(corps)).encode())]})
        await send({"type": "http.response.body", "body": corps})


def main():
    if not JETON:
        sys.exit("IA_MCP_JETON manquant.")
    import uvicorn
    from mcp.server.transport_security import TransportSecuritySettings
    conf = charger_config()
    serveur = creer_serveur(conf)
    # Le jeton protege l'acces ; le controle du nom d'hote (DNS rebinding) bloquerait l'acces par nginx
    app = serveur.streamable_http_app(streamable_http_path="/mcp", stateless_http=True, json_response=True,
                                      transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))
    uvicorn.run(Garde(app, JETON), host="0.0.0.0", port=PORT, log_level="warning", proxy_headers=True)


if __name__ == "__main__":
    main()
