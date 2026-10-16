"""
Valuation Studio Module (valuation_studio.py)
---------------------------------------------
Dedicated full-screen Valuation Studio for step-by-step and question-by-question
evaluation of student answer sheets, live rubric scoring, at-risk detection,
and formatted Excel report generation.
"""

import io
import json
import os
import re
from datetime import datetime
from werkzeug.utils import secure_filename

import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter

from flask import (
    Blueprint,
    request,
    jsonify,
    render_template,
    redirect,
    url_for,
    flash,
    send_file,
    current_app,
)

import config
from blueprints.auth import login_required
from blueprints.project_handler import (
    load_project,
    save_project,
    list_projects,
    _safe_project_path,
)
from calc_engine import grade_for_percentage

valuation_bp = Blueprint("valuation", __name__)

DEFAULT_RUBRIC = [
    {"id": "q1", "name": "Q1: Core Concepts & Definitions", "max_marks": 20},
    {"id": "q2", "name": "Q2: Analytical & Problem Solving", "max_marks": 20},
    {"id": "q3", "name": "Q3: Architecture & System Design", "max_marks": 20},
    {"id": "q4", "name": "Q4: Code/Logic Implementation", "max_marks": 20},
    {"id": "q5", "name": "Q5: Optimization & Correctness", "max_marks": 20},
]


def _get_project_rubric(project_data):
    """Retrieve custom rubric if defined in project, or generate from subjects/defaults."""
    if project_data and "rubric" in project_data and project_data["rubric"]:
        return project_data["rubric"]

    subjects = project_data.get("subjects", []) if project_data else []
    if subjects:
        rubric = []
        for i, s in enumerate(subjects):
            rubric.append({
                "id": f"q{i+1}",
                "name": f"Subject / Q{i+1}: {s.get('name', f'Subject {i+1}')}",
                "max_marks": float(s.get("max_marks", 100)),
            })
        return rubric

    return DEFAULT_RUBRIC


@valuation_bp.route("/valuation", methods=["GET"])
@login_required
def index():
    """Redirect to the first available project or return to dashboard if none exist."""
    projects = list_projects()
    if projects:
        first_pid = projects[0]["project_id"]
        return redirect(url_for("valuation.studio", project_id=first_pid))
    flash("Please create or open a Project first before entering Valuation Studio.")
    return redirect(url_for("project.dashboard"))


@valuation_bp.route("/valuation/<project_id>", methods=["GET"])
@login_required
def studio(project_id):
    """Render the dedicated full-screen Valuation Studio canvas."""
    project = load_project(project_id)
    if not project:
        flash(f"Project '{project_id}' not found.")
        return redirect(url_for("project.dashboard"))

    students = project.get("students", [])
    rubric = _get_project_rubric(project)

    try:
        active_index = int(request.args.get("index", 0))
    except (ValueError, TypeError):
        active_index = 0

    if students:
        active_index = max(0, min(active_index, len(students) - 1))
    else:
        active_index = 0

    all_projects = list_projects()

    return render_template(
        "valuation_studio.html",
        project_id=project_id,
        project_title=project.get("title", project_id),
        project=project,
        students=students,
        active_student_index=active_index,
        rubric=rubric,
        all_projects=all_projects,
    )


