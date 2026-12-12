"""Source-bound obligations survive glossary recovery and paragraph formatting."""

from types import SimpleNamespace

import pytest

from test_v20812_pipeline_export import run_chunk
from test_v2217_note_prompt_guidance import FIRST, SECOND, SOURCE, TARGET, _chunk, _record, _rows
from tarjomeh.core.paragraph_protocol import encode_paragraph_units
from tarjomeh.glossary.compliance import ComplianceReport, Violation
from tarjomeh.persian.typography import PersianTypographer
from tarjomeh.quality.integrity import PostEditIntegrityGate
from tarjomeh.quality.note_evidence import (
    attach_chunk_note_evidence,
    note_prompt_guidance,
    paragraph_note_evidence,
    revision_audit_evidence,
    text_hash,
)


def _gate():
    _, kwargs = run_chunk(SOURCE, TARGET)
    evidence = _chunk(kwargs).metadata["source_note_evidence_v1"]
    return PostEditIntegrityGate(note_source=SOURCE, note_evidence=evidence)


def test_glossary_cannot_promote_a_quarantined_draft():
    missing = TARGET.replace("\u00b9", "")
    revised = missing.replace("\u0634\u0631\u062d", "\u062a\u0648\u0636\u06cc\u062d")
    pipeline, kwargs = run_chunk(SOURCE, missing)
    _chunk(kwargs)
    pipeline.warnings = []
    pipeline.config.glossary.enable_compliance_check = True
    kwargs["compliance_checker"].check.return_value = ComplianceReport(
        [Violation("explains", "\u062a\u0648\u0636\u06cc\u062d")], 1
    )
    marked, _ = encode_paragraph_units(revised.split("\n\n"))
    pipeline.llm_client.complete.side_effect = lambda **kw: (
        marked if kw.get("_operation") == "glossary_auto_correction" else missing
    )

    with pytest.raises(ValueError):
        pipeline._translate_single_chunk(**kwargs)
    events = [(call.args[2], call.args[3]) for call in pipeline.db.log_chunk_event.call_args_list]
    corrections = [p for kind, p in events if kind == "glossary_auto_correct_attempt"]
    assert corrections and all(not p["integrity_accepted"] for p in corrections)
    assert not any(kind == "translation_baseline_repaired" for kind, _ in events)


def test_removing_a_target_invented_note_does_not_remove_a_source_obligation():
    gate = _gate()
    extra = TARGET + "\u2079"
    assert not gate.evaluate(SOURCE, extra).accepted
    assert gate.evaluate(SOURCE, TARGET, previous=extra).accepted
    assert not gate.evaluate(SOURCE, TARGET.replace("\u00b9", ""), previous=extra).accepted


def test_removing_a_duplicate_still_requires_the_original_note():
    gate = _gate()
    duplicate = TARGET.replace("\u00b9 ", "\u00b9 \u00b9 ")
    assert not gate.evaluate(SOURCE, duplicate).accepted
    assert gate.evaluate(SOURCE, TARGET, previous=duplicate).accepted


def test_verified_note_cannot_move_to_another_paragraph():
    gate = _gate()
    assert gate.evaluate(SOURCE, TARGET).accepted
    moved = TARGET.replace("\u00b9", "").rstrip(".") + "\u00b9."
    result = gate.evaluate(SOURCE, moved)
    assert not result.accepted
    event = {"chunk_index": 0, "payload": result.to_dict()}
    audit = revision_audit_evidence([event], {})
    assert audit["rejected_repairs"] == [event]
    assert audit["source_note_admissions"][0]["evidence"]["paragraph_mismatches"] == [
        {"paragraph": 1, "missing": ["1"], "surplus": []},
        {"paragraph": 2, "missing": [], "surplus": ["1"]},
    ]


def test_unproven_alignment_cannot_cancel_numeric_obligations():
    fused = TARGET.replace("46 \u0628\u0647 1", "46:1\u066b3")
    fused = fused.replace(".\u00b3 ", ".\u00b3\n\n")
    result = _gate().evaluate(SOURCE, fused)
    assert "source_numeric_artifact_missing" in {finding.check_id for finding in result.blocking}


