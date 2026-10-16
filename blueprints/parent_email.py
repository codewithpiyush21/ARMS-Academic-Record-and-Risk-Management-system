"""Parent performance alert email feature."""

import re
import smtplib
from email.message import EmailMessage

from flask import Blueprint, jsonify, request

import config
from blueprints.auth import login_required
from blueprints.project_handler import load_project
from blueprints.student_predictor import live_at_risk_preview
from calc_engine import compute_sheet

parent_email_bp = Blueprint("parent_email", __name__)

EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


def _normalise_email(value):
    if value is None:
        return ""
    value = str(value).strip()
    return value if EMAIL_RE.match(value) else ""


def get_parent_email(student):
    """Read the parent email from the saved student record, never from the browser."""
    direct_keys = ("father_email", "parent_email", "email")
    for key in direct_keys:
        email = _normalise_email(student.get(key))
        if email:
            return email

    meta = student.get("meta") or {}
    for key, value in meta.items():
        normalized = str(key).strip().lower().replace("_", " ")
        if normalized in {"father email", "parent email", "email id", "parent e mail", "father e mail"}:
            email = _normalise_email(value)
            if email:
                return email
    return ""


def _smtp_send(to_email, subject, body):
    if not config.SMTP_USERNAME or not config.SMTP_PASSWORD:
        raise RuntimeError("Email is not configured. Set SMTP_USERNAME and SMTP_PASSWORD in .env.")

    msg = EmailMessage()
    msg["From"] = config.EMAIL_FROM or config.SMTP_USERNAME
    msg["To"] = to_email
    msg["Subject"] = subject
    msg.set_content(body)

    if config.SMTP_USE_SSL:
        with smtplib.SMTP_SSL(config.SMTP_HOST, config.SMTP_PORT, timeout=20) as smtp:
            smtp.login(config.SMTP_USERNAME, config.SMTP_PASSWORD)
            smtp.send_message(msg)
    else:
        with smtplib.SMTP(config.SMTP_HOST, config.SMTP_PORT, timeout=20) as smtp:
            smtp.ehlo()
            smtp.starttls()
            smtp.ehlo()
            smtp.login(config.SMTP_USERNAME, config.SMTP_PASSWORD)
            smtp.send_message(msg)


def _find_at_risk_student(project, student_id):
    students = project.get("students", [])
    student = next((s for s in students if str(s.get("student_id")) == str(student_id)), None)
    if not student:
        return None, None

    rows = compute_sheet(students, project.get("subjects", []))
    risk_list = live_at_risk_preview(rows)
    risk = next((r for r in risk_list if str(r.get("student_id")) == str(student_id)), None)
    return student, risk


def _send_alert(project_id, student_id, to_email=None):
    project = load_project(project_id)
    if not project:
        return None, "Project not found.", 404

    student, risk = _find_at_risk_student(project, student_id)
    if not student:
        return None, "Student not found in this project.", 404
    if not risk:
        return None, "This student is not currently flagged as at-risk.", 400

    email = _normalise_email(to_email) if to_email else get_parent_email(student)
    if not email:
        return None, "No valid parent/father email is saved for this student.", 400

    subject = f"Academic Performance Alert – {student.get('name', student_id)}"
    body = f"""Dear Parent,

This is to inform you that your ward's recent academic performance requires attention.

Student: {student.get('name', '')}
College ID: {student.get('student_id', '')}
Average Performance: {risk.get('percentage', 0)}%
Average Attendance: {risk.get('attendance') if risk.get('attendance') is not None else 'N/A'}%
Risk Level: {risk.get('risk_level', '')}

We request you to discuss the student's recent academic performance and attendance with them and encourage timely improvement.

Regards,
Academic Record and Management System
"""

    try:
        _smtp_send(email, subject, body)
    except Exception as exc:
        return None, f"Could not send email: {exc}", 502

    return {"ok": True, "student_id": student_id, "email": email}, None, 200


@parent_email_bp.route("/api/email/at-risk", methods=["POST"])
@login_required
def send_at_risk_email():
    payload = request.get_json(force=True) or {}
    project_id = str(payload.get("project_id", "")).strip()
    student_id = str(payload.get("student_id", "")).strip()
    if not project_id or not student_id:
        return jsonify({"error": "project_id and student_id are required."}), 400

    result, error, status = _send_alert(project_id, student_id)
    if error:
        return jsonify({"error": error}), status
    return jsonify(result)


@parent_email_bp.route("/api/email/manual", methods=["POST"])
@login_required
def send_manual_parent_email():
    payload = request.get_json(force=True) or {}
    project_id = str(payload.get("project_id", "")).strip()
    student_id = str(payload.get("student_id", "")).strip()
    email = _normalise_email(payload.get("father_email"))

    if not project_id or not student_id or not email:
        return jsonify({"error": "project_id, student_id and a valid father/parent email are required."}), 400

    result, error, status = _send_alert(project_id, student_id, email)
    if error:
        return jsonify({"error": error}), status
    return jsonify(result)
