# Menjalankan pemeriksa di Dataiku (spike)

Semua kode ada di repo ini, branch `dataiku`. Di Dataiku hanya ada notebook atau recipe berisi dua
baris yang memanggil fungsi dari folder ini. Perubahan dibuat di repo, lalu di Dataiku cukup
"Reset all from HEAD" (Libraries, Git) dan jalankan ulang baris yang sama.

Model: agent Copilot Studio lewat Direct Line (`LLM_PROVIDER=copilot`, sama dengan Render). Cek
grafik mati secara default karena membaca gambar memakai Gemini. Riwayat ditulis ke file SQLite
sementara di server, bukan ke Neon.

## Setup (sekali)

1. **Kode ke project library.** Di project Dataiku: menu Libraries, Import from Git.

   | Kolom | Isi |
   |---|---|
   | Remote URL repository | `https://github.com/DStaDQAD/Document-Quality-Assurance.git` |
   | Repository login | username GitHub |
   | Repository password | fine-grained personal access token: owner DStaDQAD, hanya repo ini, Contents read-only |
   | Checkout | `dataiku` |
   | Path in git repo | kosong (seluruh repo) |
   | Local target path | `dqa` |
   | Add to Python path | dicentang |

   Token untuk repo organisasi mungkin perlu disetujui admin organisasi dulu. Kalau server Dataiku
   tidak bisa menjangkau GitHub: download ZIP branch `dataiku` dari browser, upload isinya ke
   folder `dqa` di library, lalu tambahkan `dqa` ke Python path library.
2. **Code env.** Python 3.11 atau 3.12. Isi "Requested packages" dengan isi `requirements.txt`
   (baris `pytest` dan `langchain-ollama` boleh dibuang), tambah `socksio`, `a2wsgi`, dan `flask` (a2wsgi dan flask untuk webapp; server BI punya proxy SOCKS di
   environment-nya; tanpa socksio httpx menolak jalan), install, lalu jadikan code env default project ini.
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

Libraries, Git, Reset all from HEAD (atau upload ulang ZIP), lalu restart kernel notebook dan jalankan
ulang sel yang sama.

## Yang dikirim balik kalau gagal

Baris `[GAGAL]` dari tes koneksi, atau baris `GAGAL ...` beserta enam baris traceback di bawahnya.
Cukup itu; isi dokumen dan angka tabel BI tidak perlu dikirim.

## Webapp (aplikasi lengkap seperti di Render)

Backend Flask milik Dataiku meneruskan semua request ke aplikasi FastAPI yang sama dengan Render
(`dataiku_spike/webapp.py`). Yang boleh membuka webapp diatur oleh izin project Dataiku; kotak
login aplikasi hanya muncul kalau `APP_USERNAME` dan `APP_PASSWORD` diisi (langkah 5).

1. **Secret untuk backend.** Backend tidak bisa memakai getpass. Simpan secret di project:
   menu `...` di bar atas, **Variables**, kolom **Local variables**:
   `{"COPILOT_DIRECTLINE_SECRET": "<secret>"}`, lalu Save. Local variables tidak ikut kalau project
   diekspor, tetapi terlihat oleh anggota project yang bisa membuka Variables.
2. **Folder Riwayat.** Buat managed folder `riwayat` dengan storage Server's Filesystem. Riwayat dan
   Pengaturan disimpan di `riwayat.db` di folder itu, jadi tetap ada setelah backend restart.
3. **Webapp.** Code, Webapps, New webapp, Code webapp, **Standard** (tanpa template / starter
   kosong). Di tab **Settings**: aktifkan Python backend, code env `dqa`.
   - Tab **Python**, ganti seluruh isinya dengan:
     ```python
     from dataiku_spike.webapp import mount
     mount(app)
     ```
   - Tab **JS**, ganti seluruh isinya dengan:
     ```javascript
     window.location.replace(typeof getWebAppBackendUrl === 'function'
                             ? getWebAppBackendUrl('/app/') : 'app/');
     ```
   - Tab **HTML** dan **CSS**: kosongkan.
   - Pemeriksa dilayani di `/app/` backend; `/`, `/static/` dan `/html_app/` tetap milik Dataiku
     (Dataiku 14 melayani halaman webapp dari backend itu sendiri).
   - Save, lalu **Start backend** (atau Restart backend). Log backend menulis
     `[dqa] setting dari Dataiku: COPILOT_DIRECTLINE_SECRET` kalau secret terbaca.
