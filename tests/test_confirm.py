import json

import pytest

from sycal.confirm import confirm_dates, main
from sycal.to_ics import write_outputs


@pytest.fixture
def run_dir(tmp_path, sample_file):
    ev = sample_file.events[2]
    ev.citation, ev.confidence = "p.2: 'There will be 2 homework assignments.'", "low"
    write_outputs(sample_file, tmp_path)
    return tmp_path


def test_confirmed_date_replaces_the_estimate(run_dir):
    confirm_dates(run_dir, {3: "2026-10-09"})
    ev = json.loads((run_dir / "events.json").read_text(encoding="utf-8"))["events"][2]
    assert (ev["date"], ev["confidence"]) == ("2026-10-09", "high")
    assert "[VERIFY]" not in (run_dir / "out.ics").read_text(encoding="utf-8")
    assert "No low-confidence events" in (run_dir / "review.md").read_text(encoding="utf-8")


def test_bad_date_changes_nothing(run_dir, capsys):
    before = (run_dir / "events.json").read_text(encoding="utf-8")
    assert main([str(run_dir), "--set", "3=2026-10-09", "--set", "4=2027-01-05"]) == 1
    assert "outside the term" in capsys.readouterr().out
    assert (run_dir / "events.json").read_text(encoding="utf-8") == before
    with pytest.raises(ValueError, match="no event 99"):
        confirm_dates(run_dir, {99: "2026-10-09"})


def test_removed_events_leave_the_calendar(run_dir, sample_file, capsys):
    titles = [ev.title for ev in sample_file.events]
    assert main([str(run_dir), "--remove", "1,3", "--remove", "2"]) == 0
    assert "removed 3 event(s)" in capsys.readouterr().out
    left = json.loads((run_dir / "events.json").read_text(encoding="utf-8"))["events"]
    assert [ev["title"] for ev in left] == titles[3:]
    summaries = [line for line in (run_dir / "out.ics").read_text(encoding="utf-8").splitlines() if line.startswith("SUMMARY:")]
    assert not any(line.endswith(f": {title}") for line in summaries for title in titles[:3])
    assert any(line.endswith(f": {titles[3]}") for line in summaries)


def test_set_and_remove_use_the_original_numbers(run_dir, sample_file):
    title_4 = sample_file.events[3].title
    event_file = confirm_dates(run_dir, {4: "2026-10-09"}, remove={1})
    assert (event_file.events[2].title, event_file.events[2].date) == (title_4, "2026-10-09")


def test_bad_remove_changes_nothing(run_dir, capsys):
    before = (run_dir / "events.json").read_text(encoding="utf-8")
    assert main([str(run_dir), "--remove", "1,99"]) == 1
    assert "no event 99" in capsys.readouterr().out
    assert main([str(run_dir), "--remove", "one"]) == 2
    assert main([str(run_dir)]) == 2
    assert (run_dir / "events.json").read_text(encoding="utf-8") == before
