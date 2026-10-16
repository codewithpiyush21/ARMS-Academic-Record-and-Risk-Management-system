"""
Paper Evaluation Store (paper_eval_store.py)
---------------------------------------------
Storage + validation helpers for the "Scan & Evaluate Paper" workflow:
evaluation sessions (question paper + answer key + subject/exam/max marks,
uploaded once and reused for many students) and finalized, teacher-approved
evaluation records.

Design notes
- Kept completely separate from the existing academic-result structure:
  records live in data/paper_evaluations.json and uploaded files live under
  data/paper_evaluations/. students.json / projects / results are only ever
  READ (to confirm a College ID exists), never written.
- db.get_collection() is deliberately NOT used: it maps every unknown name
  to students.json. JSONCollection is instantiated directly with its own path.
- Three separate serializers (teacher summary / teacher detail / student view)
  so AI-only data can never reach the student portal by accident: the student
  view is an explicit whitelist, not "everything minus some keys".
"""

import datetime
import io
import math
import os
import uuid

from PIL import Image

import config
from calc_engine import grade_for_percentage
from db import JSONCollection

EVAL_DIR = os.path.join(config.DATA_DIR, "paper_evaluations")
RECORDS_FILE = os.path.join(config.DATA_DIR, "paper_evaluations.json")
SESSIONS_FILE = os.path.join(EVAL_DIR, "sessions.json")

MAX_FILE_SIZE_BYTES = 15 * 1024 * 1024  # 15 MB, same cap as the evaluator

# Allowed formats per document type (spec section 4). WebP is kept for the
# student answer sheet only, for backward compatibility with the old evaluator.
REFERENCE_EXTS = {"png", "jpg", "jpeg"}                  # question paper / answer key
ANSWER_SHEET_EXTS = {"png", "jpg", "jpeg", "webp", "pdf"}

_MIME = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "webp": "image/webp",
    "pdf": "application/pdf",
}
_PIL_FORMAT_TO_EXT = {"PNG": "png", "JPEG": "jpg", "WEBP": "webp"}

MODE_AI = "AI Assisted"
MODE_MANUAL = "Manual"
STATUS_AI = "Teacher Reviewed"
STATUS_MANUAL = "Teacher Evaluated"
STATUS_SUPERSEDED = "Superseded"

_records = None
_sessions = None


def records_coll():
    global _records
    if _records is None:
        _records = JSONCollection(RECORDS_FILE)
    return _records


def sessions_coll():
    global _sessions
    if _sessions is None:
        _sessions = JSONCollection(SESSIONS_FILE)
    return _sessions


def now_iso():
    return datetime.datetime.now().isoformat(timespec="seconds")


def mime_for_ext(ext):
    return _MIME.get(ext, "application/octet-stream")


# --------------------------------------------------------------------------
# Uploaded files
# --------------------------------------------------------------------------
def read_and_validate_upload(file_storage, allowed_exts, label):
    """
    Returns (bytes, ext, display_name). Raises ValueError with a teacher-
    readable message. The real format is detected from the file content, not
    trusted from the file name.
    """
    if file_storage is None or not file_storage.filename:
        raise ValueError(f"Please attach the {label}.")

    data = file_storage.read()
    if not data:
        raise ValueError(f"The {label} file is empty.")
    if len(data) > MAX_FILE_SIZE_BYTES:
        raise ValueError(f"The {label} is too large. Please upload a file under 15MB.")

    allowed_text = "/".join(sorted(e.upper() for e in allowed_exts if e != "jpeg"))

    if data[:5] == b"%PDF-":
        ext = "pdf"
    else:
        try:
            with Image.open(io.BytesIO(data)) as img:
                fmt = img.format
                img.verify()
        except Exception as exc:
            raise ValueError(
                f"The {label} could not be read. Please upload a {allowed_text} file."
            ) from exc
        ext = _PIL_FORMAT_TO_EXT.get(fmt)

    if ext not in allowed_exts and not (ext == "jpg" and "jpeg" in allowed_exts):
        raise ValueError(f"The {label} must be a {allowed_text} file.")

    return data, ext, _display_name(file_storage.filename)


