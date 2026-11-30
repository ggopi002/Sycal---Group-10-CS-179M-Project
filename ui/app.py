"""SyCal web UI. Owner: Rehan.

Upload a syllabus and the agent runs on it in the background (full mode). The results page
shows the events, lets the student confirm or correct the dates that need review, and offers
the .ics. Uploads go to outputs/uploads/<run id>/, results to outputs/<run id>/.

Run from the repo root (a local model needs Ollama running):
    pip install -e ".[ui]"
    python -m ui.app
Then open http://127.0.0.1:5000. SYCAL_UI_MODEL picks the model profile (default qwen25-local).
"""

import json
import calendar
import os
import re
import shutil
import threading
from collections import defaultdict
from datetime import date, datetime, time
from pathlib import Path

from dateutil.rrule import rrulestr
from flask import Flask, Response, abort, flash, redirect, render_template, request, send_from_directory, url_for
from icalendar import Calendar
from werkzeug.utils import secure_filename

from agent import run
from sycal.confirm import confirm_dates, remove_events
from sycal.holidays import holiday_dates, in_finals_week, skipped_holidays
from sycal.schema import Event, EventFile, load_event_file
from sycal.to_ics import is_estimate

REPO = Path(__file__).resolve().parent.parent
UPLOAD_DIR = REPO / "outputs" / "uploads"  # outputs/ is already git-ignored
ALLOWED_EXTENSIONS = {".pdf", ".html", ".htm"}
DOWNLOADS = {"out.ics", "events.json", "review.md"}
MODEL = os.environ.get("SYCAL_UI_MODEL", "qwen25-local")
MODE = "full"
TIME_LIMIT = run.load_settings(MODEL, MODE)[0]["agent"]["wall_time_limit_seconds"]  # shown on the progress page
_RUN_ID_RE = re.compile(r"^ui-\d{8}-\d{6}(-\d+)?$")
_DAYS = {"MO": "Mon", "TU": "Tue", "WE": "Wed", "TH": "Thu", "FR": "Fri", "SA": "Sat", "SU": "Sun"}

MAX_FILES = 4
MAX_FILE_BYTES = 10 * 1024 * 1024

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_FILES * MAX_FILE_BYTES + 1024 * 1024  # all files plus the form fields
app.secret_key = "sycal-dev-only"  # needed for flash messages

_running: set[str] = set()  # run ids whose agent thread is still going or waiting (lost on restart)
# Ollama answers one request at a time, so two runs at once only slow each other into their
# time limits. Later uploads wait here ("queued") and their clock starts when their turn comes.
_turn = threading.Lock()


def _job_path(run_id: str) -> Path:
    return run.OUTPUTS_DIR / run_id / "job.json"


def _load_job(run_id: str) -> dict:
    if not _RUN_ID_RE.match(run_id) or not _job_path(run_id).exists():
        abort(404)
    job = json.loads(_job_path(run_id).read_text(encoding="utf-8"))
    if job["status"] in ("running", "queued") and run_id not in _running:
        job["status"] = "stopped"  # the server restarted mid-run
    return job


def _save_job(run_id: str, job: dict) -> None:
    _job_path(run_id).parent.mkdir(parents=True, exist_ok=True)
    _job_path(run_id).write_text(json.dumps(job, indent=2), encoding="utf-8")


def _out_dir(job: dict) -> Path:
    return run.OUTPUTS_DIR / job["run_id"] / f"{job['model']}-{MODE}" / Path(job["file"]).stem


def _run_agent(run_id: str, job: dict) -> None:
    syllabus = run.Syllabus(job["file"], job["course"], job["term_start"], job["term_end"])
    try:
        with _turn:
            job["status"], job["started"] = "running", datetime.now().isoformat(timespec="seconds")
            _save_job(run_id, job)
            job["row"] = run.run_one(syllabus, job["model"], MODE, run_id)
            job["status"] = "done"
    except Exception as e:  # keep the page useful: show what went wrong instead of spinning forever
        job["status"], job["error"] = "error", f"{type(e).__name__}: {e}"[:300]
    finally:
        _save_job(run_id, job)
        _running.discard(run_id)