@valuation_bp.route("/api/valuation/save", methods=["POST"])
@login_required
def save_valuation():
    """
    Save valuation marks, teacher remarks, recalculate percentage and is_at_risk status,
    and persist directly to project JSON file.
    Payload: { project_id, roll_no, marks: { q1: val, q2: val, ... }, total_marks, remarks }
    """
    payload = request.get_json(force=True) if request.is_json else request.form
    project_id = payload.get("project_id")
    roll_no = str(payload.get("roll_no") or payload.get("student_id") or "").strip()
    marks = payload.get("marks", {})
    remarks = str(payload.get("remarks", "")).strip()

    if not project_id:
        return jsonify({"success": False, "error": "Missing project_id"}), 400

    project = load_project(project_id)
    if not project:
        return jsonify({"success": False, "error": "Project not found"}), 404

    students = project.get("students", [])
    rubric = _get_project_rubric(project)
    total_rubric_max = sum(float(q.get("max_marks", 20)) for q in rubric) or 100.0

    target_idx = None
    target_student = None
    for idx, s in enumerate(students):
        s_id = str(s.get("student_id") or s.get("roll_no") or "").strip()
        if s_id == roll_no or (s.get("name") and s.get("name").strip() == roll_no):
            target_idx = idx
            target_student = s
            break

    if target_student is None:
        # Fallback to index if provided
        try:
            req_idx = int(payload.get("index", -1))
            if 0 <= req_idx < len(students):
                target_idx = req_idx
                target_student = students[req_idx]
        except (ValueError, TypeError):
            pass

    if target_student is None:
        return jsonify({"success": False, "error": f"Student with ID '{roll_no}' not found"}), 404

    # Sanitize and calculate total marks
    clean_marks = {}
    calculated_total = 0.0
    for q_id, val in marks.items():
        try:
            num_val = float(val) if val not in (None, "") else 0.0
        except (ValueError, TypeError):
            num_val = 0.0
        clean_marks[q_id] = num_val
        calculated_total += num_val

    # If payload provided total_marks explicitly, prefer it if positive, else calculated
    try:
        explicit_total = float(payload.get("total_marks", calculated_total))
        total_score = round(explicit_total, 2)
    except (ValueError, TypeError):
        total_score = round(calculated_total, 2)

    # Recalculate percentage
    percentage = round((total_score / total_rubric_max) * 100.0, 2) if total_rubric_max > 0 else 0.0
    percentage = max(0.0, min(100.0, percentage))

    # Grade determination
    grade, grade_point = grade_for_percentage(percentage)

    # Dynamic at-risk detection: Risk triggered if attendance < 75% or total_pct < 50%
    attendance = target_student.get("attendance")
    try:
        att_num = float(attendance) if attendance is not None else None
    except (ValueError, TypeError):
        att_num = None

    is_at_risk = bool((att_num is not None and att_num < 75.0) or (percentage < 50.0))

    # Update student record
    target_student["valuation_marks"] = clean_marks
    target_student["total_marks"] = total_score
    target_student["total_obtained"] = total_score
    target_student["percentage"] = percentage
    target_student["grade"] = grade
    target_student["gpa"] = grade_point
    target_student["is_at_risk"] = is_at_risk
    target_student["remarks"] = remarks
    target_student["evaluated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M")
    target_student["is_evaluated"] = True

    # Persist updated project
    save_project(project_id, project)

    # Determine next index
    next_index = target_idx + 1 if target_idx + 1 < len(students) else None

    return jsonify({
        "success": True,
        "next_index": next_index,
        "current_index": target_idx,
        "student": {
            "student_id": target_student.get("student_id") or target_student.get("roll_no"),
            "name": target_student.get("name"),
            "total_marks": total_score,
            "percentage": percentage,
            "grade": grade,
            "is_at_risk": is_at_risk,
            "remarks": remarks,
        },
    })


@valuation_bp.route("/api/valuation/upload_paper", methods=["POST"])
@login_required
def upload_paper():
    """Upload scanned student paper/PDF and link to student in project JSON."""
    file = request.files.get("file")
    project_id = request.form.get("project_id")
    student_id = str(request.form.get("student_id") or request.form.get("roll_no") or "").strip()

    if not file or not file.filename:
        return jsonify({"success": False, "error": "No file uploaded"}), 400

    if not project_id:
        return jsonify({"success": False, "error": "Missing project_id"}), 400

    project = load_project(project_id)
    if not project:
        return jsonify({"success": False, "error": "Project not found"}), 404

    upload_folder = os.path.join(current_app.root_path, "static", "uploads", "papers")
    os.makedirs(upload_folder, exist_ok=True)

    filename = secure_filename(file.filename)
    unique_filename = f"{project_id}_{student_id}_{int(datetime.now().timestamp())}_{filename}"
    save_path = os.path.join(upload_folder, unique_filename)
    file.save(save_path)

    relative_url = f"/static/uploads/papers/{unique_filename}"

    # Update student record
    students = project.get("students", [])
    for s in students:
        s_id = str(s.get("student_id") or s.get("roll_no") or "").strip()
        if s_id == student_id or (s.get("name") and s.get("name").strip() == student_id):
            s["paper_url"] = relative_url
            s["paper_filename"] = filename
            break

    save_project(project_id, project)

    return jsonify({
        "success": True,
        "paper_url": relative_url,
        "filename": filename,
    })