def _display_name(filename):
    name = os.path.basename(str(filename).replace("\\", "/")).strip()
    return (name or "file")[:120]


def save_file(rel_dir, data, ext):
    """Writes bytes under EVAL_DIR/rel_dir with a generated name; returns the
    stored path relative to EVAL_DIR (posix separators)."""
    target_dir = os.path.join(EVAL_DIR, rel_dir)
    os.makedirs(target_dir, exist_ok=True)
    name = f"{uuid.uuid4().hex}.{ext}"
    with open(os.path.join(target_dir, name), "wb") as f:
        f.write(data)
    return f"{rel_dir}/{name}"


def resolve_stored_path(rel_path):
    """Absolute path for a stored relative path, or None if it escapes EVAL_DIR
    or does not exist (path-traversal guard)."""
    if not rel_path:
        return None
    base = os.path.abspath(EVAL_DIR)
    full = os.path.abspath(os.path.join(base, rel_path))
    if not full.startswith(base + os.sep) or not os.path.isfile(full):
        return None
    return full


def read_stored(file_ref):
    """Returns (bytes, ext) for a stored file reference dict, or (None, None)."""
    if not file_ref:
        return None, None
    full = resolve_stored_path(file_ref.get("path"))
    if not full:
        return None, None
    with open(full, "rb") as f:
        return f.read(), os.path.splitext(full)[1].lstrip(".").lower()


# --------------------------------------------------------------------------
# Evaluation sessions
# --------------------------------------------------------------------------
def parse_max_marks(raw):
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise ValueError("Total Maximum Marks must be a number.")
    if value <= 0 or value > 100000:
        raise ValueError("Total Maximum Marks must be greater than zero.")
    return round(value, 2)


def clean_text(value, limit):
    return str(value or "").strip()[:limit]


def session_public(sess):
    """What the teacher's browser needs; never exposes server file paths."""
    return {
        "session_id": sess["session_id"],
        "subject": sess["subject"],
        "exam": sess["exam"],
        "max_marks": sess["maximum_marks"],
        "notes": sess.get("notes", ""),
        "question_paper": {"filename": sess["question_paper"]["filename"]},
        "answer_key": {"filename": sess["answer_key"]["filename"]},
        "created_at": sess["created_at"],
        "ai_reference_status": (
            "ready" if (sess.get("gemini_cache_name") or sess.get("gemini_reference_blueprint")) else
            "retry_on_first_ai" if config.GEMINI_API_KEY else
            "not_configured"
        ),
    }


def get_session_for_teacher(session_id, teacher_id):
    sess = sessions_coll().find_one({"session_id": str(session_id or "")})
    if not sess or sess.get("teacher_id") != teacher_id:
        return None
    return sess


def new_session_id():
    return "ES-" + uuid.uuid4().hex[:10]


# --------------------------------------------------------------------------
# Marks / grade (server is the authority; the browser only previews)
# --------------------------------------------------------------------------
def grade_for(percentage):
    letter, _point = grade_for_percentage(percentage)
    return letter


