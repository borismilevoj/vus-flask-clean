import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from xml.sax.saxutils import escape


def pripravi_spremembo(xml_path, word_id, stari, novi):
    xml_path = Path(xml_path)
    js_path = xml_path.with_suffix(".js")

    novi = novi.strip()

    if not novi:
        raise ValueError("Novi namig je prazen.")

    xml = xml_path.read_text(encoding="utf-8-sig")
    js = js_path.read_text(encoding="utf-8-sig")

    m = re.fullmatch(
        r'\s*var\s+CrosswordPuzzleData\s*=\s*(".*")\s*;\s*',
        js,
        re.S
    )

    if not m:
        raise ValueError("Neprepoznana struktura JS.")

    js_xml = json.loads(m.group(1))

    if ET.tostring(ET.fromstring(xml)) != ET.tostring(
        ET.fromstring(js_xml)
    ):
        raise ValueError("XML in JS nista usklajena.")

    def spremeni(besedilo):
        root = ET.fromstring(besedilo)

        zadetki = [
            e for e in root.iter()
            if e.tag.split("}")[-1] == "clue"
            and e.get("word") == str(word_id)
        ]

        if len(zadetki) != 1:
            raise ValueError("Namig ni enolicno dolocen.")

        elem = zadetki[0]

        if "".join(elem.itertext()).strip() != stari:
            raise ValueError("Prvotni namig se ne ujema.")

        if len(elem):
            raise ValueError("Namig vsebuje dodatne XML elemente.")

        vzorec = (
            r'(<clue\b[^>]*\bword\s*=\s*["\']'
            + re.escape(str(word_id))
            + r'["\'][^>]*>)(.*?)(</clue>)'
        )

        rezultat, n = re.subn(
            vzorec,
            lambda m: m.group(1) + escape(novi) + m.group(3),
            besedilo,
            flags=re.S
        )

        if n != 1:
            raise ValueError("Zamenjava ni enolicna.")

        elem.text = novi

        if ET.tostring(root) != ET.tostring(
            ET.fromstring(rezultat)
        ):
            raise ValueError("Nepricakovana sprememba XML.")

        return rezultat

    novi_xml = spremeni(xml)
    novi_js_xml = spremeni(js_xml)

    if ET.tostring(ET.fromstring(novi_xml)) != ET.tostring(
        ET.fromstring(novi_js_xml)
    ):
        raise ValueError("Nova XML in JS nista usklajena.")

    novi_js = (
        "var CrosswordPuzzleData = "
        + json.dumps(novi_js_xml, ensure_ascii=False)
        + ";\n"
    )

    return novi_xml, novi_js


def shrani_spremembo(xml_path, word_id, stari, novi):
    import os
    import shutil
    import uuid
    from datetime import datetime

    xml_path = Path(xml_path)
    js_path = xml_path.with_suffix(".js")

    original_xml = xml_path.read_bytes()
    original_js = js_path.read_bytes()

    novi_xml, novi_js = pripravi_spremembo(
        xml_path, word_id, stari, novi
    )

    oznaka = (
        datetime.now().strftime("%Y%m%d_%H%M%S")
        + "_" + uuid.uuid4().hex[:8]
    )

    bak_xml = xml_path.with_name(
        xml_path.name + ".BAK_OPIS_" + oznaka
    )

    bak_js = js_path.with_name(
        js_path.name + ".BAK_OPIS_" + oznaka
    )

    tmp_xml = xml_path.with_name(
        xml_path.name + "." + oznaka + ".tmp"
    )

    tmp_js = js_path.with_name(
        js_path.name + "." + oznaka + ".tmp"
    )

    zapisani = []

    try:
        tmp_xml.write_bytes(novi_xml.encode("utf-8"))
        tmp_js.write_bytes(novi_js.encode("utf-8"))

        if (
            xml_path.read_bytes() != original_xml
            or js_path.read_bytes() != original_js
        ):
            raise ValueError("Datoteki sta bili medtem spremenjeni.")

        shutil.copy2(xml_path, bak_xml)
        shutil.copy2(js_path, bak_js)

        os.replace(tmp_xml, xml_path)
        zapisani.append((xml_path, bak_xml))

        os.replace(tmp_js, js_path)
        zapisani.append((js_path, bak_js))

    except Exception as napaka:
        napake_obnove = []

        for cilj, kopija in reversed(zapisani):
            try:
                shutil.copy2(kopija, cilj)
            except Exception as e:
                napake_obnove.append(str(e))

        if napake_obnove:
            raise RuntimeError(
                "Samodejna obnova ni uspela. "
                "Uporabi varnostni kopiji: "
                + str(bak_xml) + " | " + str(bak_js)
            ) from napaka

        raise

    finally:
        for tmp in (tmp_xml, tmp_js):
            if tmp.exists():
                tmp.unlink()

    return bak_xml, bak_js