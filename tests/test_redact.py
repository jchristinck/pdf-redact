"""All documents are invented and created by the tests."""

import hashlib
import json
import re
from pathlib import Path

import pymupdf
import pytest

from pdf_redact import engine, errorlog
from pdf_redact.detect import date_spellings, detect, file_stem, find_date, parse_date, load_brokers, valid_isin
from pdf_redact.store import Result, Store, list_pdfs

ONE, TWO, THREE = "XX000SAMPL08", "XX000SAMPL16", "XX000SAMPL24"
EXAMPLE = "Example Broker GmbH, Musterweg 1, 12345 Musterstadt, www.examplebroker.example"
SAMPLE = "Sample Bank AG, 12345 Musterstadt, BIC SAMPDEFFXXX"
BROKERS = load_brokers(Path(__file__).parent.parent / "brokers.example.json")
DAY = "Schlusstag 02.01.2026 Zahltag 02.01.2026"
TAX = " Beim Verkauf und bei Dividenden wird Kapitalertragsteuer abgeführt. "


def make(path, *lines, **save):
    doc = pymupdf.open()
    page = doc.new_page()
    for number, line in enumerate(lines):
        page.insert_text((50, 60 + number * 14), line, fontsize=10)
    doc.save(path, **save)
    return path


def text_of(data):
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        return "".join(page.get_text() for page in doc)


@pytest.mark.parametrize(("text", "bank", "kind", "isins"), [
    (f"WERTPAPIERABRECHNUNG\nMarket-Order Kauf am 02.01.2026 {ONE}{TAX}{EXAMPLE}",
     "Example Broker", "Kauf", [ONE]),
    (f"WERTPAPIERABRECHNUNG\nMarket-Order Verkauf am 02.01.2026 {THREE} {EXAMPLE}",
     "Example Broker", "Verkauf", [THREE]),
    (f"WERTPAPIERABRECHNUNG SPARPLAN\nSparplanausführung am 02.01.2026 {ONE}{TAX}{EXAMPLE}",
     "Example Broker", "Sparplan", [ONE]),
    (f"Wertpapierabrechnung\nKauf aus Sparplan\nISIN {ONE}{TAX}{SAMPLE}",
     "Sample Bank", "Sparplan", [ONE]),
    (f"Wertpapierabrechnung\nVerkauf\nISIN {ONE} {SAMPLE}", "Sample Bank", "Verkauf", [ONE]),
    (f"Wertpapierabrechnung: Kauf\n{ONE}{TAX}{EXAMPLE} Depotbank Custody Bank AG",
     "Example Broker", "Kauf", [ONE]),
    (f"Depotübertrag Eingang von Example Broker\n{ONE}\n{TWO}\n{ONE} {SAMPLE}",
     "Sample Bank", "Depotwechsel", [ONE, TWO]),
    (f"DIVIDENDE\nMuster AG {THREE} {EXAMPLE}", "Example Broker", "Dividende", [THREE]),
    (f"Ertragsgutschrift\n{ONE} {SAMPLE}", "Sample Bank", "Ausschüttung", [ONE]),
])
def test_detection(text, bank, kind, isins):
    found = detect(f"{text} {DAY}", BROKERS)
    assert (found.bank, found.kind, found.isins) == (bank, kind, isins)
    assert not found.doubts and found.date == "2026-01-02"


def test_doubts_are_reported():
    found = detect("A letter without details", BROKERS)
    assert found.bank == "" and len(found.doubts) == 4


def test_custody_bank_counts_only_alone():
    found = detect(f"Wertpapierabrechnung Kauf {ONE} Custody Bank AG", BROKERS)
    assert found.bank == "Custody Bank"
    found = detect(f"example broker Kauf {ONE} Custody Bank AG", BROKERS)
    assert found.bank == "Example Broker"


def test_unusable_broker_file_is_reported(tmp_path):
    path = tmp_path / "brokers.json"
    assert load_brokers(path) == []
    for text in ("{", "[]", '{"A": {"strong": ["("]}}', '{"A": {"strong": "a"}}',
                 '{"A": {"strong": [""]}}', '{"A": {"weak": ["x*"]}}', '{"A": {"stong": ["a"]}}',
                 '{"A": {"fallback": "false"}}'):
        path.write_text(text)
        with pytest.raises(ValueError, match="brokers.json"):
            load_brokers(path)


def test_isin_checksum():
    assert valid_isin(ONE) and not valid_isin("XX000SAMPL09")


def test_file_stem():
    assert file_stem("Sample Bank", "Kauf", [ONE, TWO]) == f"Sample Bank_Kauf_{ONE}_{TWO}"
    assert file_stem("A/B: C", "Kauf", []) == "A B C_Kauf"
    assert len(file_stem("Sample Bank", "Depotauszug", [ONE] * 60)) < 230


def test_terms_are_gone_and_rest_stays(tmp_path):
    source = make(tmp_path / "a.pdf", "Herr Max Mustermann", "Musterstr. 5", f"Kauf {ONE}",
                  "Betrag 1.234,56 EUR", "DE00 1234 5678 9012 3456 78")
    before = source.read_bytes()
    data, hits, _notes = engine.clean_pdf(
        source, engine.build_terms(["MAX", "Mustermann", "Musterstraße 5", "missing"]))
    text = text_of(data)
    for gone in ("Max", "Mustermann", "Musterstr", "3456 78"):
        assert gone not in text
    for kept in ("Herr", ONE, "1.234,56 EUR"):
        assert kept in text
    assert set(hits) == {"MAX", "Mustermann", "Musterstraße 5", "IBAN (found automatically)"}
    assert source.read_bytes() == before


def test_text_behind_a_redacted_word_stays_in_place(tmp_path):
    source = make(tmp_path / "a.pdf", "Konto Max Mustermann 1.234,56 EUR",
                  "Weg 1, 12345 Musterstadt, 99,10 EUR", "Mustermann 5,00")
    terms = engine.build_terms(["Max", "Mustermann", "Musterstadt", "12345"])
    data, _hits, notes = engine.clean_pdf(source, terms)
    assert notes == []
    with pymupdf.open(source) as old, pymupdf.open(stream=data, filetype="pdf") as new:
        for amount in ("1.234,56", "99,10", "5,00"):
            before, after = old[0].search_for(amount)[0], new[0].search_for(amount)[0]
            assert abs(before.x0 - after.x0) < 0.5 and abs(before.x1 - after.x1) < 0.5


def test_moved_and_missing_text_is_noticed():
    def glyph(char, x):
        return engine.Glyph(char, 0, (x, 10, x + 5, 20))

    before = [glyph("1", 100), glyph("2", 105.5)]
    assert not engine.disturbed(before, [glyph("1", 100.3), glyph("2", 105.2)])
    assert engine.disturbed(before, [glyph("1", 92), glyph("2", 97.5)])
    assert engine.disturbed(before, [glyph("1", 100)])


def test_hidden_places_are_cleaned(tmp_path):
    doc = pymupdf.open(make(tmp_path / "a.pdf", "Kauf und noch etwas mehr Text"))
    page = doc[0]
    doc.set_metadata({"author": "Mustermann", "title": "Mustermann"})
    doc.set_xml_metadata("<x>Mustermann</x>")
    doc.embfile_add("Mustermann.txt", b"Mustermann")
    doc.set_toc([[1, "Mustermann", 1]])
    page.add_text_annot((100, 200), "Mustermann")
    page.add_file_annot((100, 300), b"Mustermann", "Mustermann.txt")
    page.insert_link({"kind": pymupdf.LINK_URI, "from": pymupdf.Rect(50, 400, 90, 420),
                      "uri": "https://example.org/Mustermann"})
    layer = doc.add_ocg("Mustermann", on=False)
    page.insert_text((50, 500), "Mustermann", oc=layer)
    doc.save(tmp_path / "b.pdf")
    data, _hits, _notes = engine.clean_pdf(tmp_path / "b.pdf", engine.build_terms(["Mustermann"]))
    with pymupdf.open(stream=data, filetype="pdf") as result:
        assert not any(result.metadata[key] for key in ("author", "title"))
        assert not result.get_xml_metadata() and not result.get_toc()
        assert result.embfile_count() == 0
        for xref in range(1, result.xref_length()):
            assert "Mustermann" not in result.xref_object(xref)
            assert b"Mustermann" not in (result.xref_stream(xref) or b"")
    assert "Mustermann" not in text_of(data)


def test_scan_with_text_layer_loses_the_pixels(tmp_path):
    lines = ["Herr Mustermann, Depotabrechnung", "Kauf von 5 Stück zum Kurs von 99,10 EUR",
             "Schlusstag 02.01.2026"]
    picture = pymupdf.open(make(tmp_path / "p.pdf", *lines))
    pix = picture[0].get_pixmap(dpi=150)
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_image(page.rect, pixmap=pix)
    for number, line in enumerate(lines):
        page.insert_text((50, 60 + number * 14), line, fontsize=10, render_mode=3)
    doc.save(tmp_path / "scan.pdf")
    data, _hits, _notes = engine.clean_pdf(tmp_path / "scan.pdf", engine.build_terms(["Mustermann"]))
    with pymupdf.open(stream=data, filetype="pdf") as result:
        xref = result[0].get_images()[0][0]
        image = pymupdf.Pixmap(pymupdf.csGRAY, pymupdf.Pixmap(result, xref))
    box = picture[0].search_for("Mustermann")[0]
    scale = image.width / picture[0].rect.width
    area = pymupdf.IRect(box.x0 * scale + 3, box.y0 * scale + 3, box.x1 * scale - 3, box.y1 * scale - 3)
    shades = {image.pixel(x, y) for x in range(area.x0, area.x1) for y in range(area.y0, area.y1)}
    assert len(shades) == 1


def test_scan_without_text_is_refused(tmp_path):
    picture = pymupdf.open(make(tmp_path / "p.pdf", "Mustermann"))
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_image(page.rect, pixmap=picture[0].get_pixmap())
    doc.save(tmp_path / "scan.pdf")
    with pytest.raises(engine.NotSafe):
        engine.clean_pdf(tmp_path / "scan.pdf", engine.build_terms(["Mustermann"]))


def test_password(tmp_path):
    source = make(tmp_path / "a.pdf", "Mustermann und noch mehr Text", user_pw="geheim",
                  encryption=pymupdf.PDF_ENCRYPT_AES_256)
    terms = engine.build_terms(["Mustermann"])
    with pytest.raises(engine.NeedsPassword):
        engine.clean_pdf(source, terms)
    assert "Mustermann" not in text_of(engine.clean_pdf(source, terms, "geheim")[0])


def test_store_numbers_and_replaces(tmp_path):
    store = Store(tmp_path)
    first = store.write("a", "Sample Bank_Kauf", b"1")
    second = store.write("b", "Sample Bank_Kauf", b"2")
    assert (first.name, second.name) == ("Sample Bank_Kauf.pdf", "Sample Bank_Kauf (2).pdf")
    again = Store(tmp_path)
    assert again.write("b", "Sample Bank_Kauf", b"3") == second and second.read_bytes() == b"3"
    moved = again.write("b", "Sample Bank_Verkauf", b"4")
    assert moved.name == "Sample Bank_Verkauf.pdf" and not second.exists() and first.exists()


