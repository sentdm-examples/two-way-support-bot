# Contributing

## Setup

1. Install Python 3.12 or newer.
2. Run `python3 -m venv .venv` and `source .venv/bin/activate`.
3. Run `pip install -e ".[dev]"`.
4. Run `cp .env.example .env` and fill in your values.
5. Run `python -m support_bot`. The console is at http://127.0.0.1:8080.

To try the app without a Sent account, run `python scripts/demo.py` instead of steps 4 and 5. It starts the app with a stand in for Sent and prints the address and a password.

## Checks

Run these before you open a pull request. CI runs the same steps.

```bash
ruff check .
ruff format --check .
mypy support_bot scripts
python scripts/lint_prose.py
pytest
pip-audit
```

`pytest` runs on SQLite. To run the same tests on Postgres, start a database and set `TEST_DATABASE_URL`, for example `TEST_DATABASE_URL=postgresql://postgres:postgres@localhost:5432/support_test pytest`. The tests drop and recreate the app tables in that database.

The prose check fails on dashes, stock marketing words, "not just X but Y" phrasing, placeholder names and bold-label bullets. It is a local pattern check and not a statistical AI detector, so it catches the habits that make text read as machine-written. Add `lint-prose: ignore` to a line that has to stay as it is.

## Pull requests

- Make one change per pull request.
- Explain why the change is needed, not only what it does.
- Do not write a `whsec_` signing secret as one literal, even a fake one: secret scanning flags it. Build it at run time with `tests.helpers.fake_whsec`. `tests/test_no_secret_literals.py` fails if a tracked file holds one.
- Keep the existing style: typed Python that passes `mypy --strict`, no comments unless they are needed, and plain wording in docs and UI text.
- When you add or remove tests, update the test count in the README. `pytest -q` prints it.
- When you add a setting, add it to `support_bot/config.py`, `.env.example` and the table in `docs/features.md`.

## Reporting security issues

Open a private security advisory on GitHub. Do not file a public issue that contains credentials or phone numbers.
