# Contributing

Thank you for helping. Small pull requests are the easiest to review, and an issue first is a good idea for anything large.

## Set up

```sh
git clone https://github.com/shubhonism/pocketdpi && cd pocketdpi
python -m venv .venv && . .venv/bin/activate
pip install -e . --group dev      # needs pip 25.1 or newer
./scripts/fetch_specs.sh          # the published API files, for the conformance tests
pytest -n auto
ruff check . && ruff format . && mypy
```

## What we look for

- **Closer to the real thing.** When a real system behaves differently, say which version you saw and link to its code, its documentation or a log. Then add a test.
- **Small.** There are four dependencies. A new one needs a strong reason.
- **No real data.** Never add a real person's details, not even as an example. Names are invented, IDs start with 9, phone numbers start with +999, and addresses on the web end in example.org.
- **No copies of specifications.** They have their own licences. Link to them, or fetch them as `scripts/fetch_specs.sh` does.
- **Plain words** in messages and documents. Many readers use English as a second or third language.

## Adding an exam task

Add a function to `src/pocketdpi/bench/tasks.py` and put it in `TASKS`. It needs a `solve` function, and the test suite runs that to prove the task is possible. Good tasks come from something that goes wrong in real programmes.

## Adding a service

Each service is one file with a class that holds its state and lists its routes. `registry.py` is the simplest one to copy. Validate its messages in `tests/test_specs.py`.
