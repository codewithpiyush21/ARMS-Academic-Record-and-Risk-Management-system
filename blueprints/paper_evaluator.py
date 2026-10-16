"""
Paper Evaluator Module (paper_evaluator.py)
--------------------------------------------
AI-powered handwritten paper scanner and evaluator. A teacher or student
uploads a photographed/scanned answer sheet (image or PDF) plus a rubric;
this module preprocesses the image (CLAHE + contrast enhancement, to
normalize faint pencil/pen strokes), then sends it to Gemini with a strict
chain-of-thought prompt: transcribe the handwriting verbatim, grade it
semantically against the rubric (fair partial marks), and return strict
JSON.

Live mode: evaluation sessions prepare a compact grading blueprint once from
the Question Paper and Answer Key, then send that text plus only the student's
answer sheet for each evaluation. Gemini context caching is opt-in because
some Free Tier projects have zero cache-storage quota. A full-document fallback
remains available if blueprint preparation fails.
There is no offline fallback for grading itself; a missing/broken key
degrades to a clear 503 rather than a fabricated score.

/api/evaluator/grade itself is still a one-shot scan-and-grade call that
saves nothing. The evaluation-session workflow (question paper + answer key
uploaded once, reused for many students) and the teacher-confirmed, persisted
"Evaluated Papers" records are layered on top of it further down in this file,
with storage handled by blueprints/paper_eval_store.py. The Scan & Evaluate
workflow is TEACHER-ONLY; students can only read their own finalized,
teacher-approved records (never any AI data).
"""

import base64
import datetime
import io
import json
import os
import urllib.error
import urllib.request

from flask import Blueprint, request, jsonify, session, send_file

from PIL import Image, ImageOps, ImageEnhance, ImageFilter, UnidentifiedImageError

import config
from db import get_collection
from blueprints import paper_eval_store as store

evaluator_bp = Blueprint("evaluator", __name__)

ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "webp", "pdf"}
ALLOWED_IMAGE_EXTENSIONS = {"png", "jpg", "jpeg", "webp"}
MAX_FILE_SIZE_BYTES = 15 * 1024 * 1024  # 15 MB
MAX_AI_IMAGE_DIM = 1800
FAST_EVAL_MODEL = os.environ.get("PAPER_EVAL_MODEL", "gemini-3.5-flash-lite")
FAST_EVAL_FALLBACK_MODEL = os.environ.get("PAPER_EVAL_FALLBACK_MODEL", "gemini-3.6-flash")
FAST_EVAL_CACHE_TTL = os.environ.get("PAPER_EVAL_CACHE_TTL", "14400s")  # 4 hours
# Context caching is paid-tier/project dependent. Default off so Free Tier projects
# with a zero cached-token quota use the reusable text-blueprint path instead.
PAPER_EVAL_USE_CONTEXT_CACHE = os.environ.get("PAPER_EVAL_USE_CONTEXT_CACHE", "false").strip().lower() == "true"
GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta"


def _log(message):
    """Same append-only log convention as auth.py's teacher/student logs."""
    try:
        os.makedirs(os.path.dirname(config.PAPER_EVAL_LOG), exist_ok=True)
        with open(config.PAPER_EVAL_LOG, "a", encoding="utf-8") as f:
            f.write(f"{datetime.datetime.now().isoformat()} {message}\n")
    except OSError:
        pass


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def _extension(filename):
    return filename.rsplit(".", 1)[-1].lower() if "." in filename else ""


def _parse_max_marks(raw_value):
    try:
        value = float(raw_value)
    except (TypeError, ValueError):
        raise ValueError("max_marks must be a number.")
    if value <= 0:
        raise ValueError("max_marks must be greater than zero.")
    return value


def _enhance_with_pillow(pil_image):
    """
    Lightweight, dependency-free contrast normalization for faint
    pencil/pen strokes: grayscale -> per-channel histogram autocontrast
    -> a mild sharpen pass. No numpy/OpenCV required, so this carries
    zero extra memory cost beyond Pillow (already a project dependency).
    """
    gray = ImageOps.grayscale(pil_image)
    stretched = ImageOps.autocontrast(gray, cutoff=1)
    boosted = ImageEnhance.Contrast(stretched).enhance(1.25)
    sharpened = boosted.filter(ImageFilter.SHARPEN)
    return sharpened.convert("RGB")


def _enhance_with_opencv(pil_image):
    """
    CLAHE (adaptive histogram equalization) + contrast boost + denoise,
    via OpenCV. Only reached when PAPER_EVAL_USE_OPENCV=true - imports are
    kept local to this function so idle workers, and workers that never
    handle a scan, never pay OpenCV/numpy's memory cost.
    """
    import numpy as np
    import cv2

    rgb_array = np.array(pil_image)
    bgr_array = cv2.cvtColor(rgb_array, cv2.COLOR_RGB2BGR)
    gray = cv2.cvtColor(bgr_array, cv2.COLOR_BGR2GRAY)

    clahe = cv2.createCLAHE(clipLimit=3.0, tileGridSize=(8, 8))
    equalized = clahe.apply(gray)

    # Mild contrast/brightness lift so faint strokes read clearly without
    # blowing out already-dark ink.
    contrast_boosted = cv2.convertScaleAbs(equalized, alpha=1.25, beta=8)

    # Light denoise to clean up paper texture/scan grain before OCR.
    denoised = cv2.fastNlMeansDenoising(contrast_boosted, h=7)

    final_rgb = cv2.cvtColor(denoised, cv2.COLOR_GRAY2RGB)
    return Image.fromarray(final_rgb)


