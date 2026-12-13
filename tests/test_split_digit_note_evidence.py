import pytest

from tarjomeh.parsers.pdf_parser import _join_span_texts, _line_superscript_markers, _markers_in_text
from tarjomeh.quality.integrity import PostEditIntegrityGate, extract_note_markers
from tarjomeh.quality.note_evidence import paragraph_note_evidence, scoped_note_evidence


def _proof(before, raw="1 0 ", flags=1):
    spans = [{"text": before}, {"text": raw, "flags": flags}]
    offsets = {}
    source = _join_span_texts(spans, offsets)
    records = _line_superscript_markers(spans, source, offsets)
    return source, _markers_in_text(source, records)


def test_raised_spaced_digits_are_one_bound_note_and_not_two_quantities():
    source, records = _proof("The argument ends (with equality). ")
    evidence = paragraph_note_evidence(source, {"superscript_markers": records})
    assert extract_note_markers(source, note_evidence=evidence) == ["10"]
    assert evidence["cues"][0]["surface"] == "1 0"
    assert scoped_note_evidence(source.split("ends ", 1)[1], source, evidence)["cues"][0]["marker"] == "10"
    gate = PostEditIntegrityGate(note_source=source, note_evidence=evidence)
    assert gate.evaluate(source, "The argument ends with equality.\u00b9\u2070").accepted
    assert not gate.evaluate(source, "The argument ends with equality.").accepted
    assert not gate.evaluate(source, "The argument ends with equality. 1 0").accepted


@pytest.mark.parametrize("before,raw,flags", [
    ("Ordinary prose. ", "1 0", 0),
    ("The power x", "1 0", 1),
    ("The equation is x=2.", "1 0", 1),
    ("The next value is ", "1 0", 1),
    ("Section 1.", "1 0 0 0", 1),
])
def test_unproved_separated_digits_do_not_become_note_evidence(before, raw, flags):
    source, records = _proof(before, raw, flags)
    assert not paragraph_note_evidence(source, {"superscript_markers": records})["cues"]


def test_non_geometry_record_cannot_opt_in_by_spacing_alone():
    source = "The text ends. 1 0"
    record = {"text": "1 0", "context_before": "The text ends. "}
    assert not paragraph_note_evidence(source, {"superscript_markers": [record]})["cues"]


@pytest.mark.parametrize("layout", ["target_only", "inline", "side_by_side"])
def test_split_note_survives_docx_read_back_without_changing_canonical(tmp_path, layout):
    from tarjomeh.core.render_identity import RenderChangeLedger, compare_docx_to_rendered
    from tarjomeh.exporters.base import TranslatedDocument, TranslatedParagraph
    from tarjomeh.exporters.docx_exporter import DocxExporter

    source, records = _proof("The argument ends (with equality). ")
    canonical = "The argument ends with equality.\u00b9\u2070"
    paragraph = TranslatedParagraph(0, source, canonical, metadata={"superscript_markers": records})
    document = TranslatedDocument(title="Review", paragraphs=[paragraph])
    frozen = RenderChangeLedger(document).canonical
    path = tmp_path / "review.docx"
    DocxExporter().export(document, path, bilingual_mode=layout)
    report = compare_docx_to_rendered(document, path, layout, canonical_texts=frozen)
    assert report["passed"] and paragraph.translated_text == canonical
    assert not report["source_note_cues"][0]["legacy_source_fidelity_missing"]
    paragraph.translated_text = canonical[:-2]
    DocxExporter().export(document, path, bilingual_mode=layout)
    assert not compare_docx_to_rendered(document, path, layout, canonical_texts=frozen)["passed"]
