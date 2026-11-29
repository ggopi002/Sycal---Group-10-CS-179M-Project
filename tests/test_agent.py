"""Runs the real harness (bash, extract, validate, finalize, ledger) with a scripted model."""

import csv
import json

from minisweagent.models.test_models import DeterministicModel, make_output

from agent import run
from agent.run import Syllabus


def test_num_gpu_only_set_by_env_on_local_models(monkeypatch):
    monkeypatch.delenv("SYCAL_NUM_GPU", raising=False)
    assert "num_gpu" not in run.load_settings("qwen-local", "full")[1]["model_kwargs"]

    monkeypatch.setenv("SYCAL_NUM_GPU", "0")
    assert run.load_settings("qwen-local", "full")[1]["model_kwargs"]["num_gpu"] == 0
    assert "num_gpu" not in run.load_settings("luna", "full")[1]["model_kwargs"]


def test_scripted_agent_run(tmp_path, monkeypatch):
    monkeypatch.setattr(run, "OUTPUTS_DIR", tmp_path)
    monkeypatch.setattr(run, "LEDGER", tmp_path / "ledger.csv")
    syllabus = Syllabus("sample.html", "CS 999", "2026-09-24", "2026-12-11")
    out = (tmp_path / "t" / "qwen-local-full" / "sample").as_posix()
    copy_label = (
        "python -c \"import json; d = json.load(open('data/labels/sample.json', encoding='utf-8')); "
        "d['events'][2]['citation'] = 'p.1: made up'; "
        f"json.dump(d['events'], open('{out}/events.json', 'w', encoding='utf-8'))\""
    )
    script = [
        f"python -m sycal.extract data/syllabi/sample.html -o {out}/text.txt",
        copy_label,
        f"python -m sycal.validate {out}/events.json --term-start 2026-09-24 --term-end 2026-12-11 --text {out}/text.txt",
        "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT",
    ]
    model = DeterministicModel(outputs=[make_output("THOUGHT", [{"command": c}], cost=0.0) for c in script])

    row = run.run_one(syllabus, "qwen-local", "full", "t", model=model)

    assert row["exit_status"] == "Submitted"
    assert row["steps"] == 4
    assert row["n_events"] == 10
    assert row["n_ungrounded"] == 1  # the made-up citation was downgraded to low confidence
    assert (tmp_path / "t" / "qwen-local-full" / "sample" / "out.ics").exists()
    with open(tmp_path / "ledger.csv", encoding="utf-8") as f:
        assert len(list(csv.DictReader(f))) == 1


def test_passing_check_ends_the_run(tmp_path, monkeypatch):
    monkeypatch.setattr(run, "OUTPUTS_DIR", tmp_path)
    monkeypatch.setattr(run, "LEDGER", tmp_path / "ledger.csv")
    syllabus = Syllabus("sample.html", "CS 999", "2026-09-24", "2026-12-11")
    out = (tmp_path / "t" / "qwen-local-full" / "sample").as_posix()
    copy_label = (
        "python -c \"import json; d = json.load(open('data/labels/sample.json', encoding='utf-8')); "
        f"json.dump(d['events'], open('{out}/events.json', 'w', encoding='utf-8'))\""
    )
    check = f"python -m sycal.validate {out}/events.json --term-start 2026-09-24 --term-end 2026-12-11 --text {out}/text.txt --fix"
    # The model would rewrite and re-check a passing file until the time limit; the run must stop at OK.
    script = [copy_label, check, copy_label, check, "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"]
    model = DeterministicModel(outputs=[make_output("THOUGHT", [{"command": c}], cost=0.0) for c in script])

    row = run.run_one(syllabus, "qwen-local", "full", "t", model=model)

    assert row["exit_status"] == "Submitted"
    assert row["steps"] == 2
    assert row["n_events"] == 10
    assert row["seconds"] > 0


def test_ledger_gets_new_columns_without_losing_old_rows(tmp_path):
    ledger = tmp_path / "ledger.csv"
    ledger.write_text("timestamp,run_id,steps,cost_usd\n2026-10-24T15:19:32,smoke2,3,0.0\n", encoding="utf-8")

    run.append_ledger({"run_id": "new", "steps": 2, "seconds": 41.5, "cost_usd": 0}, ledger)

    with open(ledger, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        rows = list(reader)
    assert reader.fieldnames == run.LEDGER_FIELDS
    assert [(r["run_id"], r["steps"], r["seconds"]) for r in rows] == [("smoke2", "3", ""), ("new", "2", "41.5")]


def test_syllabus_path_accepts_manifest_names_and_uploads(tmp_path):
    assert Syllabus("sample.html", "CS 999", "", "").path == run.SYLLABI_DIR / "sample.html"
    assert Syllabus("outputs/uploads/a.pdf", "CS 999", "", "").path == run.REPO / "outputs/uploads/a.pdf"
    # tmp_path is absolute on every OS; "/tmp/a.pdf" isn't absolute on Windows (no drive letter).
    assert Syllabus(str(tmp_path / "a.pdf"), "CS 999", "", "").path == tmp_path / "a.pdf"


def test_retry_gate_stops_a_model_repeating_the_same_errors(tmp_path, monkeypatch):
    monkeypatch.setattr(run, "OUTPUTS_DIR", tmp_path)
    monkeypatch.setattr(run, "LEDGER", tmp_path / "ledger.csv")
    syllabus = Syllabus("sample.html", "CS 999", "2026-09-24", "2026-12-11")
    out = (tmp_path / "t" / "qwen-local-full" / "sample").as_posix()
    # One event outside the term: an error --fix can't repair, so the model would loop on it.
    bad = json.dumps([{"course": "CS 999", "title": "Final", "type": "exam", "date": "2027-03-01", "start": None,
                       "end": None, "recurrence": None, "citation": "p.1: 'Final'", "confidence": "high"}])
    write = f"cat <<'EOF' > {out}/events.json\n{bad}\nEOF"
    check = f"python -m sycal.validate {out}/events.json --term-start 2026-09-24 --term-end 2026-12-11 --fix"
    script = [write, check, write, check, write, check, "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"]
    model = DeterministicModel(outputs=[make_output("THOUGHT", [{"command": c}], cost=0.0) for c in script])

    row = run.run_one(syllabus, "qwen-local", "full", "t", model=model)

    assert row["exit_status"] == "RetryLimit"
    assert row["steps"] == 4  # stopped at the second identical FAIL, not at the time limit
    assert row["n_events"] == 4 and row["n_low"] == 1  # Final flagged; lecture, office hours, Thanksgiving added


def test_prompt_lists_the_meetings_the_parser_found(sample_text):
    hints = run.meeting_hints(sample_text, Syllabus("sample.html", "CS 999", "2026-09-24", "2026-12-11"))
    assert [json.loads(line)["title"] for line in hints.splitlines()] == ["Lecture", "Office hours"]


def test_run_folder_name_has_no_spaces():
    # The agent types the folder path unquoted, so "CS150 Syllabus - Google Docs" broke every command.
    assert Syllabus("/x/CS150 Syllabus - Google Docs.pdf", "", "", "").stem == "CS150_Syllabus_-_Google_Docs"
    assert Syllabus("outputs/uploads/ui-1/CS180Syllabusfortesting.pdf", "", "", "").stem == "CS180Syllabusfortesting"