def preprocess_image_bytes(raw_bytes):
    """
    Normalize faint pencil/pen strokes before sending the scan to Gemini.
    Returns PNG bytes.

    By default this uses a pure-Pillow enhancement (autocontrast + mild
    sharpen) that adds no extra memory footprint - important on small
    instances (e.g. a 512MB free-tier host), where preloading OpenCV +
    numpy into every worker can starve unrelated requests of memory.

    Set config.PAPER_EVAL_USE_OPENCV=True (env var PAPER_EVAL_USE_OPENCV)
    to opt into full CLAHE via OpenCV instead, once running somewhere with
    memory to spare. Any failure - including OpenCV not being installed -
    falls back to the Pillow path rather than erroring out.
    """
    try:
        pil_image = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
    except UnidentifiedImageError as exc:
        raise ValueError("File could not be read as an image.") from exc

    out_image = None
    if config.PAPER_EVAL_USE_OPENCV:
        try:
            out_image = _enhance_with_opencv(pil_image)
        except Exception as exc:
            _log(f"WARN OpenCV preprocessing failed, falling back to Pillow: {exc}")

    if out_image is None:
        try:
            out_image = _enhance_with_pillow(pil_image)
        except Exception as exc:
            _log(f"WARN Pillow preprocessing failed, using original image: {exc}")
            out_image = pil_image

    # Keep handwriting readable while avoiding unnecessarily large multimodal
    # requests. 1800px on the long edge is enough for normal scanned A4 pages.
    if max(out_image.size) > MAX_AI_IMAGE_DIM:
        scale = MAX_AI_IMAGE_DIM / float(max(out_image.size))
        new_size = (max(1, int(out_image.width * scale)), max(1, int(out_image.height * scale)))
        out_image = out_image.resize(new_size, Image.Resampling.LANCZOS)

    buf = io.BytesIO()
    out_image.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def _build_prompt(rubric, max_marks):
    return f"""You are an expert examiner grading a scanned handwritten student answer sheet.

Follow these steps IN ORDER and show your reasoning internally, but only
output the final JSON described at the end - no prose, no markdown fences.

STEP 1 - TRANSCRIBE:
Carefully transcribe the student's handwriting verbatim, question by
question. Handle messy cursive, inconsistent spacing, and crossed-out or
struck-through text: ignore crossed-out content in your grading, but note
in your own transcription that something was crossed out if it affects
readability. If a word or phrase is illegible, write [illegible] in its
place rather than guessing.

STEP 2 - GRADE AGAINST THE RUBRIC:
Using the rubric/answer key below, grade each answer semantically - judge
whether the student demonstrated the required understanding, not whether
their wording matches the rubric exactly. Award fair partial marks for
partially correct or partially complete answers. Do not penalize spelling
or grammar unless the rubric explicitly grades on it.

RUBRIC / ANSWER KEY:
---
{rubric}
---

TOTAL MAXIMUM MARKS FOR THE PAPER: {max_marks}

STEP 3 - SELF-CHECK:
Before finalizing, confirm marks_awarded never exceeds max_marks for any
question, and that the sum of per-question marks_awarded equals
total_score, and total_score never exceeds {max_marks}.

STEP 4 - OUTPUT:
Return ONLY a single JSON object with exactly this shape (no extra keys,
no trailing commentary):

{{
  "total_score": <float>,
  "max_marks": {max_marks},
  "percentage": <float, total_score / max_marks * 100, rounded to 1 decimal>,
  "reading_confidence": "HIGH" | "MEDIUM" | "LOW",
  "questions": [
    {{
      "question_number": <int>,
      "marks_awarded": <float>,
      "max_marks": <float>,
      "transcribed_answer": <string>,
      "evaluation_reasoning": <string, why this score was given>,
      "strengths": <string, what the student got right>,
      "missing_concepts": <string, what was missing or incorrect; empty string if none>
    }}
  ],
  "overall_feedback": <string, 2-4 sentences of constructive overall feedback>
}}

Set "reading_confidence" to LOW if large portions of the handwriting were
illegible, MEDIUM if some words were unclear but the overall meaning was
recoverable, and HIGH if the handwriting was clear throughout.
If you cannot identify distinct question numbers on the page, treat the
whole page as question_number 1.
"""


def _build_session_prompt(subject, exam, max_marks, notes):
    """
    Prompt for the evaluation-session workflow: three documents are attached
    (question paper, official answer key, student answer sheet), each preceded
    by a DOCUMENT label. Same strict JSON output shape as _build_prompt so
    _validate_and_normalize works unchanged.
    """
    notes_block = f"""
ADDITIONAL MARKING NOTES FROM THE TEACHER:
---
{notes}
---
""" if notes else ""

    return f"""You are an expert examiner producing a DRAFT evaluation of a scanned
student answer sheet. A teacher will review and correct your marks, so be
accurate and honest about anything you cannot read.

Subject: {subject}
Examination: {exam}

THREE DOCUMENTS ARE ATTACHED, each introduced by a "DOCUMENT:" label:
  1. QUESTION PAPER - the actual questions and their marks.
  2. OFFICIAL ANSWER KEY - the correct answers / marking scheme.
  3. STUDENT ANSWER SHEET - the handwritten paper to evaluate.

Follow these steps IN ORDER and reason internally, but only output the final
JSON described at the end - no prose, no markdown fences.

STEP 1 - READ THE REFERENCE DOCUMENTS:
From the question paper, identify each question number and its maximum marks.
From the answer key, identify the expected answer / key points for each.
{notes_block}
STEP 2 - TRANSCRIBE THE STUDENT'S ANSWERS:
Transcribe the student's handwriting verbatim, question by question. Handle
messy cursive, inconsistent spacing, and crossed-out text (ignore crossed-out
content when grading). If a word or phrase is illegible, write [illegible]
instead of guessing. Match each answer to the correct question number from
the question paper.

STEP 3 - GRADE AGAINST THE QUESTION PAPER AND ANSWER KEY:
Judge each answer against the OFFICIAL ANSWER KEY semantically: did the
student demonstrate the required understanding, not whether the wording
matches exactly. Award fair partial marks. Do not penalize spelling or
grammar unless the answer key says so. If a question was not attempted, award
0 and say so. Never invent an answer the student did not write.

TOTAL MAXIMUM MARKS FOR THE PAPER (set by the teacher): {max_marks}
The per-question maximum marks you report must come from the question paper
and should add up to {max_marks}. If the question paper offers choices
(attempt any N), report only the questions the student attempted that count
towards the total, so the per-question maximums still add up to {max_marks}.

STEP 4 - SELF-CHECK:
Confirm marks_awarded never exceeds max_marks for any question, the sum of
marks_awarded equals total_score, and total_score never exceeds {max_marks}.

STEP 5 - OUTPUT:
Return ONLY a single JSON object with exactly this shape (no extra keys, no
trailing commentary):

{{
  "total_score": <float>,
  "max_marks": {max_marks},
  "percentage": <float, total_score / max_marks * 100, rounded to 1 decimal>,
  "reading_confidence": "HIGH" | "MEDIUM" | "LOW",
  "questions": [
    {{
      "question_number": <int>,
      "marks_awarded": <float>,
      "max_marks": <float>,
      "transcribed_answer": <string>,
      "evaluation_reasoning": <string, why this score was given, referring to the answer key>,
      "strengths": <string, what the student got right>,
      "missing_concepts": <string, what was missing or incorrect; empty string if none>
    }}
  ],
  "overall_feedback": <string, 2-4 sentences of constructive overall feedback>
}}

Set "reading_confidence" to LOW if large portions of the handwriting were
illegible, MEDIUM if some words were unclear but the overall meaning was
recoverable, and HIGH if the handwriting was clear throughout.
If you cannot identify distinct question numbers, treat the whole page as
question_number 1.
"""


def _build_cached_student_prompt(subject, exam, max_marks, notes):
    notes_block = f"\nAdditional teacher marking notes:\n{notes}\n" if notes else ""
    return f"""Evaluate the newly attached STUDENT ANSWER SHEET using the cached QUESTION PAPER and OFFICIAL ANSWER KEY.\nSubject: {subject}\nExam: {exam}\nTotal Maximum Marks: {max_marks}\n{notes_block}\nTranscribe the handwriting question-by-question, award fair partial marks, and return ONLY the JSON schema defined in the cached instructions. Do not invent unreadable content; use [illegible]. This is a teacher-reviewable draft."""



