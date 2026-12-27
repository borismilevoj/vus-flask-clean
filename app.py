from __future__ import annotations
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
from flask import Flask, request, render_template, redirect, url_for, flash, jsonify, send_from_directory, abort, session, current_app
from werkzeug.utils import secure_filename
from PIL import Image
print('APP FILE:', __file__)
from krizanka import pridobi_podatke_iz_xml
from uvoz_cc_csv_vus import run as uvoz_cc_run
try:
    from dotenv import load_dotenv
    load_dotenv(override=False)
except Exception:
    pass
UVOZ_CC_ALL_STATUS = {'running': False, 'last_msg': None, 'last_error': None}
DB_SWAP_LOCK = threading.Lock()

def normaliziraj_geslo(s: str) -> str:
    """
    Odstrani šumnike/naglase in posebne znake, da dobimo "čisto" osnovo
    za ime datoteke (npr. 'Müller čŠž' -> 'Muller cSz').
    """
    if not s:
        return ''
    s_norm = unicodedata.normalize('NFKD', s)
    s_ascii = s_norm.encode('ascii', 'ignore').decode('ascii')
    return s_ascii
VUS_DB_URL = (os.getenv('VUS_DB_URL') or '').strip()
VUS_DB_URL = (os.getenv('VUS_DB_URL') or '').strip()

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
    if VUS_DB_URL.startswith('file:'):
        raw = VUS_DB_URL[5:].split('?', 1)[0]
        p = Path(raw)
        if p.exists():
            return (p, VUS_DB_URL)
        else:
            print(f'[VUS][WARN] Ignoriram VUS_DB_URL (ne obstaja): {p}')
    for k in ('VUS_DB_PATH', 'DB_PATH'):
        v = (os.getenv(k) or '').strip()
        if v:
            p = Path(v)
            if p.exists():
                return (p, None)
            else:
                print(f'[VUS][WARN] Ignoriram {k} (ne obstaja): {p}')
    proj_data_db = proj_dir / 'data' / 'VUS.db'
    if proj_data_db.exists():
        return (proj_data_db, None)
    proj_var_db = proj_dir / 'var' / 'data' / 'VUS.db'
    if proj_var_db.exists():
        return (proj_var_db, None)
    fallback = Path.home() / 'Documents' / 'VUS' / 'VUS.db'
    return (fallback, None)
DB_PATH, DB_URI = _resolve_db()
print(f'[VUS] DB_PATH = {DB_PATH} (exists={DB_PATH.exists()})')
if DB_URI:
    print(f'[VUS] DB_URI   = {DB_URI}')

def get_conn(readonly: bool=False) -> sqlite3.Connection:
    """Enotna SQLite povezava (RO/RW)."""
    if DB_URI:
        s, is_uri = (DB_URI, True)
    elif readonly:
        s, is_uri = (f'file:{DB_PATH.resolve().as_posix()}?mode=ro&cache=shared&immutable=1', True)
    else:
        s, is_uri = (str(DB_PATH), False)
    con = sqlite3.connect(s, uri=is_uri, timeout=10.0, check_same_thread=False, isolation_level=None)
    con.execute('PRAGMA foreign_keys = ON;')
    con.execute('PRAGMA busy_timeout = 5000;')
    return con
app = Flask(__name__, static_folder='static', static_url_path='/static')
app.url_map.strict_slashes = False
import os
app.secret_key = os.environ.get('SECRET_KEY')
if not app.secret_key:
    raise RuntimeError('SECRET_KEY ni nastavljen')
from pathlib import Path
COUNT_FILE = Path(app.root_path) / 'data' / 'count.txt'

def read_passwords_count():
    try:
        con = get_conn(readonly=True)
        try:
            return con.execute('SELECT COUNT(*) FROM slovar').fetchone()[0]
        finally:
            con.close()
    except Exception as e:
        print('Napaka pri branju stevca iz VUS.db:', e)
        return None
ALLOWED_IMAGE_EXTS = {'.jpg', '.jpeg', '.png', '.webp'}
import re
import unicodedata
MAX_IMAGE_WORDS = 30
from pathlib import Path
import unicodedata, re
MAX_IMAGE_WORDS = 30
from pathlib import Path
IMAGE_EXTS = ['.jpg', '.jpeg', '.png', '.webp']
_IMAGE_EXTS_SET = {e.lower() for e in IMAGE_EXTS}

def _strip_known_image_ext(s: str) -> str:
    """
    Če input izgleda kot filename/path z znano slikovno končnico,
    odstrani končnico in mapo (npr. 'static/Images/a.png' -> 'a').
    Drugače vrne original.
    """
    s = (s or '').strip()
    if not s:
        return s
    p = Path(s)
    suffix = (p.suffix or '').lower()
    if suffix in _IMAGE_EXTS_SET:
        return p.stem
    return s

def naredi_slug_iz_opisa(opis: str, dodatno: str='', max_words: int=MAX_IMAGE_WORDS) -> str:
    import unicodedata, re
    opis = _strip_known_image_ext(opis)
    dodatno = _strip_known_image_ext(dodatno)
    text = ' '.join((part for part in [(opis or '').strip(), (dodatno or '').strip()] if part)).strip()
    if not text:
        return 'slika'
    words = text.split()[:max_words]
    s = ' '.join(words)
    s = unicodedata.normalize('NFD', s)
    s = ''.join((ch for ch in s if not unicodedata.combining(ch)))
    s = s.lower()
    s = re.sub('[^a-z0-9]+', '_', s)
    s = re.sub('_+', '_', s).strip('_')
    return s or 'slika'

def make_image_filename_from_opis(opis: str, dodatno: str='', ext: str='.jpg') -> str:
    slug = naredi_slug_iz_opisa(opis, dodatno, max_words=MAX_IMAGE_WORDS)
    ext = (ext or '.jpg').lower()
    if not ext.startswith('.'):
        ext = '.' + ext
    return f'{slug}{ext}'

def _images_dir():
    return Path(app.static_folder) / 'Images'

def find_existing_image_filename(opis: str, dodatno: str='', max_dupes: int=9) -> str | None:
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
    base40 = naredi_slug_iz_opisa(opis, dodatno, max_words=40)
    base40 = naredi_slug_iz_opisa(opis, dodatno, max_words=40)
    base30 = naredi_slug_iz_opisa(opis, dodatno, max_words=MAX_IMAGE_WORDS)

    def base15_local(opis: str, dodatno: str='') -> str:
        import unicodedata, re
        opis = _strip_known_image_ext(opis)
        dodatno = _strip_known_image_ext(dodatno)
        text = ' '.join((part for part in [(opis or '').strip(), (dodatno or '').strip()] if part)).strip()
        if not text:
            return 'slika'
        words = text.split()[:15]
        s = ' '.join(words)
        s = unicodedata.normalize('NFD', s)
        s = ''.join((ch for ch in s if not unicodedata.combining(ch)))
        s = s.lower()
        s = re.sub('[^a-z0-9]+', '_', s)
        s = re.sub('_+', '_', s).strip('_')
        return s or 'slika'
    base15 = base15_local(opis, dodatno)
    bases = []
    for base in (base40, base30, base15):
        if base and base not in bases:
            bases.append(base)
    for base in bases:
        for ext in IMAGE_EXTS:
            p = img_dir / f'{base}{ext}'
            if p.exists():
                return p.name
        for i in range(1, max_dupes + 1):
            for ext in IMAGE_EXTS:
                p = img_dir / f'{base} ({i}){ext}'
                if p.exists():
                    return p.name
    return None

def login_required(f):

    @wraps(f)
    def _wrap(*a, **kw):
        if not session.get('admin_logged_in'):
            return redirect(url_for('admin_login'))
        return f(*a, **kw)
    return _wrap

@app.route('/admin/login', methods=['GET', 'POST'])
def admin_login():
    error = None
    if request.method == 'POST':
        password = (request.form.get('password') or '').strip()
        expected = (os.environ.get('ADMIN_PASSWORD') or '').strip()
        if expected and password == expected:
            session['admin_logged_in'] = True
            return redirect(url_for('admin'))
        error = 'Napačno geslo.'
    return render_template_string('\n        <!doctype html>\n        <html lang="sl">\n        <head>\n            <meta charset="utf-8">\n            <title>VUS Admin prijava</title>\n        </head>\n        <body>\n            <h2>VUS Admin prijava</h2>\n\n            {% if error %}\n                <p style="color:red;">{{ error }}</p>\n            {% endif %}\n\n            <form method="post">\n                <label>Geslo:</label><br>\n                <input type="password" name="password" required autofocus>\n                <br><br>\n                <button type="submit">Prijava</button>\n            </form>\n        </body>\n        </html>\n    ', error=error)

@app.get('/admin/logout')
def admin_logout():
    session.pop('admin_logged_in', None)
    return redirect(url_for('admin_login'))

@app.get('/')
def home():
    passwords_count = read_passwords_count()
    return render_template('home.html', passwords_count=passwords_count)

@app.get('/home')
def home_alias():
    return redirect(url_for('home'))

@app.route('/favicon.ico')
def favicon():
    return ('', 204)
from datetime import date

@app.route('/debug/krizanka')
def debug_krizanka():
    danes = date.today().strftime('%Y-%m-%d')
    base = Path('static/Krizanke/CrosswordCompilerApp')
    mapa = base / danes[:7]
    xml = mapa / f'{danes}.xml'
    js = mapa / f'{danes}.js'
    return jsonify({'datum': danes, 'xml_obstaja': xml.exists(), 'js_obstaja': js.exists(), 'pot_xml': str(xml), 'pot_js': str(js)})
from datetime import date
from pathlib import Path
from calendar import monthrange
from flask import jsonify, request

@app.route('/debug/krizanke')
def debug_krizanke():
    mesec_param = request.args.get('mesec')
    if mesec_param:
        try:
            leto, mesec = map(int, mesec_param.split('-'))
        except ValueError:
            return (jsonify({'napaka': 'Uporabi format meseca YYYY-MM, npr. 2026-05'}), 400)
    else:
        danes = date.today()
        leto = danes.year
        mesec = danes.month
    base = Path('static/Krizanke/CrosswordCompilerApp')
    mapa_meseca = base / f'{leto}-{mesec:02d}'
    st_dni = monthrange(leto, mesec)[1]
    rezultat = []
    for dan in range(1, st_dni + 1):
        datum = f'{leto}-{mesec:02d}-{dan:02d}'
        xml = mapa_meseca / f'{datum}.xml'
        js = mapa_meseca / f'{datum}.js'
        rezultat.append({'datum': datum, 'xml_obstaja': xml.exists(), 'js_obstaja': js.exists(), 'oba_obstajata': xml.exists() and js.exists()})
    return jsonify({'mesec': f'{leto}-{mesec:02d}', 'mapa': str(mapa_meseca), 'krizanke': rezultat})

@app.get('/geslo/<path:geslo>', endpoint='javno_geslo')
def javno_geslo(geslo):
    geslo = (geslo or '').strip()
    if not geslo:
        abort(404)
    con = get_conn(readonly=True)
    try:
        rows = con.execute("\n            SELECT geslo, opis\n            FROM slovar_sortiran\n            WHERE geslo = ? COLLATE NOCASE\n            ORDER BY\n                CASE\n                    WHEN instr(opis, ' - ') > 0\n                    THEN 0\n                    ELSE 1\n                END,\n\n                trim(\n                    CASE\n                        WHEN instr(opis, ' - ') > 0 THEN\n                            CASE\n                                WHEN instr(\n                                    substr(opis, instr(opis, ' - ') + 3),\n                                    '('\n                                ) > 0\n                                THEN substr(\n                                    substr(opis, instr(opis, ' - ') + 3),\n                                    1,\n                                    instr(\n                                        substr(opis, instr(opis, ' - ') + 3),\n                                        '('\n                                    ) - 1\n                                )\n                                ELSE substr(opis, instr(opis, ' - ') + 3)\n                            END\n                        ELSE opis\n                    END\n                ) COLLATE NOCASE,\n\n                opis COLLATE NOCASE\n        ", (geslo,)).fetchall()
    finally:
        con.close()
    if not rows:
        abort(404)
    pravo_geslo = rows[0][0]
    opisi = [r[1].strip() for r in rows if r[1] and r[1].strip()]
    return render_template('geslo.html', geslo=pravo_geslo, opisi=opisi)
from flask import Response
from flask import Response
from xml.sax.saxutils import escape
SITEMAP_CHUNK = 45000

