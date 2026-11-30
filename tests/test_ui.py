"""The web UI end to end, with the agent replaced by a stub that writes a finished run."""

import io
import json
from dataclasses import replace

import pytest
from icalendar import Calendar

from agent import run
from sycal.schema import EventFile, load_event_file
from sycal.to_ics import write_outputs
from tests.conftest import SAMPLE_LABEL
from ui import app as ui


class _InlineThread:
    def __init__(self, target, args, daemon):
        self.target, self.args = target, args

    def start(self):
        self.target(*self.args)


@pytest.fixture
def client(tmp_path, monkeypatch, sample_file):
    monkeypatch.setattr(run, "OUTPUTS_DIR", tmp_path)
    monkeypatch.setattr(ui, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(ui, "REPO", tmp_path)
    monkeypatch.setattr(ui.threading, "Thread", _InlineThread)

    def fake_run_one(syllabus, model_profile, mode, run_id):
        sample_file.events[2].citation = "p.2: 'There will be 2 homework assignments.'"
        sample_file.events[2].confidence = "low"
        out_dir = tmp_path / run_id / f"{model_profile}-{mode}" / syllabus.stem
        out_dir.mkdir(parents=True)
        write_outputs(EventFile(syllabus.file, syllabus.term_start, syllabus.term_end, sample_file.events), out_dir)
        return {"exit_status": "Submitted"}

    monkeypatch.setattr(run, "run_one", fake_run_one)
    return ui.app.test_client()


def _upload(client, **form):
    data = {"syllabus": (io.BytesIO(b"<p>syllabus</p>"), "cs180.html"), "term_start": "2026-09-24", "term_end": "2026-12-11"}
    return client.post("/upload", data=data | form, content_type="multipart/form-data")


def test_upload_runs_and_shows_estimate(client):
    resp = _upload(client)
    page = client.get(resp.headers["Location"]).get_data(as_text=True)
    assert "Check these" in page and "estimated" in page
    assert "Download calendar" in page


def test_confirming_a_date_updates_the_calendar(client, tmp_path):
    run_id = _upload(client).headers["Location"].rsplit("/", 1)[1]
    resp = client.post(f"/runs/{run_id}/confirm", data={"date-3": "2026-10-09"}, follow_redirects=True)
    assert "Saved 1 date" in resp.get_data(as_text=True)

    out_dir = tmp_path / run_id / f"{ui.MODEL}-full" / "cs180"
    ev = load_event_file(out_dir / "events.json").events[2]
    assert (ev.date, ev.confidence) == ("2026-10-09", "high")
    assert client.get(f"/runs/{run_id}/out.ics").data.startswith(b"BEGIN:VCALENDAR")


def test_removing_sections_updates_the_calendar(client, tmp_path):
    run_id = _upload(client).headers["Location"].rsplit("/", 1)[1]
    out_dir = tmp_path / run_id / f"{ui.MODEL}-full" / "cs180"
    before = load_event_file(out_dir / "events.json").events
    resp = client.post(f"/runs/{run_id}/remove", data={"remove": ["1", "2"]}, follow_redirects=True)
    assert "Removed 2 event(s)" in resp.get_data(as_text=True)
    assert load_event_file(out_dir / "events.json").events == before[2:]

    resp = client.post(f"/runs/{run_id}/remove", data={}, follow_redirects=True)
    assert "Nothing removed" in resp.get_data(as_text=True)
    resp = client.post(f"/runs/{run_id}/remove", data={"remove": "999"}, follow_redirects=True)
    assert "Not removed: there is no event 999" in resp.get_data(as_text=True)


def test_bad_term_and_bad_run_id_are_rejected(client):
    resp = _upload(client, term_end="2026-09-01")
    assert resp.headers["Location"].endswith("/")
    assert client.get("/runs/..%2f..%2fetc").status_code == 404


def test_calendar_expands_weekly_meetings(sample_file):
    months = ui._months(sample_file)
    assert [m["name"] for m in months] == ["September", "October", "November", "December"]
    days = {cell["day"]: cell for m in months for week in m["weeks"] for cell in week if cell["in_month"]}
    lecture = sample_file.events[0]  # Tue/Thu from 2026-09-24
    assert lecture in days[ui.date(2026, 10, 6)]["events"] and lecture in days[ui.date(2026, 10, 8)]["events"]
    assert lecture not in days[ui.date(2026, 10, 7)]["events"]
    assert days[ui.date(2026, 11, 26)]["off"]  # "No class Thursday 11/26"


def test_stopped_run_can_still_become_a_calendar(client, tmp_path, monkeypatch, sample_file):
    def killed_run_one(syllabus, model_profile, mode, run_id):
        out_dir = tmp_path / run_id / f"{model_profile}-{mode}" / syllabus.stem
        out_dir.mkdir(parents=True)
        events = json.loads(SAMPLE_LABEL.read_text(encoding="utf-8"))["events"]
        (out_dir / "events.json").write_text(json.dumps(events), encoding="utf-8")
        raise KeyboardInterrupt  # stand-in for the server being stopped mid-run

    monkeypatch.setattr(run, "run_one", killed_run_one)
    with pytest.raises(KeyboardInterrupt):
        _upload(client)
    run_id = next(tmp_path.glob("ui-*")).name
    ui._running.discard(run_id)

    assert "Build calendar from what it wrote" in client.get(f"/runs/{run_id}").get_data(as_text=True)
    page = client.post(f"/runs/{run_id}/finish", follow_redirects=True).get_data(as_text=True)
    assert "Your term" in page and "Download calendar" in page


def test_old_runs_can_be_deleted(client, tmp_path):
    run_id = _upload(client).headers["Location"].rsplit("/", 1)[1]
    assert "Delete this run" in client.get(f"/runs/{run_id}").get_data(as_text=True)

    page = client.post(f"/runs/{run_id}/delete", follow_redirects=True).get_data(as_text=True)
    assert "Deleted" in page
    assert not (tmp_path / run_id).exists() and not (tmp_path / "uploads" / run_id).exists()
    assert client.get(f"/runs/{run_id}").status_code == 404

    _upload(client), _upload(client)
    assert "Deleted 2 old run(s)" in client.post("/runs/clear", follow_redirects=True).get_data(as_text=True)
    assert not list(tmp_path.glob("ui-*"))


def _upload_many(client, names, follow_redirects=False, **form):
    files = [(io.BytesIO(b"<p>syllabus</p>"), name) for name in names]
    data = {"syllabus": files, "term_start": "2026-09-24", "term_end": "2026-12-11"}
    return client.post("/upload", data=data | form, content_type="multipart/form-data", follow_redirects=follow_redirects)


def _jobs(tmp_path):
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(tmp_path.glob("ui-*/job.json"))]


