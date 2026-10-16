"""
ARMS Configuration
--------------------
This project ships with a zero-dependency JSON file "database" so it runs
immediately with no MongoDB server and no external API key. To move to the
production stack described in the thesis (MongoDB + Google Gemini), just:

  1. pip install pymongo google-generativeai
  2. Set USE_MONGO = True and fill MONGO_URI below
  3. Set GEMINI_API_KEY (or export it as an env var) — the chatbot module
     will automatically switch from its offline canned-response mode to
     live Gemini calls as soon as a key is present and the package is
     installed.
"""

import os

from dotenv import load_dotenv

# Load a local .env file if present (a no-op on Render where variables are set
# in the environment directly). Must run before any os.environ.get below.
load_dotenv()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# ---- Security ----
SECRET_KEY = os.environ.get("SRAMS_SECRET_KEY", "dev-secret-change-me")

# ---- Storage backend ----
# False -> uses the built-in JSON file store in db.py (works out of the box)
# True  -> uses MongoDB via pymongo (requires pymongo + a running mongod)
USE_MONGO = False
MONGO_URI = os.environ.get("MONGO_URI", "mongodb://localhost:27017/")
MONGO_DB_NAME = "sram_system"

# JSON store location (used when USE_MONGO = False).
# On Render, set ARMS_DATA_DIR=/var/data and mount a persistent disk at
# /var/data so student/project/evaluation records survive restarts and deploys.
# Locally, the default remains the project's ./data directory.
DATA_DIR = os.environ.get("ARMS_DATA_DIR", os.path.join(BASE_DIR, "data"))
PROJECTS_DIR = os.path.join(DATA_DIR, "projects")
TEACHERS_FILE = os.path.join(DATA_DIR, "teachers.json")
STUDENTS_FILE = os.path.join(DATA_DIR, "students.json")

# ---- Logging ----
LOG_DIR = os.path.join(BASE_DIR, "logs")
TEACHER_AUTH_LOG = os.path.join(LOG_DIR, "teacher_auth.log")
STUDENT_AUTH_LOG = os.path.join(LOG_DIR, "student_auth.log")
PAPER_EVAL_LOG = os.path.join(LOG_DIR, "paper_evaluator.log")

# ---- Sheet cache (feeds the teacher chatbot with live context) ----
SHEET_CACHE_FILE = os.path.join(DATA_DIR, "sheet_cache.txt")
# Static chatbot context stays inside the deployed source tree. This is
# important when Render's persistent disk is mounted at /var/data.
PROJECT_OVERVIEW_FILE = os.path.join(BASE_DIR, "data", "project_overview.txt")
SYSTEM_ANALYSIS_FILE = os.path.join(BASE_DIR, "data", "system_analysis.txt")
PROJECTS_ANALYSIS_FILE = os.path.join(BASE_DIR, "data", "projects_analysis.txt")

# ---- Gemini AI ----
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
# Older flash models (1.5, 2.0) were retired by Google; use a current flash
# model so live AI calls actually engage instead of silently degrading to
# offline mode. If the primary model is unavailable/retired, the chatbot
# retries once with GEMINI_FALLBACK_MODEL before going offline.
GEMINI_MODEL = "gemini-3.6-flash"
GEMINI_FALLBACK_MODEL = "gemini-flash-latest"

# ---- Paper Evaluator ----
# CLAHE (via OpenCV) gives the best results on faint pencil/pen strokes,
# but opencv-python + numpy add real memory weight when imported - on a
# 512MB free-tier instance (e.g. Render's free plan) this can push worker
# RSS high enough that unrelated requests (like a Gemini call elsewhere
# in the app) get SIGKILLed for OOM. Defaults to a lightweight, dependency
# -free Pillow-only enhancement instead; set PAPER_EVAL_USE_OPENCV=true in
# your environment once you're on an instance with headroom to spare.
PAPER_EVAL_USE_OPENCV = os.environ.get("PAPER_EVAL_USE_OPENCV", "false").strip().lower() == "true"

# ---- Grading defaults (customizable per project) ----
DEFAULT_GRADE_SCALE = [
    (90, "A+", 10),
    (80, "A", 9),
    (70, "B+", 8),
    (60, "B", 7),
    (50, "C+", 6),
    (40, "C", 5),
    (33, "D", 4),
    (0, "F", 0),
]

# At-risk predictor threshold
AT_RISK_FAIL_COUNT = 2
# ---- Parent Performance Alert Email ----
SMTP_HOST = os.environ.get("SMTP_HOST", "smtp-relay.brevo.com")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "465"))
SMTP_USERNAME = os.environ.get("SMTP_USERNAME", "")
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "")
SMTP_USE_SSL = os.environ.get("SMTP_USE_SSL", "true").strip().lower() == "true"
EMAIL_FROM = os.environ.get("EMAIL_FROM", "")