@app.get('/sitemap.xml')
def sitemap_index():
    con = get_conn(readonly=True)
    try:
        count = con.execute("\n            SELECT COUNT(DISTINCT geslo)\n            FROM slovar_sortiran\n            WHERE geslo IS NOT NULL\n              AND trim(geslo) <> ''\n        ").fetchone()[0]
    finally:
        con.close()
    pages = (count + SITEMAP_CHUNK - 1) // SITEMAP_CHUNK
    xml = ['<?xml version="1.0" encoding="UTF-8"?>', '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    for page in range(1, pages + 1):
        url = url_for('sitemap_gesla', page=page, _external=True, _scheme='https')
        xml.append('  <sitemap>')
        xml.append(f'    <loc>{escape(url)}</loc>')
        xml.append('  </sitemap>')
    portal_url = url_for('sitemap_portal', _external=True, _scheme='https')
    xml.append('  <sitemap>')
    xml.append(f'    <loc>{escape(portal_url)}</loc>')
    xml.append('  </sitemap>')
    xml.append('</sitemapindex>')
    return Response('\n'.join(xml), mimetype='application/xml')

@app.get('/sitemap-portal.xml')
def sitemap_portal():
    endpoints = ['home', 'isci_vzorec', 'krizanka']
    xml = ['<?xml version="1.0" encoding="UTF-8"?>', '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    for endpoint in endpoints:
        url = url_for(endpoint, _external=True, _scheme='https')
        xml.append('  <url>')
        xml.append(f'    <loc>{escape(url)}</loc>')
        xml.append('  </url>')
    xml.append('</urlset>')
    return Response('\n'.join(xml), mimetype='application/xml')

@app.get('/robots.txt')
def robots_txt():
    vsebina = 'User-agent: *\nAllow: /\n\nSitemap: https://vus-krizanke.si/sitemap.xml\n'
    return Response(vsebina, mimetype='text/plain')
    return Response('\n'.join(xml), mimetype='application/xml')

@app.get('/sitemap-gesla-<int:page>.xml')
def sitemap_gesla(page):
    if page < 1:
        abort(404)
    offset = (page - 1) * SITEMAP_CHUNK
    con = get_conn(readonly=True)
    try:
        rows = con.execute("\n            SELECT DISTINCT geslo\n            FROM slovar_sortiran\n            WHERE geslo IS NOT NULL\n              AND trim(geslo) <> ''\n            ORDER BY geslo COLLATE NOCASE\n            LIMIT ? OFFSET ?\n        ", (SITEMAP_CHUNK, offset)).fetchall()
    finally:
        con.close()
    if not rows:
        abort(404)
    from xml.sax.saxutils import escape
    xml = ['<?xml version="1.0" encoding="UTF-8"?>', '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    for row in rows:
        geslo = row[0]
        url = url_for('javno_geslo', geslo=geslo, _external=True, _scheme='https')
        xml.append('  <url>')
        xml.append(f'    <loc>{escape(url)}</loc>')
        xml.append('  </url>')
    xml.append('</urlset>')
    return Response('\n'.join(xml), mimetype='application/xml')

@app.get('/isci-vzorec', endpoint='isci_vzorec')
def isci_vzorec_page():
    return render_template('isci_vzorec.html')
STOP_BESEDE = {'in', 'ali', 'je', 'so', 'ki', 'se', 'na', 'v', 'iz', 'za', 'od', 'do', 'pri', 'po', 's', 'z', 'ter'}

def normaliziraj_iskanje(text):
    """Male črke, brez šumnikov in odvečnih ločil."""
    text = (text or '').strip().lower()
    text = unicodedata.normalize('NFD', text)
    text = ''.join((znak for znak in text if not unicodedata.combining(znak)))
    text = re.sub('[^a-z0-9]+', ' ', text)
    return re.sub('\\s+', ' ', text).strip()

def razdeli_iskanje(text):
    """Vrne pomembne besede iz dodatnega iskalnega izraza."""
    norm = normaliziraj_iskanje(text)
    return [beseda for beseda in norm.split() if len(beseda) >= 2 and beseda not in STOP_BESEDE]

@app.post('/isci_vzorec', endpoint='isci_vzorec_api')
def isci_vzorec_api():
    """
    API za iskanje po vzorcu.
    Pričakuje JSON: { vzorec, dolzina, dodatno }
    Vrne seznam: [{ GESLO: ..., OPIS: ... }, ...]
    """
    import sys, traceback, sqlite3
    try:
        data = request.get_json(silent=True) or {}
        vzorec = (data.get('vzorec') or '').strip().upper()
        try:
            dolzina = int(data.get('dolzina') or 0)
        except (TypeError, ValueError):
            dolzina = 0
        dodatno = (data.get('dodatno') or '').strip()
        if not vzorec and (not dodatno):
            return jsonify([])
        like = vzorec
        con = get_conn(readonly=True)
        con.create_function('NORM', 1, normaliziraj_iskanje)
        cur = con.cursor()
        table = 'slovar_sortiran'
        try:
            db_list = cur.execute('PRAGMA database_list;').fetchall()
            print('DB LIST (isci_vzorec):', db_list, file=sys.stderr, flush=True)
        except Exception:
            pass
        cols_raw = list(cur.execute(f'PRAGMA table_info({table});'))
        name_map = {(row[1] or '').lower(): row[1] for row in cols_raw}
        geslo_col = None
        for cand in ('geslo', 'word', 'beseda'):
            if cand in name_map:
                geslo_col = name_map[cand]
                break
        desc_col = None
        for cand in ('opis', 'razlaga', 'opis_gesla', 'clue'):
            if cand in name_map:
                desc_col = name_map[cand]
                break
        if not geslo_col:
            con.close()
            return (jsonify({'ok': False, 'error': f"V tabeli '{table}' ne najdem stolpca za geslo.", 'results': []}), 200)
        if not desc_col:
            desc_col = "''"
        norm_geslo = f"REPLACE(UPPER({geslo_col}), ' ', '')"
        sql = f'\n            SELECT {geslo_col}, {desc_col}\n            FROM {table}\n            WHERE {norm_geslo} LIKE ?\n        '
        params = [like]
        if dolzina > 0:
            sql += f' AND LENGTH({norm_geslo}) = ?'
            params.append(dolzina)
        if dodatno:
            iskane_besede = razdeli_iskanje(dodatno)
            iskani_stolpec = desc_col if desc_col != "''" else geslo_col
            for beseda in iskane_besede:
                sql += f' AND NORM({iskani_stolpec}) LIKE ?'
                params.append(f'%{beseda}%')
        if desc_col != "''":
            has_dash = f"CASE WHEN instr({desc_col}, ' - ') > 0 THEN 0 ELSE 1 END"
            after_dash = f"substr({desc_col}, instr({desc_col}, ' - ') + 3)"
            name_key = f"\n                trim(\n                    CASE\n                        WHEN instr({desc_col}, ' - ') > 0 THEN\n                            CASE\n                                WHEN instr({after_dash}, '(') > 0\n                                THEN substr({after_dash}, 1, instr({after_dash}, '(') - 1)\n                                ELSE {after_dash}\n                            END\n                        ELSE {desc_col}\n                    END\n                )\n            "
            sql += f'\n                ORDER BY\n                    {geslo_col} COLLATE NOCASE,   -- primarno po geslu (da so CAMERON skupaj)\n                    {has_dash},                   -- potem " - " prednost\n                    {name_key} COLLATE NOCASE,    -- potem Allan, Angus, Candace...\n                    {desc_col} COLLATE NOCASE     -- stabilnost\n                LIMIT 500\n            '
        else:
            sql += f' ORDER BY {geslo_col} COLLATE NOCASE LIMIT 500'
        try:
            rows = cur.execute(sql, params).fetchall()
        except sqlite3.OperationalError as e:
            print('isci_vzorec_api SQL ERROR:', e, file=sys.stderr)
            traceback.print_exc()
            con.close()
            return (jsonify({'ok': False, 'error': str(e), 'results': []}), 200)
        con.close()
        results = [{'GESLO': r[0], 'OPIS': r[1] or ''} for r in rows]
        return jsonify(results)
    except Exception as e:
        print('isci_vzorec_api ERROR:', e, file=sys.stderr)
        traceback.print_exc()
        return (jsonify({'ok': False, 'error': str(e), 'results': []}), 200)

@app.get('/arhiv-krizanke', endpoint='arhiv_krizanke_legacy_redirect')
def _arhiv_krizanke_legacy_redirect():
    return redirect(url_for('arhiv_krizank'))

@app.get('/__routes__')
def __routes__():
    rows = []
    for rule in app.url_map.iter_rules():
        methods = ','.join(sorted(rule.methods - {'HEAD', 'OPTIONS'}))
        rows.append(f'{rule.endpoint:35s} {methods:8s} {rule.rule}')
    rows.sort()
    return '<pre>' + '\n'.join(rows) + '</pre>'

@app.get('/debug_slovar')
def debug_slovar():
    """
    Hiter test na Renderju: ali baza in tabela 'slovar' obstajata.
    """
    import sys, traceback, sqlite3
    try:
        con = get_conn(readonly=True)
        cur = con.cursor()
        cols = list(cur.execute('PRAGMA table_info(slovar);'))
        if not cols:
            con.close()
            return (jsonify(ok=False, msg="Tabela 'slovar' ne obstaja ali je prazna PRAGMA."), 200)
        try:
            row = cur.execute('SELECT COUNT(*) FROM slovar;').fetchone()
            n = int(row[0] or 0)
        except sqlite3.OperationalError as e:
            con.close()
            return (jsonify(ok=False, msg=f'Napaka pri SELECT COUNT(*): {e}'), 200)
        con.close()
        return (jsonify(ok=True, count=n, msg="Tabela 'slovar' je dosegljiva."), 200)
    except Exception as e:
        print('debug_slovar ERROR:', e, file=sys.stderr)
        traceback.print_exc()
        return (jsonify(ok=False, msg=str(e)), 200)
from pathlib import Path
import os

def _resolve_cc_clues_file() -> Path:
    envp = (os.getenv('CC_CLUES_PATH') or '').strip()
    if envp:
        return Path(envp)
    return Path(__file__).resolve().parent / 'out' / 'cc_clues_UTF8.csv'

def _count_nonempty_lines(p: Path) -> int:
    n = 0
    with p.open('rb') as f:
        for line in f:
            if line.strip():
                n += 1
    return n

@app.get('/api/stevec', endpoint='api_stevec')
def api_stevec():
    try:
        import os
        cc_path = (os.getenv('CC_CLUES_PATH') or '').strip()
        if not cc_path or not os.path.exists(cc_path):
            return (jsonify(ok=False, msg='CC_CLUES_PATH ne obstaja', count=0), 500)
        with open(cc_path, 'r', encoding='utf-8', errors='ignore') as f:
            n = sum((1 for _ in f)) - 1
        return jsonify(ok=True, count=n)
    except Exception as e:
        return (jsonify(ok=False, msg=str(e), count=0), 500)

@app.route('/preveri_geslo', methods=['GET', 'POST'], endpoint='preveri_geslo')
def preveri_geslo():
    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        sql = ''
        params = []
        q = data.get('geslo') or request.form.get('geslo') or ''
    else:
        q = request.args.get('geslo') or request.args.get('q') or ''
    q = (q or '').strip()
    if not q:
        return (jsonify(ok=False, error="Manjka 'geslo'."), 400)
    q_norm = q.replace('\xa0', ' ')
    q_norm = ' '.join(q_norm.split())
    q_compact = q_norm.replace(' ', '')
    try:
        con = get_conn(readonly=True)
        row = con.execute("SELECT COUNT(*) FROM slovar WHERE replace(geslo, ' ', '') = ?;", (q_compact,)).fetchone()
        count = int(row[0] or 0)
        rows = con.execute("SELECT geslo FROM slovar WHERE replace(geslo, ' ', '') = ?;", (q_compact,)).fetchall()
        exact = [r[0] for r in rows]
        con.close()
        return jsonify(ok=True, exists=count > 0, geslo=q_norm, exact=exact, count=count)
    except Exception as e:
        return (jsonify(ok=False, error=str(e)), 500)

@app.route('/api/preveri_geslo', methods=['GET', 'POST'], endpoint='api_preveri_geslo')
def api_preveri_geslo():
    return preveri_geslo()

@app.get('/api/gesla_admin')
@login_required
def api_gesla_admin():
    q = (request.args.get('geslo') or '').strip()
    if not q:
        return (jsonify(ok=False, msg="Manjka 'geslo'."), 400)
    q_norm = q.replace('\xa0', ' ')
    q_norm = ' '.join(q_norm.split())
    q_key = q_norm.replace(' ', '').lower()
    con = get_conn(readonly=True)
    cur = con.cursor()
    cols_raw = list(cur.execute('PRAGMA table_info(slovar);'))
    name_map = {(row[1] or '').lower(): row[1] for row in cols_raw}
    desc_col = None
    for cand in ('opis', 'razlaga', 'opis_gesla', 'clue'):
        if cand in name_map:
            desc_col = name_map[cand]
            break
    results = []
    if desc_col:
        sql = f"\n            SELECT id, geslo, {desc_col}\n            FROM slovar\n            WHERE replace(lower(geslo), ' ', '') = ?\n            ORDER BY id;\n        "
        rows = cur.execute(sql, (q_key,)).fetchall()
        for rid, g, desc in rows:
            results.append({'id': rid, 'geslo': g, 'razlaga': desc or ''})
    else:
        sql = "\n            SELECT id, geslo\n            FROM slovar\n            WHERE replace(lower(geslo), ' ', '') = ?\n            ORDER BY id;\n        "
        rows = cur.execute(sql, (q_key,)).fetchall()
        for rid, g in rows:
            results.append({'id': rid, 'geslo': g, 'razlaga': ''})
    con.close()
    return jsonify(ok=True, results=results)

@app.route('/api/preveri', methods=['GET', 'POST'], endpoint='api_preveri_legacy')
def api_preveri_legacy():
    """
    Legacy endpoint, da stari frontend /api/preveri še vedno dela.
    Interno samo kliče preveri_geslo().
    """
    return preveri_geslo()

@app.get('/admin')
@login_required
def admin():
    return render_template('admin.html', DB_PATH=DB_PATH)
import hashlib
from datetime import datetime as _prispevki_datetime

def _prispevki_pot():
    return Path('/var/data/prispevki.txt') if os.name != 'nt' and Path('/var/data').is_dir() else Path(__file__).resolve().parent / 'prispevki.txt'

def _ustvari_arhiv_prispevkov(con):
    con.execute("\n        CREATE TABLE IF NOT EXISTS arhiv_prispevkov (\n            id INTEGER PRIMARY KEY AUTOINCREMENT,\n            izvirni_id INTEGER NOT NULL,\n            kontrola TEXT NOT NULL,\n            datum_oddaje TEXT,\n            predlagatelj TEXT,\n            prvotno_geslo TEXT,\n            prvotni_opis TEXT,\n            koncno_geslo TEXT,\n            koncni_opis TEXT,\n            status TEXT NOT NULL CHECK (status IN ('potrjen', 'zavrnjen')),\n            datum_obdelave TEXT NOT NULL,\n            slovar_id INTEGER,\n            UNIQUE (kontrola, izvirni_id)\n        )\n    ")

@app.post('/admin/prispevki/obdelaj')
@login_required
def admin_obdelaj_prispevek():
    podatki = request.get_json(silent=True) or {}
    try:
        izvirni_id = int(podatki.get('id', 0))
    except (TypeError, ValueError):
        return (jsonify(ok=False, msg='Neveljaven ID prispevka.'), 400)
    kontrola = str(podatki.get('kontrola') or '')
    dejanje = str(podatki.get('dejanje') or '')
    geslo = ' '.join(str(podatki.get('geslo') or '').split()).strip()
    opis = ' '.join(str(podatki.get('opis') or '').split()).strip()
    if izvirni_id < 1 or len(kontrola) != 64 or dejanje not in ('potrjen', 'zavrnjen'):
        return (jsonify(ok=False, msg='Neveljavna zahteva.'), 400)
    if dejanje == 'potrjen' and (not geslo or not opis):
        return (jsonify(ok=False, msg='Vnesi geslo in opis.'), 400)
    if len(geslo) > 200 or len(opis) > 4000:
        return (jsonify(ok=False, msg='Geslo ali opis je predolg.'), 400)
    con = None
    try:
        con = get_conn(readonly=False)
        con.execute('BEGIN IMMEDIATE')
        _ustvari_arhiv_prispevkov(con)
        pot = _prispevki_pot()
        with pot.open('r', encoding='utf-8') as f:
            vrstica = next((v for i, v in enumerate(f, 1) if i == izvirni_id), None)
        if vrstica is None:
            con.rollback()
            return (jsonify(ok=False, msg='Prispevek ne obstaja vec.'), 409)
        izvirnik = vrstica.rstrip('\r\n')
        if hashlib.sha256(izvirnik.encode('utf-8')).hexdigest() != kontrola:
            con.rollback()
            return (jsonify(ok=False, msg='Prispevek se je spremenil. Osvezi stran.'), 409)
        deli = izvirnik.split(' | ', 3)
        if len(deli) != 4:
            con.rollback()
            return (jsonify(ok=False, msg='Neveljaven izvirni zapis.'), 409)
        if con.execute('SELECT 1 FROM arhiv_prispevkov WHERE izvirni_id=? AND kontrola=?', (izvirni_id, kontrola)).fetchone():
            con.rollback()
            return (jsonify(ok=False, msg='Prispevek je ze obdelan. Osvezi stran.'), 409)
        datum, predlagatelj, prvotno_geslo, prvotni_opis = deli
        slovar_id = None
        if dejanje == 'potrjen':
            dvojnik = con.execute("\n                SELECT id FROM slovar\n                WHERE lower(replace(trim(geslo), ' ', '')) = lower(replace(?, ' ', ''))\n                  AND lower(trim(opis)) = lower(trim(?)) LIMIT 1\n            ", (geslo, opis)).fetchone()
            if dvojnik:
                con.rollback()
                return (jsonify(ok=False, msg='Enako geslo z enakim opisom ze obstaja (ID %s).' % dvojnik[0]), 409)
            cur = con.execute('INSERT INTO slovar (geslo, opis) VALUES (?, ?)', (geslo, opis))
            slovar_id = cur.lastrowid
        con.execute('\n            INSERT INTO arhiv_prispevkov\n            (izvirni_id, kontrola, datum_oddaje, predlagatelj,\n             prvotno_geslo, prvotni_opis, koncno_geslo, koncni_opis,\n             status, datum_obdelave, slovar_id)\n            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)\n        ', (izvirni_id, kontrola, datum, predlagatelj, prvotno_geslo, prvotni_opis, geslo, opis, dejanje, _prispevki_datetime.now().isoformat(), slovar_id))
        con.commit()
        return jsonify(ok=True, msg='Prispevek potrjen in shranjen v slovar.' if dejanje == 'potrjen' else 'Prispevek zavrnjen in arhiviran.')
    except Exception as e:
        if con is not None:
            con.rollback()
        app.logger.exception('Napaka pri obdelavi prispevka')
        return (jsonify(ok=False, msg='Obdelava ni uspela. Preveri dnevnik Flask.'), 500)
    finally:
        if con is not None:
            con.close()

@app.get('/admin/prispevki')
@login_required
def admin_prispevki():
    pot = Path('/var/data/prispevki.txt') if os.name != 'nt' and Path('/var/data').is_dir() else Path(__file__).resolve().parent / 'prispevki.txt'
    prispevki = []
    if pot.is_file():
        with pot.open('r', encoding='utf-8') as datoteka:
            for stevilka, vrstica in enumerate(datoteka, start=1):
                deli = vrstica.rstrip('\r\n').split(' | ', 3)
                if len(deli) == 4:
                    datum, predlagatelj, geslo, opis = deli
                    prispevki.append({'id': stevilka, 'kontrola': __import__('hashlib').sha256(vrstica.rstrip('\r\n').encode('utf-8')).hexdigest(), 'datum': datum, 'predlagatelj': predlagatelj, 'geslo': geslo, 'opis': opis})
    con = get_conn(readonly=False)
    try:
        _ustvari_arhiv_prispevkov(con)
        obdelani = {(row[0], row[1]) for row in con.execute('SELECT izvirni_id, kontrola FROM arhiv_prispevkov')}
    finally:
        con.close()
    prispevki = [p for p in prispevki if (p['id'], p['kontrola']) not in obdelani]
    prispevki.reverse()
    return render_template('admin_prispevki.html', prispevki=prispevki)
from pathlib import Path
BASE_DIR = Path(__file__).resolve().parent
CC_CSV_PATH = (os.getenv('CC_CLUES_PATH') or '/var/data/cc_clues_DISPLAY_UTF8.csv').strip()

@app.post('/admin/uvoz-cc-all')
@login_required
def admin_uvoz_cc_all():
    flash('Neposredni uvoz iz CC je iz varnostnih razlogov izključen. Uporabi preverjeno delovno bazo in gumb »NALOŽI PREVERJENO BAZO«.', 'warning')
    return redirect(url_for('admin'))

def _validate_vus_database(path: Path) -> int:
    """Preveri samostojno SQLite bazo, preden jo smemo dati v uporabo."""
    uri = f'file:{path.as_posix()}?mode=ro'
    with sqlite3.connect(uri, uri=True) as con:
        check = con.execute('PRAGMA integrity_check').fetchone()[0]
        if check != 'ok':
            raise ValueError(f'SQLite integrity_check ni uspel: {check}')
        tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        required = {'slovar', 'slovar_sortiran'}
        missing = required - tables
        if missing:
            raise ValueError('V bazi manjkajo tabele: ' + ', '.join(sorted(missing)))
        columns = {row[1].lower() for row in con.execute('PRAGMA table_info(slovar)')}
        if not {'geslo', 'opis'}.issubset(columns):
            raise ValueError('Tabela slovar nima zahtevanih stolpcev geslo in opis.')
        total = con.execute('SELECT COUNT(*) FROM slovar').fetchone()[0]
        if total < 1000:
            raise ValueError(f'Baza ima sumljivo malo zapisov ({total}).')
    return total

def _backup_live_database(source: Path, backup: Path) -> str:
    """Naredi konsistentno kopijo žive baze; ob že okvarjeni bazi ohrani surovo kopijo."""
    tmp = backup.with_suffix('.writing')
    tmp.unlink(missing_ok=True)
    try:
        with sqlite3.connect(source) as src, sqlite3.connect(tmp) as dst:
            src.backup(dst)
        _validate_vus_database(tmp)
        tmp.replace(backup)
        return 'preverjena varnostna kopija'
    except Exception:
        tmp.unlink(missing_ok=True)
        raw_backup = backup.with_name(backup.stem + '_nepreverjena.db')
        shutil.copy2(source, raw_backup)
        return 'nepreverjena surova kopija (prejšnja baza je bila že okvarjena)'

@app.post('/admin/nalozi-preverjeno-bazo')
@login_required
def admin_nalozi_preverjeno_bazo():
    if UVOZ_CC_ALL_STATUS['running']:
        flash('Počakaj, da se morebitni stari uvoz zaključi.', 'warning')
        return redirect(url_for('admin'))
    uploaded = request.files.get('file')
    if not uploaded or not uploaded.filename:
        flash('Izberi preverjeno datoteko VUS_CC_preverjena.db.', 'warning')
        return redirect(url_for('admin'))
    if not uploaded.filename.lower().endswith('.db'):
        flash('Izbrana datoteka ni SQLite baza s končnico .db.', 'danger')
        return redirect(url_for('admin'))
    db_path = Path(DB_PATH)
    staged = db_path.with_name(db_path.name + '.uploading')
    backup = db_path.with_name(db_path.stem + '_backup_pred_zamenjavo.db')
    with DB_SWAP_LOCK:
        try:
            staged.unlink(missing_ok=True)
            uploaded.save(str(staged))
            if staged.stat().st_size < 4096:
                raise ValueError('Naložena datoteka je prazna ali premajhna.')
            total = _validate_vus_database(staged)
            backup_note = _backup_live_database(db_path, backup)
            staged.replace(db_path)
            flash(f'Preverjena baza je aktivna: {total:,} gesel. Ustvarjena je {backup_note} prejšnje baze.', 'success')
        except Exception as e:
            staged.unlink(missing_ok=True)
            flash(f'Baza ni bila zamenjana: {e}', 'danger')
    return redirect(url_for('admin'))

def _run_uvoz_cc_all_bg():
    global UVOZ_CC_ALL_STATUS
    import shutil
    try:
        db_path = Path(DB_PATH)
        csv_path = Path(CC_CSV_PATH)
        if not csv_path.exists():
            raise FileNotFoundError('Naloženi CC CSV na strežniku ne obstaja.')
        backup_path = db_path.with_name(db_path.stem + '_backup_pred_sync.db')
        shutil.copy2(db_path, backup_path)
        stats = uvoz_cc_run(csv_path=str(csv_path), db_path=str(db_path), import_all=True, only_citation_contains=None, verbose=False, dry_run=False)
        UVOZ_CC_ALL_STATUS['last_msg'] = f"Uvoz končan: dodanih {stats['inserted']}, posodobljenih {stats['updated']}, preskočenih {stats['skipped']}."
    except Exception as e:
        UVOZ_CC_ALL_STATUS['last_error'] = f'Napaka pri uvozu CC: {e}'
    finally:
        UVOZ_CC_ALL_STATUS['running'] = False

@app.get('/admin/uvoz-cc-status')
@login_required
def admin_uvoz_cc_status():
    return jsonify(ok=True, **UVOZ_CC_ALL_STATUS)

@app.post('/admin/obnovi-zadnji-uvoz-cc')
@login_required
def admin_obnovi_zadnji_uvoz_cc():
    import shutil
    if UVOZ_CC_ALL_STATUS['running']:
        flash('Obnova med uvozom ni dovoljena. Najprej počakaj na zaključek.', 'warning')
        return redirect(url_for('admin'))
    db_path = Path(DB_PATH)
    backup_path = db_path.with_name(db_path.stem + '_backup_pred_sync.db')
    if not backup_path.exists():
        flash('Varnostne kopije pred zadnjim uvozom ni več.', 'warning')
        return redirect(url_for('admin'))
    try:
        restore_path = db_path.with_suffix('.restore')
        shutil.copy2(backup_path, restore_path)
        restore_path.replace(db_path)
        backup_path.unlink()
        flash('Baza je obnovljena na stanje pred zadnjim CC uvozom.', 'success')
    except Exception as e:
        flash(f'Obnova baze ni uspela: {e}', 'danger')
    return redirect(url_for('admin'))

@app.get('/stevec_gesel')
def stevec_gesel():
    con = get_conn()
    cur = con.cursor()
    cur.execute('SELECT COUNT(*) FROM slovar;')
    n = cur.fetchone()[0] or 0
    con.close()
    return jsonify({'count': int(n)})
CC_DIR = Path('static') / 'Krizanke' / 'CrosswordCompilerApp'

def _cc_paths(d: date) -> tuple[Path, Path]:
    """Vrne dejanske FS poti do .js in .xml za izbran datum (z mesečnimi mapami)."""
    ym = d.strftime('%Y-%m')
    ds = d.strftime('%Y-%m-%d')
    js_path = CC_DIR / ym / f'{ds}.js'
    xml_path = CC_DIR / ym / f'{ds}.xml'
    return (js_path, xml_path)

def _cc_urls(d: date) -> tuple[str, str]:
    """Vrne URL-ja za statične .js in .xml (z mesečnimi mapami)."""
    ym = d.strftime('%Y-%m')
    ds = d.strftime('%Y-%m-%d')
    return (url_for('static', filename=f'Krizanke/CrosswordCompilerApp/{ym}/{ds}.js'), url_for('static', filename=f'Krizanke/CrosswordCompilerApp/{ym}/{ds}.xml'))
from datetime import date, datetime, timedelta

@app.get('/krizanka')
def krizanka():
    d_str = request.args.get('d')
    if d_str:
        try:
            d = datetime.strptime(d_str, '%Y-%m-%d').date()
        except ValueError:
            abort(400, 'Neveljaven datum')
    else:
        d = date.today()
    js_path, xml_path = _cc_paths(d)
    if not js_path.exists() or not xml_path.exists():
        abort(404, f'Za {d:%Y-%m-%d} ni .js/.xml v static\\Krizanke\\CrosswordCompilerApp.')
    js_url, xml_url = _cc_urls(d)
    cc = None
    try:
        cc = pridobi_podatke_iz_xml(xml_path)
    except Exception as e:
        print('[KRIZANKA] napaka pri branju XML:', e)
    print('[KRIZANKA CC]', type(cc), cc)
    if isinstance(cc, dict):
        lst = cc.get('gesla_opisi') or cc.get('geslaOpisi') or []

        def pick_str(d: dict, *keys: str) -> str:
            for k in keys:
                v = d.get(k)
                if v is not None:
                    s = str(v).strip()
                    if s:
                        return s
            return ''

        def getattr_str(obj, *attrs: str) -> str:
            for a in attrs:
                v = getattr(obj, a, None)
                if v is not None:
                    s = str(v).strip()
                    if s:
                        return s
            return ''
        for g in lst:
            if isinstance(g, dict):
                opis = pick_str(g, 'opis', 'clue', 'definition', 'definicija', 'text')
                dodatno = pick_str(g, 'geslo', 'resitev', 'solution', 'answer')
                cur = pick_str(g, 'slika', 'slika_url', 'image')
                if not cur:
                    g['slika'] = image_url_for_clue(opis, dodatno)
                    if not g['slika']:
                        cur = getattr_str(g, 'slika', 'slika_url', 'image')
                if not cur:
                    g['slika'] = image_url_for_clue(opis, dodatno)
    prev_url = url_for('krizanka', d=(d - timedelta(days=1)).strftime('%Y-%m-%d'))
    back_url = url_for('krizanka', d=d.strftime('%Y-%m-%d'))
    session['krizanka_d'] = d.strftime('%Y-%m-%d')
    return render_template('krizanka.html', datum=d, js_url=js_url, xml_url=xml_url, cc=cc, prev_url=prev_url, back_url=back_url)

@app.get('/krizanka/<datum>')
def krizanka_alias(datum):
    return redirect(url_for('krizanka', d=datum))
    root = Path(app.static_folder) / 'Krizanke' / 'CrosswordCompilerApp'
    datumi = []
    if root.exists():
        for p in root.rglob('*.js'):
            stem = p.stem
            try:
                dt = datetime.strptime(stem, '%Y-%m-%d').date()
                datumi.append(dt)
            except ValueError:
                continue
    months_sorted, meseci = razbij_po_mesecih(datumi)
    return render_template('arhiv.html', tip='krizanke', tezavnost=None, months_sorted=months_sorted, meseci=meseci)

@app.get('/prikazi-krizanko', endpoint='prikazi_krizanko')
def prikazi_krizanko_route():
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
        ym = d.strftime('%Y-%m')
        meseci.setdefault(ym, []).append(d.strftime('%Y-%m-%d'))
    for ym, lst in meseci.items():
        lst.sort(reverse=True)
    months_sorted = sorted(meseci.keys(), reverse=True)
    return (months_sorted, meseci)

@app.route('/images/<path:filename>')
def images_static(filename):
    """Servira slike za kartice z namigi iz static/Images/."""
    base = os.path.join(app.static_folder, 'Images')
    return send_from_directory(base, filename)
from flask import render_template

@app.get('/preveri_sliko')
def preveri_sliko_page():
    return redirect(url_for('preveri_slika'))
from pathlib import Path
from datetime import datetime, date
from flask import abort, render_template, url_for, redirect

@app.get('/arhiv-sudoku/<tezavnost>', endpoint='arhiv_sudoku_pregled')
def arhiv_sudoku_pregled(tezavnost):
    """
    Arhiv sudoku po težavnosti.
    Pričakovana struktura:
      static/Sudoku_medium/2026-01/2026-01-03.js
    (tj. JS je poimenovan kot datum)
    """
    folder_map = {'very_easy': 'Sudoku_very_easy', 'easy': 'Sudoku_easy', 'medium': 'Sudoku_medium', 'hard': 'Sudoku_hard'}
    tez = (tezavnost or '').strip().lower()
    sub = folder_map.get(tez)
    if not sub:
        abort(404, 'Neznana težavnost sudokuja')
    root = Path(app.static_folder) / sub
    datumi = []
    if root.exists():
        for p in root.rglob('*.js'):
            stem = p.stem
            try:
                dt = datetime.strptime(stem, '%Y-%m-%d').date()
                if dt <= date.today():
                    datumi.append(dt)
            except ValueError:
                continue
    today = date.today()
    datumi = [d for d in datumi if d <= today]
    months_sorted, meseci = razbij_po_mesecih(datumi)
    return render_template('arhiv.html', tip='sudoku', tezavnost=tez, months_sorted=months_sorted, meseci=meseci)

@app.get('/sudoku/<tezavnost>/<datum>', endpoint='prikazi_sudoku')
def sudoku_page(tezavnost, datum):
    print('DEBUG TEZAVNOST:', tezavnost)
    print('=== SUDOKU_PAGE: STABLE VERSION LOADED ===')
    tez = (tezavnost or '').strip().lower()
    folder_map = {'very_easy': 'Sudoku_very_easy', 'easy': 'Sudoku_easy', 'medium': 'Sudoku_medium', 'hard': 'Sudoku_hard', 'zelo-lahka': 'Sudoku_very_easy', 'zelo_lahka': 'Sudoku_very_easy', 'zelolahka': 'Sudoku_very_easy', 'lahka': 'Sudoku_easy', 'srednja': 'Sudoku_medium', 'tezka': 'Sudoku_hard', 'težka': 'Sudoku_hard'}
    sub = folder_map.get(tez)
    if not sub:
        abort(404, f'Neznana težavnost sudokuja: {tezavnost}')
    try:
        dt = datetime.strptime(datum, '%Y-%m-%d').date()
    except ValueError:
        abort(404, f'Neveljaven datum: {datum}')
    month = dt.strftime('%Y-%m')
    root = Path(app.static_folder) / sub / month
    target_html = root / f'{datum}.html'
    if not target_html.exists():
        abort(404, f'Za {datum} ni sudokuja ({tez}).')
    sudoku_rel = target_html.relative_to(Path(app.static_folder)).as_posix()
    sudoku_url = url_for('static', filename=sudoku_rel)
    print('DEBUG sudoku_url:', sudoku_url)
    return render_template('sudoku_igra.html', tezavnost=tez, datum=datum, sudoku_url=sudoku_url)

@app.get('/sudoku-danes/<tezavnost>', endpoint='osnovni_sudoku')
def sudoku_danes(tezavnost):
    folder_map = {'very_easy', 'easy', 'medium', 'hard'}
    tez = (tezavnost or '').strip().lower()
    if tez not in folder_map:
        abort(404, 'Neznana težavnost sudokuja')
    today = date.today().strftime('%Y-%m-%d')
    return redirect(url_for('prikazi_sudoku', tezavnost=tez, datum=today))

@app.get('/sudoku-danes', endpoint='osnovni_sudoku_default')
def sudoku_danes_default():
    return redirect(url_for('osnovni_sudoku', tezavnost='easy'))

@app.get('/arhiv-sudoku-legacy', endpoint='arhiv_sudoku')
def arhiv_sudoku_legacy():
    return redirect(url_for('arhiv_sudoku_pregled', tezavnost='easy'))
IMAGE_DIR = Path('static') / 'Krizanke' / 'Slike'
IMAGE_DIR.mkdir(parents=True, exist_ok=True)
ALLOWED_FORMATS = {'JPEG', 'PNG', 'WEBP'}
MAX_SIZE_BYTES = 1500000
MIN_W, MIN_H = (200, 200)
MAX_W, MAX_H = (3000, 3000)

def _open_image_bytes(raw: bytes):
    """Odpri sliko iz bajtov in preveri integriteto."""
    if not raw:
        return (None, 'Prazna datoteka.')
    try:
        bio = io.BytesIO(raw)
        im = Image.open(bio)
        im.verify()
        bio.seek(0)
        im = Image.open(bio)
        im.load()
        return (im, None)
    except Exception as e:
        return (None, f'Slike ne morem prebrati: {e}')

def _check_constraints(im: Image.Image, size_bytes: int):
    w, h = im.size
    fmt = (im.format or '').upper()
    reasons = []
    ok = True
    if fmt not in ALLOWED_FORMATS:
        ok = False
        reasons.append(f"Nedovoljen format: {fmt or 'neznan'} (dovoljeno: JPEG, PNG, WEBP).")
    if size_bytes > MAX_SIZE_BYTES:
        ok = False
        reasons.append(f'Datoteka je prevelika: {size_bytes // 1024} kB (max {MAX_SIZE_BYTES // 1024} kB).')
    if w < MIN_W or h < MIN_H:
        ok = False
        reasons.append(f'Slika je premajhna: {w}×{h}px (min {MIN_W}×{MIN_H}).')
    if w > MAX_W or h > MAX_H:
        reasons.append(f'Slika je zelo velika: {w}×{h}px (priporočilo max {MAX_W}×{MAX_H}).')
    return (ok, reasons, fmt, w, h)

def preveri_sliko(raw: bytes):
    """Glavna preverba – vrne (ok, reasons, meta)."""
    im, err = _open_image_bytes(raw)
    if err:
        return (False, [err], {'format': None, 'width': 0, 'height': 0, 'size_kb': len(raw) // 1024})
    ok, reasons, fmt, w, h = _check_constraints(im, len(raw))
    meta = {'format': fmt, 'width': w, 'height': h, 'size_kb': len(raw) // 1024}
    return (ok, reasons, meta)

def _save_as_webp(im: Image.Image, basename: str) -> tuple[Path, str]:
    """Shrani WEBP (quality 85) v static/Krizanke/Slike/ in vrne (pot, static_url)."""
    basename = secure_filename(basename or 'slika')
    out_path = IMAGE_DIR / f'{basename}.webp'
    out_path.parent.mkdir(parents=True, exist_ok=True)
    im.save(out_path, format='WEBP', quality=85, method=6)
    static_rel = out_path.relative_to(Path('static')).as_posix()
    return (out_path, url_for('static', filename=static_rel))
import unicodedata
import re
from werkzeug.utils import secure_filename
import unicodedata
import re
from werkzeug.utils import secure_filename

def make_image_basename_from_opis(opis: str, dodatno: str='') -> str:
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
    text = ' '.join((part for part in [(opis or '').strip(), (dodatno or '').strip()] if part)).strip()
    if not text:
        return 'slika'
    words = text.split()
    words = words[:30]
    s = ' '.join(words)
    s = unicodedata.normalize('NFD', s)
    s = ''.join((ch for ch in s if not unicodedata.combining(ch)))
    s = s.lower()
    s = re.sub('[^a-z0-9]+', '_', s)
    s = re.sub('_+', '_', s).strip('_')
    if not s:
        s = 'slika'
    return s
from pathlib import Path

def _normaliziraj_kljuc_slike(vrednost):
    besedilo = ' '.join(str(vrednost or '').split())
    besedilo = unicodedata.normalize('NFD', besedilo)
    besedilo = ''.join((znak for znak in besedilo if not unicodedata.combining(znak)))
    besedilo = besedilo.lower()
    return re.sub('[^a-z0-9]+', '_', besedilo).strip('_')

def _kljuc_slike_za_namig(geslo, opis):
    geslo_kljuc = _normaliziraj_kljuc_slike(geslo).replace('_', '')
    return f'{geslo_kljuc}|{_normaliziraj_kljuc_slike(opis)}'

def _nalozi_mapo_slik_za_namige():
    try:
        with CLUE_IMAGE_MAP_FILE.open('r', encoding='utf-8') as datoteka:
            podatki = json.load(datoteka)
        return podatki if isinstance(podatki, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}

def image_url_for_clue(opis: str, dodatno: str='', prefer_ext: str='.jpg') -> str:
    """
    Bulletproof:
    - proba slug po novem (npr. 30 besed)
    - fallback na legacy slug (15 besed)
    - proba več končnic
    - najde tudi duplikate z ' (1)', ' (2)'...
    - vrne točen URL /static/Images/<filename.ext> ali "" če nič ne najde
    """
    images_dir = Path(app.static_folder) / 'Images'
    if not images_dir.exists():
        return ''
    opis = (opis or '').strip()
    dodatno = (dodatno or '').strip()
    slugs = []
    s30 = make_image_filename_from_opis(opis, dodatno)
    if s30:
        slugs.append(s30)

    def make_slug_legacy_15(opis_: str, dodatno_: str='') -> str:
        import unicodedata, re
        text = ' '.join((part for part in [(opis_ or '').strip(), (dodatno_ or '').strip()] if part)).strip()
        if not text:
            return 'slika'
        words = text.split()[:15]
        s = ' '.join(words)
        s = unicodedata.normalize('NFD', s)
        s = ''.join((ch for ch in s if not unicodedata.combining(ch)))
        s = s.lower()
        s = re.sub('[^a-z0-9]+', '_', s)
        s = re.sub('_+', '_', s).strip('_')
        return s or 'slika'
    s15 = make_slug_legacy_15(opis, dodatno)
    if s15 and s15 not in slugs:
        slugs.append(s15)
    if not slugs:
        return ''
    exts = [prefer_ext, '.jpg', '.jpeg', '.png', '.webp']
    seen_ext = []
    for e in exts:
        e = (e or '').strip().lower()
        if not e.startswith('.'):
            e = '.' + e
        if e not in seen_ext:
            seen_ext.append(e)
    dup_suffixes = [''] + [f' ({i})' for i in range(1, 6)]
    for slug in slugs:
        for ext in seen_ext:
            for suf in dup_suffixes:
                fname = f'{slug}{suf}{ext}'
                if (images_dir / fname).exists():
                    return f'/static/Images/{fname}'
    return ''

@app.post('/api/brisi_geslo')
@login_required
def api_brisi_geslo():
    """
    Briše geslo iz tabele 'slovar' po ID-ju.
    Pričakuje JSON ali form-data:
      - id  (ali pk, ali geslo_id)
    """
    data = request.get_json(silent=True) or request.form
    raw_id = data.get('id') or data.get('pk') or data.get('geslo_id')
    if not raw_id:
        return (jsonify(ok=False, msg="Manjka 'id'."), 400)
    try:
        geslo_id = int(raw_id)
    except ValueError:
        return (jsonify(ok=False, msg="Neveljaven 'id' (ni številka)."), 400)
    try:
        con = get_conn(readonly=False)
        cur = con.cursor()
        cur.execute('DELETE FROM slovar WHERE id = ?;', (geslo_id,))
        n = cur.rowcount
        con.commit()
        con.close()
        if n == 0:
            return (jsonify(ok=False, msg=f'Geslo z id={geslo_id} ne obstaja.'), 404)
        return jsonify(ok=True, msg=f'Geslo z id={geslo_id} izbrisano.')
    except Exception as e:
        return (jsonify(ok=False, msg=str(e)), 500)

@app.post('/api/uredi_geslo')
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
    raw_id = data.get('id') or data.get('pk') or data.get('geslo_id')
    novo_geslo = (data.get('geslo') or '').strip()
    nova_razlaga = (data.get('razlaga') or data.get('opis') or '').strip()
    if not raw_id:
        return (jsonify(ok=False, msg="Manjka 'id'."), 400)
    if not novo_geslo:
        return (jsonify(ok=False, msg='Manjka novo geslo.'), 400)
    try:
        geslo_id = int(raw_id)
    except ValueError:
        return (jsonify(ok=False, msg='Neveljaven id (ni številka).'), 400)
    try:
        con = get_conn(readonly=False)
        cur = con.cursor()
        cols_raw = list(cur.execute('PRAGMA table_info(slovar);'))
        name_map = {(row[1] or '').lower(): row[1] for row in cols_raw}
        desc_col = None
        for cand in ('opis', 'razlaga', 'opis_gesla', 'clue'):
            if cand in name_map:
                desc_col = name_map[cand]
                break
        if desc_col:
            cur.execute(f'UPDATE slovar SET geslo = ?, {desc_col} = ? WHERE id = ?;', (novo_geslo, nova_razlaga, geslo_id))
        else:
            cur.execute('UPDATE slovar SET geslo = ? WHERE id = ?;', (novo_geslo, geslo_id))
        n = cur.rowcount
        con.commit()
        con.close()
        if n == 0:
            return (jsonify(ok=False, msg=f'Geslo z id={geslo_id} ne obstaja.'), 404)
        return jsonify(ok=True, msg='Geslo posodobljeno.', geslo=novo_geslo, razlaga=nova_razlaga)
    except Exception as e:
        return (jsonify(ok=False, msg=str(e)), 500)

@app.post('/api/dodaj_geslo')
@login_required
def api_dodaj_geslo():
    data = request.get_json(silent=True) or request.form
    geslo = (data.get('geslo') or '').strip()
    if not geslo:
        return (jsonify(ok=False, msg="Manjka 'geslo'."), 400)
    opis = (data.get('opis') or data.get('razlaga') or '').strip()
    vrsta = (data.get('vrsta') or '').strip()
    izvor = (data.get('izvor') or '').strip()
    tags = (data.get('tags') or '').strip()
    try:
        con = get_conn(readonly=False)
        cur = con.cursor()
        cols_raw = list(cur.execute('PRAGMA table_info(slovar);'))
        colnames = [row[1] for row in cols_raw]
        insert_cols = ['geslo']
        params = [geslo]
        if 'opis' in colnames:
            insert_cols.append('opis')
            params.append(opis)
        elif 'razlaga' in colnames:
            insert_cols.append('razlaga')
            params.append(opis)
        if 'vrsta' in colnames:
            insert_cols.append('vrsta')
            params.append(vrsta)
        if 'izvor' in colnames:
            insert_cols.append('izvor')
            params.append(izvor)
        if 'tags' in colnames:
            insert_cols.append('tags')
            params.append(tags)
        placeholders = ', '.join(('?' for _ in insert_cols))
        sql = f"INSERT INTO slovar ({', '.join(insert_cols)}) VALUES ({placeholders});"
        cur.execute(sql, params)
        new_id = cur.lastrowid
        con.commit()
        con.close()
        return jsonify(ok=True, id=new_id, msg=f"Geslo '{geslo}' dodano.")
    except sqlite3.IntegrityError as e:
        return (jsonify(ok=False, msg=f'Napaka (UNIQUE?): {e}'), 409)
    except Exception as e:
        return (jsonify(ok=False, msg=str(e)), 500)

@app.route('/prispevaj', methods=['GET', 'POST'], endpoint='prispevaj_geslo')
def prispevaj_geslo():
    if request.method == 'POST':
        uporabnik = (request.form.get('uporabnik') or '').strip()
        geslo = (request.form.get('geslo') or '').strip()
        opis = (request.form.get('opis') or '').strip()
        if not geslo or not opis:
            return render_template('prispevaj.html', sporocilo='Vnesi geslo in opis.')
        with _prispevki_pot().open('a', encoding='utf-8') as f:
            f.write(f'{datetime.now().isoformat()} | {uporabnik} | {geslo} | {opis}\n')
        return render_template('prispevaj.html', sporocilo='Hvala! Tvoj predlog je bil uspešno oddan.')
    return render_template('prispevaj.html')

@app.get('/preveri_slika')
def preveri_slika():
    return render_template('preveri_sliko.html')

def _image_directories():
    """Vsi uporabljeni imeniki slik: novi, starejši v istem projektu in stari VUS."""
    current = Path(app.static_folder) / 'Images'
    legacy_current = Path(app.static_folder) / 'Krizanke' / 'Slike'
    old = _old_images_directory()
    directories = [('novi VUS', current, '/static/Images/')]
    if legacy_current.exists() and legacy_current != current:
        directories.append(('novi VUS – stari imenik', legacy_current, '/static/Krizanke/Slike/'))
    if old.exists() and old != current:
        directories.append(('stari VUS', old, '/images-old/'))
    return directories

def _old_images_directory():
    """Lokalna mapa slik starega VUS-a."""
    old_default = 'C:\\Users\\bormi\\Documents\\vus-flask2\\static\\Images'
    return Path((os.getenv('VUS_OLD_IMAGES_DIR') or old_default).strip())

def _find_image_for_clue(opis, geslo=''):
    """Poišče sliko v novem in starem VUS-u po vseh dosedanjih pravilih poimenovanja."""
    description_base = os.path.splitext(make_image_filename_from_opis(opis, ''))[0]
    bases = [description_base]
    if geslo:
        bases = [os.path.splitext(make_image_filename_from_opis(opis, geslo))[0], description_base, os.path.splitext(make_image_filename_from_opis(geslo, ''))[0]]
    for base in dict.fromkeys(bases):
        for source, directory, prefix in _image_directories():
            if not directory.exists():
                continue
            for extension in ('.jpg', '.jpeg', '.png', '.webp'):
                for suffix in [''] + [f' ({number})' for number in range(1, 21)]:
                    name = f'{base}{suffix}{extension}'
                    if (directory / name).is_file():
                        return {'exists': True, 'filename': name, 'preview_url': prefix + name, 'source': source}
    return {'exists': False, 'filename': None, 'preview_url': None, 'source': None}

@app.get('/images-old/<path:filename>')
def images_old(filename):
    directory = _old_images_directory()
    if not directory.is_dir():
        abort(404)
    return send_from_directory(directory, filename)

@app.post('/api/kopiraj_staro_sliko')
@login_required
def api_kopiraj_staro_sliko():
    """
    Prekopira najdeno sliko iz starega lokalnega VUS-a
    v novi VUS.
    """
    data = request.get_json(silent=True) or {}
    filename = (data.get('filename') or '').strip()
    if not filename or Path(filename).name != filename:
        return (jsonify(ok=False, error='Neveljavno ime slike.'), 400)
    if Path(filename).suffix.lower() not in IMAGE_EXTS:
        return (jsonify(ok=False, error='Datoteka ni podprta slika.'), 400)
    source = _old_images_directory() / filename
    if not source.is_file():
        return (jsonify(ok=False, error='Slike v starem VUS-u ne najdem.'), 404)
    destination_dir = _new_images_directory()
    destination_dir.mkdir(parents=True, exist_ok=True)
    destination = destination_dir / filename
    if destination.exists():
        return jsonify(ok=True, status='already_exists', filename=filename)
    shutil.copy2(source, destination)
    print('PREKOPIRANA SLIKA V NOVI VUS:', destination)
    return jsonify(ok=True, status='copied', filename=filename)

@app.post('/api/preveri_sliko')
@login_required
def api_preveri_sliko():
    """Lokalno preverjanje slik: po geslu, nato po posameznem opisu."""
    data = request.get_json(silent=True) or {}
    geslo = (data.get('geslo') or '').strip().upper()
    dodatno = (data.get('dodatno') or '').strip()
    if not geslo:
        return (jsonify(ok=False, error='Vnesi geslo.'), 400)
    with get_conn(readonly=True) as con:
        rows = con.execute('\n            SELECT geslo, opis\n            FROM slovar\n            WHERE geslo = ? COLLATE NOCASE\n            ORDER BY opis COLLATE NOCASE\n            LIMIT 100\n            ', [geslo]).fetchall()
    if dodatno:
        iskano = dodatno.casefold()
        rows = [row for row in rows if iskano in (row[1] or '').casefold()]
    old_descriptions = _descriptions_for_answer(_old_vus_db_path(), geslo, dodatno)
    obstojeci_opisi = {(opis or '').strip().casefold() for _, opis in rows}
    for old_opis in old_descriptions:
        if old_opis.strip().casefold() not in obstojeci_opisi:
            rows.append((geslo, old_opis))
            obstojeci_opisi.add(old_opis.strip().casefold())
    matches = []
    for row_geslo, row_opis in rows:
        found = None
        if dodatno:
            found = _find_new_style_image(row_geslo, dodatno)
        if not found:
            descriptions = [row_opis] + old_descriptions
            found = _find_legacy_image(row_geslo, descriptions)
        if not found and len(rows) == 1:
            found = _find_new_style_image(row_geslo, '')
        suggested_filename = f'{_image_base_from_answer(row_geslo, dodatno)}.jpg'
        matches.append({'geslo': row_geslo, 'opis': row_opis, 'suggested_filename': suggested_filename, **(found or {'exists': False, 'filename': None, 'preview_url': None, 'source': None, 'match_type': None})})
    return jsonify(ok=True, exists=any((item['exists'] for item in matches)), matches=matches, suggested_filename=f'{_image_base_from_answer(geslo, dodatno)}.jpg', filename=None, preview_url=None)

@app.post('/api/upload_sliko')
@login_required
def api_upload_sliko():
    """
    Naloži novo sliko v:
        novi VUS / static / Images

    Dejanska končnica naložene datoteke ima prednost
    pred predlagano .jpg.
    """
    file = request.files.get('file')
    requested_filename = (request.form.get('filename') or '').strip()
    if not file:
        return (jsonify(ok=False, error='Ni datoteke.'), 400)
    if not requested_filename:
        return (jsonify(ok=False, error='Manjka ime datoteke.'), 400)
    uploaded_ext = Path(file.filename or '').suffix.lower()
    if uploaded_ext not in IMAGE_EXTS:
        return (jsonify(ok=False, error='Dovoljene so slike JPG, JPEG, PNG in WEBP.'), 400)
    requested_base = Path(requested_filename).stem
    filename = requested_base + uploaded_ext
    if Path(filename).name != filename:
        return (jsonify(ok=False, error='Neveljavno ime datoteke.'), 400)
    save_dir = _new_images_directory()
    save_dir.mkdir(parents=True, exist_ok=True)
    save_path = save_dir / filename
    if save_path.exists():
        backup_path = Path(str(save_path) + '.bak')
        shutil.copy2(save_path, backup_path)
    file.save(save_path)
    print('NOVA SLIKA:', save_path)
    preview_url = f'/static/Images/{filename}'
    return jsonify(ok=True, filename=filename, url=preview_url)
import os
from flask import request, jsonify, abort, render_template_string
from pathlib import Path
from flask import render_template_string

@app.get('/admin/upload-cc')
@login_required
def admin_upload_cc_form():
    return redirect(url_for('admin'))
import os
from pathlib import Path
from flask import request, jsonify, abort

@app.post('/admin/upload-cc')
@login_required
def admin_upload_cc():
    f = request.files.get('file')
    if not f or not f.filename:
        flash('Izberi CC CSV datoteko.', 'warning')
        return redirect(url_for('admin'))
    if not f.filename.lower().endswith('.csv'):
        flash('Izbrana datoteka ni CSV.', 'danger')
        return redirect(url_for('admin'))
    out_path = Path(CC_CSV_PATH)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = out_path.with_suffix('.uploading')
    try:
        f.save(str(temp_path))
        if temp_path.stat().st_size == 0:
            raise ValueError('Datoteka je prazna.')
        temp_path.replace(out_path)
    except Exception as e:
        temp_path.unlink(missing_ok=True)
        flash(f'Nalaganje CC CSV ni uspelo: {e}', 'danger')
        return redirect(url_for('admin'))
    flash('CC CSV je naložen. Zdaj klikni »UVOZI GESLA IZ CC«.', 'success')
    return redirect(url_for('admin'))

@app.get('/api/stevec-debug')
@login_required
def api_stevec_debug():
    import os
    from pathlib import Path
    p = (os.getenv('CC_CLUES_PATH') or '').strip()
    exists = os.path.exists(p) if p else False
    files = []
    try:
        files = sorted([x.name for x in Path('/var/data').glob('*')])
    except Exception as e:
        files = [f'ERR: {e}']
    return jsonify(ok=True, cc_clues_path=p, exists=exists, var_data=files)

@app.get('/debug_count')
def debug_count():
    return {'count_file': str(COUNT_FILE), 'exists': COUNT_FILE.exists(), 'value': read_passwords_count()}
import json
IMAGE_EXTS = ('.jpg', '.jpeg', '.png', '.webp')
CLUE_IMAGE_MAP_FILE = Path(__file__).resolve().parent / 'data' / 'clue_image_map.json'

def _vuskandi_poisci_sliko(geslo, namig, opisi):
    import re

    def norm(besedilo):
        besedilo = besedilo.replace('\\n', ' ')
        besedilo = besedilo.replace('\\r', ' ')
        return re.sub('[\\W_]+', '', besedilo.casefold())
    enopomensko = len({norm(opis) for opis in opisi}) == 1
    mapa_slik = _nalozi_mapo_slik_za_namige()
    if namig:
        kljuc = _kljuc_slike_za_namig(geslo, namig)
        if kljuc in _nalozi_odstranjene_slike():
            return None
        filename = mapa_slik.get(kljuc)
        if filename and Path(filename).name == filename:
            for source, directory, prefix in _image_search_directories():
                if (directory / filename).is_file():
                    return prefix + filename
    if enopomensko:
        najdena = _find_new_style_image(geslo)
        if najdena:
            return najdena['preview_url']
    if len(_image_slug(geslo)) <= 2:
        iskalni_opisi = [opis for opis in opisi if namig and norm(opis) == norm(namig)]
        if not iskalni_opisi and enopomensko:
            iskalni_opisi = opisi
    else:
        iskalni_opisi = [namig] if namig else opisi
    najdena = _find_legacy_image(geslo, iskalni_opisi)
    if najdena:
        return najdena['preview_url']
    if enopomensko and len(_image_slug(geslo)) >= 3:
        slug = _image_slug(geslo)
        for source, directory, prefix in _image_search_directories():
            if not directory.is_dir():
                continue
            kandidati = [p for p in directory.glob(f'*_{slug}.*') if p.is_file() and p.suffix.lower() in IMAGE_EXTS]
            if len(kandidati) == 1:
                return prefix + kandidati[0].name
            if len(kandidati) > 1:
                break
    return None

def _povezi_sliko_z_namigom(geslo, namig, slika):
    import shutil
    if not geslo or not namig or (not slika):
        return False
    for source, directory, prefix in _image_search_directories():
        if not slika.startswith(prefix):
            continue
        filename = slika[len(prefix):]
        if not filename or Path(filename).name != filename:
            return False
        vir = directory / filename
        if not vir.is_file():
            return False
        cilj = _new_images_directory() / filename
        if vir.resolve() != cilj.resolve():
            cilj.parent.mkdir(parents=True, exist_ok=True)
            if cilj.exists():
                if vir.read_bytes() != cilj.read_bytes():
                    return False
            else:
                shutil.copy2(vir, cilj)
        mapa = _nalozi_mapo_slik_za_namige()
        kljuc = _kljuc_slike_za_namig(geslo, namig)
        if kljuc in mapa:
            return mapa[kljuc] == filename
        mapa[kljuc] = filename
        _shrani_mapo_slik_za_namige(mapa)
        return True
    return False

@app.get('/vuskandi/geslo/<path:geslo>')
def vuskandi_geslo(geslo):
    geslo = (geslo or '').strip()
    namig = (request.args.get('opis') or '').strip()
    if not geslo:
        abort(404)
    con = get_conn(readonly=True)
    try:
        rows = con.execute('\n            SELECT DISTINCT geslo, opis\n            FROM slovar_sortiran\n            WHERE geslo = ? COLLATE NOCASE\n        ', (geslo,)).fetchall()
    finally:
        con.close()
    if not rows:
        abort(404)
    pravo_geslo = rows[0][0]
    opisi = [r[1].strip() for r in rows if r[1] and r[1].strip()]
    import re
    vsi_opisi = opisi.copy()

    def normaliziraj_opis(besedilo):
        besedilo = besedilo.replace('\\n', ' ')
        besedilo = besedilo.replace('\\r', ' ')
        return re.sub('[\\W_]+', '', besedilo.casefold())
    enopomensko = len({normaliziraj_opis(opis) for opis in vsi_opisi}) == 1
    if namig:
        iskani = normaliziraj_opis(namig)
        zadetki = [opis for opis in vsi_opisi if iskani and normaliziraj_opis(opis).startswith(iskani)]
        if len(zadetki) == 1:
            opisi = zadetki
            namig = zadetki[0]
    datum = (request.args.get('datum') or '').strip()
    word_id = (request.args.get('word_id') or '').strip()
    vrsta = request.args.get('vrsta', 'klasicna').strip()
    if vrsta not in ('klasicna', 'skandinavska'):
        abort(400)
    if datum or vrsta == 'skandinavska':
        from datetime import date
        if not (vrsta == 'skandinavska' and datum == 'test'):
            try:
                datum = date.fromisoformat(datum).isoformat()
            except ValueError:
                abort(400)
        if not word_id:
            abort(400)
        if vrsta == 'skandinavska':
            xml_path = _xml_za_datum_vuskandi(datum)
        else:
            xml_path = _xml_za_datum_krizanke(datum)
        if not xml_path:
            abort(404)
        rezultati = _vuskandi_preveri_pomene(xml_path, datum, vrsta)
        zadetki = [x for x in rezultati if x['word_id'] == word_id and x['geslo'].casefold() == pravo_geslo.casefold()]
        if len(zadetki) != 1:
            abort(404)
        izbrani = zadetki[0]
        if izbrani['status'] not in ('SAMODEJNO', 'POTRJENO'):
            return render_template('vuskandi_geslo.html', geslo=pravo_geslo, opisi=[], namig=izbrani['opis'], slika=None, razlaga_manjka=True)
        opisi = [izbrani['izbrani']]
        namig = izbrani['izbrani']
    slika = _vuskandi_poisci_sliko(pravo_geslo, namig, vsi_opisi)
    namig = izbrani['opis'] if datum or vrsta == 'skandinavska' else request.args.get('opis', '').strip()
    print('VUSKANDI GESLO:', pravo_geslo)
    print('VUSKANDI NAMIG:', repr(namig))
    print('VUSKANDI OPISI:', opisi)
    print('VUSKANDI SLIKA:', slika)
    return render_template('vuskandi_geslo.html', geslo=pravo_geslo, opisi=opisi, namig=namig, slika=slika)

@app.get('/admin/preveri-pomene')
@login_required
def admin_preveri_pomene():
    from datetime import date
    vrsta = request.args.get('vrsta', 'klasicna').strip()
    datum = request.args.get('datum') or date.today().isoformat()
    if vrsta not in ('klasicna', 'skandinavska'):
        abort(400)
    if not (vrsta == 'skandinavska' and datum == 'test'):
        try:
            datum = date.fromisoformat(datum).isoformat()
        except ValueError:
            abort(400)
    if vrsta == 'skandinavska':
        xml_path = _xml_za_datum_vuskandi(datum)
    else:
        xml_path = _xml_za_datum_krizanke(datum)
    rezultati = []
    napaka = ''
    if xml_path:
        rezultati = _vuskandi_preveri_pomene(xml_path, datum, vrsta)
        for zapis in rezultati:
            zapis['slika'] = None
            if zapis['status'] in ('SAMODEJNO', 'POTRJENO'):
                opis_za_sliko = zapis['opis'] if vrsta == 'klasicna' else zapis['izbrani']
                kljuc_slike = _kljuc_slike_za_namig(zapis['geslo'], opis_za_sliko)
                if kljuc_slike in _nalozi_odstranjene_slike():
                    continue
                if vrsta == 'klasicna':
                    zapis['slika'] = _vuskandi_poisci_sliko(zapis['geslo'], zapis['opis'], zapis['opisi'])
                if not zapis['slika']:
                    zapis['slika'] = _vuskandi_poisci_sliko(zapis['geslo'], zapis['izbrani'], zapis['opisi'])
                if zapis['slika']:
                    if not _povezi_sliko_z_namigom(zapis['geslo'], opis_za_sliko, zapis['slika']):
                        app.logger.warning('Slike ni bilo mogoce povezati: %s', zapis['geslo'])
    else:
        napaka = 'Za izbrano križanko ni datoteke XML.'
    return render_template('admin_preveri_pomene.html', datum=datum, vrsta=vrsta, rezultati=rezultati, napaka=napaka)

@app.post('/admin/dodaj-nov-pomen')
@login_required
def admin_dodaj_nov_pomen():
    from datetime import date
    vrsta = request.form.get('vrsta', '').strip()
    datum = request.form.get('datum', '')
    word_id = request.form.get('word_id', '')
    geslo = request.form.get('geslo', '').strip()
    namig = request.form.get('namig', '')
    opis = request.form.get('novi_opis', '').strip()
    if vrsta not in ('klasicna', 'skandinavska'):
        abort(400)
    if not geslo or not opis:
        abort(400)
    if not (vrsta == 'skandinavska' and datum == 'test'):
        try:
            datum = date.fromisoformat(datum).isoformat()
        except ValueError:
            abort(400)
    if vrsta == 'skandinavska':
        xml_path = _xml_za_datum_vuskandi(datum)
    else:
        xml_path = _xml_za_datum_krizanke(datum)
    if not xml_path:
        abort(404)
    rezultati = _vuskandi_preveri_pomene(xml_path, datum, vrsta)
    zapis = next((x for x in rezultati if x['word_id'] == word_id and x['geslo'] == geslo and (x['opis'] == namig)), None)
    if zapis is None:
        abort(400)
    con = get_conn(readonly=False)
    try:
        con.execute('BEGIN IMMEDIATE')
        for tabela in ('slovar', 'slovar_sortiran'):
            obstaja = con.execute(f'\n                SELECT 1 FROM {tabela}\n                WHERE lower(trim(geslo)) = lower(trim(?))\n                AND lower(trim(opis)) = lower(trim(?))\n                LIMIT 1\n                ', (geslo, opis)).fetchone()
            if not obstaja:
                con.execute(f'INSERT INTO {tabela} (geslo, opis) VALUES (?, ?)', (geslo, opis))
        con.commit()
    except Exception:
        con.rollback()
        app.logger.exception('Napaka pri dodajanju novega pomena')
        raise
    finally:
        con.close()
    kljuc = _vuskandi_kljuc_pomena(datum, zapis, vrsta)
    podatki = _vuskandi_nalozi_pomene()
    podatki[kljuc] = {'vrsta': vrsta, 'datum': datum, 'word_id': word_id, 'geslo': geslo, 'namig': namig, 'opis': opis}
    _vuskandi_shrani_pomene(podatki)
    return redirect(url_for('admin_preveri_pomene', datum=datum, vrsta=vrsta))

@app.post('/admin/spremeni-opis')
@login_required
def admin_spremeni_opis():
    import os
    import shutil
    import uuid
    from spremeni_namig import shrani_spremembo
    if os.environ.get('RENDER') == 'true':
        return ('Spreminjanje opisov je dovoljeno samo lokalno.', 403)
    vrsta = request.form.get('vrsta', '').strip()
    datum = request.form.get('datum', '').strip()
    word_id = request.form.get('word_id', '').strip()
    geslo = request.form.get('geslo', '').strip()
    namig = request.form.get('namig', '').strip()
    opis = request.form.get('opis', '').strip()
    if vrsta not in ('klasicna', 'skandinavska'):
        return ('Neveljavna vrsta krizanke.', 400)
    if not all((datum, word_id, geslo, namig, opis)):
        return ('Manjkajo podatki.', 400)
    from datetime import date
    if not (vrsta == 'skandinavska' and datum == 'test'):
        try:
            if date.fromisoformat(datum).isoformat() != datum:
                raise ValueError()
        except ValueError:
            return ('Neveljaven datum.', 400)
    if vrsta == 'skandinavska':
        xml_path = _xml_za_datum_vuskandi(datum)
        novi_namig = request.form.get('kratki_namig', '').strip()
    else:
        xml_path = _xml_za_datum_krizanke(datum)
        novi_namig = opis
    if not xml_path or not Path(xml_path).exists():
        return ('Krizanka ne obstaja.', 404)
    if not novi_namig:
        return ('Novi namig je prazen.', 400)
    xml_path = Path(xml_path)
    rezultati = _vuskandi_preveri_pomene(xml_path, datum, vrsta)
    zadetki = [x for x in rezultati if str(x['word_id']) == word_id and x['geslo'] == geslo and (x['opis'] == namig)]
    if len(zadetki) != 1:
        return ('Namig se ne ujema. Ponovno odpri krizanko.', 409)
    if opis not in zadetki[0]['opisi']:
        return ('Izbrani opis ni v slovarju.', 400)
    izvorni_opis = opis
    obseg = request.form.get('obseg_popravka', 'krizanka').strip()
    if obseg not in ('krizanka', 'oboje'):
        return ('Neveljaven obseg popravka.', 400)
    urejeni_opis = request.form.get('urejeni_opis', '').strip()
    if urejeni_opis:
        opis = urejeni_opis
    popravi_slovar = obseg == 'oboje' and opis != izvorni_opis
    if popravi_slovar:
        if _kljuc_slike_za_namig(geslo, izvorni_opis) != _kljuc_slike_za_namig(geslo, opis):
            return ('Sprememba slovarskega kljuca zahteva rocni pregled.', 400)
    lokalni_popravek = not popravi_slovar and opis not in zadetki[0]['opisi']
    if vrsta == 'klasicna':
        novi_namig = opis
    podatki = _vuskandi_nalozi_pomene()
    pot_json = _vuskandi_pot_pomenov()
    if popravi_slovar:
        for zapis in podatki.values():
            if not isinstance(zapis, dict):
                return ('Neveljavna evidenca pomenov.', 409)
            if zapis.get('geslo', '').casefold() != geslo.casefold():
                continue
            if izvorni_opis not in (zapis.get('opis'), zapis.get('izvorni_opis')):
                continue
            isti_namig = zapis.get('vrsta', 'klasicna') == vrsta and zapis.get('datum') == datum and (str(zapis.get('word_id')) == word_id)
            if not isti_namig:
                return ('Opis je potrjen tudi v drugi krizanki: ' + str(zapis.get('datum', '')) + '. Potreben je rocni pregled.', 409)
    novi_zapis = {'vrsta': vrsta, 'datum': datum, 'word_id': word_id, 'geslo': geslo, 'namig': novi_namig, 'opis': opis}
    kljuc = _vuskandi_kljuc_pomena(datum, {'word_id': word_id, 'geslo': geslo, 'opis': novi_namig}, vrsta)
    if lokalni_popravek:
        novi_zapis['lokalni_popravek'] = True
        novi_zapis['izvorni_opis'] = izvorni_opis
    podatki[kljuc] = novi_zapis
    from evidenca_namigov import nalozi_evidenco, shrani_evidenco, kljuc_namiga
    from spremeni_namig import pripravi_spremembo
    pot_evidence = pot_json.parent / 'spremenjeni_namigi.json'
    try:
        evidenca = nalozi_evidenco(pot_evidence)
        pripravi_spremembo(xml_path, word_id, namig, novi_namig)
        ek = kljuc_namiga(vrsta, datum, word_id)
        prejsnji = evidenca.get(ek)
        if prejsnji is not None:
            if prejsnji['geslo'] != geslo or prejsnji['novi_namig'] != namig:
                return ('Namig se ne ujema z evidenco. Potreben je rocni pregled.', 409)
        evidenca[ek] = {'vrsta': vrsta, 'datum': datum, 'word_id': word_id, 'geslo': geslo, 'stari_namig': prejsnji['stari_namig'] if prejsnji is not None else namig, 'novi_namig': novi_namig, 'opis': opis}
    except Exception:
        app.logger.exception('Napaka pri preverjanju evidence')
        return ('Preverjanje evidence ni uspelo.', 500)
    kopiji = None
    varnostne = {}
    poskuseni_zapisi = []
    con_popravek = None
    try:
        if popravi_slovar:
            from uredi_slovarski_opis import zacni_popravek
            con_popravek = get_conn(readonly=False)
            zacni_popravek(con_popravek, geslo, izvorni_opis, opis)
        for pot in (pot_json, pot_evidence):
            if pot.exists():
                bak = pot.with_name(pot.name + '.BAK_OPIS_' + uuid.uuid4().hex)
                shutil.copy2(pot, bak)
                varnostne[pot] = bak
            else:
                varnostne[pot] = None
        if novi_namig != namig:
            kopiji = shrani_spremembo(xml_path, word_id, namig, novi_namig)
        poskuseni_zapisi.append(pot_json)
        _vuskandi_shrani_pomene(podatki)
        poskuseni_zapisi.append(pot_evidence)
        shrani_evidenco(pot_evidence, evidenca)
        if con_popravek is not None:
            con_popravek.commit()
    except Exception:
        app.logger.exception('Napaka pri spreminjanju opisa')
        napake_obnove = []
        if con_popravek is not None:
            try:
                con_popravek.rollback()
            except Exception as e:
                napake_obnove.append(str(e))
        for pot in reversed(poskuseni_zapisi):
            try:
                bak = varnostne[pot]
                if bak is None:
                    pot.unlink(missing_ok=True)
                else:
                    shutil.copy2(bak, pot)
            except Exception as e:
                napake_obnove.append(str(e))
        if kopiji:
            for cilj, bak in ((xml_path, kopiji[0]), (xml_path.with_suffix('.js'), kopiji[1])):
                try:
                    shutil.copy2(bak, cilj)
                except Exception as e:
                    napake_obnove.append(str(e))
        if napake_obnove:
            app.logger.error('Napake obnove: %s', napake_obnove)
            return ('Samodejna obnova ni uspela. Preveri varnostne kopije.', 500)
        return ('Sprememba ni uspela. Preveri dnevnik.', 500)
    finally:
        if con_popravek is not None:
            con_popravek.close()
    return redirect(url_for('admin_preveri_pomene', datum=datum, vrsta=vrsta))

@app.post('/admin/potrdi-pomen')
@login_required
def admin_potrdi_pomen():
    from datetime import date
    from flask import redirect, url_for
    vrsta = request.form.get('vrsta', 'klasicna').strip()
    datum = request.form.get('datum', '')
    word_id = request.form.get('word_id', '')
    geslo = request.form.get('geslo', '')
    namig = request.form.get('namig', '')
    opis = request.form.get('opis', '')
    if vrsta not in ('klasicna', 'skandinavska'):
        abort(400)
    if not (vrsta == 'skandinavska' and datum == 'test'):
        try:
            datum = date.fromisoformat(datum).isoformat()
        except ValueError:
            abort(400)
    if vrsta == 'skandinavska':
        xml_path = _xml_za_datum_vuskandi(datum)
    else:
        xml_path = _xml_za_datum_krizanke(datum)
    if not xml_path:
        abort(404)
    rezultati = _vuskandi_preveri_pomene(xml_path, datum, vrsta)
    for x in rezultati:
        if x['word_id'] == word_id and x['geslo'] == geslo and (x['opis'] == namig):
            if opis not in x['opisi']:
                abort(400)
            kljuc = _vuskandi_kljuc_pomena(datum, x, vrsta)
            podatki = _vuskandi_nalozi_pomene()
            podatki[kljuc] = {'vrsta': vrsta, 'datum': datum, 'word_id': word_id, 'geslo': geslo, 'namig': namig, 'opis': opis}
            _vuskandi_shrani_pomene(podatki)
            return redirect(url_for('admin_preveri_pomene', datum=datum, vrsta=vrsta))
    abort(400)

@app.get('/vuskandi/navodila')
def vuskandi_navodila():
    return render_template('vuskandi_navodila.html')

@app.get('/vuskandi')
def vuskandi():
    d_str = request.args.get('d', '').strip()
    if d_str == 'test':
        stem = 'test'
        mesec = '2026-11'
        d = None
    else:
        try:
            d = date.fromisoformat(d_str) if d_str else _vuskandi_danes()
        except ValueError:
            abort(400, 'Neveljaven datum')
        stem = f'VUSkandi {d.isoformat()}'
        mesec = d.strftime('%Y-%m')
    folder = Path(app.static_folder) / 'VUSkandi' / mesec
    js_path = folder / f'{stem}.js'
    xml_path = folder / f'{stem}.xml'
    if not js_path.is_file() or not xml_path.is_file():
        abort(404, 'Skandinavska krizanka se ni pripravljena.')
    js_url = url_for('static', filename=f'VUSkandi/{mesec}/{stem}.js')
    return render_template('vuskandi_skandinavska.html', datum=d, js_url=js_url)

def image_url_from_legacy_map(geslo):
    """Poišče sliko po geslu v starem zemljevidu, če ima geslo en sam zapis."""
    geslo = (geslo or '').strip().upper()
    if not geslo:
        return ''
    with get_conn(readonly=True) as con:
        count = con.execute('SELECT COUNT(*) FROM slovar WHERE geslo = ? COLLATE NOCASE', (geslo,)).fetchone()[0]
    if count != 1:
        return ''
    map_path = Path(__file__).resolve().parent / 'data' / 'image_map.json'
    try:
        with map_path.open('r', encoding='utf-8-sig') as f:
            image_map = json.load(f)
    except (OSError, ValueError, TypeError):
        return ''
    filename = image_map.get(geslo, '')
    if not filename or Path(filename).name != filename:
        return ''
    image_path = Path(app.static_folder) / 'Images' / filename
    if image_path.is_file():
        return f'/static/Images/{filename}'
    return ''

def _old_vus_db_path():
    """Stara lokalna baza VUS za legacy iskanje po starih opisih."""
    default = 'C:\\Users\\bormi\\Documents\\vus-flask2\\var\\data\\VUS.db'
    return Path((os.getenv('VUS_OLD_DB_PATH') or default).strip())

def _new_images_directory():
    """Glavna mapa slik novega VUS-a."""
    return Path(app.static_folder) / 'Images'

def _image_search_directories():
    """
    Vrstni red je pomemben:
      1. novi VUS
      2. stari VUS
    """
    directories = []
    new_dir = _new_images_directory()
    old_dir = _old_images_directory()
    directories.append(('novi VUS', new_dir, '/static/Images/'))
    if old_dir.exists() and old_dir != new_dir:
        directories.append(('stari VUS', old_dir, '/images-old/'))
    return directories

def _image_slug(text):
    """Naredi varen slug za ime slike."""
    import unicodedata
    import re
    text = (text or '').strip()
    if not text:
        return ''
    text = unicodedata.normalize('NFD', text)
    text = ''.join((ch for ch in text if not unicodedata.combining(ch)))
    text = text.lower()
    text = re.sub('[^a-z0-9]+', '_', text)
    text = re.sub('_+', '_', text).strip('_')
    return text

def _image_base_from_answer(geslo, dodatno=''):
    """
    Novo ime slike temelji na GESLU.

    Primeri:
      LEWIS              -> lewis
      LEWIS + slikar     -> lewis_slikar
      LEWIS + John       -> lewis_john
      LEWIS + 1936       -> lewis_1936
    """
    geslo_slug = _image_slug(geslo)
    dodatno_slug = _image_slug(dodatno)
    if geslo_slug and dodatno_slug:
        return f'{geslo_slug}_{dodatno_slug}'
    return geslo_slug

def _find_filename_in_directory(directory, base, max_dupes=20):
    """
    Poišče base z vsemi dovoljenimi končnicami.

    Preveri tudi Windows duplikate:
      ime.jpg
      ime (1).jpg
      ime (2).png
      ...
    """
    if not directory.is_dir() or not base:
        return None
    for ext in IMAGE_EXTS:
        path = directory / f'{base}{ext}'
        if path.is_file():
            return path.name
    for number in range(1, max_dupes + 1):
        for ext in IMAGE_EXTS:
            path = directory / f'{base} ({number}){ext}'
            if path.is_file():
                return path.name
    return None

def _find_new_style_image(geslo, dodatno=''):
    """
    Primarno iskanje po novem sistemu:
        GESLO + DODATNO

    Vedno najprej novi VUS, nato stari VUS.
    """
    base = _image_base_from_answer(geslo, dodatno)
    if not base:
        return None
    for source, directory, prefix in _image_search_directories():
        filename = _find_filename_in_directory(directory, base)
        if filename:
            return {'exists': True, 'filename': filename, 'preview_url': prefix + filename, 'source': source, 'match_type': 'geslo'}
    return None

def _descriptions_for_answer(db_path, geslo, opis_filter=''):
    """
    Vrne opise za geslo iz baze.

    Uporablja se samo za:
      - prikaz zapisov
      - legacy fallback starih slik
    """
    if not db_path.is_file() or not geslo:
        return []
    try:
        with sqlite3.connect(f'file:{db_path.resolve().as_posix()}?mode=ro', uri=True) as con:
            sql = '\n                SELECT DISTINCT opis\n                FROM slovar\n                WHERE geslo = ? COLLATE NOCASE\n            '
            params = [geslo]
            if opis_filter:
                sql += ' AND opis LIKE ? COLLATE NOCASE'
                params.append(f'%{opis_filter}%')
            sql += ' ORDER BY opis COLLATE NOCASE LIMIT 100'
            return [row[0] for row in con.execute(sql, params).fetchall() if row[0]]
    except (sqlite3.Error, OSError) as exc:
        print('[VUS][WARN] Baze za slike ne morem prebrati:', exc)
        return []

def _find_legacy_image(geslo, descriptions):
    """
    Fallback za stare slike, ki so bile poimenovane po OPISU
    oziroma OPISU + GESLU.

    To omogoča, da obstoječih slik ni treba takoj preimenovati.
    """
    bases = []
    for opis in descriptions or []:
        if not opis:
            continue
        try:
            filename = make_image_filename_from_opis(opis, geslo)
            bases.append(os.path.splitext(filename)[0])
        except Exception:
            pass
        try:
            filename = make_image_filename_from_opis(opis, '')
            bases.append(os.path.splitext(filename)[0])
        except Exception:
            pass
    bases = list(dict.fromkeys(bases))
    for base in bases:
        for source, directory, prefix in _image_search_directories():
            filename = _find_filename_in_directory(directory, base)
            if filename:
                return {'exists': True, 'filename': filename, 'preview_url': prefix + filename, 'source': source, 'match_type': 'stari opis'}
    return None

def _shrani_sliko_v_kos(filename):
    import shutil
    from uuid import uuid4
    if not filename or Path(filename).name != filename:
        return False
    vir = _new_images_directory() / filename
    if not vir.is_file():
        return False
    kos = CLUE_IMAGE_MAP_FILE.parent / 'KOS_SLIK'
    try:
        kos.mkdir(parents=True, exist_ok=True)
        cilj = kos / filename
        if cilj.exists():
            cilj = kos / (vir.stem + '_' + uuid4().hex[:12] + vir.suffix)
        shutil.copy2(vir, cilj)
        return True
    except OSError:
        app.logger.exception('Napaka pri shranjevanju slike v kos.')
        return False

def _slika_ima_druge_povezave(filename):
    if not filename or Path(filename).name != filename:
        return True
    ime = filename.casefold()
    for ime_mape in ('clue_image_map.json', 'image_map.json'):
        pot = CLUE_IMAGE_MAP_FILE.parent / ime_mape
        if not pot.is_file():
            return True
        try:
            with pot.open('r', encoding='utf-8-sig') as f:
                povezave = json.load(f)
            if not isinstance(povezave, dict):
                return True
            for vrednost in povezave.values():
                if not isinstance(vrednost, str):
                    return True
                if vrednost.casefold() == ime:
                    return True
        except (OSError, ValueError, TypeError):
            return True
    return False

def _nalozi_odstranjene_slike():
    pot = CLUE_IMAGE_MAP_FILE.parent / 'removed_clue_images.json'
    if not pot.exists():
        return {}
    with pot.open('r', encoding='utf-8-sig') as f:
        podatki = json.load(f)
    if not isinstance(podatki, dict):
        raise ValueError('Neveljavna evidenca odstranjenih slik.')
    return podatki

def _shrani_odstranjene_slike(podatki):
    pot = CLUE_IMAGE_MAP_FILE.parent / 'removed_clue_images.json'
    pot.parent.mkdir(parents=True, exist_ok=True)
    zacasna = pot.with_suffix('.tmp')
    with zacasna.open('w', encoding='utf-8') as f:
        json.dump(podatki, f, ensure_ascii=False, indent=2, sort_keys=True)
    zacasna.replace(pot)

def _shrani_mapo_slik_za_namige(mapa_slik):
    CLUE_IMAGE_MAP_FILE.parent.mkdir(parents=True, exist_ok=True)
    zacasna_datoteka = CLUE_IMAGE_MAP_FILE.with_suffix('.tmp')
    with zacasna_datoteka.open('w', encoding='utf-8') as datoteka:
        json.dump(mapa_slik, datoteka, ensure_ascii=False, indent=2, sort_keys=True)
    zacasna_datoteka.replace(CLUE_IMAGE_MAP_FILE)

@app.post('/api/izberi_sliko_za_opis')
@login_required
def api_izberi_sliko_za_opis():
    """
    Izbrano sliko poveže s točnim geslom in opisom.
    Sliko iz starega VUS-a po potrebi najprej prekopira v novi VUS.
    """
    data = request.get_json(silent=True) or {}
    geslo = (data.get('geslo') or '').strip()
    opis = (data.get('opis') or '').strip()
    filename = (data.get('filename') or '').strip()
    source = (data.get('source') or '').strip()
    if not geslo or not opis:
        return (jsonify(ok=False, error='Manjka geslo ali opis.'), 400)
    if not filename or Path(filename).name != filename:
        return (jsonify(ok=False, error='Neveljavno ime slike.'), 400)
    if Path(filename).suffix.lower() not in IMAGE_EXTS:
        return (jsonify(ok=False, error='Datoteka ni podprta slika.'), 400)
    nova_mapa = _new_images_directory()
    nova_mapa.mkdir(parents=True, exist_ok=True)
    cilj = nova_mapa / filename
    if source == 'stari VUS':
        izvor = _old_images_directory() / filename
        if not izvor.is_file():
            return (jsonify(ok=False, error='Slike v starem VUS-u ne najdem.'), 404)
        if not cilj.exists():
            shutil.copy2(izvor, cilj)
    elif source == 'novi VUS':
        if not cilj.is_file():
            return (jsonify(ok=False, error='Slike v novem VUS-u ne najdem.'), 404)
    else:
        return (jsonify(ok=False, error='Neznan vir slike.'), 400)
    mapa_slik = _nalozi_mapo_slik_za_namige()
    kljuc = _kljuc_slike_za_namig(geslo, opis)
    mapa_slik[kljuc] = filename
    _shrani_mapo_slik_za_namige(mapa_slik)
    print('POVEZANA SLIKA:', geslo, '->', filename)
    return jsonify(ok=True, filename=filename, message='Slika je izbrana in povezana z opisom.')

@app.get('/slike_krizanke')
@login_required
def slike_krizanke():
    return render_template('slike_krizanke.html')

def _xml_za_datum_krizanke(date_str):
    try:
        datum = datetime.strptime(date_str, '%Y-%m-%d').date()
    except ValueError:
        return None
    mesec = datum.strftime('%Y-%m')
    ime = f'{date_str}.xml'
    novi_xml = Path(app.static_folder) / 'Krizanke' / 'CrosswordCompilerApp' / mesec / ime
    if novi_xml.is_file():
        return novi_xml
    stari_xml = _old_images_directory().parent / 'Krizanke' / 'CrosswordCompilerApp' / mesec / ime
    if stari_xml.is_file():
        return stari_xml
    return None

def _xml_za_datum_vuskandi(datum):
    from datetime import date
    if datum == 'test':
        pot = Path(app.static_folder) / 'VUSkandi' / '2026-11' / f'{datum}.xml'
        return pot if pot.is_file() else None
    try:
        d = date.fromisoformat(datum)
    except ValueError:
        return None
    pot = Path(app.static_folder) / 'VUSkandi' / d.strftime('%Y-%m') / f'VUSkandi {d.isoformat()}.xml'
    return pot if pot.is_file() else None

def _vuskandi_pot_pomenov():
    import os
    if os.environ.get('RENDER') == 'true':
        return Path('/var/data/vuskandi_pomeni.json')
    return Path(__file__).resolve().parent / 'data' / 'vuskandi_pomeni.json'


def _vuskandi_nalozi_pomene():
    import json

    objava = (
        Path(__file__).resolve().parent
        / "data" / "vuskandi_pomeni_objava.json"
    )

    trajna = _vuskandi_pot_pomenov()
    podatki = {}

    for pot in (objava, trajna):
        if not pot.exists():
            continue

        with pot.open("r", encoding="utf-8-sig") as f:
            zapis = json.load(f)

        if not isinstance(zapis, dict):
            raise ValueError(f"Neveljavne potrditve: {pot}")

        podatki.update(zapis)

    return podatki


def _vuskandi_shrani_pomene(podatki):
    import json
    import os
    import tempfile
    pot = _vuskandi_pot_pomenov()

    if os.environ.get("RENDER") == "true":
        objava = (
            Path(__file__).resolve().parent
            / "data" / "vuskandi_pomeni_objava.json"
        )

        def preberi(p):
            if not p.exists():
                return {}
            with p.open("r", encoding="utf-8-sig") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError(f"Neveljavne potrditve: {p}")
            return data

        objavljeni = preberi(objava)
        obstojeci = preberi(pot)

        podatki = {
            k: v for k, v in podatki.items()
            if k in obstojeci
            or k not in objavljeni
            or v != objavljeni[k]
        }

    pot.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=pot.parent, delete=False) as f:
        zacasna = Path(f.name)
        try:
            json.dump(podatki, f, ensure_ascii=False, indent=2)
        except Exception:
            f.close()
            zacasna.unlink(missing_ok=True)
            raise
    try:
        os.replace(zacasna, pot)
    finally:
        zacasna.unlink(missing_ok=True)

def _vuskandi_kljuc_pomena(datum, namig, vrsta='klasicna'):
    import json
    import hashlib
    podatki = [datum, namig['word_id'], namig['geslo'], namig['opis']]
    if vrsta == 'skandinavska':
        podatki.insert(0, 'VUSKANDI')
    vsebina = json.dumps(podatki, ensure_ascii=False)
    return hashlib.sha256(vsebina.encode('utf-8')).hexdigest()

def _vuskandi_preberi_namige(xml_path):
    import xml.etree.ElementTree as ET
    import re
    root = ET.parse(xml_path).getroot()
    solutions = {}
    namigi = []
    celice = {}
    for elem in root.iter():
        if elem.tag.split('}')[-1] == 'cell':
            x = elem.get('x', '')
            y = elem.get('y', '')
            crka = (elem.get('solution') or '').strip()
            if x.isdigit() and y.isdigit() and crka:
                celice[int(x), int(y)] = crka

    def koordinate(vrednost):
        if not re.fullmatch('\\d+(?:-\\d+)?', vrednost):
            return []
        deli = vrednost.split('-')
        prvi = int(deli[0])
        zadnji = int(deli[-1])
        korak = 1 if zadnji >= prvi else -1
        return list(range(prvi, zadnji + korak, korak))
    for elem in root.iter():
        if elem.tag.split('}')[-1] == 'word':
            word_id = (elem.get('id') or '').strip()
            geslo = (elem.get('solution') or '').strip()
            if not geslo:
                xs = koordinate(elem.get('x', ''))
                ys = koordinate(elem.get('y', ''))
                if xs and ys and (len(xs) == 1 or len(ys) == 1):
                    crke = [celice.get((x, y), '') for y in ys for x in xs]
                    if crke and all(crke):
                        geslo = ''.join(crke)
            if word_id and geslo:
                solutions[word_id] = geslo
    for elem in root.iter():
        if elem.tag.split('}')[-1] != 'clue':
            continue
        word_id = (elem.get('word') or '').strip()
        opis = ''.join(elem.itertext()).strip()
        geslo = solutions.get(word_id, '')
        if word_id and opis and geslo:
            namigi.append({'word_id': word_id, 'geslo': geslo, 'opis': opis})
    return namigi

def _vuskandi_preveri_pomene(xml_path, datum=None, vrsta='klasicna'):
    import re

    def norm(text):
        text = text.replace('\\n', ' ')
        text = text.replace('\\r', ' ')
        return re.sub('[\\W_]+', '', text.casefold())
    namigi = _vuskandi_preberi_namige(xml_path)
    rezultati = []
    potrditve = _vuskandi_nalozi_pomene() if datum else {}
    con = get_conn(readonly=True)
    try:
        for namig in namigi:
            rows = con.execute('\n                SELECT DISTINCT opis\n                FROM slovar_sortiran\n                WHERE geslo = ? COLLATE NOCASE\n            ', (namig['geslo'],)).fetchall()
            opisi = [r[0].strip() for r in rows if r[0] and r[0].strip()]
            iskani = norm(namig['opis'])
            zadetki = [opis for opis in opisi if iskani and norm(opis) == iskani]
            if not zadetki:
                zadetki = [opis for opis in opisi if iskani and norm(opis).startswith(iskani)]
            enolicni = {}
            for opis in zadetki:
                kljuc = norm(opis)
                if kljuc not in enolicni or opis == namig['opis']:
                    enolicni[kljuc] = opis
            zadetki = list(enolicni.values())
            if len(zadetki) == 1:
                status = 'SAMODEJNO'
                izbrani = zadetki[0]
            elif opisi:
                status = 'PREVERI'
                izbrani = ''
            else:
                status = 'MANJKA'
                izbrani = ''
            if datum:
                kljuc = _vuskandi_kljuc_pomena(datum, namig, vrsta)
                potrditev = potrditve.get(kljuc)
                if isinstance(potrditev, dict):
                    potrjeni_opis = potrditev.get('opis')
                    lokalni_popravek = potrditev.get('lokalni_popravek') is True and potrditev.get('vrsta') == vrsta and (potrditev.get('datum') == datum) and (str(potrditev.get('word_id')) == str(namig['word_id'])) and (potrditev.get('geslo') == namig['geslo']) and (potrditev.get('namig') == namig['opis']) and (potrditev.get('izvorni_opis') in opisi) and isinstance(potrjeni_opis, str) and bool(potrjeni_opis.strip())
                    if potrjeni_opis in opisi or lokalni_popravek:
                        status = 'POTRJENO'
                        izbrani = potrjeni_opis
            rezultati.append({**namig, 'status': status, 'izbrani': izbrani, 'opisi': opisi, 'izvorni_opis': potrditev.get('izvorni_opis') if datum and isinstance(potrditev, dict) and (potrditev.get('lokalni_popravek') is True) and (izbrani == potrditev.get('opis')) and (status == 'POTRJENO') else izbrani})
    finally:
        con.close()
    return rezultati

def _viri_za_ime_slike(filename):
    """
    Za ime slike vrne najprej novi, nato stari VUS.
    """
    for source, directory, prefix in _image_search_directories():
        path = directory / filename
        if path.is_file():
            return {'filename': filename, 'source': source, 'preview_url': prefix + filename}
    return None

@app.post('/api/slike_za_krizanko')
@login_required
def api_slike_za_krizanko():
    data = request.get_json(silent=True) or {}
    date_str = (data.get('date') or '').strip()
    xml_path = _xml_za_datum_krizanke(date_str)
    if xml_path is None:
        return (jsonify(ok=False, error='XML križanke za ta datum ne obstaja.'), 404)
    try:
        from prenesi_krizanko import extract_texts_from_xml, find_candidates_by_answer, find_candidates_by_old_descriptions, find_candidates_by_description_words
        pairs = extract_texts_from_xml(xml_path)
    except Exception as exc:
        return (jsonify(ok=False, error=f'XML križanke ne morem prebrati: {exc}'), 500)
    mapa_slik = _nalozi_mapo_slik_za_namige()
    namigi = []
    for opis, dodatno, geslo in sorted(pairs, key=lambda item: (item[2].casefold(), item[0].casefold())):
        kljuc = _kljuc_slike_za_namig(geslo, opis)
        povezana = mapa_slik.get(kljuc, '')
        imena = []
        if povezana:
            imena.append(povezana)
        if not povezana:
            for filename in find_candidates_by_answer(geslo):
                if len(geslo.strip()) <= 3:
                    import re
                    from unidecode import unidecode
                    opis_besede = {x.lower() for x in re.findall('[a-zA-Z]{4,}', unidecode(opis))}
                    ime_besede = {x.lower() for x in re.findall('[a-zA-Z]{4,}', unidecode(filename))}
                    if not opis_besede.intersection(ime_besede):
                        continue
                if filename not in imena:
                    imena.append(filename)
            for filename in find_candidates_by_old_descriptions(geslo):
                if filename not in imena:
                    imena.append(filename)
            for filename in find_candidates_by_description_words(opis):
                if filename not in imena:
                    imena.append(filename)
        kandidati = []
        for filename in imena:
            podatek = _viri_za_ime_slike(filename)
            if podatek:
                kandidati.append(podatek)
        namigi.append({'geslo': geslo, 'opis': opis, 'dodatno': dodatno, 'povezana_slika': povezana, 'kandidati': kandidati})
    return jsonify(ok=True, date=date_str, count=len(namigi), clues=namigi)

@app.post('/api/odstrani_sliko_za_opis')
@login_required
def api_odstrani_sliko_za_opis():
    data = request.get_json(silent=True) or {}
    geslo = (data.get('geslo') or '').strip()
    opis = (data.get('opis') or '').strip()
    if not geslo or not opis:
        return (jsonify(ok=False, error='Manjka geslo ali opis.'), 400)
    mapa_slik = _nalozi_mapo_slik_za_namige()
    kljuc = _kljuc_slike_za_namig(geslo, opis)
    odstranjene = _nalozi_odstranjene_slike()
    staro_ime = mapa_slik.get(kljuc, '')
    if staro_ime:
        _shrani_sliko_v_kos(staro_ime)
    odstranjene[kljuc] = staro_ime
    _shrani_odstranjene_slike(odstranjene)
    if kljuc in mapa_slik:
        del mapa_slik[kljuc]
        _shrani_mapo_slik_za_namige(mapa_slik)
    return jsonify(ok=True)

def _ime_za_novo_sliko(geslo, opis, extension):
    mapa = _new_images_directory()
    mapa.mkdir(parents=True, exist_ok=True)
    osnova = _image_slug(geslo) or 'slika'
    kandidat = f'{osnova}{extension}'
    if not (mapa / kandidat).exists():
        return kandidat
    dodatek = _image_slug(opis)[:60] or 'slika'
    osnova = f'{osnova}_{dodatek}'
    kandidat = f'{osnova}{extension}'
    stevilka = 2
    while (mapa / kandidat).exists():
        kandidat = f'{osnova}_{stevilka}{extension}'
        stevilka += 1
    return kandidat

@app.post('/api/nalozi_in_povezi_sliko')
@login_required
def api_nalozi_in_povezi_sliko():
    file = request.files.get('file')
    geslo = (request.form.get('geslo') or '').strip()
    opis = (request.form.get('opis') or '').strip()
    if not file or not file.filename:
        return (jsonify(ok=False, error='Izberi datoteko slike.'), 400)
    if not geslo or not opis:
        return (jsonify(ok=False, error='Manjka geslo ali opis.'), 400)
    extension = Path(file.filename).suffix.lower()
    if extension not in IMAGE_EXTS:
        return (jsonify(ok=False, error='Dovoljene so slike JPG, JPEG, PNG in WEBP.'), 400)
    filename = _ime_za_novo_sliko(geslo, opis, extension)
    cilj = _new_images_directory() / filename
    file.save(cilj)
    mapa_slik = _nalozi_mapo_slik_za_namige()
    kljuc = _kljuc_slike_za_namig(geslo, opis)
    staro_ime = mapa_slik.get(kljuc, '')
    if staro_ime and staro_ime != filename:
        _shrani_sliko_v_kos(staro_ime)
    mapa_slik[kljuc] = filename
    _shrani_mapo_slik_za_namige(mapa_slik)
    odstranjene = _nalozi_odstranjene_slike()
    if kljuc in odstranjene:
        del odstranjene[kljuc]
        _shrani_odstranjene_slike(odstranjene)
    print('NALOŽENA IN POVEZANA SLIKA:', filename)
    return jsonify(ok=True, filename=filename)


from zoneinfo import ZoneInfo

def _vuskandi_danes():
    return datetime.now(ZoneInfo("Europe/Ljubljana")).date()

@app.before_request
def _vuskandi_casovno_varovalo():
    if os.environ.get("RENDER") != "true":
        return None

    pot = request.path.casefold()
    stran = pot == "/vuskandi" or pot.startswith("/vuskandi/")
    datoteka = pot.startswith("/static/vuskandi/")

    if not (stran or datoteka):
        return None

    danes = _vuskandi_danes()

    if danes < date(2027, 1, 1):
        if pot.rstrip("/") == "/vuskandi":
            return render_template("vuskandi_napoved.html")
        abort(404)

    return None

if __name__ == '__main__':
    os.environ.pop('WERKZEUG_SERVER_FD', None)
    os.environ.pop('WERKZEUG_RUN_MAIN', None)
    app.run(host='127.0.0.1', port=5000, debug=False, use_reloader=False)