4. Buka tab **View**. Halaman pemeriksa yang sama dengan Render muncul di dalam Dataiku.

5. **Login (opsional), sama seperti Render.** Tambahkan ke Local variables yang sama:
   `"APP_USERNAME": "<user utama>", "APP_PASSWORD": "<password>"`. Akun tamu (tanpa Pengaturan)
   memakai `"APP_USERS"` dengan format yang sama seperti di Render (hash dari
   `tools/hash_password.py`). Restart backend; log backend menulis nama setting yang terbaca, tidak
   pernah nilainya. Password utama tersimpan apa adanya di Local variables, jadi anggota project
   yang bisa membuka Variables bisa membacanya.

6. **Provider LLM lain (opsional), sama seperti Render.** Semua Local variables yang namanya huruf
   besar (gaya environment variable) ikut disalin, jadi isi nama yang sama dengan di Render, misalnya
   `"LLM_PROVIDER": "openscale", "OPENSCALE_API_KEY": "<key>"`, atau `google` + `GOOGLE_API_KEY`,
   `openai` + `OPENAI_API_KEY`. Tanpa `LLM_PROVIDER`, yang dipakai tetap `copilot`. Variable yang
   sudah ada di proses (PATH, proxy) tidak pernah ditimpa. Sebelum dipakai, cek dari notebook bahwa
   server bisa menjangkau API provider itu lewat proxy BI: `main(kirim_pesan=True)` di
   `connection_test` mengirim satu pesan pendek ke provider yang aktif.

7. **Riwayat bersama Render (opsional).** Tanpa setting ini, Riwayat dan Pengaturan Dataiku
   tersimpan di `riwayat.db` di managed folder `riwayat`, terpisah dari Render. Untuk memakai
   database Neon yang sama dengan Render, tambahkan **user secret** (Profile, Other credentials,
   bukan Local variables, karena isinya memuat password) bernama `HISTORY_DATABASE_URL` berisi
   connection string Neon yang sama dengan di Render (tempel apa adanya, `postgresql://...`).
   Proxy BI menolak port Postgres (5432) tetapi meneruskan port 443, jadi koneksi otomatis lewat
   WebSocket Neon di port 443 (`neon_bridge.py`); tidak ada setting lain. Restart backend, lalu
   cek dari notebook: `main()` di `connection_test` menulis
   `[OK] Riwayat: Neon lewat WebSocket port 443, bersama Render, N pemeriksaan tersimpan`.
   Proxy BI memeriksa isi HTTPS ke Neon dan menandatanganinya ulang dengan sertifikat milik Bank
   Indonesia, jadi sertifikat itu harus dipercaya: buat managed folder bernama `sertifikat` dan
   upload sertifikat BI ke situ (`.cer`, `.crt`, atau `.pem`, Base-64 atau biner). Tanpa itu, cek
   Riwayat gagal dengan `CERTIFICATE_VERIFY_FAILED` dan menyebut penerbit sertifikatnya. Isi
   `riwayat.db` lama tidak ikut pindah. Hasil pemeriksaan dari Dataiku ikut tersimpan di Neon
   (di luar jaringan BI), sama seperti hasil dari Render.

8. **Salin Riwayat Render ke Dataiku (satu arah).** Selama langkah 7 belum jalan, Riwayat Render
   bisa disalin ke `riwayat.db` Dataiku. Di laptop pengembangan:
   `python tools/export_riwayat.py riwayat_render.db` (membaca Neon, tidak mengubahnya). Upload
   file itu ke managed folder `riwayat`, lalu dari notebook:
   ```python
   from dataiku_spike.import_riwayat import main
   main("riwayat_render.db")
   ```
   Yang ditambahkan hanya pemeriksaan yang belum ada di Dataiku; tidak ada yang diubah atau dihapus,
   jadi ekspor yang lebih baru bisa diimpor lagi kapan saja. Pemeriksaan dari Dataiku tidak
   dikirim ke Render. `HISTORY_DATABASE_URL` tidak boleh ada di setting Dataiku saat impor.

Setelah Reset all from HEAD, backend perlu di-restart supaya kode baru terpakai.

Sudah dicoba di Dataiku BI (Desember 2026): pemeriksaan lewat webapp berhasil dan tersimpan di
Riwayat. Belum diketahui: batas ukuran upload dan batas waktu request di proxy Dataiku untuk laporan
besar.