def test_categories_and_their_words(tmp_path):
    (tmp_path / "settings.json").write_text('{"suggestions": ["Last name", "Phone number", "City"]}')
    store = Store(tmp_path)
    assert store.categories() == ["Last name", "Phone number", "City"]
    store.lists = {"City": ["Musterstadt", "Beispielstadt"], "Gone": ["musterstadt", "Max"]}
    store.other = ["Extra"]
    store.hidden = ["Phone number", "City"]
    store.save()
    store = Store(tmp_path)
    # Words count and are shown even if their category is hidden or no longer suggested.
    assert store.terms == ["Extra", "Musterstadt", "Beispielstadt", "Max"]
    assert store.categories() == ["City", "Gone", "Last name"]


def test_words_of_older_versions_are_taken_over(tmp_path):
    (tmp_path / "settings.json").write_text('{"suggestions": ["Last name", "Phone", "City", "Tax"]}')
    file = tmp_path / "settings.private.json"
    file.write_text(json.dumps({
        "terms": ["Extra", "Mustermann", "Musterstadt"],
        "suggested": {"Last name": "Mustermann", "Birth name": "mustermann", "Phone": "",
                      "City": "Musterstadt", "Tax": "deleted later"}}))
    for _again in range(2):
        store = Store(tmp_path)
        assert store.other == ["Extra"]
        assert store.lists == {"Last name": ["Mustermann"], "Birth name": ["mustermann"],
                               "City": ["Musterstadt"]}
        assert sorted(store.terms) == ["Extra", "Mustermann", "Musterstadt"]
        assert store.categories() == ["Last name", "City", "Birth name", "Tax"]
        store.save()
    assert "suggested" not in json.loads(file.read_text("utf-8"))


def test_own_words_never_reach_the_public_file(tmp_path):
    public = tmp_path / "settings.json"
    public.write_text('{"words": ["Herr", "Frau", "Dr."]}')
    before = public.read_bytes()
    store = Store(tmp_path)
    store.other = ["Mustermann", "frau"]
    store.general_off = ["Dr."]
    store.save()
    assert public.read_bytes() == before
    again = Store(tmp_path)
    assert (again.terms, again.active_general()) == (["Mustermann", "frau"], ["Herr"])


def test_public_settings_are_usable():
    root = Path(__file__).parent.parent
    public = json.loads((root / "settings.json").read_text("utf-8"))
    assert public.keys() == {"words", "suggestions"}
    assert all(engine.usable(word) for word in public["words"])
    for entries in public.values():
        assert len({engine.fold(entry) for entry in entries}) == len(entries)
    assert all(" / " in label for label in public["suggestions"])


def test_general_words_leave_statements_alone(tmp_path):
    public = json.loads((Path(__file__).parent.parent / "settings.json").read_text("utf-8"))
    lines = [
        f"Wertpapierabrechnung Kauf aus Sparplan ISIN {ONE} Stück 1,5 Kurs 99,10 EUR",
        "Verkauf Depotübertrag Dividende Ausschüttung Vorabpauschale Zinsen Rückzahlung",
        "Kapitalertragsteuer Solidaritätszuschlag Kirchensteuer Freistellungsauftrag Valuta",
        "Muster Sample World ADR DR MR MX MS XNG Sr. Jr. Nts Div. Diversified Single Family Management",
        "Mr. Muster, verheiratet, Dipl.-Ing., Catholic, civil partner",
    ]
    source = make(tmp_path / "a.pdf", *lines)
    terms = engine.build_terms([], public["words"])
    text = text_of(engine.clean_pdf(source, terms)[0]).splitlines()
    assert text[:4] == lines[:4]
    rest = "".join(text[4:])
    for word in ("Mr", "verheiratet", "Ing", "Catholic", "civil"):
        assert word not in rest


def test_general_words_only_count_as_whole_words(tmp_path):
    source = make(tmp_path / "a.pdf", "Herrn Dr. Muster", "Herrschaft Frauen Drittel 12,50 EUR")
    text = text_of(engine.clean_pdf(source, engine.build_terms([], ["Herr", "Herrn", "Frau", "Dr."]))[0])
    assert "Herrn" not in text and "Dr" not in text.split("Herrschaft")[0]
    assert "Herrschaft Frauen Drittel 12,50 EUR" in text


def test_output_inside_input_is_not_listed(tmp_path):
    output = tmp_path / "out"
    output.mkdir()
    make(tmp_path / "a.pdf", "x")
    make(output / "b.pdf", "x")
    assert [p.name for p in list_pdfs(tmp_path, output)] == ["a.pdf"]


VALID_IBAN = "DE43123456789012345678"  # invented, but with the right check digits


def clean(path, *words, general=()):
    return engine.clean_pdf(path, engine.build_terms(words, general))


def found_in(text, *words, general=()):
    places = engine.matches(text, engine.build_terms(words, general))
    return [text[start : end + 1] for _term, start, end in places]


# What the check of the finished file finds, without a redaction before it


def test_check_finds_words_in_the_page_text(tmp_path):
    data = make(tmp_path / "a.pdf", "Max", "Herr").read_bytes()
    assert engine.leftovers(data, engine.build_terms(["Max"], ["Herr"])) == ["Herr", "Max"]
    assert engine.leftovers(data, engine.build_terms(["Moritz"])) == []


@pytest.mark.parametrize(("value", "word"), [
    ("(Mustermann)", "Mustermann"), ("(Max)", "Max"), ("<4D6178>", "Max"),
    ("<FEFF004D00FC006C006C00650072>", "Müller"),
])
def test_check_finds_words_in_objects(tmp_path, value, word):
    doc = pymupdf.open(make(tmp_path / "a.pdf", "Text"))
    doc.xref_set_key(doc[0].xref, "Note", value)
    assert engine.leftovers(doc.tobytes(), engine.build_terms([word])) == [word]


@pytest.mark.parametrize("encoding", ["latin-1", "utf-8", "utf-16-be"])
def test_check_finds_words_in_streams(tmp_path, encoding):
    doc = pymupdf.open(make(tmp_path / "a.pdf", "Text"))
    xref = doc.get_new_xref()
    doc.update_object(xref, "<<>>")
    doc.update_stream(xref, "x Müllermeister x".encode(encoding), new=True)
    doc.xref_set_key(doc[0].xref, "Note", f"{xref} 0 R")
    assert engine.leftovers(doc.tobytes(), engine.build_terms(["Müllermeister"]))


def test_check_finds_attachments(tmp_path):
    doc = pymupdf.open(make(tmp_path / "a.pdf", "Text"))
    doc.embfile_add("a.xml", b"<name>Max</name>")
    assert engine.leftovers(doc.tobytes(), []) == ["an attached file"]


def test_nothing_is_written_if_the_check_finds_something(tmp_path, monkeypatch):
    source = make(tmp_path / "a.pdf", "Mustermann und noch mehr Text")
    monkeypatch.setattr(engine, "redact", lambda doc, terms: ({}, [], set()))
    with pytest.raises(engine.NotSafe, match="Mustermann"):
        clean(source, "Mustermann")


# Places and spellings


def test_associated_files_and_catalog_entries_are_removed(tmp_path):
    doc = pymupdf.open(make(tmp_path / "a.pdf", "Kauf und noch etwas mehr Text"))
    catalog, page = doc.pdf_catalog(), doc[0].xref
    attached, spec = doc.get_new_xref(), doc.get_new_xref()
    doc.update_object(attached, "<</Type/EmbeddedFile>>")
    doc.update_stream(attached, b"<name>Max</name>", new=True)
    doc.update_object(spec, f"<</Type/Filespec/F(Max.xml)/UF(Max.xml)/EF<</F {attached} 0 R>>>>")
    for xref in (catalog, page):
        doc.xref_set_key(xref, "AF", f"[{spec} 0 R]")
    doc.xref_set_key(catalog, "Lang", "(Max)")
    doc.xref_set_key(catalog, "PageLabels", "<</Nums[0<</P(Max)>>]>>")
    doc.xref_set_key(catalog, "OpenAction", "<</S/JavaScript/JS(Max)>>")
    doc.xref_set_key(catalog, "Dests", f"<</Max[{page} 0 R/Fit]>>")
    doc.xref_set_key(page, "AA", "<</O<</S/JavaScript/JS(Max)>>>>")
    doc.save(tmp_path / "b.pdf")
    data = clean(tmp_path / "b.pdf", "Moritz")[0]
    with pymupdf.open(stream=data, filetype="pdf") as result:
        for xref in range(1, result.xref_length()):
            assert "Max" not in result.xref_object(xref)
            assert b"Max" not in (result.xref_stream(xref) or b"")


def test_files_attached_to_a_picture_are_removed(tmp_path):
    doc = pymupdf.open(make(tmp_path / "a.pdf", "Kauf und noch etwas mehr Text"))
    picture = doc[0].insert_image(pymupdf.Rect(50, 200, 90, 240),
                                  pixmap=pymupdf.Pixmap(pymupdf.csRGB, (0, 0, 9, 9), False))
    doc.xref_set_key(picture, "AF", "[<</Type/Filespec/F(Max.xml)>>]")
    doc.save(tmp_path / "b.pdf")
    data = clean(tmp_path / "b.pdf", "Max")[0]
    with pymupdf.open(stream=data, filetype="pdf") as result:
        assert not any("Max" in result.xref_object(x) for x in range(1, result.xref_length()))


def test_layer_names_are_removed(tmp_path):
    doc = pymupdf.open(make(tmp_path / "a.pdf", "Kauf und noch etwas mehr Text"))
    doc[0].insert_text((50, 200), "visible", oc=doc.add_ocg("Max"))
    doc.save(tmp_path / "b.pdf")
    data = clean(tmp_path / "b.pdf", "Max")[0]
    assert "visible" in text_of(data)
    with pymupdf.open(stream=data, filetype="pdf") as result:
        assert not any("Max" in result.xref_object(x) for x in range(1, result.xref_length()))


def test_replacement_text_is_removed(tmp_path):
    doc = pymupdf.open(make(tmp_path / "a.pdf", "Kauf und noch etwas mehr Text"))
    content = doc[0].get_contents()[0]
    stream = b"/Span <</ActualText (Mustermann)>> BDC\n" + doc.xref_stream(content) + b"\nEMC"
    doc.update_stream(content, stream)
    doc.save(tmp_path / "b.pdf")
    data = clean(tmp_path / "b.pdf", "Mustermann")[0]
    assert "Mustermann" not in text_of(data)


def unmapped_font(tmp_path, text):
    font = Path("C:/Windows/Fonts/arial.ttf")
    if not font.exists():
        pytest.skip("needs a font file")
    doc = pymupdf.open(make(tmp_path / "a.pdf", "Kauf und noch etwas mehr Text"))
    doc[0].insert_text((50, 300), text, fontname="F9", fontfile=str(font))
    doc.save(tmp_path / "mapped.pdf")
    for xref in range(1, doc.xref_length()):
        if doc.xref_get_key(xref, "ToUnicode")[0] != "null":
            doc.xref_set_key(xref, "ToUnicode", "null")
    doc.save(tmp_path / "b.pdf")
    return tmp_path / "b.pdf"


def test_letters_that_cannot_be_read_are_refused(tmp_path):
    source = unmapped_font(tmp_path, "Max Mustermann")
    with pytest.raises(engine.NotSafe, match="cannot be read"):
        clean(source, "Max")
    data, _hits, notes = clean(tmp_path / "mapped.pdf", "Max")
    assert "Max" not in text_of(data) and notes == []


