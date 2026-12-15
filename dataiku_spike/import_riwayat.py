"""Add the Riwayat exported from Render (Neon) to the Riwayat on Dataiku, from a notebook:

    from dataiku_spike.import_riwayat import main
    main("riwayat_render.db")

The file is a SQLite copy of Render's history (made on the development laptop with
tools/export_riwayat.py), uploaded to the managed folder `riwayat`, beside riwayat.db. Every check
whose id the Dataiku Riwayat lacks is added, as saved on Render (date, file names, Akun, result);
nothing is changed or deleted, so running it again with a newer export adds only what is new.
One way only: Dataiku's own checks never go back to Render.
"""
from pathlib import Path
from typing import Dict, Tuple

from dataiku_spike.setup_env import prepare

FOLDER = "riwayat"
BATCH = 50


def merge(source_path: Path) -> Dict[str, Tuple[int, int]]:
    """Copy into the app's history database every row of `source_path` (a SQLite history file)
    whose id it lacks. Returns {table: (added, already there)}."""
    from sqlalchemy import create_engine, inspect, select

    import check_history

    source = create_engine(f"sqlite:///{Path(source_path).as_posix()}")
    target = check_history._get_engine()
    present = set(inspect(source).get_table_names())
    counts: Dict[str, Tuple[int, int]] = {}
    try:
        for table in (check_history.checks, check_history.translation_checks):
            if table.name not in present:
                counts[table.name] = (0, 0)
                continue
            with target.connect() as conn:
                have = set(conn.execute(select(table.c.id)).scalars())
            with source.connect() as conn:
                ids = list(conn.execute(select(table.c.id)).scalars())
            new_ids = [i for i in ids if i not in have]
            for start in range(0, len(new_ids), BATCH):
                chunk = new_ids[start:start + BATCH]
                with source.connect() as conn:
                    rows = [dict(r._mapping) for r in conn.execute(
                        select(*table.columns).where(table.c.id.in_(chunk)))]
                with target.begin() as conn:
                    conn.execute(table.insert(), rows)
            counts[table.name] = (len(new_ids), len(ids) - len(new_ids))
    finally:
        source.dispose()
    return counts


def main(file_name: str = "riwayat_render.db", folder: str = FOLDER) -> bool:
    prepare(history_folder=folder)
    import check_history
    import dataiku

    if not check_history.database_url().startswith("sqlite"):
        print("[GAGAL] Riwayat Dataiku tidak memakai riwayat.db: hapus HISTORY_DATABASE_URL dari "
              "Local variables, restart kernel, lalu jalankan lagi.")
        return False
    source = Path(dataiku.Folder(folder).get_path()) / file_name
    if not source.is_file():
        print(f"[GAGAL] {file_name} tidak ada di managed folder '{folder}': upload dulu ke sana.")
        return False
    counts = merge(source)
    labels = {"checks": "Pemeriksaan", "translation_checks": "Cek Terjemahan"}
    for name, (added, skipped) in counts.items():
        print(f"[OK] {labels[name]}: {added} ditambahkan, {skipped} sudah ada")
    print("Selesai. Buka tab Riwayat di webapp (refresh halaman) untuk melihatnya.")
    return True
