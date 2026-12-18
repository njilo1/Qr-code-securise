#!/usr/bin/env python3
"""
Serveur de billetterie du Gala FS UEB (Flask + SQLite).

  python app.py init <nom_admin> <pin>   crée la base et le premier admin
  python app.py importer ../sortie/billets.csv
  python app.py                          lance le serveur (port 5000)

Pages :
  /        application vendeurs et contrôleurs (PWA)
  /admin   tableau de bord trésorerie
"""
import base64
import csv
import hashlib
import hmac
import io
import os
import re
import sqlite3
import sys
import time
from datetime import date, datetime, timedelta
from functools import wraps

from flask import (Flask, Response, abort, flash, g, jsonify, redirect, render_template,
                   request, send_from_directory, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

ICI = os.path.dirname(os.path.abspath(__file__))
BASE = os.environ.get("GALA_DB", os.path.join(ICI, "gala.db"))
FICHIER_CLE = os.environ.get("GALA_CLE", os.path.join(ICI, "..", "secret.key"))
PRIX = {"SIMPLE": 2000, "VIP": 5000, "COUPLE": 7000, "PREMIUM": 10000}
MAX_ESSAIS = 5        # PIN faux tolérés par adresse IP...
BLOCAGE = 15 * 60     # ...sur cette durée, en secondes
PAR_PAGE = 15         # lignes du journal par page
REMISE = 1000         # réduction en FCFA, confirmée par le PIN du vendeur...
REMISE_MAX = 100      # ...pour les 100 premiers billets, tous vendeurs confondus
SQL_REMISES = "SELECT COUNT(*) FROM billets WHERE promo=1 AND statut IN ('actif','utilise')"

app = Flask(__name__)
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  PERMANENT_SESSION_LIFETIME=60 * 60 * 24 * 14)


def cle():
    return bytes.fromhex(open(FICHIER_CLE).read().strip())


app.secret_key = hashlib.sha256(b"session" + cle()).digest()

SCHEMA = """
CREATE TABLE IF NOT EXISTS billets(
  id INTEGER PRIMARY KEY, numero INTEGER UNIQUE NOT NULL, type_pass TEXT NOT NULL,
  prix INTEGER NOT NULL, jeton TEXT UNIQUE NOT NULL, sceau TEXT NOT NULL,
  code_secours TEXT UNIQUE NOT NULL, statut TEXT NOT NULL DEFAULT 'stock',
  nom TEXT, telephone TEXT, filiere TEXT, montant INTEGER, mode_paiement TEXT, ref_paiement TEXT,
  vendeur_id INTEGER, date_vente TEXT, date_entree TEXT, porte TEXT, controleur_id INTEGER,
  promo INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS utilisateurs(
  id INTEGER PRIMARY KEY, nom TEXT UNIQUE NOT NULL, role TEXT NOT NULL,
  pin_hash TEXT NOT NULL, lot_debut INTEGER, lot_fin INTEGER, actif INTEGER DEFAULT 1,
  tous INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS lots(
  utilisateur_id INTEGER NOT NULL, type_pass TEXT NOT NULL, debut INTEGER NOT NULL, fin INTEGER NOT NULL,
  PRIMARY KEY(utilisateur_id, type_pass, debut));
CREATE TABLE IF NOT EXISTS journal(
  id INTEGER PRIMARY KEY, billet_id INTEGER, utilisateur_id INTEGER, action TEXT NOT NULL,
  motif TEXT, horodatage TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS essais(id INTEGER PRIMARY KEY, ip TEXT NOT NULL, quand REAL NOT NULL);
"""


def db():
    if "db" not in g:
        g.db = sqlite3.connect(BASE, timeout=10)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA journal_mode=WAL")
    return g.db


@app.teardown_appcontext
def fermer(_):
    d = g.pop("db", None)
    if d:
        d.close()


def maintenant():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def journaliser(billet_id, action, motif=None):
    db().execute("INSERT INTO journal(billet_id,utilisateur_id,action,motif,horodatage) VALUES(?,?,?,?,?)",
                 (billet_id, session.get("uid"), action, motif, maintenant()))


def migrer(d):
    """Met à niveau une base créée par une version précédente."""
    if not any(c[1] == "promo" for c in d.execute("PRAGMA table_info(billets)")):
        d.execute("ALTER TABLE billets ADD COLUMN promo INTEGER NOT NULL DEFAULT 0")
    if not any(c[1] == "tous" for c in d.execute("PRAGMA table_info(utilisateurs)")):
        d.execute("ALTER TABLE utilisateurs ADD COLUMN tous INTEGER NOT NULL DEFAULT 0")
    cle_lots = [c[1] for c in d.execute("PRAGMA table_info(lots)") if c[5]]
    if "debut" not in cle_lots:      # une seule plage par type auparavant
        d.executescript("""BEGIN;
            ALTER TABLE lots RENAME TO lots_ancien;
            CREATE TABLE lots(utilisateur_id INTEGER NOT NULL, type_pass TEXT NOT NULL,
              debut INTEGER NOT NULL, fin INTEGER NOT NULL, PRIMARY KEY(utilisateur_id, type_pass, debut));
            INSERT INTO lots SELECT utilisateur_id, type_pass, debut, fin FROM lots_ancien;
            DROP TABLE lots_ancien;
            COMMIT;""")
    # ancien lot unique (du N° au N°) découpé en un lot par type de billet
    with d:
        d.execute("""INSERT OR IGNORE INTO lots(utilisateur_id,type_pass,debut,fin)
            SELECT u.id, b.type_pass, MIN(b.numero), MAX(b.numero) FROM utilisateurs u
            JOIN billets b ON b.numero BETWEEN u.lot_debut AND u.lot_fin GROUP BY u.id, b.type_pass""")
        d.execute("""UPDATE utilisateurs SET lot_debut=NULL, lot_fin=NULL
            WHERE id IN (SELECT utilisateur_id FROM lots)""")