def test_a_single_unreadable_symbol_is_only_noted(tmp_path):
    assert "cannot be read" in clean(unmapped_font(tmp_path, "x"), "Max")[2][0]


def test_unmapped_type3_font_is_refused(tmp_path):
    doc = pymupdf.open(make(tmp_path / "a.pdf", "Kauf und noch etwas mehr Text"))
    glyph, font = doc.get_new_xref(), doc.get_new_xref()
    doc.update_object(glyph, "<<>>")
    doc.update_stream(glyph, b"600 0 0 0 500 700 d1 0 0 500 700 re f", new=True)
    doc.update_object(font, "<</Type/Font/Subtype/Type3/FontBBox[0 0 600 700]"
                      "/FontMatrix[.001 0 0 .001 0 0]/FirstChar 65/LastChar 67/Widths[600 600 600]"
                      "/Encoding<</Type/Encoding/Differences[65/g1/g2/g3]>>"
                      f"/CharProcs<</g1 {glyph} 0 R/g2 {glyph} 0 R/g3 {glyph} 0 R>>>>")
    kind, where = doc.xref_get_key(doc[0].xref, "Resources")
    owner, prefix = (int(where.split()[0]), "") if kind == "xref" else (doc[0].xref, "Resources/")
    doc.xref_set_key(owner, prefix + "Font/T3", f"{font} 0 R")
    content = doc[0].get_contents()[0]
    doc.update_stream(content, doc.xref_stream(content) + b"\nBT /T3 12 Tf 50 500 Td (ABC) Tj ET")
    doc.save(tmp_path / "b.pdf")
    with pytest.raises(engine.NotSafe, match="cannot be read"):
        clean(tmp_path / "b.pdf", "Max")


@pytest.mark.parametrize("text", [
    VALID_IBAN, "DE43 1234 5678 9012 3456 78", "DE43\u00a01234\u00a05678\u00a09012\u00a03456\u00a078",
    "DE43  1234  5678  9012  3456  78", "DE43-1234-5678-9012-3456-78", VALID_IBAN.lower(),
    "DE43 1234 5678\n9012 3456 78", "\n".join(VALID_IBAN), "IBAN" + VALID_IBAN,
])
def test_iban_spellings(text):
    assert max(found_in(text), key=len).endswith("8") and len(found_in(text)[0]) >= 22


def test_other_numbers_are_no_iban():
    assert not found_in("DE43 1234 5678\n9012 3456 79") and not found_in("wurde43" + "1" * 18)


def test_iban_over_two_lines_is_removed(tmp_path):
    source = make(tmp_path / "a.pdf", "Konto DE43 1234 5678", "9012 3456 78 Betrag 99,10 EUR")
    text = text_of(clean(source, "Max")[0])
    assert "Betrag 99,10 EUR" in text and "9012" not in text and "DE43" not in text


@pytest.mark.parametrize("word", ["Müller", "Mueller", "Mu\u0308ller"])
def test_umlauts_work_in_both_directions(word):
    assert len(found_in("Müller, MUELLER, Muller", word)) == 3


def test_mixed_and_foreign_letters():
    assert found_in("Müller-Bauer", "Mueller-Bauer") == ["Müller-Bauer"]
    assert found_in("Jørgen Łukasz", "Jorgen", "Lukasz") == ["Jørgen", "Łukasz"]
    assert found_in("Musterstr. 5", "Musterstraße 5") == found_in("Musterstr. 5", "Musterstr. 5")


def test_short_words_and_amounts():
    assert found_in("geb. 1.2.1980", "1.2.1980") == ["1.2.1980"]
    assert found_in("Weg 12 A, 030 1234", "12 A", "030 1234") == ["12 A", "030 1234"]
    assert not found_in("12 345 EUR, 12.345 EUR, 12345,67 EUR, 1.12345", "12345")


def test_word_set_right_next_to_a_label(tmp_path):
    doc = pymupdf.open(make(tmp_path / "a.pdf", "Kauf und noch etwas mehr Text"))
    end = 50 + pymupdf.get_text_length("Name", fontsize=10)
    doc[0].insert_text((50, 200), "Name", fontsize=10)
    doc[0].insert_text((end + 1.2, 200), "Max", fontsize=10)
    doc.save(tmp_path / "b.pdf")
    text = text_of(clean(tmp_path / "b.pdf", "Max")[0])
    assert "Name" in text and "Max" not in text


def test_joined_names(tmp_path):
    source = make(tmp_path / "a.pdf", "MaxMustermann und noch mehr Text")
    text = text_of(clean(source, "Max", "Mustermann")[0])
    assert "Max" not in text and "und noch mehr Text" in text


def test_short_word_inside_a_longer_one_is_noted(tmp_path):
    source = make(tmp_path / "a.pdf", "Max und MaxMeier und noch mehr Text", "Herrschaft")
    data, _hits, notes = clean(source, "Max", general=["Herr"])
    assert "MaxMeier" in text_of(data)
    assert notes == ["still part of a longer word: MaxMeier"]


def test_general_words_count_only_as_whole_words_of_any_length():
    assert not found_in("Ehegattensplitting SAMPLE CO. DR", general=["Ehegatte", "Dr."])
    assert found_in("Dr. HERR Ehegatte", general=["Dr.", "Herr", "Ehegatte"]) == [
        "Dr", "HERR", "Ehegatte"]


def test_covered_words_are_counted(tmp_path):
    source = make(tmp_path / "a.pdf", "Max Mustermann und noch mehr Text")
    hits = clean(source, "Max Mustermann", "Mustermann", "Max")[1]
    assert hits == {"Max Mustermann": 1, "Mustermann": 1, "Max": 1}


# Pages


def scan(tmp_path, strips, lines=()):
    pix = pymupdf.open(make(tmp_path / "p.pdf", "Mustermann"))[0].get_pixmap()
    doc = pymupdf.open()
    page = doc.new_page()
    height = page.rect.height / strips
    for number in range(strips):
        page.insert_image(pymupdf.Rect(0, number * height, page.rect.width, (number + 1) * height),
                          pixmap=pix, keep_proportion=False)
    for number, line in enumerate(lines):
        page.insert_text((50, 60 + number * 14), line)
    doc.save(tmp_path / "scan.pdf")
    return tmp_path / "scan.pdf"


@pytest.mark.parametrize(("strips", "lines"), [
    (3, []), (1, ["Eingescannt am 02.01.2026 um 10:15"]),
    (1, ["Eingescannt am 02.01.2026 um 10:15, Vorgang 4711 im Beispielarchiv", "Seite 1"]),
])
def test_scan_in_strips_or_with_a_stamp_is_refused(tmp_path, strips, lines):
    with pytest.raises(engine.NotSafe, match="scan"):
        clean(scan(tmp_path, strips, lines), "Mustermann")


def test_background_picture_is_no_scan(tmp_path):
    source = scan(tmp_path, 1, ["Kauf von 5 Stück Muster AG", "zum Kurs von 99,10 EUR",
                                "am 02.01.2026"])
    assert "pictures" in clean(source, "Mustermann")[2][0]


def test_rotated_page_and_black_bar(tmp_path):
    doc = pymupdf.open(make(tmp_path / "a.pdf", "Konto Mustermann 1.234,56 EUR und mehr"))
    doc[0].set_rotation(90)
    doc.save(tmp_path / "b.pdf")
    data, _hits, notes = clean(tmp_path / "b.pdf", "Mustermann")
    assert notes == [] and "1.234,56 EUR" in text_of(data)
    with pymupdf.open(tmp_path / "a.pdf") as old, pymupdf.open(stream=data, filetype="pdf") as new:
        box = old[0].search_for("Mustermann")[0] * doc[0].rotation_matrix
        pix = new[0].get_pixmap()
        assert new[0].rotation == 0
        middle = int(box.x0 + box.width / 2)
        # Without gaps between the letters, they would show how wide each one is.
        assert {pix.pixel(middle, y) for y in range(int(box.y0) + 2, int(box.y1) - 2)} == {(0, 0, 0)}


def test_moved_text_is_reported(tmp_path, monkeypatch):
    source = make(tmp_path / "a.pdf", "Mustermann und noch mehr Text")
    monkeypatch.setattr(engine, "disturbed", lambda before, after: True)
    assert "moved or is missing" in clean(source, "Mustermann")[2][0]


# Detection


@pytest.mark.parametrize(("text", "kind"), [
    ("Order Verkauf am 02.01.2026 Kosteninformation", "Verkauf"),
    ("Wertpapierabrechnung Kauf Storno", "Kauf"),
    ("Storno-Hinweise auf Seite 2 Wertpapierabrechnung Kauf", "Kauf"),
    ("Muster Fusion AG Dividende je Stück 1,00", "Kapitalmaßnahme"),
    ("Tilgung Muster Anleihe Kauf", "Rückzahlung"),
    ("Dividendengutschrift Order Kauf am 02.01.2026", "Dividende"),
    ("x" * 1600 + " Order Verkauf am 02.01.2026", "Verkauf"),
])
def test_other_kinds_in_the_text_raise_a_doubt(text, kind):
    found = detect(f"{text} {ONE} {EXAMPLE} {DAY}", BROKERS)
    assert found.kind == kind and list(found.doubts.values()) == ["kind uncertain"]


@pytest.mark.parametrize(("text", "kind"), [
    ("Wertpapierabrechnung Kauf Auftragsart Sparplanausführung", "Sparplan"),
    ("Kaufabrechnung", "Kauf"), ("Verkaufsabrechnung", "Verkauf"),
    ("Dividendengutschrift Eine Kosteninformation erhalten Sie separat", "Dividende"),
    ("Order Kauf am 02.01.2026 Eine Stornierung der Order ist nicht möglich", "Kauf"),
    ("Dividende Ein Depotübertrag ist kostenlos", "Dividende"),
    ("Wertpapierabrechnung Muster Fusion Technik AG Kauf am 02.01.2026", "Kauf"),
    ("Muster Dividende Fonds Kauf am 02.01.2026", "Kauf"),
    ("Order Verkauf am 02.01.2026 Steuer: Kauf am 03.05.2019", "Verkauf"),
    ("Ihr Depotauszug", "Depotauszug"),
    ("Storno Wertpapierabrechnung Kauf", "Storno"),
    ("Storno der Wertpapierabrechnung Kauf", "Storno"), ("Ausschüttungsanzeige", "Ausschüttung"),
])
def test_titles(text, kind):
    found = detect(text, BROKERS)
    assert found.kind == kind and "kind" not in found.doubts


@pytest.mark.parametrize(("text", "kind"), [
    ("Sparplan Nr. 5", "Sparplan"), ("Ihr Spar-\nplan", "Sparplan"),
    ("Sparplan Nr. 5 Dividendengutschrift", "Dividende"),
    ("Informationen über Sparpläne", "Sonstiges"), ("Zinsen und Verkauf", "Sonstiges"),
])
def test_savings_plan_far_down_is_recognised_with_a_doubt(text, kind):
    found = detect("Angaben zum Depot. " * 100 + text, BROKERS)
    assert found.kind == kind and "kind" in found.doubts


def test_divided_word_at_the_top_is_recognised():
    found = detect("Abrechnung Spar-\nplan Nr. 5", BROKERS)
    assert found.kind == "Sparplan" and "kind" not in found.doubts


def test_isin_needs_a_country():
    assert not valid_isin("QX000SAMPL08") and not valid_isin("QQ0000000000")