def _build_blueprint_student_prompt(eval_session, blueprint):
    """Compact per-student grading prompt using the session's prepared text blueprint."""
    maximum = eval_session["maximum_marks"]
    notes = (eval_session.get("notes") or "").strip()
    notes_block = f"\nAdditional teacher marking notes:\n{notes}\n" if notes else ""
    return f"""You are Edu-AI, an expert examiner preparing a FIRST-PASS DRAFT for a teacher to review.

Subject: {eval_session['subject']}
Exam: {eval_session['exam']}
Total Maximum Marks entered by the teacher: {maximum}
{notes_block}
OFFICIAL GRADING BLUEPRINT (prepared from this session's Question Paper and Answer Key; treat as authoritative):
--- BEGIN BLUEPRINT ---
{blueprint[:18000]}
--- END BLUEPRINT ---

Evaluate the attached STUDENT ANSWER SHEET against this blueprint. Read the handwriting question-by-question, match answers to the question numbers, award fair partial marks, and do not award more than a question's stated maximum. Do not invent unreadable content; use [illegible]. Do not penalize spelling/grammar unless the blueprint requires it. If a question is unanswered, award zero and say so.

Return ONLY valid JSON (no Markdown, no extra prose) in exactly this shape:
{{
  "total_score": <number>,
  "max_marks": {maximum},
  "percentage": <number>,
  "reading_confidence": "HIGH" | "MEDIUM" | "LOW",
  "questions": [
    {{
      "question_number": <integer>,
      "marks_awarded": <number>,
      "max_marks": <number>,
      "transcribed_answer": <string>,
      "evaluation_reasoning": <string>,
      "strengths": <string>,
      "missing_concepts": <string>
    }}
  ],
  "overall_feedback": <string>
}}

The questions array must be non-empty and include the question numbers in the blueprint. Use the per-question maximums from the blueprint. Ensure the sum of marks_awarded equals total_score and total_score is between 0 and {maximum}. Percentage must equal total_score / {maximum} * 100 rounded to one decimal place. This is a teacher-reviewable draft, not an official final result."""


def _response_text(response):
    candidates = response.get("candidates") or []
    if not candidates:
        return ""
    parts = ((candidates[0].get("content") or {}).get("parts") or [])
    return "".join(str(part.get("text", "")) for part in parts if isinstance(part, dict)).strip()


def _parse_model_json(text):
    """Parse model JSON, tolerating harmless Markdown fences or leading prose."""
    value = (text or "").strip()
    if value.startswith("```"):
        value = value.split("\n", 1)[1] if "\n" in value else value[3:]
        if value.endswith("```"):
            value = value[:-3]
        value = value.strip()
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        start, end = value.find("{"), value.rfind("}")
        if start >= 0 and end > start:
            return json.loads(value[start:end + 1])
        raise


def _reference_docs_for_session(eval_session):
    """Load original Question Paper and Answer Key for the no-cache safety fallback."""
    docs = []
    for label, key in (("DOCUMENT: QUESTION PAPER", "question_paper"),
                       ("DOCUMENT: OFFICIAL ANSWER KEY", "answer_key")):
        data, ext = store.read_stored(eval_session.get(key))
        if not data:
            raise ValueError(f"Stored {label.lower()} is unavailable; start or update the session again.")
        mime = store.mime_for_ext(ext)
        if ext in store.REFERENCE_EXTS:
            try:
                data = preprocess_image_bytes(data)
                mime = "image/png"
            except Exception as exc:
                _log(f"WARN reference preprocessing failed for {key}; using original bytes: {exc}")
        docs.append((label, data, mime))
    return docs


def _ensure_reference_blueprint(eval_session, teacher_id):
    """Prepare a compact textual grading blueprint once, without Gemini cached-content quota."""
    existing = str(eval_session.get("gemini_reference_blueprint") or "").strip()
    if len(existing) >= 100:
        return existing, None
    if not config.GEMINI_API_KEY:
        return None, "GEMINI_API_KEY is not configured."

    try:
        docs = _reference_docs_for_session(eval_session)
    except Exception as exc:
        return None, str(exc)

    prep_prompt = f"""You are preparing a reusable grading reference for an academic paper-evaluation system.
Subject: {eval_session.get('subject', '')}
Exam: {eval_session.get('exam', '')}
Teacher-entered total maximum marks: {eval_session.get('maximum_marks', '')}
Additional teacher notes: {eval_session.get('notes', '') or 'None'}

Two reference images follow: the actual Question Paper and its Official Answer Key / Marking Scheme. Read both carefully and produce a compact, complete TEXT grading blueprint that can be reused to grade many students. Include every question and sub-question, each question/sub-question maximum where legible, answer-key concepts, accepted equivalent wording, and partial-mark allocation. Preserve question numbering. Do not grade a student. Do not invent unclear marks or answers; label unclear source information explicitly. The question totals should be consistent with the teacher-entered maximum of {eval_session.get('maximum_marks', '')}. Keep the blueprint compact (preferably under 8,000 characters) but do not omit grading-critical details. Return only the blueprint text."""

    parts = [{"text": prep_prompt}]
    for label, data, mime in docs:
        parts.append({"text": label})
        parts.append({"inline_data": {"mime_type": mime, "data": base64.b64encode(data).decode("ascii")}})

    errors = []
    tried = []
    for model_name in (FAST_EVAL_MODEL, FAST_EVAL_FALLBACK_MODEL, config.GEMINI_MODEL, config.GEMINI_FALLBACK_MODEL):
        model_name = _model_name(model_name)
        if not model_name or model_name in tried:
            continue
        tried.append(model_name)
        try:
            response = _rest_json("POST", _models_endpoint(model_name), {
                "contents": [{"role": "user", "parts": parts}],
                "generationConfig": {"temperature": 0.1, "maxOutputTokens": 3500},
            }, timeout=90)
            blueprint = _response_text(response)
            if len(blueprint) < 100:
                raise ValueError("Gemini returned an empty or incomplete grading blueprint.")
            blueprint = blueprint[:24000]
            store.sessions_coll().update_one(
                {"session_id": eval_session["session_id"], "teacher_id": teacher_id},
                {"$set": {
                    "gemini_reference_blueprint": blueprint,
                    "gemini_blueprint_model": model_name,
                    "gemini_blueprint_created_at": store.now_iso(),
                    "gemini_blueprint_error": "",
                    "gemini_cache_name": "",
                    "gemini_cache_model": "",
                    "gemini_cache_created_at": "",
                }}
            )
            eval_session["gemini_reference_blueprint"] = blueprint
            eval_session["gemini_blueprint_model"] = model_name
            _log(f"INFO prepared reference blueprint for session={eval_session['session_id']} model={model_name} chars={len(blueprint)}")
            return blueprint, None
        except Exception as exc:
            errors.append(f"{model_name}: {exc}")
            _log(f"WARN reference blueprint preparation failed on {model_name}: {exc}")

    error = "; ".join(errors) or "Could not prepare a grading blueprint."
    try:
        store.sessions_coll().update_one(
            {"session_id": eval_session["session_id"], "teacher_id": teacher_id},
            {"$set": {"gemini_blueprint_error": error}}
        )
    except Exception:
        pass
    return None, error