def lots_de(uid):
    rows = db().execute("SELECT type_pass, debut, fin FROM lots WHERE utilisateur_id=? ORDER BY debut", (uid,))
    return [{"type": r["type_pass"], "debut": r["debut"], "fin": r["fin"]} for r in rows]


def nom_type(t):
    return t if t == "VIP" else t.capitalize()


def texte_plages(plages_):
    return ", ".join(f"{a:03d}" if a == b else f"{a:03d} à {b:03d}" for a, b in plages_)


def texte_lots(lots):
    return ", ".join(f"{nom_type(t)} " + texte_plages([(x["debut"], x["fin"]) for x in lots if x["type"] == t])
                     for t in PRIX if any(x["type"] == t for x in lots))


def en_plages(numeros):
    """{1, 2, 3, 7} donne [(1, 3), (7, 7)]."""
    res = []
    for n in sorted(numeros):
        if res and res[-1][1] == n - 1:
            res[-1] = (res[-1][0], n)
        else:
            res.append((n, n))
    return res


def plages():
    """Premier et dernier numéro imprimé de chaque type."""
    return {r["type_pass"]: (r["a"], r["b"]) for r in db().execute(
        "SELECT type_pass, MIN(numero) a, MAX(numero) b FROM billets GROUP BY type_pass")}


def numeros_libres(t):
    """Billets en stock confiés à aucun vendeur."""
    return [r[0] for r in db().execute(
        """SELECT numero FROM billets b WHERE type_pass=? AND statut='stock' AND NOT EXISTS
           (SELECT 1 FROM lots l WHERE b.numero BETWEEN l.debut AND l.fin) ORDER BY numero""", (t,))]


def lire_numeros(texte):
    """« 1 à 30, 45, 81-90 » donne l'ensemble des numéros, ou None si illisible."""
    numeros = set()
    for morceau in re.split(r"[,;]", texte):
        if not morceau.strip():
            continue
        m = re.fullmatch(r"\s*(\d{1,4})\s*(?:(?:-|à|a)\s*(\d{1,4})\s*)?", morceau)
        if not m:
            return None
        a, b = int(m[1]), int(m[2] or m[1])
        if not 0 < a <= b:
            return None
        numeros.update(range(a, b + 1))
    return numeros


def lire_lots(f, uid=0):
    """Numéros saisis par type dans le formulaire. Renvoie (lots, message d'erreur)."""
    connues, lots = plages(), []
    for t in PRIX:
        nom, numeros = nom_type(t), lire_numeros(f.get(f"num_{t}", ""))
        if numeros is None:
            return None, f"Lot {nom} : écrivez les numéros comme ceci : 1 à 30, 45."
        if numeros and connues:
            a, b = connues.get(t, (0, -1))
            if min(numeros) < a or max(numeros) > b:
                return None, f"Lot {nom} : les numéros {nom} vont de {a:03d} à {b:03d}."
        for debut, fin in en_plages(numeros):
            # un billet papier ne peut être confié qu'à un seul vendeur
            pris = db().execute("""SELECT u.nom, l.debut, l.fin FROM lots l JOIN utilisateurs u ON u.id=l.utilisateur_id
                WHERE l.utilisateur_id<>? AND l.debut<=? AND l.fin>=? ORDER BY l.debut""", (uid, fin, debut)).fetchone()
            if pris:
                return None, (f"Lot {nom} : les numéros {max(debut, pris['debut']):03d} à {min(fin, pris['fin']):03d}"
                              f" sont déjà confiés à {pris['nom']}.")
            lots.append((t, debut, fin))
    if not lots:
        return None, "Indiquez au moins un numéro de billet pour ce vendeur."
    return lots, None


def enregistrer_lots(uid, lots):
    db().execute("DELETE FROM lots WHERE utilisateur_id=?", (uid,))
    db().executemany("INSERT INTO lots(utilisateur_id,type_pass,debut,fin) VALUES(?,?,?,?)",
                     [(uid, *x) for x in lots])


# ------------------------------------------------------------- lecture code --
def normaliser(code):
    return (code or "").strip().upper()