def test_brand_name_alone_is_uncertain():
    assert "broker uncertain" in detect("example broker " * 9, BROKERS).doubts.values()


# Settings and results


def test_name_of_a_removed_result_is_not_shared(tmp_path):
    store = Store(tmp_path)
    store.write("january", "Sample Bank_Sparplan", b"1").unlink()
    second = store.write("february", "Sample Bank_Sparplan", b"2")
    assert store.previous("january") is None and store.previous("february") == second
    assert store.write("january", "Sample Bank_Sparplan", b"1") != second
    assert second.read_bytes() == b"2"


def test_foreign_files_are_left_alone(tmp_path):
    store = Store(tmp_path)
    path = store.write("a", "Sample Bank_Kauf", b"1")
    path.write_bytes(b"changed by hand")
    store.write("a", "Sample Bank_Kauf", b"2")
    store.write("a", "Sample Bank_Verkauf", b"3")
    assert path.read_bytes() == b"changed by hand"


def test_old_result_that_is_open_elsewhere(tmp_path, monkeypatch):
    store = Store(tmp_path)
    old = store.write("a", "Sample Bank_Kauf", b"1")

    def locked(self, missing_ok=False):
        if self == old:
            raise PermissionError

    monkeypatch.setattr(Path, "unlink", locked)
    details = Result()
    new = store.write("a", "Sample Bank_Verkauf", b"2", details)
    assert "could not be deleted" in details.notes[0]
    assert Store(tmp_path).previous("a") == new


def test_failed_write_leaves_nothing_behind(tmp_path, monkeypatch):
    def fail(*_args):
        raise PermissionError

    monkeypatch.setattr("pdf_redact.store.os.replace", fail)
    with pytest.raises(PermissionError):
        Store(tmp_path).write("a", "Sample Bank_Kauf", b"1")
    assert not list((tmp_path / "Output").iterdir())


@pytest.mark.parametrize("text", [
    '{"terms": null}', '{"terms": [5]}', '{"terms": "Mustermann"}', '{"input": 5}',
    '{"suggested": {"a": 1}}', '{"lists": {"a": "b"}}', '{"lists": []}', '{"hidden": [1]}', '{"written": []}', '{"written": {"a": 1}}',
    '{"written": {"a": {"edited": "no"}}}', "[]", "{",
])
def test_unusable_settings_are_reported(tmp_path, text):
    (tmp_path / "settings.private.json").write_text(text)
    with pytest.raises(ValueError, match="settings.private.json"):
        Store(tmp_path)


def test_settings_with_byte_order_mark_and_old_results(tmp_path):
    path = tmp_path / "Output" / "Sample Bank_Kauf.pdf"
    path.parent.mkdir()
    path.write_bytes(b"1")
    text = json.dumps({"terms": ["Müller"], "written": {"a": str(path)}}, ensure_ascii=False)
    (tmp_path / "settings.private.json").write_text(text, "utf-8-sig")
    store = Store(tmp_path)
    assert store.terms == ["Müller"] and store.previous("a") == path


def test_starter_and_program_expect_the_same_packages():
    root = Path(__file__).parent.parent
    app = (root / "pdf_redact" / "app.py").read_text("utf-8")
    assert f'PYMUPDF = "{pymupdf.VersionBind}"' in app
    assert f"pymupdf=={pymupdf.VersionBind}\n" in (root / "requirements.txt").read_text("utf-8")


def test_long_names_are_shortened():
    stem = file_stem("B" * 90, "K" * 90, [ONE] * 14)
    assert len(stem) <= 200 and stem.endswith("_+9") and stem.count(ONE) == 5


def test_a_file_behind_a_link_is_listed_once(tmp_path):
    folder = tmp_path / "Input"
    folder.mkdir()
    make(folder / "a.pdf", "x")
    try:
        import _winapi
        _winapi.CreateJunction(str(folder), str(folder / "loop"))
    except (ImportError, AttributeError, OSError):
        pytest.skip("needs a junction")
    assert list_pdfs(folder, tmp_path / "Output") == [folder / "a.pdf"]


def test_long_numbers_do_not_join_amounts():
    assert not found_in("1.234,5678 und 12,34 56,78", "12345678")
    for text in ("12345678", "12 34 56 78", "1234/5678", "12.345.678", "1234\n5678"):
        assert found_in(text, "12345678") == [text]
    assert found_in("12,345678", "12,345678") == ["12,345678"]


def test_positions_in_the_file_are_not_mistaken_for_a_number(tmp_path):
    doc = pymupdf.open(make(tmp_path / "a.pdf", "Kauf und noch etwas mehr Text"))
    content = doc[0].get_contents()[0]
    doc.update_stream(content, b"q 1 0 0 1 198 0 cm Q\n" + doc.xref_stream(content))
    data = doc.tobytes()
    assert engine.leftovers(data, engine.build_terms(["10.01.1980"])) == []


@pytest.mark.parametrize("text", [
    b"(10011980) Tj", b"[(1001)-20(1980)] TJ", b"<3130303131393830> Tj", b"[<31303031> 5 (1980)] TJ",
    b"(\\061\\060011980) Tj", b"(a (10011980) b) Tj",
])
def test_numbers_in_a_content_stream_are_found(tmp_path, text):
    doc = pymupdf.open(make(tmp_path / "a.pdf", "Text"))
    form = doc.get_new_xref()
    doc.update_object(form, "<</Type/XObject/Subtype/Form/BBox[0 0 9 9]>>")
    doc.update_stream(form, b"BT " + text + b" ET", new=True)
    doc.xref_set_key(doc[0].xref, "Note", f"{form} 0 R")
    assert engine.leftovers(doc.tobytes(), engine.build_terms(["10.01.1980"]))


def test_numbers_in_names_are_found(tmp_path):
    doc = pymupdf.open(make(tmp_path / "a.pdf", "Text"))
    doc.xref_set_key(doc[0].xref, "Note", "/Kunde12345678")
    assert engine.leftovers(doc.tobytes(), engine.build_terms(["12345678"]))


@pytest.mark.parametrize("angle", [3, 30, 75, 90, 130, 180, 270, -40])
def test_slanted_text(tmp_path, angle):
    doc = pymupdf.open()
    page = doc.new_page()
    for number in range(3):
        # Side by side, across the direction of writing.
        start = pymupdf.Point(300, 400) + pymupdf.Point(0, number * 40) * pymupdf.Matrix(-angle)
        page.insert_text(start, "Konto Mustermann 99,10 EUR", fontsize=11,
                         morph=(start, pymupdf.Matrix(angle)))
    doc.save(tmp_path / "a.pdf")
    data, hits, notes = clean(tmp_path / "a.pdf", "Mustermann")
    text = "".join(text_of(data).split())
    assert hits == {"Mustermann": 3} and notes == []
    assert (text.count("Konto"), text.count("99,10EUR")) == (3, 3)


def test_exactly_diagonal_text_is_at_least_noted(tmp_path):
    doc = pymupdf.open()
    start = pymupdf.Point(300, 400)
    doc.new_page().insert_text(start, "Konto Mustermann 99,10 EUR", fontsize=11,
                               morph=(start, pymupdf.Matrix(45)))
    doc.save(tmp_path / "a.pdf")
    data, _hits, notes = clean(tmp_path / "a.pdf", "Mustermann")
    text = "".join(text_of(data).split())
    assert "Mustermann" not in text
    assert text == "Konto99,10EUR" or "moved or is missing" in notes[0]


def test_tight_lines_keep_their_neighbours(tmp_path):
    doc = pymupdf.open()
    page = doc.new_page()
    for number, line in enumerate(["Zeile oben 123 und mehr", "Konto Mustermann 99,10",
                                   "Zeile unten 456 789 noch"]):
        page.insert_text((50, 100 + number * 9), line, fontsize=12)
    doc.save(tmp_path / "a.pdf")
    data, _hits, notes = clean(tmp_path / "a.pdf", "Mustermann")
    assert notes == [] and "Zeile unten 456 789 noch" in text_of(data)


def test_page_with_a_larger_unit(tmp_path):
    doc = pymupdf.open(make(tmp_path / "a.pdf", "Konto Mustermann 1.234,56 EUR und mehr"))
    doc.xref_set_key(doc[0].xref, "UserUnit", "2")
    doc.save(tmp_path / "b.pdf")
    data, _hits, notes = clean(tmp_path / "b.pdf", "Mustermann")
    with pymupdf.open(tmp_path / "b.pdf") as old, pymupdf.open(stream=data, filetype="pdf") as new:
        assert notes == [] and new[0].rect == old[0].rect
        box, pix = old[0].search_for("Mustermann")[0], new[0].get_pixmap()
        middle = int(box.y0 + box.height / 2)
        assert {pix.pixel(x, middle) for x in range(int(box.x0) + 2, int(box.x1) - 2)} == {(0, 0, 0)}
        center, margin = int(box.x0 + box.width / 2), box.height * 0.15
        for y in (box.y0 + margin + 2, box.y1 - margin - 2):
            assert pix.pixel(center, int(y)) == (0, 0, 0)
        for y in (box.y0 + margin - 3, box.y1 - margin + 3):
            assert pix.pixel(center, int(y)) == (255,) * 3
        assert pix.pixel(int(box.x0) - 3, middle) == pix.pixel(int(box.x1) + 3, middle) == (255,) * 3


def test_many_places_are_marked_per_word(tmp_path):
    source = make(tmp_path / "a.pdf", *["Konto Mustermann 99,10 EUR"] * 50)
    with pymupdf.open(source) as doc:
        glyphs = engine.page_glyphs(doc[0], flags=engine.TEXT_FLAGS)
    text = "".join(glyph.char for glyph in glyphs)
    places = engine.matches(text, engine.build_terms(["Mustermann"]))
    gone = {i for _term, start, end in places for i in range(start, end + 1)}
    assert len(engine.areas(glyphs, gone)) == 50
    assert text_of(clean(source, "Mustermann")[0]).count("99,10 EUR") == 50


