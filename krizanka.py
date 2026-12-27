from pathlib import Path
import xml.etree.ElementTree as ET
import json
import re
import unicodedata

# Namespace za <rectangular-puzzle> v Crossword Compiler XML
NS_RP = {"rp": "http://crossword.info/xml/rectangular-puzzle"}
CLUE_IMAGE_MAP_FILE = (
    Path(__file__).resolve().parent / "data" / "clue_image_map.json"
)


def _normaliziraj_kljuc(vrednost):
    besedilo = " ".join(str(vrednost or "").split())
    besedilo = unicodedata.normalize("NFD", besedilo)
    besedilo = "".join(
        znak for znak in besedilo
        if not unicodedata.combining(znak)
    )
    besedilo = besedilo.lower()
    return re.sub(r"[^a-z0-9]+", "_", besedilo).strip("_")


def _kljuc_slike(geslo, opis):
    geslo_kljuc = _normaliziraj_kljuc(geslo)
    return f"{geslo_kljuc}|{_normaliziraj_kljuc(opis)}"


def _nalozi_mapo_slik():
    try:
        with CLUE_IMAGE_MAP_FILE.open("r", encoding="utf-8") as datoteka:
            return json.load(datoteka)
    except (OSError, ValueError, TypeError):
        return {}


def _slika_za_namig(mapa_slik, geslo, opis):
    kljuc = _kljuc_slike(geslo, opis)

    pot = CLUE_IMAGE_MAP_FILE.parent / "removed_clue_images.json"

    if pot.is_file():
        with pot.open("r", encoding="utf-8-sig") as f:
            odstranjene = json.load(f)

        geslo_k, opis_k = kljuc.split("|", 1)
        enotni_kljuc = geslo_k.replace("_", "") + "|" + opis_k

        if kljuc in odstranjene or enotni_kljuc in odstranjene:
            return "__ODSTRANJENA__"

    geslo_k, opis_k = kljuc.split("|", 1)
    enotni_kljuc = geslo_k.replace("_", "") + "|" + opis_k
    ime = mapa_slik.get(enotni_kljuc) or mapa_slik.get(kljuc, "")

    if not ime:
        geslo_kljuc, opis_kljuc = kljuc.split("|", 1)
        kandidati = {
            vrednost
            for k, vrednost in mapa_slik.items()
            if "|" in k
            and k.split("|", 1)[1] == opis_kljuc
            and k.split("|", 1)[0].replace("_", "") == geslo_kljuc.replace("_", "")
        }
        if len(kandidati) == 1:
            ime = kandidati.pop()

    if not ime or Path(ime).name != ime:
        return ""

    return f"/static/Images/{ime}"


