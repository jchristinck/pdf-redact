# pdf-redact

Desktop program (Python, PySide6, PyMuPDF) that redacts and renames securities
statements. `README.md` describes structure and use.

## Rules

- Everything in this project is in English: documentation, code comments, user
  interface, commit messages and branch names. Exceptions: the search patterns
  for German statements, the German entries in `settings.json`, the three fixed lists of
  words in the window and the kinds that become part of the file name (`Kauf`,
  `Sparplan`, ...).
- Never commit real statements, names or account numbers. Tests create their own
  PDFs with invented details.
- Never name real banks, brokers or securities, not in code, tests or
  documentation. The user's own brokers are in the ignored `brokers.json`.
- `settings.json` is public and holds general words only. They are removed from every
  document, so leave out short words that statements also use with another meaning. The
  user's own words are in the ignored `settings.private.json`; the program never writes
  to the public file.
- Rather write nothing than redact incompletely: if `leftovers` still finds a
  word, no file is written. Do not weaken this check.
- Raise `VERSION` in `engine.py` with every change to what is removed, so that earlier
  results are marked as out of date.
- `errors.log` must stay free of file names, words and text of documents.
- PyMuPDF is not thread-safe and blocks the window. Every call goes through
  `Worker.in_helper` in `app.py`, which runs it in the second process of `work.py`.
- After each finished change with passing tests, commit and push to `dev` without
  asking. Add visible changes to `Unreleased` in `CHANGELOG.md`. Never commit
  directly to `main`.

## Checks

    .venv/Scripts/python.exe -m pytest -q

## Release

- The version lives in `version` in `pyproject.toml`. On `dev`, set it, move `Unreleased` in
  `CHANGELOG.md` to the new version and commit; then move `main` forward to that commit
  (fast-forward only), tag it `vX.Y.Z` and push both branches and the tag.
- Check: the command above. Docker is not needed.
- Accompanying files: none. There is no CI to wait for.
- Deployment: none, the program only runs locally.
