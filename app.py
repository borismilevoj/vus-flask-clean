# ===== app.py ================================================================
from __future__ import annotations

# --- Stdlib
import io
import os
import shutil
import re
import sqlite3
import threading
import traceback
import unicodedata
from datetime import date, datetime, timedelta
from functools import wraps
from pathlib import Path
import re
import unicodedata
# --- Flask / 3rd-party
from flask import (
    Flask,
    request,
    render_template,
    redirect,
    url_for,
    flash,
    jsonify,
    send_from_directory,
    abort,
    session,
    current_app,
)
from werkzeug.utils import secure_filename
from PIL import Image

print("APP FILE:", __file__)


# --- Lokalni moduli
from krizanka import pridobi_podatke_iz_xml
from uvoz_cc_csv_vus import run as uvoz_cc_run

# --- .env (ne prepiše ročno nastavljenih env spremenljivk)
try:
    from dotenv import load_dotenv
    load_dotenv(override=False)
except Exception:
    pass


# preprost global za status uvoza ALL
UVOZ_CC_ALL_STATUS = {
    "running": False,
    "last_msg": None,
    "last_error": None,
}

# Menjava baze je namenoma serijska: med nalaganjem ali zamenjavo ne sme teči
# stari neposredni CC uvoz.
DB_SWAP_LOCK = threading.Lock()

def normaliziraj_geslo(s: str) -> str:
    """
    Odstrani šumnike/naglase in posebne znake, da dobimo "čisto" osnovo
    za ime datoteke (npr. 'Müller čŠž' -> 'Muller cSz').
    """
    if not s:
        return ""
    # NFKD razbije črke z naglasi, encode/decode pobriše ne-ASCII
    s_norm = unicodedata.normalize("NFKD", s)
    s_ascii = s_norm.encode("ascii", "ignore").decode("ascii")
    return s_ascii



# ===== DB config (Path + opcijski URI) =======================================
VUS_DB_URL = (os.getenv("VUS_DB_URL") or "").strip()

# ===== DB config (Path + opcijski URI) =======================================
VUS_DB_URL = (os.getenv("VUS_DB_URL") or "").strip()

def _resolve_db() -> tuple[Path, str | None]:
    """
    Vrne (DB_PATH kot Path, DB_URI kot 'file:...' ali None) — varno in deterministično:
    - 1) VUS_DB_URL=file:... če datoteka obstaja
    - 2) VUS_DB_PATH / DB_PATH če obstaja
    - 3) projektna data/VUS.db (če obstaja)  <-- lokalni default za ta projekt
    - 4) projektna var/data/VUS.db (če obstaja)
    - 5) fallback: ~/Documents/VUS/VUS.db
    """

    proj_dir = Path(__file__).resolve().parent

    # 1) URL (file:)
    if VUS_DB_URL.startswith("file:"):
        raw = VUS_DB_URL[5:].split("?", 1)[0]
        p = Path(raw)
        if p.exists():
            return p, VUS_DB_URL
        else:
            print(f"[VUS][WARN] Ignoriram VUS_DB_URL (ne obstaja): {p}")

    # 2) PATH-varianti
    for k in ("VUS_DB_PATH", "DB_PATH"):
        v = (os.getenv(k) or "").strip()
        if v:
            p = Path(v)
            if p.exists():
                return p, None
            else:
                print(f"[VUS][WARN] Ignoriram {k} (ne obstaja): {p}")

    # 3) projektna data/VUS.db
    proj_data_db = proj_dir / "data" / "VUS.db"
    if proj_data_db.exists():
        return proj_data_db, None

    # 4) projektna var/data/VUS.db
    proj_var_db = proj_dir / "var" / "data" / "VUS.db"
    if proj_var_db.exists():
        return proj_var_db, None

    # 5) fallback: Documents\VUS\VUS.db
    fallback = Path.home() / "Documents" / "VUS" / "VUS.db"
    return fallback, None


DB_PATH, DB_URI = _resolve_db()
print(f"[VUS] DB_PATH = {DB_PATH} (exists={DB_PATH.exists()})")
if DB_URI:
    print(f"[VUS] DB_URI   = {DB_URI}")

def get_conn(readonly: bool = False) -> sqlite3.Connection:
    """Enotna SQLite povezava (RO/RW)."""
    if DB_URI:
        s, is_uri = DB_URI, True
    else:
        if readonly:
            s, is_uri = f"file:{DB_PATH.resolve().as_posix()}?mode=ro&cache=shared&immutable=1", True
        else:
            s, is_uri = str(DB_PATH), False
    con = sqlite3.connect(s, uri=is_uri, timeout=10.0, check_same_thread=False, isolation_level=None)
    con.execute("PRAGMA foreign_keys = ON;")
    con.execute("PRAGMA busy_timeout = 5000;")
    return con


# ===== Flask app =============================================================
app = Flask(__name__, static_folder="static", static_url_path="/static")
app.url_map.strict_slashes = False
import os

app.secret_key = os.environ.get("SECRET_KEY")

if not app.secret_key:
    raise RuntimeError("SECRET_KEY ni nastavljen")
# ali katerikoli drug dolg string, samo da NI None/prazen

from pathlib import Path

# ... app = Flask(__name__) ...

COUNT_FILE = Path(app.root_path) / "data" / "count.txt"

def read_passwords_count():
    try:
        con = get_conn(readonly=True)
        try:
            return con.execute("SELECT COUNT(*) FROM slovar").fetchone()[0]
        finally:
            con.close()
    except Exception as e:
        print("Napaka pri branju stevca iz VUS.db:", e)
        return None



ALLOWED_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}

import re
import unicodedata

MAX_IMAGE_WORDS = 30
# isto kot si imel od začetka


from pathlib import Path
import unicodedata, re

MAX_IMAGE_WORDS = 30  # <-- ena številka, enkrat

from pathlib import Path

IMAGE_EXTS = [".jpg", ".jpeg", ".png", ".webp"]
_IMAGE_EXTS_SET = {e.lower() for e in IMAGE_EXTS}

def _strip_known_image_ext(s: str) -> str:
    """
    Če input izgleda kot filename/path z znano slikovno končnico,
    odstrani končnico in mapo (npr. 'static/Images/a.png' -> 'a').
    Drugače vrne original.
    """
    s = (s or "").strip()
    if not s:
        return s

    p = Path(s)
    suffix = (p.suffix or "").lower()
    if suffix in _IMAGE_EXTS_SET:
        return p.stem  # samo ime brez končnice
    return s

