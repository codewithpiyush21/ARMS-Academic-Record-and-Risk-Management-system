# ARMS Render Deployment Notes

## Render settings

- Runtime: Python 3
- Build command: `pip install -r requirements.txt`
- Start command: `gunicorn app:app --bind 0.0.0.0:$PORT`
- Python runtime: `.python-version` pins Python 3.12.11
- For persistent JSON records and uploaded papers, create a paid web service disk mounted at `/var/data` and set `ARMS_DATA_DIR=/var/data`.

## Required environment variables

- `SRAMS_SECRET_KEY`: a long, random secret generated for the deployed service
- `FLASK_DEBUG`: `0`
- `GEMINI_API_KEY`: a Gemini API key

For parent emails, also configure `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_USE_SSL`, and `EMAIL_FROM` using the values from your current working email configuration. Free Render web services block outbound SMTP ports 25, 465, and 587.

## Security / data warning

Do not commit `.env`, real student/teacher JSON files, projects, or evaluation records. The repository `.gitignore` intentionally excludes them, so a fresh deployment will initialize its own demo accounts and storage; local records are not migrated by this ZIP. Use synthetic demo data only until the default demo credentials and open teacher signup have been hardened for public production use.