def trouver_billet(code):
    """Accepte le texte complet du QR, ou un code de secours tapé à la main.
    Renvoie (billet, erreur)."""
    code = normaliser(code)
    if ":" in code:  # QR complet
        brut = code.rsplit(":", 1)[1].strip()
        if len(brut) != 24:
            return None, "faux"
        jeton, sceau = brut[:16], brut[16:]
        attendu = hmac.new(cle(), jeton.encode(), hashlib.sha256).digest()[:5]
        if not hmac.compare_digest(base64.b32encode(attendu).decode().rstrip("="), sceau):
            return None, "faux"
        b = db().execute("SELECT * FROM billets WHERE jeton=?", (jeton,)).fetchone()
        return (b, None) if b else (None, "faux")
    # code de secours : on corrige les confusions courantes (base32 n'a ni 0, 1, 8)
    c = code.replace("-", "").replace(" ", "").replace("0", "O").replace("1", "I").replace("8", "B")
    if len(c) != 8:
        return None, "faux"
    b = db().execute("SELECT * FROM billets WHERE code_secours=?", (f"{c[:4]}-{c[4:]}",)).fetchone()
    return (b, None) if b else (None, "faux")


def public(b):
    return {k: b[k] for k in ("numero", "type_pass", "prix", "statut", "nom", "telephone", "filiere",
                              "montant", "date_vente", "date_entree", "porte")}


# ---------------------------------------------------------------- sessions --
def empreinte(u):
    """Change avec le PIN : les sessions ouvertes avec l'ancien sont alors fermées."""
    return hashlib.sha256(u["pin_hash"].encode()).hexdigest()[:16]


def utilisateur_courant():
    """Relu dans la base à chaque requête : une suspension coupe la session aussitôt."""
    if "uid" not in session:
        return None
    u = db().execute("SELECT * FROM utilisateurs WHERE id=? AND actif=1", (session["uid"],)).fetchone()
    if not u or session.get("v") != empreinte(u):
        session.clear()
        return None
    return u


def connecte(*roles):
    def deco(f):
        @wraps(f)
        def w(*a, **k):
            u = utilisateur_courant()
            if not u or u["role"] not in roles:
                if request.path.startswith("/api/") and "uid" in session:
                    return jsonify(ok=False, erreur="Action non autorisée pour votre rôle."), 403
                if request.path.startswith("/api/"):
                    return jsonify(ok=False, erreur="Session expirée, reconnectez-vous."), 401
                return redirect(url_for("admin_login"))
            return f(*a, **k)
        return w
    return deco


def verifier_pin(pin, role=None, uid=None):
    for u in db().execute("SELECT * FROM utilisateurs WHERE actif=1"):
        if (role is None or u["role"] == role) and (uid is None or u["id"] == uid) \
                and check_password_hash(u["pin_hash"], pin):
            return u
    return None


def adresse_client():
    # Derrière un hébergeur, l'adresse réelle arrive dans un en-tête (ex. X-Real-IP).
    entete = os.environ.get("GALA_ENTETE_IP")
    return (entete and request.headers.get(entete)) or request.remote_addr or "?"


def essayer_pin(pin, role=None, uid=None):
    """verifier_pin avec limite d'essais. Renvoie (utilisateur, message d'erreur)."""
    d, ip, t = db(), adresse_client(), time.time()
    d.execute("DELETE FROM essais WHERE quand<=?", (t - BLOCAGE,))
    # l'essai est compté avant la vérification : des envois simultanés ne passent pas
    essai = d.execute("INSERT INTO essais(ip,quand) VALUES(?,?)", (ip, t)).lastrowid
    n, premier = d.execute("SELECT COUNT(*), MIN(quand) FROM essais WHERE ip=?", (ip,)).fetchone()
    d.commit()
    attente = f"Trop d'essais. Réessayez dans {int((premier + BLOCAGE - t) // 60) + 1} min."
    u = verifier_pin(pin, role, uid) if n <= MAX_ESSAIS else None
    if u or n > MAX_ESSAIS:      # un PIN juste ou un essai refusé d'office ne compte pas
        d.execute("DELETE FROM essais WHERE id=?", (essai,))
        d.commit()
    if u:
        return u, None
    return None, attente if n >= MAX_ESSAIS else "Code PIN incorrect"


@app.post("/api/connexion")
def connexion():
    u, err = essayer_pin(str(request.json.get("pin", "")))
    if not u:
        return jsonify(ok=False, erreur=err), 403
    session.permanent = True
    session.update(uid=u["id"], role=u["role"], nom=u["nom"], v=empreinte(u))
    return jsonify(ok=True, nom=u["nom"], role=u["role"], lots=lots_de(u["id"]), tous=u["tous"])


@app.post("/api/deconnexion")
def deconnexion():
    session.clear()
    return jsonify(ok=True)


@app.get("/api/moi")
def moi():
    u = utilisateur_courant()
    if not u:
        return jsonify(ok=False)
    return jsonify(ok=True, nom=u["nom"], role=u["role"], lots=lots_de(u["id"]), tous=u["tous"])


# ------------------------------------------------------------------- vente --
@app.post("/api/consulter")
@connecte("vendeur")
def consulter():
    b, err = trouver_billet(request.json.get("code"))
    if err:
        return jsonify(ok=False, erreur="Faux billet ou code inconnu", etat="faux")
    return jsonify(ok=True, billet=public(b), remise=REMISE,
                   remises_restantes=max(0, REMISE_MAX - db().execute(SQL_REMISES).fetchone()[0]))


