"""Add the Riwayat exported from Render (Neon) to the Riwayat on Dataiku, from a notebook:

    from dataiku_spike.import_riwayat import main
    main("riwayat_render.db")

The file is a SQLite copy of Render's history (Riwayat, Ekspor on Render, or
tools/export_riwayat.py on the development laptop), uploaded to the managed folder `riwayat`,
beside riwayat.db. The webapp's own Impor button (main account) does the same without a notebook. Every check
whose id the Dataiku Riwayat lacks is added, as saved on Render (date, file names, Akun, result);
nothing is changed or deleted, so running it again with a newer export adds only what is new.
One way only: Dataiku's own checks never go back to Render.
"""
from pathlib import Path
from typing import Dict, Tuple

from dataiku_spike.setup_env import prepare

FOLDER = "riwayat"


def merge(source_path: Path) -> Dict[str, Tuple[int, int]]:
    """Copy into the app's history every check of `source_path` whose id it lacks
    (check_history.merge_from_sqlite). Returns {table: (added, already there)}."""
    import check_history
    return check_history.merge_from_sqlite(source_path)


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
