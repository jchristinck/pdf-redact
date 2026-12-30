# Changelog

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), the
version numbers follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.2.0] - 2026-12-30

### Added

- "Mark rows": rows of a table are marked in the preview and then removed from every
  document. They are recognised by the text in their first column.

### Changed

- Documents are selected with one click: a check mark above the list for all or none, and
  a button for the new and changed ones, instead of the "Select" menu.
- In a table, the values in all columns behind a word are removed, also if they look
  different. Results of earlier versions are marked as out of date.

### Fixed

- The value is also found behind entries of several words that stand in two lines or far
  apart in the statement.

## [0.1.1] - 2026-12-30

### Fixed

- A savings plan is also recognised if the word "Sparplan" only appears further down in the
  statement or is divided at the end of a line. Further down, it is marked for checking.

## [0.1.0] - 2026-12-27

### Added

- Window with a searchable document list, a large preview of the redacted result with
  zoom, and the details and word lists beside it. Nothing is redacted unasked.
- Categories in the word list for details that statements usually contain, each with
  any number of entries.
- General words in German and English in the public `settings.json`, own words in the private
  `settings.private.json`.
- Removal of the words from text, pictures and hidden places of the PDF, with a
  check of the finished file.
- Detection of broker, kind of statement, ISINs and date for the file name. The brokers
  come from the user's own `brokers.json`.
- List of words that are removed together with the value beside or below them.
- `errors.log` for unexpected errors, without any content of the statements.
- Work on PDFs in a second process, so that the window keeps reacting.