@app.post("/api/activer")
@connecte("vendeur")
def activer():
    d = request.json
    b, err = trouver_billet(d.get("code"))
    if err:
        return jsonify(ok=False, erreur="Faux billet ou code inconnu")
    if b["statut"] != "stock":
        return jsonify(ok=False, erreur=f"Billet déjà {b['statut']}")
    lots = lots_de(session["uid"])
    if not utilisateur_courant()["tous"] and not any(x["debut"] <= b["numero"] <= x["fin"] for x in lots):
        return jsonify(ok=False, erreur=f"Le billet N° {b['numero']:03d} n'est pas dans vos lots"
                                        + (f" ({texte_lots(lots)})" if lots else ""))
    nom = (d.get("nom") or "").strip()
    tel = "".join(ch for ch in (d.get("telephone") or "") if ch.isdigit() or ch == "+")
    if len(nom) < 3 or len(tel) < 8:
        return jsonify(ok=False, erreur="Nom et téléphone obligatoires")
    montant, promo = b["prix"], 1 if d.get("remise") else 0
    if promo:
        moi_, err = essayer_pin(str(d.get("pin", "")), uid=session["uid"])
        if not moi_:
            return jsonify(ok=False, erreur=f"Confirmez la réduction avec votre PIN. {err}")
        montant = b["prix"] - REMISE
    elif d.get("montant") not in (None, "", b["prix"]) and int(d["montant"]) != b["prix"]:
        admin_ok, err = essayer_pin(str(d.get("pin_admin", "")), "admin")
        if not admin_ok:
            return jsonify(ok=False, erreur=f"Une réduction exige le PIN d'un admin. {err}")
        montant = int(d["montant"])
    mode = d.get("mode_paiement") if d.get("mode_paiement") in ("especes", "mobile_money") else "especes"
    cur = db().execute(
        "UPDATE billets SET statut='actif', nom=?, telephone=?, filiere=?, montant=?, mode_paiement=?,"
        " ref_paiement=?, vendeur_id=?, date_vente=?, promo=? WHERE id=? AND statut='stock'"
        # la limite est vérifiée dans la même requête : deux ventes simultanées ne la dépassent pas
        f" AND (?=0 OR ({SQL_REMISES})<?)",
        (nom, tel, (d.get("filiere") or "").strip(), montant, mode, (d.get("ref_paiement") or "").strip(),
         session["uid"], maintenant(), promo, b["id"], promo, REMISE_MAX))
    if cur.rowcount != 1:
        if promo and db().execute(SQL_REMISES).fetchone()[0] >= REMISE_MAX:
            return jsonify(ok=False, erreur=f"Les {REMISE_MAX} réductions sont épuisées. Vendez au prix normal.")
        return jsonify(ok=False, erreur="Billet modifié entre-temps, rescannez")
    journaliser(b["id"], "activation", f"{nom} {montant} FCFA" + (" (réduction)" if montant != b["prix"] else ""))
    db().commit()
    b = db().execute("SELECT * FROM billets WHERE id=?", (b["id"],)).fetchone()
    return jsonify(ok=True, billet=public(b))


# ---------------------------------------------------------------- contrôle --
def entrer(b, porte, quand=None):
    cur = db().execute("UPDATE billets SET statut='utilise', date_entree=?, porte=?, controleur_id=?"
                       " WHERE id=? AND statut='actif'", (quand or maintenant(), porte, session["uid"], b["id"]))
    return cur.rowcount == 1


@app.post("/api/entree")
@connecte("controleur")
def entree():
    d = request.json
    porte = (d.get("porte") or "Porte 1")[:20]
    b, err = trouver_billet(d.get("code"))
    if err:
        journaliser(None, "scan_refuse", "faux")
        db().commit()
        return jsonify(ok=False, etat="faux", message="Faux billet")
    if entrer(b, porte):
        journaliser(b["id"], "scan_ok", porte)
        db().commit()
        return jsonify(ok=True, etat="ok", billet=public(b))
    b = db().execute("SELECT * FROM billets WHERE id=?", (b["id"],)).fetchone()
    msg = {"utilise": f"Déjà scanné à {(b['date_entree'] or '')[11:16]} ({b['porte']})",
           "stock": "Billet non activé (jamais vendu)", "annule": "Billet annulé"}[b["statut"]]
    journaliser(b["id"], "scan_refuse", b["statut"])
    db().commit()
    return jsonify(ok=False, etat=b["statut"], message=msg, billet=public(b))


@app.get("/api/liste-hors-ligne")
@connecte("controleur")
def liste_hors_ligne():
    """Empreintes des billets actifs : permet de valider sans réseau
    sans exposer les jetons eux-mêmes."""
    rows = db().execute("SELECT numero,type_pass,nom,jeton,code_secours,statut FROM billets"
                        " WHERE statut IN ('actif','utilise')").fetchall()
    return jsonify(ok=True, genere=maintenant(), billets=[{
        "h": hashlib.sha256(r["jeton"].encode()).hexdigest(),
        "hs": hashlib.sha256(r["code_secours"].encode()).hexdigest(),
        "numero": r["numero"], "type_pass": r["type_pass"], "nom": r["nom"], "statut": r["statut"]}
        for r in rows])


