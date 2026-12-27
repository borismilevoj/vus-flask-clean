import json
import os
import tempfile
from pathlib import Path

from spremeni_namig import pripravi_spremembo


def nalozi_evidenco(pot):
    pot = Path(pot)

    if not pot.exists():
        return {}

    podatki = json.loads(
        pot.read_text(encoding="utf-8-sig")
    )

    if not isinstance(podatki, dict):
        raise ValueError("Neveljavna evidenca namigov.")

    return podatki


def shrani_evidenco(pot, podatki):
    pot = Path(pot)
    pot.parent.mkdir(parents=True, exist_ok=True)

    zacasna = None

    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=pot.parent,
            delete=False
        ) as f:
            zacasna = Path(f.name)

            json.dump(
                podatki,
                f,
                ensure_ascii=False,
                indent=2
            )

        os.replace(zacasna, pot)

    finally:
        if zacasna is not None:
            zacasna.unlink(missing_ok=True)


def kljuc_namiga(vrsta, datum, word_id):
    return json.dumps(
        [vrsta, datum, str(word_id)],
        ensure_ascii=False,
        separators=(",", ":")
    )


def preveri_namige(root, datumi, vrsta):
    root = Path(root)
    datumi = set(str(d) for d in datumi)

    evidenca = nalozi_evidenco(
        root / "data" / "spremenjeni_namigi.json"
    )

    napake = []

    for zapis in evidenca.values():
        if zapis["vrsta"] != vrsta:
            continue

        datum = zapis["datum"]

        if datum not in datumi:
            continue

        if vrsta == "klasicna":
            xml = (
                root / "static" / "Krizanke"
                / "CrosswordCompilerApp"
                / datum[:7] / f"{datum}.xml"
            )

        elif vrsta == "skandinavska":
            xml = (
                root / "static" / "VUSkandi"
                / datum[:7] / f"VUSkandi {datum}.xml"
            )

        else:
            raise ValueError("Neveljavna vrsta krizanke.")

        try:
            zadetki = [
                x for x in _vuskandi_preberi_namige(xml)
                if str(x["word_id"]) == str(zapis["word_id"])
            ]

            if len(zadetki) != 1:
                raise ValueError(
                    "Identifikator namiga ni enolicen."
                )

            if zadetki[0]["geslo"] != zapis["geslo"]:
                raise ValueError(
                    "Identifikator pripada drugemu geslu."
                )

            namig = zapis["novi_namig"]

            pripravi_spremembo(
                xml,
                zapis["word_id"],
                namig,
                namig
            )

        except Exception as e:
            napake.append(
                f"{vrsta} | {datum} | "
                f"{zapis['geslo']} | {e}"
            )

    return napake

def _vuskandi_preberi_namige(xml_path):
    import xml.etree.ElementTree as ET
    import re

    root = ET.parse(xml_path).getroot()

    solutions = {}
    namigi = []
    celice = {}

    for elem in root.iter():
        if elem.tag.split("}")[-1] == "cell":
            x = elem.get("x", "")
            y = elem.get("y", "")
            crka = (elem.get("solution") or "").strip()

            if x.isdigit() and y.isdigit() and crka:
                celice[(int(x), int(y))] = crka

    def koordinate(vrednost):
        if not re.fullmatch(r"\d+(?:-\d+)?", vrednost):
            return []

        deli = vrednost.split("-")
        prvi = int(deli[0])
        zadnji = int(deli[-1])
        korak = 1 if zadnji >= prvi else -1
        return list(range(prvi, zadnji + korak, korak))

    for elem in root.iter():
        if elem.tag.split("}")[-1] == "word":
            word_id = (elem.get("id") or "").strip()
            geslo = (elem.get("solution") or "").strip()

            if not geslo:
                xs = koordinate(elem.get("x", ""))
                ys = koordinate(elem.get("y", ""))

                if xs and ys and (len(xs) == 1 or len(ys) == 1):
                    crke = [
                        celice.get((x, y), "")
                        for y in ys
                        for x in xs
                    ]

                    if crke and all(crke):
                        geslo = "".join(crke)

            if word_id and geslo:
                solutions[word_id] = geslo

    for elem in root.iter():
        if elem.tag.split("}")[-1] != "clue":
            continue

        word_id = (elem.get("word") or "").strip()
        opis = "".join(elem.itertext()).strip()
        geslo = solutions.get(word_id, "")

        if word_id and opis and geslo:
            namigi.append({
                "word_id": word_id,
                "geslo": geslo,
                "opis": opis,
            })

    return namigi