def test_four_syllabi_run_one_after_another(client, tmp_path):
    names = ["cs180.html", "cs150.html", "math9c.pdf", "phys40.htm"]
    resp = _upload_many(client, names, course="CS 180")

    assert resp.headers["Location"].endswith("/")  # several runs: back to the list, not one results page
    jobs = _jobs(tmp_path)
    assert [j["name"] for j in jobs] == names  # in the order chosen
    assert all(j["status"] == "done" for j in jobs)
    assert {j["course"] for j in jobs} == {""}  # one course code can't fit four syllabi
    page = client.get("/").get_data(as_text=True)
    assert "Reading 4 syllabi" in page and all(n in page for n in names)


def test_five_files_or_one_bad_file_start_nothing(client, tmp_path, monkeypatch):
    assert "at most 4 files" in _upload_many(client, [f"s{i}.html" for i in range(5)], follow_redirects=True).get_data(as_text=True)
    assert "PDF or HTML files only" in _upload_many(client, ["a.html", "notes.docx"], follow_redirects=True).get_data(as_text=True)
    monkeypatch.setattr(ui, "MAX_FILE_BYTES", 5)
    assert "is over" in _upload_many(client, ["a.html", "b.html"], follow_redirects=True).get_data(as_text=True)
    assert not list(tmp_path.glob("ui-*")) and not (tmp_path / "uploads").exists()