def _run_batch(jobs: list[dict]) -> None:
    """Syllabi uploaded together run in the order they were chosen (_turn alone isn't first-come-first-served)."""
    for job in jobs:
        _run_agent(job["run_id"], job)


def _new_run_id() -> str:
    base = "ui-" + datetime.now().strftime("%Y%m%d-%H%M%S")
    run_id, n = base, 1
    while (run.OUTPUTS_DIR / run_id).exists():
        n += 1
        run_id = f"{base}-{n}"
    return run_id


def _recent_runs(limit: int = 8) -> list[dict]:
    jobs = sorted(run.OUTPUTS_DIR.glob("ui-*/job.json"), reverse=True)[:limit]
    return [_load_job(p.parent.name) for p in jobs]


def _batch_jobs(batch: str) -> list[dict]:
    """Every run uploaded together with this batch id, in upload order (deleted ones are gone)."""
    jobs = [_load_job(p.parent.name) for p in sorted(run.OUTPUTS_DIR.glob("ui-*/job.json"))]
    return [j for j in jobs if j.get("batch") == batch]


def _ready(job: dict) -> bool:
    return job["status"] == "done" and (_out_dir(job) / "out.ics").exists()


def _combined_calendar(jobs: list[dict]) -> bytes:
    """One .ics with every finished run's events. Reads each run's out.ics, so dates the student
    confirmed are included. UIDs already contain the course, so two syllabi don't collide."""
    combined = Calendar()
    combined.add("prodid", "-//SyCal.ai//CS 179M Group 10//EN")
    combined.add("version", "2.0")
    seen = set()
    for job in jobs:
        cal = Calendar.from_ical((_out_dir(job) / "out.ics").read_bytes())
        for vevent in cal.walk("VEVENT"):
            if str(vevent.get("uid")) not in seen:  # same syllabus uploaded twice: keep one copy
                seen.add(str(vevent.get("uid")))
                combined.add_component(vevent)
    return combined.to_ical()


def _repeats(rule: str | None) -> str:
    """'FREQ=WEEKLY;BYDAY=TU,TH;UNTIL=20261211' -> 'Weekly Tue/Thu until 2026-12-11'."""
    if not rule:
        return ""
    parts = dict(p.split("=", 1) for p in rule.removeprefix("RRULE:").split(";") if "=" in p)
    text = parts.get("FREQ", "").title()
    if "BYDAY" in parts:
        text += " " + "/".join(_DAYS.get(d[-2:], d) for d in parts["BYDAY"].split(","))
    if until := parts.get("UNTIL"):
        text += f" until {until[:4]}-{until[4:6]}-{until[6:8]}"
    return text


def _occurrences(ev: Event, start: date, end: date) -> list[date]:
    """Every day the event lands on within [start, end], so the page shows what the .ics will."""
    if not ev.recurrence:
        return [ev.day]
    try:
        rule = rrulestr(ev.recurrence.removeprefix("RRULE:"), dtstart=datetime.combine(ev.day, time()))
        return [d.date() for d in rule.between(datetime.combine(start, time()), datetime.combine(end, time.max), inc=True)]
    except (ValueError, TypeError):  # a rule dateutil can't expand (e.g. a UTC UNTIL): show the first day
        return [ev.day]