@pytest.mark.parametrize(("kind", "text", "day", "certain"), [
    ("Kauf", "Datum 05.01.2026 Valuta 04.01.2026 Schlusstag/-Zeit 02.01.2026 09:04", "2026-01-02", True),
    ("Kauf", "Handelstag Valuta Betrag 02.01.2026 04.01.2026 99,10", "2026-01-02", True),
    ("Kauf", "Market-Order Kauf am 2. Januar 2026, um 10:00 Uhr", "2026-01-02", True),
    ("Sparplan", "Sparplanausführung am 02.01.26", "2026-01-02", True),
    ("Kauf", "Ausführungstag 2026-01-02", "2026-01-02", True),
    ("Kauf", "Schlusstag 02.01.2026 Schlusstag 03.01.2026", "2026-01-02", False),
    ("Kauf", "Datum: 05.01.2026", "2026-01-05", False),
    ("Dividende", "Schlusstag 02.01.2026 Zahltag 04.01.2026", "2026-01-04", True),
    ("Depotauszug", "Depotauszug zum 31.12.2025", "2025-12-31", True),
    ("Kauf", "geb. 01.02.1980 Schlusstag 31.02.2026", "", False),
    ("Dividende", "Ex-Tag Zahltag 02.01.2026 05.01.2026", "2026-01-05", True),
    ("Kauf", "Valuta Schlusstag Betrag 04.01.2026 02.01.2026 99,10", "2026-01-02", True),
    ("Kauf", "Auftragsdatum Handelsdatum 01.01.2026 02.01.2026", "2026-01-02", True),
    ("Kauf", "Handelstag / Valuta: 02.01.2026 09:04 / 04.01.2026", "2026-01-02", True),
    ("Kauf", "Valuta Schlusstag 04.01.2026", "2026-01-04", False),
    ("Kauf", "Schlusstag 02.01.2026 04.01.2026", "2026-01-02", False),
    ("Kauf", "Valuta Kurs Schlusstag 04.01.2026 99,10 02.01.2026", "2026-01-04", False),
    ("Verkauf", "Steuer: Kauf am 03.05.2019 Datum 02.01.2026", "2026-01-02", False),
    ("Verkauf", "Verkauf am 02.01.2026 Steuer: Kauf am 03.05.2019", "2026-01-02", True),
    ("Kauf", "Die Ausführung erfolgte nach den Bedingungen vom 01.07.2023", "2023-07-01", False),
    ("Sparplan", "Nächste Ausführung am 02.02.2026 Ausführung am 02.01.2026", "2026-01-02", True),
    ("Kauf", "Schlusstag 03.05.2019 Datum 02.01.2026", "2019-05-03", False),
    ("Kosteninformation", "in der Fassung vom 08.10.2009, erstellt am 15.02.2026", "2026-02-15", True),
    ("Steuerbescheinigung", "Zeitraum vom 01.01.2025 bis 31.12.2025, Datum 15.02.2026",
     "2026-02-15", True),
    ("Depotauszug", "vom 01.01.2025 zum 31.12.2025", "2025-01-01", False),
    ("Depotauszug", "Stand 31.12.2025 Datum 05.01.2026", "2025-12-31", True),
    ("Kauf", "Letzter Handelstag 20.03.2026", "", False),
    ("Kauf", "Letzter Handelstag 20.03.2026 Schlusstag 02.01.2026", "2026-01-02", True),
    ("Kosteninformation", "Information nach Gesetz vom 01.03.2026", "2026-03-01", False),
    ("Dividende", "Zahltag: siehe unten Record-Tag 02.01.2026", "2026-01-02", False),
    ("Depotauszug", "Depotauszug Datum der Geburt: 01.02.1995", "", False),
    # Born after 1990, so that the limit for the year does not help.
    ("Kauf", "Datum Kunde geb. am 01.02.1995", "", False),
    ("Kauf", "Geburts-Datum: 01.02.1995", "", False),
    ("Kauf", "Geburts- datum 01.02.1995", "", False),
    ("Depotauszug", "Auftrag vom Depotinhaber Max, *01.02.1995", "", False),
    ("Depotauszug", "Datum: * 01.02.1995", "", False),
    ("Kauf", "Stand Geburtsdatum 01.02.1980 Datum Kunde geb. am 01.02.1980", "", False),
])
def test_day_of_the_transaction(kind, text, day, certain):
    assert find_date(text, kind) == (day, certain)


def test_date_stays_in_long_names():
    assert file_stem("Bank", "Kauf", [ONE], "2026-01-02") == f"Bank_Kauf_{ONE}_2026-01-02"
    long = file_stem("B" * 90, "K" * 90, [ONE] * 14, "2026-01-02")
    assert len(long) <= 200 and long.endswith("_2026-01-02")


def test_spellings_of_a_date():
    assert parse_date("1.2.95") == "1995-02-01" and parse_date("1.2.26") == "2026-02-01"
    assert date_spellings("1995-02-01").split("\n") == [
        "01.02.1995", "01.02.95", "1.2.1995", "1. februar 1995"]


def test_plain_background_is_no_scan(tmp_path):
    doc = pymupdf.open()
    page = doc.new_page()
    pix = pymupdf.Pixmap(pymupdf.csRGB, (0, 0, 9, 9), False)
    pix.clear_with(240)
    page.insert_image(page.rect, pixmap=pix, keep_proportion=False)
    page.insert_text((50, 60), "Seite 2 von 2 Musterstadt")
    doc.save(tmp_path / "a.pdf")
    assert "Musterstadt" not in text_of(clean(tmp_path / "a.pdf", "Musterstadt")[0])


def simple_font(tmp_path, **entries):
    """An embedded font that keeps its own table of letters."""
    font = Path("C:/Windows/Fonts/arial.ttf")
    if not font.exists():
        pytest.skip("needs a font file")
    doc = pymupdf.open(make(tmp_path / "a.pdf", "Kauf und noch etwas mehr Text"))
    program, descriptor, xref = (doc.get_new_xref() for _ in range(3))
    doc.update_object(program, "<<>>")
    doc.update_stream(program, font.read_bytes(), new=True)
    doc.update_object(descriptor, "<</Type/FontDescriptor/FontName/X/Flags 4/FontBBox[0 -200 1000 900]"
                      "/ItalicAngle 0/Ascent 900/Descent -200/CapHeight 700/StemV 80"
                      f"/FontFile2 {program} 0 R>>")
    extra = "".join(f"/{key} {value}" for key, value in entries.items())
    doc.update_object(xref, "<</Type/Font/Subtype/TrueType/BaseFont/X/FirstChar 65/LastChar 90"
                      f"/Widths[{'600 ' * 26}]/FontDescriptor {descriptor} 0 R{extra}>>")
    kind, where = doc.xref_get_key(doc[0].xref, "Resources")
    owner, prefix = (int(where.split()[0]), "") if kind == "xref" else (doc[0].xref, "Resources/")
    doc.xref_set_key(owner, prefix + "Font/T9", f"{xref} 0 R")
    content = doc[0].get_contents()[0]
    doc.update_stream(content, doc.xref_stream(content) + b"\nBT /T9 12 Tf 50 500 Td (BCKABJHIDG) Tj ET")
    doc.save(tmp_path / "b.pdf")
    return tmp_path / "b.pdf"


def test_font_with_its_own_table_is_refused(tmp_path):
    for entries in ({}, {"ToUnicode": "/Identity-H"}):
        with pytest.raises(engine.NotSafe, match="cannot be read"):
            clean(simple_font(tmp_path, **entries), "Max")
    clean(simple_font(tmp_path, Encoding="/WinAnsiEncoding"), "Max")


def test_short_number_inside_a_longer_one_is_noted(tmp_path):
    source = make(tmp_path / "a.pdf", "Kunde 4711471, Ref KD4711471, 0004711471, 4711471,00 EUR")
    assert clean(source, "4711471")[2] == ["still part of a longer word: 0004711471, KD4711471"]


def columns(tmp_path, *pieces):
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((50, 60), "Kauf und noch etwas mehr Text", fontsize=10)
    for x, y, text in pieces:
        page.insert_text((x, y), text, fontsize=10)
    doc.save(tmp_path / "a.pdf")
    return tmp_path / "a.pdf"


@pytest.mark.parametrize("pieces", [
    [(50, 200, "DE43 1234 5678"), (300, 200, "Betrag"), (50, 214, "9012 3456 78"), (300, 214, "99,10")],
    [(300, 200, "Betrag"), (300, 214, "99,10"), (50, 214, "9012 3456 78"), (50, 200, "DE43 1234 5678")],
])
def test_iban_beside_another_column(tmp_path, pieces):
    data, hits, notes = clean(columns(tmp_path, *pieces), "Max")
    text = text_of(data)
    assert "DE43" not in text and "9012" not in text and "Betrag" in text and "99,10" in text
    assert hits == {"IBAN (found automatically)": 1} and notes == []


def test_pieces_of_a_row_drawn_in_another_order(tmp_path):
    source = columns(tmp_path, (300, 200, "9012 3456 78"), (50, 200, "DE43 1234 5678"),
                     # Something below, so that only the row brings the pieces together.
                     (50, 214, "Betrag"), (50, 314, "Stück"),
                     (50 + pymupdf.get_text_length("Max", fontsize=10) + 4, 300, "Kurs"),
                     (50 + pymupdf.get_text_length("M", fontsize=10), 300, "ax"), (50, 300, "M"))
    text = text_of(clean(source, "Max")[0])
    assert "DE43" not in text and "9012" not in text and "ax" not in text and "Kurs" in text


def test_word_over_two_lines_or_drawn_backwards(tmp_path):
    width = pymupdf.get_text_length("Muster", fontsize=10)
    source = columns(tmp_path, (50, 200, "Muster-"), (300, 200, "12,00"), (50, 214, "mann"),
                     (300, 214, "99,10"), (50 + width, 300, "mann"), (50, 300, "Muster"))
    data, hits, _notes = clean(source, "Mustermann")
    assert "uster" not in text_of(data) and "99,10" in text_of(data) and hits == {"Mustermann": 2}


def test_columns_do_not_join_unrelated_numbers(tmp_path):
    source = columns(tmp_path, (50, 200, "Max"), (300, 200, "12345,00"), (50, 214, "Kurs"),
                     (300, 214, "678,00"))
    assert "12345,00" in text_of(clean(source, "12345678", "Max")[0])


def test_hidden_layer_and_symbols_are_noted(tmp_path):
    doc = pymupdf.open(make(tmp_path / "a.pdf", "Kauf und noch etwas mehr Text"))
    doc[0].insert_text((50, 200), "hidden Mustermann", oc=doc.add_ocg("layer", on=False))
    doc.save(tmp_path / "b.pdf")
    data, _hits, notes = clean(tmp_path / "b.pdf", "Mustermann")
    assert "Mustermann" not in text_of(data) and "switched off" in notes[0]


def test_odd_strings_do_not_break_the_check(tmp_path):
    doc = pymupdf.open(make(tmp_path / "a.pdf", "Kauf und noch etwas mehr Text"))
    content = doc[0].get_contents()[0]
    doc.update_stream(content, doc.xref_stream(content) + b"\nBT (\\9 \\8) Tj ET")
    assert engine.leftovers(doc.tobytes(), engine.build_terms(["12345678"])) == []


def test_amount_that_looks_like_a_date_of_birth():
    assert not found_in("10.011.980,00 EUR", "10.01.1980")
    assert found_in("10.01.1980 und 10011980", "10.01.1980") == ["10.01.1980", "10011980"]


def test_numbers_in_fonts_mean_nothing(tmp_path):
    doc = pymupdf.open(make(tmp_path / "a.pdf", "Kauf"))
    for key, expected in (("ToUnicode", []), ("Other", ["12345678"])):
        xref = doc.get_new_xref()
        doc.update_object(xref, "<<>>")
        doc.update_stream(xref, b"<12345678>", new=True)
        doc.xref_set_key(doc[0].xref, key, f"{xref} 0 R")
        assert engine.leftovers(doc.tobytes(), engine.build_terms(["12345678"])) == expected


def test_internal_names_are_checked(tmp_path):
    doc = pymupdf.open(make(tmp_path / "a.pdf", "Kauf"))
    form = doc.get_new_xref()
    doc.update_object(form, "<</Type/XObject/Subtype/Form/BBox[0 0 9 9]>>")
    doc.update_stream(form, b"q Q", new=True)
    doc.xref_set_key(doc[0].xref, "Resources", f"<</XObject<</Max {form} 0 R>>>>")
    assert engine.leftovers(doc.tobytes(), engine.build_terms(["Max", "Page"])) == ["Max"]


