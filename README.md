---
title: Layarkita Bot
emoji: 🎬
colorFrom: red
colorTo: gray
sdk: docker
app_port: 7860
pinned: false
---

# Quick-Darwin: Telegram Movie Bot (24/7 Free Tier + Shopee Affiliate Gate)

Bot Telegram untuk menonton ribuan film secara gratis menggunakan **Telegram Private Channel Vault** (penyimpanan video gratis & tanpa batas), database **Neon PostgreSQL / SQLite**, dan gerbang verifikasi **Shopee Affiliate** (user wajib mengunjungi link Shopee dan mengetik nama produk sebelum akses film terbuka).

## Fitur Utama
- **Penyimpanan Ribuan Film Gratis**: Video disimpan di Private Channel Telegram; bot mengirim video langsung via `copy_message` / `file_id` (0 byte bandwidth server).
- **Auto-Indexer Channel**: Setiap video yang di-upload/forward ke Private Storage Channel otomatis terindeks judul, tahun, genre, dan kualitasnya.
- **Shopee Affiliate Gate**: User wajib membuka link Shopee affiliate dan mengetik nama produk tersebut (didukung fuzzy & keyword matching agar toleran terhadap typo ringan).
- **Dual Database**: Mendukung **Neon PostgreSQL** (gratis 512 MB, cukup untuk >100.000 film) dan **SQLite** lokal.
- **Dual Mode 24/7**: Mendukung `polling` (Hugging Face Spaces / VPS / Docker) dan `webhook` (Render / Koyeb + UptimeRobot).

## Setup Cepat (Lokal)
1. Salin `.env.example` menjadi `.env` lalu isi `BOT_TOKEN`, `ADMIN_IDS`, dan `STORAGE_CHANNEL_ID`.
2. Jalankan:
   ```bash
   uv sync
   uv run uvicorn app.main:app --host 0.0.0.0 --port 7860
   ```
3. Jadikan bot sebagai **Admin** di Private Storage Channel agar bisa membaca `channel_post` dan mem-forward film.
4. Di chat bot, tambah produk Shopee affiliate:
   ```text
   /addproduct https://s.shopee.co.id/xxxx | Kipas Angin Mini Portable 4000mAh | kipas,mini
   ```

## Deploy 24/7 Gratis (Hugging Face Spaces + Neon)
1. Buat database gratis di **Neon.tech**, salin connection string ke `DATABASE_URL`.
2. Buat Space baru di **Hugging Face Spaces** -> pilih SDK **Docker** (Free CPU Basic).
3. Upload repo ini ke Space tersebut, lalu masukkan `BOT_TOKEN`, `ADMIN_IDS`, `STORAGE_CHANNEL_ID`, `DATABASE_URL`, dan `BOT_MODE=polling` di **Space Secrets/Variables**.
4. Tambahkan URL `https://<user>-<space>.hf.space/health` ke **UptimeRobot** (interval 5 menit) agar Space tetap aktif 24/7.