def compute_final(questions_in, max_marks):
    """
    Validates teacher-final question marks and recomputes total / percentage /
    grade from scratch (client-supplied totals are never trusted).
    Returns (clean_questions, total, percentage, grade).
    """
    if not isinstance(questions_in, list) or not questions_in:
        raise ValueError("Enter marks for at least one question.")
    if len(questions_in) > 100:
        raise ValueError("Too many questions (limit is 100).")

    clean = []
    seen = set()
    total = 0.0
    for i, q in enumerate(questions_in, start=1):
        if not isinstance(q, dict):
            raise ValueError("Question marks were in an unexpected format.")
        try:
            number = int(q.get("question_number", i))
            awarded = float(q.get("marks_awarded"))
            q_max = float(q.get("max_marks"))
        except (TypeError, ValueError):
            raise ValueError(f"Question {i}: marks and maximum must be numbers.")
        if number in seen:
            raise ValueError(f"Question {number} appears more than once.")
        seen.add(number)
        if q_max <= 0:
            raise ValueError(f"Question {number}: maximum marks must be greater than zero.")
        if awarded < 0 or awarded > q_max + 1e-9:
            raise ValueError(f"Question {number}: marks must be between 0 and {q_max:g}.")
        total += awarded
        clean.append({
            "question_number": number,
            "marks_awarded": round(awarded, 2),
            "max_marks": round(q_max, 2),
        })

    total = round(total, 2)
    if total > max_marks + 1e-9:
        raise ValueError(
            f"Total marks ({total:g}) exceed the Total Maximum Marks ({max_marks:g})."
        )
    # Round half-up to 1 decimal (same arithmetic as the browser preview), so the
    # percentage and the grade derived from it never disagree with what the
    # teacher saw on screen.
    percentage = math.floor(total / max_marks * 1000 + 0.5) / 10 if max_marks else 0.0
    return clean, total, percentage, grade_for(percentage)


def sanitize_ai_evaluation(raw):
    """Keeps only the known AI-draft fields (teacher-side archive)."""
    if not isinstance(raw, dict):
        return None

    def num(v):
        try:
            return round(float(v), 2)
        except (TypeError, ValueError):
            return 0.0

    def text(v, limit=6000):
        return str(v or "").strip()[:limit]

    questions = []
    for q in (raw.get("questions") or [])[:100]:
        if not isinstance(q, dict):
            continue
        try:
            number = int(q.get("question_number"))
        except (TypeError, ValueError):
            number = len(questions) + 1
        questions.append({
            "question_number": number,
            "marks_awarded": num(q.get("marks_awarded")),
            "max_marks": num(q.get("max_marks")),
            "transcribed_answer": text(q.get("transcribed_answer")),
            "evaluation_reasoning": text(q.get("evaluation_reasoning")),
            "strengths": text(q.get("strengths")),
            "missing_concepts": text(q.get("missing_concepts")),
        })

    confidence = str(raw.get("reading_confidence", "MEDIUM")).upper()
    if confidence not in ("HIGH", "MEDIUM", "LOW"):
        confidence = "MEDIUM"

    return {
        "total_score": num(raw.get("total_score")),
        "max_marks": num(raw.get("max_marks")),
        "percentage": num(raw.get("percentage")),
        "reading_confidence": confidence,
        "overall_feedback": text(raw.get("overall_feedback")),
        "questions": questions,
    }


# --------------------------------------------------------------------------
# Records
# --------------------------------------------------------------------------
def new_record_id():
    return "PE-" + uuid.uuid4().hex[:10]


def find_active_duplicate(college_id, subject, exam):
    """A finalized, non-superseded record for the same student + subject + exam."""
    for rec in records_coll().find({"college_id": college_id}):
        if (
            rec.get("status") != STATUS_SUPERSEDED
            and rec.get("subject", "").strip().lower() == subject.strip().lower()
            and rec.get("exam", "").strip().lower() == exam.strip().lower()
        ):
            return rec
    return None


def mark_superseded(record_id):
    records_coll().update_one(
        {"record_id": record_id}, {"$set": {"status": STATUS_SUPERSEDED}}
    )