def test_check_reads_replacement_text_and_long_words(tmp_path):
    doc = pymupdf.open(make(tmp_path / "a.pdf", "Kauf"))
    doc.xref_set_key(doc[0].xref, "Note", "/Mustermann")
    assert engine.leftovers(doc.tobytes(), engine.build_terms(["Mustermann"]))
    doc = pymupdf.open(tmp_path / "a.pdf")
    content = doc[0].get_contents()[0]
    plain = doc.xref_stream(content)
    doc.update_stream(content, plain + b"\n% Mustermann\n")
    assert engine.leftovers(doc.tobytes(), engine.build_terms(["Mustermann"]))
    doc.update_stream(content, b"/Span <</ActualText (Max)>> BDC\n" + plain + b"\nEMC")
    assert engine.leftovers(doc.tobytes(), engine.build_terms(["Max"])) == ["Max"]


def test_fingerprint_knows_general_words(tmp_path):
    (tmp_path / "settings.json").write_text('{"words": ["Herr", "Frau"]}')
    store = Store(tmp_path)
    before = store.fingerprint()
    store.general_off = ["Frau"]
    assert store.fingerprint() != before


def test_fingerprint_of_older_results_stays_valid(tmp_path):
    words = hashlib.sha256(json.dumps([[], []]).encode()).hexdigest()
    assert Store(tmp_path).fingerprint() == words


def test_failed_saving_leaves_no_second_file(tmp_path, monkeypatch):
    store = Store(tmp_path)
    first = store.write("a", "Bank_Kauf", b"1")

    def fail():
        raise PermissionError

    with monkeypatch.context() as patch:
        patch.setattr(store, "save", fail)
        for digest, stem in (("b", "Bank_Kauf"), ("a", "Bank_Verkauf"), ("a", "Bank_Kauf")):
            with pytest.raises(PermissionError):
                store.write(digest, stem, b"2")
    assert [p.name for p in store.output.iterdir()] == ["Bank_Kauf.pdf"]
    assert first.read_bytes() == b"1" and store.previous("a") == first
    assert store.write("a", "Bank_Kauf", b"2") == first


def test_unknown_settings_are_kept_and_empty_folders_refused(tmp_path):
    file = tmp_path / "settings.private.json"
    file.write_text('{"later": [1], "terms": ["Max"]}')
    Store(tmp_path).save()
    assert json.loads(file.read_text())["later"] == [1]
    file.write_text('{"output": ""}')
    with pytest.raises(ValueError, match="output"):
        Store(tmp_path)


def test_older_results_with_a_single_mark_for_corrections(tmp_path):
    file = tmp_path / "settings.private.json"
    file.write_text('{"written": {"a": {"edited": true}, "b": {"edited": false}}}')
    written = Store(tmp_path).written
    assert written["a"].edited == ["bank", "kind", "isins", "date"] and written["b"].edited == []


@pytest.mark.parametrize("whole_page", [True, False])
def test_mask_without_colours(tmp_path, whole_page):
    """Logos are often stored as a mere shape."""
    doc = pymupdf.open(make(tmp_path / "a.pdf", *["Kauf Mustermann und noch etwas mehr Text"] * 4))
    pix = pymupdf.Pixmap(pymupdf.csRGB, (0, 0, 8, 8), False)
    pix.clear_with(100)
    area = doc[0].rect if whole_page else pymupdf.Rect(300, 300, 340, 340)
    xref = doc[0].insert_image(area, pixmap=pix, keep_proportion=False)
    doc.update_object(xref, "<</Type/XObject/Subtype/Image/Width 8/Height 8/ImageMask true"
                      "/BitsPerComponent 1>>")
    doc.update_stream(xref, bytes(range(8)), new=True)
    doc.save(tmp_path / "b.pdf")
    assert "Mustermann" not in text_of(clean(tmp_path / "b.pdf", "Mustermann")[0])


def in_row(*texts, y=200, step=100):
    return [(50 + step * n, y, text) for n, text in enumerate(texts)]


@pytest.mark.parametrize("label", [
    [(50, 200, "Interne Kennung")], [(50, 200, "Interne"), (105, 200, "Kennung")],
    [(50, 200, "Interne"), (50, 212, "Kennung")], [(56, 200, "Interne"), (50, 212, "Kennung:")],
])
@pytest.mark.parametrize("values", [
    [(200, 200, "1234567")], [(200, 206, "1234567")], [(200, 212, "1234567")],
    [(50, 226, "1234567")], [(200, 200, "1234567"), (300, 200, "AB-12"), (400, 200, "99/1234")],
    [(200, 200, "1234567"), (200, 212, "7654321")],
])
def test_words_of_two_words_in_cells_and_lines(tmp_path, label, values):
    if len({y for _x, y, _text in (*label, *values)}) > 1 and label[-1][1] == 200 \
            and values[0][0] == 200 and values[0][1] > 200:
        return  # the value stands beside the second line of the word, which is not there
    source = columns(tmp_path, *label, *values, (50, 300, "Kurs 99,10"))
    data, hits, notes = engine.clean_pdf(source, engine.build_terms([], [], ["Interne Kennung"]))
    text = text_of(data)
    assert not [part for _x, _y, part in values if part in text]
    assert "Kennung" not in text and "Kurs 99,10" in text and not notes
    assert hits["Interne Kennung"] == 1


def test_two_words_of_the_list_in_a_row(tmp_path):
    source = columns(tmp_path, *in_row("Interne Kennung", "1234567"))
    data, _hits, notes = engine.clean_pdf(source, engine.build_terms([], [], ["Interne", "Kennung"]))
    assert "1234567" not in text_of(data) and not notes


@pytest.mark.parametrize(("pieces", "gone", "stays"), [
    (in_row("Kennung", "1234567", "12345", "AB 99"), ["12345", "AB", "99"], []),
    (in_row("Kennung 1234567", "", "AB-12", "99/1234"), ["AB-12", "99/1234"], []),
    (in_row("Kennung", "1234567", "02.01.2026", "99,10 EUR", "5 Stück", "7654321"), ["7654321"],
     ["02.01.2026", "99,10 EUR", "5 Stück"]),
    (in_row("Kennung", "01.02.1980", "03.04.1985", "05.06.1990"), ["1980", "1985", "1990"], []),
    (in_row("Kennung", "1.234,00", "EUR 99,10", "495,50 EUR"), ["1.234", "99,10", "495,50"], []),
    (in_row("Kennung", "1234567", "-", "7654321"), ["7654321"], []),
    (in_row("Kennung", "1234567", "Kunde", "7654321"), [], ["Kunde", "7654321"]),
    (in_row("Kennung", "1234567", "Kunde", ": 7654321"), [], ["Kunde", "7654321"]),
    (in_row("Kennung", "1234567", "WKN 123456", "XX000SAMPL08"), [], ["WKN 123456"]),
    (in_row("Kennung", "1234567", "XX000SAMPL08", "7654321"), ["7654321"], ["XX000SAMPL08"]),
    (in_row("Kennung:", "1234567", "Muster", "7654321"), ["7654321"], ["Muster"]),
    (in_row("Kennung:", "Anna A", "Bernd B", "Clara C"), ["Anna", "Bernd", "Clara"], []),
    (in_row("Kennung:", "Anna A", "Ort: Musterstadt"), ["Anna"], ["Ort: Musterstadt"]),
    ([*in_row("Kennung: Anna A"), (300, 200, "Wertpapierabrechnung")], ["Anna"],
     ["Wertpapierabrechnung"]),
    ([*in_row("Kennung", "1234567", "AB-12", "99/1"), *in_row("Kurs", "99,10", "98,10", y=214),
      *in_row("Stück", "10001", "10002", "10003", y=228)], ["AB-12", "99/1"],
     ["99,10", "98,10", "10001", "10002", "10003"]),
    # More lines of the same word, in every column
    ([*in_row("Kennung", "1234567", "2234567"), (150, 214, "1234568"), (250, 214, "2234568")],
     ["1234568", "2234568"], []),
    # A heading for the whole line below it, or for its own column only
    ([(50, 200, "Kennung"), *in_row("1234567", "7654321", y=214)], ["7654321"], []),
    ([*in_row("Kennung", "Kurs"), *in_row("1234567", "7654321", y=214)], [], ["7654321"]),
])
def test_values_in_every_column(tmp_path, pieces, gone, stays):
    source = columns(tmp_path, *(piece for piece in pieces if piece[2]))
    data, _hits, notes = engine.clean_pdf(source, engine.build_terms([], [], ["Kennung"]))
    text = text_of(data)
    assert not [word for word in ("Kennung", "1234567", *gone) if word in text]
    assert not [word for word in stays if word not in text] and not notes


HEAD_ROW = [(50, 200, "Datum"), (200, 200, "Vorgangsnummer"), (350, 200, "Kurs")]