def _months(event_file: EventFile) -> list[dict]:
    """One planner page per month of the term: weeks of days, each with its events."""
    start, end = date.fromisoformat(event_file.term_start), date.fromisoformat(event_file.term_end)
    by_day: dict[date, list[Event]] = defaultdict(list)
    holidays = holiday_dates(event_file.events)
    for ev in event_file.events:
        skipped = set(skipped_holidays(ev, holidays))  # same days the .ics leaves out (EXDATE)
        for day in _occurrences(ev, start, end):
            if day not in skipped:
                by_day[day].append(ev)
    for evs in by_day.values():
        evs.sort(key=lambda ev: ev.start or "")  # all-day items first, then by time

    months, year, month = [], start.year, start.month
    while (year, month) <= (end.year, end.month):
        weeks = []
        for week in calendar.Calendar(firstweekday=6).monthdatescalendar(year, month):  # weeks start on Sunday
            days = []
            for day in week:
                evs = by_day.get(day, []) if day.month == month else []
                days.append({
                    "day": day,
                    "in_month": day.month == month,
                    "in_term": start <= day <= end,
                    "off": any(ev.type == "other" and not ev.start for ev in evs),  # holiday / no class
                    "finals": in_finals_week(day, event_file.term_start, event_file.term_end),
                    "events": evs,
                })  # fmt: skip
            weeks.append(days)
        months.append({"id": f"{year}-{month:02d}", "name": calendar.month_name[month], "year": year, "weeks": weeks})
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return months


def _progress(job: dict) -> list[str]:
    """What the agent has done so far, read from the trajectory it saves after every step."""
    path = _out_dir(job) / "trajectory.json"
    try:
        messages = json.loads(path.read_text(encoding="utf-8"))["messages"]
    except (OSError, ValueError, KeyError):
        return []
    steps = []
    for i, msg in enumerate(messages):
        actions = msg.get("extra", {}).get("actions") if msg.get("role") == "assistant" else None
        if not actions:
            continue
        command = actions[0].get("command", "")
        reply = messages[i + 1].get("content", "") if i + 1 < len(messages) else ""
        if "events.json" in command and "<<" in command:
            n_events = command.count('"title"')
            steps.append(f"Wrote {n_events} events")
        elif "sycal.validate" in command:
            result = re.search(r"\b(OK|FAIL): ?([^\n<]*)", reply if isinstance(reply, str) else "")
            steps.append(
                "Checking the events…" if not result
                else "Check passed" if result[1] == "OK"
                else f"Check found {result[2].strip() or 'problems'}; fixing them"
            )  # fmt: skip
        elif "COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT" in command:
            steps.append("Finished; building your calendar")
        else:
            steps.append("Ran a command")
    return steps


@app.get("/")
def home():
    return render_template("index.html", recent=_recent_runs(), model=MODEL, max_files=MAX_FILES)


def _file_size(file) -> int:
    file.stream.seek(0, os.SEEK_END)
    size = file.stream.tell()
    file.stream.seek(0)
    return size


@app.post("/upload")
def upload():
    files = [f for f in request.files.getlist("syllabus") if f and f.filename]
    if not files:
        flash("Please choose a file first.", "error")
        return redirect(url_for("home"))
    if len(files) > MAX_FILES:
        flash(f"Please choose at most {MAX_FILES} files at a time.", "error")
        return redirect(url_for("home"))

    # Check every file before saving any, so one bad file doesn't leave the others half-started.
    names = [secure_filename(f.filename) for f in files]
    for file, filename in zip(files, names):
        if Path(filename).suffix.lower() not in ALLOWED_EXTENSIONS:
            flash(f"{file.filename}: please upload PDF or HTML files only.", "error")
            return redirect(url_for("home"))
        if _file_size(file) > MAX_FILE_BYTES:
            flash(f"{file.filename} is over {MAX_FILE_BYTES // (1024 * 1024)} MB.", "error")
            return redirect(url_for("home"))

    term_start, term_end = request.form.get("term_start", ""), request.form.get("term_end", "")
    try:
        if date.fromisoformat(term_start) >= date.fromisoformat(term_end):
            raise ValueError
    except ValueError:
        flash("Please give the first and last day of the term, with the last day after the first.", "error")
        return redirect(url_for("home"))
    # One course code can't be right for several syllabi; each is then read from its own syllabus.
    course = request.form.get("course", "").strip() if len(files) == 1 else ""

    jobs = []
    batch = None  # several files: they share the first run's id, for the combined calendar
    for file, filename in zip(files, names):
        run_id = _new_run_id()
        if len(files) > 1:
            batch = batch or run_id
        (UPLOAD_DIR / run_id).mkdir(parents=True)
        file.save(UPLOAD_DIR / run_id / filename)
        job = {
            "run_id": run_id,
            "file": (UPLOAD_DIR / run_id / filename).relative_to(REPO).as_posix(),
            "name": filename,
            "course": course,
            "term_start": term_start,
            "term_end": term_end,
            "model": MODEL,
            "status": "queued",
            "started": datetime.now().isoformat(timespec="seconds"),
        }
        if batch:
            job["batch"] = batch
        _save_job(run_id, job)  # before the next _new_run_id(), which checks for this folder
        _running.add(run_id)
        jobs.append(job)
    threading.Thread(target=_run_batch, args=(jobs,), daemon=True).start()
    if len(jobs) == 1:
        return redirect(url_for("results", run_id=jobs[0]["run_id"]))
    flash(f"Reading {len(jobs)} syllabi, one after another. Open each one below to see its progress; "
          "each page also has all of them as one calendar.", "success")
    return redirect(url_for("home"))