def test_syllabi_uploaded_together_download_as_one_calendar(client, tmp_path, monkeypatch, sample_file):
    def per_course_run_one(syllabus, model_profile, mode, run_id):
        if syllabus.stem == "phys40":
            raise RuntimeError("model crashed")  # one of the batch fails: the rest still combine
        out_dir = tmp_path / run_id / f"{model_profile}-{mode}" / syllabus.stem
        out_dir.mkdir(parents=True)
        events = [replace(ev, course=syllabus.stem.upper()) for ev in sample_file.events]
        write_outputs(EventFile(syllabus.file, syllabus.term_start, syllabus.term_end, events), out_dir)
        return {"exit_status": "Submitted"}

    monkeypatch.setattr(run, "run_one", per_course_run_one)
    _upload_many(client, ["cs180.html", "cs150.html", "phys40.html"])
    jobs = _jobs(tmp_path)
    assert {j["batch"] for j in jobs} == {jobs[0]["run_id"]}

    page = client.get(f"/runs/{jobs[1]['run_id']}").get_data(as_text=True)
    assert "Download all 2 as one calendar" in page and "2 of 3 ready" in page

    resp = client.get(f"/batches/{jobs[0]['batch']}/calendar.ics")
    cal = Calendar.from_ical(resp.data)
    summaries = [str(e["summary"]) for e in cal.walk("VEVENT")]
    one = Calendar.from_ical((tmp_path / jobs[0]["run_id"] / f"{ui.MODEL}-full" / "cs180" / "out.ics").read_bytes())
    assert len(summaries) == 2 * len(one.walk("VEVENT"))  # both courses, nothing merged away
    assert any(s.endswith("CS180: Finals week") for s in summaries) and any("CS150:" in s for s in summaries)
    assert len(cal.walk("VCALENDAR")) == 1


def test_batch_page_shows_every_course_on_one_calendar(client, tmp_path, monkeypatch, sample_file):
    def per_course_run_one(syllabus, model_profile, mode, run_id):
        out_dir = tmp_path / run_id / f"{model_profile}-{mode}" / syllabus.stem
        out_dir.mkdir(parents=True)
        events = [replace(ev, course=syllabus.stem.upper()) for ev in sample_file.events]
        write_outputs(EventFile(syllabus.file, syllabus.term_start, syllabus.term_end, events), out_dir)
        return {"exit_status": "Submitted"}

    monkeypatch.setattr(run, "run_one", per_course_run_one)
    _upload_many(client, ["cs180.html", "cs150.html"])
    for job in _jobs(tmp_path):  # either course's page shows both
        page = client.get(f"/runs/{job['run_id']}").get_data(as_text=True)
        assert 'chip-course">CS180<' in page and 'chip-course">CS150<' in page


def test_single_upload_has_no_combined_calendar(client, tmp_path):
    run_id = _upload(client).headers["Location"].rsplit("/", 1)[1]
    assert "batch" not in _jobs(tmp_path)[0]
    assert "as one calendar" not in client.get(f"/runs/{run_id}").get_data(as_text=True)
    assert client.get(f"/batches/{run_id}/calendar.ics").status_code == 404
    assert client.get("/batches/..%2fx/calendar.ics").status_code == 404


def test_a_run_waits_for_its_turn(client):
    with ui._turn:  # another syllabus is being read
        ui._running.add("ui-20261123-000000")
        ui._save_job("ui-20261123-000000", {"run_id": "ui-20261123-000000", "name": "a.pdf", "course": "",
                                            "file": "a.pdf", "term_start": "2026-09-24", "term_end": "2026-12-11",
                                            "model": ui.MODEL, "status": "queued"})  # fmt: skip
        page = client.get("/runs/ui-20261123-000000").get_data(as_text=True)
        ui._running.discard("ui-20261123-000000")
    assert "waiting its turn" in page