def _call_blueprint_gemini(file_bytes, mime_type, eval_session, teacher_id):
    """One student-sheet request using a compact session blueprint, when available."""
    blueprint, blueprint_error = _ensure_reference_blueprint(eval_session, teacher_id)
    if not blueprint:
        return None, blueprint_error

    prompt = _build_blueprint_student_prompt(eval_session, blueprint)
    payload = {
        "contents": [{"role": "user", "parts": [
            {"text": prompt},
            {"text": "DOCUMENT: STUDENT ANSWER SHEET (the paper to be evaluated)"},
            {"inline_data": {"mime_type": mime_type, "data": base64.b64encode(file_bytes).decode("ascii")}},
        ]}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "temperature": 0.1,
            "candidateCount": 1,
            "maxOutputTokens": 4096,
        },
    }
    errors = []
    tried = []
    for model_name in (eval_session.get("gemini_blueprint_model"), FAST_EVAL_MODEL,
                       FAST_EVAL_FALLBACK_MODEL, config.GEMINI_MODEL, config.GEMINI_FALLBACK_MODEL):
        model_name = _model_name(model_name)
        if not model_name or model_name in tried:
            continue
        tried.append(model_name)
        try:
            response = _rest_json("POST", _models_endpoint(model_name), payload, timeout=90)
            text = _response_text(response)
            if not text:
                raise ValueError("Empty response from Gemini.")
            result = _parse_model_json(text)
            if not isinstance(result, dict) or not isinstance(result.get("questions"), list) or not result["questions"]:
                raise ValueError("Model response is missing a non-empty 'questions' list.")
            return result, None
        except Exception as exc:
            errors.append(f"{model_name}: {exc}")
            _log(f"WARN blueprint Gemini call failed on {model_name}: {exc}")
    return None, "; ".join(errors) or "All blueprint-based Gemini attempts failed."


def _rest_json(method, url, payload=None, timeout=75):
    """Minimal stdlib-only Gemini REST helper; avoids another runtime dependency."""
    body = None
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": config.GEMINI_API_KEY,
    }
    if payload is not None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:1200]
        except Exception:
            pass
        raise RuntimeError(f"Gemini HTTP {exc.code}: {detail}") from exc
    if not raw:
        raise ValueError("Empty Gemini API response.")
    return json.loads(raw.decode("utf-8"))


def _model_name(model_name):
    value = str(model_name or "").strip()
    return value[7:] if value.startswith("models/") else value


def _models_endpoint(model_name):
    return f"{GEMINI_API_BASE}/models/{_model_name(model_name)}:generateContent"


def _cache_create_endpoint():
    return f"{GEMINI_API_BASE}/cachedContents"


def _cache_delete(cache_name):
    if not cache_name or not config.GEMINI_API_KEY:
        return
    try:
        _rest_json("DELETE", f"{GEMINI_API_BASE}/{cache_name.lstrip('/')}", timeout=20)
    except Exception as exc:
        _log(f"WARN could not delete Gemini cache {cache_name}: {exc}")


def _cache_system_instruction(subject, exam, max_marks, notes):
    notes_block = f"\nAdditional teacher marking notes:\n{notes}\n" if notes else ""
    return f"""You are Edu-AI, an expert academic examiner creating a FIRST-PASS DRAFT evaluation for a teacher.\n\nSubject: {subject}\nExam: {exam}\nTotal Maximum Marks: {max_marks}\n{notes_block}\nThe cached reference documents are the QUESTION PAPER and the OFFICIAL ANSWER KEY. Use them as the authoritative grading reference. A separate STUDENT ANSWER SHEET will be provided in each later request.\n\nFor each student answer sheet:\n1. Identify question numbers and the maximum marks from the question paper.\n2. Compare each answer semantically with the official answer key.\n3. Award fair partial marks. Never exceed a question's maximum.\n4. Transcribe the student's answer question-by-question; use [illegible] rather than guessing.\n5. Return a teacher-reviewable draft, not an official final mark.\n\nReturn ONLY valid JSON in exactly this shape:\n{{\n  \"total_score\": <float>,\n  \"max_marks\": {max_marks},\n  \"percentage\": <float>,\n  \"reading_confidence\": \"HIGH\" | \"MEDIUM\" | \"LOW\",\n  \"questions\": [\n    {{\n      \"question_number\": <int>,\n      \"marks_awarded\": <float>,\n      \"max_marks\": <float>,\n      \"transcribed_answer\": <string>,\n      \"evaluation_reasoning\": <string>,\n      \"strengths\": <string>,\n      \"missing_concepts\": <string>\n    }}\n  ],\n  \"overall_feedback\": <string>\n}}\n\nEnsure the sum of question marks equals total_score and total_score never exceeds {max_marks}."""


def _create_reference_cache(eval_session, model_name):
    """Create one reusable Gemini cache containing the session's two reference images."""
    if not config.GEMINI_API_KEY:
        return None, "GEMINI_API_KEY is not configured."

    docs = []
    for label, key in (("DOCUMENT: QUESTION PAPER", "question_paper"),
                       ("DOCUMENT: OFFICIAL ANSWER KEY", "answer_key")):
        data, ext = store.read_stored(eval_session.get(key))
        if not data:
            return None, f"Stored {label.lower()} is unavailable."
        # Reference images are normalized to PNG for predictable Gemini input.
        if ext in store.REFERENCE_EXTS:
            try:
                data = preprocess_image_bytes(data)
                mime = "image/png"
            except Exception as exc:
                _log(f"WARN reference preprocessing failed for {key}: {exc}")
                mime = store.mime_for_ext(ext)
        else:
            mime = store.mime_for_ext(ext)
        docs.append((label, mime, data))

    system_instruction = _cache_system_instruction(
        eval_session["subject"],
        eval_session["exam"],
        eval_session["maximum_marks"],
        eval_session.get("notes", ""),
    )

    contents = []
    for label, mime, data in docs:
        contents.append({
            "role": "user",
            "parts": [
                {"text": label},
                {"inline_data": {"mime_type": mime, "data": base64.b64encode(data).decode("ascii")}},
            ],
        })

    payload = {
        "model": f"models/{_model_name(model_name)}",
        "contents": contents,
        "system_instruction": {"parts": [{"text": system_instruction}]},
        "ttl": FAST_EVAL_CACHE_TTL,
    }

    try:
        response = _rest_json("POST", _cache_create_endpoint(), payload, timeout=90)
        cache_name = response.get("name")
        if not cache_name:
            raise ValueError("Gemini did not return a cache name.")
        return cache_name, None
    except Exception as exc:
        _log(f"WARN Gemini reference cache creation failed for {model_name}: {exc}")
        return None, str(exc)


def _ensure_session_cache(eval_session, teacher_id):
    """Return (cache_name, model_name, error); create/cache only when needed."""
    cache_name = eval_session.get("gemini_cache_name")
    cache_model = eval_session.get("gemini_cache_model")
    if cache_name and cache_model:
        return cache_name, cache_model, None

    errors = []
    for model_name in (FAST_EVAL_MODEL, FAST_EVAL_FALLBACK_MODEL):
        if not model_name:
            continue
        cache_name, err = _create_reference_cache(eval_session, model_name)
        if cache_name:
            store.sessions_coll().update_one(
                {"session_id": eval_session["session_id"], "teacher_id": teacher_id},
                {"$set": {
                    "gemini_cache_name": cache_name,
                    "gemini_cache_model": _model_name(model_name),
                    "gemini_cache_created_at": store.now_iso(),
                    "gemini_cache_error": "",
                }}
            )
            eval_session["gemini_cache_name"] = cache_name
            eval_session["gemini_cache_model"] = _model_name(model_name)
            return cache_name, _model_name(model_name), None
        errors.append(f"{model_name}: {err}")

    return None, None, "; ".join(errors) or "Could not prepare AI reference cache."


