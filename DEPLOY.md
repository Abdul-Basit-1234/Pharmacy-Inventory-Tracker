# Deploying to Vercel

## 1. Get a Postgres database
Vercel Functions have no persistent disk, so the SQLite file this app used to
write to would be wiped on every cold start. Use a hosted Postgres instead —
free tier is plenty for a single pharmacy:

- Easiest: In your Vercel project → Storage tab → add a Postgres database
  (powered by Neon). This automatically sets a `DATABASE_URL` env var for you.
- Or create a free database directly at https://neon.com and copy its
  connection string.

## 2. Set environment variables
In your Vercel project → Settings → Environment Variables, add:

| Name                | Value                                              |
|----------------------|-----------------------------------------------------|
| `DATABASE_URL`        | Your Postgres connection string (see step 1)        |
| `PHARMACY_PASSWORD`   | The shared staff password for logging in            |
| `SECRET_KEY`          | Any long random string (e.g. `openssl rand -hex 32`) |

Without `SECRET_KEY` set, login sessions won't survive a server restart.
Without `PHARMACY_PASSWORD` set, the login screen is skipped entirely — only
leave it unset for local testing, never in production.

## 3. Deploy
From the project folder:
```
npm i -g vercel
vercel        # creates a preview deployment
vercel --prod # promotes to production
```
Or connect the folder as a Git repo and import it at vercel.com/new — Vercel
detects the Flask app (`app.py`) automatically, no extra config needed beyond
the env vars above.

## 4. First run
The database tables are created automatically the first time the app starts
(`init_db()` runs on import), so there's no manual migration step — just
visit the deployed URL, log in with `PHARMACY_PASSWORD`, and start adding
medicines.

## Local development
```
pip install -r requirements.txt
export DATABASE_URL="postgresql://user:pass@localhost/pharmacy"
export FLASK_DEBUG=1   # optional, enables the debugger locally only
python app.py
```
Leave `PHARMACY_PASSWORD` unset locally if you don't want to log in every time.