def naredi_slug_iz_opisa(opis: str, dodatno: str = "", max_words: int = MAX_IMAGE_WORDS) -> str:
    import unicodedata, re

    opis = _strip_known_image_ext(opis)
    dodatno = _strip_known_image_ext(dodatno)

    text = " ".join(part for part in [(opis or "").strip(), (dodatno or "").strip()] if part).strip()
    if not text:
        return "slika"

    words = text.split()[:max_words]
    s = " ".join(words)

    s = unicodedata.normalize("NFD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = s.lower()
    s = re.sub(r"[^a-z0-9]+", "_", s)
    s = re.sub(r"_+", "_", s).strip("_")
    return s or "slika"

def make_image_filename_from_opis(opis: str, dodatno: str = "", ext: str = ".jpg") -> str:
    slug = naredi_slug_iz_opisa(opis, dodatno, max_words=MAX_IMAGE_WORDS)
    ext = (ext or ".jpg").lower()
    if not ext.startswith("."):
        ext = "." + ext
    return f"{slug}{ext}"

def _images_dir():
    # pomembno: Images z veliko I
    return Path(app.static_folder) / "Images"

def find_existing_image_filename(opis: str, dodatno: str = "", max_dupes: int = 9) -> str | None:
    """
    Vrne filename, ki dejansko obstaja v static/Images.
    Proba:
      - novo slug (npr. 30 besed)
      - Windows dupes: " (1)", " (2)", ...
      - fallback še na staro 15-besedno varianto (da starih slik ne razbije)
    """
    img_dir = _images_dir()
    if not img_dir.exists():
        return None

    # 1) najprej "nova" varianta -> SLUG, brez končnice
    # preveri tudi 40-besedne starejše slike
    base40 = naredi_slug_iz_opisa(opis, dodatno, max_words=40)

    # trenutna standardna varianta
    # starejša 40-besedna varianta
    base40 = naredi_slug_iz_opisa(opis, dodatno, max_words=40)
    base30 = naredi_slug_iz_opisa(opis, dodatno, max_words=MAX_IMAGE_WORDS)

    # 2) fallback: staro obnašanje 15 besed
    def base15_local(opis: str, dodatno: str = "") -> str:
        import unicodedata, re

        opis = _strip_known_image_ext(opis)
        dodatno = _strip_known_image_ext(dodatno)

        text = " ".join(part for part in [(opis or "").strip(), (dodatno or "").strip()] if part).strip()
        if not text:
            return "slika"
        words = text.split()[:15]
        s = " ".join(words)
        s = unicodedata.normalize("NFD", s)
        s = "".join(ch for ch in s if not unicodedata.combining(ch))
        s = s.lower()
        s = re.sub(r"[^a-z0-9]+", "_", s)
        s = re.sub(r"_+", "_", s).strip("_")
        return s or "slika"

    base15 = base15_local(opis, dodatno)

    # kandidati v pravem vrstnem redu
    bases = []

    for base in (base40, base30, base15):
        if base and base not in bases:
            bases.append(base)

    for base in bases:
        # a) exact (brez (1))
        for ext in IMAGE_EXTS:
            p = img_dir / f"{base}{ext}"
            if p.exists():
                return p.name

        # b) windows duplicate (1..max_dupes)
        for i in range(1, max_dupes + 1):
            for ext in IMAGE_EXTS:
                p = img_dir / f"{base} ({i}){ext}"
                if p.exists():
                    return p.name

    return None

# ===== Helpers ===============================================================

def login_required(f):
    @wraps(f)
    def _wrap(*a, **kw):
        if not session.get("admin_logged_in"):
            return redirect(url_for("admin_login"))
        return f(*a, **kw)
    return _wrap
@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    error = None

    if request.method == "POST":
        password = (request.form.get("password") or "").strip()
        expected = (os.environ.get("ADMIN_PASSWORD") or "").strip()

        if expected and password == expected:
            session["admin_logged_in"] = True
            return redirect(url_for("admin"))

        error = "Napačno geslo."

    return render_template_string("""
        <!doctype html>
        <html lang="sl">
        <head>
            <meta charset="utf-8">
            <title>VUS Admin prijava</title>
        </head>
        <body>
            <h2>VUS Admin prijava</h2>

            {% if error %}
                <p style="color:red;">{{ error }}</p>
            {% endif %}

            <form method="post">
                <label>Geslo:</label><br>
                <input type="password" name="password" required autofocus>
                <br><br>
                <button type="submit">Prijava</button>
            </form>
        </body>
        </html>
    """, error=error)
@app.get("/admin/logout")
def admin_logout():
    session.pop("admin_logged_in", None)
    return redirect(url_for("admin_login"))
# ===== Home + favicon ========================================================
@app.get("/")
def home():
    passwords_count = read_passwords_count()
    return render_template("home.html", passwords_count=passwords_count)



@app.get("/home")
def home_alias():
    return redirect(url_for("home"))


@app.route("/favicon.ico")
def favicon():
    # Začasno brez favicon (204)
    return ("", 204)

from datetime import date

@app.route("/debug/krizanka")
def debug_krizanka():
    danes = date.today().strftime("%Y-%m-%d")

    base = Path("static/Krizanke/CrosswordCompilerApp")
    mapa = base / danes[:7]

    xml = mapa / f"{danes}.xml"
    js = mapa / f"{danes}.js"

    return jsonify({
        "datum": danes,
        "xml_obstaja": xml.exists(),
        "js_obstaja": js.exists(),
        "pot_xml": str(xml),
        "pot_js": str(js)
    })
from datetime import date
from pathlib import Path
from calendar import monthrange
from flask import jsonify, request

@app.route("/debug/krizanke")
def debug_krizanke():
    mesec_param = request.args.get("mesec")

    if mesec_param:
        try:
            leto, mesec = map(int, mesec_param.split("-"))
        except ValueError:
            return jsonify({
                "napaka": "Uporabi format meseca YYYY-MM, npr. 2026-05"
            }), 400
    else:
        danes = date.today()
        leto = danes.year
        mesec = danes.month

    base = Path("static/Krizanke/CrosswordCompilerApp")
    mapa_meseca = base / f"{leto}-{mesec:02d}"

    st_dni = monthrange(leto, mesec)[1]
    rezultat = []

    for dan in range(1, st_dni + 1):
        datum = f"{leto}-{mesec:02d}-{dan:02d}"
        xml = mapa_meseca / f"{datum}.xml"
        js = mapa_meseca / f"{datum}.js"

        rezultat.append({
            "datum": datum,
            "xml_obstaja": xml.exists(),
            "js_obstaja": js.exists(),
            "oba_obstajata": xml.exists() and js.exists()
        })

    return jsonify({
        "mesec": f"{leto}-{mesec:02d}",
        "mapa": str(mapa_meseca),
        "krizanke": rezultat
    })

# ===== JAVNA STRAN POSAMEZNEGA GESLA – SEO ================================

@app.get("/geslo/<path:geslo>", endpoint="javno_geslo")
def javno_geslo(geslo):
    geslo = (geslo or "").strip()

    if not geslo:
        abort(404)

    con = get_conn(readonly=True)

    try:
        rows = con.execute("""
            SELECT geslo, opis
            FROM slovar_sortiran
            WHERE geslo = ? COLLATE NOCASE
            ORDER BY
                CASE
                    WHEN instr(opis, ' - ') > 0
                    THEN 0
                    ELSE 1
                END,

                trim(
                    CASE
                        WHEN instr(opis, ' - ') > 0 THEN
                            CASE
                                WHEN instr(
                                    substr(opis, instr(opis, ' - ') + 3),
                                    '('
                                ) > 0
                                THEN substr(
                                    substr(opis, instr(opis, ' - ') + 3),
                                    1,
                                    instr(
                                        substr(opis, instr(opis, ' - ') + 3),
                                        '('
                                    ) - 1
                                )
                                ELSE substr(opis, instr(opis, ' - ') + 3)
                            END
                        ELSE opis
                    END
                ) COLLATE NOCASE,

                opis COLLATE NOCASE
        """, (geslo,)).fetchall()
    finally:
        con.close()

    if not rows:
        abort(404)

    pravo_geslo = rows[0][0]

    opisi = [
        r[1].strip()
        for r in rows
        if r[1] and r[1].strip()
    ]

    return render_template(
        "geslo.html",
        geslo=pravo_geslo,
        opisi=opisi
    )

from flask import Response
# ===== SEO: SITEMAP + ROBOTS.TXT ==========================================

from flask import Response
from xml.sax.saxutils import escape

SITEMAP_CHUNK = 45000


@app.get("/sitemap.xml")
def sitemap_index():
    con = get_conn(readonly=True)

    try:
        count = con.execute("""
            SELECT COUNT(DISTINCT geslo)
            FROM slovar_sortiran
            WHERE geslo IS NOT NULL
              AND trim(geslo) <> ''
        """).fetchone()[0]
    finally:
        con.close()

    pages = (count + SITEMAP_CHUNK - 1) // SITEMAP_CHUNK

    xml = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
    ]

    for page in range(1, pages + 1):
        url = url_for(
            "sitemap_gesla",
            page=page,
            _external=True,
            _scheme="https"
        )

        xml.append("  <sitemap>")
        xml.append(f"    <loc>{escape(url)}</loc>")
        xml.append("  </sitemap>")

    portal_url = url_for(
        "sitemap_portal",
        _external=True,
        _scheme="https"
    )

    xml.append("  <sitemap>")
    xml.append(f"    <loc>{escape(portal_url)}</loc>")
    xml.append("  </sitemap>")

    xml.append("</sitemapindex>")

    return Response(
        "\n".join(xml),
        mimetype="application/xml"
    )

@app.get("/sitemap-portal.xml")
def sitemap_portal():
    endpoints = ["home", "isci_vzorec", "krizanka"]

    xml = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
    ]

    for endpoint in endpoints:
        url = url_for(
            endpoint,
            _external=True,
            _scheme="https"
        )
        xml.append("  <url>")
        xml.append(f"    <loc>{escape(url)}</loc>")
        xml.append("  </url>")

    xml.append("</urlset>")

    return Response(
        "\n".join(xml),
        mimetype="application/xml"
    )


@app.get("/robots.txt")
def robots_txt():
    vsebina = """User-agent: *
Allow: /

Sitemap: https://vus-krizanke.si/sitemap.xml
"""
    return Response(
        vsebina,
        mimetype="text/plain"
    )

    return Response(
        "\n".join(xml),
        mimetype="application/xml"
    )

@app.get("/sitemap-gesla-<int:page>.xml")
def sitemap_gesla(page):
    if page < 1:
        abort(404)

    offset = (page - 1) * SITEMAP_CHUNK

    con = get_conn(readonly=True)

    try:
        rows = con.execute("""
            SELECT DISTINCT geslo
            FROM slovar_sortiran
            WHERE geslo IS NOT NULL
              AND trim(geslo) <> ''
            ORDER BY geslo COLLATE NOCASE
            LIMIT ? OFFSET ?
        """, (SITEMAP_CHUNK, offset)).fetchall()
    finally:
        con.close()

    if not rows:
        abort(404)

    from xml.sax.saxutils import escape

    xml = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
    ]

    for row in rows:
        geslo = row[0]

        url = url_for(
            "javno_geslo",
            geslo=geslo,
            _external=True,
            _scheme="https"
        )

        xml.append("  <url>")
        xml.append(f"    <loc>{escape(url)}</loc>")
        xml.append("  </url>")

    xml.append("</urlset>")

    return Response(
        "\n".join(xml),
        mimetype="application/xml"
    )



# ===== ISKANJE PO VZORCU =====================================================
@app.get("/isci-vzorec", endpoint="isci_vzorec")
def isci_vzorec_page():
    return render_template("isci_vzorec.html")



STOP_BESEDE = {
    "in", "ali", "je", "so", "ki", "se", "na", "v", "iz",
    "za", "od", "do", "pri", "po", "s", "z", "ter"
}


def normaliziraj_iskanje(text):
    """Male črke, brez šumnikov in odvečnih ločil."""
    text = (text or "").strip().lower()

    text = unicodedata.normalize("NFD", text)
    text = "".join(
        znak for znak in text
        if not unicodedata.combining(znak)
    )

    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def razdeli_iskanje(text):
    """Vrne pomembne besede iz dodatnega iskalnega izraza."""
    norm = normaliziraj_iskanje(text)

    return [
        beseda
        for beseda in norm.split()
        if len(beseda) >= 2 and beseda not in STOP_BESEDE
    ]


