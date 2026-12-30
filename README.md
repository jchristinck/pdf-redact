# pdf-redact

Removes personal details from German securities statements and names the files by
broker, kind of statement, ISIN and day of the transaction:

    Example Broker_Sparplan_XX000SAMPL08_2026-01-02.pdf
    Sample Bank_Depotwechsel_XX000SAMPL08_XX000SAMPL16_2026-01-05.pdf

Everything runs on your own computer; only the first start and
updates download packages. The originals are never changed.

## Start

Requires Windows and Python 3.13 or later from python.org.

Double-click `pdf-redact.cmd`. The first start installs the packages and takes a
few minutes. If an update needs other package versions, the next start installs them.

## Brokers

The program does not come with a list of brokers. Copy `brokers.example.json` to
`brokers.json` and enter your own; F5 reads the file again. Each entry has the name
for the file name and regular expressions that are searched in the statement:

- `strong`: text only the issuer uses, such as the legal name, web address or BIC.
- `weak`: the bare brand name. Without a `strong` match, the document is marked for
  checking.
- `fallback`: `true` for a bank that keeps the accounts of other brands. It only
  counts if no other broker is found.

Case does not matter, except inside `(?-i:...)`. Without the file you enter the
broker by hand.

## Use

The window shows the documents on the left, the preview in the middle, and the details
of the document and the word lists on the right.

1. Put the PDFs into the `Input` folder; subfolders are allowed. F5 reloads it. The files
   are only read for the new names; nothing is redacted or written unasked.
2. Enter the words to remove under "My words". Double-click a category, such as the
   account number, and enter one word per line, as many as you need: all your
   accounts, earlier addresses, names of joint holders. Enter first and last name
   separately. Double-click a word to change it. Delete removes a word or hides an
   empty category; "Show hidden categories" brings it back. Words without a
   category go into the field at the top. All of it is saved. General words such as
   titles have a list of their own, where they can be switched off.
   The first list is for words whose value changes from statement to statement, such as
   "Vorgangsnummer". "Nummer", "Nummern" and "Nr." count as the same. The word is removed
   together with the value beside or below it, also with several values in a list, a column
   or the columns of a table. It may consist of several words, also in two lines. A number
   with five or more characters is then removed in the whole document.
   The second list is for rows of tables. Click "Mark rows" above the preview and draw a frame
   from the first column to the last value. From then on, every row that starts with the
   same text is removed with all its columns, whatever stands in them. The program also
   remembers how far you have marked, so that a second table beside it stays.
3. Click a document. The preview shows the redacted result, or the original. Ctrl and the
   mouse wheel zoom; hold the mouse button to move the page. "Document" lists the words
   that were found and not found.
4. Correct broker, kind, ISIN or date under "Document" if the detection is wrong. If a
   field is marked for checking but right, click it and press Enter. Doubts that stay
   open are still shown after the file has been written.
5. Check the documents. The check mark above the list selects all documents in the list or
   none, "New and changed" only those that are still to do. The search and the filter above
   narrow the list down, for example to the documents that need a look.
6. The "Redact" button writes the results to the `Output` folder. The same button
   cancels; the document in progress is still finished.

Both folders can be changed at the top of the window. If several statements get the same name,
"(2)", "(3)" is added. Redacting a file again replaces its earlier result, unless that
file was changed in the meantime. After a change to the word list, or an update that
changes the redaction, the status of the files already written says so.

The date is the day of the trade, for dividends and the like the day of the payment. If
the statement only has another date, or several, the document is marked for checking.

## How it redacts

The text is deleted from the file, not just covered. Metadata, comments, bookmarks and
attachments are removed as well. Filled-in form fields and notes written on the page
become ordinary text of the page. So do layers that were switched off; the status then
says that such a layer is visible now. The finished file is searched again; if a word
is still there, the file is not written. German IBANs are always removed, also with
spaces, hyphens or a line break in between, and beside another column.

Short words (fewer than eight characters) only count as whole words, so that "Max"
does not delete parts of other words or amounts. If such a word is still part of a
longer one ("MaxMeier"), the status names it; enter the longer word as well. General
words always count as whole words only, but also in the name of a company: "Dr. Muster AG"
loses its "Dr.".

## Limits

- No guarantee: look at every result before you pass it on. Only the words in the
  list are removed, and a misspelled word is not found. The preview lists the words
  that were not found.
- Numbers with fewer than eight digits are not found if the statement writes them
  with other spaces or dots than the list.
- The value behind a word is recognised by its place on the page. The status says so if
  none is found, or if more numbers near the word may belong to it. If the layout is
  unusual, the wrong text may be removed. Only the preview shows that.
- A marked row is only recognised if its first column has the same text in the other
  statement. How far it goes is measured on the page, so another layout may need a mark
  of its own.
- The length of a black bar hints at the length of the word below it.
- Scans without a text layer are refused; there is no text recognition.
- Files whose fonts do not say which letters they show are refused.
- Nothing is found inside pictures (logo, QR code). The status of such files says
  "please look at it". Text that is drawn as lines is not found either, without a note.
- The result of a file with a password has no password.
- With more than twelve ISINs, or if the name gets too long, the file name lists the
  first ones and the number of the others.

## Settings

| File | In Git | Content |
| --- | --- | --- |
| `settings.json` | yes | General words that are removed for everyone, and the suggested categories, both in German and English |
| `settings.private.json` | no | Your own words in plain text, folders, names and ISINs of the files already written |
| `brokers.json` | no | Your brokers |
| `errors.log` | no | Unexpected errors: the place in the program, but no file names and no text of a document |

Besides the results, the program only writes `settings.private.json` and `errors.log`, and
`settings.private.json.lock` while it is open, because it can only be open once. Never put
personal details into `settings.json`. `Input`, `Output` and all PDFs are excluded from Git as well.

## Development

    .venv\Scripts\python.exe -m pip install -r requirements-dev.txt
    .venv\Scripts\python.exe -m pytest -q

| File | Content |
| --- | --- |
| `pdf_redact/engine.py` | Redaction and the check afterwards |
| `pdf_redact/detect.py` | Detection of broker, kind, ISIN and date, file name |
| `pdf_redact/store.py` | Settings, folders, writing the results |
| `pdf_redact/work.py` | Work on PDFs in a second process, so that the window keeps reacting |
| `pdf_redact/errorlog.py` | Log of unexpected errors |
| `pdf_redact/app.py` | Window |
| `pdf_redact/documents.py` | Documents and their list |
| `pdf_redact/viewer.py` | Preview with zoom |

Work happens on `dev`. `main` only moves forward with a release, each with a tag
`vX.Y.Z`.

## License

[GNU AGPL 3.0](LICENSE) or later, because the program builds on
[PyMuPDF](https://github.com/pymupdf/PyMuPDF), which is under the same license. The
window uses [Qt for Python](https://doc.qt.io/qtforpython-6/) (LGPL 3.0).