@app.get("/runs/<run_id>")
def results(run_id: str):
    job = _load_job(run_id)
    events, months = [], []
    if job["status"] == "done" and (_out_dir(job) / "out.ics").exists():
        event_file = load_event_file(_out_dir(job) / "events.json")
        events = [
            {"n": n, "ev": ev, "estimate": is_estimate(ev), "repeats": _repeats(ev.recurrence)}
            for n, ev in sorted(enumerate(event_file.events, 1), key=lambda p: (p[1].date, p[1].start or ""))
        ]
        months = _months(event_file)
    review = [e for e in events if e["ev"].confidence == "low"]
    # The agent's own file, before finalize: lets a stopped run still become a calendar.
    salvageable = job["status"] == "stopped" and (_out_dir(job) / "events.json").exists()
    started = datetime.fromisoformat(job["started"]) if job.get("started") else None
    batch = None
    if job.get("batch") and len(batch_jobs := _batch_jobs(job["batch"])) > 1:  # others may have been deleted
        batch = {"total": len(batch_jobs), "ready": sum(map(_ready, batch_jobs))}
        # One calendar for the whole upload: lay the other finished courses' days onto this one's
        # (same term, so the months line up cell for cell; each keeps its own holidays and finals).
        for other in [j for j in batch_jobs if j["run_id"] != run_id and _ready(j)] if months else []:
            other_months = _months(load_event_file(_out_dir(other) / "events.json"))
            for month, other_month in zip(months, other_months):
                for week, other_week in zip(month["weeks"], other_month["weeks"]):
                    for cell, other_cell in zip(week, other_week):
                        cell["events"] = sorted(cell["events"] + other_cell["events"], key=lambda ev: ev.start or "")
                        cell["off"] = cell["off"] or other_cell["off"]
    return render_template(
        "results.html",
        job=job,
        events=events,
        review=review,
        months=months,
        today=date.today(),
        is_estimate=is_estimate,
        progress=_progress(job) if job["status"] == "running" else [],
        elapsed=int((datetime.now() - started).total_seconds()) if started else 0,
        time_limit=TIME_LIMIT,
        salvageable=salvageable,
        batch=batch,
    )


@app.post("/runs/<run_id>/finish")
def finish(run_id: str):
    """Build the calendar from whatever events.json a stopped run left behind."""
    job = _load_job(run_id)
    if job["status"] != "stopped" or not (_out_dir(job) / "events.json").exists():
        abort(409)
    syllabus = run.Syllabus(job["file"], job["course"], job["term_start"], job["term_end"])
    try:
        stats = run.finalize(_out_dir(job), syllabus)
    except Exception as e:
        stats = {"validation_errors": f"{type(e).__name__}: {e}"[:200]}
    if (_out_dir(job) / "out.ics").exists():
        job["status"], job["row"] = "done", stats | {"exit_status": "stopped early"}
        _save_job(run_id, job)
    else:  # e.g. the agent was cut off mid-write and left broken JSON
        flash(f"Couldn't build a calendar from what the agent wrote: {stats['validation_errors']}.", "error")
    return redirect(url_for("results", run_id=run_id))