def _call_fast_cached_gemini(prompt, file_bytes, mime_type, eval_session, teacher_id):
    """Fast path: only the student paper is sent in the live request; references stay cached."""
    cache_name, model_name, cache_error = _ensure_session_cache(eval_session, teacher_id)
    if not cache_name:
        return None, cache_error, False

    payload = {
        "contents": [{
            "role": "user",
            "parts": [
                {"text": prompt},
                {"inline_data": {
                    "mime_type": mime_type,
                    "data": base64.b64encode(file_bytes).decode("ascii"),
                }},
            ],
        }],
        "cachedContent": cache_name,
        "generationConfig": {
            "responseMimeType": "application/json",
            "temperature": 0.1,
            "candidateCount": 1,
            "maxOutputTokens": 4096,
        },
    }

    try:
        response = _rest_json("POST", _models_endpoint(model_name), payload, timeout=90)
        text = ""
        candidates = response.get("candidates") or []
        if candidates:
            parts = ((candidates[0].get("content") or {}).get("parts") or [])
            text = "".join(str(part.get("text", "")) for part in parts if isinstance(part, dict))
        text = text.strip()
        if not text:
            raise ValueError("Empty response from fast Gemini model.")
        return json.loads(text), None, True
    except Exception as exc:
        _log(f"WARN fast cached Gemini call failed on {model_name}: {exc}")
        # A cache can expire before a teacher finishes a long session. Clear
        # only this session's cached reference and recreate it once, so the
        # teacher does not fall back to the slow legacy path unnecessarily.
        try:
            store.sessions_coll().update_one(
                {"session_id": eval_session["session_id"], "teacher_id": teacher_id},
                {"$set": {"gemini_cache_name": "", "gemini_cache_model": "", "gemini_cache_created_at": ""}}
            )
            eval_session["gemini_cache_name"] = ""
            eval_session["gemini_cache_model"] = ""
            cache_name2, model_name2, retry_error = _ensure_session_cache(eval_session, teacher_id)
            if cache_name2:
                payload["cachedContent"] = cache_name2
                retry_response = _rest_json("POST", _models_endpoint(model_name2), payload, timeout=90)
                retry_text = ""
                retry_candidates = retry_response.get("candidates") or []
                if retry_candidates:
                    retry_parts = ((retry_candidates[0].get("content") or {}).get("parts") or [])
                    retry_text = "".join(str(part.get("text", "")) for part in retry_parts if isinstance(part, dict))
                retry_text = retry_text.strip()
                if not retry_text:
                    raise ValueError("Empty response after refreshing the AI reference cache.")
                return json.loads(retry_text), None, True
            return None, f"{exc}; cache refresh failed: {retry_error}", True
        except Exception as retry_exc:
            _log(f"WARN fast Gemini cache refresh failed: {retry_exc}")
            return None, str(retry_exc), True


def _call_legacy_gemini(prompt, file_bytes, mime_type, reference_docs=None):
    """Backward-compatible fallback using the existing google-generativeai package."""
    if not config.GEMINI_API_KEY:
        return None, "GEMINI_API_KEY is not configured."
    try:
        import google.generativeai as genai
        genai.configure(api_key=config.GEMINI_API_KEY)
    except Exception as exc:
        _log(f"ERROR Gemini legacy package unavailable: {exc}")
        return None, "google-generativeai is not installed."

    contents = [prompt]
    if reference_docs:
        for label, doc_bytes, doc_mime in reference_docs:
            contents.append(label)
            contents.append({"mime_type": doc_mime, "data": doc_bytes})
    contents.append("DOCUMENT: STUDENT ANSWER SHEET (the paper to be evaluated)")
    contents.append({"mime_type": mime_type, "data": file_bytes})

    last_error = None
    for model_name in (FAST_EVAL_MODEL, FAST_EVAL_FALLBACK_MODEL, config.GEMINI_MODEL, config.GEMINI_FALLBACK_MODEL):
        if not model_name:
            continue
        try:
            model = genai.GenerativeModel(model_name)
            response = model.generate_content(
                contents,
                generation_config={
                    "response_mime_type": "application/json",
                    "temperature": 0.15,
                    "candidate_count": 1,
                },
            )
            text = (response.text or "").strip()
            if not text:
                raise ValueError("Empty response from model.")
            return json.loads(text), None
        except Exception as exc:
            last_error = exc
            _log(f"WARN legacy Gemini call failed on {model_name}: {exc}")
            continue
    return None, f"All Gemini model attempts failed: {last_error}"


def _call_gemini(prompt, file_bytes, mime_type, reference_docs=None, eval_session=None, teacher_id=None):
    """Use optional context cache, then reusable text blueprint, then full-document fallback."""
    if eval_session is not None and teacher_id:
        if PAPER_EVAL_USE_CONTEXT_CACHE:
            result, error, _cache_attempted = _call_fast_cached_gemini(
                prompt, file_bytes, mime_type, eval_session, teacher_id
            )
            if isinstance(result, dict) and isinstance(result.get("questions"), list) and result.get("questions"):
                return result, None
            _log(f"WARN cached evaluator unavailable or returned an invalid result; switching to blueprint path: {error or 'missing questions list'}")

        # Default for free-tier projects: no cached-content API calls. Prepare
        # the reference blueprint once, then send only that text plus the student's sheet.
        result, blueprint_error = _call_blueprint_gemini(
            file_bytes, mime_type, eval_session, teacher_id
        )
        if result is not None:
            return result, None
        _log(f"WARN blueprint evaluator failed; falling back to full reference documents: {blueprint_error}")

        # Critical safety fallback: do not use the cached-only prompt without
        # cached references. Send the actual question paper and answer key.
        try:
            reference_docs = reference_docs or _reference_docs_for_session(eval_session)
        except Exception as exc:
            return None, f"Could not load the session Question Paper and Answer Key: {exc}"
        notes = (eval_session.get("notes") or "").strip()
        full_prompt = _build_session_prompt(
            eval_session["subject"], eval_session["exam"],
            float(eval_session["maximum_marks"]), notes
        )
        return _call_legacy_gemini(full_prompt, file_bytes, mime_type, reference_docs)

    return _call_legacy_gemini(prompt, file_bytes, mime_type, reference_docs)


def _validate_and_normalize(result, max_marks):
    if not isinstance(result, dict):
        raise ValueError("Model response was not a JSON object.")

    questions = result.get("questions")
    if not isinstance(questions, list) or not questions:
        raise ValueError("Model response is missing a non-empty 'questions' list.")

    normalized_questions = []
    running_total = 0.0
    for i, q in enumerate(questions):
        if not isinstance(q, dict):
            raise ValueError(f"Question entry {i} is not an object.")
        try:
            q_number = int(q.get("question_number", i + 1))
        except (TypeError, ValueError):
            q_number = i + 1
        try:
            q_max = float(q.get("max_marks", 0))
        except (TypeError, ValueError):
            q_max = 0.0
        try:
            q_awarded = float(q.get("marks_awarded", 0))
        except (TypeError, ValueError):
            q_awarded = 0.0

        # Clamp so a hallucinated over-award can never inflate the total.
        q_awarded = max(0.0, min(q_awarded, q_max if q_max > 0 else q_awarded))
        running_total += q_awarded

        normalized_questions.append({
            "question_number": q_number,
            "marks_awarded": round(q_awarded, 2),
            "max_marks": round(q_max, 2),
            "transcribed_answer": str(q.get("transcribed_answer", "")).strip(),
            "evaluation_reasoning": str(q.get("evaluation_reasoning", "")).strip(),
            "strengths": str(q.get("strengths", "")).strip(),
            "missing_concepts": str(q.get("missing_concepts", "")).strip(),
        })

    total_score = min(round(running_total, 2), max_marks)
    percentage = round((total_score / max_marks) * 100, 1) if max_marks else 0.0

    confidence = str(result.get("reading_confidence", "MEDIUM")).upper()
    if confidence not in ("HIGH", "MEDIUM", "LOW"):
        confidence = "MEDIUM"

    return {
        "total_score": total_score,
        "max_marks": max_marks,
        "percentage": percentage,
        "reading_confidence": confidence,
        "questions": normalized_questions,
        "overall_feedback": str(result.get("overall_feedback", "")).strip(),
    }


