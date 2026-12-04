# Menjalankan pemeriksa di Dataiku (spike)

Semua kode ada di repo ini, branch `dataiku`. Di Dataiku hanya ada notebook atau recipe berisi dua
baris yang memanggil fungsi dari folder ini. Perubahan dibuat di repo, lalu di Dataiku cukup
"Update from Git" dan jalankan ulang baris yang sama.

Model: agent Copilot Studio lewat Direct Line (`LLM_PROVIDER=copilot`, sama dengan Render). Cek
grafik mati secara default karena membaca gambar memakai Gemini. Riwayat ditulis ke file SQLite
sementara di server, bukan ke Neon.

## Setup (sekali)

1. **Kode ke project library.** Di project Dataiku: menu Libraries, pilih import dari Git.
   - Repository: `https://github.com/DStaDQAD/Document-Quality-Assurance.git`, branch `dataiku`.
   - Path di repo: root (kosong). Target di library: `python`, supaya `dataiku_spike` dan modul
     aplikasi langsung bisa di-import.
   - Repo private: perlu token GitHub read-only untuk repo ini saja; admin Dataiku mungkin perlu
     membantu menyimpan kredensialnya.
   - Kalau server Dataiku tidak bisa menjangkau GitHub: download ZIP branch `dataiku` dari browser,
     lalu upload isinya ke library `python`.
2. **Code env.** Python 3.11 atau 3.12. Isi "Requested packages" dengan isi `requirements.txt`
   (baris `pytest` boleh dibuang), install, lalu jadikan code env default project ini.
3. **Secret.** Profile, Other credentials (user secrets): tambah `COPILOT_DIRECTLINE_SECRET` berisi
   secret Web channel agent Copilot Studio. Jangan pernah menulis secret di notebook.
4. **Folder dokumen.** Buat managed folder `dokumen_uji`. Upload satu laporan (.docx atau .pdf) dan
   file Excel-nya ke satu subfolder, misalnya `skdu_tw3/`.

## Langkah 1: tes koneksi

Notebook Python baru, code env tadi:

```python
from dataiku_spike.connection_test import main
main()
```

Hasilnya empat baris `[OK]`/`[GAGAL]`. Kalau semua OK, coba sekali dengan
`main(kirim_pesan=True)`: satu pesan pendek ke agent, memakai sedikit kredit Copilot.

## Langkah 2: satu pemeriksaan

```python
from dataiku_spike.run import main
main(folder="dokumen_uji", subfolder="skdu_tw3", publikasi="skdu")
```

- `publikasi`: salah satu dari `uang-beredar`, `uang-primer-m0`, `npi`, `pii`, `cadangan-devisa`,
  `sulni`, `sk`, `spe`, `skdu`, `pmi`, `sbank`, `shpr`, `ppkom`.
- Tanpa `sheets`, semua sheet setiap workbook dipakai. Untuk memilih:
  `sheets={"SEKI_I1.xlsx": ["I.1"]}` atau `sheets=["I.1"]` untuk semua workbook.
- `typo=False` melewati cek typo; `grafik=True` menyalakan cek grafik (butuh Gemini).

Hasil lengkap ada di `hasil/<laporan>_<waktu>.json` dan `.csv` di folder yang sama. Ringkasan
dicetak di bawah sel.

## Setelah ada perubahan

Libraries, Git, Update from Git (atau upload ulang ZIP), lalu restart kernel notebook dan jalankan
ulang sel yang sama.

## Yang dikirim balik kalau gagal

Baris `[GAGAL]` dari tes koneksi, atau baris `GAGAL ...` beserta enam baris traceback di bawahnya.
Cukup itu; isi dokumen dan angka tabel BI tidak perlu dikirim.