def delete_evaluation_record(record_id, teacher_id):
    """Permanently remove an evaluation owned by this teacher.

    The student answer sheet is unique to its evaluation and is removed when
    no remaining record references it. Question papers and answer keys are
    intentionally retained because they are shared by an evaluation session
    and may be referenced by other students' records or future evaluations.

    Returns (status, record, answer_sheet_cleanup_ok), where status is one of
    "deleted", "not_found", or "forbidden".
    """
    rec = records_coll().find_one({"record_id": str(record_id or "")})
    if not rec:
        return "not_found", None, True
    if not teacher_id or rec.get("teacher_id") != teacher_id:
        return "forbidden", None, True

    if not records_coll().delete_one({"record_id": rec["record_id"]}):
        return "not_found", None, True

    cleanup_ok = True
    sheet_ref = rec.get("student_answer_sheet") or {}
    rel_path = sheet_ref.get("path")
    if rel_path:
        # Guard against deleting a file that another record still references.
        still_referenced = any(
            (other.get("student_answer_sheet") or {}).get("path") == rel_path
            for other in records_coll().find()
        )
        if not still_referenced:
            full_path = resolve_stored_path(rel_path)
            if full_path:
                try:
                    os.remove(full_path)
                except OSError:
                    cleanup_ok = False

    return "deleted", rec, cleanup_ok


def teacher_summary(rec):
    return {
        "record_id": rec["record_id"],
        "college_id": rec["college_id"],
        "student_name": rec["student_name"],
        "subject": rec["subject"],
        "exam": rec["exam"],
        "final_marks": rec["final_marks"],
        "maximum_marks": rec["maximum_marks"],
        "percentage": rec["percentage"],
        "grade": rec["grade"],
        "evaluation_mode": rec["evaluation_mode"],
        "status": rec["status"],
        "created_at": rec["created_at"],
    }


def teacher_detail(rec):
    """Full teacher-side view (includes the AI draft when there is one)."""
    out = teacher_summary(rec)
    out.update({
        "teacher_id": rec.get("teacher_id"),
        "teacher_name": rec.get("teacher_name"),
        "teacher_feedback": rec.get("teacher_feedback", ""),
        "teacher_evaluation": rec.get("teacher_evaluation"),
        "ai_evaluation": rec.get("ai_evaluation"),
        "files": {
            "student_answer_sheet": _file_info(rec.get("student_answer_sheet")),
            "question_paper": _file_info(rec.get("question_paper")),
            "answer_key": _file_info(rec.get("answer_key")),
        },
    })
    return out


def _file_info(ref):
    if not ref:
        return None
    ext = os.path.splitext(ref.get("path", ""))[1].lstrip(".").lower()
    return {"filename": ref.get("filename", ""), "type": "pdf" if ext == "pdf" else "image"}


def student_view(rec):
    """
    EXPLICIT WHITELIST of what a student may see: teacher-approved/final data
    only. Question-wise marks are copied from teacher_evaluation, never from
    ai_evaluation. AI reasoning, confidence, suggested marks, and transcription
    are deliberately not exposed to the student portal.
    """
    teacher_eval = rec.get("teacher_evaluation") or {}
    question_marks = []
    for i, q in enumerate(teacher_eval.get("questions") or [], start=1):
        if not isinstance(q, dict):
            continue
        try:
            number = int(q.get("question_number", i))
            awarded = round(float(q.get("marks_awarded")), 2)
            maximum = round(float(q.get("max_marks")), 2)
        except (TypeError, ValueError):
            continue
        if maximum <= 0 or awarded < 0 or awarded > maximum:
            continue
        question_marks.append({
            "question_number": number,
            "marks_awarded": awarded,
            "max_marks": maximum,
        })

    return {
        "record_id": rec["record_id"],
        "subject": rec["subject"],
        "exam": rec["exam"],
        "final_marks": rec["final_marks"],
        "maximum_marks": rec["maximum_marks"],
        "percentage": rec["percentage"],
        "grade": rec["grade"],
        "teacher_feedback": rec.get("teacher_feedback", ""),
        "question_marks": question_marks,
        "status": "Finalized",
        "created_at": rec["created_at"],
        "paper_type": _file_info(rec.get("student_answer_sheet"))["type"]
        if rec.get("student_answer_sheet") else None,
    }