@app.post("/api/synchroniser")
@connecte("controleur")
def synchroniser():
    """Entrées validées hors ligne, envoyées au retour du réseau."""
    res = []
    for e in request.json.get("entrees", []):
        b = db().execute("SELECT * FROM billets WHERE numero=?", (e.get("numero"),)).fetchone()
        if not b:
            continue
        if entrer(b, (e.get("porte") or "?")[:20], e.get("quand")):
            journaliser(b["id"], "scan_ok", f"{e.get('porte')} (hors ligne)")
            res.append({"numero": b["numero"], "ok": True})
        else:
            journaliser(b["id"], "conflit_hors_ligne", f"{e.get('porte')} statut={b['statut']}")
            res.append({"numero": b["numero"], "ok": False, "statut": b["statut"]})
    db().commit()
    return jsonify(ok=True, resultats=res)


# ------------------------------------------------------------------- admin --
@app.route("/admin/connexion", methods=["GET", "POST"])
def admin_login():
    err = None
    if request.method == "POST":
        u, erreur = essayer_pin(request.form.get("pin", ""), "admin")
        if u:
            session.permanent = True
            session.update(uid=u["id"], role="admin", nom=u["nom"], v=empreinte(u))
            return redirect(url_for("admin"))
        err = erreur
    return render_template("connexion.html", err=err)


@app.post("/admin/deconnexion")
def admin_deconnexion():
    session.clear()
    return redirect(url_for("admin_login"))


def evolution_ventes():
    """Billets vendus par jour et par type sur les 7 derniers jours."""
    jours = [(date.today() - timedelta(days=i)).isoformat() for i in range(6, -1, -1)]
    compte = {(r["type_pass"], r["jour"]): r["n"] for r in db().execute(
        "SELECT type_pass, substr(date_vente,1,10) jour, COUNT(*) n FROM billets"
        " WHERE statut IN ('actif','utilise') GROUP BY type_pass, jour")}
    return jours, {t: [compte.get((t, j), 0) for j in jours] for t in PRIX}


def ventes_par_vendeur(type_pass):
    """Pour un type de pass : ce que chaque vendeur a vendu, encaissé et garde en stock."""
    return db().execute("""SELECT u.nom, u.actif,
        (SELECT COUNT(*) FROM billets b JOIN lots l ON b.numero BETWEEN l.debut AND l.fin
            WHERE l.utilisateur_id=u.id AND b.type_pass=:t AND b.statut='stock') restants,
        COUNT(v.id) vendus, COALESCE(SUM(v.statut='utilise'),0) entres,
        COALESCE(SUM(CASE WHEN v.mode_paiement='especes' THEN v.montant END),0) especes,
        COALESCE(SUM(CASE WHEN v.mode_paiement='mobile_money' THEN v.montant END),0) momo
        FROM utilisateurs u LEFT JOIN billets v ON v.vendeur_id=u.id AND v.type_pass=:t
            AND v.statut IN ('actif','utilise')
        WHERE u.role='vendeur' GROUP BY u.id HAVING u.pin_hash<>'' OR COUNT(v.id)>0 ORDER BY vendus DESC, u.nom""", {"t": type_pass}).fetchall()