@pytest.mark.parametrize(("pieces", "gone", "stays"), [
    ([(50, 200, "Vorgangsnummer 123456 vom 02.01.2026")], ["123456"], ["vom 02.01.2026"]),
    ([(50, 200, "Vorgangsnummer: AB 1234 5678, Kurs 5")], ["AB", "1234", "5678"], ["Kurs 5"]),
    ([(50, 200, "Vorgangsnummer 4711 10 Stück zu 99,10 EUR")], ["4711"], ["10 Stück zu 99,10"]),
    ([(50, 200, "Vorgangsnummer-Nr. (Kunde): 77-12")], ["77-12"], []),
    ([(50, 200, "Vorgangsnummer"), (300, 200, ": 4711/88-A"), (50, 214, "Datum"),
      (300, 214, "02.01.2026")], ["4711", "88-A"], ["Datum", "02.01.2026"]),
    ([*HEAD_ROW, (50, 214, "02.01.2026"), (200, 214, "998877"), (350, 214, "99,10")],
     ["998877"], ["Datum", "Kurs", "02.01.2026", "99,10"]),
    ([(100, 200, "Vorgangsnummer"), (90, 214, "1234 5678 9012 3456 7890")],
     ["1234", "5678", "7890"], []),
    ([(50, 200, "Vorgangsnummer"), (300, 200, "02.01.2026"), (50, 214, "998877")],
     ["998877"], ["02.01.2026"]),
    ([(50, 200, "Vorgangsnummer"), (50, 260, "998877")], [], ["998877"]),
    ([(50, 200, "Vorgangsnummer finden Sie auf"), (50, 214, "Seite 2 und 12345")],
     [], ["Seite 2 und 12345"]),
    ([(50, 200, "Berater: Frau Beispiel Filiale: Musterstadt")], ["Frau", "Beispiel"],
     ["Filiale: Musterstadt"]),
    ([(50, 200, "Berater:"), (300, 200, "Frau Beispiel")], ["Frau", "Beispiel"], []),
    ([(50, 200, "Berater:"), (50, 214, "Frau Beispiel"), (50, 228, "Kurs 99,10")],
     ["Frau", "Beispiel"], ["Kurs 99,10"]),
    ([(50, 200, "Berater"), (300, 200, ": Frau Beispiel")], ["Frau", "Beispiel"], []),
    ([(50, 200, "Berater:"), (50, 214, "Ort: Musterstadt")], [], ["Ort: Musterstadt"]),
    ([(50, 200, "Berater:"), (50, 214, "Datum: 02.01.2026")], [], ["Datum: 02.01.2026"]),
    ([(50, 200, "Berater Frau Beispiel")], [], ["Frau Beispiel"]),
    ([(50, 200, "Beraterkurs 99,10")], [], ["Beraterkurs 99,10"]),
    # Several values
    ([(50, 200, "Vorgangsnummer"), (50, 214, "1234567"), (50, 228, "Kauf"), (50, 242, "1234568"),
      (50, 256, "A-99")], ["1234567", "1234568", "A-99"], ["Kauf"]),
    ([*HEAD_ROW, (50, 214, "02.01.2026"), (200, 214, "998877"), (350, 214, "123123"),
      (200, 228, "998878"), (350, 228, "123124")], ["998877", "998878"], ["123123", "123124"]),
    ([(50, 200, "Vorgangsnummer: 1234567, 1234568/1234569 und 1234570, Kurs 5")],
     ["1234567", "1234568", "1234569", "1234570"], ["Kurs 5"]),
    ([(50, 200, "Vorgangsnummer: 1234567,"), (50, 214, "1234568 Kurs 5")],
     ["1234567", "1234568"], ["Kurs 5"]),
    ([(50, 200, "Vorgangsnummer: 1234-5678-"), (50, 214, "9012-3456"), (50, 228, "7654-3210")],
     ["1234", "9012"], ["7654-3210"]),
    ([(50, 200, "Vorgangsnummer"), (200, 200, "1234567"), (300, 200, "1234568"),
      (200, 214, "1234569"), (50, 228, "Kunde"), (200, 228, "7654321")],
     ["1234567", "1234568", "1234569"], ["7654321"]),
    ([(50, 200, "Vorgangsnummer 4711, WKN 123456, 5 Stück")], ["4711"], ["WKN 123456, 5 Stück"]),
    ([(50, 200, "Vorgangsnummer 4711, 5 Stück, 02.01.2026")], ["4711"], ["5 Stück, 02.01.2026"]),
    # Groups
    ([(50, 200, "Vorgangsnummer 123 456 7")], ["7"], []),
    ([(50, 200, "Vorgangsnummer ab12 cd34 ef56")], ["cd34", "ef56"], []),
    ([(50, 200, "Vorgangsnummer 4711 ABC 0815")], ["ABC", "0815"], []),
    ([(50, 200, "Vorgangsnummer 1234 5678 Storno")], ["5678"], ["Storno"]),
    ([(50, 200, "Vorgangsnummer 998877 EUR 100")], ["998877"], ["EUR 100"]),
    ([(50, 200, "Vorgangsnummer 1234567 100 Muster AG"), (50, 300, "Seite 1234567")],
     ["1234567"], ["Muster AG", "Seite"]),
    # Plural, or without a space
    ([(50, 200, "Vorgangsnummern: 1234567, 1234568")], ["1234567", "1234568"], []),
    ([(50, 200, "Vorgangsnummer1234567")], ["1234567"], []),
    # Short values and days go only where they stand behind the word.
    ([(50, 200, "Vorgangsnummer 4711"), (50, 300, "Seite 4711")], [], ["Seite 4711"]),
    ([(50, 200, "Vorgangsnummer 02.01.2026"), (50, 300, "am 02.01.2026")], [], ["am 02.01.2026"]),
    # Longer numbers go everywhere, but not as part of an amount.
    ([(50, 200, "Vorgangsnummer 123456"), (50, 300, "Seite 1 / 123456"),
      (50, 330, "Betrag 123456,00")], ["/ 123456"], ["Seite 1", "123456,00"]),
    ([(50, 200, "Berater XX000SAMPL08"), (50, 300, "ISIN XX000SAMPL08")], [],
     ["ISIN XX000SAMPL08"]),
])
def test_value_behind_a_word(tmp_path, pieces, gone, stays):
    source = columns(tmp_path, *pieces)
    terms = engine.build_terms([], [], ["Vorgangsnummer", "Berater"])
    data, _hits, notes = engine.clean_pdf(source, terms)
    text = text_of(data)
    assert not [word for word in gone if word in text]
    assert not [word for word in stays if word not in text]
    quiet = ("Beraterkurs", "ISIN", "Seite 4711", "am 02.01.2026")
    assert bool(notes) == (not gone and not any(word in text for word in quiet))


@pytest.mark.parametrize(("lines", "note"), [
    (["Vorgangsnummer: 1234567", "Kauf", "Vorgangsnummer lautet wie folgt: 998877"], "more numbers"),
    (["Vorgangsnummer: 1234567", "Kauf", "Vorgangsnummer lautet wie folgt: 1234567"], None),
    (["Vorgangsnummer: 1234567", "Kauf", "Bitte die Vorgangsnummer angeben, Stand 2026"], None),
    (["Vorgangsnummer: 1234567, 02.01.2026, 1234568"], "more numbers"),
    (["Vorgangsnummer", "998877", "12345 Musterstadt"], "more numbers"),
    (["Vorgangsnummer", "1234567", *[""] * 8, "1234568"], "more numbers"),
    (["Vorgangsnummer: 998877", "12345 Musterstadt"], None),
    (["Kundenvorgangsnummer: 1234567"], "longer word: Kundenvorgangsnummer"),
    (["Kundenvorgangsnummer: 99,10"], None),
    (["Die Vorgangsnummer finden Sie oben"], "no value found"),
])
def test_numbers_that_may_belong_to_a_word_are_noted(tmp_path, lines, note):
    source = columns(tmp_path, *[(50, 200 + 14 * n, line) for n, line in enumerate(lines)])
    notes = engine.clean_pdf(source, engine.build_terms([], [], ["Vorgangsnummer"]))[2]
    assert len(notes) == bool(note) and (not note or note in notes[0])


@pytest.mark.parametrize("word", ["Referenznr.:", "Referenznr.", "Referenz-Nr"])
@pytest.mark.parametrize("text", [
    "Referenznr.: ", "Referenznr.:", "Referenznr. : ", "Referenz-Nr. ", "Referenz-Nr.(Kunde): ",
    "Referenz-Nr. / ",
])
def test_value_behind_an_abbreviation(tmp_path, word, text):
    terms = engine.build_terms([], [], [word])
    for pieces in ([(50, 200, f"{text}AB12-345/6 vom 02.01.2026")],
                   [(50, 200, text), (300, 200, "AB12-345/6"), (50, 214, "vom 02.01.2026")]):
        data, _hits, notes = engine.clean_pdf(columns(tmp_path, *pieces), terms)
        assert "345" not in text_of(data) and "vom 02.01.2026" in text_of(data) and not notes


@pytest.mark.parametrize(("word", "text"), [
    ("Referenznummer", "Referenznr.: "), ("Referenznr.", "Referenznummer: "),
    ("Referenz-Nr.:", "Referenznummer "), ("Referenz-Nummer", "REFERENZ-NR. "),
    ("Nummer", "Nr. "), ("Nr.", "Nummer: "), ("Aufträgenummer", "Auftraege-Nr. "),
])
def test_abbreviated_number(tmp_path, word, text):
    source = columns(tmp_path, (50, 200, f"{text}123456 vom 02.01.2026"))
    data, hits, notes = engine.clean_pdf(source, engine.build_terms([], [], [word]))
    assert "123456" not in text_of(data) and "vom 02.01.2026" in text_of(data)
    assert hits[word] == 1 and not notes


def test_abbreviated_number_in_other_words():
    assert found_in("Kunden-Nr. 4711, Kundennummer 4711", "Kundennummer 4711") == [
        "Kunden-Nr. 4711", "Kundennummer 4711"]
    assert not found_in("Kundennummern", "Nr")
    assert engine.variants("Nummernkonto") == {"nummernkonto"}


def test_value_behind_a_word_on_a_rotated_page(tmp_path):
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((300, 400), "Vorgangsnummer: 123456 vom 02.01.2026", rotate=90)
    page.insert_text((50, 60), "Kauf und noch etwas mehr Text")
    doc.save(tmp_path / "a.pdf")
    data = engine.clean_pdf(tmp_path / "a.pdf", engine.build_terms([], [], ["Vorgangsnummer"]))[0]
    assert "123456" not in text_of(data) and "02.01.2026" in text_of(data)


def test_error_log_stays_small(tmp_path, monkeypatch):
    monkeypatch.setattr(errorlog, "LARGEST", 1000)
    for number in range(30):
        errorlog.write(KeyError("Mustermann"), tmp_path)
    log = (tmp_path / "errors.log").read_text("utf-8")
    assert 0 < len(log) < 1200 and "Mustermann" not in log and log.startswith("20")
    errorlog.write(KeyError("x"), tmp_path / "missing")  # must not fail


def test_error_log_names_the_cause():
    try:
        try:
            int("Mustermann")
        except ValueError as error:
            raise RuntimeError("no luck") from error
    except RuntimeError as error:
        text = errorlog.entry(error)
    assert "RuntimeError: no luck" in text and "ValueError: invalid literal" in text
    assert text.count("Mustermann") == 1  # only the line of the program itself


@pytest.mark.parametrize(("size", "width"), [(4, 1), (5, 1), (8, 0.5), (10, 1), (30, 1)])
def test_narrow_letters_at_the_edge_are_removed(tmp_path, size, width):
    doc = pymupdf.open(make(tmp_path / "a.pdf", "Kauf und noch etwas mehr Text"))
    for number, word in enumerate(("Karl", "Till", "Jill", "Ivii")):
        at = pymupdf.Point(50, 200 + number * 40)
        doc[0].insert_text(at, f"Herr {word} Meier", fontsize=size,
                           morph=(at, pymupdf.Matrix(width, 1)))
    doc.save(tmp_path / "b.pdf")
    data, _hits, notes = clean(tmp_path / "b.pdf", "Karl", "Till", "Jill", "Ivii")
    assert text_of(data).split()[6:] == ["Herr", "Meier"] * 4 and not notes


def test_letter_that_stays_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "remove", lambda *_: None)
    with pytest.raises(engine.NotSafe, match="could not be removed"):
        clean(make(tmp_path / "a.pdf", "Kauf Max und noch etwas mehr Text"), "Max")


CMAP = ("/CIDInit /ProcSet findresource begin 12 dict begin begincmap /CMapName /X def /CMapType 2 def "
        "1 begincodespacerange <00> <FF> endcodespacerange {} endcmap end end")
ALL = " ".join(f"<{code:04X}>" for code in range(65, 91))


@pytest.mark.parametrize(("letters", "encoding", "result"), [
    ("", None, "refused"),
    ("1 beginbfchar <5A> <0041> endbfchar", None, "refused"),
    ("1 beginbfrange <41> <5A> <0000> endbfrange", None, "refused"),
    ("1 beginbfrange <42> <4A> <0042> endbfrange", None, "noted"),  # one letter is missing
    ("1 beginbfrange <41> <5A> <0041> endbfrange", None, "read"),
    (f"1 beginbfrange <41> <5A> [{ALL}] endbfrange", None, "read"),
    ("", "/WinAnsiEncoding", "read"),
    ("", "<</Type/Encoding/Differences[65/M/a/x/space/u/s/t/e/r/m/n]>>", "read"),
    ("", "<</Type/Encoding/Differences[65/g1/g2/g3/g4/g5/g6/g7/g8/g9/g10/g11]>>", "refused"),
])
def test_incomplete_list_of_letters(tmp_path, letters, encoding, result):
    doc = pymupdf.open(simple_font(tmp_path, **({"Encoding": encoding} if encoding else {})))
    font = next(x for x in range(1, doc.xref_length()) if doc.xref_get_key(x, "BaseFont")[1] == "/X")
    stream = doc.get_new_xref()
    doc.update_object(stream, "<<>>")
    doc.update_stream(stream, CMAP.format(letters).encode(), new=True)
    doc.xref_set_key(font, "ToUnicode", f"{stream} 0 R")
    doc.save(tmp_path / "c.pdf")
    if result == "refused":
        with pytest.raises(engine.NotSafe, match="cannot be read"):
            clean(tmp_path / "c.pdf", "Max")
    else:
        notes = clean(tmp_path / "c.pdf", "Max")[2]
        assert ["cannot be read" in note for note in notes] == [True] * (result == "noted")