@app.post("/isci_vzorec", endpoint="isci_vzorec_api")
def isci_vzorec_api():
    """
    API za iskanje po vzorcu.
    Pričakuje JSON: { vzorec, dolzina, dodatno }
    Vrne seznam: [{ GESLO: ..., OPIS: ... }, ...]
    """
    import sys, traceback, sqlite3

    try:
        data = request.get_json(silent=True) or {}

        vzorec = (data.get("vzorec") or "").strip().upper()
        try:
            dolzina = int(data.get("dolzina") or 0)
        except (TypeError, ValueError):
            dolzina = 0
        dodatno = (data.get("dodatno") or "").strip()

        # če ni ne vzorca ne dodatnega filtra, nima smisla iskati
        if not vzorec and not dodatno:
            return jsonify([])

        like = vzorec  # '_' je wildcard za en znak v LIKE

        con = get_conn(readonly=True)
        con.create_function("NORM", 1, normaliziraj_iskanje)
        cur = con.cursor()

        table = "slovar_sortiran"

        # (po želji) debug: katera DB je odprta
        try:
            db_list = cur.execute("PRAGMA database_list;").fetchall()
            print("DB LIST (isci_vzorec):", db_list, file=sys.stderr, flush=True)
        except Exception:
            pass

        # preberi stolpce
        cols_raw = list(cur.execute(f"PRAGMA table_info({table});"))
        name_map = {(row[1] or "").lower(): row[1] for row in cols_raw}

        # stolpec za geslo
        geslo_col = None
        for cand in ("geslo", "word", "beseda"):
            if cand in name_map:
                geslo_col = name_map[cand]
                break

        # stolpec za opis
        desc_col = None
        for cand in ("opis", "razlaga", "opis_gesla", "clue"):
            if cand in name_map:
                desc_col = name_map[cand]
                break

        if not geslo_col:
            con.close()
            return jsonify({
                "ok": False,
                "error": f"V tabeli '{table}' ne najdem stolpca za geslo.",
                "results": []
            }), 200

        # če slučajno ni desc_col, daj prazen string (ampak pri tebi je 'opis')
        if not desc_col:
            desc_col = "''"

        # ignoriramo presledke v geslu + primerjamo case-insensitive prek UPPER
        norm_geslo = f"REPLACE(UPPER({geslo_col}), ' ', '')"

        # --- SQL sestavimo iz nule ---
        sql = f"""
            SELECT {geslo_col}, {desc_col}
            FROM {table}
            WHERE {norm_geslo} LIKE ?
        """
        params = [like]

        # filter po dolžini (brez presledkov)
        if dolzina > 0:
            sql += f" AND LENGTH({norm_geslo}) = ?"
            params.append(dolzina)

        # Dodatni filter: vse pomembne besede, ne glede na vrstni red
        if dodatno:
            iskane_besede = razdeli_iskanje(dodatno)
            iskani_stolpec = desc_col if desc_col != "''" else geslo_col

            for beseda in iskane_besede:
                sql += f" AND NORM({iskani_stolpec}) LIKE ?"
                params.append(f"%{beseda}%")

        # --- SORT: za isto geslo razvrsti PO IMENU ZA ' - ' ---
        # 1) has_dash: najprej tisti, ki imajo " - "
        # 2) name_key: del ZA " - ", brez letnic "(...)" (da dobiš Allan/Angus/Candace...)
        if desc_col != "''":
            has_dash = f"CASE WHEN instr({desc_col}, ' - ') > 0 THEN 0 ELSE 1 END"

            # del ZA " - "
            after_dash = f"substr({desc_col}, instr({desc_col}, ' - ') + 3)"

            # odreži pri "(" če obstaja (da ignoriramo letnice)
            name_key = f"""
                trim(
                    CASE
                        WHEN instr({desc_col}, ' - ') > 0 THEN
                            CASE
                                WHEN instr({after_dash}, '(') > 0
                                THEN substr({after_dash}, 1, instr({after_dash}, '(') - 1)
                                ELSE {after_dash}
                            END
                        ELSE {desc_col}
                    END
                )
            """

            sql += f"""
                ORDER BY
                    {geslo_col} COLLATE NOCASE,   -- primarno po geslu (da so CAMERON skupaj)
                    {has_dash},                   -- potem " - " prednost
                    {name_key} COLLATE NOCASE,    -- potem Allan, Angus, Candace...
                    {desc_col} COLLATE NOCASE     -- stabilnost
                LIMIT 500
            """
        else:
            # fallback če ni opisa
            sql += f" ORDER BY {geslo_col} COLLATE NOCASE LIMIT 500"

        # debug (po želji)
        # print("isci_vzorec_api SQL:", sql, "params:", params, file=sys.stderr, flush=True)

        try:
            rows = cur.execute(sql, params).fetchall()
        except sqlite3.OperationalError as e:
            print("isci_vzorec_api SQL ERROR:", e, file=sys.stderr)
            traceback.print_exc()
            con.close()
            return jsonify({"ok": False, "error": str(e), "results": []}), 200

        con.close()

        results = [{"GESLO": r[0], "OPIS": (r[1] or "")} for r in rows]
        return jsonify(results)

    except Exception as e:
        print("isci_vzorec_api ERROR:", e, file=sys.stderr)
        traceback.print_exc()
        return jsonify({"ok": False, "error": str(e), "results": []}), 200

@app.get("/arhiv-krizanke", endpoint="arhiv_krizanke_legacy_redirect")
def _arhiv_krizanke_legacy_redirect():
    # stari URL samo preusmeri na pravi arhiv
    return redirect(url_for("arhiv_krizank"))


# ===== Diag: pregled vseh poti ===============================================

@app.get("/__routes__")
def __routes__():
    rows = []
    for rule in app.url_map.iter_rules():
        methods = ",".join(sorted(rule.methods - {"HEAD", "OPTIONS"}))
        rows.append(f"{rule.endpoint:35s} {methods:8s} {rule.rule}")
    rows.sort()
    return "<pre>" + "\n".join(rows) + "</pre>"


@app.get("/debug_slovar")
def debug_slovar():
    """
    Hiter test na Renderju: ali baza in tabela 'slovar' obstajata.
    """
    import sys, traceback, sqlite3

    try:
        con = get_conn(readonly=True)
        cur = con.cursor()
        cols = list(cur.execute("PRAGMA table_info(slovar);"))
        if not cols:
            con.close()
            return jsonify(ok=False, msg="Tabela 'slovar' ne obstaja ali je prazna PRAGMA."), 200

        try:
            row = cur.execute("SELECT COUNT(*) FROM slovar;").fetchone()
            n = int(row[0] or 0)
        except sqlite3.OperationalError as e:
            con.close()
            return jsonify(ok=False, msg=f"Napaka pri SELECT COUNT(*): {e}"), 200

        con.close()
        return jsonify(ok=True, count=n, msg="Tabela 'slovar' je dosegljiva."), 200

    except Exception as e:
        print("debug_slovar ERROR:", e, file=sys.stderr)
        traceback.print_exc()
        return jsonify(ok=False, msg=str(e)), 200



# ===== API: števec (COUNT slovar) ============================================
from pathlib import Path
import os

def _resolve_cc_clues_file() -> Path:
    # 1) Render override (najbolj ziher)
    envp = (os.getenv("CC_CLUES_PATH") or "").strip()
    if envp:
        return Path(envp)

    # 2) lokalno: projekt/out/cc_clues_UTF8.csv
    return Path(__file__).resolve().parent / "out" / "cc_clues_UTF8.csv"

def _count_nonempty_lines(p: Path) -> int:
    n = 0
    with p.open("rb") as f:
        for line in f:
            if line.strip():
                n += 1
    return n

@app.get("/api/stevec", endpoint="api_stevec")
def api_stevec():
    try:
        import os

        cc_path = (os.getenv("CC_CLUES_PATH") or "").strip()

        if not cc_path or not os.path.exists(cc_path):
            return jsonify(ok=False, msg="CC_CLUES_PATH ne obstaja", count=0), 500

        with open(cc_path, "r", encoding="utf-8", errors="ignore") as f:
            # -1 če ima CSV header
            n = sum(1 for _ in f) - 1

        return jsonify(ok=True, count=n)

    except Exception as e:
        return jsonify(ok=False, msg=str(e), count=0), 500



# ===== PREVERI GESLO (exact, NOCASE) + API alias =============================
@app.route("/preveri_geslo", methods=["GET", "POST"], endpoint="preveri_geslo")
def preveri_geslo():
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        sql = ""
        params = []
        q = data.get("geslo") or request.form.get("geslo") or ""
    else:
        q = request.args.get("geslo") or request.args.get("q") or ""

    q = (q or "").strip()
    if not q:
        return jsonify(ok=False, error="Manjka 'geslo'."), 400

    # normalizacija: NBSP -> space, collapse spaces, in key brez presledkov
    q_norm = q.replace("\u00A0", " ")
    q_norm = " ".join(q_norm.split())
    q_compact = q_norm.replace(" ", "")

    try:
        con = get_conn(readonly=True)

        # 1) preštej vse zadetke (case-insensitive, ignorira presledke)
        row = con.execute(
            "SELECT COUNT(*) FROM slovar "
            "WHERE replace(geslo, ' ', '') = ?;",
            (q_compact,),
        ).fetchone()

        count = int(row[0] or 0)

        # 2) pobereš še vse zadetke (dejanski zapis gesla v bazi)
        rows = con.execute(
            "SELECT geslo FROM slovar "
            "WHERE replace(geslo, ' ', '') = ?;",
            (q_compact,),
        ).fetchall()

        exact = [r[0] for r in rows]

        con.close()

        return jsonify(
            ok=True,
            exists=(count > 0),
            geslo=q_norm,
            exact=exact,
            count=count,
        )
    except Exception as e:
        return jsonify(ok=False, error=str(e)), 500


@app.route("/api/preveri_geslo", methods=["GET", "POST"], endpoint="api_preveri_geslo")
def api_preveri_geslo():
    return preveri_geslo()


@app.get("/api/gesla_admin")
@login_required
def api_gesla_admin():
    q = (request.args.get("geslo") or "").strip()
    if not q:
        return jsonify(ok=False, msg="Manjka 'geslo'."), 400

    # normalizacija: NBSP -> space, collapse spaces
    q_norm = q.replace("\u00A0", " ")
    q_norm = " ".join(q_norm.split())

    # ključ: brez presledkov + lower (za case-insensitive primerjavo)
    q_key = q_norm.replace(" ", "").lower()

    con = get_conn(readonly=True)
    cur = con.cursor()

    cols_raw = list(cur.execute("PRAGMA table_info(slovar);"))
    name_map = {(row[1] or "").lower(): row[1] for row in cols_raw}

    desc_col = None
    for cand in ("opis", "razlaga", "opis_gesla", "clue"):
        if cand in name_map:
            desc_col = name_map[cand]
            break

    results = []

    if desc_col:
        sql = f"""
            SELECT id, geslo, {desc_col}
            FROM slovar
            WHERE replace(lower(geslo), ' ', '') = ?
            ORDER BY id;
        """
        rows = cur.execute(sql, (q_key,)).fetchall()
        for rid, g, desc in rows:
            results.append({"id": rid, "geslo": g, "razlaga": desc or ""})
    else:
        sql = """
            SELECT id, geslo
            FROM slovar
            WHERE replace(lower(geslo), ' ', '') = ?
            ORDER BY id;
        """
        rows = cur.execute(sql, (q_key,)).fetchall()
        for rid, g in rows:
            results.append({"id": rid, "geslo": g, "razlaga": ""})

    con.close()
    return jsonify(ok=True, results=results)


@app.route("/api/preveri", methods=["GET", "POST"], endpoint="api_preveri_legacy")
def api_preveri_legacy():
    """
    Legacy endpoint, da stari frontend /api/preveri še vedno dela.
    Interno samo kliče preveri_geslo().
    """
    return preveri_geslo()



# ===== Admin: render (front kliče /api/stevec) ===============================

@app.get("/admin")
@login_required
def admin():
    return render_template("admin.html", DB_PATH=DB_PATH)

# ADMIN PRISPEVKI - arhiv in varna obdelava
import hashlib
from datetime import datetime as _prispevki_datetime

def _prispevki_pot():
    return (Path("/var/data/prispevki.txt")
            if os.name != "nt" and Path("/var/data").is_dir()
            else Path(__file__).resolve().parent / "prispevki.txt")