@app.get("/admin")
@connecte("admin")
def admin():
    q = db().execute
    stats = {r["statut"]: r["n"] for r in q("SELECT statut, COUNT(*) n FROM billets GROUP BY statut")}
    par_type = q("""SELECT type_pass, prix, COUNT(*) total,
        SUM(statut IN ('actif','utilise')) vendus, SUM(statut='utilise') entres,
        COALESCE(SUM(CASE WHEN statut IN ('actif','utilise') THEN montant END),0) recette
        FROM billets GROUP BY type_pass ORDER BY prix""").fetchall()
    # les quatre pass s'affichent toujours, à zéro tant que les billets ne sont pas importés
    connus = {r["type_pass"]: r for r in par_type}
    par_type = [connus.get(t) or {"type_pass": t, "prix": p, "total": 0, "vendus": 0, "entres": 0, "recette": 0}
                for t, p in PRIX.items()]
    vendeurs = q("""SELECT u.id, u.nom, u.role, u.actif, u.tous, u.pin_hash='' supprime,
        (SELECT COUNT(*) FROM billets b WHERE b.vendeur_id=u.id AND b.statut IN ('actif','utilise')) vendus,
        (SELECT COALESCE(SUM(montant),0) FROM billets b WHERE b.vendeur_id=u.id AND b.statut IN ('actif','utilise') AND mode_paiement='especes') especes,
        (SELECT COALESCE(SUM(montant),0) FROM billets b WHERE b.vendeur_id=u.id AND b.statut IN ('actif','utilise') AND mode_paiement='mobile_money') momo,
        (SELECT COUNT(*) FROM billets b WHERE b.vendeur_id=u.id AND b.promo=1 AND b.statut IN ('actif','utilise')) reduits
        FROM utilisateurs u ORDER BY u.role, u.nom""").fetchall()
    vendeurs = [v for v in vendeurs if not v["supprime"] or v["vendus"]]
    lots = {v["id"]: lots_de(v["id"]) for v in vendeurs}
    membre = next((v for v in vendeurs if v["id"] == request.args.get("membre", type=int)
                   and v["role"] == "vendeur"), None)
    a_changer = next((v for v in vendeurs if v["id"] == request.args.get("pin", type=int) and not v["supprime"]), None)
    pages = max(1, -(-q("SELECT COUNT(*) FROM journal").fetchone()[0] // PAR_PAGE))
    page = min(max(request.args.get("page", 1, type=int), 1), pages)
    journal = q("""SELECT j.*, b.numero, u.nom unom FROM journal j LEFT JOIN billets b ON b.id=j.billet_id
        LEFT JOIN utilisateurs u ON u.id=j.utilisateur_id ORDER BY j.id DESC LIMIT ? OFFSET ?""",
                (PAR_PAGE, (page - 1) * PAR_PAGE)).fetchall()
    recherche = request.args.get("q", "").strip()
    trouves = []
    if recherche:
        like = f"%{recherche}%"
        trouves = q("SELECT * FROM billets WHERE nom LIKE ? OR telephone LIKE ? OR CAST(numero AS TEXT)=?"
                    " ORDER BY numero LIMIT 50", (like, like, recherche.lstrip("0") or "0")).fetchall()
    histo = next((v for v in vendeurs if v["id"] == request.args.get("vendeur", type=int)
                  and v["role"] == "vendeur"), None)
    ventes = q("""SELECT numero, type_pass, prix, montant, promo, mode_paiement, nom, telephone, date_vente, statut,
        date_entree FROM billets WHERE vendeur_id=? AND statut IN ('actif','utilise')
        ORDER BY date_vente DESC, numero DESC""", (histo["id"],)).fetchall() if histo else []
    choisi = request.args.get("pass") if request.args.get("pass") in PRIX else None
    jours, courbes = evolution_ventes()
    libres = {t: numeros_libres(t) for t in PRIX}
    return render_template("admin.html", histo=histo, ventes=ventes, libres={t: texte_plages(en_plages(n)) for t, n in libres.items()},
                           nb_libres={t: len(n) for t, n in libres.items()},
                           remises=q(SQL_REMISES).fetchone()[0], remise=REMISE, remise_max=REMISE_MAX,
                           saisies={v["id"]: {t: texte_plages([(x["debut"], x["fin"]) for x in lots[v["id"]] if x["type"] == t])
                                              for t in PRIX} for v in vendeurs},
                           a_changer=a_changer, lots=lots, membre=membre, plages=plages(), jours=jours, courbes=courbes, choisi=choisi,
                           detail=ventes_par_vendeur(choisi) if choisi else [], stats=stats, par_type=par_type, vendeurs=vendeurs, page=page, pages=pages,
                           journal=journal, trouves=trouves, recherche=recherche, nom=session["nom"],
                           total=sum(stats.values()))


@app.post("/admin/utilisateur")
@connecte("admin")
def admin_utilisateur():
    f = request.form
    pin, role = f.get("pin", ""), f.get("role")
    if role not in ("vendeur", "controleur", "admin"):
        abort(400)
    lots, err = lire_lots(f) if role == "vendeur" else ([], None)
    nom = f.get("nom", "").strip()
    if not err and (len(pin) < 4 or verifier_pin(pin)):
        err = "PIN trop court ou déjà utilisé par quelqu'un d'autre."
    if not err and (not nom or db().execute("SELECT 1 FROM utilisateurs WHERE nom=?", (nom,)).fetchone()):
        err = "Ce nom est vide ou déjà pris."
    if err:
        flash(err, "erreur")
        return redirect(url_for("admin", vue="equipe"))
    uid = db().execute("INSERT INTO utilisateurs(nom,role,pin_hash) VALUES(?,?,?)",
                       (nom, role, generate_password_hash(pin))).lastrowid
    enregistrer_lots(uid, lots)
    db().commit()
    flash(f"{nom} a été ajouté à l'équipe.")
    return redirect(url_for("admin", vue="equipe"))


@app.post("/admin/utilisateur/<int:uid>/lots")
@connecte("admin")
def admin_lots(uid):
    u = db().execute("SELECT * FROM utilisateurs WHERE id=? AND role='vendeur'", (uid,)).fetchone() or abort(404)
    lots, err = lire_lots(request.form, uid)
    if err:
        flash(err, "erreur")
        return redirect(url_for("admin", vue="equipe", membre=uid))
    enregistrer_lots(uid, lots)
    db().commit()
    flash(f"Lots de {u['nom']} enregistrés.")
    return redirect(url_for("admin", vue="equipe"))


@app.post("/admin/utilisateur/<int:uid>/ajouter")
@connecte("admin")
def admin_ajouter(uid):
    """Donne à un vendeur les prochains billets libres d'un type, même s'ils ne se suivent pas."""
    d = db()
    u = d.execute("SELECT * FROM utilisateurs WHERE id=? AND role='vendeur' AND pin_hash<>''", (uid,)).fetchone() or abort(404)
    t, n = request.form.get("type"), request.form.get("quantite", type=int)
    if t not in PRIX:
        abort(400)
    d.execute("BEGIN IMMEDIATE")      # deux admins ne peuvent pas donner les mêmes numéros
    libres = numeros_libres(t)
    if not n or n < 1 or n > len(libres):
        d.rollback()
        flash(f"Il reste {len(libres)} billets {nom_type(t)} libres." if libres else
              f"Aucun billet {nom_type(t)} libre. Retirez d'abord des numéros non vendus à un autre vendeur.", "erreur")
        return redirect(url_for("admin", vue="equipe", membre=uid))
    donnes = libres[:n]
    actuels = {k for x in lots_de(uid) if x["type"] == t for k in range(x["debut"], x["fin"] + 1)}
    d.execute("DELETE FROM lots WHERE utilisateur_id=? AND type_pass=?", (uid, t))
    d.executemany("INSERT INTO lots(utilisateur_id,type_pass,debut,fin) VALUES(?,?,?,?)",
                  [(uid, t, a, b) for a, b in en_plages(actuels | set(donnes))])
    d.commit()
    flash(f"Remettez à {u['nom']} les billets {nom_type(t)} N° {texte_plages(en_plages(donnes))}.")
    return redirect(url_for("admin", vue="equipe"))


@app.post("/admin/utilisateur/<int:uid>/tous")
@connecte("admin")
def admin_tous(uid):
    """Autorise ou non un vendeur à vendre les billets hors de ses lots."""
    u = db().execute("SELECT * FROM utilisateurs WHERE id=? AND role='vendeur' AND pin_hash<>''", (uid,)).fetchone() or abort(404)
    db().execute("UPDATE utilisateurs SET tous=? WHERE id=?", (0 if u["tous"] else 1, uid))
    db().commit()
    flash(f"{u['nom']} vend seulement les billets de ses lots." if u["tous"] else f"{u['nom']} peut vendre tous les billets.")
    return redirect(url_for("admin", vue="equipe"))


@app.post("/admin/utilisateur/<int:uid>/basculer")
@connecte("admin")
def admin_basculer(uid):
    if uid != session["uid"]:
        db().execute("UPDATE utilisateurs SET actif=1-actif WHERE id=? AND pin_hash<>''", (uid,))
        db().commit()
        u = db().execute("SELECT nom, actif FROM utilisateurs WHERE id=? AND pin_hash<>''", (uid,)).fetchone()
        if u:
            flash(f"{u['nom']} peut de nouveau se connecter." if u["actif"] else f"{u['nom']} est suspendu.")
    return redirect(url_for("admin", vue="equipe"))


@app.post("/admin/utilisateur/<int:uid>/pin")
@connecte("admin")
def admin_pin(uid):
    u = db().execute("SELECT * FROM utilisateurs WHERE id=? AND pin_hash<>''", (uid,)).fetchone() or abort(404)
    pin = request.form.get("pin", "").strip()
    pris = any(check_password_hash(x["pin_hash"], pin)
               for x in db().execute("SELECT pin_hash FROM utilisateurs WHERE id<>? AND pin_hash<>''", (uid,)))
    if len(pin) < 4 or pris:
        flash("PIN trop court ou déjà utilisé par quelqu'un d'autre.", "erreur")
        return redirect(url_for("admin", vue="equipe", pin=uid))
    nouveau = generate_password_hash(pin)
    db().execute("UPDATE utilisateurs SET pin_hash=? WHERE id=?", (nouveau, uid))
    db().commit()
    if uid == session["uid"]:      # l'admin qui change son propre PIN reste connecté
        session["v"] = empreinte({"pin_hash": nouveau})
    flash(f"PIN de {u['nom']} modifié.")
    return redirect(url_for("admin", vue="equipe"))


@app.post("/admin/utilisateur/<int:uid>/supprimer")
@connecte("admin")
def admin_supprimer(uid):
    u = db().execute("SELECT * FROM utilisateurs WHERE id=? AND pin_hash<>''", (uid,)).fetchone() or abort(404)
    if uid == session["uid"]:
        abort(400)
    db().execute("DELETE FROM lots WHERE utilisateur_id=?", (uid,))
    traces = db().execute("SELECT EXISTS(SELECT 1 FROM billets WHERE vendeur_id=:u OR controleur_id=:u)"
                          " OR EXISTS(SELECT 1 FROM journal WHERE utilisateur_id=:u)", {"u": uid}).fetchone()[0]
    if traces:
        # l'historique et l'argent encaissé restent attribués : plus de PIN, plus de connexion
        db().execute("UPDATE utilisateurs SET actif=0, pin_hash='', nom=? WHERE id=?",
                     (f"{u['nom']} (supprimé {uid})", uid))
    else:
        db().execute("DELETE FROM utilisateurs WHERE id=?", (uid,))
    db().commit()
    flash(f"{u['nom']} a été supprimé.")
    return redirect(url_for("admin", vue="equipe"))


@app.post("/admin/billet/<int:numero>/<action>")
@connecte("admin")
def admin_billet(numero, action):
    b = db().execute("SELECT * FROM billets WHERE numero=?", (numero,)).fetchone() or abort(404)
    motif = request.form.get("motif", "")
    if action == "annuler" and b["statut"] in ("stock", "actif"):
        db().execute("UPDATE billets SET statut='annule' WHERE id=?", (b["id"],))
    elif action == "remettre_en_stock" and b["statut"] in ("actif", "annule"):
        db().execute("UPDATE billets SET statut='stock', nom=NULL, telephone=NULL, filiere=NULL, montant=NULL,"
                     " mode_paiement=NULL, ref_paiement=NULL, vendeur_id=NULL, date_vente=NULL, promo=0 WHERE id=?", (b["id"],))
    elif action == "reactiver" and b["statut"] == "annule" and b["nom"]:
        db().execute("UPDATE billets SET statut='actif' WHERE id=?", (b["id"],))
    elif action == "corriger" and b["statut"] in ("actif", "utilise"):
        db().execute("UPDATE billets SET nom=?, telephone=? WHERE id=?",
                     (request.form.get("nom", b["nom"]), request.form.get("telephone", b["telephone"]), b["id"]))
    else:
        etat = {"stock": "en stock", "actif": "vendu", "utilise": "déjà entré", "annule": "annulé"}[b["statut"]]
        flash(f"Action impossible : le billet N° {numero:03d} est {etat}.", "erreur")
        return redirect(url_for("admin", q=numero))
    journaliser(b["id"], action, motif)
    db().commit()
    fait = {"annuler": "annulé", "remettre_en_stock": "remis en stock", "reactiver": "réactivé", "corriger": "corrigé"}
    flash(f"Billet N° {numero:03d} {fait[action]}.")
    return redirect(url_for("admin", q=numero))


@app.get("/admin/export/<quoi>.csv")
@connecte("admin")
def admin_export(quoi):
    if quoi == "billets":
        rows = db().execute("""SELECT b.numero, b.type_pass, b.prix, b.statut, b.nom, b.telephone, b.filiere,
            b.montant, b.promo reduction, b.mode_paiement, b.ref_paiement, v.nom vendeur, b.date_vente, b.date_entree, b.porte
            FROM billets b LEFT JOIN utilisateurs v ON v.id=b.vendeur_id ORDER BY b.numero""").fetchall()
    elif quoi == "journal":
        rows = db().execute("""SELECT j.horodatage, j.action, b.numero, u.nom utilisateur, j.motif FROM journal j
            LEFT JOIN billets b ON b.id=j.billet_id LEFT JOIN utilisateurs u ON u.id=j.utilisateur_id
            ORDER BY j.id""").fetchall()
    else:
        abort(404)
    out = io.StringIO()
    w = csv.writer(out, delimiter=";")
    w.writerow(rows[0].keys() if rows else ["vide"])
    w.writerows([tuple(r) for r in rows])
    return Response("﻿" + out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=gala_{quoi}.csv"})


@app.get("/admin/liste-secours")
@connecte("admin")
def liste_secours():
    rows = db().execute("SELECT numero,type_pass,nom,statut FROM billets WHERE statut IN ('actif','utilise')"
                        " ORDER BY nom COLLATE NOCASE").fetchall()
    return render_template("liste.html", rows=rows, date=maintenant())


# ---------------------------------------------------------------- statique --
@app.get("/")
def index():
    return send_from_directory(os.path.join(ICI, "static"), "index.html")


@app.get("/sw.js")
def sw():
    r = send_from_directory(os.path.join(ICI, "static"), "sw.js")
    r.headers["Cache-Control"] = "no-cache"
    return r


# --------------------------------------------------------------------- CLI --
def cli():
    with app.app_context():
        c = db()
        c.executescript(SCHEMA)
        cmd = sys.argv[1]
        if cmd == "migrer":
            migrer(c)
            print("Base à jour.")
        elif cmd == "init":
            nom, pin = sys.argv[2], sys.argv[3]
            c.execute("INSERT INTO utilisateurs(nom,role,pin_hash) VALUES(?,?,?)",
                      (nom, "admin", generate_password_hash(pin)))
            c.commit()
            print(f"Admin '{nom}' créé.")
        elif cmd == "importer":
            n = 0
            with open(sys.argv[2]) as f:
                for r in csv.DictReader(f):
                    c.execute("INSERT OR IGNORE INTO billets(numero,type_pass,prix,jeton,sceau,code_secours)"
                              " VALUES(?,?,?,?,?,?)", (int(r["numero"]), r["type_pass"], int(r["prix"]),
                                                     r["jeton"], r["sceau"], r["code_secours"]))
                    n += c.execute("SELECT changes()").fetchone()[0]
            c.commit()
            print(f"{n} billets importés.")
        else:
            sys.exit(__doc__)


if __name__ == "__main__":
    if len(sys.argv) > 1:
        cli()
    else:
        with app.app_context():
            db().executescript(SCHEMA)
            migrer(db())
        app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)),
                ssl_context="adhoc" if os.environ.get("GALA_HTTPS") else None)