# --------------------------------------------------------------------------
# Route
# --------------------------------------------------------------------------
@evaluator_bp.route("/api/evaluator/grade", methods=["POST"])
def grade_paper():
    # TEACHER-ONLY (same inline-check pattern chatbot_handler.py uses for its
    # JSON API routes). Students used to be able to self-check a practice
    # answer here; that workflow has been removed.
    role = session.get("role")
    if role not in ("teacher", "student"):
        return jsonify({"error": "Please log in to use the paper evaluator."}), 401
    if role != "teacher":
        return jsonify({"error": "Paper evaluation is available to teachers only."}), 403
    who = session.get("teacher_id") or "unknown"

    try:
        uploaded_file = request.files.get("file")
        rubric = (request.form.get("rubric") or "").strip()
        raw_max_marks = request.form.get("max_marks")
        session_id = (request.form.get("session_id") or "").strip()
        eval_session = None
        reference_docs = None

        if uploaded_file is None or uploaded_file.filename == "":
            return jsonify({"error": "Please attach a scanned answer sheet (image or PDF)."}), 400

        if session_id:
            # Evaluation-session mode: the question paper, answer key, subject,
            # exam and teacher-entered Total Maximum Marks were stored once when
            # the session was started; only the answer sheet is sent per student.
            eval_session = store.get_session_for_teacher(session_id, who)
            if not eval_session:
                return jsonify({
                    "error": "Evaluation session not found. Please start a new evaluation session."
                }), 400
            raw_max_marks = eval_session["maximum_marks"]
        elif not rubric:
            return jsonify({"error": "Please provide a rubric or answer key to grade against."}), 400

        try:
            max_marks = _parse_max_marks(raw_max_marks)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

        ext = _extension(uploaded_file.filename)
        if ext not in ALLOWED_EXTENSIONS:
            return jsonify({
                "error": f"Unsupported file type '.{ext}'. Please upload a PNG, JPG, or PDF."
            }), 400

        file_bytes = uploaded_file.read()
        if not file_bytes:
            return jsonify({"error": "Uploaded file is empty."}), 400
        if len(file_bytes) > MAX_FILE_SIZE_BYTES:
            return jsonify({"error": "File is too large. Please upload a file under 15MB."}), 400

        if ext in ALLOWED_IMAGE_EXTENSIONS:
            try:
                processed_bytes = preprocess_image_bytes(file_bytes)
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 400
            mime_type = "image/png"
        else:
            # PDFs go to Gemini as-is (native PDF understanding); CLAHE
            # preprocessing only applies to raster images.
            processed_bytes = file_bytes
            mime_type = "application/pdf"

        if eval_session:
            notes = "\n".join(n for n in (eval_session.get("notes", ""), rubric) if n)
            prompt = _build_cached_student_prompt(
                eval_session["subject"], eval_session["exam"], max_marks, notes
            )
            # Load real references up front so a no-cache fallback never grades
            # with only a student image and an instruction to use nonexistent cache.
            try:
                reference_docs = _reference_docs_for_session(eval_session)
            except Exception as exc:
                _log(f"WARN could not preload references for session={session_id}: {exc}")
        else:
            prompt = _build_prompt(rubric, max_marks)
        raw_result, gemini_error = _call_gemini(
            prompt, processed_bytes, mime_type, reference_docs, eval_session=eval_session, teacher_id=who
        )

        if raw_result is None:
            _log(f"ERROR grading failed for {role}={who}: {gemini_error}")
            return jsonify({
                "error": (
                    "The AI grading service is currently unavailable. "
                    "Ask your administrator to set GEMINI_API_KEY and install "
                    "google-generativeai to enable paper scanning."
                )
            }), 503

        try:
            result = _validate_and_normalize(raw_result, max_marks)
        except ValueError as exc:
            _log(f"ERROR malformed model response for {role}={who}: {exc}")
            return jsonify({
                "error": "The AI response could not be parsed. Please try again with a clearer scan."
            }), 502

        _log(
            f"SUCCESS graded paper role={role} id={who} "
            f"score={result['total_score']}/{result['max_marks']} "
            f"confidence={result['reading_confidence']}"
        )
        return jsonify(result), 200

    except Exception as exc:  # noqa: BLE001 - final safety net, always log + JSON
        _log(f"ERROR unhandled exception for {role}={who}: {exc}")
        return jsonify({"error": "Something went wrong while grading the paper. Please try again."}), 500


# ==========================================================================
# EVALUATION SESSIONS + EVALUATED PAPERS (teacher-confirmed records)
# ==========================================================================
# Teacher side  : /api/evaluator/students | grade-scale | session | finalize |
#                 records
# Student side  : /api/evaluator/student/papers  (own College ID only,
#                 teacher-final data only - see store.student_view)
# --------------------------------------------------------------------------
def _teacher_or_error():
    """Returns (teacher_id, None) or (None, (json_response, status))."""
    role = session.get("role")
    if role != "teacher":
        if role == "student":
            return None, (jsonify({"error": "Available to teachers only."}), 403)
        return None, (jsonify({"error": "Please log in."}), 401)
    return session.get("teacher_id") or "unknown", None


def _student_or_error():
    """Returns (college_id, None) or (None, (json_response, status))."""
    if session.get("role") != "student" or not session.get("college_id"):
        return None, (jsonify({"error": "Please log in as a student."}), 401)
    return session["college_id"], None


def _send_stored(file_ref, fallback_name):
    """Serve a stored upload inline, never cached, never content-sniffed."""
    full = store.resolve_stored_path((file_ref or {}).get("path"))
    if not full:
        return jsonify({"error": "File not found."}), 404
    ext = os.path.splitext(full)[1].lstrip(".").lower()
    resp = send_file(
        full,
        mimetype=store.mime_for_ext(ext),
        as_attachment=False,
        download_name=(file_ref or {}).get("filename") or fallback_name,
        max_age=0,
    )
    resp.headers["Cache-Control"] = "private, no-store"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


# ---------------------------- teacher: lookups -----------------------------
@evaluator_bp.route("/api/evaluator/students", methods=["GET"])
def evaluator_students():
    _teacher, err = _teacher_or_error()
    if err:
        return err
    # READ-ONLY: only College ID + name leave the server (no hashes / results).
    rows = [
        {"college_id": s.get("college_id", ""), "name": s.get("name", "")}
        for s in get_collection("students").find()
        if s.get("college_id")
    ]
    rows.sort(key=lambda r: r["college_id"])
    return jsonify(rows)


