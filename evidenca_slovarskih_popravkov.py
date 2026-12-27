"""Evidenca rocnih slovarskih popravkov."""


def evidentiraj_popravek(con, geslo, stari, novi):
    if not con.in_transaction:
        raise RuntimeError("Potrebna je aktivna transakcija.")

    con.execute("""
        CREATE TABLE IF NOT EXISTS slovarski_popravki (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            geslo TEXT NOT NULL,
            stari_opis TEXT NOT NULL,
            novi_opis TEXT NOT NULL,
            datum TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)

    con.execute("""
        INSERT INTO slovarski_popravki
            (geslo, stari_opis, novi_opis)
        VALUES (?, ?, ?)
    """, (geslo, stari, novi))


def preveri_cc_popravke(con, incoming, normalise):
    obstaja = con.execute("""
        SELECT 1 FROM sqlite_master
        WHERE type = 'table'
        AND name = 'slovarski_popravki'
    """).fetchone()

    if not obstaja:
        return

    zahtevani = {}
    prepovedani = {}

    for geslo, stari, novi in con.execute("""
        SELECT geslo, stari_opis, novi_opis
        FROM slovarski_popravki
        ORDER BY id
    """):
        key = normalise(geslo).casefold()
        stari = normalise(stari)
        novi = normalise(novi)

        if stari == novi:
            continue

        zahtevani.setdefault(key, set()).discard(stari)
        zahtevani[key].add(novi)

        prepovedani.setdefault(key, set()).add(stari)
        prepovedani[key].discard(novi)

    napake = []

    for key, opisi in zahtevani.items():
        cc_opisi = incoming.get(key, set())

        for opis in sorted(opisi - cc_opisi):
            napake.append(
                f"{key.upper()}: v CC manjka novi opis: {opis}"
            )

        for opis in sorted(
            prepovedani[key] & cc_opisi
        ):
            napake.append(
                f"{key.upper()}: v CC je se stari opis: {opis}"
            )

    if napake:
        raise ValueError(
            "CC ni usklajen s slovarskimi popravki:\n"
            + "\n".join(napake)
        )