@app.post("/runs/<run_id>/confirm")
def confirm(run_id: str):
    job = _load_job(run_id)
    if job["status"] != "done":
        abort(409)
    event_file = load_event_file(_out_dir(job) / "events.json")
    dates = {}
    for n, ev in enumerate(event_file.events, 1):
        day = request.form.get(f"date-{n}")
        # A changed date is a correction; an unchanged one counts only if ticked as right.
        if day and ev.confidence == "low" and (day != ev.date or request.form.get(f"ok-{n}")):
            dates[n] = day
    if not dates:
        flash("Nothing to save: change a date or tick “Date is right”.", "error")
        return redirect(url_for("results", run_id=run_id))
    try:
        confirm_dates(_out_dir(job), dates)
    except ValueError as e:
        flash(f"Not saved: {e}.", "error")
    else:
        flash(f"Saved {len(dates)} date(s). Your calendar file is updated.", "success")
    return redirect(url_for("results", run_id=run_id))


@app.post("/runs/<run_id>/remove")
def remove(run_id: str):
    """Drop the ticked events, e.g. lecture or discussion sections the student isn't in."""
    job = _load_job(run_id)
    if job["status"] != "done":
        abort(409)
    try:
        numbers = {int(n) for n in request.form.getlist("remove")}
    except ValueError:
        abort(400)
    if not numbers:
        flash("Nothing removed: tick the events you don't want first.", "error")
        return redirect(url_for("results", run_id=run_id))
    try:
        remove_events(_out_dir(job), numbers)
    except ValueError as e:
        flash(f"Not removed: {e}.", "error")
    else:
        flash(f"Removed {len(numbers)} event(s). Your calendar file is updated.", "success")
    return redirect(url_for("results", run_id=run_id))


def _delete_run(run_id: str) -> None:
    shutil.rmtree(run.OUTPUTS_DIR / run_id, ignore_errors=True)
    shutil.rmtree(UPLOAD_DIR / run_id, ignore_errors=True)


@app.post("/runs/<run_id>/delete")
def delete(run_id: str):
    """Remove a run's results and its uploaded syllabus (the ledger row stays, for the experiments)."""
    job = _load_job(run_id)  # also rejects a run id that isn't one of ours
    if run_id in _running:
        flash("This syllabus is still being read; delete it after it finishes.", "error")
        return redirect(url_for("results", run_id=run_id))
    _delete_run(run_id)
    flash(f"Deleted {job['course'] or job['name']}.", "success")
    return redirect(url_for("home"))


@app.post("/runs/clear")
def clear():
    """Delete every finished or stopped run (not ones still going)."""
    old = [p.parent.name for p in run.OUTPUTS_DIR.glob("ui-*/job.json") if p.parent.name not in _running]
    for run_id in old:
        if _RUN_ID_RE.match(run_id):
            _delete_run(run_id)
    flash(f"Deleted {len(old)} old run(s).", "success")
    return redirect(url_for("home"))


@app.get("/batches/<batch>/calendar.ics")
def batch_calendar(batch: str):
    """All the syllabi uploaded together, as one calendar (only the ones that have finished)."""
    if not _RUN_ID_RE.match(batch):
        abort(404)
    ready = [j for j in _batch_jobs(batch) if _ready(j)]
    if not ready:
        abort(404)
    return Response(_combined_calendar(ready), mimetype="text/calendar",
                    headers={"Content-Disposition": "attachment; filename=sycal-all-courses.ics"})  # fmt: skip


@app.get("/runs/<run_id>/<name>")
def download(run_id: str, name: str):
    job = _load_job(run_id)
    if name not in DOWNLOADS:
        abort(404)
    stem = Path(job["file"]).stem
    return send_from_directory(_out_dir(job), name, as_attachment=True, download_name=f"{stem}-{name}")


if __name__ == "__main__":
    # No auto-reloader: it restarts the server whenever a .py file changes, which kills any run in progress.
    app.run(debug=True, use_reloader=False)
