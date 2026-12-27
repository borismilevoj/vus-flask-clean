def popravi_opis(con, geslo, stari, novi):
    novi = novi.strip()

    if not novi:
        raise ValueError("Novi opis je prazen.")

    if novi == stari:
        raise ValueError("Opis ni spremenjen.")

    zapisi = {}

    for tabela in ("slovar", "slovar_sortiran"):
        vrstice = con.execute(
            f"SELECT id FROM {tabela} "
            "WHERE geslo = ? COLLATE NOCASE AND opis = ?",
            (geslo, stari)
        ).fetchall()

        if len(vrstice) != 1:
            raise ValueError(
                f"Prvotni opis ni enolicen: {tabela}"
            )

        obstaja = con.execute(
            f"SELECT COUNT(*) FROM {tabela} "
            "WHERE geslo = ? COLLATE NOCASE AND opis = ?",
            (geslo, novi)
        ).fetchone()[0]

        if obstaja:
            raise ValueError(
                f"Novi opis ze obstaja: {tabela}"
            )

        zapisi[tabela] = vrstice[0][0]

    con.execute("SAVEPOINT popravek_opisa")

    try:
        for tabela, id_zapisa in zapisi.items():
            cur = con.execute(
                f"UPDATE {tabela} SET opis = ? "
                "WHERE id = ? AND geslo = ? COLLATE NOCASE "
                "AND opis = ?",
                (novi, id_zapisa, geslo, stari)
            )

            if cur.rowcount != 1:
                raise RuntimeError(
                    f"Posodobitev ni uspela: {tabela}"
                )

        con.execute("RELEASE SAVEPOINT popravek_opisa")

    except Exception:
        con.execute("ROLLBACK TO SAVEPOINT popravek_opisa")
        con.execute("RELEASE SAVEPOINT popravek_opisa")
        raise

    return zapisi


def zacni_popravek(con, geslo, stari, novi):
    if con.in_transaction:
        raise RuntimeError("Transakcija je ze aktivna.")

    con.execute("BEGIN IMMEDIATE")

    try:
        from evidenca_slovarskih_popravkov import evidentiraj_popravek

        rezultat = popravi_opis(con, geslo, stari, novi)
        evidentiraj_popravek(con, geslo, stari, novi.strip())
        return rezultat
    except Exception:
        con.rollback()
        raise
