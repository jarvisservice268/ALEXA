# Jarvis — Asisten Suara AI Sederhana

Program asisten suara berbahasa Indonesia yang bisa mendengarkan dan membalas dengan suara. Dibuat hanya menggunakan **Python bawaan** (tanpa perlu `pip install`) dan **Web Speech API** di browser.

## Cara Menjalankan

1. Buka terminal/PowerShell di folder proyek ini.
2. Jalankan:
   ```powershell
   python server.py
   ```
3. Browser akan otomatis terbuka ke `http://127.0.0.1:8000` (disarankan menggunakan **Google Chrome** atau **Microsoft Edge**).
4. Klik tombol **Bicara**, izinkan akses mikrofon, lalu ucapkan perintah dalam bahasa Indonesia.

## Contoh Perintah (Mode Lokal — Tanpa API Key)

- "Halo Jarvis"
- "Siapa nama kamu?"
- "Jam berapa sekarang?"
- "Hari ini tanggal berapa?"
- "12 kali 8" atau "100 dibagi 4"
- "Ceritakan lelucon"
- "Kasih motivasi"

## Mengaktifkan Mode Gemini AI (Opsional)

Agar Jarvis bisa menjawab pertanyaan bebas seperti AI penuh, gunakan salah satu cara berikut:

1. **Lewat antarmuka web:** buka bagian **Pengaturan Suara & AI**, lalu tempel `GEMINI_API_KEY` milikmu.
2. **Lewat environment variable PowerShell:**
   ```powershell
   $env:GEMINI_API_KEY = "API_KEY_KAMU"
   python server.py
   ```