def pridobi_podatke_as_dict(xml_path):
    """
    Interna pomožna funkcija: prebere XML in vrne (width, height, crna_polja, sol_by_xy, numbers_xy, gesla_opisi)
    brez dodatne logike. Na koncu jo ovijemo v lepši slovar.
    """
    xml_path = Path(xml_path)
    try:
        tree = ET.parse(xml_path)
    except Exception as e:
        print("[KRIZANKA] Ne morem prebrati XML:", e)
        return 0, 0, [], {}, {}, []

    root = tree.getroot()
    mapa_slik = _nalozi_mapo_slik()

    # poiščemo <rectangular-puzzle>
    rp = root.find(".//rp:rectangular-puzzle", NS_RP)
    if rp is None and root.tag.endswith("rectangular-puzzle"):
        rp = root
    if rp is None:
        print("[KRIZANKA] Ni <rectangular-puzzle> v XML")
        return 0, 0, [], {}, {}, []

    # ===== GRID =====
    grid = rp.find(".//rp:grid", NS_RP)
    if grid is None:
        print("[KRIZANKA] Ni <grid> v XML")
        return 0, 0, [], {}, {}, []

    width = int(grid.get("width", "0") or "0")
    height = int(grid.get("height", "0") or "0")

    crna_polja = []
    sol_by_xy = {}
    numbers_xy = {}
    black_set = set()

    for cell in grid.findall("rp:cell", NS_RP):
        xs = cell.get("x")
        ys = cell.get("y")
        if xs is None or ys is None:
            continue
        try:
            x = int(xs) - 1
            y = int(ys) - 1
        except ValueError:
            continue
        if x < 0 or y < 0:
            continue

        if cell.get("type") == "block":
            crna_polja.append([x, y])
            black_set.add((x, y))
            continue

        sol = (cell.get("solution") or "").strip()
        if sol:
            sol_by_xy["%d,%d" % (x, y)] = sol.upper()

        num = (cell.get("number") or "").strip()
        if num:
            numbers_xy["%d,%d" % (x, y)] = num

    # ===== CLUES: zgradimo mapo (smer, številka) -> besedilo =====
    clues_by = {}  # key: (direction, number) -> text

    # POZOR: v tvojem XML so <clues> pod <crossword>, zato iščemo rekurzivno
    for clist in rp.findall(".//rp:clues", NS_RP):
        # ugotovimo smer iz <title> (npr. "Across", "Down")
        direction = "across"
        title_el = clist.find("rp:title", NS_RP)
        if title_el is not None:
            t = "".join(title_el.itertext()).strip().lower()
            if "down" in t or "navpi" in t:
                direction = "down"
            else:
                direction = "across"

        for cl in clist.findall("rp:clue", NS_RP):
            num = (cl.get("number") or "").strip()
            if not num:
                continue
            text = "".join(cl.itertext()).strip()
            clues_by[(direction, num)] = text

    # ===== IZ ŠTEVILK V GRIDU IZPELJEMO ZAČETKE BESED (across & down) =====
    gesla_opisi = []
    def geslo_iz_mreze(x0, y0, dx, dy):
        crke = []
        x1, y1 = x0, y0

        while 0 <= x1 < width and 0 <= y1 < height and (x1, y1) not in black_set:
            crka = sol_by_xy.get(f"{x1},{y1}", "")
            if not crka:
                return ""
            crke.append(crka)
            x1 += dx
            y1 += dy

        return "".join(crke)
    for key, num in numbers_xy.items():
        xs, ys = key.split(",")
        x = int(xs)
        y = int(ys)

        # vodoravno: imamo številko in desno ni blok
        if x + 1 < width and (x + 1, y) not in black_set:
            # začetek besede če levo je rob ali blok
            if x == 0 or (x - 1, y) in black_set:
                opis = clues_by.get(("across", num), "")
                if opis:
                    gesla_opisi.append(
                        {
                            "x": x,
                            "y": y,
                            "smer": "across",
                            "stevilka": num,
                            "opis": opis,
                            "geslo": geslo_iz_mreze(x, y, 1, 0),
                            "slika": _slika_za_namig(
                                mapa_slik,
                                geslo_iz_mreze(x, y, 1, 0),
                                opis,
                            ),
                        }
                    )

        # navpično: imamo številko in spodaj ni blok
        if y + 1 < height and (x, y + 1) not in black_set:
            # začetek besede če zgoraj je rob ali blok
            if y == 0 or (x, y - 1) in black_set:
                opis = clues_by.get(("down", num), "")
                if opis:
                    gesla_opisi.append(
                        {
                            "x": x,
                            "y": y,
                            "smer": "down",
                            "stevilka": num,
                            "opis": opis,
                            "geslo": geslo_iz_mreze(x, y, 0, 1),
                            "slika": _slika_za_namig(
                                mapa_slik,
                                geslo_iz_mreze(x, y, 0, 1),
                                opis,
                            ),
                        }
                    )
    return width, height, crna_polja, sol_by_xy, numbers_xy, gesla_opisi


def pridyti_podatke_iz_xml_OLD(xml_path):
    """Stara funkcija – ne uporabljaj, samo za referenco."""
    return pridobi_podatke_as_dict(xml_path)

def pridobi_vecbesedna_locila(xml_path):
    locila = []

    root = ET.parse(xml_path).getroot()

    for word in root.iter():
        if word.tag.split("}")[-1] != "word":
            continue

        deli = (word.get("solution") or "").split()

        if len(deli) < 2:
            continue

        xs = (word.get("x") or "").split("-")
        ys = (word.get("y") or "").split("-")

        try:
            x = int(xs[0]) - 1
            y = int(ys[0]) - 1

            dx = 1 if len(xs) == 2 else 0
            dy = 1 if len(ys) == 2 else 0

            if dx + dy != 1:
                continue

            dolzina = (
                int(xs[-1]) - int(xs[0])
                + int(ys[-1]) - int(ys[0]) + 1
            )

            if sum(len(del_) for del_ in deli) != dolzina:
                continue

        except (ValueError, IndexError):
            continue

        odmik = 0

        for del_ in deli[:-1]:
            odmik += len(del_)

            locila.append({
                "x": x + (odmik - 1) * dx,
                "y": y + (odmik - 1) * dy,
                "rob": "right" if dx else "bottom"
            })

    return locila

def pridobi_podatke_iz_xml(xml_path):
    """
    Glavna funkcija, ki jo kliče app.py.
    Vrne slovar z 'width', 'height', 'crna_polja', 'gesla_opisi', 'sol_by_xy', 'numbers_xy'.
    """
    w, h, crna, sol_map, num_map, gesla = pridobi_podatke_as_dict(xml_path)
    return {
        "width": w,
        "height": h,
        "crna_polja": crna,
        "gesla_opisi": gesla,
        "sol_by_xy": sol_map,
        "numbers_xy": num_map,
        "vecbesedna_locila": pridobi_vecbesedna_locila(xml_path),
    }