@evaluator_bp.route("/api/evaluator/grade-scale", methods=["GET"])
def evaluator_grade_scale():
    """The existing ARMS grade scale, so the browser preview matches the server."""
    _teacher, err = _teacher_or_error()
    if err:
        return err
    scale = sorted(config.DEFAULT_GRADE_SCALE, key=lambda x: -x[0])
    return jsonify([{"min": t, "grade": letter} for t, letter, _pt in scale])


# ---------------------------- teacher: sessions ----------------------------
@evaluator_bp.route("/api/evaluator/session", methods=["POST"])
def evaluator_session_save():
    """
    Start an evaluation session (question paper + answer key + subject + exam +
    Total Maximum Marks), or - when session_id is sent - update it. On update,
    a file is only replaced if a new one is attached; previously saved files are
    kept on disk so earlier finalized evaluations still point at their originals.
    """
    teacher_id, err = _teacher_or_error()
    if err:
        return err
    try:
        subject = store.clean_text(request.form.get("subject"), 120)
        exam = store.clean_text(request.form.get("exam"), 120)
        notes = store.clean_text(request.form.get("notes"), 4000)
        if not subject:
            return jsonify({"error": "Please enter the subject."}), 400
        if not exam:
            return jsonify({"error": "Please enter the examination."}), 400
        try:
            max_marks = store.parse_max_marks(request.form.get("max_marks"))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

        session_id = (request.form.get("session_id") or "").strip()
        existing = store.get_session_for_teacher(session_id, teacher_id) if session_id else None
        if session_id and not existing:
            return jsonify({"error": "Evaluation session not found. Please start a new one."}), 400

        files = {}
        for field, key, label in (
            ("question_paper", "question_paper", "Question Paper"),
            ("answer_key", "answer_key", "Answer Key"),
        ):
            upload = request.files.get(field)
            has_upload = upload is not None and upload.filename
            if not has_upload:
                if existing:
                    continue  # keep the saved file
                return jsonify({"error": f"Please attach the {label} (JPG or PNG)."}), 400
            try:
                data, ext, display = store.read_and_validate_upload(
                    upload, store.REFERENCE_EXTS, label
                )
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 400
            files[key] = (data, ext, display)

        sid = existing["session_id"] if existing else store.new_session_id()
        refs = {}
        for key, (data, ext, display) in files.items():
            refs[key] = {
                "path": store.save_file(f"sessions/{sid}", data, ext),
                "filename": display,
            }

        now = store.now_iso()
        if existing:
            update = {"subject": subject, "exam": exam, "maximum_marks": max_marks,
                      "notes": notes, "updated_at": now}
            update.update(refs)
            # Any session edit can change the grading context. Never reuse an
            # old cache after a reference document or marking rule changes.
            update.update({
                "gemini_cache_name": "",
                "gemini_cache_model": "",
                "gemini_cache_created_at": "",
                "gemini_cache_error": "",
                "gemini_reference_blueprint": "",
                "gemini_blueprint_model": "",
                "gemini_blueprint_created_at": "",
                "gemini_blueprint_error": "",
            })
            store.sessions_coll().update_one({"session_id": sid}, {"$set": update})
            doc = store.sessions_coll().find_one({"session_id": sid})
        else:
            doc = {
                "session_id": sid,
                "teacher_id": teacher_id,
                "subject": subject,
                "exam": exam,
                "maximum_marks": max_marks,
                "notes": notes,
                "question_paper": refs["question_paper"],
                "answer_key": refs["answer_key"],
                "gemini_cache_name": "",
                "gemini_cache_model": "",
                "gemini_cache_created_at": "",
                "gemini_cache_error": "",
                "gemini_reference_blueprint": "",
                "gemini_blueprint_model": "",
                "gemini_blueprint_created_at": "",
                "gemini_blueprint_error": "",
                "created_at": now,
                "updated_at": now,
            }
            store.sessions_coll().insert_one(doc)

        _log(f"SESSION {'updated' if existing else 'started'} id={sid} teacher={teacher_id} "
             f"subject={subject!r} exam={exam!r} max={max_marks}")

        # Prepare reusable AI context once per session. Context caching is opt-in
        # because some Gemini Free Tier projects have a documented zero cache quota.
        # The compact text blueprint is the default and avoids repeated reference images.
        if config.GEMINI_API_KEY:
            if PAPER_EVAL_USE_CONTEXT_CACHE:
                cache_name, cache_model, cache_error = _ensure_session_cache(doc, teacher_id)
                if cache_error:
                    _log(f"WARN session AI cache not ready id={sid}: {cache_error}")
                    blueprint, blueprint_error = _ensure_reference_blueprint(doc, teacher_id)
                    if blueprint_error:
                        _log(f"WARN session text blueprint not ready id={sid}: {blueprint_error}")
            else:
                blueprint, blueprint_error = _ensure_reference_blueprint(doc, teacher_id)
                if blueprint_error:
                    _log(f"WARN session text blueprint not ready id={sid}: {blueprint_error}")
            doc = store.sessions_coll().find_one({"session_id": sid}) or doc

        public = store.session_public(doc)
        public["ai_reference_status"] = "ready" if (doc.get("gemini_cache_name") or doc.get("gemini_reference_blueprint")) else ("retry_on_first_ai" if config.GEMINI_API_KEY else "not_configured")
        return jsonify({"session": public}), 200
    except Exception as exc:  # noqa: BLE001
        _log(f"ERROR session save failed: {exc}")
        return jsonify({"error": "Could not save the evaluation session. Please try again."}), 500


@evaluator_bp.route("/api/evaluator/session/<session_id>", methods=["GET"])
def evaluator_session_get(session_id):
    teacher_id, err = _teacher_or_error()
    if err:
        return err
    sess = store.get_session_for_teacher(session_id, teacher_id)
    if not sess:
        return jsonify({"error": "Evaluation session not found."}), 404
    return jsonify({"session": store.session_public(sess)})


@evaluator_bp.route("/api/evaluator/session/<session_id>/file/<kind>", methods=["GET"])
def evaluator_session_file(session_id, kind):
    teacher_id, err = _teacher_or_error()
    if err:
        return err
    if kind not in ("question_paper", "answer_key"):
        return jsonify({"error": "Unknown document."}), 404
    sess = store.get_session_for_teacher(session_id, teacher_id)
    if not sess:
        return jsonify({"error": "Evaluation session not found."}), 404
    return _send_stored(sess[kind], kind)