def _ustvari_arhiv_prispevkov(con):
    con.execute("""
        CREATE TABLE IF NOT EXISTS arhiv_prispevkov (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            izvirni_id INTEGER NOT NULL,
            kontrola TEXT NOT NULL,
            datum_oddaje TEXT,
            predlagatelj TEXT,
            prvotno_geslo TEXT,
            prvotni_opis TEXT,
            koncno_geslo TEXT,
            koncni_opis TEXT,
            status TEXT NOT NULL CHECK (status IN ('potrjen', 'zavrnjen')),
            datum_obdelave TEXT NOT NULL,
            slovar_id INTEGER,
            UNIQUE (kontrola, izvirni_id)
        )
    """)

@app.post("/admin/prispevki/obdelaj")
@login_required
def admin_obdelaj_prispevek():
    podatki = request.get_json(silent=True) or {}
    try:
        izvirni_id = int(podatki.get("id", 0))
    except (TypeError, ValueError):
        return jsonify(ok=False, msg="Neveljaven ID prispevka."), 400
    kontrola = str(podatki.get("kontrola") or "")
    dejanje = str(podatki.get("dejanje") or "")
    geslo = " ".join(str(podatki.get("geslo") or "").split()).strip()
    opis = " ".join(str(podatki.get("opis") or "").split()).strip()
    if izvirni_id < 1 or len(kontrola) != 64 or dejanje not in ("potrjen", "zavrnjen"):
        return jsonify(ok=False, msg="Neveljavna zahteva."), 400
    if dejanje == "potrjen" and (not geslo or not opis):
        return jsonify(ok=False, msg="Vnesi geslo in opis."), 400
    if len(geslo) > 200 or len(opis) > 4000:
        return jsonify(ok=False, msg="Geslo ali opis je predolg."), 400

    con = None
    try:
        con = get_conn(readonly=False)
        con.execute("BEGIN IMMEDIATE")
        _ustvari_arhiv_prispevkov(con)
        pot = _prispevki_pot()
        with pot.open("r", encoding="utf-8") as f:
            # Izvirni ID je stevilka vrstice; datoteke ne prepisujemo.
            vrstica = next((v for i, v in enumerate(f, 1) if i == izvirni_id), None)
        if vrstica is None:
            con.rollback()
            return jsonify(ok=False, msg="Prispevek ne obstaja vec."), 409
        izvirnik = vrstica.rstrip("\r\n")
        if hashlib.sha256(izvirnik.encode("utf-8")).hexdigest() != kontrola:
            con.rollback()
            return jsonify(ok=False, msg="Prispevek se je spremenil. Osvezi stran."), 409
        deli = izvirnik.split(" | ", 3)
        if len(deli) != 4:
            con.rollback()
            return jsonify(ok=False, msg="Neveljaven izvirni zapis."), 409
        if con.execute("SELECT 1 FROM arhiv_prispevkov WHERE izvirni_id=? AND kontrola=?",
                       (izvirni_id, kontrola)).fetchone():
            con.rollback()
            return jsonify(ok=False, msg="Prispevek je ze obdelan. Osvezi stran."), 409

        datum, predlagatelj, prvotno_geslo, prvotni_opis = deli
        slovar_id = None
        if dejanje == "potrjen":
            # Isti opis za isto geslo je dvojnik; drugi pomeni so dovoljeni.
            dvojnik = con.execute("""
                SELECT id FROM slovar
                WHERE lower(replace(trim(geslo), ' ', '')) = lower(replace(?, ' ', ''))
                  AND lower(trim(opis)) = lower(trim(?)) LIMIT 1
            """, (geslo, opis)).fetchone()
            if dvojnik:
                con.rollback()
                return jsonify(ok=False, msg="Enako geslo z enakim opisom ze obstaja (ID %s)." % dvojnik[0]), 409
            cur = con.execute("INSERT INTO slovar (geslo, opis) VALUES (?, ?)", (geslo, opis))
            slovar_id = cur.lastrowid
        con.execute("""
            INSERT INTO arhiv_prispevkov
            (izvirni_id, kontrola, datum_oddaje, predlagatelj,
             prvotno_geslo, prvotni_opis, koncno_geslo, koncni_opis,
             status, datum_obdelave, slovar_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (izvirni_id, kontrola, datum, predlagatelj,
              prvotno_geslo, prvotni_opis, geslo, opis,
              dejanje, _prispevki_datetime.now().isoformat(), slovar_id))
        con.commit()
        return jsonify(ok=True, msg=("Prispevek potrjen in shranjen v slovar."
                                     if dejanje == "potrjen" else "Prispevek zavrnjen in arhiviran."))
    except Exception as e:
        if con is not None:
            con.rollback()
        app.logger.exception("Napaka pri obdelavi prispevka")
        return jsonify(ok=False, msg="Obdelava ni uspela. Preveri dnevnik Flask."), 500
    finally:
        if con is not None:
            con.close()


@app.get("/admin/prispevki")
@login_required
def admin_prispevki():
    pot = (Path("/var/data/prispevki.txt") if os.name != "nt" and Path("/var/data").is_dir() else Path(__file__).resolve().parent / "prispevki.txt")
    prispevki = []
    if pot.is_file():
        with pot.open("r", encoding="utf-8") as datoteka:
            for stevilka, vrstica in enumerate(datoteka, start=1):
                deli = vrstica.rstrip("\r\n").split(" | ", 3)
                if len(deli) == 4:
                    datum, predlagatelj, geslo, opis = deli
                    prispevki.append({
                        "id": stevilka,
                        "kontrola": __import__("hashlib").sha256(
                            vrstica.rstrip("\r\n").encode("utf-8")
                        ).hexdigest(),
                        "datum": datum,
                        "predlagatelj": predlagatelj,
                        "geslo": geslo,
                        "opis": opis
                    })
    con = get_conn(readonly=False)
    try:
        _ustvari_arhiv_prispevkov(con)
        obdelani = {
            (row[0], row[1])
            for row in con.execute(
                "SELECT izvirni_id, kontrola FROM arhiv_prispevkov"
            )
        }
    finally:
        con.close()

    prispevki = [
        p for p in prispevki
        if (p["id"], p["kontrola"]) not in obdelani
    ]

    prispevki.reverse()
    return render_template("admin_prispevki.html", prispevki=prispevki)


from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent

# CSV, ki ga administrator naloži neposredno iz računalnika.
# Lokalno se lahko po želji nastavi CC_CLUES_PATH; na Renderju ostane na trajnem disku.
CC_CSV_PATH = (os.getenv("CC_CLUES_PATH") or "/var/data/cc_clues_DISPLAY_UTF8.csv").strip()


@app.post("/admin/uvoz-cc-all")
@login_required
def admin_uvoz_cc_all():
    flash(
        "Neposredni uvoz iz CC je iz varnostnih razlogov izključen. "
        "Uporabi preverjeno delovno bazo in gumb »NALOŽI PREVERJENO BAZO«.",
        "warning",
    )
    return redirect(url_for("admin"))


def _validate_vus_database(path: Path) -> int:
    """Preveri samostojno SQLite bazo, preden jo smemo dati v uporabo."""
    uri = f"file:{path.as_posix()}?mode=ro"
    with sqlite3.connect(uri, uri=True) as con:
        check = con.execute("PRAGMA integrity_check").fetchone()[0]
        if check != "ok":
            raise ValueError(f"SQLite integrity_check ni uspel: {check}")

        tables = {
            row[0]
            for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        required = {"slovar", "slovar_sortiran"}
        missing = required - tables
        if missing:
            raise ValueError("V bazi manjkajo tabele: " + ", ".join(sorted(missing)))

        columns = {row[1].lower() for row in con.execute("PRAGMA table_info(slovar)")}
        if not {"geslo", "opis"}.issubset(columns):
            raise ValueError("Tabela slovar nima zahtevanih stolpcev geslo in opis.")

        total = con.execute("SELECT COUNT(*) FROM slovar").fetchone()[0]
        if total < 1000:
            raise ValueError(f"Baza ima sumljivo malo zapisov ({total}).")
    return total


def _backup_live_database(source: Path, backup: Path) -> str:
    """Naredi konsistentno kopijo žive baze; ob že okvarjeni bazi ohrani surovo kopijo."""
    tmp = backup.with_suffix(".writing")
    tmp.unlink(missing_ok=True)
    try:
        with sqlite3.connect(source) as src, sqlite3.connect(tmp) as dst:
            src.backup(dst)
        _validate_vus_database(tmp)
        tmp.replace(backup)
        return "preverjena varnostna kopija"
    except Exception:
        tmp.unlink(missing_ok=True)
        # Že okvarjene žive baze ne moremo prikazati kot zdrave kopije,
        # jo pa ohranimo za morebitno kasnejšo analizo.
        raw_backup = backup.with_name(backup.stem + "_nepreverjena.db")
        shutil.copy2(source, raw_backup)
        return "nepreverjena surova kopija (prejšnja baza je bila že okvarjena)"


@app.post("/admin/nalozi-preverjeno-bazo")
@login_required
def admin_nalozi_preverjeno_bazo():
    if UVOZ_CC_ALL_STATUS["running"]:
        flash("Počakaj, da se morebitni stari uvoz zaključi.", "warning")
        return redirect(url_for("admin"))

    uploaded = request.files.get("file")
    if not uploaded or not uploaded.filename:
        flash("Izberi preverjeno datoteko VUS_CC_preverjena.db.", "warning")
        return redirect(url_for("admin"))
    if not uploaded.filename.lower().endswith(".db"):
        flash("Izbrana datoteka ni SQLite baza s končnico .db.", "danger")
        return redirect(url_for("admin"))

    db_path = Path(DB_PATH)
    staged = db_path.with_name(db_path.name + ".uploading")
    backup = db_path.with_name(db_path.stem + "_backup_pred_zamenjavo.db")

    with DB_SWAP_LOCK:
        try:
            staged.unlink(missing_ok=True)
            uploaded.save(str(staged))
            if staged.stat().st_size < 4096:
                raise ValueError("Naložena datoteka je prazna ali premajhna.")

            total = _validate_vus_database(staged)
            backup_note = _backup_live_database(db_path, backup)

            # staged in živa baza sta na istem trajnem disku, zato je replace atomaren.
            staged.replace(db_path)
            flash(
                f"Preverjena baza je aktivna: {total:,} gesel. "
                f"Ustvarjena je {backup_note} prejšnje baze.",
                "success",
            )
        except Exception as e:
            staged.unlink(missing_ok=True)
            flash(f"Baza ni bila zamenjana: {e}", "danger")

    return redirect(url_for("admin"))


def _run_uvoz_cc_all_bg():
    global UVOZ_CC_ALL_STATUS
    import shutil

    try:
        db_path = Path(DB_PATH)
        csv_path = Path(CC_CSV_PATH)
        if not csv_path.exists():
            raise FileNotFoundError("Naloženi CC CSV na strežniku ne obstaja.")

        # Varnostna kopija je namenoma narejena pred vsakim uvozom.
        backup_path = db_path.with_name(db_path.stem + "_backup_pred_sync.db")
        shutil.copy2(db_path, backup_path)

        # Uporabi preverjeni uvoznik: pravilno prepozna stolpce CC CSV-ja,
        # obstoječa gesla posodobi in nato osveži slovar_sortiran.
        stats = uvoz_cc_run(
            csv_path=str(csv_path),
            db_path=str(db_path),
            import_all=True,
            only_citation_contains=None,
            verbose=False,
            dry_run=False,
        )

        UVOZ_CC_ALL_STATUS["last_msg"] = (
            f"Uvoz končan: dodanih {stats['inserted']}, "
            f"posodobljenih {stats['updated']}, "
            f"preskočenih {stats['skipped']}."
        )

    except Exception as e:
        UVOZ_CC_ALL_STATUS["last_error"] = f"Napaka pri uvozu CC: {e}"
    finally:
        UVOZ_CC_ALL_STATUS["running"] = False


@app.get("/admin/uvoz-cc-status")
@login_required
def admin_uvoz_cc_status():
    return jsonify(ok=True, **UVOZ_CC_ALL_STATUS)


@app.post("/admin/obnovi-zadnji-uvoz-cc")
@login_required
def admin_obnovi_zadnji_uvoz_cc():
    import shutil

    if UVOZ_CC_ALL_STATUS["running"]:
        flash("Obnova med uvozom ni dovoljena. Najprej počakaj na zaključek.", "warning")
        return redirect(url_for("admin"))

    db_path = Path(DB_PATH)
    backup_path = db_path.with_name(db_path.stem + "_backup_pred_sync.db")
    if not backup_path.exists():
        flash("Varnostne kopije pred zadnjim uvozom ni več.", "warning")
        return redirect(url_for("admin"))

    try:
        restore_path = db_path.with_suffix(".restore")
        shutil.copy2(backup_path, restore_path)
        restore_path.replace(db_path)
        backup_path.unlink()
        flash("Baza je obnovljena na stanje pred zadnjim CC uvozom.", "success")
    except Exception as e:
        flash(f"Obnova baze ni uspela: {e}", "danger")

    return redirect(url_for("admin"))


# # 1) GUMB: samo Citation vsebuje "vpis"
# @app.post("/admin/uvoz_cc")
# def admin_uvoz_cc():
#     try:
#         stats = uvoz_cc_run(
#             csv_path=CC_CSV_PATH,
#             db_path=str(DB_PATH),
#             import_all=False,                 # NE ALL
#             only_citation_contains="vpis",    # tukaj filtriramo
#             verbose=False,
#             dry_run=False,
#         )
#         msg = (
#             f"Uvoz iz CC CSV (VPIS): "
#             f"dodanih {stats['inserted']}, "
#             f"posodobljenih {stats['updated']}, "
#             f"preskočenih {stats['skipped']}."
#         )
#         flash(msg, "success")
#     except Exception as e:
#         flash(f"Napaka pri uvozu iz CC CSV (VPIS): {e}", "danger")

#     return redirect(url_for("admin"))


# def _run_uvoz_cc_all_bg():
#     """Teče v ozadju (thread) – uvoz ALL iz CC_CSV_PATH."""
#     global UVOZ_CC_ALL_STATUS
#     UVOZ_CC_ALL_STATUS["running"] = True
#     UVOZ_CC_ALL_STATUS["last_error"] = None
#     UVOZ_CC_ALL_STATUS["last_msg"] = None

#     try:
#         stats = uvoz_cc_run(
#             csv_path=CC_CSV_PATH,
#             db_path=str(DB_PATH),
#             import_all=True,                  # ALL
#             only_citation_contains=None,      # brez filtra
#             verbose=False,
#             dry_run=False,
#         )
#         msg = (
#             f"Uvoz iz CC CSV (ALL) KONČAN: "
#             f"dodanih {stats['inserted']}, "
#             f"posodobljenih {stats['updated']}, "
#             f"preskočenih {stats['skipped']}."
#         )
#         print(msg)
#         UVOZ_CC_ALL_STATUS["last_msg"] = msg

#     except Exception as e:
#         err = f"Napaka pri uvozu iz CC CSV (ALL): {e}"
#         print(err)
#         traceback.print_exc()
#         UVOZ_CC_ALL_STATUS["last_error"] = err

#     finally:
#         UVOZ_CC_ALL_STATUS["running"] = False



#


@app.get("/stevec_gesel")
def stevec_gesel():
    # odpri povezavo na bazo
    con = get_conn()          # uporabi tvojo helper funkcijo
    cur = con.cursor()
    # preštej zapise v glavni tabeli slovar
    cur.execute("SELECT COUNT(*) FROM slovar;")
    n = cur.fetchone()[0] or 0
    con.close()
    # vrni JSON, ki ga bere JS v adminu
    return jsonify({"count": int(n)})



# ===== Križanka po datumu (brez “skoka na danes”) ============================
CC_DIR = Path("static") / "Krizanke" / "CrosswordCompilerApp"

def _cc_paths(d: date) -> tuple[Path, Path]:
    """Vrne dejanske FS poti do .js in .xml za izbran datum (z mesečnimi mapami)."""
    ym = d.strftime("%Y-%m")        # npr. 2025-11
    ds = d.strftime("%Y-%m-%d")     # npr. 2025-11-19
    js_path  = CC_DIR / ym / f"{ds}.js"
    xml_path = CC_DIR / ym / f"{ds}.xml"
    return js_path, xml_path

def _cc_urls(d: date) -> tuple[str, str]:
    """Vrne URL-ja za statične .js in .xml (z mesečnimi mapami)."""
    ym = d.strftime("%Y-%m")
    ds = d.strftime("%Y-%m-%d")
    return (
        url_for("static", filename=f"Krizanke/CrosswordCompilerApp/{ym}/{ds}.js"),
        url_for("static", filename=f"Krizanke/CrosswordCompilerApp/{ym}/{ds}.xml"),
    )


from datetime import date, datetime, timedelta

@app.get("/krizanka")
def krizanka():
    d_str = request.args.get("d")
    if d_str:
        try:
            d = datetime.strptime(d_str, "%Y-%m-%d").date()
        except ValueError:
            abort(400, "Neveljaven datum")
    else:
        d = date.today()

    js_path, xml_path = _cc_paths(d)
    if not js_path.exists() or not xml_path.exists():
        abort(404, f"Za {d:%Y-%m-%d} ni .js/.xml v static\\Krizanke\\CrosswordCompilerApp.")

    js_url, xml_url = _cc_urls(d)

    cc = None
    try:
        cc = pridobi_podatke_iz_xml(xml_path)
    except Exception as e:
        print("[KRIZANKA] napaka pri branju XML:", e)
    print("[KRIZANKA CC]", type(cc), cc)
    # --- BULLETPROOF SLIKE: backend vrne točen URL ---
    # potrebuješ funkcijo image_url_for_clue(opis, dodatno) (kot sem ti jo poslal)
    if isinstance(cc, dict):
        lst = cc.get("gesla_opisi") or cc.get("geslaOpisi") or []

        def pick_str(d: dict, *keys: str) -> str:
            for k in keys:
                v = d.get(k)
                if v is not None:
                    s = str(v).strip()
                    if s:
                        return s
            return ""

        def getattr_str(obj, *attrs: str) -> str:
            for a in attrs:
                v = getattr(obj, a, None)
                if v is not None:
                    s = str(v).strip()
                    if s:
                        return s
            return ""

        for g in lst:
            # 1) dict varianta
            if isinstance(g, dict):
                opis = pick_str(g, "opis", "clue", "definition", "definicija", "text")
                dodatno = pick_str(g, "geslo", "resitev", "solution", "answer")

                # če je slika že podana, jo pusti
                cur = pick_str(g, "slika", "slika_url", "image")
                if not cur:
                    g["slika"] = image_url_for_clue(opis, dodatno)

            # 2) objekt varianta
            else:
                opis = getattr_str(g, "opis", "clue", "definition", "definicija", "text")
                dodatno = getattr_str(g, "geslo", "resitev", "solution", "answer")

                cur = getattr_str(g, "slika", "slika_url", "image")
                if not cur:
                    setattr(g, "slika", image_url_for_clue(opis, dodatno))

    # --- konec BULLETPROOF ---

    # prejšnja / naslednja
    prev_url = url_for("krizanka", d=(d - timedelta(days=1)).strftime("%Y-%m-%d"))
    back_url = url_for("krizanka", d=d.strftime("%Y-%m-%d"))

    session["krizanka_d"] = d.strftime("%Y-%m-%d")

    return render_template(
        "krizanka.html",
        datum=d,
        js_url=js_url,
        xml_url=xml_url,
        cc=cc,
        prev_url=prev_url,
        back_url=back_url,
    )

@app.get("/krizanka/<datum>")
def krizanka_alias(datum):
    # pričakujemo datum v obliki YYYY-MM-DD
    return redirect(url_for("krizanka", d=datum))

    root = Path(app.static_folder) / "Krizanke" / "CrosswordCompilerApp"

    datumi = []
    if root.exists():
        # rglob => pobere tudi iz podmap (2025-11/2025-11-25.js)
        for p in root.rglob("*.js"):
            stem = p.stem  # pričakujemo YYYY-MM-DD
            try:
                dt = datetime.strptime(stem, "%Y-%m-%d").date()
                datumi.append(dt)
            except ValueError:
                continue

    months_sorted, meseci = razbij_po_mesecih(datumi)

    return render_template(
        "arhiv.html",
        tip="krizanke",
        tezavnost=None,
        months_sorted=months_sorted,
        meseci=meseci,
    )


@app.get("/prikazi-krizanko", endpoint="prikazi_krizanko")
def prikazi_krizanko_route():
    # ponovno uporabi obstoječo logiko v krizanka()
    return krizanka()

def razbij_po_mesecih(datumi):
    """
    datumi: seznam datetime.date
    vrne (months_sorted, meseci),
    kjer je months_sorted npr. ["2025-11", "2025-10", ...],
    meseci pa dict: {"2025-11": ["2025-11-25", "2025-11-24", ...], ...}
    """
    meseci = {}
    for d in datumi:
        ym = d.strftime("%Y-%m")
        meseci.setdefault(ym, []).append(d.strftime("%Y-%m-%d"))

    # znotraj meseca novejši najprej
    for ym, lst in meseci.items():
        lst.sort(reverse=True)

    months_sorted = sorted(meseci.keys(), reverse=True)
    return months_sorted, meseci



@app.route("/images/<path:filename>")
def images_static(filename):
    """Servira slike za kartice z namigi iz static/Images/."""
    base = os.path.join(app.static_folder, "Images")
    return send_from_directory(base, filename)

from flask import render_template

@app.get("/preveri_sliko")
def preveri_sliko_page():
    # preusmeri star URL na novega
    return redirect(url_for("preveri_slika"))


# --- Sudoku: arhiv + prikaz --------------------------------------------------

from pathlib import Path
from datetime import datetime, date
from flask import abort, render_template, url_for, redirect

# ------------------ ARHIV ------------------

@app.get("/arhiv-sudoku/<tezavnost>", endpoint="arhiv_sudoku_pregled")
def arhiv_sudoku_pregled(tezavnost):
    """
    Arhiv sudoku po težavnosti.
    Pričakovana struktura:
      static/Sudoku_medium/2026-01/2026-01-03.js
    (tj. JS je poimenovan kot datum)
    """
    folder_map = {
        "very_easy": "Sudoku_very_easy",
        "easy": "Sudoku_easy",
        "medium": "Sudoku_medium",
        "hard": "Sudoku_hard",
    }

    tez = (tezavnost or "").strip().lower()
    sub = folder_map.get(tez)
    if not sub:
        abort(404, "Neznana težavnost sudokuja")

    root = Path(app.static_folder) / sub

    datumi = []
    if root.exists():
        for p in root.rglob("*.js"):
            stem = p.stem  # pričakujemo YYYY-MM-DD
            try:
                dt = datetime.strptime(stem, "%Y-%m-%d").date()

                # prikaži samo današnje ali starejše križanke
                if dt <= date.today():
                    datumi.append(dt)

            except ValueError:
                continue

    today = date.today()
    datumi = [d for d in datumi if d <= today]

    months_sorted, meseci = razbij_po_mesecih(datumi)

    return render_template(
        "arhiv.html",
        tip="sudoku",
        tezavnost=tez,
        months_sorted=months_sorted,
        meseci=meseci,
    )


# ------------------ PRIKAZ SUDOKUJA ------------------

@app.get("/sudoku/<tezavnost>/<datum>", endpoint="prikazi_sudoku")
def sudoku_page(tezavnost, datum):
    print("DEBUG TEZAVNOST:", tezavnost)
    print("=== SUDOKU_PAGE: STABLE VERSION LOADED ===")

    tez = (tezavnost or "").strip().lower()

    folder_map = {
        # EN
        "very_easy": "Sudoku_very_easy",
        "easy": "Sudoku_easy",
        "medium": "Sudoku_medium",
        "hard": "Sudoku_hard",

        # SI aliasi (če UI kdaj pošlje slovensko)
        "zelo-lahka": "Sudoku_very_easy",
        "zelo_lahka": "Sudoku_very_easy",
        "zelolahka": "Sudoku_very_easy",
        "lahka": "Sudoku_easy",
        "srednja": "Sudoku_medium",
        "tezka": "Sudoku_hard",
        "težka": "Sudoku_hard",
    }

    sub = folder_map.get(tez)
    if not sub:
        abort(404, f"Neznana težavnost sudokuja: {tezavnost}")

    # Validacija datuma (da ne sestavljaš čudnih poti)
    try:
        dt = datetime.strptime(datum, "%Y-%m-%d").date()
    except ValueError:
        abort(404, f"Neveljaven datum: {datum}")

    month = dt.strftime("%Y-%m")
    root = Path(app.static_folder) / sub / month

    # Tvoj standard: datum.html
    target_html = root / f"{datum}.html"
    if not target_html.exists():
        abort(404, f"Za {datum} ni sudokuja ({tez}).")

    sudoku_rel = target_html.relative_to(Path(app.static_folder)).as_posix()
    sudoku_url = url_for("static", filename=sudoku_rel)

    print("DEBUG sudoku_url:", sudoku_url)

    return render_template(
        "sudoku_igra.html",
        tezavnost=tez,
        datum=datum,
        sudoku_url=sudoku_url,
    )


# ------------------ LEGACY ------------------

@app.get("/sudoku-danes/<tezavnost>", endpoint="osnovni_sudoku")
def sudoku_danes(tezavnost):
    folder_map = {"very_easy", "easy", "medium", "hard"}
    tez = (tezavnost or "").strip().lower()
    if tez not in folder_map:
        abort(404, "Neznana težavnost sudokuja")

    today = date.today().strftime("%Y-%m-%d")
    return redirect(url_for("prikazi_sudoku", tezavnost=tez, datum=today))


@app.get("/sudoku-danes", endpoint="osnovni_sudoku_default")
def sudoku_danes_default():
    return redirect(url_for("osnovni_sudoku", tezavnost="easy"))


# TOLE ti je prej rušilo arhiv, ker ni podalo tezavnost parametra:
@app.get("/arhiv-sudoku-legacy", endpoint="arhiv_sudoku")
def arhiv_sudoku_legacy():
    return redirect(url_for("arhiv_sudoku_pregled", tezavnost="easy"))



# ===== API: PREVERI-SLIKO ====================================================
IMAGE_DIR = Path("static") / "Krizanke" / "Slike"
IMAGE_DIR.mkdir(parents=True, exist_ok=True)

ALLOWED_FORMATS = {"JPEG", "PNG", "WEBP"}
MAX_SIZE_BYTES = 1_500_000                  # ~1.5 MB
MIN_W, MIN_H = 200, 200
MAX_W, MAX_H = 3000, 3000

def _open_image_bytes(raw: bytes):
    """Odpri sliko iz bajtov in preveri integriteto."""
    if not raw:
        return None, "Prazna datoteka."
    try:
        bio = io.BytesIO(raw)
        im = Image.open(bio)
        im.verify()          # hitro preverjanje korupcije
        bio.seek(0)
        im = Image.open(bio) # ponovno odpri za branje meta
        im.load()
        return im, None
    except Exception as e:
        return None, f"Slike ne morem prebrati: {e}"

def _check_constraints(im: Image.Image, size_bytes: int):
    w, h = im.size
    fmt = (im.format or "").upper()
    reasons = []
    ok = True

    if fmt not in ALLOWED_FORMATS:
        ok = False; reasons.append(f"Nedovoljen format: {fmt or 'neznan'} (dovoljeno: JPEG, PNG, WEBP).")
    if size_bytes > MAX_SIZE_BYTES:
        ok = False; reasons.append(f"Datoteka je prevelika: {size_bytes//1024} kB (max {MAX_SIZE_BYTES//1024} kB).")
    if w < MIN_W or h < MIN_H:
        ok = False; reasons.append(f"Slika je premajhna: {w}×{h}px (min {MIN_W}×{MIN_H}).")
    if w > MAX_W or h > MAX_H:
        reasons.append(f"Slika je zelo velika: {w}×{h}px (priporočilo max {MAX_W}×{MAX_H}).")

    return ok, reasons, fmt, w, h

def preveri_sliko(raw: bytes):
    """Glavna preverba – vrne (ok, reasons, meta)."""
    im, err = _open_image_bytes(raw)
    if err:
        return False, [err], {"format": None, "width": 0, "height": 0, "size_kb": len(raw)//1024}
    ok, reasons, fmt, w, h = _check_constraints(im, len(raw))
    meta = {"format": fmt, "width": w, "height": h, "size_kb": len(raw)//1024}
    return ok, reasons, meta

def _save_as_webp(im: Image.Image, basename: str) -> tuple[Path, str]:
    """Shrani WEBP (quality 85) v static/Krizanke/Slike/ in vrne (pot, static_url)."""
    basename = secure_filename(basename or "slika")
    out_path = IMAGE_DIR / f"{basename}.webp"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    im.save(out_path, format="WEBP", quality=85, method=6)
    static_rel = out_path.relative_to(Path("static")).as_posix()
    return out_path, url_for("static", filename=static_rel)


import unicodedata
import re
from werkzeug.utils import secure_filename

import unicodedata
import re
from werkzeug.utils import secure_filename

def make_image_basename_from_opis(opis: str, dodatno: str = "") -> str:
    """
    Generira osnovo imena slike na enak način kot JS v križanki:
    - opis (+ dodatno besedilo) -> tekst
    - vzamemo max 30 "besed"
    - odstranimo šumnike/naglas
    - vse v lower()
    - VSE, kar ni [a-z0-9], zamenjamo z '_'
    - stisnemo več '_' v enega, odrežemo z začetka/konca
    """

    import unicodedata
    import re

    # spojimo opis + dodatno (če je)
    text = " ".join(part for part in [(opis or "").strip(), (dodatno or "").strip()] if part).strip()
    if not text:
        return "slika"

    # max 30 "besed"
    words = text.split()
    words = words[:30]
    s = " ".join(words)

    # odstrani šumnike/naglas
    s = unicodedata.normalize("NFD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))

    # lower
    s = s.lower()

    # VSE, kar ni črka ali cifra -> '_'
    s = re.sub(r"[^a-z0-9]+", "_", s)

    # stisni več '_' v enega in odreži robove
    s = re.sub(r"_+", "_", s).strip("_")

    if not s:
        s = "slika"

    return s

from pathlib import Path



# VUS - potrjene povezave slik za krizanke
def _normaliziraj_kljuc_slike(vrednost):
    import re
    import unicodedata
    besedilo = " ".join(str(vrednost or "").split())
    besedilo = unicodedata.normalize("NFD", besedilo)
    besedilo = "".join(
        znak for znak in besedilo
        if not unicodedata.combining(znak)
    )
    return re.sub(r"[^a-z0-9]+", "_", besedilo.lower()).strip("_")


def _kljuc_slike_za_namig(geslo, opis):
    geslo_kljuc = _normaliziraj_kljuc_slike(geslo).replace("_", "")
    return f"{geslo_kljuc}|{_normaliziraj_kljuc_slike(opis)}"


def _nalozi_mapo_slik_za_namige():
    import json
    pot = Path(__file__).resolve().parent / "data" / "clue_image_map.json"
    try:
        with pot.open("r", encoding="utf-8") as datoteka:
            podatki = json.load(datoteka)
        return podatki if isinstance(podatki, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}

def image_url_for_clue(opis: str, dodatno: str = "", prefer_ext: str = ".jpg") -> str:
    """
    Iskanje slike:
    1. najprej po točnem opisu;
    2. nato po geslu in starih opisih istega gesla;
    3. če ima geslo več pomenov, zahteva dovolj močno ujemanje opisa.
    """
    import json
    import re
    import sqlite3
    import unicodedata

    images_dir = Path(app.static_folder) / "Images"
    if not images_dir.exists():
        return ""

    opis = (opis or "").strip()
    dodatno = (dodatno or "").strip()
    # Najprej uporabi potrjeno povezavo med geslom, opisom in sliko.
    if opis and dodatno:
        mapa_slik = _nalozi_mapo_slik_za_namige()
        kljuc = _kljuc_slike_za_namig(dodatno, opis)
        ime_slike = mapa_slik.get(kljuc)

        if isinstance(ime_slike, str) and ime_slike:
            if Path(ime_slike).name == ime_slike:
                if (images_dir / ime_slike).is_file():
                    return f"/static/Images/{ime_slike}"
    def legacy_slug(text: str) -> str:
        text = " ".join((text or "").split()[:15])
        text = unicodedata.normalize("NFD", text)
        text = "".join(ch for ch in text if not unicodedata.combining(ch))
        text = text.lower()
        text = re.sub(r"[^a-z0-9]+", "_", text)
        return re.sub(r"_+", "_", text).strip("_")

    def slugs_for(description: str, answer: str = "") -> list[str]:
        result = []

        for candidate in (
            make_image_filename_from_opis(description, answer),
            make_image_filename_from_opis(description, ""),
            legacy_slug(f"{description} {answer}"),
            legacy_slug(description),
        ):
            if candidate and candidate not in result:
                result.append(candidate)

        return result

    exts = []
    for ext in (prefer_ext, ".jpg", ".jpeg", ".png", ".webp"):
        ext = (ext or "").lower().strip()
        if not ext.startswith("."):
            ext = "." + ext
        if ext not in exts:
            exts.append(ext)

    def find_file(slugs: list[str]) -> str:
        duplicate_suffixes = [""] + [f" ({i})" for i in range(1, 6)]

        for slug in slugs:
            for ext in exts:
                for suffix in duplicate_suffixes:
                    filename = f"{slug}{suffix}{ext}"
                    if (images_dir / filename).is_file():
                        return filename

        # Podpora za daljša imena, ki jih je ustvaril prenesi_krizanko.py.
        for slug in slugs:
            for ext in exts:
                matches = sorted(images_dir.glob(f"{slug}_*{ext}"))
                if matches:
                    return matches[0].name

        return ""

    def meaningful_words(text: str) -> set[str]:
        text = unicodedata.normalize("NFD", text or "")
        text = "".join(ch for ch in text if not unicodedata.combining(ch))
        words = re.findall(r"[a-z0-9]+", text.lower())

        common = {
            "slovenski", "slovenska", "slovensko", "oseba", "ki", "se",
            "je", "in", "za", "na", "v", "z", "ter", "ali", "med",
            "tudi", "kot", "pri", "nekdaj", "ok", "leta",
        }
        return {w for w in words if len(w) >= 4 and w not in common}

    # 1. Točno ujemanje trenutnega opisa ima vedno prednost.
    filename = find_file(slugs_for(opis, dodatno))
    if filename:
        return f"/static/Images/{filename}"

    # 2. Iz baze preberi vse stare in nove opise istega gesla.
    descriptions = []
    if dodatno:
        try:
            conn = sqlite3.connect(str(DB_PATH))
            rows = conn.execute(
                """
                SELECT DISTINCT opis
                FROM slovar
                WHERE UPPER(TRIM(geslo)) = UPPER(TRIM(?))
                """,
                (dodatno,),
            ).fetchall()
            conn.close()

            descriptions = [
                str(row[0]).strip()
                for row in rows
                if row and row[0] and str(row[0]).strip()
            ]
        except Exception:
            descriptions = []

    # 3. Pri geslu z enim pomenom je dovolj že najdena slika po starem opisu.
    if len(descriptions) == 1:
        filename = find_file(slugs_for(descriptions[0], dodatno))
        if filename:
            return f"/static/Images/{filename}"

    # 4. Pri več pomenih (ČOTAR ipd.) uporabi opis kot filter.
    #    Ne pokaže napačne slike, če ujemanje ni dovolj jasno.
    if len(descriptions) > 1:
        clue_words = meaningful_words(opis)
        matches = []

        for old_description in descriptions:
            filename = find_file(slugs_for(old_description, dodatno))
            if not filename:
                continue

            score = len(clue_words & meaningful_words(old_description))
            if score >= 2:
                matches.append((score, filename))

        if matches:
            highest_score = max(score for score, _ in matches)
            best = sorted({filename for score, filename in matches if score == highest_score})

            if len(best) == 1:
                return f"/static/Images/{best[0]}"

    # 5. Stara ročna povezava ostane samo za enopomenska gesla.
    if dodatno and len(descriptions) <= 1:
        try:
            map_path = Path(app.root_path) / "data" / "image_map.json"
            if map_path.exists():
                with map_path.open("r", encoding="utf-8") as f:
                    image_map = json.load(f)

                mapped = image_map.get(dodatno.upper())
                if mapped and (images_dir / mapped).is_file():
                    return f"/static/Images/{mapped}"
        except (OSError, ValueError, TypeError):
            pass

    return ""



@app.post("/api/brisi_geslo")
@login_required
def api_brisi_geslo():
    """
    Briše geslo iz tabele 'slovar' po ID-ju.
    Pričakuje JSON ali form-data:
      - id  (ali pk, ali geslo_id)
    """
    data = request.get_json(silent=True) or request.form

    raw_id = data.get("id") or data.get("pk") or data.get("geslo_id")
    if not raw_id:
        return jsonify(ok=False, msg="Manjka 'id'."), 400

    try:
        geslo_id = int(raw_id)
    except ValueError:
        return jsonify(ok=False, msg="Neveljaven 'id' (ni številka)."), 400

    try:
        con = get_conn(readonly=False)
        cur = con.cursor()
        cur.execute("DELETE FROM slovar WHERE id = ?;", (geslo_id,))
        n = cur.rowcount
        con.commit()
        con.close()

        if n == 0:
            return jsonify(ok=False, msg=f"Geslo z id={geslo_id} ne obstaja."), 404
        return jsonify(ok=True, msg=f"Geslo z id={geslo_id} izbrisano.")
    except Exception as e:
        return jsonify(ok=False, msg=str(e)), 500



@app.post("/api/uredi_geslo")
@login_required
def api_uredi_geslo():
    """
    Uredi geslo v tabeli 'slovar' po ID-ju.

    Pričakuje JSON ali form-data:
      - id
      - geslo      (novo geslo)
      - razlaga    (opis/razlaga; ime stolpca v bazi autodetekcija)
    """
    data = request.get_json(silent=True) or request.form

    raw_id = data.get("id") or data.get("pk") or data.get("geslo_id")
    novo_geslo = (data.get("geslo") or "").strip()
    nova_razlaga = (data.get("razlaga") or data.get("opis") or "").strip()

    if not raw_id:
        return jsonify(ok=False, msg="Manjka 'id'."), 400
    if not novo_geslo:
        return jsonify(ok=False, msg="Manjka novo geslo."), 400

    try:
        geslo_id = int(raw_id)
    except ValueError:
        return jsonify(ok=False, msg="Neveljaven id (ni številka)."), 400

    try:
        con = get_conn(readonly=False)
        cur = con.cursor()

        # preberi dejanske stolpce v tabeli slovar
        cols_raw = list(cur.execute("PRAGMA table_info(slovar);"))
        # npr. [(0, 'id', ...), (1, 'GESLO', ...), (2, 'OPIS', ...)]
        name_map = { (row[1] or "").lower(): row[1] for row in cols_raw }

        # poskusi najti stolpec za opis/razlago (case-insensitive)
        desc_col = None
        for cand in ("opis", "razlaga", "opis_gesla", "clue"):
            if cand in name_map:
                desc_col = name_map[cand]
                break

        if desc_col:
            # imamo stolpec za opis → posodobimo oba
            cur.execute(
                f"UPDATE slovar SET geslo = ?, {desc_col} = ? WHERE id = ?;",
                (novo_geslo, nova_razlaga, geslo_id),
            )
        else:
            # nimamo stolpca za opis → posodobimo samo geslo
            cur.execute(
                "UPDATE slovar SET geslo = ? WHERE id = ?;",
                (novo_geslo, geslo_id),
            )

        n = cur.rowcount
        con.commit()
        con.close()

        if n == 0:
            return jsonify(ok=False, msg=f"Geslo z id={geslo_id} ne obstaja."), 404

        return jsonify(
            ok=True,
            msg="Geslo posodobljeno.",
            geslo=novo_geslo,
            razlaga=nova_razlaga,
        )
    except Exception as e:
        return jsonify(ok=False, msg=str(e)), 500

@app.post("/api/dodaj_geslo")
@login_required
def api_dodaj_geslo():
    data = request.get_json(silent=True) or request.form

    geslo = (data.get("geslo") or "").strip()
    if not geslo:
        return jsonify(ok=False, msg="Manjka 'geslo'."), 400

    opis  = (data.get("opis") or data.get("razlaga") or "").strip()
    vrsta = (data.get("vrsta") or "").strip()
    izvor = (data.get("izvor") or "").strip()
    tags  = (data.get("tags")  or "").strip()

    try:
        con = get_conn(readonly=False)
        cur = con.cursor()

        cols_raw = list(cur.execute("PRAGMA table_info(slovar);"))
        colnames = [row[1] for row in cols_raw]

        insert_cols = ["geslo"]
        params = [geslo]

        if "opis" in colnames:
            insert_cols.append("opis")
            params.append(opis)
        elif "razlaga" in colnames:
            insert_cols.append("razlaga")
            params.append(opis)

        if "vrsta" in colnames:
            insert_cols.append("vrsta")
            params.append(vrsta)

        if "izvor" in colnames:
            insert_cols.append("izvor")
            params.append(izvor)

        if "tags" in colnames:
            insert_cols.append("tags")
            params.append(tags)

        placeholders = ", ".join("?" for _ in insert_cols)
        sql = f"INSERT INTO slovar ({', '.join(insert_cols)}) VALUES ({placeholders});"
        cur.execute(sql, params)
        new_id = cur.lastrowid
        con.commit()
        con.close()

        return jsonify(ok=True, id=new_id, msg=f"Geslo '{geslo}' dodano.")
    except sqlite3.IntegrityError as e:
        return jsonify(ok=False, msg=f"Napaka (UNIQUE?): {e}"), 409
    except Exception as e:
        return jsonify(ok=False, msg=str(e)), 500

@app.route("/prispevaj", methods=["GET", "POST"], endpoint="prispevaj_geslo")
def prispevaj_geslo():
    if request.method == "POST":
        uporabnik = (request.form.get("uporabnik") or "").strip()
        geslo = (request.form.get("geslo") or "").strip()
        opis = (request.form.get("opis") or "").strip()

        if not geslo or not opis:
            return render_template(
                "prispevaj.html",
                sporocilo="Vnesi geslo in opis."
            )

        # za zdaj predlog samo shranimo v tekstovno datoteko
        with _prispevki_pot().open("a", encoding="utf-8") as f:
            f.write(f"{datetime.now().isoformat()} | {uporabnik} | {geslo} | {opis}\n")

        return render_template(
            "prispevaj.html",
            sporocilo="Hvala! Tvoj predlog je bil uspešno oddan."
        )

    return render_template("prispevaj.html")

# STARI STATIČNI SITEMAP - NE UPORABLJAMO VEČ
# @app.route("/sitemap.xml")
# def sitemap():
#     return send_from_directory("static", "sitemap.xml")

@app.get("/preveri_slika")
def preveri_slika():
    return render_template("preveri_sliko.html")

def _image_directories():
    """Vsi uporabljeni imeniki slik: novi, starejši v istem projektu in stari VUS."""
    current = Path(app.static_folder) / "Images"
    legacy_current = Path(app.static_folder) / "Krizanke" / "Slike"
    old = _old_images_directory()
    directories = [("novi VUS", current, "/static/Images/")]
    if legacy_current.exists() and legacy_current != current:
        directories.append(("novi VUS – stari imenik", legacy_current, "/static/Krizanke/Slike/"))
    if old.exists() and old != current:
        directories.append(("stari VUS", old, "/images-old/"))
    return directories


def _old_images_directory():
    """Lokalni arhiv slik iz starega VUS-a (nastavljiv z VUS_OLD_IMAGES_DIR)."""
    old_default = r"C:\\Users\\bormi\\Documents\\vus-flask2\\static\\Images"
    return Path((os.getenv("VUS_OLD_IMAGES_DIR") or old_default).strip())


def _find_image_for_clue(opis, geslo=""):
    """Poišče sliko v novem in starem VUS-u po vseh dosedanjih pravilih poimenovanja."""
    # Slike so bile v VUS-u skozi čas shranjene na tri načine:
    # po opisu, samo po geslu ali po opisu + geslu. Pri iskanju po geslu
    # moramo zato preveriti vse tri, sicer npr. obstoječi INFARKT ostane skrit.
    description_base = os.path.splitext(make_image_filename_from_opis(opis, ""))[0]
    bases = [description_base]
    if geslo:
        # Najprej točno novejše ime (opis + geslo). Kratko ime po geslu
        # pride šele na koncu, ker lahko pri starih slikah zadene drugo sliko.
        bases = [
            os.path.splitext(make_image_filename_from_opis(opis, geslo))[0],
            description_base,
            os.path.splitext(make_image_filename_from_opis(geslo, ""))[0],
        ]
    # Najprej preveri isto, najbolj natančno ime v vseh imenikih. Tako
    # kratka stara imena (npr. ac_dc) ne prehitijo prave slike po opisu.
    for base in dict.fromkeys(bases):
        for source, directory, prefix in _image_directories():
            if not directory.exists():
                continue
            for extension in (".jpg", ".jpeg", ".png", ".webp"):
                for suffix in [""] + [f" ({number})" for number in range(1, 21)]:
                    name = f"{base}{suffix}{extension}"
                    if (directory / name).is_file():
                        return {"exists": True, "filename": name,
                                "preview_url": prefix + name, "source": source}
    return {"exists": False, "filename": None, "preview_url": None, "source": None}


@app.get("/images-old/<path:filename>")
def images_old(filename):
    directory = _old_images_directory()
    if not directory.is_dir():
        abort(404)
    return send_from_directory(directory, filename)


@app.post("/api/kopiraj_staro_sliko")
def api_kopiraj_staro_sliko():
    """Prekopira eno že najdeno sliko iz starega lokalnega VUS-a v Clean."""
    data = request.get_json(silent=True) or {}
    filename = (data.get("filename") or "").strip()

    # Dovolimo izključno golo ime datoteke: brez map in brez prepisovanja.
    if not filename or Path(filename).name != filename:
        return jsonify(ok=False, error="Neveljavno ime slike."), 400
    if Path(filename).suffix.lower() not in {".jpg", ".jpeg", ".png", ".webp"}:
        return jsonify(ok=False, error="Datoteka ni podprta slika."), 400

    source = _old_images_directory() / filename
    if not source.is_file():
        return jsonify(ok=False, error="Slike v starem VUS-u ne najdem."), 404

    destination_dir = Path(app.static_folder) / "Images"
    destination_dir.mkdir(parents=True, exist_ok=True)
    destination = destination_dir / filename
    if destination.exists():
        return jsonify(ok=True, status="already_exists", filename=filename)

    shutil.copy2(source, destination)
    print("PREKOPIRANA SLIKA V CLEAN:", destination)
    return jsonify(ok=True, status="copied", filename=filename)


@app.post("/api/preveri_sliko")
def api_preveri_sliko():
    data = request.get_json(silent=True) or {}
    geslo = (data.get("geslo") or data.get("dodatno") or "").strip()
    opis_filter = (data.get("opis") or "").strip()
    matches = []

    if geslo:
        with get_conn(readonly=True) as con:
            sql = "SELECT geslo, opis FROM slovar WHERE geslo = ? COLLATE NOCASE"
            params = [geslo]
            if opis_filter:
                sql += " AND opis LIKE ? COLLATE NOCASE"
                params.append(f"%{opis_filter}%")
            sql += " ORDER BY opis COLLATE NOCASE LIMIT 100"
            rows = con.execute(sql, params).fetchall()
        for row in rows:
            row_geslo, row_opis = row[0], row[1]
            found = _find_image_for_clue(row_opis, row_geslo)
            matches.append({"geslo": row_geslo, "opis": row_opis,
                            "suggested_filename": make_image_filename_from_opis(row_opis, row_geslo),
                            **found})
    elif opis_filter:
        found = _find_image_for_clue(opis_filter)
        matches.append({"geslo": "", "opis": opis_filter,
                        "suggested_filename": make_image_filename_from_opis(opis_filter), **found})
    else:
        return jsonify(ok=False, error="Vnesi geslo ali opis."), 400

    direct_name = make_image_filename_from_opis(opis_filter, geslo) if opis_filter else ""
    return jsonify(ok=True, exists=any(item["exists"] for item in matches),
                   matches=matches, suggested_filename=direct_name,
                   filename=direct_name, preview_url=(matches[0]["preview_url"] if matches else None))

@app.post("/api/upload_sliko")
@login_required
def api_upload_sliko():
    import os
    import shutil
    from pathlib import Path
    from flask import request, jsonify

    file = request.files.get("file")
    filename = (request.form.get("filename") or "").strip()

    if not file:
        return jsonify({"ok": False, "error": "Ni datoteke."})

    if not filename:
        return jsonify({"ok": False, "error": "Manjka ime datoteke."})

    if "." not in filename:
        ext = os.path.splitext(file.filename)[1].lower()
        if ext:
            filename = filename + ext

    save_dir = os.path.join(app.static_folder, "Images")
    os.makedirs(save_dir, exist_ok=True)

    save_path = os.path.join(save_dir, filename)

    if os.path.exists(save_path):
        backup_path = save_path + ".bak"
        shutil.copy2(save_path, backup_path)

    file.save(save_path)

    # Trajni lokalni arhiv v vus-flask2
    if os.name == "nt":
        archive_dir = Path(
            r"C:\Users\bormi\Documents\vus-flask2\static\Images"
        )

        if archive_dir.exists():
            archive_path = archive_dir / filename
            shutil.copy2(save_path, archive_path)
            print("ARHIVSKA KOPIJA:", archive_path)

    preview_url = f"/static/Images/{filename}"

    return jsonify({
        "ok": True,
        "filename": filename,
        "url": preview_url
    })



# ===== Run ====================================================================
import os
from flask import request, jsonify, abort, render_template_string
from pathlib import Path

from flask import render_template_string

@app.get("/admin/upload-cc")
@login_required
def admin_upload_cc_form():
    return redirect(url_for("admin"))



import os
from pathlib import Path
from flask import request, jsonify, abort

@app.post("/admin/upload-cc")
@login_required
def admin_upload_cc():
    f = request.files.get("file")
    if not f or not f.filename:
        flash("Izberi CC CSV datoteko.", "warning")
        return redirect(url_for("admin"))

    if not f.filename.lower().endswith(".csv"):
        flash("Izbrana datoteka ni CSV.", "danger")
        return redirect(url_for("admin"))

    out_path = Path(CC_CSV_PATH)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = out_path.with_suffix(".uploading")

    try:
        f.save(str(temp_path))
        if temp_path.stat().st_size == 0:
            raise ValueError("Datoteka je prazna.")
        temp_path.replace(out_path)
    except Exception as e:
        temp_path.unlink(missing_ok=True)
        flash(f"Nalaganje CC CSV ni uspelo: {e}", "danger")
        return redirect(url_for("admin"))

    flash("CC CSV je naložen. Zdaj klikni »UVOZI GESLA IZ CC«.", "success")
    return redirect(url_for("admin"))


@app.get("/api/stevec-debug")
@login_required
def api_stevec_debug():
    import os
    from pathlib import Path

    p = (os.getenv("CC_CLUES_PATH") or "").strip()
    exists = os.path.exists(p) if p else False

    files = []
    try:
        files = sorted([x.name for x in Path("/var/data").glob("*")])
    except Exception as e:
        files = [f"ERR: {e}"]

    return jsonify(ok=True, cc_clues_path=p, exists=exists, var_data=files)

@app.get("/debug_count")
def debug_count():
    return {
        "count_file": str(COUNT_FILE),
        "exists": COUNT_FILE.exists(),
        "value": read_passwords_count(),
    }


if __name__ == "__main__":
    # Na Windows/PyCharm včasih pomaga izklop reloaderja
    os.environ.pop("WERKZEUG_SERVER_FD", None)
    os.environ.pop("WERKZEUG_RUN_MAIN", None)
    app.run(host="127.0.0.1", port=5000, debug=False, use_reloader=False)