def scanned(tmp_path):
    lines = ["Herr Max Mustermann, Musterweg 1", "Kauf von 5 Stück zum Kurs von 99,10 EUR",
             "Schlusstag 02.01.2026"]
    page = pymupdf.open(make(tmp_path / "p.pdf", *lines))[0]
    return lines, page, page.get_pixmap(dpi=100, colorspace=pymupdf.csGRAY)


def test_picture_within_the_page_content_loses_the_pixels(tmp_path):
    lines, original, pix = scanned(tmp_path)
    doc = pymupdf.open()
    page = doc.new_page()
    for number, line in enumerate(lines):
        page.insert_text((50, 60 + number * 14), line, fontsize=10, render_mode=3)
    content = page.get_contents()[0]
    picture = (f"q {page.rect.width} 0 0 {page.rect.height} 0 0 cm BI /W {pix.width} /H {pix.height}"
               f" /CS /G /BPC 8 /F /AHx ID {pix.samples.hex()}> EI Q\n")
    doc.update_stream(content, picture.encode() + doc.xref_stream(content))
    doc.save(tmp_path / "a.pdf")
    data, _hits, notes = clean(tmp_path / "a.pdf", "Mustermann")
    assert notes == ["page 1 has pictures (logo, QR code?)"]
    with pymupdf.open(stream=data, filetype="pdf") as result:
        blocks = result[0].get_text("dict", flags=pymupdf.TEXT_PRESERVE_IMAGES)["blocks"]
        image = pymupdf.Pixmap(next(b["image"] for b in blocks if b["type"] == 1))
    scale = image.width / original.rect.width
    box = original.search_for("Mustermann")[0] * pymupdf.Matrix(scale, scale)
    assert len({image.pixel(x, y) for x in range(int(box.x0) + 2, int(box.x1) - 2)
                for y in range(int(box.y0) + 2, int(box.y1) - 2)}) == 1


def test_pale_scan_and_scan_as_a_mask_are_refused(tmp_path):
    _lines, _original, pix = scanned(tmp_path)
    pale = pymupdf.Pixmap(pymupdf.csGRAY, pix.width, pix.height,
                          bytes(225 + shade * 30 // 255 for shade in pix.samples), False)
    pix.invert_irect()
    black = pymupdf.Pixmap(pymupdf.csGRAY, pix.irect, False)
    black.clear_with(0)
    for number, picture in enumerate((
            {"pixmap": pale}, {"stream": black.tobytes("png"), "mask": pix.tobytes("png")})):
        doc = pymupdf.open()
        page = doc.new_page()
        page.insert_image(page.rect, **picture)
        doc.save(tmp_path / f"{number}.pdf")
        with pytest.raises(engine.NotSafe, match="scan"):
            clean(tmp_path / f"{number}.pdf", "Max")


def test_form_fields_and_notes_become_text(tmp_path):
    doc = pymupdf.open(make(tmp_path / "a.pdf", "Kauf und noch etwas mehr Text"))
    field = pymupdf.Widget()
    field.field_name, field.field_type = "name", pymupdf.PDF_WIDGET_TYPE_TEXT
    field.field_value, field.rect = "Mustermann Feldwert", pymupdf.Rect(50, 200, 300, 220)
    doc[0].add_widget(field)
    doc[0].add_freetext_annot(pymupdf.Rect(50, 300, 300, 330), "Mustermann Notiz")
    for xref in (doc[0].xref, doc[0].get_fonts()[0][0]):
        doc.xref_set_key(xref, "PieceInfo", "<</X<</Private(Other)>>>>")
    doc.save(tmp_path / "b.pdf")
    data = clean(tmp_path / "b.pdf", "Mustermann")[0]
    text = text_of(data)
    assert "Mustermann" not in text and "Feldwert" in text and "Notiz" in text
    assert b"Private" not in data


def test_two_brokers_with_similar_weight_are_uncertain():
    found = detect(f"Wertpapierabrechnung Kauf {ONE} {EXAMPLE} {SAMPLE} {DAY}", BROKERS)
    assert found.doubts == {"bank": "broker uncertain"}


def test_result_in_another_folder_does_not_count(tmp_path):
    store = Store(tmp_path)
    store.write("digest", "a", b"data")
    assert store.previous("digest")
    store.output = tmp_path / "Other"
    assert store.previous("digest") is None


def test_error_log_leaves_out_names_without_marks(tmp_path):
    for error in (RuntimeError("unknown colorspace: Mustermann"),
                  pymupdf.FileDataError("Mustermann is no object")):
        assert "Mustermann" not in errorlog.describe(error)
    try:
        pymupdf.open(tmp_path / "Mustermann.pdf")
    except Exception as error:
        assert "Mustermann" not in errorlog.describe(error)
    else:
        raise AssertionError


# Two tables side by side: rows "Kennung" and "Kurs" on the left, "Kunde" and "Ort" on the right
TABLES = [(50, 200, "Kennung"), (160, 200, "Muster A"), (240, 200, "99,10"),
          (50, 214, "Kurs"), (160, 214, "1,00"), (240, 214, "2,00"),
          (330, 200, "Kunde"), (450, 200, "Beispiel"), (330, 214, "Ort"), (450, 214, "Musterstadt")]
LEFT, RIGHT = ["Kennung", "Muster A", "99,10"], ["Kunde", "Beispiel"]
BELOW = ["Kurs", "1,00", "2,00", "Ort", "Musterstadt"]


@pytest.mark.parametrize(("rows", "pieces", "gone", "stays"), [
    ({"Kennung": 0}, TABLES, LEFT + RIGHT, BELOW),
    ({"Kennung": 0.4}, TABLES, LEFT, RIGHT + BELOW),
    ({"Kunde": 0}, TABLES, RIGHT, LEFT + BELOW),
    ({"kennung": 0.4, "KUNDE": 0}, TABLES, LEFT + RIGHT, BELOW),
    # Whatever stands in the columns, also in several lines
    ({"Kennung": 0}, [*in_row("Kennung", "5 Stück", "02.01.2026", "XX000SAMPL08"),
                      *in_row("Kurs", "1,00", y=214)],
     ["Kennung", "Stück", "2026", "SAMPL"], ["Kurs", "1,00"]),
    ({"Kennung": 0}, [*in_row("Kennung", "Anna"), (150, 212, "Musterweg 1"), (150, 224, "Musterort"),
                      *in_row("Kurs", "1,00", y=236)], ["Anna", "Musterweg", "Musterort"], ["Kurs", "1,00"]),
    ({"Interne Kennung": 0}, [(50, 200, "Interne"), (50, 212, "Kennung"), (200, 206, "Anna"),
                              *in_row("Kurs", "1,00", y=226)], ["Interne", "Kennung", "Anna"], ["Kurs", "1,00"]),
    # In one cell, and texts that only contain the word
    ({"Kennung": 0}, [(50, 200, "Kennung: Anna"), (50, 230, "Kennung 77"), (50, 260, "Kennung finden Sie oben"),
                      (50, 290, "Ihre Kennung: 5"), (50, 320, "Kennungen: 6")],
     ["Anna", "77"], ["Kennung finden Sie oben", "Ihre Kennung: 5", "Kennungen: 6"]),
    # A longer number of the row is removed everywhere, a short one is not.
    ({"Kennung": 0}, [*in_row("Kennung", "1234567", "12"), (50, 300, "Seite 12 zu 1234567")],
     ["1234567"], ["Seite 12 zu"]),
])
def test_rows_of_tables(tmp_path, rows, pieces, gone, stays):
    data, hits, notes = engine.clean_pdf(columns(tmp_path, *pieces), engine.build_terms([], rows=rows))
    text = text_of(data)
    assert not [word for word in gone if re.search(rf"(?m)^{re.escape(word)}$", text)]
    assert not [word for word in stays if word not in text]
    assert not notes and set(rows) <= set(hits)


def test_row_that_is_still_there_is_noticed(tmp_path):
    data = columns(tmp_path, *TABLES).read_bytes()
    assert engine.leftovers(data, engine.build_terms([], rows={"Kennung": 0.4})) == ["Kennung"]
    assert engine.leftovers(data, engine.build_terms([], rows={"Muster": 0, "Unbekannt": 0})) == ["Muster"]


SPLIT = [(50, 200, "Interne"), (50, 212, "Kennung")]


@pytest.mark.parametrize(("pieces", "area", "found"), [
    (TABLES, (45, 190, 290, 203), [("Kennung", 0.36)]),
    (TABLES, (45, 190, 290, 216), [("Kennung", 0.36), ("Kurs", 0.35)]),
    (TABLES, (230, 204, 290, 217), [("Kurs", 0.35)]),  # only the last value
    (TABLES, (325, 190, 500, 203), [("Kunde", 0)]),
    (TABLES, (45, 190, 560, 203), [("Kennung", 0)]),
    (TABLES, (45, 190, 80, 203), [("Kennung", 0)]),
    ([*SPLIT, (200, 200, "Anna")], (45, 190, 290, 216), [("Interne Kennung", 0)]),
    ([*SPLIT, (200, 206, "Anna")], (45, 190, 290, 216), [("Interne Kennung", 0)]),
    ([*SPLIT, (200, 206, "Anna"), (400, 206, "Kunde")], (45, 190, 290, 216),
     [("Interne Kennung", 0.29)]),
    ([(50, 200, "Kennung Nr. 4711 AB")], (45, 190, 290, 216), [("Kennung Nr.", 0)]),
    ([(50, 200, "Kennung: Anna")], (45, 190, 290, 216), [("Kennung", 0)]),
    ([(50, 200, "02.01.2026")], (45, 190, 290, 216), []),
    (TABLES, (45, 400, 290, 416), []),
])
def test_marked_rows(tmp_path, pieces, area, found):
    with pymupdf.open(columns(tmp_path, *pieces)) as doc:
        marked = engine.rows_at(doc[0], pymupdf.Rect(area))
    assert [label for label, _width in marked] == [label for label, _width in found]
    assert [width for _label, width in marked] == pytest.approx([w for _l, w in found], abs=0.02)


def test_rows_are_saved(tmp_path):
    store = Store(tmp_path)
    before = store.fingerprint()
    store.rows, store.row_widths = ["Kennung", "Kurs"], {"Kennung": 0.4, "Kunde": 0.5}
    store.save()
    again = Store(tmp_path)
    assert again.row_terms() == {"Kennung": 0.4, "Kurs": 0} and "Kunde" not in again.row_widths
    assert before != again.fingerprint() == store.fingerprint()
    again.row_widths["Kennung"] = 0.5
    assert again.fingerprint() != store.fingerprint()
    for wrong in ('{"a": "x"}', '{"a": 2}', '{"a": true}', "[]"):
        store.file.write_text(f'{{"row_widths": {wrong}}}')
        with pytest.raises(ValueError, match="row_widths"):
            Store(tmp_path)
