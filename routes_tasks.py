"""Task CRUD and 7 PM meeting routes — registered onto the main app."""
from __future__ import annotations
import json
import os
import tempfile
import threading
import time
from datetime import date, datetime, timedelta
from flask import Response, flash, jsonify, redirect, render_template, request, session, url_for
import auth
import excel_utils as xl
import db_backup
from config import PRIORITY_OPTIONS, STATUS_OPTIONS

# In-memory SSE progress store: { meeting_id: [event_dicts] }
_meeting_progress: dict[int, list] = {}
_progress_lock = threading.Lock()

ALLOWED_EXTENSIONS = {
    "mp3": "audio/mpeg", "wav": "audio/wav", "m4a": "audio/mp4",
    "mp4": "video/mp4", "mov": "video/quicktime", "webm": "audio/webm",
    "txt": "text/plain",
}


def register(app):
    @app.route("/task/add", methods=["GET", "POST"])
    @auth.login_required
    def add_task():
        if auth.is_manager():
            # managers can assign tasks to anyone — members AND other managers (including self)
            all_users = xl.get_all_users()
            members = [u["display_name"] or u["username"] for u in all_users if u.get("display_name") or u.get("username")]
        else:
            members = [session.get("team_name")]
        if request.method == "POST":
            raw_date  = request.form.get("task_date") or str(date.today())
            member    = request.form.get("team_member", "").strip()
            task      = request.form.get("task", "").strip()
            priority  = request.form.get("priority", "Medium")
            dll       = request.form.get("done_looks_like", "").strip()
            hrs_raw   = request.form.get("est_hours", "").strip()
            est_hours = float(hrs_raw) if hrs_raw else None
            if not auth.is_manager() and member != session.get("team_name"):
                flash("You can only add tasks for yourself.", "error")
                return redirect(url_for("add_task"))
            if not task or not member:
                flash("Task description and team member are required.", "error")
            else:
                d = datetime.strptime(raw_date, "%Y-%m-%d").date()
                if not auth.is_manager() and d < date.today():
                    flash("You cannot add tasks for past dates.", "error")
                    return redirect(url_for("add_task"))
                # Write to Excel (manager view) then immediately write to SQLite
                excel_row = xl.add_task(d, member, task, priority, dll, est_hours)
                db_backup.write_task_db(excel_row, d, member, task, priority,
                                        "Not started", dll, est_hours, "")
                db_backup.log_activity("add_task", session.get("username", ""),
                                       session.get("display_name", ""),
                                       f"Task for {member}: {task[:60]}")
                flash(f"Task added for {member}.", "success")
                return redirect(url_for("dashboard"))
        return render_template("add_task.html", members=members,
                               priorities=PRIORITY_OPTIONS, today=date.today(),
                               is_manager=auth.is_manager())

    @app.route("/task/edit/<int:task_id>", methods=["GET", "POST"])
    @auth.login_required
    def edit_task(task_id: int):
        tasks = db_backup.get_tasks_db()
        task = next((t for t in tasks if t["id"] == task_id), None)
        if not task:
            flash("Task not found.", "error")
            return redirect(url_for("dashboard"))
        if not auth.can_edit_task(task["team_member"]):
            flash("You can only edit your own tasks.", "error")
            return redirect(url_for("dashboard"))
        if request.method == "POST":
            if auth.is_manager():
                t_text = request.form.get("task", task["task"])
                t_pri  = request.form.get("priority", task["priority"])
                t_stat = request.form.get("status", task["status"])
                t_dll  = request.form.get("done_looks_like", task["done_looks_like"] or "")
                t_hrs  = float(request.form.get("est_hours") or 0) or None
                t_7pm  = request.form.get("update_7pm", task["update_7pm"] or "")
                db_backup.update_task_full_by_id(task_id, task["date"], task["team_member"],
                                                 t_text, t_pri, t_stat, t_dll, t_hrs, t_7pm)
            else:
                t_stat = request.form.get("status", task["status"])
                t_7pm  = request.form.get("update_7pm", task["update_7pm"] or "")
                db_backup.update_task_status_by_id(task_id, t_stat, t_7pm)
            db_backup.log_activity("update_task", session.get("username", ""),
                                   session.get("display_name", ""),
                                   f"ID {task_id}: {task.get('task','')[:60]}")
            flash("Task updated.", "success")
            back = request.form.get("back") or url_for("dashboard")
            return redirect(back)
        back = request.referrer or url_for("dashboard")
        return render_template("edit_task.html", task=task,
                               statuses=STATUS_OPTIONS, priorities=PRIORITY_OPTIONS,
                               is_manager=auth.is_manager(), back=back)

    @app.route("/task/status/<int:task_id>", methods=["POST"])
    @auth.login_required
    def quick_status(task_id: int):
        """Inline status update from the dashboard — no full edit page needed."""
        tasks = db_backup.get_tasks_db()
        task  = next((t for t in tasks if t["id"] == task_id), None)
        if not task or not auth.can_edit_task(task["team_member"]):
            flash("Not allowed.", "error")
            return redirect(url_for("dashboard"))
        new_status = request.form.get("status", "").strip()
        if new_status not in STATUS_OPTIONS:
            flash("Invalid status.", "error")
            return redirect(url_for("dashboard"))
        db_backup.update_task_status_by_id(task_id, new_status, task.get("update_7pm") or "")
        db_backup.log_activity("status_change", session.get("username", ""),
                               session.get("display_name", ""),
                               f"ID {task_id} → {new_status}")
        return redirect(request.referrer or url_for("dashboard"))

    @app.route("/task/delete/<int:row_num>", methods=["POST"])
    @auth.manager_required
    def delete_task(row_num: int):
        xl.delete_task(row_num)
        db_backup.delete_task_db(row_num)
        db_backup.log_activity("delete_task", session.get("username", ""),
                               session.get("display_name", ""), f"Row {row_num}")
        flash("Task deleted.", "success")
        return redirect(url_for("dashboard"))

    @app.route("/task/delete/id/<int:task_id>", methods=["POST"])
    @auth.manager_required
    def delete_task_by_id(task_id: int):
        db_backup.delete_task_by_id(task_id)
        db_backup.log_activity("delete_task", session.get("username", ""),
                               session.get("display_name", ""), f"ID {task_id}")
        flash("Task deleted.", "success")
        # Preserve the current view (today/tomorrow/all) so user stays on the same tab
        return redirect(request.referrer or url_for("dashboard"))


    @app.route("/task/reassign/<int:task_id>", methods=["POST"])
    @auth.manager_required
    def reassign_task(task_id: int):
        from flask import jsonify
        new_member = (request.form.get("new_member") or request.json and request.json.get("new_member") or "").strip()
        tasks = db_backup.get_tasks_db()
        task = next((t for t in tasks if t["id"] == task_id), None)
        if not task:
            return jsonify({"ok": False, "error": "Task not found"}), 404
        if not new_member:
            return jsonify({"ok": False, "error": "new_member required"}), 400
        db_backup.update_task_full_by_id(
            task_id, task["date"], new_member, task["task"],
            task.get("priority") or "Medium", task.get("status") or "Not started",
            task.get("done_looks_like") or "", task.get("est_hours"),
            task.get("update_7pm") or "")
        db_backup.log_activity("reassign_task", session.get("username", ""),
                               session.get("display_name", ""),
                               f"ID {task_id}: {task.get('task','')[:50]} → {new_member}")
        return jsonify({"ok": True})

    @app.route("/meeting", methods=["GET", "POST"])
    @auth.login_required
    def meeting():
        if auth.is_manager():
            all_users = xl.get_all_users()
            members = [u["display_name"] or u["username"] for u in all_users if u.get("display_name") or u.get("username")]
        else:
            members = xl.get_team_members()
        tomorrow  = date.today() + timedelta(days=1)
        team_name = session.get("team_name", "")
        if request.method == "POST":
            allowed = members if auth.is_manager() else ([team_name] if team_name else [])
            added = 0
            for m in allowed:
                tasks_list = request.form.getlist(f"tasks_{m}")
                pris_list  = request.form.getlist(f"priorities_{m}")
                dlls_list  = request.form.getlist(f"dlls_{m}")
                for i, t in enumerate(tasks_list):
                    t = t.strip()
                    if t:
                        pri = pris_list[i] if i < len(pris_list) else "Medium"
                        dll = dlls_list[i].strip() if i < len(dlls_list) else ""
                        excel_row = xl.add_task(tomorrow, m, t, pri or "Medium", dll)
                        db_backup.write_task_db(excel_row, tomorrow, m, t,
                                                pri or "Medium", "Not started", dll, None, "")
                        db_backup.log_activity("add_task", session.get("username", ""),
                                               session.get("display_name", ""),
                                               f"7PM — Task for {m}: {t[:60]}")
                        added += 1
            msg = "Task added for tomorrow." if added == 1 else f"{added} tasks added for tomorrow."
            flash(msg, "success")
            return redirect(url_for("meeting"))
        grouped_next = {m: db_backup.get_tasks_db(filter_date=tomorrow, member=m) for m in members}
        latest_meeting = db_backup.get_latest_meeting()
        return render_template("meeting.html", members=members, tomorrow=tomorrow,
                               grouped_next=grouped_next, priorities=PRIORITY_OPTIONS,
                               is_manager=auth.is_manager(), team_name=team_name,
                               latest_meeting=latest_meeting)

    # ── SSE helpers ───────────────────────────────────────────────────────────

    def _push(meeting_id: int, step: str, label: str, detail: str = "", done: bool = False, error: bool = False):
        event = {"step": step, "label": label, "detail": detail, "done": done, "error": error}
        with _progress_lock:
            _meeting_progress.setdefault(meeting_id, []).append(event)

    def _process_meeting_bg(tmp_path: str, ext: str, mime_type: str,
                             meeting_id: int, uploaded_by: str, display_name: str, username: str):
        """Background thread: runs Gemini, pushes SSE steps, writes DB."""
        try:
            _push(meeting_id, "transcribe", "Transcribing audio…", "Sending to Gemini API")
            time.sleep(0.3)

            users = db_backup.get_users_backup()
            member_names = [u["display_name"] for u in users if u["role"] == "member" and u["display_name"]]

            import gemini_service
            _push(meeting_id, "understand", "Understanding meeting…", "Analysing content in all languages")
            result = gemini_service.process_meeting(tmp_path, mime_type, member_names)

            _push(meeting_id, "summarise", "Summarising meeting…", "Generating overview")
            overall_summary = result.get("overall_summary", "")
            db_backup.update_meeting_result(meeting_id, result.get("transcript", ""), overall_summary, "done")

            _push(meeting_id, "assign", "Assigning tasks…", "Matching tasks to team members")
            tomorrow = date.today() + timedelta(days=1)
            assigned_count = 0
            for member_name, info in result.get("members", {}).items():
                next_task = (info.get("next_task") or "").strip()
                if next_task and member_name in member_names:
                    priority = info.get("priority", "Medium")
                    if priority not in PRIORITY_OPTIONS:
                        priority = "Medium"
                    try:
                        excel_row = xl.add_task(tomorrow, member_name, next_task, priority, "")
                    except Exception:
                        excel_row = int(time.time() * 1000) % 1000000
                    db_backup.write_task_db(excel_row, tomorrow, member_name, next_task,
                                            priority, "Not started", "", None,
                                            f"[Auto from meeting #{meeting_id}]")
                    assigned_count += 1

            db_backup.log_activity("meeting_upload", username, display_name,
                                   f"Meeting #{meeting_id} — {assigned_count} tasks auto-assigned")
            _push(meeting_id, "done", "Done!", f"{assigned_count} tasks assigned for tomorrow", done=True)

        except Exception as e:
            db_backup.update_meeting_result(meeting_id, "", f"Error: {e}", "failed")
            _push(meeting_id, "error", "Processing failed", str(e)[:200], error=True)
        finally:
            try:
                os.unlink(tmp_path)
            except Exception:
                pass

    @app.route("/upload-meeting", methods=["POST"])
    @auth.manager_required
    def upload_meeting():
        file = request.files.get("recording")
        if not file or not file.filename:
            return jsonify({"error": "No file provided"}), 400

        fname = file.filename or "recording"
        ext = fname.rsplit(".", 1)[-1].lower() if "." in fname else ""
        if ext not in ALLOWED_EXTENSIONS:
            return jsonify({"error": "Unsupported file type"}), 400

        mime_type = ALLOWED_EXTENSIONS[ext]
        meeting_id = db_backup.save_meeting(session.get("display_name", ""), fname)

        # Save uploaded bytes to temp file before thread starts
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=f".{ext}")
        file.save(tmp.name)
        tmp.close()

        # Push first progress event immediately
        _push(meeting_id, "received", "Recording received", f"File: {fname}")

        # Kick off background processing
        t = threading.Thread(
            target=_process_meeting_bg,
            args=(tmp.name, ext, mime_type, meeting_id,
                  session.get("display_name", ""),
                  session.get("display_name", ""),
                  session.get("username", "")),
            daemon=True,
        )
        t.start()

        return jsonify({"meeting_id": meeting_id})

    @app.route("/meeting/progress/<int:meeting_id>")
    @auth.login_required
    def meeting_progress(meeting_id: int):
        """SSE stream — client connects and receives step events until done/error."""
        def stream():
            sent = 0
            deadline = time.time() + 300  # 5-min max stream
            while time.time() < deadline:
                with _progress_lock:
                    events = _meeting_progress.get(meeting_id, [])
                    new_events = events[sent:]
                for ev in new_events:
                    yield f"data: {json.dumps(ev)}\n\n"
                    sent += 1
                    if ev.get("done") or ev.get("error"):
                        # Clean up after short delay
                        def _cleanup(mid=meeting_id):
                            time.sleep(30)
                            with _progress_lock:
                                _meeting_progress.pop(mid, None)
                        threading.Thread(target=_cleanup, daemon=True).start()
                        return
                time.sleep(0.4)
            yield f"data: {json.dumps({'step':'timeout','label':'Timed out','error':True})}\n\n"

        return Response(stream(), mimetype="text/event-stream",
                        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.route("/api/meeting-summary")
    @auth.login_required
    def api_meeting_summary():
        meeting = db_backup.get_latest_meeting()
        if not meeting:
            return jsonify({"meeting": None})
        return jsonify({"meeting": {
            "id": meeting["id"],
            "status": meeting["status"],
            "overall_summary": meeting["overall_summary"] or "",
            "uploaded_by": meeting["uploaded_by"] or "",
            "uploaded_at": meeting["uploaded_at"] or "",
            "filename": meeting["filename"] or "",
        }})