# ---------------------------- teacher: finalize ----------------------------
@evaluator_bp.route("/api/evaluator/finalize", methods=["POST"])
def evaluator_finalize():
    """
    Saves the TEACHER-APPROVED evaluation. Marks, total, percentage and grade are
    recomputed here; the AI draft (if any) is stored teacher-side only and is
    never averaged with, or substituted for, the teacher's marks.
    """
    teacher_id, err = _teacher_or_error()
    if err:
        return err
    try:
        sess = store.get_session_for_teacher(request.form.get("session_id"), teacher_id)
        if not sess:
            return jsonify({"error": "Evaluation session not found. Please start a new one."}), 400

        college_id = (request.form.get("college_id") or "").strip()
        student = get_collection("students").find_one({"college_id": college_id}) if college_id else None
        if not student:
            return jsonify({
                "error": "That College ID was not found in ARMS. Please pick a student from the list."
            }), 400

        mode_raw = (request.form.get("mode") or "").strip().lower()
        if mode_raw not in ("ai", "manual"):
            return jsonify({"error": "Unknown evaluation mode."}), 400
        mode = store.MODE_AI if mode_raw == "ai" else store.MODE_MANUAL

        try:
            questions_in = json.loads(request.form.get("questions") or "[]")
        except ValueError:
            return jsonify({"error": "Question marks were not in a valid format."}), 400
        try:
            questions, total, percentage, grade = store.compute_final(
                questions_in, sess["maximum_marks"]
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

        ai_evaluation = None
        if mode == store.MODE_AI:
            try:
                ai_evaluation = store.sanitize_ai_evaluation(
                    json.loads(request.form.get("ai_evaluation") or "null")
                )
            except ValueError:
                ai_evaluation = None
            if ai_evaluation is None:
                return jsonify({"error": "The AI draft is missing. Please run Edu-AI again."}), 400

        try:
            sheet_bytes, sheet_ext, sheet_name = store.read_and_validate_upload(
                request.files.get("answer_sheet"), store.ANSWER_SHEET_EXTS, "Student Answer Sheet"
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

        feedback = store.clean_text(request.form.get("teacher_feedback"), 4000)

        duplicate = store.find_active_duplicate(college_id, sess["subject"], sess["exam"])
        replace = request.form.get("replace") == "1"
        if duplicate and not replace:
            return jsonify({
                "error": (
                    f"{student.get('name', college_id)} already has a finalized "
                    f"evaluation for {sess['subject']} - {sess['exam']}."
                ),
                "duplicate": True,
                "existing": store.teacher_summary(duplicate),
            }), 409

        record_id = store.new_record_id()
        record = {
            "record_id": record_id,
            "college_id": college_id,
            "student_name": student.get("name", ""),
            "subject": sess["subject"],
            "exam": sess["exam"],
            "maximum_marks": sess["maximum_marks"],
            "session_id": sess["session_id"],
            "teacher_id": teacher_id,
            "teacher_name": session.get("name"),
            "question_paper": dict(sess["question_paper"]),
            "answer_key": dict(sess["answer_key"]),
            "student_answer_sheet": {
                "path": store.save_file("answer_sheets", sheet_bytes, sheet_ext),
                "filename": sheet_name,
            },
            "evaluation_mode": mode,
            "ai_evaluation": ai_evaluation,
            "teacher_evaluation": {
                "questions": questions,
                "total_score": total,
                "max_marks": sess["maximum_marks"],
                "percentage": percentage,
            },
            "final_marks": total,
            "percentage": percentage,
            "grade": grade,
            "teacher_feedback": feedback,
            "status": store.STATUS_AI if mode == store.MODE_AI else store.STATUS_MANUAL,
            "created_at": store.now_iso(),
        }
        store.records_coll().insert_one(record)
        if duplicate:
            store.mark_superseded(duplicate["record_id"])

        _log(f"FINALIZED record={record_id} teacher={teacher_id} college_id={college_id} "
             f"mode={mode!r} marks={total}/{sess['maximum_marks']}"
             f"{' (replaced ' + duplicate['record_id'] + ')' if duplicate else ''}")
        return jsonify({"record": store.teacher_summary(record)}), 201
    except Exception as exc:  # noqa: BLE001
        _log(f"ERROR finalize failed: {exc}")
        return jsonify({"error": "Could not save the evaluation. Please try again."}), 500


# ---------------------------- teacher: archive -----------------------------
@evaluator_bp.route("/api/evaluator/records", methods=["GET"])
def evaluator_records():
    teacher_id, err = _teacher_or_error()
    if err:
        return err
    rows = []
    for rec in store.records_coll().find():
        row = store.teacher_summary(rec)
        # Deletion is limited to the teacher who created the record.
        row["can_delete"] = rec.get("teacher_id") == teacher_id
        rows.append(row)
    rows.sort(key=lambda r: r["created_at"], reverse=True)
    response = jsonify(rows)
    response.headers["Cache-Control"] = "private, no-store"
    return response


@evaluator_bp.route("/api/evaluator/records/<record_id>", methods=["GET"])
def evaluator_record_detail(record_id):
    _teacher, err = _teacher_or_error()
    if err:
        return err
    rec = store.records_coll().find_one({"record_id": record_id})
    if not rec:
        return jsonify({"error": "Evaluation not found."}), 404
    return jsonify(store.teacher_detail(rec))


@evaluator_bp.route("/api/evaluator/records/<record_id>", methods=["DELETE"])
def evaluator_record_delete(record_id):
    """Delete one teacher-owned evaluation from both teacher and student archives."""
    teacher_id, err = _teacher_or_error()
    if err:
        return err

    status, rec, cleanup_ok = store.delete_evaluation_record(record_id, teacher_id)
    if status == "not_found":
        return jsonify({"error": "Evaluation not found; it may already have been deleted."}), 404
    if status == "forbidden":
        return jsonify({"error": "You can delete only evaluations created by your teacher account."}), 403

    _log(f"DELETED evaluation record={record_id} teacher={teacher_id} "
         f"college_id={rec.get('college_id', '')}")
    if not cleanup_ok:
        _log(f"WARN evaluation record={record_id} deleted but its unique answer-sheet file could not be removed")

    return jsonify({
        "ok": True,
        "record_id": record_id,
        "message": "Evaluation deleted from the teacher and student archives.",
        "file_cleanup_warning": not cleanup_ok,
    }), 200


@evaluator_bp.route("/api/evaluator/records/<record_id>/file/<kind>", methods=["GET"])
def evaluator_record_file(record_id, kind):
    _teacher, err = _teacher_or_error()
    if err:
        return err
    field = {
        "answer_sheet": "student_answer_sheet",
        "question_paper": "question_paper",
        "answer_key": "answer_key",
    }.get(kind)
    rec = store.records_coll().find_one({"record_id": record_id})
    if not field or not rec:
        return jsonify({"error": "File not found."}), 404
    return _send_stored(rec.get(field), kind)


# ---------------------------- student: own papers --------------------------
@evaluator_bp.route("/api/evaluator/student/papers", methods=["GET"])
def evaluator_student_papers():
    """Strictly the logged-in student's own finalized evaluations."""
    college_id, err = _student_or_error()
    if err:
        return err
    rows = [
        store.student_view(r)
        for r in store.records_coll().find({"college_id": college_id})
        if r.get("status") != store.STATUS_SUPERSEDED
    ]
    rows.sort(key=lambda r: r["created_at"], reverse=True)
    response = jsonify(rows)
    response.headers["Cache-Control"] = "private, no-store"
    return response


@evaluator_bp.route("/api/evaluator/student/papers/<record_id>/file", methods=["GET"])
def evaluator_student_paper_file(record_id):
    """The student's own saved answer sheet. Other students' ids return 404."""
    college_id, err = _student_or_error()
    if err:
        return err
    rec = store.records_coll().find_one({"record_id": record_id, "college_id": college_id})
    if not rec or rec.get("status") == store.STATUS_SUPERSEDED:
        return jsonify({"error": "File not found."}), 404
    return _send_stored(rec.get("student_answer_sheet"), "answer-sheet")