@pytest.mark.parametrize("blank_lines", ["\n\n", "\n \n", "\r\n\r\n"])
def test_marked_internal_break_keeps_faithful_words_and_needs_no_repair(blank_lines):
    first, second = TARGET.split("\n\n")
    marked, _ = encode_paragraph_units([first, second.replace(" \u0631\u0648\u0646\u062f", blank_lines + "\u0631\u0648\u0646\u062f")])
    pipeline, kwargs = run_chunk(SOURCE, marked)
    chunk = _chunk(kwargs)
    chunk.metadata["paragraph_protocol_version"] = 1
    output = pipeline._translate_single_chunk(**kwargs)
    expected = PersianTypographer(pipeline.config.to_dict()["persian"]).process(TARGET)
    assert output.split() == expected.split()
    assert len(output.split("\n\n")) == 2
    assert [c.kwargs["_operation"] for c in pipeline.llm_client.complete.call_args_list] == ["translation"]


def test_guidance_uses_source_units_including_internal_blank_lines():
    first = "A table line.\n\n" + FIRST
    source = first + "\n\n" + SECOND
    start = len(first) + 2
    evidence = {
        "schema": 1, "source_sha256": text_hash(source),
        "paragraphs": [
            {"span": [0, len(first)], "evidence": paragraph_note_evidence(
                first, {"superscript_markers": [_record(first, "1")]})},
            {"span": [start, len(source)], "evidence": paragraph_note_evidence(
                SECOND, {"superscript_markers": [_record(SECOND, "3")]})},
        ],
    }
    assert [row["paragraph"] for row in _rows(note_prompt_guidance(source, evidence))] == [1, 2]
    assert [row["paragraph"] for row in _rows(note_prompt_guidance(source, evidence, segment=SECOND))] == [1]


def test_formula_only_chunk_uses_exact_source_paragraph_units():
    first = "Emissions.\n\nThey measured C 0 2 emissions."
    second = "The trend continued."
    source = first + "\n\n" + second
    formula = "\u062f\u06cc\u200c\u0627\u06a9\u0633\u06cc\u062f \u06a9\u0631\u0628\u0646"
    target_units = [
        "\u0627\u0646\u062a\u0634\u0627\u0631.\n\n"
        f"\u0622\u0646\u200c\u0647\u0627 \u0627\u0646\u062a\u0634\u0627\u0631 {formula} "
        "\u0631\u0627 \u0633\u0646\u062c\u06cc\u062f\u0646\u062f.",
        "\u0631\u0648\u0646\u062f \u0627\u062f\u0627\u0645\u0647 \u06cc\u0627\u0641\u062a.",
    ]
    pipeline, kwargs = run_chunk(source, encode_paragraph_units(target_units)[0])
    chunk = kwargs["chunk"]
    chunk.metadata = {
        "paragraph_indices": [0, 1], "structural_roles": ["body", "body"],
        "paragraph_protocol_version": 1,
        "source_paragraph_spans": [[0, len(first)], [len(first) + 2, len(source)]],
        "source_paragraph_hashes": [text_hash(first), text_hash(second)],
    }
    doc = SimpleNamespace(all_paragraphs=[
        SimpleNamespace(text=first, metadata={"formula_geometry": [
            {"surface": "C 0 2", "before": "They measured ", "after": " emi"},
        ]}),
        SimpleNamespace(text=second, metadata={}),
    ])
    attach_chunk_note_evidence(doc, [chunk])
    assert "source_formula_evidence_v1" in chunk.metadata
    assert "source_note_evidence_v1" not in chunk.metadata
    output = pipeline._translate_single_chunk(**kwargs)
    assert formula in output
    assert [c.kwargs["_operation"] for c in pipeline.llm_client.complete.call_args_list] == ["translation"]
