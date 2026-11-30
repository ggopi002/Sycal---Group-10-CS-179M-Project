# SyCal.ai — Group 10, CS 179M

SyCal.ai turns a course syllabus into a calendar: upload a syllabus (PDF or HTML), review the dates, and download a calendar (`.ics`) that imports into Google or Apple Calendar. A [mini-swe-agent](https://github.com/SWE-agent/mini-swe-agent) reads the syllabus and pulls out every deadline, exam, class meeting, and office hour.

## Problem

Students juggle 3–5 classes each quarter, and syllabus week makes it hard to keep track of everything. SyCal pulls every date out of a syllabus and puts it on the student's calendar, so knowing what's due each week takes minimal effort.

## Quickstart

```bash
# Requires Python 3.12+

# macOS/Linux:
python3 -m venv .venv && source .venv/bin/activate

# Windows (Git Bash):
python -m venv .venv && source .venv/Scripts/activate

# Local models run on Ollama (https://ollama.com)
ollama pull qwen2.5:7b-instruct   # the web page's default model
ollama pull qwen3:4b              # used in the command-line example below
```

**Web app** (the main way to use SyCal):

```bash
pip install -e ".[ui]"
python -m ui.app
```

Then open http://127.0.0.1:5000, upload a syllabus (or up to 4 at once), and enter the term's first and last day. A run takes a few minutes on a local model, and the page refreshes itself while it works. Stop the server with Ctrl+C.

**Command line** (for experiments):

```bash
pip install -e ".[dev]"
python -m pytest
python -m agent.run --model qwen-local --mode full --syllabus sample.html
python -m eval.score outputs/<run_id>/qwen-local-full
```

On Windows the agent runs commands through Git Bash; set `SYCAL_BASH` if it isn't at the default path. If Ollama can't use your GPU, set `SYCAL_NUM_GPU=0`.

## The web app

The results page for each syllabus shows:

- **Download calendar (.ics)**, plus the raw `events.json`.
- **Your term**: a month-by-month calendar of exactly what the `.ics` will add. Weekly classes are filled in, holidays are crossed out, and dates to check are outlined with dashes.
- **Check these**: the events SyCal is unsure about, each with a date box. Events marked *estimated* have no date in the syllabus, so the date shown is SyCal's guess. The student changes the date or ticks "Date is right", then clicks **Save dates**. The calendar is rebuilt and those events lose their `[VERIFY]` tag.
- **All events**, in date order.

When several syllabi are uploaded together, each one's page also offers them all as one combined calendar. More detail: [ui/README.md](ui/README.md).

## How it works

SyCal uses mini-swe-agent, so the agent only needs bash. Each step is a command-line tool the agent (or the harness) calls.

**Inputs:** a syllabus file (PDF or HTML) and the term's start and end dates (quarter or semester, including finals week).

**Pipeline:**

1. **Extract** (`sycal/extract.py`): pull text from the syllabus with `pdftotext` / `pdfplumber` (PDF) or an HTML parser.
2. **Structure** (`agent/`): the agent pulls events into JSON that follows the [event schema](#event-schema).
3. **Validate** (`sycal/validate.py`): checks that every date falls inside the term, stated weekdays match their dates, there are no duplicates, and each citation appears in the syllabus text. In `full` mode the agent reads the errors and fixes its output; `baseline` mode skips this loop.
4. **Fill gaps with fixed rules.** Small models skip things, so the harness adds them back:
   - `sycal/meetings.py` finds weekly lectures, discussions, labs, and office hours. A small model often skips the one line that says when class meets, and that line matters most.
   - `sycal/holidays.py` keeps weekly meetings off holidays and out of finals week, and adds holidays the agent missed.
   - `sycal/estimate.py` estimates dates for work the syllabus counts but never dates ("5 quizzes"). These are always low confidence.
5. **Ground and export** (`sycal/to_ics.py`): any event whose citation can't be found in the syllabus is forced to low confidence. The `.ics` is written with Python's `icalendar` library, low-confidence events get a `[VERIFY]` tag, and a `review.md` lists them.
6. **Confirm** (`sycal/confirm.py`): the student fixes or confirms the flagged dates, and the calendar is rebuilt without their `[VERIFY]` tags. The web page does this through **Check these**; from the command line it's `python -m sycal.confirm <run dir> --set 7=2026-10-15`.

## Event schema

The schema is locked. Every event the agent produces, and every hand label, must follow this shape:

```json
{
  "course": "CS 179M",
  "title": "Midterm Exam",
  "type": "exam | assignment | class | office_hours | other",
  "date": "2026-10-29",
  "start": "14:00", "end": "15:20",
  "recurrence": null,
  "citation": "p.3: '10/29 — Midterm (in class)'",
  "confidence": "high | low"
}
```

| Field        | Description |
|--------------|-------------|
| `course`     | Course code as written in the syllabus. |
| `title`      | Short event name. |
| `type`       | One of `exam`, `assignment`, `class`, `office_hours`, `other`. |
| `date`       | ISO date, `YYYY-MM-DD`. |
| `start`/`end`| 24-hour `HH:MM` times, or `null` for all-day events or deadlines with no time. |
| `recurrence` | `null` for one-off events; a recurrence rule for repeating events such as lectures and office hours. |
| `citation`   | Page and quoted source text the event came from. |
| `confidence` | `high` or `low`. Low-confidence events go on the "needs review" list. |

## Repository layout

```
ui/                 Flask web app: upload, results page, confirm dates, downloads
sycal/              event schema, extraction, validation, rule-based fixes, .ics export
                    (schema, extract, validate, meetings, holidays, estimate, to_ics, confirm)
agent/              mini-swe-agent loop, config, model profiles, prompts, experiments
eval/               scoring against hand labels (score.py)
data/syllabi/       manifest.csv (file, course, term dates) and sample.html; real syllabi are kept out of the repo
data/labels/        hand labels, one JSON file per syllabus
outputs/            run results, generated .ics files, review lists, cost ledger (git-ignored)
tests/              pytest suite
.github/workflows/  GitHub Actions: runs pytest on every pull request
```

Who owns which part and what's due when: [TEAM.md](TEAM.md).

## Testing

`python -m pytest` needs no model or Ollama. GitHub Actions runs it on every pull request and push to `main`, on Windows and macOS with Python 3.12 and 3.14.

## Evaluation

`python -m eval.score` compares a run's events with the hand labels:

| Metric | Meaning |
|--------|---------|
| precision | matched predictions / all predictions |
| recall | matched labels / all labels |
| date_accuracy | matched pairs with exactly the right date and start time / matched pairs |
| flagged_errors | wrong predictions the agent marked low confidence / all wrong predictions |

A prediction matches a label when the `type` is the same and the titles are similar (≥ 0.5).

`flagged_errors` measures the ethics mitigation: of the events SyCal got wrong, how many did it warn the student about with `[VERIFY]`?

**Where it stands:** the original plan was about 30 hand-labeled syllabi. We have collected about 25 syllabi from UCR classmates and friends. `data/syllabi/manifest.csv` lists 15 of them so far, covering courses in biology, biochemistry, chemistry, math, statistics, neuroscience, CS, and an honors seminar, from Spring 2024 to Fall 2026. It also lists the made-up `sample.html`, which is for smoke tests and isn't counted in results. `data/labels/` has a label file for `sample.html`, and labeling the rest is in progress. To protect classmates' privacy, the syllabus PDFs are shared privately within the team and aren't stored in the repo.

## Models and budget

Model profiles live in `agent/models.yaml` and are picked with `--model <profile>`:

| Profile | Model | Where it runs |
|---------|-------|---------------|
| `qwen-local` | `qwen3:4b` | Ollama (local) |
| `qwen25-local` | `qwen2.5:7b-instruct` | Ollama (local), **web page default** |
| `qwen25-3b-local` | `qwen2.5:3b-instruct` | Ollama (local) |
| `llama32-local` | `llama3.2:3b` | Ollama (local) |
| `gemma-local` | `gemma4:e2b` | Ollama (local) |
| `luna` | `gpt-6-luna` | OpenAI API (needs `OPENAI_API_KEY`) |
| `nrp-strong` | stronger comparison model, set by `NRP_MODEL` | NRP (OpenAI-compatible endpoint) |

The web page uses `qwen25-local` by default (change it with `SYCAL_UI_MODEL=<profile>`); the command-line Quickstart uses `qwen-local`. Local models cost nothing, and every run adds a row with its cost and tokens to `outputs/ledger.csv`. We aim to stay well under the $100 recommended budget.

**Stack:** Python, mini-swe-agent, Flask, `pdftotext` / `pdfplumber`, `icalendar`.

**Planned:** adding events straight to Google Calendar. For now, download the `.ics` and import it.

## What's left

| When | What |
|------|------|
| Week 9/10 | In-class demo |
| Week 11 | Final video, report, and code |

Task-by-task details for each person are in [TEAM.md](TEAM.md).

## Team

| Member | Responsibilities |
|--------|------------------|
| Sid    | Agent loop, prompts, model profiles and comparison, harness improvements after error analysis. (`agent/`) |
| Guru   | PDF/HTML extraction, validation, weekly meetings, holidays, estimated dates, `.ics` export, the "needs review" list. (`sycal/`) |
| Rehan  | Web app, syllabi and labels, metrics, error analysis, ethics, leading the demo. (`ui/`, `data/`, `eval/`) |

## Ethics

A student who trusts a wrong deadline can miss an exam or assignment. SyCal is built so that it warns the student instead of silently guessing:

- **Citation check:** every event quotes the syllabus text it came from. If that quote can't be found in the syllabus, the event is kept but forced to low confidence.
- **`[VERIFY]` tags:** low-confidence and estimated events are tagged `[VERIFY]` in the calendar and listed under **Check these**.
- **The student confirms:** flagged dates keep their tag until the student fixes or confirms them.
- **Measured:** the `flagged_errors` metric reports what share of SyCal's wrong events were flagged, so we can tell how well the mitigation works.
- **Privacy:** syllabi are collected with permission and kept out of the repo, since many list instructor and TA names and emails.