@valuation_bp.route("/valuation/<project_id>/export_excel", methods=["GET"])
@login_required
def export_excel(project_id):
    """
    Generate and stream a professionally formatted Excel (.xlsx) workbook containing:
    Roll No, Student Name, Question breakdown, Total Score, Percentage, Grade, Status, and Remarks.
    Styled with Indigo headers (#4F46E5), bold white text, and clean borders.
    """
    project = load_project(project_id)
    if not project:
        flash("Project not found for export.")
        return redirect(url_for("project.dashboard"))

    project_title = project.get("title", project_id)
    students = project.get("students", [])
    rubric = _get_project_rubric(project)
    total_rubric_max = sum(float(q.get("max_marks", 20)) for q in rubric) or 100.0

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Valuation Report"
    ws.views.sheetView[0].showGridLines = True

    # Styling definitions
    indigo_fill = PatternFill(start_color="4F46E5", end_color="4F46E5", fill_type="solid")
    indigo_subfill = PatternFill(start_color="EEF2FF", end_color="EEF2FF", fill_type="solid")
    alt_row_fill = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")
    pass_fill = PatternFill(start_color="DCFCE7", end_color="DCFCE7", fill_type="solid")
    risk_fill = PatternFill(start_color="FFE4E6", end_color="FFE4E6", fill_type="solid")

    font_title = Font(name="Calibri", size=16, bold=True, color="1E1B4B")
    font_sub = Font(name="Calibri", size=10, italic=True, color="475569")
    font_header = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    font_body = Font(name="Calibri", size=11, color="1E293B")
    font_bold_body = Font(name="Calibri", size=11, bold=True, color="1E293B")
    font_pass = Font(name="Calibri", size=10, bold=True, color="15803D")
    font_risk = Font(name="Calibri", size=10, bold=True, color="BE123C")

    thin_border = Border(
        left=Side(style="thin", color="CBD5E1"),
        right=Side(style="thin", color="CBD5E1"),
        top=Side(style="thin", color="CBD5E1"),
        bottom=Side(style="thin", color="CBD5E1"),
    )
    header_border = Border(
        left=Side(style="thin", color="4338CA"),
        right=Side(style="thin", color="4338CA"),
        top=Side(style="medium", color="4338CA"),
        bottom=Side(style="medium", color="4338CA"),
    )

    align_center = Alignment(horizontal="center", vertical="center")
    align_left = Alignment(horizontal="left", vertical="center")
    align_right = Alignment(horizontal="right", vertical="center")

    # Title Block
    ws.merge_cells("A1:K1")
    ws["A1"] = f"{project_title.upper()} - VALUATION & EVALUATION REPORT"
    ws["A1"].font = font_title
    ws["A1"].alignment = Alignment(horizontal="left", vertical="center")
    ws.row_dimensions[1].height = 32

    ws.merge_cells("A2:K2")
    ws["A2"] = f"Generated by ARMS Valuation Studio · Date: {datetime.now().strftime('%B %d, %Y - %I:%M %p')} · Total Rubric Marks: {total_rubric_max}"
    ws["A2"].font = font_sub
    ws["A2"].alignment = Alignment(horizontal="left", vertical="center")
    ws.row_dimensions[2].height = 20

    # Build Header Columns
    headers = ["Roll No", "Student Name"]
    for q in rubric:
        q_label = q.get("name", q.get("id", "Q")).split(":")[0].strip()
        max_m = q.get("max_marks", 20)
        headers.append(f"{q_label} ({max_m}M)")

    headers.extend([
        f"Total ({int(total_rubric_max)}M)",
        "Percentage",
        "Grade",
        "Status",
        "Attendance",
        "Teacher Remarks",
    ])

    header_row_idx = 4
    ws.row_dimensions[header_row_idx].height = 28

    for col_idx, header_text in enumerate(headers, 1):
        cell = ws.cell(row=header_row_idx, column=col_idx, value=header_text)
        cell.font = font_header
        cell.fill = indigo_fill
        cell.alignment = align_center
        cell.border = header_border

    # Populate Student Rows
    current_row = header_row_idx + 1
    for student_idx, s in enumerate(students):
        roll_val = str(s.get("student_id") or s.get("roll_no") or f"S{student_idx+1}")
        name_val = s.get("name", "Unknown")

        # Question marks
        v_marks = s.get("valuation_marks") or {}
        q_scores = []
        calc_total = 0.0

        for q in rubric:
            q_id = q.get("id")
            val = v_marks.get(q_id)
            if val is None:
                # Try fallback to subject marks or general marks
                subj_name = q.get("name", "").replace("Subject / Q", "").split(":")[-1].strip()
                val = s.get("marks", {}).get(subj_name, 0.0)
            try:
                num_score = float(val) if val is not None else 0.0
            except (ValueError, TypeError):
                num_score = 0.0
            q_scores.append(num_score)
            calc_total += num_score

        explicit_tot = s.get("total_marks") or s.get("total_obtained")
        try:
            total_val = float(explicit_tot) if explicit_tot is not None else calc_total
        except (ValueError, TypeError):
            total_val = calc_total

        pct_val = s.get("percentage")
        if pct_val is None:
            pct_val = (total_val / total_rubric_max * 100.0) if total_rubric_max > 0 else 0.0
        pct_val = round(float(pct_val), 2)

        grade_val = s.get("grade") or grade_for_percentage(pct_val)[0]

        att_val = s.get("attendance")
        att_str = f"{att_val}%" if att_val is not None else "N/A"
        try:
            att_num = float(att_val) if att_val is not None else None
        except (ValueError, TypeError):
            att_num = None

        is_at_risk = bool((att_num is not None and att_num < 75.0) or (pct_val < 50.0))
        status_val = "At-Risk" if is_at_risk else "Pass"
        remarks_val = s.get("remarks", "")

        # Row Data List
        row_data = [roll_val, name_val] + q_scores + [
            round(total_val, 2),
            f"{pct_val}%",
            grade_val,
            status_val,
            att_str,
            remarks_val,
        ]

        ws.row_dimensions[current_row].height = 22
        is_even = (student_idx % 2 == 1)

        for col_idx, val in enumerate(row_data, 1):
            cell = ws.cell(row=current_row, column=col_idx, value=val)
            cell.font = font_body
            cell.border = thin_border

            # Alternating background
            if is_even:
                cell.fill = alt_row_fill

            # Alignments & conditional styling
            if col_idx == 1:
                cell.alignment = align_center
                cell.font = font_bold_body
            elif col_idx == 2:
                cell.alignment = align_left
                cell.font = font_bold_body
            elif 3 <= col_idx <= 2 + len(rubric):
                cell.alignment = align_right
            elif col_idx == 3 + len(rubric):  # Total
                cell.alignment = align_right
                cell.font = font_bold_body
            elif col_idx == 4 + len(rubric):  # Percentage
                cell.alignment = align_center
                cell.font = font_bold_body
            elif col_idx == 5 + len(rubric):  # Grade
                cell.alignment = align_center
                cell.font = font_bold_body
            elif col_idx == 6 + len(rubric):  # Status
                cell.alignment = align_center
                if is_at_risk:
                    cell.fill = risk_fill
                    cell.font = font_risk
                else:
                    cell.fill = pass_fill
                    cell.font = font_pass
            elif col_idx == 7 + len(rubric):  # Attendance
                cell.alignment = align_center
            else:
                cell.alignment = align_left

        current_row += 1

    # Summary Row
    summary_row = current_row + 1
    ws.row_dimensions[summary_row].height = 24
    ws.merge_cells(f"A{summary_row}:B{summary_row}")
    summary_label = ws.cell(row=summary_row, column=1, value="Class Average / Total")
    summary_label.font = font_bold_body
    summary_label.fill = indigo_subfill
    summary_label.alignment = align_center
    summary_label.border = thin_border
    ws.cell(row=summary_row, column=2).border = thin_border
    ws.cell(row=summary_row, column=2).fill = indigo_subfill

    # Calculate column averages for questions and total
    for c_i in range(3, 3 + len(rubric) + 1):
        col_letter = get_column_letter(c_i)
        avg_cell = ws.cell(row=summary_row, column=c_i)
        avg_cell.value = f"=AVERAGE({col_letter}5:{col_letter}{current_row-1})"
        avg_cell.font = font_bold_body
        avg_cell.fill = indigo_subfill
        avg_cell.alignment = align_right
        avg_cell.border = thin_border
        avg_cell.number_format = "0.00"

    # Fill out the rest of summary row
    for c_i in range(3 + len(rubric) + 1, len(headers) + 1):
        fill_cell = ws.cell(row=summary_row, column=c_i, value="")
        fill_cell.fill = indigo_subfill
        fill_cell.border = thin_border

    # Auto-adjust column widths
    for col in ws.columns:
        max_len = 0
        col_letter = get_column_letter(col[0].column)
        for cell in col:
            val_str = str(cell.value or "")
            if cell.row in (1, 2):  # skip merged titles
                continue
            if len(val_str) > max_len:
                max_len = len(val_str)
        ws.column_dimensions[col_letter].width = max(max_len + 4, 13)

    ws.column_dimensions["B"].width = max(ws.column_dimensions["B"].width, 22)
    ws.column_dimensions[get_column_letter(len(headers))].width = max(
        ws.column_dimensions[get_column_letter(len(headers))].width, 28
    )

    # Save to buffer
    buffer = io.BytesIO()
    wb.save(buffer)
    buffer.seek(0)

    clean_title = re.sub(r"[^\w\-_]", "_", project_title)
    download_filename = f"{clean_title}_Valuation_Report.xlsx"

    return send_file(
        buffer,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        as_attachment=True,
        download_name=download_filename,
    )
