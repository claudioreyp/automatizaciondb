"""Refresh the read-only lookup index from SUNAT's official downloadable RUC directory."""
import argparse
from contextlib import closing
from datetime import date, datetime
from itertools import islice
import os
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory
from urllib.request import urlopen
from zipfile import ZipFile

from app.fiscal.padron import index_path


PUBLICATION = "https://www.sunat.gob.pe/descargaPRR/mrc137_padron_reducido.html"
ARCHIVE = "https://www2.sunat.gob.pe/padron_reducido_ruc.zip"
MAX_DOWNLOAD = 1024 ** 3
MAX_EXPANDED = 4 * 1024 ** 3


def published_date() -> date:
    with urlopen(PUBLICATION, timeout=30) as response:
        page = response.read(128 * 1024)
    match = re.search(rb"Actualizado\s+al\s+(\d{2}/\d{2}/\d{4})", page, re.IGNORECASE)
    if not match or b"www2.sunat.gob.pe/padron_reducido_ruc.zip" not in page:
        raise ValueError("La publicación oficial cambió de formato. Revisa su fecha y enlace.")
    return datetime.strptime(match.group(1).decode("ascii"), "%d/%m/%Y").date()


def download(target: Path):
    with urlopen(ARCHIVE, timeout=90) as response, target.open("wb") as output:
        total = 0
        for chunk in iter(lambda: response.read(1024 ** 2), b""):
            total += len(chunk)
            if total > MAX_DOWNLOAD:
                raise ValueError("El ZIP supera el límite de descarga.")
            output.write(chunk)
        expected = response.headers.get("Content-Length")
        if expected and total != int(expected):
            raise ValueError("Descarga incompleta del padrón.")


def index_archive(archive: Path, publication: date, destination: Path, minimum_rows: int):
    # Build on the same volume so an incomplete file never replaces the last confirmed index.
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="import-", dir=destination.parent) as work:
        staged = Path(work) / "padron.sqlite3"
        with ZipFile(archive) as source, closing(sqlite3.connect(staged)) as index:
            member, = source.infolist()
            if (member.filename.lower() != "padron_reducido_ruc.txt" or member.file_size > MAX_EXPANDED
                    or date(*member.date_time[:3]) != publication):
                raise ValueError("El archivo no corresponde a la publicación esperada.")
            index.execute("PRAGMA journal_mode=OFF")
            index.execute("PRAGMA synchronous=OFF")
            index.execute("CREATE TABLE taxpayer (ruc INTEGER NOT NULL, name TEXT NOT NULL)")
            index.execute("CREATE TABLE source (publication TEXT NOT NULL, row_count INTEGER NOT NULL, skipped INTEGER NOT NULL)")
            skipped = 0
            with source.open(member) as stream:
                header = stream.readline(4096).decode("latin-1").split("|")
                if header[:3] != ["RUC", "NOMBRE O RAZÓN SOCIAL", "ESTADO DEL CONTRIBUYENTE"]:
                    raise ValueError("Las columnas del padrón cambiaron.")

                def taxpayers():
                    nonlocal skipped
                    for raw in stream:
                        # Preserve literal pipes escaped by the source in names or addresses.
                        if raw.count(b"|") == 15:
                            ruc, name, _ = raw.split(b"|", 2)
                        else:
                            fields = re.split(rb"(?<!\\)\|", raw.rstrip(b"\r\n"))
                            if len(fields) != 16:
                                skipped += 1
                                continue
                            ruc, name = fields[0], fields[1].replace(b"\\|", b"|")
                        name = name.strip()
                        if len(ruc) != 11 or not ruc.isdigit() or not name:
                            skipped += 1
                            continue
                        yield int(ruc), name.decode("latin-1")

                rows = taxpayers()
                count = 0
                while batch := list(islice(rows, 20000)):
                    index.executemany("INSERT INTO taxpayer VALUES (?,?)", batch)
                    count += len(batch)
            if count < minimum_rows or skipped > max(10, count // 100000):
                raise ValueError("El padrón tiene registros insuficientes o demasiadas filas ilegibles.")
            index.execute("CREATE INDEX taxpayer_ruc ON taxpayer(ruc)")
            index.execute("INSERT INTO source VALUES (?,?,?)", (publication.isoformat(), count, skipped))
            index.commit()
        os.replace(staged, destination)
    return count, skipped


def refresh(destination: Path):
    publication = published_date()
    if destination.is_file():
        try:
            with closing(sqlite3.connect(destination.resolve().as_uri() + "?mode=ro", uri=True)) as old:
                meta = old.execute("SELECT publication,row_count FROM source").fetchone()
        except sqlite3.DatabaseError:
            meta = None
        if meta and meta[0] >= publication.isoformat():
            print(f"Padrón disponible del {meta[0]} con {meta[1]} registros.")
            return
    with TemporaryDirectory(prefix="download-", dir=destination.parent) as work:
        archive = Path(work) / "padron.zip"
        download(archive)
        count, skipped = index_archive(archive, publication, destination, minimum_rows=1_000_000)
    print(f"Padrón del {publication} instalado con {count} registros. Filas ilegibles omitidas: {skipped}.")


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    destination = index_path()
    destination.parent.mkdir(parents=True, exist_ok=True)
    # Locks are released by the OS on interruption. Readers never take this lock.
    with closing(sqlite3.connect(destination.with_suffix(".refresh.lock"), timeout=1)) as guard:
        try:
            guard.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            raise SystemExit("No se pudo bloquear la actualización del padrón.") from exc
        refresh(destination)


if __name__ == "__main__":
    main()
