"""Translation pipeline orchestrator for the Tarjomeh translation system.

Orchestrates ingestion, chunking, translation memory context construction,
web search, translation, critique/refinement, and final output exporting.
"""

from __future__ import annotations

import hashlib
import difflib
import logging
import re
import time
import uuid
import threading
import json
import httpx
import unicodedata
from copy import deepcopy
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, cast

from tarjomeh.core.config import TarjomehConfig
from tarjomeh.core.structured_output import (
    normalize_model_text,
    parse_structured_output,
    protocol_artifacts,
)
from tarjomeh.core.render_identity import (
    RenderChangeLedger,
    compare_docx_to_rendered,
)
from tarjomeh.core.prompt_evidence import component_evidence
from tarjomeh.core.paragraph_protocol import (
    decode_paragraphs,
    encode_paragraphs,
    encode_paragraph_units,
    protocol_instruction,
    repair_prompt as paragraph_repair_prompt,
    split_paragraphs,
)
from tarjomeh.core.llm_client import (
    EmptyCompletionError,
    IncompleteCompletionError,
    LLMClient,
    MalformedLLMResponseError,
    TruncatedCompletionError,
)
from tarjomeh.parsers.base import BaseParser, Document, EXTENSION_PARSER_MAP
from tarjomeh.chunking.chunker import SemanticChunker, FixedChunker, Chunk
from tarjomeh.memory.manager import MemoryManager, MemoryContext
from tarjomeh.memory.proper_nouns import (
    INLINE_ORIGINAL_CATEGORIES,
    automatic_terminology_risk_reasons,
    has_exact_observed_anchor,
    has_minimal_automatic_term_evidence,
    is_safe_automatic_entity_mapping,
    is_safe_low_authority_mapping,
    is_reusable_terminology_mapping,
    is_bounded_person_name_target,
    requires_bounded_name_target,
    low_authority_mapping_category,
    looks_like_transliterated_loanword,
    observed_bilingual_target,
    source_term_present,
)
from tarjomeh.context.web_searcher import WebContextSearcher
from tarjomeh.context.source_entities import (
    _ENTITY_NON_NAME_TOKENS,
    _NAMED_INSTRUMENT_LABEL,
    _NON_PERSON_ENTITY_ENDINGS,
    _canonical_source_entity,
    _source_entity_category,
    _source_entity_inventory,
)
from tarjomeh.glossary.manager import GlossaryManager
from tarjomeh.glossary.compliance import (
    GlossaryComplianceChecker,
    target_present,
    term_occurs_only_in_citations,
)
from tarjomeh.persian.typography import PersianTypographer, _LATIN_SCHOLARLY_ABBREVIATION_RE
from tarjomeh.persian.orthography import (
    apply_safe_persian_orthography,
    orthography_issue_count,
)
from tarjomeh.core.term_notes import (
    apply_term_notes,
    audit_inline_english_originals,
    effective_term_notes_mode,
    ensure_inline_proper_noun_originals,
    merge_inline_english_original_audits,
    normalize_adjacent_original_citations,
    normalize_citation_house_style_text,
    reconcile_redundant_original_fragments,
)
from tarjomeh.exporters import get_exporter
from tarjomeh.exporters.base import TranslatedDocument, TranslatedParagraph
from tarjomeh.jobs.database import JobDatabase, JobStatus, ChunkStatus
from tarjomeh.quality.critique import TranslationCritique
from tarjomeh.quality.refiner import TranslationRefiner
from tarjomeh.quality.back_translator import BackTranslator
from tarjomeh.quality.structure_audit import audit_payload
from tarjomeh.quality.note_evidence import attach_chunk_note_evidence, note_prompt_guidance
from tarjomeh.quality.integrity import (
    PostEditIntegrityGate,
    extract_identifiers,
    extract_labeled_identifier_surfaces,
    repair_corruption,
    mixed_script_artifacts,
    repair_source_grounded_language_artifacts,
    repair_proven_surface_artifacts,
    newly_source_unjustified_repeated_adjacent_spans,
    newly_source_unjustified_repeated_governed_spans,
    source_unjustified_repeated_adjacent_span_artifacts,
    source_unjustified_repeated_clause_artifacts,
    source_unjustified_repeated_governed_span_artifacts,
    source_unjustified_repeated_word_artifacts,
    detached_ezafe_artifacts,
    duplicated_comma_artifacts,
    spaced_optional_plural_artifacts,
    spaced_optional_prefix_artifacts,
    tatweel_separator_artifacts,
    foreign_script_artifacts,
    markup_wrapper_artifacts,
    parenthesis_artifacts,
    restore_source_identifiers,
    restore_source_note_markers,
    normalize_for_match,
    protected_english_originals,
    protected_source_apparatus,
    source_metalinguistic_evidence,
    unexpected_latin_prose,
)
from tarjomeh.core.prompts import (
    TRANSLATE_SYSTEM_PROMPT,
    TRANSLATE_CHUNK_PROMPT,
    GLOSSARY_EXTRACT_PROMPT,
    ACADEMIC_EXEMPLARS,
)

logger = logging.getLogger(__name__)
_QUALITY_ATTEMPT_CONTEXT: ContextVar[dict[str, Any] | None] = ContextVar(
    "tarjomeh_quality_attempt_context", default=None
)


def _previous_context_reference(
    previous: str,
    chunk_index: int,
    persisted: dict[str, Any] | None,
    memory_policy: dict[str, Any],
    references: dict[str, Any],
) -> str:
    """Reference a rendered Layer-4 entry only with committed exact identity."""
    if not previous or not isinstance(persisted, dict):
        return ""
    if (
        persisted.get("chunk_index") != chunk_index
        or persisted.get("status") not in {"completed", "needs_review"}
        or persisted.get("translation") != previous
        or memory_policy.get("canonical_target_hash") != _candidate_text_hash(previous)
    ):
        return ""
    trust = memory_policy.get("short_term_trust")
    if trust not in {"trusted", "advisory_review", "structural_only"}:
        return ""
    source = persisted.get("text")
    if not isinstance(source, str) or not source:
        return ""
    matches = [
        item for item in references.get("short_term_identities", [])
        if isinstance(item, dict)
        and item.get("chunk_index") == chunk_index
        and item.get("source_sha256") == hashlib.sha256(source.encode("utf-8")).hexdigest()
        and item.get("target_sha256") == hashlib.sha256(previous.encode("utf-8")).hexdigest()
        and item.get("trust") == trust
        and type(item.get("entry")) is int
    ]
    if len(matches) != 1:
        return ""
    return (
        f"The immediately previous chunk is Layer 4 entry {matches[0]['entry']} "
        f"above (trust: {trust}). Its complete EN/FA text appears there once; "
        "use that entry for continuity, not as text to translate."
    )


def _restore_source_bound_artifacts(
    source: str,
    translation: str,
    *, note_evidence: dict | None = None,
) -> tuple[str, dict[str, Any]]:
    """Canonicalize exact identifiers and uniquely proven note markers."""
    repaired, identifier_report = restore_source_identifiers(source, translation)
    repaired, note_report = restore_source_note_markers(source, repaired, note_evidence=note_evidence)
    report = dict(identifier_report)
    report["identifier_repair_count"] = int(
        identifier_report.get("repair_count", 0) or 0
    )
    report["note_marker_repair_count"] = int(
        note_report.get("repair_count", 0) or 0
    )
    report["note_markers"] = note_report
    report["repair_count"] = (
        report["identifier_repair_count"] + report["note_marker_repair_count"]
    )
    return repaired, report


def _canonical_surface(text: str) -> str:
    """Normalize layout whitespace without changing lexical content."""
    return re.sub(r"\s+", " ", text or "").strip()


def _merge_approved_book_terms(
    db: JobDatabase, job_id: str, glossary: GlossaryManager,
) -> dict[str, Any]:
    """Load human-approved terms only for the exact uploaded source bytes."""
    source_hash = db.get_job_source_hash(job_id)
    if not source_hash:
        return {"source_sha256": "", "applied": [], "conflicts": []}
    applied: list[dict[str, str]] = []
    conflicts: list[dict[str, str]] = []
    for term in db.get_approved_book_terms(job_id):
        source = str(term.get("source", "")).strip()
        target = str(term.get("target", "")).strip()
        if not source or not target:
            continue
        existing = [
            entry for entry in glossary.entries
            if entry.source.casefold() == source.casefold()
            and not entry.is_auto
            and all(
                str(getattr(entry, field, "")).casefold()
                == str(term.get(field, "")).strip().casefold()
                for field in ("sense", "author", "domain")
            )
        ]
        if existing:
            if any(entry.target != target for entry in existing):
                conflicts.append({"source": source, "target": target})
            continue
        glossary.add_book_approved_term(term)
        applied.append({"source": source, "target": target})
    snapshot = {
        "source_sha256": source_hash,
        "applied": applied,
        "conflicts": conflicts,
        "policy": "exact_uploaded_source_book_approval_v1",
    }
    db.save_job_artifact(job_id, "book_term_snapshot_v1", snapshot)
    return snapshot


def audit_canonical_document_identity(
    document: TranslatedDocument,
    chunks: list[Chunk],
    translations: dict[int, str],
) -> dict[str, Any]:
    """Prove that assembly did not alter canonical persisted chunk text."""
    expected = _canonical_surface("\n\n".join(
        translations.get(index, "").strip()
        for index in range(len(chunks))
        if translations.get(index, "").strip()
    ))
    assembled = _canonical_surface("\n\n".join(
        paragraph.translated_text.strip()
        for paragraph in document.paragraphs
        if paragraph.translated_text.strip()
    ))
    expected_hash = hashlib.sha256(expected.encode("utf-8")).hexdigest()
    assembled_hash = hashlib.sha256(assembled.encode("utf-8")).hexdigest()
    return {
        "stage": "pre_render_canonical_assembly",
        "lexically_identical": expected == assembled,
        "expected_hash": expected_hash,
        "assembled_hash": assembled_hash,
        "expected_characters": len(expected),
        "assembled_characters": len(assembled),
        "persisted_chunk_count": sum(
            bool(translations.get(index, "").strip())
            for index in range(len(chunks))
        ),
        "assembled_paragraph_count": sum(
            bool(paragraph.translated_text.strip())
            for paragraph in document.paragraphs
        ),
        "normalization": "unicode_preserving_whitespace_only",
    }


def _save_canonical_document_identity(
    db: JobDatabase,
    job_id: str,
    document: TranslatedDocument,
    chunks: list[Chunk],
    translations: dict[int, str],
) -> dict[str, Any]:
    audit = audit_canonical_document_identity(document, chunks, translations)
    db.save_job_artifact(job_id, "canonical_document_identity", audit)
    if not audit["lexically_identical"]:
        raise RuntimeError(
            "Export blocked: assembled text differs from the canonical "
            "translations stored for continuity and memory."
        )
    return audit


class PipelinePausedException(Exception):
    """Raised when the translation pipeline is cooperatively paused."""
    pass


class ResumeSourceMismatchError(RuntimeError):
    """Raised when a resumed job's input no longer matches its saved chunks."""


class JobWorkerBusyError(RuntimeError):
    """Raised when another live worker generation owns the job."""


class SourceStructureAdmissionError(ValueError):
    """Raised when explicit source structure remains wrong after bounded repair."""


class ChapterCheckpointReached(PipelinePausedException):
    """Raised after an intentional chapter-boundary review checkpoint."""

    def __init__(self, checkpoint: dict[str, Any]) -> None:
        self.checkpoint = dict(checkpoint)
        self.chapter_position = int(checkpoint["chapter_position"])
        self.chapter_title = str(checkpoint.get("chapter_title", ""))
        super().__init__(
            f"Chapter {self.chapter_position} checkpoint reached: "
            f"{self.chapter_title}"
        )


def build_chapter_manifest(document: Document) -> list[dict[str, Any]]:
    """Return stable, reviewable chapter metadata in parser order."""
    manifest: list[dict[str, Any]] = []
    for position, chapter in enumerate(document.chapters, 1):
        chapter.metadata["tarjomeh_chapter_position"] = position
        manifest.append({
            "position": position,
            "number": chapter.number,
            "title": chapter.title or f"Untitled chapter {position}",
            "paragraphs": len(chapter.all_paragraphs),
            "start_page": chapter.metadata.get("start_page"),
            "end_page": chapter.metadata.get("end_page"),
        })
    return manifest


def apply_chapter_selection(
    document: Document,
    selected_positions: list[int] | None,
) -> Document:
    """Restrict a parsed document to explicit 1-based chapter positions."""
    build_chapter_manifest(document)
    selected = sorted({int(value) for value in (selected_positions or [])})
    if not selected:
        return document
    invalid = [value for value in selected if value < 1 or value > len(document.chapters)]
    if invalid:
        raise ValueError(
            "Selected chapter position(s) are outside the parsed document: "
            + ", ".join(str(value) for value in invalid)
        )
    return Document(
        title=document.title,
        chapters=[document.chapters[position - 1] for position in selected],
        metadata=dict(document.metadata),
        raw_toc=document.raw_toc,
    )


def sanitize_document_protocol_artifacts(
    document: TranslatedDocument,
) -> dict[str, Any]:
    """Remove safe leading model wrappers and reject unresolved protocol tags."""
    edits: list[dict[str, Any]] = []
    unresolved: list[dict[str, Any]] = []
    for paragraph in document.paragraphs:
        original = paragraph.translated_text
        cleaned, report = normalize_model_text(original)
        removed = int(report.get("removed_reasoning_wrappers", 0))
        if removed:
            paragraph.translated_text = cleaned
            edits.append({
                "paragraph_index": paragraph.index,
                "removed_reasoning_wrappers": removed,
            })
        artifacts = protocol_artifacts(paragraph.translated_text)
        if artifacts:
            unresolved.append({
                "paragraph_index": paragraph.index,
                "artifacts": artifacts,
            })
    return {
        "safe_edit_count": len(edits),
        "remaining_artifact_count": len(unresolved),
        "edits": edits,
        "unresolved": unresolved,
    }


def restore_document_source_identifiers(
    document: TranslatedDocument,
) -> dict[str, Any]:
    """Restore exact source identifiers after every text transformation."""
    repairs: list[dict[str, Any]] = []
    unresolved: list[dict[str, Any]] = []
    for paragraph in document.paragraphs:
        repaired, report = _restore_source_bound_artifacts(
            paragraph.source_text, paragraph.translated_text
        )
        paragraph.translated_text = repaired
        if report.get("repair_count"):
            repairs.append({
                "paragraph_index": paragraph.index,
                **report,
            })
        missing = list(
            (
                extract_identifiers(paragraph.source_text)
                - extract_identifiers(paragraph.translated_text)
            ).elements()
        )
        missing.extend(
            f"labeled:{value}"
            for value in (
                extract_labeled_identifier_surfaces(paragraph.source_text)
                - extract_labeled_identifier_surfaces(
                    paragraph.translated_text
                )
            ).elements()
        )
        if missing:
            unresolved.append({
                "paragraph_index": paragraph.index,
                "missing": missing,
            })
    return {
        "repair_count": sum(
            int(item.get("repair_count", 0)) for item in repairs
        ),
        "repaired_paragraph_count": len(repairs),
        "unresolved_count": sum(len(item["missing"]) for item in unresolved),
        "repairs": repairs,
        "unresolved": unresolved,
    }


def _exact_paragraph_spans(text: str) -> list[tuple[int, int, str]]:
    """Return non-empty paragraph spans with their exact offsets in *text*."""
    value = text or ""
    spans: list[tuple[int, int, str]] = []
    cursor = 0
    for separator in [*re.finditer(r"\n\s*\n", value), None]:
        stop = separator.start() if separator else len(value)
        raw = value[cursor:stop]
        if raw.strip():
            start = cursor + len(raw) - len(raw.lstrip())
            end = stop - (len(raw) - len(raw.rstrip()))
            spans.append((start, end, value[start:end]))
        if separator:
            cursor = separator.end()
    return spans


def _language_repair_is_monotonic(
    source: str,
    before: str,
    candidate: str,
    *,
    structural_role: str,
    allowed_originals: list[str] | tuple[str, ...],
    chapter_title: str,
) -> tuple[bool, str]:
    """Apply the final-render admission gate to one proposed repair."""
    if not (
        extract_identifiers(candidate) == extract_identifiers(before)
        and extract_labeled_identifier_surfaces(candidate)
        == extract_labeled_identifier_surfaces(before)
    ):
        return False, "identifier_change"
    before_quality, after_quality = (
        audit_translation_language(
            source,
            value,
            allowed_originals=allowed_originals,
            structural_role=structural_role,
            chapter_title=chapter_title,
        )
        for value in (before, candidate)
    )
    if not _language_quality_strictly_improves(before_quality, after_quality):
        return False, "no_monotonic_language_improvement"
    return True, ""


def repair_source_grounded_paragraphs(
    source_text: str,
    translation: str,
    roles: list[str],
    *,
    require_monotonic: bool,
    allowed_originals: list[str] | tuple[str, ...] = (),
    chapter_title: str = "",
    whole_chunk_audit_role: str = "body",
) -> tuple[str, dict[str, Any]]:
    """Run the source-grounded language repair on each aligned paragraph.

    Each target paragraph is repaired against its own source paragraph and
    structural role, so paragraph-local rules (optional affixes, orphan
    dashes) also apply inside multi-paragraph chunks. With
    ``require_monotonic`` a paragraph edit is kept only when identifiers are
    unchanged and objective language artifacts strictly decrease. A chunk
    whose paragraphs do not align keeps the whole-chunk behaviour.
    """
    source_parts = split_paragraphs(source_text)
    spans = _exact_paragraph_spans(translation)
    if not spans or len(source_parts) != len(spans) or len(roles) != len(spans):
        candidate, report = repair_source_grounded_language_artifacts(
            source_text,
            translation,
            structural_role="body" if set(roles) == {"body"} else "mixed",
        )
        report = {**report, "scope": "whole_chunk_unaligned", "rejected": []}
        if require_monotonic and candidate != translation:
            accepted, reason = _language_repair_is_monotonic(
                source_text,
                translation,
                candidate,
                structural_role=whole_chunk_audit_role,
                allowed_originals=allowed_originals,
                chapter_title=chapter_title,
            )
            if not accepted:
                report["rejected"] = [{
                    "paragraph_index": None,
                    "reason": reason,
                    "repairs": report.get("repairs", []),
                }]
                report["repairs"] = []
                report["repair_count"] = 0
                candidate = translation
        return candidate, report

    repaired = translation
    repairs: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for index in reversed(range(len(spans))):
        start, end, before = spans[index]
        candidate, report = repair_source_grounded_language_artifacts(
            source_parts[index],
            before,
            structural_role=roles[index],
        )
        if candidate == before:
            continue
        paragraph_repairs = [
            {**item, "paragraph_index": index}
            for item in report.get("repairs", [])
        ]
        if require_monotonic:
            accepted, reason = _language_repair_is_monotonic(
                source_parts[index],
                before,
                candidate,
                structural_role=roles[index],
                allowed_originals=allowed_originals,
                chapter_title=chapter_title,
            )
            if not accepted:
                rejected.append({
                    "paragraph_index": index,
                    "reason": reason,
                    "repairs": paragraph_repairs,
                })
                continue
        repaired = repaired[:start] + candidate + repaired[end:]
        repairs = paragraph_repairs + repairs
    rejected.reverse()
    return repaired, {
        "scope": "aligned_paragraphs",
        "repair_count": len(repairs),
        "repairs": repairs,
        "rejected": rejected,
        "policy": (
            "source-grounded language repair applied per aligned paragraph; "
            "no terminology or proposition is rewritten"
        ),
    }


def repair_document_source_grounded_language_artifacts(
    document: TranslatedDocument,
    *,
    allowed_originals: list[str] | tuple[str, ...] = (),
) -> dict[str, Any]:
    """Repair final-render artifacts without changing propositions or memory."""
    accepted: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for paragraph in document.paragraphs:
        before = paragraph.translated_text
        candidate, report = repair_source_grounded_language_artifacts(
            paragraph.source_text,
            before,
            structural_role=str(paragraph.metadata.get("structure_role", "body")),
        )
        if candidate == before:
            continue
        identifiers_unchanged = (
            extract_identifiers(candidate) == extract_identifiers(before)
            and extract_labeled_identifier_surfaces(candidate)
            == extract_labeled_identifier_surfaces(before)
        )
        role = str(paragraph.metadata.get("structure_role", "body"))
        before_quality = audit_translation_language(
            paragraph.source_text,
            before,
            allowed_originals=allowed_originals,
            structural_role=role,
            chapter_title=str(paragraph.metadata.get("chapter_title", "")),
        )
        after_quality = audit_translation_language(
            paragraph.source_text,
            candidate,
            allowed_originals=allowed_originals,
            structural_role=role,
            chapter_title=str(paragraph.metadata.get("chapter_title", "")),
        )
        if not identifiers_unchanged or not _language_quality_strictly_improves(
            before_quality, after_quality
        ):
            rejected.append({
                "paragraph_index": paragraph.index,
                "reason": (
                    "identifier_change" if not identifiers_unchanged
                    else "no_monotonic_language_improvement"
                ),
                "repairs": report.get("repairs", []),
            })
            continue
        paragraph.translated_text = candidate
        accepted.append({
            "paragraph_index": paragraph.index,
            "before_hash": hashlib.sha256(before.encode("utf-8")).hexdigest()[:12],
            "after_hash": hashlib.sha256(candidate.encode("utf-8")).hexdigest()[:12],
            "repairs": report.get("repairs", []),
        })
    return {
        "accepted_paragraph_count": len(accepted),
        "accepted_repair_count": sum(len(item["repairs"]) for item in accepted),
        "rejected_paragraph_count": len(rejected),
        "accepted": accepted,
        "rejected": rejected,
        "policy": (
            "deterministic source-grounded final-render repair; identifiers and "
            "memory are unchanged and every accepted edit must monotonically "
            "reduce objective language artifacts"
        ),
    }


_SPACED_EXPLANATORY_DASH_RE = re.compile(
    r"(?<=\S)[ \t]+(?P<dash>[-\u2013\u2014])[ \t]+(?=\S)"
)
_SPACED_EM_DASH_RE = re.compile(r"(?<=\S)[ \t]+\u2014[ \t]+(?=\S)")
_SPACED_EN_DASH_RE = re.compile(r"(?<=\S)[ \t]+\u2013[ \t]+(?=\S)")
_DANGLING_OBJECT_MARKER_DASH_RE = re.compile(
    r"(?:^|[\s\u060c\u061b])\u0631\u0627[ \t]+(?P<dash>[\u2013\u2014])[ \t]+"
)
_UNPAIRED_OBJECT_MARKER_DASH_RE = re.compile(
    r"(?P<dash>\u2014)\u0631\u0627(?=$|[\s\u060c\u061b\u061f.!?:)\]])"
)


def _unbalanced_explanatory_dash_artifacts(
    source: str,
    translation: str,
    *,
    structural_role: str,
) -> list[dict[str, Any]]:
    """Find a lost mate only when the source itself has a paired aside."""
    if str(structural_role or "body").casefold() != "body":
        return []
    source_parts = split_paragraphs(source)
    target_parts = split_paragraphs(translation)
    if len(source_parts) != len(target_parts):
        return []
    findings: list[dict[str, Any]] = []
    for index, (source_part, target_part) in enumerate(
        zip(source_parts, target_parts, strict=True)
    ):
        source_count = len(_SPACED_EXPLANATORY_DASH_RE.findall(source_part))
        target_em_count = len(_SPACED_EM_DASH_RE.findall(target_part))
        target_en_count = len(_SPACED_EN_DASH_RE.findall(target_part))
        # An en dash may encode a conceptual relation while em dashes delimit
        # an aside in the same Persian sentence.  Never add those two roles.
        target_aside_count = (
            target_em_count
            if target_em_count
            else target_en_count
        )
        from tarjomeh.quality.grounding import source_segments
        from tarjomeh.quality.integrity import _sentence_scoped_orphan_dash

        paired_source_sentences = [
            segment for segment in source_segments(source_part)
            if len(_SPACED_EXPLANATORY_DASH_RE.findall(segment["text"])) == 2
        ]
        proven_orphan = _sentence_scoped_orphan_dash(source_part, target_part)
        if proven_orphan is not None:
            findings.append({
                "paragraph_index": index,
                "target_offset": proven_orphan[0],
                "source_dash_count": source_count,
                "target_dash_count": target_aside_count,
                "target_preview": target_part[:500],
                "reason": "persian_object_marker_after_unmatched_dash",
            })
        elif (
            paired_source_sentences
            and source_count >= 2
            and source_count % 2 == 0
            and target_aside_count % 2 == 1
        ):
            findings.append({
                "paragraph_index": index,
                "source_dash_count": source_count,
                "target_dash_count": target_aside_count,
                "target_em_dash_count": target_em_count,
                "target_en_dash_count": target_en_count,
                "target_preview": target_part[:500],
                "reason": "explanatory_dash_alignment_unproven",
                "report_only": True,
                "disposition": "REVIEW",
                "source_segment_ids": [item["segment_id"] for item in paired_source_sentences],
            })
        from tarjomeh.quality.integrity import object_marker_dash_artifacts

        for finding in object_marker_dash_artifacts(source_part, target_part):
            if proven_orphan is not None and finding["target_offset"] == proven_orphan[0]:
                continue
            findings.append({
                "paragraph_index": index, "source_dash_count": source_count,
                "target_dash_count": target_aside_count, "target_preview": target_part[:500],
                **finding,
            })
    return findings


def audit_translation_language(
    source: str,
    translation: str,
    *,
    allowed_originals: list[str] | tuple[str, ...] = (),
    structural_role: str = "body",
    chapter_title: str = "",
    anchor_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Report deterministic foreign-script leakage without rewriting semantics."""
    mixed = mixed_script_artifacts(translation)
    metalinguistic = source_metalinguistic_evidence(source, translation)
    unexpected = unexpected_latin_prose(
        source,
        translation,
        allowed_originals=allowed_originals,
        structural_role=structural_role,
        chapter_title=chapter_title,
    )
    scoped_originals = list((anchor_context or {}).get("scoped_book_originals", []) or [])
    if scoped_originals:
        from tarjomeh.glossary.book_review import scoped_original_permissions

        source_parts, target_parts = split_paragraphs(source), split_paragraphs(translation)
        if len(source_parts) == len(target_parts):
            permitted = scoped_original_permissions(source, translation, scoped_originals)
            unexpected = []
            for index, (source_part, target_part) in enumerate(
                zip(source_parts, target_parts, strict=True)
            ):
                local = [str(item["source"]) for item in scoped_originals
                         if item.get("paragraph_index") == index
                         and item.get("source_paragraph_hash") == _candidate_text_hash(source_part)
                         and scoped_original_permissions(
                             source_part, target_part, [{**item, "paragraph_index": 0}])
                         and str(item["source"]) in permitted]
                unexpected.extend(unexpected_latin_prose(
                    source_part, target_part, allowed_originals=[*allowed_originals, *local],
                    structural_role=structural_role, chapter_title=chapter_title,
                ))
    repeated = source_unjustified_repeated_word_artifacts(source, translation)
    repeated_adjacent_spans = (
        source_unjustified_repeated_adjacent_span_artifacts(source, translation)
    )
    repeated_governed_spans = (
        source_unjustified_repeated_governed_span_artifacts(source, translation)
    )
    repeated_clauses = source_unjustified_repeated_clause_artifacts(
        source, translation
    )
    foreign_scripts = foreign_script_artifacts(source, translation)
    markup = markup_wrapper_artifacts(source, translation)
    parentheses = parenthesis_artifacts(source, translation, anchor_context=anchor_context)
    detached_ezafe = [
        item for item in detached_ezafe_artifacts(translation)
        if str(item.get("text", "")) not in source
    ]
    spaced_optional_plural = spaced_optional_plural_artifacts(
        source, translation, structural_role=structural_role
    )
    spaced_optional_prefix = spaced_optional_prefix_artifacts(
        source, translation, structural_role=structural_role
    )
    tatweel_separators = tatweel_separator_artifacts(translation)
    duplicate_commas = duplicated_comma_artifacts(
        source, translation, structural_role=structural_role,
    )
    explanatory_dashes = _unbalanced_explanatory_dash_artifacts(
        source,
        translation,
        structural_role=structural_role,
    )
    dash_reviews = [item for item in explanatory_dashes if item.get("report_only")]
    explanatory_dashes = [item for item in explanatory_dashes if not item.get("report_only")]
    return {
        "review_required": bool(
            mixed
            or unexpected
            or repeated
            or repeated_adjacent_spans
            or repeated_governed_spans
            or repeated_clauses
            or foreign_scripts
            or markup
            or parentheses
            or detached_ezafe
            or spaced_optional_plural
            or spaced_optional_prefix
            or tatweel_separators
            or explanatory_dashes
            or duplicate_commas
        ),
        "mixed_script_count": len(mixed),
        "mixed_script_artifacts": mixed,
        "unexpected_latin_count": len(unexpected),
        "unexpected_latin": unexpected,
        **({"source_metalinguistic_evidence": metalinguistic} if metalinguistic else {}),
        "repeated_word_count": len(repeated),
        "repeated_word_artifacts": repeated,
        "repeated_adjacent_span_count": len(repeated_adjacent_spans),
        "repeated_adjacent_span_artifacts": repeated_adjacent_spans,
        "repeated_governed_span_count": len(repeated_governed_spans),
        "repeated_governed_span_artifacts": repeated_governed_spans,
        "repeated_clause_count": len(repeated_clauses),
        "repeated_clause_artifacts": repeated_clauses,
        "foreign_script_count": len(foreign_scripts),
        "foreign_script_artifacts": foreign_scripts,
        "markup_wrapper_count": len(markup),
        "markup_wrapper_artifacts": markup,
        "parenthesis_artifact_count": len(parentheses),
        "parenthesis_artifacts": parentheses,
        "detached_ezafe_count": len(detached_ezafe),
        "detached_ezafe_artifacts": detached_ezafe,
        "spaced_optional_plural_count": len(spaced_optional_plural),
        "spaced_optional_plural_artifacts": spaced_optional_plural,
        "spaced_optional_prefix_count": len(spaced_optional_prefix),
        "spaced_optional_prefix_artifacts": spaced_optional_prefix,
        "tatweel_separator_count": len(tatweel_separators),
        "tatweel_separator_artifacts": tatweel_separators,
        "unbalanced_explanatory_dash_count": len(explanatory_dashes),
        "unbalanced_explanatory_dash_artifacts": explanatory_dashes,
        "explanatory_dash_review": dash_reviews,
        "quoted_suffix_review": quoted_suffix_review_findings(source, translation),
        "duplicated_comma_count": len(duplicate_commas),
        "duplicated_comma_artifacts": duplicate_commas,
        "policy": (
            "Source-grounded identifiers, citations, approved originals, acronyms, "
            "and multilingual apparatus are allowed; unexplained foreign prose or "
            "scripts, mixed-script suffixes, malformed parentheses, detached ezafe, "
            "tatweel punctuation, source-paired explanatory dashes, markup "
            "wrappers, adjacent lexical duplication, duplicated governed "
            "phrases within one clause, "
            "and exact duplicated clauses "
            "are review evidence."
        ),
    }


def quoted_suffix_review_findings(
    source: str, translation: str, *, source_context_scope: str = "provided_source_prefix",
) -> list[dict[str, Any]]:
    """Locate possible suffix spacing; correspondence is not a repair proof."""
    letters = r"\u0621-\u063a\u0641-\u064a\u066e-\u06d3\u06fa-\u06ff"
    pattern = (
        rf"\u00bb[ \t]+(?:\u0647\u0627\u06cc\u06cc|\u0647\u0627\u06cc|\u0647\u0627)"
        rf"(?![{letters}\u200c])"
    )
    return [
        {
            "check_id": "detached_quoted_suffix_unproven",
            "target_offset": match.start(),
            "target_end": match.end(),
            "text": match.group(),
            "target_context": translation[max(0, match.start() - 60):match.end() + 60],
            "source_context": source[:500],
            "source_context_scope": source_context_scope,
            "source_sha256": _candidate_text_hash(source),
            "reason": "suffix_attachment_and_source_correspondence_unproven",
            "disposition": "REVIEW",
            "report_only": True,
        }
        for match in re.finditer(pattern, translation or "")
    ]


def audit_document_final_text(
    document: TranslatedDocument,
    *,
    allowed_originals: list[str] | tuple[str, ...] = (),
    anchor_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Recheck final assembled text after every deterministic transformation."""
    paragraph_findings: list[dict[str, Any]] = []
    unresolved_identifiers: list[dict[str, Any]] = []
    report_only_findings: list[dict[str, Any]] = []
    for paragraph in document.paragraphs:
        local_anchors = dict(anchor_context or {})
        local_anchors["scoped_book_originals"] = paragraph.metadata.get(
            "book_term_original_approvals", []
        )
        language = audit_translation_language(
            paragraph.source_text,
            paragraph.translated_text,
            allowed_originals=allowed_originals,
            anchor_context=local_anchors,
            structural_role=str(
                paragraph.metadata.get("structure_role", "body")
            ),
            chapter_title=str(
                paragraph.metadata.get("chapter_title", "")
            ),
        )
        if language["review_required"]:
            paragraph_findings.append({
                "paragraph_index": paragraph.index,
                **language,
            })
        target = paragraph.translated_text
        source = paragraph.source_text
        report_only_findings.extend({
            **item, "paragraph_index": paragraph.index,
            "check_id": "explanatory_dash_alignment_unproven",
        } for item in language.get("explanatory_dash_review", []))
        report_only_findings.extend({
            **item, "paragraph_index": paragraph.index,
            "source_context_scope": "source_paragraph_prefix",
        } for item in language.get("quoted_suffix_review", []))
        source_superscripts = paragraph.metadata.get("superscript_markers", []) or []
        if isinstance(source_superscripts, list) and source_superscripts:
            from tarjomeh.exporters.docx_exporter import source_superscript_spans

            confirmed = source_superscript_spans(target, paragraph.metadata, source)
            if len(confirmed) < len(source_superscripts):
                report_only_findings.append({
                    "paragraph_index": paragraph.index,
                    "check_id": "source_superscript_alignment_uncertain",
                    "source_marker_count": len(source_superscripts),
                    "confirmed_target_count": len(confirmed),
                    "disposition": "REVIEW",
                })
        source_has_optional_affix = bool(re.search(
            r"(?:\b[A-Za-z]+\([A-Za-z]{1,8}\)|\([A-Za-z]{1,8}\)[A-Za-z]+)",
            source,
        ))
        report_patterns = {
            "double_zwnj": r"\u200c{2,}",
            "combining_mark_after_parenthesis": r"\)\s*[\u064b-\u0652\u0654]",
        }
        if source_has_optional_affix:
            # Letters only, so list numbers such as `(2)` never match, and a
            # `(` glued to the previous word opens a joined suffix (a joined
            # plural before the next word), not a spaced prefix.
            letters = r"\u0621-\u063a\u0641-\u064a\u066e-\u06d3\u06fa-\u06ff"
            report_patterns["spaced_optional_affix"] = (
                rf"(?:[{letters}\u200c]+\s+\([{letters}]{{1,5}}\)(?![{letters}])"
                rf"|(?<![{letters}\u200c])\([{letters}]{{1,5}}\)\s+[{letters}])"
            )
        for check_id, pattern in report_patterns.items():
            for match in re.finditer(pattern, target):
                report_only_findings.append({
                    "paragraph_index": paragraph.index,
                    "check_id": check_id,
                    "target_span": match.group(),
                    "target_offset": match.start(),
                    "disposition": "REVIEW",
                })
        for line_number, line in enumerate(target.splitlines(), 1):
            if re.search(r"[0-9]", line) and re.search(r"[\u06f0-\u06f9\u0660-\u0669]", line):
                report_only_findings.append({
                    "paragraph_index": paragraph.index,
                    "check_id": "mixed_digit_systems",
                    "line_number": line_number,
                    "disposition": "REVIEW",
                })
        missing = list((
            extract_identifiers(paragraph.source_text)
            - extract_identifiers(paragraph.translated_text)
        ).elements())
        missing.extend(
            f"labeled:{value}"
            for value in (
                extract_labeled_identifier_surfaces(paragraph.source_text)
                - extract_labeled_identifier_surfaces(
                    paragraph.translated_text
                )
            ).elements()
        )
        if missing:
            unresolved_identifiers.append({
                "paragraph_index": paragraph.index,
                "missing": missing,
            })
    return {
        "review_required": bool(paragraph_findings or unresolved_identifiers),
        "language_finding_count": len(paragraph_findings),
        "unresolved_identifier_count": sum(
            len(item["missing"]) for item in unresolved_identifiers
        ),
        "paragraph_findings": paragraph_findings,
        "unresolved_identifiers": unresolved_identifiers,
        "report_only_finding_count": len(report_only_findings),
        "report_only_findings": report_only_findings,
    }


_QUALITY_STAGE_ERRORS = (
    EmptyCompletionError,
    IncompleteCompletionError,
    MalformedLLMResponseError,
    TruncatedCompletionError,
    httpx.HTTPStatusError,
    httpx.RequestError,
)


def _qa_provider_failure_payload(
    component: str,
    operation: str,
    client: Any,
    exc: Exception,
) -> dict[str, Any]:
    attempts = (
        client.last_call_attempt_count()
        if hasattr(client, "last_call_attempt_count") else 1
    )
    return {
        "component": component,
        "operation": operation,
        "attempts": attempts,
        "failure_type": type(exc).__name__,
        "error": _truncate_for_event(str(exc), 1000),
        "message": (
            f"{component.replace('_', ' ').title()} remained unavailable after "
            "bounded provider recovery; the prior translation was retained and "
            "the chunk requires human review."
        ),
    }


# ---------------------------------------------------------------------------
# Paragraph redistribution helpers (intra-chunk alignment)
# ---------------------------------------------------------------------------

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?؟…])\s+")


def _split_sentences_fa(text: str) -> list[str]:
    """Split Persian/mixed text into sentences on ., !, ?, ؟ and … boundaries."""
    parts = _SENTENCE_SPLIT_RE.split(text.strip())
    return [p for p in parts if p.strip()]


def _split_source_recovery_groups(
    text: str,
    max_chars: int = 1800,
) -> list[str]:
    """Group source sentences for one bounded, paragraph-preserving recovery."""
    sentences = _split_sentences_fa(text)
    if len(sentences) <= 1:
        return [text.strip()] if text.strip() else []
    groups: list[str] = []
    current: list[str] = []
    current_chars = 0
    for sentence in sentences:
        added = len(sentence) + (1 if current else 0)
        if current and current_chars + added > max_chars:
            groups.append(" ".join(current).strip())
            current = []
            current_chars = 0
        current.append(sentence.strip())
        current_chars += len(sentence) + (1 if len(current) > 1 else 0)
    if current:
        groups.append(" ".join(current).strip())
    return groups


def _distribute_translation(translation: str, n_parts: int, src_weights: list[int]) -> list[str]:
    """Distribute a translation blob across *n_parts* paragraphs proportionally.

    Used when the LLM returns a different number of ``\\n\\n`` paragraphs than
    the source chunk had. Instead of dumping everything into the first
    paragraph and blanking the rest (which visibly breaks bilingual layouts),
    sentences are packed into parts whose target sizes are proportional to the
    source paragraphs' lengths. No content is ever dropped: the final part
    always receives the remaining sentences.
    """
    translation = translation.strip()
    if n_parts <= 1:
        return [translation]

    sentences = _split_sentences_fa(translation)
    if len(sentences) <= 1:
        # A single unsplittable run of text — nothing to distribute.
        return [translation] + [""] * (n_parts - 1)

    if len(src_weights) != n_parts or sum(src_weights) <= 0:
        src_weights = [1] * n_parts

    total_weight = sum(src_weights)
    total_len = sum(len(s) for s in sentences)

    parts: list[str] = []
    si = 0
    for pi in range(n_parts):
        remaining_parts = n_parts - pi
        remaining = sentences[si:]
        if not remaining:
            parts.append("")
            continue
        if remaining_parts == 1:
            # Last part takes everything left — guarantees no content loss.
            parts.append(" ".join(remaining))
            si = len(sentences)
            continue

        target_len = total_len * src_weights[pi] / total_weight
        # Leave at least one sentence for each remaining part when possible.
        max_take = max(1, len(remaining) - (remaining_parts - 1))
        taken: list[str] = []
        taken_len = 0
        for s in remaining[:max_take]:
            if taken and taken_len >= target_len:
                break
            taken.append(s)
            taken_len += len(s)
        parts.append(" ".join(taken))
        si += len(taken)

    return parts


_COMMON_HEADING_TRANSLATIONS = {
    "abstract": "چکیده",
    "acknowledgements": "سپاسگزاری",
    "acknowledgments": "سپاسگزاری",
    "appendix": "پیوست",
    "bibliography": "کتاب‌نامه",
    "chapter": "فصل",
    "conclusion": "نتیجه‌گیری",
    "contents": "فهرست",
    "epilogue": "پس‌گفتار",
    "foreword": "پیش‌گفتار",
    "index": "نمایه",
    "introduction": "مقدمه",
    "notes": "یادداشت‌ها",
    "preface": "دیباچه",
    "prologue": "پیش‌درآمد",
    "references": "منابع",
}


def _fallback_heading_translation(source_heading: str) -> str:
    """Return a conservative heading translation when the model omitted one."""
    cleaned = " ".join(source_heading.split()).strip()
    key = re.sub(r"[^a-z0-9 ]+", "", cleaned.lower()).strip()
    return _COMMON_HEADING_TRANSLATIONS.get(key, cleaned)


def _looks_like_heading_translation(candidate: str, source_heading: str) -> bool:
    """Heuristic guard so body text is never assigned to a heading slot."""
    text = candidate.strip()
    if not text:
        return False
    # Headings can be longer than their English source, but not whole pages.
    max_len = max(120, len(source_heading.strip()) * 12)
    if len(text) > max_len:
        return False
    sentence_marks = sum(text.count(mark) for mark in ".!?؟؛…")
    source_sentence_marks = sum(source_heading.count(mark) for mark in ".!?؟؛…")
    if source_sentence_marks == 0 and sentence_marks > 0:
        return False
    return sentence_marks <= 1


def _truncate_for_event(value: str, limit: int = 2000) -> str:
    """Keep structured QA events useful without letting the DB grow wildly."""
    text = value or ""
    if len(text) <= limit:
        return text
    return text[:limit] + f"... [truncated {len(text) - limit} chars]"


def _integrity_repair_prompt(
    *,
    source: str,
    rejected_translation: str,
    integrity_payload: dict[str, Any],
    terminology: str,
    inline_policy: str,
    paragraph_count: int,
    paragraph_instruction: str = "",
) -> str:
    """Build a complete-translation repair from deterministic gate evidence."""
    blocking = [
        finding for finding in integrity_payload.get("findings", [])
        if finding.get("severity") == "blocking"
    ]
    evidence = json.dumps(blocking, ensure_ascii=False, indent=2)
    return f"""\
The completed Persian translation below failed deterministic integrity checks.
Repair only the evidenced defects while preserving all correct content.

### English source
{source}

### Rejected Persian translation
{rejected_translation}

### Blocking integrity evidence
{evidence}

### Terminology policy
{terminology}

### English-original policy
{inline_policy}

Requirements:
1. Return the complete corrected Persian translation, not a patch or explanation.
2. Preserve every source proposition, paragraph, citation, year, number, name,
   footnote marker, and source-authored multilingual expression.
3. Repair mixed-script corruption and omissions only from source evidence; never guess.
4. Preserve unrelated wording. Keep exactly {paragraph_count} paragraph(s).
5. Use publication-quality formal Iranian Persian and established academic equivalents;
   avoid opaque calques or transliteration when a precise standard Persian rendering exists.
6. Output only the corrected translation.
{paragraph_instruction}"""


def _paragraph_count(text: str) -> int:
    return len([p for p in (text or "").split("\n\n") if p.strip()])


def _target_paragraphs_for_alignment(
    translation: str,
    *,
    expected_count: int,
    table_like: bool,
) -> tuple[list[str], str]:
    """Recover exact table-row identity from safe line boundaries when possible.

    Ordinary prose continues to use blank-line paragraph boundaries exclusively.
    Table/list models sometimes preserve every row but separate rows with a single
    newline; accepting that representation only when its count is exact avoids the
    generic sentence distributor creating one populated row and many empty rows.
    """
    paragraphs = [
        part.strip()
        for part in (translation or "").split("\n\n")
        if part.strip()
    ]
    if not table_like or expected_count <= 1 or len(paragraphs) == expected_count:
        return paragraphs, "paragraph_boundaries"
    lines = [line.strip() for line in (translation or "").splitlines() if line.strip()]
    if len(lines) == expected_count:
        return lines, "table_line_boundaries"
    return paragraphs, "paragraph_boundaries"


def _chunk_source_paragraphs(chunk: Chunk) -> list[str]:
    """Return the paragraph sequence recorded when the chunk was created."""
    indices = chunk.metadata.get("paragraph_indices")
    expected = len(indices) if isinstance(indices, list) else 0
    spans = chunk.metadata.get("source_paragraph_spans")
    hashes = chunk.metadata.get("source_paragraph_hashes")
    if (
        isinstance(spans, list)
        and spans
        and len(spans) == expected
        and isinstance(hashes, list)
        and len(hashes) == expected
    ):
        units: list[str] = []
        for position, raw_span in enumerate(spans):
            if (
                not isinstance(raw_span, list)
                or len(raw_span) != 2
                or not all(isinstance(value, int) for value in raw_span)
            ):
                units = []
                break
            start, end = raw_span
            if start < 0 or end < start or end > len(chunk.text):
                units = []
                break
            unit = chunk.text[start:end]
            if str(hashes[position]) != hashlib.sha256(
                unit.encode("utf-8")
            ).hexdigest():
                units = []
                break
            units.append(unit)
        if len(units) == expected:
            return units
    return split_paragraphs(chunk.text)


def _safe_target_unit_partition(
    translation: str,
    expected_count: int,
    *,
    table_like: bool = False,
) -> tuple[list[str], str]:
    """Recover paragraph boundaries without changing target lexical content."""
    if expected_count <= 0:
        return ([translation.strip()] if translation.strip() else []), "unmapped"
    units, boundary = _target_paragraphs_for_alignment(
        translation,
        expected_count=expected_count,
        table_like=table_like,
    )
    if len(units) == expected_count:
        return units, boundary
    if not units:
        return [""] * expected_count, "empty_reconstruction"

    units = list(units)
    while len(units) > expected_count:
        pair = min(
            range(len(units) - 1),
            key=lambda index: len(units[index]) + len(units[index + 1]),
        )
        units[pair:pair + 2] = [
            f"{units[pair].rstrip()} {units[pair + 1].lstrip()}".strip()
        ]

    split_patterns = (
        re.compile(r"(?<=[.!?؟…])\s+"),
        re.compile(r"(?<=[؛;:])\s+"),
        re.compile(r"\s+"),
    )
    while len(units) < expected_count:
        selected: tuple[int, int] | None = None
        for index in sorted(
            range(len(units)),
            key=lambda value: len(units[value]),
            reverse=True,
        ):
            text = units[index]
            for pattern in split_patterns:
                candidates = [match for match in pattern.finditer(text)]
                if not candidates:
                    continue
                midpoint = len(text) / 2
                match = min(candidates, key=lambda item: abs(item.start() - midpoint))
                selected = (index, match.end())
                break
            if selected is not None:
                break
        if selected is None:
            units.extend([""] * (expected_count - len(units)))
            break
        index, offset = selected
        left = units[index][:offset].strip()
        right = units[index][offset:].strip()
        if not left or not right:
            units.extend([""] * (expected_count - len(units)))
            break
        units[index:index + 1] = [left, right]

    if _canonical_surface("\n\n".join(units)) != _canonical_surface(translation):
        raise ParagraphIdentityError(
            "Boundary reconstruction changed canonical target text."
        )
    return units, "lexical_boundary_reconstruction"


def _canonical_chunk_paragraph_identity(
    chunk: Chunk,
    translation: str,
) -> tuple[str, dict[str, Any]]:
    """Return canonical text plus compact source/target paragraph evidence."""
    raw_indices = chunk.metadata.get("paragraph_indices")
    paragraph_indices = (
        [int(value) for value in raw_indices]
        if isinstance(raw_indices, list) else []
    )
    source_units = _chunk_source_paragraphs(chunk)
    expected_count = len(paragraph_indices) or len(source_units) or 1
    raw_roles = chunk.metadata.get("structural_roles")
    iterable_roles = raw_roles if isinstance(raw_roles, list) else []
    roles = {
        str(value).strip().casefold()
        for value in iterable_roles
        if str(value).strip()
    }
    units, boundary = _safe_target_unit_partition(
        translation,
        expected_count,
        table_like=bool(roles) and roles <= {"table"},
    )
    canonical = "\n\n".join(units)
    offsets: list[list[int]] = []
    cursor = 0
    for unit in units:
        offsets.append([cursor, cursor + len(unit)])
        cursor += len(unit) + 2
    payload = {
        "version": 1,
        "paragraph_indices": paragraph_indices,
        "source_count": len(source_units),
        "target_count": len(units),
        "source_hashes": [
            hashlib.sha256(value.encode("utf-8")).hexdigest()
            for value in source_units
        ],
        "target_offsets": offsets,
        "target_hashes": [
            hashlib.sha256(value.encode("utf-8")).hexdigest()
            for value in units
        ],
        "canonical_target_hash": hashlib.sha256(
            canonical.encode("utf-8")
        ).hexdigest(),
        "boundary": boundary,
        "reconstructed": boundary in {
            "empty_reconstruction", "lexical_boundary_reconstruction"
        },
    }
    return canonical, payload


def _final_canonical_admission_payload(
    translation: str,
    paragraph_identity: dict[str, Any],
) -> dict[str, Any]:
    """Describe the exact lexical text committed to DB, memory, and export."""
    canonical_hash = hashlib.sha256(translation.encode("utf-8")).hexdigest()
    identity_hash = str(paragraph_identity.get("canonical_target_hash", ""))
    if identity_hash and identity_hash != canonical_hash:
        raise ParagraphIdentityError(
            "Final canonical text does not match its paragraph identity."
        )
    return {
        "stage": "final_canonical_admission",
        "canonical_target_hash": canonical_hash,
        "canonical_characters": len(translation),
        "paragraph_count": int(
            paragraph_identity.get("target_count", 0) or 0
        ),
        "paragraph_identity_version": int(
            paragraph_identity.get("version", 0) or 0
        ),
        "paragraph_boundary": str(paragraph_identity.get("boundary", "")),
        "reconstructed": bool(paragraph_identity.get("reconstructed", False)),
        "authority": "exact_db_memory_and_export_text",
    }


def _candidate_text_hash(text: str) -> str:
    """Return the exact UTF-8 identity used by critique and admission events."""
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


_QUALITY_SURFACE_DIGITS = str.maketrans(
    "۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩يك",
    "01234567890123456789یک",
)


def _quality_evidence_surface(text: str) -> str:
    """Collapse only orthographic distinctions irrelevant to prose critique."""
    normalized = unicodedata.normalize("NFKC", text or "").translate(
        _QUALITY_SURFACE_DIGITS
    )
    return "".join(char.lower() for char in normalized if char.isalnum())


def _critique_survives_canonicalization(before: str, after: str) -> bool:
    """Prove canonicalization preserved every lexical token in source order."""
    return bool(before and after) and (
        _quality_evidence_surface(before) == _quality_evidence_surface(after)
    )


def _rebind_canonical_critique(
    payload: dict[str, Any],
    source: str,
    before: str,
    after: str,
) -> dict[str, Any]:
    """Rebind quotes through the actual paragraph diff, never isolated repairs."""
    rebound = deepcopy(payload)
    source_parts = re.split(r"\n\s*\n", source or "")
    before_parts = re.split(r"\n\s*\n", before or "")
    after_parts = re.split(r"\n\s*\n", after or "")
    aligned = len(source_parts) == len(before_parts) == len(after_parts)
    unmatched = []
    for ordinal, detail in enumerate(rebound.get("issue_details", []) or []):
        quote = str(detail.get("current_persian_quote", ""))
        segment = re.fullmatch(r"p(\d+):s\d+", str(detail.get("source_segment_id", "")), re.I)
        index = int(segment.group(1)) - 1 if segment else -1
        replacement = ""
        binding: dict[str, Any] = {
            "original_quote": quote,
            "before_target_hash": _candidate_text_hash(before),
            "after_target_hash": _candidate_text_hash(after),
            "source_hash": _candidate_text_hash(source),
        }
        if aligned and quote and 0 <= index < len(source_parts):
            old, new = before_parts[index], after_parts[index]
            source_quote = str(detail.get("source_quote", ""))
            if (
                _critique_survives_canonicalization(old, new)
                and old.count(quote) == 1
                and _quality_evidence_surface(old).count(_quality_evidence_surface(quote)) == 1
                and _quality_evidence_surface(new).count(_quality_evidence_surface(quote)) == 1
                and (not source_quote or source_quote in source_parts[index])
            ):
                start, end = old.index(quote), old.index(quote) + len(quote)
                boundaries: dict[int, set[int]] = {start: set(), end: set()}
                for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(
                    None, old, new, autojunk=False
                ).get_opcodes():
                    for boundary in boundaries:
                        if tag == "equal" and i1 <= boundary <= i2:
                            boundaries[boundary].add(j1 + boundary - i1)
                        elif boundary == i1:
                            boundaries[boundary].add(j1)
                        elif boundary == i2:
                            boundaries[boundary].add(j2)
                if (
                    new.count(quote) == 1
                    and new.index(quote) in boundaries[start]
                    and (new.index(quote) + len(quote) in boundaries[end])
                ):
                    new_start = new.index(quote)
                    new_end = new_start + len(quote)
                elif all(len(locations) == 1 for locations in boundaries.values()):
                    new_start, new_end = next(iter(boundaries[start])), next(iter(boundaries[end]))
                else:
                    new_start = new_end = -1
                if 0 <= new_start < new_end:
                    candidate = new[new_start:new_end]
                    if new.count(candidate) == 1 and _critique_survives_canonicalization(
                        quote, candidate
                    ):
                        replacement = candidate
                        binding.update(
                            {
                                "before_offsets": [start, end],
                                "after_offsets": [new_start, new_end],
                                "source_paragraph_hash": _candidate_text_hash(source_parts[index]),
                            }
                        )
        if replacement:
            binding.update(
                {
                    "status": "retained" if replacement == quote else "rebound",
                    "rebound_quote": replacement,
                }
            )
            detail["current_persian_quote"] = replacement
        else:
            binding["status"] = "quote_unmatched_after_canonicalization"
            unmatched.append(str(detail.get("issue_id") or f"unidentified:{ordinal}"))
        detail["canonical_quote_binding"] = binding
    rebound["canonical_quote_unmatched_issue_ids"] = unmatched
    return rebound


def _final_candidate_selection_payload(
    translation: str,
    paragraph_identity: dict[str, Any],
    portfolio: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Bind candidate-selection evidence to the exact canonical checkpoint text."""
    canonical_hash = _candidate_text_hash(translation)
    identity_hash = str(paragraph_identity.get("canonical_target_hash", ""))
    if identity_hash and identity_hash != canonical_hash:
        raise ParagraphIdentityError(
            "Final candidate selection does not match paragraph identity."
        )
    evidence = dict(portfolio or {})
    evidence.update({
        "policy_version": 2,
        "stage": "atomic_final_candidate_selection",
        "canonical_target_hash": canonical_hash,
        "canonical_characters": len(translation),
        "paragraph_count": int(
            paragraph_identity.get("target_count", 0) or 0
        ),
        "paragraph_identity_version": int(
            paragraph_identity.get("version", 0) or 0
        ),
        "authority": "exact_db_memory_and_export_text",
    })
    return evidence


def _candidate_selection_for_checkpoint(
    db: Any,
    job_id: str,
    chunk_index: int,
    translation: str,
    paragraph_identity: dict[str, Any],
) -> dict[str, Any]:
    """Promote the current generation's portfolio evidence at commit time."""
    events = db.get_chunk_events(job_id, chunk_index)
    last_start = 0
    for index, event in enumerate(events):
        if event.get("event_type") == "chunk_started":
            last_start = index
    portfolio = next(
        (
            event.get("payload", {}) or {}
            for event in reversed(events[last_start:])
            if event.get("event_type") == "candidate_portfolio_selected"
        ),
        {},
    )
    return _final_candidate_selection_payload(
        translation, paragraph_identity, portfolio
    )


def _target_units_from_identity(
    translation: str,
    identity: dict[str, Any] | None,
) -> list[str] | None:
    """Read and verify target units from a persisted compact identity record."""
    if not isinstance(identity, dict):
        return None
    if str(identity.get("canonical_target_hash", "")) != hashlib.sha256(
        translation.encode("utf-8")
    ).hexdigest():
        return None
    offsets = identity.get("target_offsets")
    hashes = identity.get("target_hashes")
    if not isinstance(offsets, list) or not isinstance(hashes, list):
        return None
    units: list[str] = []
    for position, raw_span in enumerate(offsets):
        if (
            not isinstance(raw_span, list)
            or len(raw_span) != 2
            or not all(isinstance(value, int) for value in raw_span)
            or position >= len(hashes)
        ):
            return None
        start, end = raw_span
        if start < 0 or end < start or end > len(translation):
            return None
        unit = translation[start:end]
        if hashlib.sha256(unit.encode("utf-8")).hexdigest() != str(hashes[position]):
            return None
        units.append(unit)
    return units


def _record_reconstructed_paragraph_identity_review(
    db: Any,
    job_id: str,
    chunk_index: int,
    identity: dict[str, Any],
) -> None:
    """Keep uncertain paragraph reconstruction out of durable memory authority."""
    db.log_chunk_event(
        job_id,
        chunk_index,
        "paragraph_identity_reconstructed",
        identity,
    )
    db.log_chunk_event(
        job_id,
        chunk_index,
        "chunk_review_required",
        _explicit_chunk_review_payload(
            "paragraph_identity_reconstructed",
            detail=str(identity.get("boundary", "unknown")),
            message=(
                "Target paragraph boundaries were reconstructed without changing "
                "lexical content; durable terminology and style authority are held "
                "until review."
            ),
            paragraph_identity=identity,
        ),
    )


def _table_recovery_groups(
    paragraphs: list[str],
    *,
    table_like: bool,
    max_rows: int = 12,
) -> list[list[str]]:
    """Bound table recovery without changing ordinary prose recovery.

    Large extracted tables can contain dozens of short row fragments. Recovering
    each fragment with a separate model call is both expensive and deprived of
    column context. Marked groups retain exact row identity while preserving the
    existing per-row path as a fallback for any group the model cannot validate.
    """
    if not table_like or len(paragraphs) <= 1:
        return [[paragraph] for paragraph in paragraphs]
    group_size = max(2, int(max_rows))
    return [
        paragraphs[start:start + group_size]
        for start in range(0, len(paragraphs), group_size)
    ]


def _paragraph_structural_roles(chunk: Chunk, paragraph_count: int) -> list[str]:
    """Return one conservative structural role for every source paragraph."""
    raw_roles = chunk.metadata.get("structural_roles")
    roles = (
        [str(role).strip().casefold() or "body" for role in raw_roles]
        if isinstance(raw_roles, list)
        else []
    )
    if len(roles) == paragraph_count:
        return roles
    unique = {role for role in roles if role}
    fallback = next(iter(unique)) if len(unique) == 1 else "body"
    return [fallback] * paragraph_count


def _role_aware_recovery_groups(
    paragraphs: list[str],
    roles: list[str],
    *,
    max_table_rows: int = 12,
) -> list[tuple[int, list[str], str]]:
    """Group contiguous table rows while retaining paragraph-local roles."""
    if len(roles) != len(paragraphs):
        roles = ["body"] * len(paragraphs)
    groups: list[tuple[int, list[str], str]] = []
    index = 0
    while index < len(paragraphs):
        role = roles[index]
        if role != "table":
            groups.append((index, [paragraphs[index]], role))
            index += 1
            continue
        end = index
        while (
            end < len(paragraphs)
            and roles[end] == "table"
            and end - index < max(2, int(max_table_rows))
        ):
            end += 1
        groups.append((index, paragraphs[index:end], "table"))
        index = end
    return groups


_RECOVERY_SEGMENT_CACHE_KEY = "translation_recovery_segments_v1"
_SOURCE_OBLIGATION_RECOVERY_KEY = "source_obligation_recovery_v1"


def _recovery_segment_cache_identity(
    *,
    segment_id: str,
    source: str,
    prompt: str,
    system_prompt: str,
    structural_role: str,
    request_profile: str,
) -> str:
    """Bind a reusable recovery result to its exact request and source role."""
    payload = json.dumps(
        {
            "segment_id": segment_id,
            "source": source,
            "prompt": prompt,
            "system_prompt": system_prompt,
            "structural_role": structural_role,
            "request_profile": request_profile,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _cached_recovery_candidate(
    artifact: dict[str, Any] | None,
    cache_identity: str,
) -> str:
    """Read only a hash-verified candidate from the persisted recovery cache."""
    entries = (artifact or {}).get("entries", {})
    entry = entries.get(cache_identity, {}) if isinstance(entries, dict) else {}
    if not isinstance(entry, dict):
        return ""
    candidate = str(entry.get("candidate", ""))
    expected = str(entry.get("candidate_sha256", ""))
    if not candidate or expected != hashlib.sha256(candidate.encode("utf-8")).hexdigest():
        return ""
    return candidate


def _cached_source_obligation_candidate(
    db: Any,
    job_id: str,
    chunk_index: int,
    source: str,
) -> tuple[str, dict[str, Any]]:
    """Return a hash-bound, review-only candidate from a prior structure stop."""
    artifact = db.get_job_artifact(job_id, _SOURCE_OBLIGATION_RECOVERY_KEY) or {}
    entries = artifact.get("entries", {})
    entry = entries.get(str(chunk_index), {}) if isinstance(entries, dict) else {}
    if not isinstance(entry, dict) or entry.get("status") != "pending":
        return "", {}
    source_hash = hashlib.sha256((source or "").encode("utf-8")).hexdigest()
    candidate = str(entry.get("candidate", ""))
    candidate_hash = hashlib.sha256(candidate.encode("utf-8")).hexdigest()
    if (
        not candidate
        or str(entry.get("source_sha256", "")) != source_hash
        or str(entry.get("candidate_sha256", "")) != candidate_hash
    ):
        return "", {}
    return candidate, entry


def _source_obligation_finding_signature(
    findings: list[dict[str, Any]],
) -> str:
    """Identify the typed failure without incidental excerpts or wording."""
    records = []
    for finding in findings:
        if not isinstance(finding, dict):
            continue
        details = finding.get("details", {}) or {}
        if not isinstance(details, dict):
            details = {}
        records.append({
            "check_id": finding.get("check_id"),
            "classification": finding.get("classification"),
            "source_paragraph": details.get("source_paragraph"),
            "semantic_category": details.get("semantic_category"),
            "source_announced": details.get("source_announced"),
            "source_items": details.get("source_items"),
            "candidate_announced": details.get("candidate_announced"),
            "candidate_items": details.get("candidate_items"),
        })
    return hashlib.sha256(
        json.dumps(records, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()


def _persist_source_obligation_candidate(
    db: Any,
    job_id: str,
    chunk_index: int,
    source: str,
    candidate: str,
    findings: list[dict[str, Any]],
    fresh_generation_count: int = 0,
) -> dict[str, Any]:
    """Persist an integrity-valid structure failure for bounded resume repair."""
    previous = db.get_job_artifact(job_id, _SOURCE_OBLIGATION_RECOVERY_KEY) or {}
    entries = previous.get("entries", {})
    old = entries.get(str(chunk_index), {}) if isinstance(entries, dict) else {}
    if not isinstance(old, dict):
        old = {}
    source_hash = hashlib.sha256((source or "").encode("utf-8")).hexdigest()
    candidate_hash = hashlib.sha256(candidate.encode("utf-8")).hexdigest()
    finding_signature = _source_obligation_finding_signature(findings)
    same_candidate = (
        isinstance(old, dict)
        and old.get("source_sha256") == source_hash
        and old.get("candidate_sha256") == candidate_hash
    )
    old_findings = old.get("findings", [])
    old_signature = (
        str(old.get("finding_signature", ""))
        or _source_obligation_finding_signature(old_findings)
    ) if same_candidate and isinstance(old_findings, list) else ""
    attempts = (
        int(old.get("failure_count", 0) or 0) + 1
        if same_candidate else 1
    )
    repeated = (
        int(old.get(
            "same_candidate_failures", old.get("failure_count", 0)
        ) or 0) + 1
        if same_candidate and old_signature == finding_signature else 1
    )
    entry = {
        "status": "pending",
        "chunk_index": chunk_index,
        "source_sha256": source_hash,
        "candidate": candidate,
        "candidate_sha256": candidate_hash,
        "failure_count": attempts,
        "same_candidate_failures": repeated,
        "finding_signature": finding_signature,
        "fresh_generation_count": max(
            int(old.get("fresh_generation_count", 0) or 0),
            fresh_generation_count,
        ),
        "findings": findings,
        "authority": "review_only_resume_input",
    }
    db.merge_job_artifact_entry(
        job_id,
        _SOURCE_OBLIGATION_RECOVERY_KEY,
        "entries",
        str(chunk_index),
        entry,
        version=1,
    )
    return entry


def _source_obligation_resume_action(
    source: str, candidate: str, evidence: dict[str, Any]
) -> str:
    """Recheck cached prose before spending another full quality pass on it."""
    if not candidate:
        return "translate"
    blocking = _blocking_structure_findings(
        _actionable_structure_findings(source, candidate)
    )
    if not blocking:
        return "recheck"
    previous_findings = evidence.get("findings", [])
    if not isinstance(previous_findings, list) or not previous_findings:
        return "recheck"
    previous_signature = (
        str(evidence.get("finding_signature", ""))
        or _source_obligation_finding_signature(previous_findings)
    )
    if previous_signature != _source_obligation_finding_signature(blocking):
        return "recheck"
    failures = int(evidence.get(
        "same_candidate_failures", evidence.get("failure_count", 0)
    ) or 0)
    if failures < 2:
        return "recheck"
    if int(evidence.get("fresh_generation_count", 0) or 0) >= 1:
        return "stop"
    return "regenerate"


def _source_obligation_resolution_payload(
    source: str,
    candidate: str,
) -> dict[str, Any]:
    """Bind recovery resolution to the exact source and admitted candidate."""
    return {
        "policy_version": 1,
        "source_sha256": _candidate_text_hash(source),
        "candidate_sha256": _candidate_text_hash(candidate),
        "authority": "atomic_checkpoint_resolution",
    }


def _translated_paragraph_metadata(
    source_metadata: dict[str, Any],
    *,
    translated_text: str,
    degraded_alignment: bool,
) -> dict[str, Any]:
    """Copy metadata and mark only empty table-alignment placeholders for export."""
    metadata = dict(source_metadata or {})
    if (
        degraded_alignment
        and bool(metadata.get("is_table"))
        and not (translated_text or "").strip()
    ):
        metadata["alignment_placeholder"] = True
        metadata["suppress_empty_target_export"] = True
    return metadata


def _recovery_segment_instruction(segment_id: str) -> str:
    return (
        "\n\n### Recovery output contract\n"
        "Return exactly one Persian translation block and no other text:\n"
        f"<<<TRANSLATION {segment_id}>>>\n"
        "[Persian translation of the target source only]\n"
        f"<<<END {segment_id}>>>"
    )


def _parse_recovery_segment(raw: str, segment_id: str) -> tuple[str, dict[str, Any]]:
    """Extract and validate one model-neutral adaptive-recovery segment."""
    text = (raw or "").strip()
    start = f"<<<TRANSLATION {segment_id}>>>"
    end = f"<<<END {segment_id}>>>"
    diagnostics: dict[str, Any] = {
        "segment_id": segment_id,
        "raw_chars": len(text),
        "valid": False,
        "errors": [],
    }
    if text.count(start) != 1 or text.count(end) != 1:
        diagnostics["errors"].append("segment_envelope_mismatch")
        return "", diagnostics
    start_pos = text.find(start) + len(start)
    end_pos = text.find(end, start_pos)
    if end_pos < start_pos:
        diagnostics["errors"].append("segment_envelope_order")
        return "", diagnostics
    residue = (text[:text.find(start)] + text[end_pos + len(end):]).strip()
    residue = residue.replace("```text", "").replace("```", "").strip()
    if residue or re.search(r"<<<(?:TRANSLATION|END)\s+[^>]+>>>", text[:text.find(start)] + text[end_pos + len(end):]):
        diagnostics["errors"].append("segment_output_residue")
    candidate = text[start_pos:end_pos].strip()
    diagnostics["output_chars"] = len(candidate)
    diagnostics["output_paragraphs"] = _paragraph_count(candidate)
    if re.search(r"<<<(?:TRANSLATION|END)\s+[^>]+>>>", candidate):
        diagnostics["errors"].append("foreign_segment_marker")
    if not candidate:
        diagnostics["errors"].append("empty_segment")
    if diagnostics["output_paragraphs"] != 1:
        diagnostics["errors"].append("paragraph_parity")
    diagnostics["valid"] = not diagnostics["errors"]
    return candidate, diagnostics


def _word_shingles(text: str, width: int = 8) -> set[tuple[str, ...]]:
    words = re.findall(r"[\w\u0600-\u06ff]+", (text or "").casefold())
    if len(words) < width:
        return set()
    return {tuple(words[i:i + width]) for i in range(len(words) - width + 1)}


def _validate_recovery_part(
    source: str,
    candidate: str,
    *,
    previous_target: str = "",
    source_context: str = "",
    structural_role: str = "body",
) -> dict[str, Any]:
    """Apply conservative reject-only checks before recovery assembly."""
    source_chars = len((source or "").strip())
    output_chars = len((candidate or "").strip())
    ratio = output_chars / max(1, source_chars)
    errors: list[str] = []
    minimum_ratio, maximum_ratio = (
        (0.25, 3.0) if source_chars >= 80 else (0.15, 8.0)
    )
    if not minimum_ratio <= ratio <= maximum_ratio:
        errors.append("source_output_size_ratio")
    source_identifiers = extract_identifiers(source)
    candidate_identifiers = extract_identifiers(candidate)
    source_words = re.findall(r"[A-Za-z\u00c0-\u024f]{3,}", source or "")
    prose_required = bool(source_words)
    if str(structural_role or "body").casefold() in {
        "bibliography", "catalog", "index", "table",
    }:
        prose_required = False
    elif source_identifiers and len(source_words) <= 2:
        prose_required = False

    if prose_required and len(re.findall(r"[\u0600-\u06ff]", candidate or "")) < 3:
        errors.append("target_language_missing")
    if source_identifiers and bool(source_identifiers - candidate_identifiers):
        errors.append("source_identifier_missing")

    context_words = re.findall(r"[A-Za-z][A-Za-z'-]+", source_context or "")
    context_sequences = {
        " ".join(context_words[i:i + 6]).casefold()
        for i in range(max(0, len(context_words) - 5))
    }
    candidate_folded = (candidate or "").casefold()
    if any(sequence in candidate_folded for sequence in context_sequences):
        errors.append("surrounding_source_repeated")

    prior_shingles = _word_shingles(previous_target)
    candidate_shingles = _word_shingles(candidate)
    if prior_shingles and candidate_shingles:
        common_shingles = len(prior_shingles & candidate_shingles)
        overlap = common_shingles / max(1, len(candidate_shingles))
        if len(candidate_shingles) >= 5 and common_shingles >= 3 and overlap >= 0.45:
            errors.append("previous_translation_repeated")
    else:
        overlap = 0.0
    return {
        "valid": not errors,
        "errors": errors,
        "source_chars": source_chars,
        "output_chars": output_chars,
        "size_ratio": round(ratio, 4),
        "previous_overlap": round(overlap, 4),
        "context_chars": len(source_context or ""),
        "target_script_required": prose_required,
        "source_identifier_count": len(source_identifiers),
    }


def _output_extension(fmt: str) -> str:
    return "md" if fmt.lower() == "markdown" else fmt.lower()


def _term_notes_instruction(mode: str) -> str:
    """Return prompt policy without letting the model invent note numbering."""
    if mode in ("footnote", "endnote"):
        return (
            "Use the established Persian rendering consistently. Do not add an "
            "English parenthetical solely because this is the first occurrence; "
            "the application will add a numbered note after translation. This "
            "instruction overrides inline-parenthetical examples."
        )
    if mode == "both":
        return (
            "For a proper noun's first occurrence, include the English original "
            "in parentheses after the Persian rendering. The application will "
            "also add a numbered note; never invent note numbers yourself."
        )
    return (
        "Consult the proper-noun list in memory. Names marked [introduced] use "
        "the established Persian rendering without another parenthetical. Names "
        "marked [first occurrence pending] get the English original in "
        "parentheses after the Persian rendering exactly once."
    )


_FOREIGN_EXPRESSION_WORD_RE = re.compile(
    r"[A-Za-z\u00c0-\u024f\u1e00-\u1eff]+(?:['\u2019]"
    r"[A-Za-z\u00c0-\u024f\u1e00-\u1eff]+)?"
)
_FOREIGN_EXPRESSION_LEADERS = frozenset({
    "a", "an", "and", "as", "at", "by", "for", "from", "in", "of",
    "on", "or", "the", "to", "with",
})


def _source_foreign_expression_inventory(source_text: str) -> list[str]:
    """Find compact, source-authored non-English phrases without a word list.

    Lowercase Latin diacritics and non-possessive internal apostrophes provide
    strong local evidence. The immediately preceding lexical word is retained
    when it is not an English function word, producing spans such as
    ``longue durée`` and ``raison d'état``. Capitalized names, citations, and
    English possessives are outside this classifier.
    """
    words = list(_FOREIGN_EXPRESSION_WORD_RE.finditer(source_text or ""))
    candidates: list[str] = []
    for index, match in enumerate(words):
        token = match.group()
        has_diacritic = any(ord(character) > 127 for character in token)
        has_internal_apostrophe = bool(
            re.search(r"[A-Za-z]['\u2019][A-Za-z]", token)
            and not re.search(r"['\u2019]s$", token, re.IGNORECASE)
        )
        if (
            token[:1].isupper()
            or not token[:1].islower()
            or not (has_diacritic or has_internal_apostrophe)
        ):
            continue
        start = match.start()
        if index:
            previous = words[index - 1]
            separator = (source_text or "")[previous.end():match.start()]
            previous_token = previous.group()
            if (
                separator.isspace()
                and previous_token[:1].islower()
                and previous_token.casefold() not in _FOREIGN_EXPRESSION_LEADERS
                and not re.search(r"['\u2019]s$", previous_token, re.IGNORECASE)
            ):
                start = previous.start()
        value = " ".join((source_text or "")[start:match.end()].split())
        if 2 <= len(value.split()) <= 3 and value.casefold() not in {
            item.casefold() for item in candidates
        }:
            candidates.append(value)
    return candidates




def _source_entity_categories(
    source_text: str,
    candidates: list[str],
) -> dict[str, str]:
    return {
        candidate: _source_entity_category(source_text, candidate)
        for candidate in candidates
    }


def _stored_source_entity_categories(chunk: Chunk) -> dict[str, str]:
    """Return only the typed source-role map persisted in chunk metadata."""
    value = chunk.metadata.get("source_entity_categories", {})
    if not isinstance(value, dict):
        return {}
    return {
        str(source): str(category)
        for source, category in value.items()
        if str(source).strip() and str(category).strip()
    }


_LANGUAGE_QUALITY_COUNT_FIELDS = (
    "mixed_script_count",
    "unexpected_latin_count",
    "repeated_word_count",
    "repeated_adjacent_span_count",
    "repeated_governed_span_count",
    "repeated_clause_count",
    "foreign_script_count",
    "markup_wrapper_count",
    "parenthesis_artifact_count",
    "detached_ezafe_count",
    "spaced_optional_plural_count",
    "spaced_optional_prefix_count",
    "tatweel_separator_count",
    "unbalanced_explanatory_dash_count",
    "duplicated_comma_count",
)


def _language_quality_strictly_improves(
    before: dict[str, Any],
    after: dict[str, Any],
) -> bool:
    """Accept a local repair only when no deterministic category regresses."""
    before_counts = tuple(int(before.get(key, 0) or 0) for key in _LANGUAGE_QUALITY_COUNT_FIELDS)
    after_counts = tuple(int(after.get(key, 0) or 0) for key in _LANGUAGE_QUALITY_COUNT_FIELDS)
    return all(new <= old for old, new in zip(before_counts, after_counts, strict=True)) and any(
        new < old for old, new in zip(before_counts, after_counts, strict=True)
    )


def _language_quality_does_not_regress(
    before: dict[str, Any],
    after: dict[str, Any],
) -> bool:
    """Require every deterministic language-artifact count to stay monotonic."""
    return all(
        int(after.get(key, 0) or 0) <= int(before.get(key, 0) or 0)
        for key in _LANGUAGE_QUALITY_COUNT_FIELDS
    )


def _language_repair_is_local(
    before: str,
    after: str,
    *,
    structural_role: str,
) -> bool:
    """Reject broad rewrites from the final objective-artifact repair pass."""
    if not before or not after:
        return False
    similarity = difflib.SequenceMatcher(None, before, after, autojunk=False).ratio()
    role = str(structural_role or "body").casefold()
    minimum = 0.55 if role in {"contents_entry", "heading", "title"} else 0.82
    length_ratio = len(after) / max(1, len(before))
    return similarity >= minimum and 0.75 <= length_ratio <= 1.25


def _targeted_language_repair_prompt(
    source: str,
    translation: str,
    findings: dict[str, Any],
    *,
    structural_role: str,
    source_fidelity_findings: list[dict[str, Any]] | None = None,
    objective_language_findings: list[dict[str, Any]] | None = None,
) -> str:
    """Build one paragraph-local repair request from grounded final evidence."""
    evidence = {
        key: findings.get(key, [])
        for key in (
            "mixed_script_artifacts",
            "unexpected_latin",
            "foreign_script_artifacts",
            "markup_wrapper_artifacts",
            "parenthesis_artifacts",
            "repeated_word_artifacts",
            "repeated_adjacent_span_artifacts",
            "repeated_governed_span_artifacts",
            "repeated_clause_artifacts",
            "detached_ezafe_artifacts",
            "tatweel_separator_artifacts",
            "unbalanced_explanatory_dash_artifacts",
        )
        if findings.get(key)
    }
    grounded = [
        {
            key: item.get(key)
            for key in (
                "issue_id", "category", "severity", "confidence",
                "source_quote", "current_persian_quote",
                "suggested_correction", "rationale",
            )
        }
        for item in list(source_fidelity_findings or [])
        if isinstance(item, dict)
    ]
    objective = [
        {
            key: item.get(key)
            for key in (
                "issue_id", "category", "severity", "confidence",
                "current_persian_quote", "suggested_correction", "rationale",
            )
        }
        for item in list(objective_language_findings or [])
        if isinstance(item, dict)
    ]
    return f"""\
The accepted Persian paragraph below has grounded final-review evidence. Correct
only the evidenced artifacts while preserving its full meaning.

### Structural role
{structural_role}

### English source paragraph
{source}

### Accepted Persian paragraph
{translation}

### Deterministic findings
{json.dumps(evidence, ensure_ascii=False, indent=2)}

### Source-fidelity findings from the source-aware critic
{json.dumps(grounded, ensure_ascii=False, indent=2)}

### Objective Persian dependency and readability findings
{json.dumps(objective, ensure_ascii=False, indent=2)}

Requirements:
1. Return exactly one complete Persian paragraph and nothing else.
2. Preserve every proposition, qualification, relation, citation, number, name,
   required English parenthetical, and list or table label.
3. Change only what is necessary to remove the listed foreign-script, untranslated
   ordinary prose, duplicate, semantic-dash, tatweel-punctuation, markup,
   parenthesis, detached-ezafe, explicitly grounded source-fidelity defect, or
   exact-span Persian predicate, governor, attachment, scope, or calque defect.
4. Do not choose new terminology, summarize, add commentary, or alter source facts.
5. Use fluent formal Iranian Persian. For a contents/title row, preserve the title's
   meaning and page label while repairing Persian syntax.
6. When a source-fidelity finding identifies an omitted proposition, quantity,
   qualification, relation, negation, or modality, restore exactly that obligation;
   do not rewrite unrelated correct wording.
7. Restructure English-order modifier stacks into transparent academic Persian when
   requested, but never simplify, merge, omit, or reinterpret a source proposition.
8. Copy every unaffected clause from the accepted Persian paragraph verbatim. If an
   exact current Persian quote is supplied, confine the lexical edit to that quote
   and the smallest grammatical context needed to make the repair coherent.
9. Preserve the technical force of methodological labels and every content-bearing
   modifier. Localize an ordinary structural cross-reference in Persian prose only
   when the evidence identifies it; do not alter bibliographic titles or citations.
"""


def _high_confidence_person_candidates(
    candidates: list[str],
    source_text: str = "",
) -> list[str]:
    """Narrow review-blocking candidates to plausible multi-token people."""
    selected: list[str] = []
    for candidate in candidates:
        tokens = re.findall(r"[A-Za-z\u00c0-\u024f\u1e00-\u1eff]+", candidate)
        if not 2 <= len(tokens) <= 4:
            continue
        if re.search(r"\s+(?:and|&)\s+", candidate, re.IGNORECASE):
            continue
        if tokens[-1].casefold() in _NON_PERSON_ENTITY_ENDINGS:
            continue
        if any(token.casefold() in _ENTITY_NON_NAME_TOKENS for token in tokens):
            continue
        if source_text and _source_entity_category(source_text, candidate) != "person":
            continue
        selected.append(candidate)
    return selected


def _high_confidence_instrument_candidates(
    candidates: list[str],
) -> list[str]:
    """Return source-explicit named legal or institutional instruments."""
    return [
        candidate for candidate in candidates
        if re.search(rf"\b{_NAMED_INSTRUMENT_LABEL}$", candidate)
    ]


def _observed_anchor_target(
    translation: str,
    source: str,
    category: str = "proper_noun",
) -> str:
    """Read a Persian name immediately preceding an exact English original."""
    return observed_bilingual_target(
        translation,
        _canonical_source_entity(source),
        category,
    )


def _reconcile_current_entity_anchors(
    memory_manager: MemoryManager,
    source_entities: list[str],
    translation: str,
    categories: dict[str, str] | None = None,
    source_text: str = "",
) -> dict[str, Any]:
    """Persist only mappings explicitly evidenced by ``Persian (English)``."""
    observed: list[dict[str, Any]] = []
    missing: list[str] = []
    for source in source_entities:
        category = (categories or {}).get(source, "proper_noun")
        target = _observed_anchor_target(translation, source, category)
        if not target:
            missing.append(source)
            continue
        stored_category = (
            category
            if category in INLINE_ORIGINAL_CATEGORIES
            else "source_grounded_entity"
        )
        if not is_safe_automatic_entity_mapping(
            source,
            target,
            stored_category,
            source_text or source,
            translation=translation,
            require_observed_anchor=True,
        ):
            missing.append(source)
            continue
        outcome = memory_manager.proper_nouns.add_noun(
            source,
            target,
            category=stored_category,
            provenance="observed_translation",
            evidence_key=(
                "anchor:"
                + hashlib.sha256(
                    (source_text or source).encode("utf-8")
                ).hexdigest()[:16]
            ),
            context_independent=True,
            source_surface=source,
            semantic_role=stored_category,
        )
        if outcome.get("action") != "ignored":
            observed.append({"source": source, "target": target, **outcome})
    return {
        "candidate_count": len(source_entities),
        "observed_count": len(observed),
        "observed": observed,
        "missing": missing,
    }


def _accepted_grounded_inline_originals(
    source_text: str,
    translation: str,
) -> dict[str, str]:
    """Classify compact, source-grounded ``Persian (Latin)`` anchors.

    This recovers accepted names and transliterated technical loanwords without
    maintaining a vocabulary for one author or book. Citations, years, and
    ordinary untranslated prose are deliberately excluded.
    """
    categories: dict[str, str] = {}
    for match in re.finditer(r"\(([^()\n]{1,160})\)", translation or ""):
        source = _canonical_source_entity(match.group(1))
        words = re.findall(r"[A-Za-z\u00c0-\u024f\u1e00-\u1eff]+", source)
        if (
            not 1 <= len(words) <= 8
            or any(char.isdigit() for char in source)
            or not source_term_present(source_text, source)
        ):
            continue
        category = _source_entity_category(source_text, source)
        target = _observed_anchor_target(translation, source, category)
        if not target:
            continue
        if category == "source_entity_candidate":
            if len(words) >= 2 and all(
                word[:1].isupper() or len(word) == 1 for word in words
            ):
                category = "source_grounded_entity"
            elif looks_like_transliterated_loanword(source, target):
                category = "technical_loanword"
            else:
                continue
        categories[source] = category
    return categories


def _canonicalize_chunk_inline_originals(
    memory_manager: MemoryManager,
    chunk: Chunk,
    translation: str,
) -> tuple[str, dict[str, Any]]:
    """Apply the same first-occurrence policy before memory and export.

    Keeping this deterministic pass at the chunk boundary makes the database,
    continuity memory, and later document assembly start from one canonical
    accepted text. A paragraph mismatch is reported and left untouched.
    """
    source_paragraphs = split_paragraphs(chunk.text)
    target_paragraphs = split_paragraphs(translation)
    before_hash = hashlib.sha256(
        normalize_for_match(translation).encode("utf-8")
    ).hexdigest()
    report: dict[str, Any] = {
        "stage": "pre_memory_inline_reconciliation",
        "source_paragraphs": len(source_paragraphs),
        "target_paragraphs": len(target_paragraphs),
        "before_hash": before_hash,
        "after_hash": before_hash,
        "changed": False,
        "valid": len(source_paragraphs) == len(target_paragraphs),
    }
    if not report["valid"]:
        report["reason"] = "paragraph_count_mismatch"
        return translation, report

    pending = memory_manager.proper_nouns.pending_inline_originals(chunk.text)
    if not pending:
        report["reason"] = "no_pending_originals"
        return translation, report

    state = memory_manager.proper_nouns.serialize()
    categories = {
        source: str(state.get("categories", {}).get(source, "proper_noun"))
        for source in pending
    }
    aliases = {
        source: list(state.get("aliases", {}).get(source, []))
        for source in pending
        if state.get("aliases", {}).get(source)
    }
    document = TranslatedDocument(
        paragraphs=[
            TranslatedParagraph(
                index=index,
                source_text=source,
                translated_text=target,
            )
            for index, (source, target) in enumerate(
                zip(source_paragraphs, target_paragraphs, strict=True)
            )
        ]
    )
    typographer = PersianTypographer(
        memory_manager.config.to_dict().get("persian")
    )
    anchor_report = ensure_inline_proper_noun_originals(
        document,
        pending,
        typographer,
        categories,
        aliases=aliases,
        return_report=True,
    )
    original_report = audit_inline_english_originals(document, pending)
    final_anchor_report = ensure_inline_proper_noun_originals(
        document,
        pending,
        typographer,
        categories,
        aliases=aliases,
        return_report=True,
    )
    canonical = "\n\n".join(
        paragraph.translated_text.strip() for paragraph in document.paragraphs
    )
    after_hash = hashlib.sha256(
        normalize_for_match(canonical).encode("utf-8")
    ).hexdigest()
    report.update({
        "pending_count": len(pending),
        "inserted_count": int(anchor_report.get("inserted_count", 0))
        + int(final_anchor_report.get("inserted_count", 0)),
        "removed_unauthorized_count": int(
            original_report.get("removed_unauthorized_count", 0)
        ),
        "after_hash": after_hash,
        "changed": before_hash != after_hash,
        "reason": "canonicalized",
    })
    return canonical, report


def _anchor_only_repair_is_valid(
    before: str,
    after: str,
    required_originals: list[str],
    categories: dict[str, str],
) -> bool:
    """Accept a model anchor repair only when exact parentheticals were inserted."""
    before_paragraphs = split_paragraphs(before)
    after_paragraphs = split_paragraphs(after)
    if len(before_paragraphs) != len(after_paragraphs):
        return False
    stripped = after or ""
    for source in required_originals:
        if not has_exact_observed_anchor(stripped, source):
            return False
        category = categories.get(source, "source_entity_candidate")
        if not _observed_anchor_target(stripped, source, category):
            return False
        words = [re.escape(part) for part in source.split()]
        body = r"\s+".join(words)
        stripped = re.sub(
            rf"\s*\(\s*{body}(?:\s+(?:1[5-9]\d{{2}}|20\d{{2}})[a-z]?)?"
            rf"(?:\s*,\s*[^()\n]{{1,120}})?\s*\)",
            "",
            stripped,
            count=1,
            flags=re.IGNORECASE,
        )
    if normalize_for_match(stripped) != normalize_for_match(before):
        return False

    # Validate each structural paragraph independently. This keeps first-use
    # anchors in their heading, list row, table cell, or prose paragraph and
    # prevents whitespace normalization from hiding a cross-boundary move.
    stripped_paragraphs = list(after_paragraphs)
    for index, paragraph in enumerate(stripped_paragraphs):
        cleaned = paragraph
        for source in required_originals:
            words = [re.escape(part) for part in source.split()]
            body = r"\s+".join(words)
            cleaned = re.sub(
                rf"\s*\(\s*{body}"
                rf"(?:\s+(?:1[5-9]\d{{2}}|20\d{{2}})[a-z]?)?"
                rf"(?:\s*,\s*[^()\n]{{1,120}})?\s*\)",
                "",
                cleaned,
                count=1,
                flags=re.IGNORECASE,
            )
        stripped_paragraphs[index] = cleaned
    return all(
        normalize_for_match(cleaned) == normalize_for_match(original)
        for original, cleaned in zip(
            before_paragraphs, stripped_paragraphs, strict=True
        )
    )


def _required_anchor_repair_prompt(
    source: str,
    translation: str,
    missing: list[str],
) -> str:
    originals = "\n".join(f"- ({value})" for value in missing)
    return f"""\
The Persian translation is complete, but required first-occurrence English
originals are missing. Insert only the exact parentheticals listed below after
their corresponding Persian person name, named legal instrument, or compact
source-authored foreign scholarly expression.

### English source
{source}

### Accepted Persian translation
{translation}

### Exact parentheticals to insert
{originals}

Requirements:
1. Return the complete Persian translation only.
2. Insert each exact parenthetical once, immediately after its Persian rendering.
3. Do not add a parenthetical if the corresponding Persian rendering is absent.
4. Do not change, remove, reorder, or re-punctuate any existing character.
5. Preserve every paragraph boundary, citation, number, and source expression.
6. A foreign expression remains an exact source original; do not translate,
   expand, normalize, or reconstruct the text inside its parentheses.
"""


def _research_context_for_memory(
    artifact: dict[str, Any] | None, *, include_suggestions: bool = True,
    book_title: str = "",
) -> str:
    """Format unapproved research as non-authoritative prompt context."""
    usable_statuses = {
        "completed", "completed_without_suggestions", "degraded"
    }
    if not artifact or artifact.get("status") not in usable_statuses:
        return ""
    projection = artifact.get("current_context_projection", {})
    if book_title:
        from tarjomeh.context.book_researcher import BookResearcher

        projection = BookResearcher.project_cached_context(
            artifact, book_title=book_title,
            publication_evidence=(
                projection.get("publication_evidence", [])
                if projection.get("book_title") == book_title
                else artifact.get("publication_evidence", [])
            ),
        )
    parts = [str(projection.get("book_context", artifact.get("book_context", ""))).strip()]
    suggestions = []
    for item in artifact.get("terms", []) if include_suggestions else []:
        if not isinstance(item, dict) or item.get("status") != "suggested":
            continue
        source = str(item.get("source", "")).strip()
        target = str(item.get("target", "")).strip()
        ambiguous_target = bool(
            re.search(r"\s(?:/|or|یا)\s|[؛;]", target, re.IGNORECASE)
        )
        evidence_bound = bool(
            item.get("identity_supported") and item.get("term_supported")
        )
        if source and target and evidence_bound and not ambiguous_target:
            confidence = str(item.get("confidence", "unknown"))
            evidence = str(item.get("evidence_type", "unspecified"))
            identity = "supported" if item.get("identity_supported") else "unverified"
            term_evidence = (
                "supported" if item.get("term_supported") else "not_demonstrated"
            )
            intended_use = str(
                item.get("intended_use", "unapproved_terminology_proposal")
            )
            suggestions.append(
                f"- {source} -> {target} "
                f"[confidence={confidence}; evidence={evidence}; "
                f"book_identity={identity}; term_evidence={term_evidence}; "
                f"use={intended_use}; unapproved]"
            )
    if suggestions:
        parts.extend([
            "Unapproved research suggestions follow. They are contextual hints, "
            "not mandatory terminology. They may disambiguate a concept, but must "
            "never override the current source, a curated glossary entry, or an "
            "accepted reviewed correction.",
            chr(10).join(suggestions),
        ])
    return (chr(10) * 2).join(part for part in parts if part)


def _glossary_entries_for_event(entries: list[Any]) -> list[dict[str, Any]]:
    payload: list[dict[str, Any]] = []
    for entry in entries:
        payload.append({
            "source": getattr(entry, "source", ""),
            "target": getattr(entry, "target", ""),
            "domain": getattr(entry, "domain", ""),
            "context": _truncate_for_event(getattr(entry, "context", ""), 500),
            "sense": getattr(entry, "sense", None),
            "author": getattr(entry, "author", None),
            "glossary": getattr(entry, "glossary", None),
            "is_auto": bool(getattr(entry, "is_auto", False)),
            "include_original": bool(getattr(entry, "include_original", False)),
        })
    return payload


_BLOCKING_CRITIQUE_RE = re.compile(
    r"^\[(?:CRITICAL/[^\]]+|MAJOR/(?:accuracy|terminology))\]",
    re.IGNORECASE,
)


def _blocking_critique_issues(critique: Any) -> list[str]:
    """Return critique issues that must force refinement, regardless of average."""
    details = list(getattr(critique, "issue_details", []) or [])
    if details:
        blocking: list[str] = []
        for detail in details:
            severity = str(detail.get("severity", "")).strip().lower()
            category = str(detail.get("category", "")).strip().lower()
            required = (
                severity == "critical"
                and category in {
                    "accuracy", "omission", "number", "citation", "name",
                }
            ) or (
                severity == "major"
                and category in {"accuracy", "terminology"}
            )
            if required:
                blocking.append(
                    str(detail.get("formatted") or detail.get("issue_id") or detail)
                )
        return blocking
    return [
        str(issue)
        for issue in getattr(critique, "issues", []) or []
        if _BLOCKING_CRITIQUE_RE.match(str(issue).strip())
    ]


def _filter_critique_policy_conflicts(
    critique: Any,
    source_text: str,
    allowed_originals: list[str],
) -> list[dict[str, Any]]:
    """Remove only critic issues that contradict deterministic inline policy."""
    details = list(getattr(critique, "issue_details", []) or [])
    if not details:
        return []

    allowed = {value.casefold() for value in allowed_originals}
    kept_details: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    for detail in details:
        current = str(detail.get("current_translation", ""))
        suggested = str(detail.get("suggested_fix", ""))
        current_originals = {
            value.casefold(): value
            for value in protected_english_originals(source_text, current)
        }
        suggested_originals = {
            value.casefold(): value
            for value in protected_english_originals(source_text, suggested)
        }
        removed = set(current_originals) - set(suggested_originals)
        added = set(suggested_originals) - set(current_originals)
        removed_authorized = sorted(
            current_originals[value] for value in removed if value in allowed
        )
        added_unauthorized = sorted(
            suggested_originals[value] for value in added
            if value not in allowed and not any(char.isdigit() for char in value)
        )
        removed_citations = sorted(
            current_originals[value] for value in removed
            if any(char.isdigit() for char in value)
        )
        current_apparatus = protected_source_apparatus(source_text, current)
        suggested_normalized = normalize_for_match(suggested)
        removed_source_apparatus = sorted(
            value for value in current_apparatus
            if normalize_for_match(value) not in suggested_normalized
        )
        if (
            removed_authorized
            or added_unauthorized
            or removed_citations
            or removed_source_apparatus
        ):
            conflicts.append({
                "issue": detail.get("formatted", ""),
                "removed_authorized": removed_authorized,
                "added_unauthorized": added_unauthorized,
                "removed_citations": removed_citations,
                "removed_source_apparatus": removed_source_apparatus,
            })
        else:
            kept_details.append(detail)

    if conflicts:
        critique.issue_details = kept_details
        critique.issues = [
            str(detail.get("formatted", ""))
            for detail in kept_details
            if str(detail.get("formatted", "")).strip()
        ]
    return conflicts


def _filter_critique_glossary_conflicts(
    critique: Any,
    entries: list[Any],
    *,
    include_auto: bool = False,
) -> list[dict[str, Any]]:
    """Withhold terminology advice that removes a mandatory rendering."""
    details = list(getattr(critique, "issue_details", []) or [])
    if not details:
        return []
    mandatory_entries = [
        entry for entry in entries
        if (include_auto or not bool(getattr(entry, "is_auto", False)))
        and str(getattr(entry, "source", "")).strip()
        and str(getattr(entry, "target", "")).strip()
    ]
    kept: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    for detail in details:
        category = str(detail.get("category", "")).lower()
        source_quote = str(detail.get("source_quote", ""))
        current = str(detail.get("current_persian_quote", ""))
        suggested = str(detail.get("suggested_correction", ""))
        conflict_entries = []
        if category in {"terminology", "name"}:
            for entry in mandatory_entries:
                source = str(entry.source)
                target = str(entry.target)
                if (
                    re.search(rf"(?<!\w){re.escape(source)}(?!\w)", source_quote, re.I)
                    and GlossaryComplianceChecker._target_present(target, current)
                    and not GlossaryComplianceChecker._target_present(
                        target, suggested
                    )
                ):
                    conflict_entries.append({"source": source, "target": target})
        if conflict_entries:
            conflict = {
                **detail,
                "ignored_reason": "curated_glossary_conflict",
                "curated_entries": conflict_entries,
            }
            conflicts.append(conflict)
        else:
            kept.append(detail)
    if conflicts:
        critique.issue_details = kept
        critique.issues = [
            str(detail.get("formatted", "")) for detail in kept
            if str(detail.get("formatted", "")).strip()
        ]
        critique.ignored_issue_details = list(
            getattr(critique, "ignored_issue_details", []) or []
        ) + conflicts
    return conflicts


def _annotate_reviewed_term_conflicts(
    critique: Any,
    source: str,
    translation: str,
    matches: list[dict[str, Any]],
) -> None:
    """Keep real critic findings; disclose scoped approval conflicts for adjudication."""
    source_parts = split_paragraphs(source)
    for detail in getattr(critique, "issue_details", []) or []:
        quote = str(detail.get("current_persian_quote", ""))
        suggested = str(detail.get("suggested_correction", ""))
        segment = str(detail.get("source_segment_id", ""))
        if not re.fullmatch(r"p\d+:s\d+", segment, re.I):
            continue
        scope = _paragraph_scoped_span_start(translation, segment, quote) if quote else None
        if scope is None:
            continue
        conflicts = [
            {
                "source": match["source"],
                "target": match["target"],
                "paragraph_index": scope[1],
                "sense_id": match.get("sense_id", ""),
                "disposition": "source_first_adjudication_not_automatic_issue_suppression",
            }
            for match in matches
            if match.get("paragraph_index") == scope[1]
            and 0 <= scope[1] < len(source_parts)
            and match.get("source_paragraph_hash") == _candidate_text_hash(source_parts[scope[1]])
            and target_present(str(match.get("target", "")), quote)
            and suggested
            and not target_present(str(match.get("target", "")), suggested)
        ]
        if conflicts:
            detail["approved_term_conflicts"] = conflicts


def _high_risk_concepts(critique: Any) -> list[dict[str, Any]]:
    """Collect grounded, review-only concept risks from validated issues."""
    risks: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for detail in list(getattr(critique, "issue_details", []) or []):
        for risk in list(detail.get("risk_flags", []) or []):
            key = (
                str(risk.get("term", "")).casefold(),
                str(risk.get("reason", "")),
                str(detail.get("source_segment_id", "")),
            )
            if key in seen:
                continue
            seen.add(key)
            risks.append({
                "term": risk.get("term", ""),
                "reason": risk.get("reason", ""),
                "source_segment_id": detail.get("source_segment_id", ""),
                "source_quote": detail.get("source_quote", ""),
                "current_persian_quote": detail.get("current_persian_quote", ""),
                "suggested_correction": detail.get("suggested_correction", ""),
                "issue_id": detail.get("issue_id", ""),
                "severity": detail.get("severity", ""),
                "category": detail.get("category", ""),
            })
    return risks


def _inline_eligible_nouns_from_state(noun_state: Any) -> dict[str, str]:
    """Read eligible noun mappings from current or legacy memory checkpoints."""
    if not isinstance(noun_state, dict):
        return {}
    nouns = noun_state.get("nouns", {})
    if not isinstance(nouns, dict):
        return {}
    categories = noun_state.get("categories", {})
    if not isinstance(categories, dict):
        categories = {}
    return {
        source: target
        for source, target in nouns.items()
        if str(categories.get(source, "proper_noun")) in INLINE_ORIGINAL_CATEGORIES
    }


def _normalized_translation_version(value: str) -> str:
    return " ".join((value or "").split()).casefold()


def _refinement_decisions_with_commit_state(
    decisions: list[dict[str, Any]],
    issue_details: list[dict[str, Any]],
    candidate: str,
    *,
    candidate_accepted: bool,
) -> list[dict[str, Any]]:
    """Describe what was actually committed for each refiner decision."""
    issues = {
        str(issue.get("issue_id", "")).strip(): issue
        for issue in issue_details
        if str(issue.get("issue_id", "")).strip()
    }
    enriched: list[dict[str, Any]] = []
    for raw in decisions:
        decision = dict(raw)
        issue_id = str(decision.get("issue_id", "")).strip()
        choice = str(decision.get("decision", "")).strip().lower()
        current_span = str(
            issues.get(issue_id, {}).get("current_persian_quote", "")
        ).strip()
        resulting_span = str(decision.get("resulting_span", "")).strip()
        if choice == "rejected":
            status, integrity_status, reason = (
                "not_committed", "not_applicable", "refiner_rejected"
            )
        elif not candidate_accepted:
            status, integrity_status, reason = (
                "not_committed", "rejected", "candidate_integrity_rejected"
            )
        elif (
            current_span
            and resulting_span
            and normalize_for_match(current_span) == normalize_for_match(resulting_span)
        ):
            status, integrity_status, reason = (
                "not_committed", "accepted", "no_textual_change"
            )
        elif resulting_span and resulting_span in candidate:
            status, integrity_status, reason = (
                "committed_full_candidate", "accepted", "candidate_committed"
            )
        else:
            status, integrity_status, reason = (
                "not_committed", "accepted", "resulting_span_not_found"
            )
        decision.update({
            "commit_status": status,
            "integrity_status": integrity_status,
            "commit_reason": reason,
        })
        enriched.append(decision)
    return enriched


_PERSIAN_VERB_LETTERS = (
    "\u0621-\u063a\u0641-\u064a\u066e-\u06d3\u06fa-\u06ff"
)
_FINITE_PREDICATE_EVIDENCE_RE = re.compile(
    rf"(?<![{_PERSIAN_VERB_LETTERS}])(?:"
    rf"ن?می\u200c[{_PERSIAN_VERB_LETTERS}]+|"
    r"است|هست|نیست|"
    r"بود(?:م|ی|یم|ید|ند)?|"
    r"شد(?:م|ی|یم|ید|ند)?|"
    r"کرد(?:م|ی|یم|ید|ند)?|"
    r"کن(?:م|ی|د|یم|ید|ند)|"
    r"شو(?:م|ی|د|یم|ید|ند)|"
    r"رو(?:م|ی|د|یم|ید|ند)|"
    r"آی(?:م|ی|د|یم|ید|ند)|"
    r"خواه(?:م|ی|د|یم|ید|ند)|"
    r"دار(?:م|ی|د|یم|ید|ند)|"
    r"داشت(?:م|ی|یم|ید|ند)?"
    rf")(?![{_PERSIAN_VERB_LETTERS}])"
)


def _finite_predicate_evidence_count(text: str) -> int:
    """Count conservative Persian finite-predicate surfaces for edit monotonicity."""
    return len(_FINITE_PREDICATE_EVIDENCE_RE.findall(text or ""))


_BOUNDARY_FUNCTION_WORDS = frozenset({
    "اگر", "اما", "از", "با", "بر", "برای", "به", "پس", "تا", "چون", "در",
    "را", "زیرا", "که", "و", "یا",
})
_PERSIAN_BOUNDARY_WORD_RE = re.compile(
    r"[\u0621-\u063a\u0641-\u064a\u066e-\u06d3\u06fa-\u06ff]+"
    r"(?:\u200c[\u0621-\u063a\u0641-\u064a\u066e-\u06d3\u06fa-\u06ff]+)*"
)


def _replace_local_span_with_boundary_guard(
    source: str,
    text: str,
    current_span: str,
    resulting_span: str,
    *,
    span_start: int | None = None,
) -> tuple[str, str, dict[str, Any] | None]:
    """Remove one unsupported duplicated function word at an edit boundary."""
    if span_start is None:
        if text.count(current_span) != 1:
            return text, resulting_span, None
        start = text.find(current_span)
    else:
        start = span_start
        if text[start:start + len(current_span)] != current_span:
            return text, resulting_span, None
    raw_candidate = text[:start] + resulting_span + text[start + len(current_span):]
    prefix_words = list(_PERSIAN_BOUNDARY_WORD_RE.finditer(text[:start]))
    first = _PERSIAN_BOUNDARY_WORD_RE.match(resulting_span)
    if not prefix_words or first is None:
        return raw_candidate, resulting_span, None
    preceding = prefix_words[-1]
    repeated_word = normalize_for_match(first.group())
    if (
        normalize_for_match(preceding.group()) != repeated_word
        or repeated_word not in _BOUNDARY_FUNCTION_WORDS
    ):
        return raw_candidate, resulting_span, None
    introduced = newly_source_unjustified_repeated_adjacent_spans(
        source, text, raw_candidate
    )
    if len(introduced) != 1:
        return raw_candidate, resulting_span, None
    finding = introduced[0]
    if (
        int(finding.get("word_count", 0) or 0) != 1
        or int(finding.get("offset", -1)) != preceding.start()
        or int(finding.get("second_offset", -1)) != start
    ):
        return raw_candidate, resulting_span, None
    adjusted_span = resulting_span[first.end():].lstrip()
    if not adjusted_span:
        return raw_candidate, resulting_span, None
    adjusted_candidate = (
        text[:start] + adjusted_span + text[start + len(current_span):]
    )
    return adjusted_candidate, adjusted_span, {
        "type": "unsupported_function_word_boundary_deduplicated",
        "word": first.group(),
        "offset": start,
        "raw_resulting_span": resulting_span,
        "adjusted_resulting_span": adjusted_span,
    }


def _paragraph_scoped_span_start(
    text: str,
    source_segment_id: str,
    span: str,
) -> tuple[int, int] | None:
    """Locate a quote uniquely in its source-corresponding target paragraph."""
    match = re.fullmatch(r"p(\d+):s\d+", source_segment_id or "")
    paragraph_number = int(match.group(1)) if match else 0
    paragraphs = list(re.finditer(
        r"(?:\A|\n\n)(.*?)(?=\n\n|\Z)", text or "", re.DOTALL
    ))
    if 1 <= paragraph_number <= len(paragraphs):
        paragraph_match = paragraphs[paragraph_number - 1]
        paragraph = paragraph_match.group(1)
        if paragraph.count(span) == 1:
            start = paragraph_match.start(1) + paragraph.find(span)
            return start, paragraph_number - 1
        return None
    if (text or "").count(span) == 1:
        start = (text or "").find(span)
        return start, (text or "").count("\n\n", 0, start)
    return None


def _minimal_unique_local_edit(
    *,
    previous: str,
    proposed: str,
    source_segment_id: str,
    current_span: str,
    resulting_span: str,
) -> tuple[str, str] | None:
    """Shrink one coherent replacement to a unique unchanged-context diff."""
    matcher = difflib.SequenceMatcher(None, current_span, resulting_span)
    changes = [opcode for opcode in matcher.get_opcodes() if opcode[0] != "equal"]
    if len(changes) != 1:
        return None
    tag, current_start, current_end, result_start, result_end = changes[0]
    if tag != "replace" or current_start == current_end or result_start == result_end:
        return None
    for context in range(0, min(48, len(current_span)) + 1):
        left = max(0, current_start - context)
        right = min(len(current_span), current_end + context)
        result_left = max(0, result_start - (current_start - left))
        result_right = min(
            len(resulting_span), result_end + (right - current_end)
        )
        before = current_span[left:right]
        after = resulting_span[result_left:result_right]
        if (
            before
            and after
            and before != after
            and after in proposed
            and _paragraph_scoped_span_start(
                previous, source_segment_id, before
            ) is not None
        ):
            return before, after
    return None


def _refinement_span_contract(
    source: str, previous: str, proposed: str, source_segment_id: str,
    quoted_span: str, original_span: str, resulting_span: str,
) -> str:
    """Check quote location and the actual paragraph diff, without guessing scope."""
    match = re.fullmatch(r"p(\d+):s\d+", source_segment_id, re.IGNORECASE)
    if original_span and not match:
        return "original_span_requires_source_paragraph"
    scoped = _paragraph_scoped_span_start(
        previous, source_segment_id, original_span or quoted_span
    )
    if scoped is None:
        return "current_span_not_unique_in_source_paragraph"
    paragraph = scoped[1]
    before_parts = previous.split("\n\n")
    after_parts = proposed.split("\n\n")
    source_parts = source.split("\n\n")
    if len(before_parts) != len(after_parts) or (
        original_span and len(before_parts) != len(source_parts)
    ):
        return "uncertain_candidate_paragraph_alignment"
    before = before_parts[paragraph]
    after = apply_safe_persian_orthography(after_parts[paragraph])[0]
    old = original_span or quoted_span
    if original_span and (not quoted_span or quoted_span not in original_span):
        return "original_span_does_not_cover_critic_quote"
    if after.count(resulting_span) != 1:
        return "resulting_span_not_unique_in_candidate_paragraph"
    start = before.find(old)
    end = start + len(old)
    result_start = after.find(resulting_span)
    result_end = result_start + len(resulting_span)
    if after == before[:start] + resulting_span + before[end:]:
        return ""
    # Boundaries must agree with the real edit. Merely quoting a larger
    # candidate fragment would otherwise copy its unchanged head twice.
    boundaries: dict[int, set[int]] = {start: set(), end: set()}
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(
        None, before, after, autojunk=False
    ).get_opcodes():
        for boundary in boundaries:
            if tag == "equal" and i1 <= boundary <= i2:
                boundaries[boundary].add(j1 + boundary - i1)
            elif boundary == i1:
                boundaries[boundary].add(j1)
            elif boundary == i2:
                boundaries[boundary].add(j2)
    if result_start not in boundaries[start] or result_end not in boundaries[end]:
        return "local_span_disagrees_with_candidate_diff"
    return ""


def _sentence_terminal_count(value: str) -> int:
    """Count stops, not decimal points or internal scholarly-abbreviation dots."""
    value = re.sub(r"(?<=\d)\.(?=\d)", "", value or "")
    # Retain the last dot: it may also end a sentence. Internal dots cannot.
    value = _LATIN_SCHOLARLY_ABBREVIATION_RE.sub(
        lambda match: match.group().replace(".", "", match.group().count(".") - 1),
        value,
    )
    return len(re.findall(r"[.!?\u061f\u2026]", value))


def _contextual_local_contraction(
    *, source: str, previous: str, proposed: str, source_segment_id: str,
    source_quote: str, current_span: str, resulting_span: str, category: str,
) -> tuple[str, str, dict[str, Any]] | None:
    """Prove a short addition-removal using identical adjacent paragraph text."""
    if category.casefold() != "addition" or not source_quote or not resulting_span:
        return None
    if (_finite_predicate_evidence_count(current_span) > 0
            and _finite_predicate_evidence_count(resulting_span) == 0):
        return None
    changes = [op for op in difflib.SequenceMatcher(
        None, current_span, resulting_span, autojunk=False,
    ).get_opcodes() if op[0] != "equal"]
    if len(changes) != 1 or changes[0][0] != "delete":
        return None
    scoped = _paragraph_scoped_span_start(previous, source_segment_id, current_span)
    before_parts, after_parts = previous.split("\n\n"), proposed.split("\n\n")
    source_parts = source.split("\n\n")
    if scoped is None or len(before_parts) != len(after_parts) or len(before_parts) != len(source_parts):
        return None
    _, paragraph = scoped
    segment = re.fullmatch(r"p(\d+):s\d+", source_segment_id)
    if segment is None or int(segment.group(1)) != paragraph + 1:
        return None
    if source_quote not in source_parts[paragraph]:
        return None
    before, after = before_parts[paragraph], after_parts[paragraph]
    if after.count(resulting_span) != 1:
        return None
    start, result_start = before.index(current_span), after.index(resulting_span)
    end, result_end = start + len(current_span), result_start + len(resulting_span)
    windows = sorted(
        (left + right, left, right)
        for left in range(min(48, start) + 1)
        for right in range(min(48, len(before) - end) + 1)
        if (left or right)
        and (not left or start - left == 0 or before[start - left - 1].isspace())
        and (not right or end + right == len(before) or before[end + right].isspace())
    )
    for _, left, right in windows:
        if result_start < left or result_end + right > len(after):
            continue
        prefix, suffix = before[start - left:start], before[end:end + right]
        if after[result_start - left:result_start] != prefix or after[result_end:result_end + right] != suffix:
            continue
        old, new = prefix + current_span + suffix, prefix + resulting_span + suffix
        if len(old) > 320 or len(new) > 480 or not 0.5 <= len(new) / len(old) <= 2.0:
            continue
        if _refinement_span_contract(
            source, previous, proposed, source_segment_id, current_span, old, new,
        ):
            continue
        return old, new, {
            "original_span": current_span, "resulting_span": resulting_span,
            "effective_original_span": old, "effective_resulting_span": new,
            "left_context_chars": left, "right_context_chars": right,
            "paragraph_index": paragraph,
            "before_sha256": hashlib.sha256(previous.encode("utf-8")).hexdigest(),
            "candidate_sha256": hashlib.sha256(proposed.encode("utf-8")).hexdigest(),
            "source_paragraph_sha256": hashlib.sha256(source_parts[paragraph].encode("utf-8")).hexdigest(),
            "proof": "single_deletion_with_identical_unchanged_paragraph_context",
        }
    return None


def _salvage_local_refinement_edits(
    *,
    source: str,
    previous: str,
    proposed: str,
    issue_details: list[dict[str, Any]],
    issue_decisions: list[dict[str, Any]],
    integrity_gate: PostEditIntegrityGate,
    protected_terms: list[str],
    protect_inline_english: bool,
    allowed_inline_originals: list[str],
    source_metadata: dict[str, Any] | None = None,
    reviewed_matches: list[dict[str, Any]] | None = None,
) -> tuple[str, list[dict[str, Any]], dict[str, Any]]:
    """Recover only unique, local refiner edits that independently pass integrity."""
    issues = {
        str(issue.get("issue_id", "")).strip(): issue
        for issue in issue_details
        if str(issue.get("issue_id", "")).strip()
    }
    current = previous
    enriched: list[dict[str, Any]] = []
    attempts: list[dict[str, Any]] = []
    committed = 0
    comparison_proposed = apply_safe_persian_orthography(proposed)[0]

    equivalent_to: dict[str, str] = {}
    sentence_terminal_count = _sentence_terminal_count

    prepared: list[dict[str, Any]] = []
    paragraph_groups: dict[int, list[dict[str, Any]]] = {}
    for order, raw in enumerate(issue_decisions):
        decision = dict(raw)
        issue_id = str(decision.get("issue_id", "")).strip()
        choice = str(decision.get("decision", "")).strip().lower()
        current_span = str(
            decision.get("original_span")
            or issues.get(issue_id, {}).get("current_persian_quote", "")
        ).strip()
        source_quote = str(
            issues.get(issue_id, {}).get("source_quote", "")
        ).strip()
        source_segment_id = str(
            issues.get(issue_id, {}).get("source_segment_id", "")
        ).strip()
        resulting_span = apply_safe_persian_orthography(
            str(decision.get("resulting_span", "")).strip()
        )[0]
        contract_resulting_span = resulting_span
        contextual_contraction = None
        surface_only = bool(
            current_span != resulting_span
            and re.sub(r"[\s\u200c]+", "", current_span)
            == re.sub(r"[\s\u200c]+", "", resulting_span)
            and str(issues.get(issue_id, {}).get("category", "")).casefold()
            in {"typography", "orthography", "fluency", "readability", "register"}
            and _OBJECTIVE_SURFACE_RATIONALE_RE.search(
                str(issues.get(issue_id, {}).get("rationale", ""))
            )
        )
        reason = ""
        if choice not in {"accepted", "partially_applied"}:
            reason = "refiner_rejected"
        elif not current_span or not resulting_span:
            reason = "missing_local_span"
        elif (
            normalize_for_match(current_span) == normalize_for_match(resulting_span)
            and not surface_only
        ):
            reason = "no_textual_change"
        scoped = _paragraph_scoped_span_start(
            previous, source_segment_id, current_span
        ) if current_span else None
        if not reason:
            if scoped is None:
                reason = "current_span_not_unique_in_source_paragraph"
            elif resulting_span not in comparison_proposed:
                reason = "resulting_span_not_in_candidate"
            elif "\n\n" in current_span or "\n\n" in resulting_span:
                reason = "paragraph_boundary_edit"
        if not reason:
            reason = _refinement_span_contract(
                source, previous, comparison_proposed, source_segment_id,
                str(issues.get(issue_id, {}).get("current_persian_quote", "")).strip(),
                str(decision.get("original_span", "")).strip(), contract_resulting_span,
            )
        if not reason:
            if (
                len(current_span) > 320
                or len(resulting_span) > 480
                or not 0.5 <= len(resulting_span) / max(1, len(current_span)) <= 2.0
            ):
                minimal = _minimal_unique_local_edit(
                    previous=previous,
                    proposed=comparison_proposed,
                    source_segment_id=source_segment_id,
                    current_span=current_span,
                    resulting_span=resulting_span,
                )
                if minimal is None:
                    contextual = _contextual_local_contraction(
                        source=source, previous=previous, proposed=comparison_proposed,
                        source_segment_id=source_segment_id, source_quote=source_quote,
                        current_span=current_span, resulting_span=resulting_span,
                        category=str(issues.get(issue_id, {}).get("category", "")),
                    )
                    if contextual is not None:
                        current_span, resulting_span, contextual_contraction = contextual
                        minimal = (current_span, resulting_span)
                if minimal is None:
                    reason = (
                        "edit_not_local"
                        if len(current_span) > 320 or len(resulting_span) > 480
                        else "local_size_ratio_out_of_bounds"
                    )
                else:
                    current_span, resulting_span = minimal
                    scoped = _paragraph_scoped_span_start(
                        previous, source_segment_id, current_span
                    )
        item = {
            "order": order,
            "decision": decision,
            "issue_id": issue_id,
            "choice": choice,
            "current_span": current_span,
            "source_quote": source_quote,
            "source_segment_id": source_segment_id,
            "resulting_span": resulting_span,
            "proposed_resulting_span": resulting_span,
            "boundary_deduplication": None,
            "reason": reason,
            "integrity": None,
            "committed": False,
            "contextual_contraction": contextual_contraction,
            "span_start": scoped[0] if scoped is not None else None,
            "paragraph": scoped[1] if scoped is not None else None,
        }
        prepared.append(item)

    # Padding must not acquire veto authority over another otherwise valid edit.
    eligible = [item for item in prepared if not item["reason"]]
    for item in eligible:
        if not item["contextual_contraction"]:
            continue
        start, end = int(item["span_start"]), int(item["span_start"]) + len(item["current_span"])
        for other in eligible:
            if other is item or (
                other["span_start"] == start and other["current_span"] == item["current_span"]
                and other["resulting_span"] == item["resulting_span"]
            ):
                continue
            other_start = int(other["span_start"])
            if start < other_start + len(other["current_span"]) and other_start < end:
                item["reason"] = "contextual_contraction_overlaps_edit"
                break
    spans: dict[str, tuple[int, int]] = {}
    seen_edits: dict[tuple[int, int, str], str] = {}
    for item in prepared:
        if item["reason"]:
            continue
        start = int(item["span_start"])
        end = start + len(item["current_span"])
        fingerprint = (start, end, str(item["resulting_span"]))
        issue_id = str(item["issue_id"])
        if fingerprint in seen_edits:
            equivalent_to[issue_id] = seen_edits[fingerprint]
            item["reason"] = "equivalent_duplicate_issue"
        else:
            spans[issue_id] = (start, end)
            seen_edits[fingerprint] = issue_id
    overlapping_ids: set[str] = set()
    ordered_spans = sorted(spans.items(), key=lambda value: value[1])
    for position, (issue_id, (start, end)) in enumerate(ordered_spans):
        for other_id, (other_start, other_end) in ordered_spans[position + 1:]:
            if other_start >= end:
                break
            if start < other_end:
                overlapping_ids.update({issue_id, other_id})
    for item in prepared:
        if not item["reason"] and item["issue_id"] in overlapping_ids:
            item["reason"] = "overlapping_local_span"
        if not item["reason"]:
            paragraph_groups.setdefault(int(item["paragraph"]), []).append(item)

    prepared_by_id = {
        str(item["issue_id"]): item for item in prepared
    }

    # Admit non-overlapping edits monotonically. Every retained step is checked
    # against the already accepted candidate, so one bad correction cannot
    # discard an independent good correction in the same paragraph.
    for paragraph in sorted(paragraph_groups):
        group = paragraph_groups[paragraph]
        coherent_candidate = current
        coherent_reason = ""
        coherent_applied: dict[str, tuple[str, dict[str, Any] | None]] = {}
        for item in sorted(group, key=lambda value: int(value["order"])):
            current_span = str(item["current_span"])
            scoped = _paragraph_scoped_span_start(
                coherent_candidate,
                str(item["source_segment_id"]),
                current_span,
            )
            if scoped is None:
                coherent_reason = "group_span_not_unique"
                break
            (
                coherent_candidate,
                applied_span,
                boundary_deduplication,
            ) = _replace_local_span_with_boundary_guard(
                source,
                coherent_candidate,
                current_span,
                str(item["proposed_resulting_span"]),
                span_start=scoped[0],
            )
            coherent_applied[str(item["issue_id"])] = (
                applied_span,
                boundary_deduplication,
            )
        coherent_integrity_payload: dict[str, Any] | None = None
        if not coherent_reason:
            if newly_source_unjustified_repeated_adjacent_spans(
                source, current, coherent_candidate
            ):
                coherent_reason = "new_adjacent_phrase_repetition"
            elif newly_source_unjustified_repeated_governed_spans(
                source, current, coherent_candidate
            ):
                coherent_reason = "new_governed_phrase_repetition"
            elif sentence_terminal_count(coherent_candidate) < sentence_terminal_count(current):
                coherent_reason = "sentence_boundary_removed"
            elif _introduced_structure_conflicts(
                source, current, coherent_candidate
            ):
                coherent_reason = "new_source_structure_conflict"
            elif any(
                _finite_predicate_evidence_count(str(item["current_span"])) > 0
                and _finite_predicate_evidence_count(
                    coherent_applied.get(
                        str(item["issue_id"]),
                        (str(item["resulting_span"]), None),
                    )[0]
                ) == 0
                for item in group
            ):
                coherent_reason = "local_predicate_evidence_removed"
        if not coherent_reason:
            coherent_term_admission = _reviewed_term_candidate_admission(
                source, current, coherent_candidate, source_metadata or {}, reviewed_matches or [],
            )
            for item in group:
                item["coherent_term_admission"] = coherent_term_admission
            if not coherent_term_admission["accepted"]:
                coherent_reason = "scoped_mandatory_term_regression"
        if not coherent_reason:
            coherent_integrity = integrity_gate.evaluate(
                source,
                coherent_candidate,
                previous=current,
                stage="refinement_local_salvage",
                protected_terms=protected_terms,
                protect_inline_english=protect_inline_english,
                allowed_inline_originals=allowed_inline_originals,
            )
            coherent_integrity_payload = coherent_integrity.to_dict()
            if not coherent_integrity.accepted:
                coherent_reason = "local_integrity_rejected"
        if not coherent_reason:
            for item in group:
                applied_span, boundary_deduplication = coherent_applied.get(
                    str(item["issue_id"]),
                    (str(item["resulting_span"]), None),
                )
                item["resulting_span"] = applied_span
                item["boundary_deduplication"] = boundary_deduplication
                item["integrity"] = coherent_integrity_payload
                item["reason"] = "coherent_local_edits_committed"
                item["committed"] = True
            current = coherent_candidate
            committed += len(group)
            continue

        # If the complete coherent set fails, isolate the bad edit while
        # retaining each independently valid correction in issue order.
        for item in sorted(group, key=lambda value: int(value["order"])):
            candidate = current
            failed_reason = ""
            current_span = str(item["current_span"])
            scoped = _paragraph_scoped_span_start(
                candidate,
                str(item["source_segment_id"]),
                current_span,
            )
            if scoped is None:
                failed_reason = "group_span_not_unique"
            else:
                (
                    candidate,
                    applied_span,
                    boundary_deduplication,
                ) = _replace_local_span_with_boundary_guard(
                    source,
                    candidate,
                    current_span,
                    str(item["proposed_resulting_span"]),
                    span_start=scoped[0],
                )
                item["resulting_span"] = applied_span
                item["boundary_deduplication"] = boundary_deduplication
            integrity_payload: dict[str, Any] | None = None
            if not failed_reason:
                repeated_spans = newly_source_unjustified_repeated_adjacent_spans(
                    source, current, candidate
                )
                if repeated_spans:
                    simple_words_only = all(
                        int(span.get("word_count", 0)) == 1
                        and "\u200c" not in str(span.get("phrase", ""))
                        for span in repeated_spans
                    )
                    failed_reason = (
                        "new_adjacent_word_repetition"
                        if simple_words_only
                        else "new_adjacent_phrase_repetition"
                    )
                    integrity_payload = {"repeated_spans": repeated_spans}
                elif repeated_governed := (
                    newly_source_unjustified_repeated_governed_spans(
                        source, current, candidate
                    )
                ):
                    failed_reason = "new_governed_phrase_repetition"
                    integrity_payload = {
                        "repeated_governed_spans": repeated_governed,
                    }
                elif sentence_terminal_count(candidate) < sentence_terminal_count(current):
                    failed_reason = "sentence_boundary_removed"
                    integrity_payload = {
                        "before_sentence_terminals": sentence_terminal_count(current),
                        "after_sentence_terminals": sentence_terminal_count(candidate),
                    }
                elif structure_conflicts := _introduced_structure_conflicts(
                    source, current, candidate
                ):
                    failed_reason = "new_source_structure_conflict"
                    integrity_payload = {"structure_conflicts": structure_conflicts}
                elif (
                    _finite_predicate_evidence_count(current_span) > 0
                    and _finite_predicate_evidence_count(
                        str(item["resulting_span"])
                    ) == 0
                ):
                    failed_reason = "local_predicate_evidence_removed"
                    integrity_payload = {
                        "predicate_regressions": [{
                            "issue_id": str(item["issue_id"]),
                            "source_quote": str(item["source_quote"]),
                            "before": _finite_predicate_evidence_count(current_span),
                            "after": 0,
                        }],
                    }
            if not failed_reason:
                term_admission = _reviewed_term_candidate_admission(
                    source, current, candidate, source_metadata or {}, reviewed_matches or [],
                )
                item["term_admission"] = term_admission
                if not term_admission["accepted"]:
                    failed_reason = "scoped_mandatory_term_regression"
            if not failed_reason:
                integrity = integrity_gate.evaluate(
                    source,
                    candidate,
                    previous=current,
                    stage="refinement_local_salvage",
                    protected_terms=protected_terms,
                    protect_inline_english=protect_inline_english,
                    allowed_inline_originals=allowed_inline_originals,
                )
                integrity_payload = integrity.to_dict()
                if not integrity.accepted:
                    failed_reason = "local_integrity_rejected"
            item["integrity"] = integrity_payload
            item["reason"] = failed_reason or "local_edit_committed"
            item["committed"] = not failed_reason
            if not failed_reason:
                current = candidate
                committed += 1

    for item in sorted(prepared, key=lambda value: int(value["order"])):
        duplicate_of = equivalent_to.get(str(item["issue_id"]))
        if duplicate_of:
            canonical = prepared_by_id.get(duplicate_of, {})
            if bool(canonical.get("committed")):
                item["committed"] = True
                item["reason"] = "equivalent_duplicate_satisfied"
                item["resulting_span"] = canonical.get(
                    "resulting_span", item["resulting_span"]
                )
        decision = dict(cast(dict[str, Any], item["decision"]))
        was_committed = bool(item["committed"])
        integrity_payload = cast(
            dict[str, Any] | None, item["integrity"]
        )
        reason = str(item["reason"])
        contextual = item["contextual_contraction"]
        decision.update({
            "raw_resulting_span": decision.get("resulting_span", ""),
            "resulting_span": (
                contextual["resulting_span"]
                if contextual and item["boundary_deduplication"] is None
                else item["resulting_span"]
            ),
            "effective_resulting_span": item["resulting_span"],
            "boundary_deduplication": item["boundary_deduplication"],
            "commit_status": "committed_local" if was_committed else "not_committed",
            "integrity_status": (
                "accepted" if was_committed
                else "rejected" if integrity_payload is not None
                else "not_applicable"
            ),
            "commit_reason": reason,
            "equivalent_to_issue_id": duplicate_of,
            "term_admission": item.get("term_admission"),
            "coherent_term_admission": item.get("coherent_term_admission"),
            "contextual_contraction": item["contextual_contraction"],
        })
        enriched.append(decision)
        attempts.append({
            "issue_id": item["issue_id"],
            "decision": item["choice"],
            "committed": was_committed,
            "reason": reason,
            "source_quote": item["source_quote"],
            "current_span": item["current_span"],
            "resulting_span": item["resulting_span"],
            "boundary_deduplication": item["boundary_deduplication"],
            "before_chars": len(str(item["current_span"])),
            "after_chars": len(str(item["resulting_span"])),
            "integrity": integrity_payload,
            "term_admission": item.get("term_admission"),
            "coherent_term_admission": item.get("coherent_term_admission"),
            "contextual_contraction": item["contextual_contraction"],
        })

    return current, enriched, {
        "attempted_count": len(attempts),
        "committed_count": committed,
        "attempts": attempts,
    }


def _critique_candidate_rank(critique: Any) -> tuple[float, float, float, float]:
    scores = [
        float(getattr(critique, name, 0.0))
        for name in ("accuracy", "fluency", "terminology", "register")
    ]
    blocking = len(_blocking_critique_issues(critique))
    return (
        -float(blocking),
        float(getattr(critique, "average", 0.0)),
        min(scores) if scores else 0.0,
        float(getattr(critique, "accuracy", 0.0)),
    )


_SOURCE_FIDELITY_CATEGORIES = frozenset({
    "accuracy",
    "addition",
    "citation",
    "name",
    "number",
    "omission",
    "terminology",
})


def _grounded_source_fidelity_issues(
    critique: Any,
    *,
    minimum_confidence: float = 0.70,
) -> list[dict[str, Any]]:
    """Return serious source-grounded findings that cannot teach final wording."""
    findings: list[dict[str, Any]] = []
    details = (
        critique.get("issue_details", [])
        if isinstance(critique, dict)
        else getattr(critique, "issue_details", [])
    )
    for detail in list(details or []):
        if not isinstance(detail, dict):
            continue
        severity = str(detail.get("severity", "")).strip().casefold()
        category = str(detail.get("category", "")).strip().casefold()
        try:
            confidence = float(detail.get("confidence", 0.0) or 0.0)
        except (TypeError, ValueError):
            confidence = 0.0
        if (
            severity in {"critical", "major"}
            and category in _SOURCE_FIDELITY_CATEGORIES
            and confidence >= minimum_confidence
            and str(detail.get("source_quote", "")).strip()
            and str(detail.get("current_persian_quote", "")).strip()
        ):
            findings.append(detail)
    return findings


def _source_obligation_identity(detail: dict[str, Any]) -> tuple[str, str]:
    """Identify one source obligation independently of its current target wording."""
    return (
        str(detail.get("source_segment_id", "")).strip().casefold(),
        normalize_for_match(str(detail.get("source_quote", ""))),
    )


def _best_source_faithful_version(
    evaluated_versions: list[tuple[str, Any]],
    *,
    source: str = "",
) -> tuple[int, str, Any] | None:
    """Choose an earlier integrity-valid version with source fidelity first.

    This is used only after the current candidate has a grounded serious source
    defect.  Earlier order wins an exact tie so repeated refinement cannot drift
    away from an equally scored complete translation.
    """
    if not evaluated_versions:
        return None

    def rank(item: tuple[int, tuple[str, Any]]) -> tuple[float, ...]:
        index, (text, critique) = item
        scores = [
            float(getattr(critique, name, 0.0) or 0.0)
            for name in ("accuracy", "terminology", "fluency", "register")
        ]
        return (
            -float(len(_actionable_structure_findings(source, text))),
            -float(len(_grounded_source_fidelity_issues(critique))),
            -float(len(_blocking_critique_issues(critique))),
            -float(len(_grounded_objective_language_issues(critique))),
            scores[0],
            scores[1],
            scores[2],
            scores[3],
            min(scores),
            float(getattr(critique, "average", 0.0) or 0.0),
            -float(index),
        )

    index, (text, critique) = max(enumerate(evaluated_versions), key=rank)
    return index, text, critique


def _critique_passes_quality_gate(critique: Any, threshold: float) -> bool:
    """Pass when no validated issue justifies another bounded refinement."""
    return bool(
        getattr(critique, "valid", True)
        and not _critique_requires_refinement(critique, threshold)
    )


_HIGH_CONFIDENCE_MINOR_CATEGORIES = frozenset({
    "accuracy",
    "omission",
    "terminology",
})
_HIGH_CONFIDENCE_MINOR_THRESHOLD = 0.85
_STRUCTURAL_FLUENCY_MINOR_THRESHOLD = 0.70
_OBJECTIVE_FLUENCY_MINOR_THRESHOLD = 0.60
_OBJECTIVE_FLUENCY_RATIONALE_RE = re.compile(
    r"\b(?:agreement|ambig(?:uity|uous)|attachment|broken grammar|calque|dependency|"
    r"fragment|modifier stack|nominali[sz]ation|parallelism|participle|referent|"
    r"incomplete (?:clause|coordination|sentence)|missing (?:predicate|verb)|"
    r"duplicate|malformed|orthograph(?:y|ic)|predicate|punctuation|"
    r"repetiti(?:on|ve)|redundan(?:cy|t)|source order|spacing|syntax|"
    r"typograph(?:y|ic)|ungrammatical|word order|zwnj)\b",
    re.IGNORECASE,
)
_OBJECTIVE_GRAMMAR_RATIONALE_RE = re.compile(
    r"\b(?:agreement|attachment|broken grammar|calque|dependency|fragment|governor|"
    r"head(?:-| )complement|modifier stack|parenthetical scope|participle|referent|"
    r"scope|subordinate clause|relative clause|"
    r"incomplete (?:clause|coordination|sentence)|"
    r"missing (?:predicate|verb)|malformed (?:grammar|participle|spacing|syntax|zwnj)|"
    r"predicate|spacing|syntax|ungrammatical|word order|zwnj)\b",
    re.IGNORECASE,
)
_OBJECTIVE_SURFACE_RATIONALE_RE = re.compile(
    r"\b(?:malformed|orthograph(?:y|ic)|punctuation|spacing|"
    r"typograph(?:y|ic)|zwnj)\b",
    re.IGNORECASE,
)
_DISQUALIFYING_RELIABILITY_REASONS = frozenset({
    "unresolved_qa_review",
    "invalid_final_critique",
    "blocking_critique_issue",
    "semantic_dimension_below_memory_floor",
    "persian_prose_dimension_below_memory_floor",
    "objective_final_language_artifact",
    "unresolved_grounded_quality_issue",
    "final_quality_authority_withheld",
})
_ADVISORY_RELIABILITY_REASONS = frozenset({
    "final_critique_below_configured_threshold",
    "deferred_mqm_advice",
})


def _high_confidence_semantic_minor_issues(critique: Any) -> list[dict[str, Any]]:
    """Return grounded minor semantic concerns worth one bounded review pass."""
    routed: list[dict[str, Any]] = []
    for detail in list(getattr(critique, "issue_details", []) or []):
        severity = str(detail.get("severity", "")).strip().lower()
        category = str(detail.get("category", "")).strip().lower()
        try:
            confidence = float(detail.get("confidence", 0.0))
        except (TypeError, ValueError):
            confidence = 0.0
        source_quote = str(detail.get("source_quote", "")).strip()
        current = " ".join(
            str(detail.get("current_persian_quote", "")).split()
        )
        suggested = " ".join(
            str(detail.get("suggested_correction", "")).split()
        )
        if (
            severity == "minor"
            and category in _HIGH_CONFIDENCE_MINOR_CATEGORIES
            and confidence >= _HIGH_CONFIDENCE_MINOR_THRESHOLD
            and source_quote
            and current
            and suggested
            and current != suggested
        ):
            routed.append(detail)
    return routed


def _unresolved_grounded_memory_issues(critique: Any) -> list[dict[str, Any]]:
    """Keep unresolved, exact-span quality advice out of durable memories."""
    findings = list(_grounded_source_fidelity_issues(critique))
    seen = {str(item.get("issue_id", "")) for item in findings}
    details = (
        critique.get("issue_details", [])
        if isinstance(critique, dict)
        else getattr(critique, "issue_details", [])
    )
    for detail in list(details or []):
        if not isinstance(detail, dict):
            continue
        issue_id = str(detail.get("issue_id", ""))
        if issue_id in seen:
            continue
        severity = str(detail.get("severity", "")).strip().casefold()
        category = str(detail.get("category", "")).strip().casefold()
        try:
            confidence = float(detail.get("confidence", 0.0) or 0.0)
        except (TypeError, ValueError):
            confidence = 0.0
        source_quote = str(detail.get("source_quote", "")).strip()
        current = normalize_for_match(
            str(detail.get("current_persian_quote", ""))
        )
        suggested = normalize_for_match(
            str(detail.get("suggested_correction", ""))
        )
        semantic_minor = bool(
            severity == "minor"
            and category in _SOURCE_FIDELITY_CATEGORIES
            and confidence >= 0.60
            and source_quote
            and current
            and suggested
            and current != suggested
        )
        evidence = " ".join(
            str(detail.get(field, ""))
            for field in ("rationale", "explanation", "error_type")
        )
        objective_prose_minor = bool(
            severity == "minor"
            and category in {"fluency", "register"}
            and confidence >= 0.70
            and _OBJECTIVE_FLUENCY_RATIONALE_RE.search(evidence)
        )
        objective_prose_major = bool(
            severity in {"critical", "major"}
            and category in {"fluency", "readability", "register", "typography"}
            and confidence >= 0.60
            and _OBJECTIVE_FLUENCY_RATIONALE_RE.search(evidence)
        )
        if (
            (semantic_minor or objective_prose_minor or objective_prose_major)
            and (source_quote or category == "readability")
            and current
            and suggested
            and current != suggested
        ):
            findings.append(detail)
            seen.add(issue_id)
    return findings


def _canonical_final_quality_record(
    db: Any,
    job_id: str,
    chunk_index: int,
    candidate_text: str = "",
) -> dict[str, Any]:
    """Reconcile final critique, refiner veto, repair, and review authority.

    Continuity memory is always retained by its own trust policy. This record
    controls only durable wording and active style authority, so the same final
    evidence cannot be accepted by one layer and rejected by another.
    """
    events = db.get_chunk_events(job_id, chunk_index)
    last_start = 0
    for index, event in enumerate(events):
        if event.get("event_type") == "chunk_started":
            last_start = index
    current_events = events[last_start:]
    all_critique_events = [
        (index, event.get("payload", {}) or {})
        for index, event in enumerate(current_events)
        if event.get("event_type") == "critique_completed"
    ]
    candidate_hash = (
        _candidate_text_hash(candidate_text) if candidate_text else ""
    )
    critique_events = [
        (index, payload)
        for index, payload in all_critique_events
        if not candidate_hash
        or str(payload.get("candidate_target_hash", "")) == candidate_hash
    ]
    latest_index, latest = critique_events[-1] if critique_events else (-1, {})
    candidate_match = bool(
        not candidate_hash
        or not all_critique_events
        or (
            critique_events
            and str(latest.get("candidate_target_hash", "")) == candidate_hash
        )
    )

    resolved_source_ids: set[str] = set()
    resolved_objective_ids: set[str] = set()
    for event_index, event in enumerate(current_events):
        if event.get("event_type") != "targeted_language_repair":
            continue
        # A later exact critique supersedes a repair's optimistic disposition.
        # If the issue is still reported for the retained candidate, it remains
        # unresolved regardless of a provider-reused issue id.
        if event_index <= latest_index:
            continue
        payload = event.get("payload", {}) or {}
        resolved_source_ids.update(
            str(value).strip()
            for value in list(payload.get("resolved_source_issue_ids", []) or [])
            if str(value).strip()
        )
        resolved_objective_ids.update(
            str(value).strip()
            for value in list(
                payload.get("resolved_objective_issue_ids", []) or []
            )
            if str(value).strip()
        )

    issue_fingerprints_by_id: dict[str, str] = {}
    rejected_decisions_by_fingerprint: dict[str, dict[str, Any]] = {}
    for event in current_events:
        payload = event.get("payload", {}) or {}
        if event.get("event_type") == "critique_completed":
            for detail in list(payload.get("issue_details", []) or []):
                if not isinstance(detail, dict):
                    continue
                issue_id = str(detail.get("issue_id", "")).strip()
                fingerprint = str(
                    detail.get("issue_fingerprint")
                    or _quality_issue_fingerprint(detail)
                ).strip()
                if issue_id and fingerprint:
                    issue_fingerprints_by_id[issue_id] = fingerprint
            continue
        if event.get("event_type") != "refinement_completed":
            continue
        for decision in list(payload.get("issue_decisions", []) or []):
            if not isinstance(decision, dict):
                continue
            issue_id = str(decision.get("issue_id", "")).strip()
            if str(decision.get("decision", "")).strip().casefold() != "rejected":
                continue
            fingerprint = issue_fingerprints_by_id.get(issue_id, "")
            if fingerprint:
                rejected_decisions_by_fingerprint[fingerprint] = decision

    later_decisions: dict[str, dict[str, Any]] = {}
    for event in current_events[latest_index + 1:]:
        if event.get("event_type") != "refinement_completed":
            continue
        for decision in list(
            (event.get("payload", {}) or {}).get("issue_decisions", []) or []
        ):
            if isinstance(decision, dict) and str(decision.get("issue_id", "")).strip():
                later_decisions[str(decision["issue_id"]).strip()] = decision

    unresolved_candidates = {
        str(item.get("issue_id", "")).strip(): item
        for item in _unresolved_grounded_memory_issues(latest)
        if str(item.get("issue_id", "")).strip()
    }
    issue_records: list[dict[str, Any]] = []
    unresolved_ids: list[str] = []
    for detail_index, detail in enumerate(
        list(latest.get("issue_details", []) or [])
    ):
        if not isinstance(detail, dict):
            continue
        issue_id = str(detail.get("issue_id", "")).strip()
        decision = later_decisions.get(issue_id, {})
        fingerprint = str(
            detail.get("issue_fingerprint")
            or _quality_issue_fingerprint(detail)
        ).strip()
        if not decision and fingerprint:
            decision = rejected_decisions_by_fingerprint.get(fingerprint, {})
        disposition = str(decision.get("decision", "")).strip().casefold()
        commit_status = str(decision.get("commit_status", "")).strip()
        if issue_id and issue_id in resolved_source_ids:
            status = "resolved_by_source_validated_repair"
        elif issue_id and issue_id in resolved_objective_ids:
            status = "resolved_by_strict_language_repair"
        elif disposition == "rejected":
            status = "rejected_by_source_aware_refiner"
        elif (
            disposition in {"accepted", "partially_applied"}
            and commit_status.startswith("committed")
        ):
            status = "resolved_by_committed_refinement"
        elif issue_id and issue_id in unresolved_candidates:
            status = "unresolved_grounded"
            unresolved_ids.append(issue_id)
        elif str(detail.get("severity", "")).strip().casefold() in {
            "critical", "major",
        }:
            status = "unresolved_serious"
            unresolved_ids.append(issue_id or f"unidentified:{detail_index}")
        else:
            status = "advisory_only"
        issue_records.append({
            "issue_id": issue_id or None,
            "issue_fingerprint": fingerprint or None,
            "category": detail.get("category"),
            "severity": detail.get("severity"),
            "confidence": detail.get("confidence"),
            "source_segment_id": detail.get("source_segment_id"),
            "source_paragraph_index": (
                int(match.group("paragraph")) - 1
                if (
                    match := re.fullmatch(
                        r"p(?P<paragraph>\d+):s\d+",
                        str(detail.get("source_segment_id", "")).strip(),
                        re.IGNORECASE,
                    )
                ) else None
            ),
            "status": status,
        })

    unresolved_blocking_ids = [
        str(record.get("issue_id") or "")
        for record in issue_records
        if str(record["status"]).startswith("unresolved_")
        and (
            (
                str(record.get("severity", "")).strip().casefold() == "critical"
                and str(record.get("category", "")).strip().casefold()
                in {"accuracy", "omission", "number", "citation", "name"}
            )
            or (
                str(record.get("severity", "")).strip().casefold() == "major"
                and str(record.get("category", "")).strip().casefold()
                in _SOURCE_FIDELITY_CATEGORIES
            )
        )
    ]
    blocking_count = (
        len(unresolved_blocking_ids)
        if issue_records
        else int(latest.get("blocking_issue_count", 0) or 0)
    )
    valid = bool(latest.get("valid", True)) if critique_events else True
    review_required = _chunk_needs_review(db, job_id, chunk_index)
    unresolved_language_events = [
        event for event in current_events
        if event.get("event_type") == "language_quality_review"
    ]
    durable_authority = bool(
        valid
        and candidate_match
        and not blocking_count
        and not unresolved_ids
        and not unresolved_language_events
        and not review_required
    )
    status_counts = Counter(record["status"] for record in issue_records)
    return {
        "policy_version": 2,
        "critique_present": bool(all_critique_events),
        "candidate_matched_critique_present": bool(critique_events),
        "candidate_target_hash": candidate_hash or None,
        "critique_candidate_match": candidate_match,
        "critique_valid": valid,
        "blocking_issue_count": blocking_count,
        "unresolved_blocking_issue_ids": unresolved_blocking_ids,
        "review_required": review_required,
        "unresolved_language_event_count": len(unresolved_language_events),
        "durable_authority": durable_authority,
        "unresolved_grounded_issue_ids": list(dict.fromkeys(unresolved_ids)),
        "resolved_source_issue_ids": sorted(resolved_source_ids),
        "resolved_objective_issue_ids": sorted(resolved_objective_ids),
        "issue_status_counts": dict(status_counts),
        "issues": issue_records,
        "policy": (
            "One reconciled final record controls reliable retrieval and active "
            "style authority. Refiner-rejected advice remains rejected; unresolved "
            "grounded defects retain continuity only as advisory evidence."
        ),
    }


def _high_confidence_structural_fluency_minor_issues(
    critique: Any,
) -> list[dict[str, Any]]:
    """Route long, grounded sentence-level fluency defects for one review pass."""
    routed: list[dict[str, Any]] = []
    for detail in list(getattr(critique, "issue_details", []) or []):
        if (
            str(detail.get("severity", "")).strip().lower() != "minor"
            or str(detail.get("category", "")).strip().lower() != "fluency"
        ):
            continue
        try:
            confidence = float(detail.get("confidence", 0.0))
        except (TypeError, ValueError):
            confidence = 0.0
        source_quote = " ".join(str(detail.get("source_quote", "")).split())
        current = " ".join(
            str(detail.get("current_persian_quote", "")).split()
        )
        suggested = " ".join(
            str(detail.get("suggested_correction", "")).split()
        )
        evidence = " ".join(
            str(detail.get(field, ""))
            for field in ("issue_id", "rationale", "explanation", "error_type")
        )
        source_words = re.findall(r"[A-Za-z][A-Za-z'\u2019-]*", source_quote)
        current_words = re.findall(r"[\u0600-\u06ff]+", current)
        suggested_words = re.findall(r"[\u0600-\u06ff]+", suggested)
        ratio = len(suggested) / max(1, len(current))
        long_structural_defect = bool(
            confidence >= _STRUCTURAL_FLUENCY_MINOR_THRESHOLD
            and len(source_words) >= 12
            and len(current_words) >= 8
            and len(suggested_words) >= 8
            and 0.75 <= ratio <= 1.5
        )
        grounded_objective_defect = bool(
            confidence >= _OBJECTIVE_FLUENCY_MINOR_THRESHOLD
            and source_quote
            and current
            and suggested
            and len(re.findall(r"[A-Za-z][A-Za-z'\u2019-]*", source_quote)) >= 3
            and len(re.findall(r"[\u0600-\u06ff]+", current)) >= 2
            and len(re.findall(r"[\u0600-\u06ff]+", suggested)) >= 2
            and 0.65 <= ratio <= 1.6
            and _OBJECTIVE_FLUENCY_RATIONALE_RE.search(evidence)
        )
        if (
            (long_structural_defect or grounded_objective_defect)
            and normalize_for_match(current) != normalize_for_match(suggested)
        ):
            routed.append(detail)
    return routed


def _high_confidence_minor_issues(critique: Any) -> list[dict[str, Any]]:
    routed = _high_confidence_semantic_minor_issues(critique)
    seen = {str(item.get("issue_id", "")) for item in routed}
    for detail in _high_confidence_structural_fluency_minor_issues(critique):
        issue_id = str(detail.get("issue_id", ""))
        if issue_id not in seen:
            routed.append(detail)
            seen.add(issue_id)
    return routed


def _critique_requires_refinement(critique: Any, threshold: float) -> bool:
    """Apply Q3 severity routing while preserving legacy score-only critiques."""
    if not getattr(critique, "valid", True):
        return False
    if _blocking_critique_issues(critique):
        return True
    details = list(getattr(critique, "issue_details", []) or [])
    if not details:
        return bool(getattr(critique, "issues", []) or []) and not critique.passes_threshold(
            threshold
        )
    has_promoted_readability_issue = any(
        (
            str(detail.get("category", "")).strip().casefold() == "readability"
            or (detail.get("readability_advisory", {}) or {}).get("routing_eligible") is True
        )
        and str(
            (detail.get("readability_advisory", {}) or {}).get("authority", "")
        ).strip().casefold() == "target_only_advisory"
        for detail in details
        if isinstance(detail, dict)
    )
    has_substantive_nonblocking = any(
        str(detail.get("severity", "")).strip().lower() in {"critical", "major"}
        for detail in details
    )
    return bool(
        has_promoted_readability_issue
        or _high_confidence_minor_issues(critique)
        or (
            has_substantive_nonblocking
            and not critique.passes_threshold(threshold)
        )
    )


def _quality_issue_fingerprint(detail: dict[str, Any]) -> str:
    """Identify grounded advice independently of provider-generated issue IDs."""
    material = "\0".join(
        normalize_for_match(str(detail.get(key, "")))
        for key in (
            "source_segment_id", "category", "source_quote",
            "current_persian_quote",
        )
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


def _post_rollback_review_evidence(
    critique: Any, threshold: float, iteration: int, candidate: str,
    review_required: bool, review_details: list[str],
) -> dict[str, Any]:
    """Persist merged retained-text evidence without rewriting the source call."""
    details = list(review_details)
    merged = None
    if critique is not None:
        merged = _critique_for_event(
            critique, threshold, iteration, candidate_text=candidate,
            candidate_stage="post_rollback_merged_validation",
        )
        if not getattr(critique, "valid", True) or _critique_requires_refinement(critique, threshold):
            review_required = True
            if "post_rollback_merged_review" not in details:
                details.append("post_rollback_merged_review")
    return dict(review_required=review_required, review_details=details,
                merged_source_review=merged, candidate_target_hash=_candidate_text_hash(candidate))


def _critique_for_event(
    critique: Any,
    threshold: float,
    iteration: int,
    *,
    candidate_text: str = "",
    candidate_stage: str = "",
) -> dict[str, Any]:
    blocking_issues = _blocking_critique_issues(critique)
    routed_minor_issues = _high_confidence_minor_issues(critique)
    candidate_hash = _candidate_text_hash(candidate_text) if candidate_text else ""
    return {
        "iteration": iteration,
        "candidate_target_hash": candidate_hash,
        "candidate_stage": candidate_stage or None,
        "valid": bool(getattr(critique, "valid", True)),
        "attempts": int(getattr(critique, "attempts", 1)),
        "validation_errors": list(getattr(critique, "validation_errors", []) or []),
        "threshold": threshold,
        "passes_average_threshold": bool(critique.passes_threshold(threshold)),
        "passes_threshold": not _critique_requires_refinement(critique, threshold),
        "force_refinement": _critique_requires_refinement(critique, threshold),
        "high_confidence_minor_refinement_count": len(routed_minor_issues),
        "high_confidence_minor_refinement_issue_ids": [
            detail.get("issue_id") for detail in routed_minor_issues
        ],
        "scores": {
            "accuracy": critique.accuracy,
            "fluency": critique.fluency,
            "terminology": critique.terminology,
            "register": critique.register,
            "average": critique.average,
        },
        "issue_count": len(critique.issues),
        "blocking_issue_count": len(blocking_issues),
        "blocking_issues": [_truncate_for_event(str(issue), 1000) for issue in blocking_issues],
        "coverage_complete": bool(
            getattr(critique, "coverage_complete", False)
        ),
        "coverage_checked_segment_ids": list(
            getattr(critique, "coverage_checked_segment_ids", []) or []
        ),
        "uncovered_source_segment_ids": list(
            getattr(critique, "uncovered_source_segment_ids", []) or []
        ),
        "issues": [_truncate_for_event(str(issue), 1000) for issue in critique.issues],
        "issue_details": [
            {
                **{
                    key: detail.get(key)
                    for key in (
                        "issue_id", "category", "severity", "confidence",
                        "source_segment_id", "source_quote",
                        "current_persian_quote", "suggested_correction",
                        "rationale", "risk_flags",
                        "suggestion_orthography_normalized",
                        "source_segment_id_corrected",
                        "readability_advisory", "readability_advisories",
                    )
                },
                "issue_fingerprint": _quality_issue_fingerprint(detail),
            }
            for detail in list(getattr(critique, "issue_details", []) or [])
        ],
        "raw_response_preview": _truncate_for_event(critique.raw_response, 3000),
        "diagnostic_evidence": (
            critique.diagnostic_evidence()
            if hasattr(critique, "diagnostic_evidence") else None
        ),
    }


def _inline_aliases_from_state(noun_state: Any) -> dict[str, list[str]]:
    """Read backward-compatible first-occurrence aliases from memory state."""
    if not isinstance(noun_state, dict):
        return {}
    aliases = noun_state.get("aliases", {})
    eligible = _inline_eligible_nouns_from_state(noun_state)
    if not isinstance(aliases, dict):
        return {}
    return {
        source: [str(value) for value in values if str(value).strip()]
        for source, values in aliases.items()
        if source in eligible and isinstance(values, list)
    }


def _adjacent_source_context(chunks: list[Chunk], index: int) -> str:
    """Return one bounded source neighbour on either side for Q3 review only."""
    parts: list[str] = []
    if index > 0:
        parts.append("Previous source:\n" + chunks[index - 1].text[-1800:])
    if index + 1 < len(chunks):
        parts.append("Next source:\n" + chunks[index + 1].text[:1800])
    return "\n\n".join(parts)


def _bounded_qa_context(chunk: Chunk, adjacent: str, memory: Any) -> str:
    """Build compact critic/refiner context without changing translation input."""
    parts = [
        f"Chapter: {chunk.chapter_title or '(untitled)'}",
        f"Section: {chunk.section_title or '(none)'}",
    ]
    if adjacent:
        parts.append(adjacent[:3600])
    for label, value, limit in (
        ("Style rules", getattr(memory, "style_profile", ""), 1200),
        ("Summary", getattr(memory, "bilingual_summary", ""), 1200),
        ("Relevant proper nouns", getattr(memory, "proper_nouns", ""), 1200),
        ("Relevant long-term memory", getattr(memory, "long_term", ""), 1200),
        ("Recent Persian context", getattr(memory, "short_term", ""), 900),
    ):
        text = str(value or "").strip()
        if text:
            parts.append(f"{label}:\n{text[:limit]}")
    return "\n\n".join(parts)


# Front matter (copyright page, contents, list of tables/abbreviations) yields
# publisher and address noise, not book terminology. In the audited run 44 of 83
# stored proper nouns came from it -- street names, printers, binderies, "ISBN",
# "hardback" -- none of which recur in the book, yet all of which were injected
# into every later translation prompt as established renderings.
_FRONT_MATTER_TITLES = frozenset({
    "contents",
    "table of contents",
    "tables",
    "list of tables",
    "figures",
    "list of figures",
    "abbreviations",
    "list of abbreviations",
    "copyright",
    "copyright page",
    "frontmatter",
    "front matter",
    "title page",
    "dedication",
    "acknowledgements",
    "acknowledgments",
})


def _is_front_matter(chunk: Any) -> bool:
    """Whether a chunk is front matter and must not teach terminology.

    Deliberately conservative: a chunk qualifies only when its chapter title is
    a known front-matter heading, or when it contains no body prose at all.
    Misclassifying a real chapter would DISCARD legitimate terminology, which is
    worse than the noise this filter removes.
    """
    title = (getattr(chunk, "chapter_title", "") or "").strip().casefold()
    title = title.strip(":.-–— ")
    if title in _FRONT_MATTER_TITLES:
        return True
    metadata = getattr(chunk, "metadata", None) or {}
    roles = [str(role) for role in (metadata.get("structural_roles") or [])]
    # No structural evidence => assume body, so nothing is discarded by guessing.
    return bool(roles) and not any(role == "body" for role in roles)


def _chunk_needs_review(db: Any, job_id: str, chunk_index: int) -> bool:
    """Return True when QA recorded an unresolved critic/translator disagreement."""
    events = db.get_chunk_events(job_id, chunk_index)
    last_start = 0
    for i, event in enumerate(events):
        if event.get("event_type") == "chunk_started":
            last_start = i
    review_events = {
        "critique_needs_review",
        "qa_unavailable",
        "integrity_edit_rejected",
        "integrity_final_failed",
        "language_quality_review",
        "back_translation_flagged",
        "glossary_needs_review",
        "chunk_review_required",
    }
    current_events = events[last_start:]
    if any(event.get("event_type") in review_events for event in current_events):
        return True
    actionable_structure = {
        "translation_structure_mismatch",
        "unauthorized_source_correction",
    }
    structure_events = [
        event for event in current_events
        if event.get("event_type") == "structure_audit"
    ]
    if not structure_events:
        return False
    findings = list(
        structure_events[-1].get("payload", {}).get("findings", []) or []
    )
    return any(
        isinstance(finding, dict)
        and str(finding.get("classification", "")) in actionable_structure
        and str((finding.get("details", {}) or {}).get("admission", "blocking"))
        in {"blocking", "review"}
        for finding in findings
    )


def _log_chunk_terminal_failure(
    db: Any,
    job_id: str,
    chunk_index: int,
    error: Exception,
) -> dict[str, Any]:
    """Persist the exact active-generation failure before status transitions."""
    events = list(db.get_chunk_events(job_id, chunk_index) or [])
    last_start = max(
        (
            position
            for position, event in enumerate(events)
            if event.get("event_type") == "chunk_started"
        ),
        default=0,
    )
    current = events[last_start:]
    latest_integrity: dict[str, Any] = next(
        (
            event.get("payload", {})
            for event in reversed(current)
            if event.get("event_type")
            in {"integrity_final_failed", "integrity_check_completed"}
        ),
        {},
    )
    lease = db.get_worker_lease(job_id) or {}
    payload = {
        "exception_type": type(error).__name__,
        "error": str(error),
        "worker_id": lease.get("worker_id"),
        "worker_stage": lease.get("stage"),
        "worker_state": lease.get("state"),
        "generation_event_count": len(current),
        "latest_integrity_stage": latest_integrity.get("stage"),
        "latest_integrity_accepted": latest_integrity.get("accepted"),
        "latest_integrity_blocking_count": latest_integrity.get(
            "blocking_count"
        ),
        "latest_integrity_findings": list(
            latest_integrity.get("findings", []) or []
        )[:12],
        "message": (
            "The active chunk generation ended without a committable translation; "
            "later chunks were not allowed to advance past its memory position."
        ),
    }
    db.log_chunk_event(
        job_id, chunk_index, "chunk_terminal_failure", payload
    )
    return payload


_READABILITY_EXCLUDED_ROLES = frozenset({
    "bibliography", "contents_entry", "front_matter", "heading", "index",
    "list", "reference", "table", "title",
})


def _readability_review_text(chunk: Any, candidate_text: str) -> str:
    """Return only canonically aligned body prose for target-side review."""
    target_parts = split_paragraphs(candidate_text or "")
    if not target_parts:
        return ""
    raw_roles = (getattr(chunk, "metadata", None) or {}).get(
        "structural_roles"
    )
    if isinstance(raw_roles, list) and raw_roles and len(raw_roles) != len(
        target_parts
    ):
        return ""
    roles = _paragraph_structural_roles(chunk, len(target_parts))
    if len(roles) != len(target_parts):
        return ""
    eligible = [
        part
        for part, role in zip(target_parts, roles, strict=True)
        if str(role).strip().casefold() not in _READABILITY_EXCLUDED_ROLES
    ]
    return "\n\n".join(eligible)


def _readability_review_eligible(
    chunk: Any,
    critique: Any,
    threshold: float,
    *,
    candidate_changed: bool = False,
    final_candidate: bool = False,
    candidate_text: str = "",
) -> bool:
    """Use one advisory target-only pass on each final body-prose candidate."""
    if _is_front_matter(chunk):
        return False
    metadata = getattr(chunk, "metadata", None) or {}
    roles = {
        str(role).strip().casefold()
        for role in list(metadata.get("structural_roles", []) or [])
    }
    if roles and roles <= _READABILITY_EXCLUDED_ROLES:
        return False
    if candidate_text and not _readability_review_text(chunk, candidate_text):
        return False
    return bool(
        getattr(critique, "valid", True)
        and (candidate_changed or final_candidate)
    )


def _merge_readability_evidence(
    critique: Any,
    readability_issues: list[dict[str, Any]],
    *, source_text: str = "", translation: str = "",
) -> tuple[int, list[dict[str, Any]]]:
    """Attach target-only evidence only to an already source-grounded issue."""
    matched = 0
    unmatched: list[dict[str, Any]] = []
    details = list(getattr(critique, "issue_details", []) or [])
    for readability in readability_issues:
        quote = str(readability.get("current_persian_quote", "")).strip()
        quote_key = normalize_for_match(quote)
        destination = next((
            detail for detail in details
            if str(detail.get("category", "")).casefold() in {"fluency", "register"}
            and quote_key
            and (
                quote_key in normalize_for_match(
                    str(detail.get("current_persian_quote", ""))
                )
                or normalize_for_match(
                    str(detail.get("current_persian_quote", ""))
                ) in quote_key
            )
        ), None)
        if destination is None:
            unmatched.append(readability)
            continue
        advisory = {
            "severity": readability.get("severity"),
            "current_persian_quote": quote,
            "suggested_correction": readability.get("suggested_correction"),
            "rationale": readability.get("rationale"),
            "authority": "target_only_advisory",
            "routing_eligible": False,
        }
        if (
            str(destination.get("severity", "")).casefold() == "minor"
            and str(readability.get("severity", "")).casefold() in {"major", "critical"}
            and _objective_unmatched_readability_issues([readability])
        ):
            scope = _paragraph_scoped_span_start(
                translation, str(destination.get("source_segment_id", "")), quote,
            )
            source_parts = split_paragraphs(source_text)
            source_quote = str(destination.get("source_quote", "")).strip()
            segment = re.fullmatch(
                r"p(\d+):s\d+", str(destination.get("source_segment_id", "")), re.I
            )
            if (
                segment and scope is not None and source_quote
                and len(source_parts) == len(split_paragraphs(translation))
                and 0 <= scope[1] < len(source_parts)
                and source_quote in source_parts[scope[1]]
            ):
                start = scope[0]
                candidate = (
                    translation[:start]
                    + str(readability.get("suggested_correction", ""))
                    + translation[start + len(quote) :]
                )
                conflicts = _introduced_structure_conflicts(source_text, translation, candidate)
                advisory["routing_eligible"] = not conflicts
                if conflicts:
                    advisory["routing_suppressed_reason"] = (
                        "source_structure_conflict"
                    )
        # Preserve alternatives, but expose one deterministic routing witness to
        # existing consumers. A weaker overlapping observation cannot erase it.
        alternatives = list(destination.get("readability_advisories", []) or [])
        if advisory not in alternatives:
            alternatives.append(advisory)
        alternatives.sort(key=lambda item: (
            not bool(item.get("routing_eligible")),
            {"critical": 0, "major": 1, "minor": 2}.get(
                str(item.get("severity", "")).casefold(), 3,
            ),
            json.dumps(item, ensure_ascii=True, sort_keys=True),
        ))
        destination["readability_advisories"] = alternatives
        destination["readability_advisory"] = alternatives[0]
        matched += 1
    return matched, unmatched


def _salvage_regression_details(
    critique: Any,
    salvage: dict[str, Any],
) -> list[dict[str, Any]]:
    """Find high-confidence new defects touching locally salvaged wording."""
    changed_spans = [
        normalize_for_match(str(attempt.get("resulting_span", "")))
        for attempt in list(salvage.get("attempts", []) or [])
        if attempt.get("committed") and attempt.get("resulting_span")
    ]
    regressions: list[dict[str, Any]] = []
    for detail in list(getattr(critique, "issue_details", []) or []):
        severity = str(detail.get("severity", "")).casefold()
        category = str(detail.get("category", "")).casefold()
        confidence = float(detail.get("confidence", 0.5) or 0.5)
        current = normalize_for_match(
            str(detail.get("current_persian_quote", ""))
        )
        serious = severity == "critical" or (
            severity == "major"
            and category in {
                "accuracy", "addition", "fluency", "name", "number",
                "omission", "register", "terminology",
            }
        )
        if serious and confidence >= 0.8 and any(
            span and (span in current or current in span)
            for span in changed_spans
        ):
            regressions.append(detail)
    return regressions


def _changed_candidate_spans(previous: str, candidate: str) -> list[str]:
    """Return bounded candidate-side spans changed by a complete refinement."""
    spans: list[str] = []
    matcher = difflib.SequenceMatcher(None, previous or "", candidate or "")
    for tag, _i1, _i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        start = max(0, j1 - 80)
        end = min(len(candidate), max(j2, j1 + 1) + 80)
        span = normalize_for_match(candidate[start:end])
        if span:
            spans.append(span)
    unique = list(dict.fromkeys(spans))
    if len(unique) > 20:
        # A broad rewrite must not hide a late regression behind an arbitrary
        # span limit. The complete candidate remains bounded by the chunk size.
        complete = normalize_for_match(candidate)
        return [complete] if complete else []
    return unique


def _proven_unchanged_issue(
    detail: dict[str, Any],
    *,
    source_text: str,
    previous_text: str,
    candidate_text: str,
) -> bool:
    """Recognize only an independently located issue in untouched wording."""
    source_parts = re.split(r"\n\s*\n", source_text or "")
    previous_parts = re.split(r"\n\s*\n", previous_text or "")
    candidate_parts = re.split(r"\n\s*\n", candidate_text or "")
    if not (
        source_parts
        and len(source_parts) == len(previous_parts) == len(candidate_parts)
    ):
        return False
    quote = str(detail.get("current_persian_quote", "")).strip()
    source_quote = str(detail.get("source_quote", "")).strip()
    segment = re.fullmatch(
        r"p(?P<paragraph>\d+):s\d+",
        str(detail.get("source_segment_id", "")).strip(),
        re.IGNORECASE,
    )
    if not quote or not source_quote or segment is None:
        return False
    index = int(segment.group("paragraph")) - 1
    if index < 0 or index >= len(source_parts):
        return False
    if (
        source_quote not in source_parts[index]
        or quote not in previous_parts[index]
        or quote not in candidate_parts[index]
        or previous_parts[index] != candidate_parts[index]
        or sum(quote in part for part in candidate_parts) != 1
    ):
        return False
    changed_elsewhere = any(
        before != after
        for part_index, (before, after) in enumerate(
            zip(previous_parts, candidate_parts, strict=True)
        )
        if part_index != index
    )
    rationale = " ".join(
        str(detail.get(key, ""))
        for key in ("rationale", "explanation", "error_type")
    ).casefold()
    if changed_elsewhere and re.search(
        r"\b(?:previous|next|adjacent|neighbou?r(?:ing)?|cross.paragraph|"
        r"antecedent|preceding|following)\b",
        rationale,
    ):
        return False
    return True


def _partition_unchanged_quality_count(
    details: list[dict[str, Any]],
    *,
    source_text: str,
    previous_text: str,
    candidate_text: str,
    r109_unchanged: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Exclude independently proven old findings only from improvement counts."""
    raw_source = re.split(r"\n\s*\n", source_text or "")
    raw_before = re.split(r"\n\s*\n", previous_text or "")
    raw_after = re.split(r"\n\s*\n", candidate_text or "")
    remaining: list[dict[str, Any]] = []
    carried: list[dict[str, Any]] = []
    r109_keys = {_quality_issue_fingerprint(item) for item in r109_unchanged or []}
    carried_keys: set[str] = set()
    for detail in details:
        segment = re.fullmatch(r"p(\d+):s\d+", str(detail.get("source_segment_id", "")), re.I)
        index = int(segment.group(1)) - 1 if segment else -1
        quote = str(detail.get("current_persian_quote", "")).strip()
        source_quote = str(detail.get("source_quote", "")).strip()
        proven = bool(
            len(raw_source) == len(raw_before) == len(raw_after)
            and 0 <= index < len(raw_after)
            and raw_before[index] == raw_after[index]
            and quote and previous_text.count(quote) == candidate_text.count(quote) == 1
            and source_quote and source_text.count(source_quote) == 1
            and quote in raw_before[index] and quote in raw_after[index]
            and source_quote in raw_source[index]
            and _proven_unchanged_issue(
                detail, source_text=source_text, previous_text=previous_text,
                candidate_text=candidate_text,
            )
        )
        key = _quality_issue_fingerprint(detail)
        if key in r109_keys:
            proven = proven or _proven_unchanged_issue(
                detail, source_text=source_text, previous_text=previous_text,
                candidate_text=candidate_text,
            )
        if not proven:
            remaining.append(detail)
        elif key not in carried_keys:
            carried.append(detail)
            carried_keys.add(key)
    return remaining, carried


def _classify_candidate_quality_count(
    details: list[dict[str, Any]],
    *,
    source_text: str,
    previous_text: str,
    candidate_text: str,
    r109_unchanged: list[dict[str, Any]] | None = None,
    vetoed_issues: list[dict[str, Any]] | None = None,
    blocking_issues: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Share conservative admission counts without resolving carried findings."""
    veto_keys = {_quality_issue_fingerprint(item) for item in vetoed_issues or []}
    vetoed, pending = [], []
    for detail in details:
        unchanged = _proven_unchanged_issue(
            detail,
            source_text=source_text,
            previous_text=previous_text,
            candidate_text=candidate_text,
        )
        if _quality_issue_fingerprint(detail) in veto_keys and unchanged:
            vetoed.append(detail)
        else:
            pending.append(detail)
    for detail in blocking_issues or []:
        if (
            detail not in vetoed
            and _quality_issue_fingerprint(detail) in veto_keys
            and _proven_unchanged_issue(
                detail, source_text=source_text, previous_text=previous_text,
                candidate_text=candidate_text,
            )
        ):
            vetoed.append(detail)
    proven_veto_keys = {_quality_issue_fingerprint(item) for item in vetoed}
    serious_old = [
        item
        for item in [*pending, *(blocking_issues or [])]
        if str(item.get("severity", "")).casefold() in {"major", "critical"}
        and _quality_issue_fingerprint(item) not in proven_veto_keys
        and _proven_unchanged_issue(
            item,
            source_text=source_text,
            previous_text=previous_text,
            candidate_text=candidate_text,
        )
    ]
    remaining, carried = _partition_unchanged_quality_count(
        pending,
        source_text=source_text,
        previous_text=previous_text,
        candidate_text=candidate_text,
        r109_unchanged=[*(r109_unchanged or []), *serious_old],
    )
    carried_keys = {_quality_issue_fingerprint(item) for item in carried}
    for item in serious_old:
        key = _quality_issue_fingerprint(item)
        if key not in carried_keys:
            carried.append(item)
            carried_keys.add(key)
    return remaining, carried, vetoed


def _classify_candidate_quality_change(
    before_details: list[dict[str, Any]],
    after_details: list[dict[str, Any]],
    *,
    source_text: str,
    previous_text: str,
    candidate_text: str,
    r109_unchanged: list[dict[str, Any]] | None = None,
    vetoed_issues: list[dict[str, Any]] | None = None,
    before_blocking_issues: list[dict[str, Any]] | None = None,
    after_blocking_issues: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Compare the same proved edit scope without resolving any old finding."""
    common = dict(source_text=source_text, previous_text=previous_text,
                  candidate_text=candidate_text, r109_unchanged=r109_unchanged,
                  vetoed_issues=vetoed_issues)
    before, before_carried, before_vetoed = _classify_candidate_quality_count(
        before_details, **common, blocking_issues=before_blocking_issues,
    )
    after, carried, vetoed = _classify_candidate_quality_count(
        after_details, **common, blocking_issues=after_blocking_issues,
    )

    def count(details: list[dict[str, Any]]) -> int:
        # Provider IDs and formatted labels do not distinguish otherwise
        # identical findings. Keep every substantive field and all raw evidence.
        return len({json.dumps({k: v for k, v in detail.items()
                                if k not in {"issue_id", "formatted"}},
                               ensure_ascii=True, sort_keys=True) for detail in details})

    def ids(details: list[dict[str, Any]]) -> list[str]:
        return list(dict.fromkeys(str(item.get("issue_id", "")) for item in details))

    def carried_ids(raw: list[dict[str, Any]], kept: list[dict[str, Any]],
                    excluded: list[dict[str, Any]], vetoed: list[dict[str, Any]]) -> list[str]:
        # Classification deduplicates findings, not the provider's raw IDs.
        keys = {_quality_issue_fingerprint(item) for item in excluded}
        aliases = [item for item in raw if item not in kept and item not in vetoed
                   and _quality_issue_fingerprint(item) in keys]
        return ids([*aliases, *excluded])

    report = {
        "before_actionable_count_raw": len(before_details),
        "before_actionable_count": count(before),
        "after_actionable_count_raw": len(after_details),
        "after_actionable_count": count(after),
        "before_count_excluded_unchanged_issue_ids": carried_ids(
            before_details, before, before_carried, before_vetoed),
        "before_count_excluded_refiner_veto_issue_ids": ids(before_vetoed),
        "count_excluded_unchanged_issue_ids": carried_ids(after_details, after, carried, vetoed),
        "count_excluded_refiner_veto_issue_ids": ids(vetoed),
        "count_comparison_policy": "symmetric_before_after_unchanged_scope",
        "count_exclusion_policy": "same_finding_raw_paragraph_and_source_scope_unchanged",
    }
    return after, carried, vetoed, report


def _blocking_issue_details(critique: Any) -> list[dict[str, Any]]:
    blocking = set(_blocking_critique_issues(critique))
    return [
        item
        for item in getattr(critique, "issue_details", []) or []
        if str(item.get("formatted") or item.get("issue_id") or item) in blocking
    ]


def _same_candidate_refiner_vetoes(
    db: Any,
    job_id: str,
    chunk_index: int,
    previous_text: str,
) -> list[dict[str, Any]]:
    """Reuse veto evidence only when its critic saw these exact baseline bytes."""
    target_hash = _candidate_text_hash(previous_text)
    details_by_id: dict[str, dict[str, Any]] = {}
    vetoes: list[dict[str, Any]] = []
    for event in db.get_chunk_events(job_id, chunk_index):
        kind = event.get("event_type")
        payload = event.get("payload", {}) or {}
        if kind == "chunk_started":
            details_by_id.clear()
            vetoes.clear()
        elif kind == "critique_completed":
            details_by_id = (
                {
                    str(item.get("issue_id", "")): item
                    for item in payload.get("issue_details", [])
                    if isinstance(item, dict)
                }
                if payload.get("candidate_target_hash") == target_hash
                and payload.get("valid") is True
                else {}
            )
        elif kind == "refinement_completed":
            for decision in payload.get("issue_decisions", []) or []:
                if decision.get("decision") == "rejected":
                    detail = details_by_id.get(str(decision.get("issue_id", "")))
                    if detail:
                        vetoes.append(detail)
    return vetoes


def _protected_term_segment_spans(text: str) -> list[tuple[int, int]] | None:
    """Use core.pipeline._SENTENCE_SPLIT_RE, NOT integrity's similarly named regex.

    This proof-only view keeps raw separators; ambiguous stops retain the old
    paragraph-level rule instead of guessing a linguistic sentence boundary.
    """
    if re.search(
        r"\u2026|\.{2,}|(?<!\w)[A-Za-z]+\.|"
        r"(?<![\w\u200c])[\u0621-\u063a\u0641-\u064a\u0671-\u06d3][\u064b-\u065f\u0670]*\.",
        text,
    ):
        return None
    boundaries = {match.start(): match.end() for match in _SENTENCE_SPLIT_RE.finditer(text)}
    stack: list[str] = []
    pairs = {")": "(", "]": "[", "\u00bb": "\u00ab"}
    for position, char in enumerate(text):
        if position in boundaries and stack:
            return None
        if char in "([\u00ab":
            stack.append(char)
        elif char in pairs:
            if not stack or stack.pop() != pairs[char]:
                return None
    if stack:
        return None
    spans = []
    start = 0
    for end in boundaries.values():
        spans.append((start, end))
        start = end
    if start < len(text):
        spans.append((start, len(text)))
    return spans


def _reviewed_term_segment_proof(
    previous: str, candidate: str, targets: list[str],
) -> dict[str, Any]:
    """Prove raw protected segments survived; this is NOT term-sense verification."""
    from tarjomeh.glossary.book_review import _rendering_count

    def rejected(reason: str) -> dict[str, Any]:
        return {"accepted": False, "reason": reason}

    before = _protected_term_segment_spans(previous)
    after = _protected_term_segment_spans(candidate)
    if before is None or after is None:
        return rejected("ambiguous_protected_segment_boundaries")
    if not targets or any(not target for target in targets):
        return rejected("protected_rendering_unavailable")
    protected: set[int] = set()
    for target in set(targets):
        count = _rendering_count(target, previous)
        if not count or count != _rendering_count(target, candidate):
            return rejected("protected_rendering_count_changed")
        for value, spans in ((previous, before), (candidate, after)):
            if sum(_rendering_count(target, value[left:right]) for left, right in spans) != count:
                return rejected("protected_rendering_coverage_unproven")
        protected.update(index for index, (left, right) in enumerate(before)
                         if _rendering_count(target, previous[left:right]))
    equal = [op for op in difflib.SequenceMatcher(
        None, previous, candidate, autojunk=False,
    ).get_opcodes() if op[0] == "equal"]
    mapped = []
    for index in sorted(protected):
        left, right = before[index]
        raw = previous[left:right]
        # Separator padding must not make identical sentences appear unique.
        core = raw.rstrip()
        if sum(previous[a:b].rstrip() == core for a, b in before) != 1:
            return rejected("protected_segment_alignment_ambiguous")
        if sum(candidate[a:b].rstrip() == core for a, b in after) > 1:
            return rejected("protected_segment_alignment_ambiguous")
        locations = [(a, b) for a, b in after if candidate[a:b] == raw]
        if len(locations) != 1:
            return rejected("protected_segment_changed" if not locations
                            else "protected_segment_alignment_ambiguous")
        dest, _ = locations[0]
        if not any(i1 <= left and right <= i2 and j1 + left - i1 == dest
                   for _, i1, i2, j1, _ in equal):
            return rejected("protected_segment_mapping_unproven")
        mapped.append(dest)
    if mapped != sorted(set(mapped)):
        return rejected("protected_segment_order_changed")
    return {"accepted": True, "reason": "protected_raw_segments_unchanged"}


def _partition_unchanged_book_term_reviews(
    source: str,
    previous: str,
    candidate: str,
    metadata: dict[str, Any],
    matches: list[dict[str, Any]],
    candidate_reviews: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Carry proven old REVIEW without clearing its authority or uncertainty."""
    from tarjomeh.glossary.book_review import check_reviewed_book_terms

    _compliance, baseline_reviews = check_reviewed_book_terms(previous, source, metadata, matches)
    source_parts = split_paragraphs(source)
    before_parts = [part for part in re.split(r"\n\s*\n", previous) if part.strip()]
    after_parts = [part for part in re.split(r"\n\s*\n", candidate) if part.strip()]
    if len(source_parts) != len(before_parts) or len(before_parts) != len(after_parts):
        return candidate_reviews, []
    baseline_keys = {
        json.dumps(item, sort_keys=True, ensure_ascii=True) for item in baseline_reviews
    }
    blocked, carried = [], []
    for item in candidate_reviews:
        index = item.get("paragraph_index")
        matching = [
            match
            for match in matches
            if (
                match.get("paragraph_index") == index
                and match.get("source") == item.get("source")
                and match.get("target") == item.get("target")
            )
        ]
        reasons = item.get("reasons", [])
        proven = bool(
            type(index) is int
            and 0 <= index < len(source_parts)
            and len(matching) == 1
            and matching[0].get("source_paragraph_hash")
            == _candidate_text_hash(source_parts[index])
            and isinstance(reasons, list)
            and "multiple_occurrences_unverifiable" in reasons
            and set(reasons) <= {"multiple_occurrences_unverifiable", "rendering_count_short"}
            and json.dumps(item, sort_keys=True, ensure_ascii=True) in baseline_keys
        )
        if not proven:
            blocked.append(item)
            continue
        if before_parts[index] == after_parts[index]:
            carried.append({**item, "carry_proof": "paragraph_unchanged"})
            continue
        paragraph_matches = [match for match in matches if match.get("paragraph_index") == index]
        if any(match.get("source_paragraph_hash") != _candidate_text_hash(source_parts[index])
               for match in paragraph_matches):
            blocked.append(item)
            continue
        proof = _reviewed_term_segment_proof(
            before_parts[index], after_parts[index],
            [str(match.get("target", "")) for match in paragraph_matches],
        )
        if proof["accepted"]:
            carried.append({**item, "carry_proof": proof["reason"]})
        else:
            blocked.append({**item, "carry_proof_rejection": proof["reason"]})
    return blocked, carried


def _reviewed_term_candidate_admission(
    source: str,
    previous: str,
    candidate: str,
    metadata: dict[str, Any],
    matches: list[dict[str, Any]],
) -> dict[str, Any]:
    """Protect only proven mandatory paragraph matches, never recommendations."""
    identities = {
        "source_sha256": hashlib.sha256(source.encode("utf-8")).hexdigest(),
        "previous_target_sha256": hashlib.sha256(previous.encode("utf-8")).hexdigest(),
        "candidate_target_sha256": hashlib.sha256(candidate.encode("utf-8")).hexdigest(),
    }
    if not matches:
        return {
            **identities,
            "accepted": True,
            "violation_count": 0,
            "blocking_review_count": 0,
            "unchanged_reviews": [],
        }
    from tarjomeh.glossary.book_review import (
        check_reviewed_book_terms,
        nested_reviewed_term_evidence,
    )

    compliance, uncertain = check_reviewed_book_terms(candidate, source, metadata, matches)
    blocked, carried = _partition_unchanged_book_term_reviews(
        source,
        previous,
        candidate,
        metadata,
        matches,
        uncertain,
    )
    return {
        **identities,
        "accepted": not compliance.violations and not blocked,
        "violation_count": len(compliance.violations),
        "blocking_review_count": len(blocked),
        "violations": [item.__dict__ for item in compliance.violations],
        "blocking_reviews": blocked,
        "unchanged_reviews": carried,
        "nested_source_matches": nested_reviewed_term_evidence(source, metadata, matches),
    }


def _candidate_regression_details(
    critique: Any,
    baseline_critique: Any,
    changed_spans: list[str],
    *,
    source_text: str = "",
    previous_text: str = "",
    candidate_text: str = "",
    newly_observed_unchanged: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Find new, grounded defects introduced by a complete refiner candidate."""
    baseline_keys = {
        (
            str(detail.get("category", "")).casefold(),
            normalize_for_match(str(detail.get("current_persian_quote", ""))),
        )
        for detail in list(getattr(baseline_critique, "issue_details", []) or [])
        if isinstance(detail, dict)
    }
    baseline_source_obligations = {
        _source_obligation_identity(detail)
        for detail in _grounded_source_fidelity_issues(baseline_critique)
    }
    routed_minor_ids = {
        str(detail.get("issue_id", ""))
        for detail in _high_confidence_minor_issues(critique)
    }
    regressions: list[dict[str, Any]] = []
    for detail in list(getattr(critique, "issue_details", []) or []):
        if not isinstance(detail, dict):
            continue
        category = str(detail.get("category", "")).casefold()
        severity = str(detail.get("severity", "")).casefold()
        current = normalize_for_match(
            str(detail.get("current_persian_quote", ""))
        )
        if not current or (category, current) in baseline_keys:
            continue
        overlaps_change = any(
            span and (span in current or current in span)
            for span in changed_spans
        )
        evidence = " ".join(
            str(detail.get(field, ""))
            for field in ("issue_id", "rationale", "explanation", "error_type")
        )
        try:
            confidence = float(detail.get("confidence", 0.0) or 0.0)
        except (TypeError, ValueError):
            confidence = 0.0
        serious = bool(
            severity == "critical"
            or severity == "major" and confidence >= 0.70
            or (
                severity == "minor"
                and str(detail.get("issue_id", "")) in routed_minor_ids
                and (
                    category != "fluency"
                    or _OBJECTIVE_FLUENCY_RATIONALE_RE.search(evidence)
                )
            )
        )
        new_source_obligation = bool(
            category in _SOURCE_FIDELITY_CATEGORIES
            and severity in {"critical", "major"}
            and confidence >= 0.70
            and str(detail.get("source_quote", "")).strip()
            and _source_obligation_identity(detail)
            not in baseline_source_obligations
        )
        if not serious:
            continue
        if (
            source_text and previous_text and candidate_text
            and _proven_unchanged_issue(
                detail,
                source_text=source_text,
                previous_text=previous_text,
                candidate_text=candidate_text,
            )
        ):
            if newly_observed_unchanged is not None:
                newly_observed_unchanged.append(detail)
            continue
        if (
            overlaps_change or new_source_obligation
            or (source_text and previous_text and candidate_text)
        ):
            regressions.append(detail)
    return regressions


def _decisions_without_regressed_edits(
    issue_decisions: list[dict[str, Any]],
    regressions: list[dict[str, Any]],
    *,
    source_text: str = "",
    previous_text: str = "",
    candidate_text: str = "",
    issue_details: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Attribute regressions only to accepted edits proved in the candidate."""
    bound = bool(source_text or previous_text or candidate_text or issue_details is not None)
    issues = {str(item.get("issue_id", "")): item for item in issue_details or []}
    applied: list[tuple[dict[str, Any], str, int | None]] = []
    for raw in issue_decisions:
        decision = dict(raw)
        if str(decision.get("decision", "")).strip().casefold() not in {"accepted", "partially_applied"}:
            continue
        status = str(decision.get("commit_status", ""))
        if status and not status.startswith("committed"):
            continue
        resulting = apply_safe_persian_orthography(str(decision.get("resulting_span", "")).strip())[0]
        paragraph = None
        if bound:
            detail = issues.get(str(decision.get("issue_id", "")), {})
            quote = str(detail.get("current_persian_quote", "")).strip()
            original = str(decision.get("original_span") or quote).strip()
            segment = str(detail.get("source_segment_id", ""))
            matched_segment = re.fullmatch(r"p(\d+):s\d+", segment)
            if not (source_text and previous_text and candidate_text and original and resulting):
                continue
            if not matched_segment or not 1 <= int(matched_segment.group(1)) <= len(source_text.split("\n\n")):
                continue
            if original == resulting or _refinement_span_contract(
                source_text, previous_text, candidate_text, segment, quote, original, resulting,
            ):
                continue
            scope = _paragraph_scoped_span_start(previous_text, segment, original)
            if scope is None:
                continue
            paragraph = scope[1]
        applied.append((decision, normalize_for_match(resulting), paragraph))

    excluded: set[int] = set()
    for detail in regressions:
        raw_quote = str(detail.get("current_persian_quote", "")).strip()
        span = normalize_for_match(raw_quote)
        segment = str(detail.get("source_segment_id", ""))
        matched_segment = re.fullmatch(r"p(\d+):s\d+", segment)
        scope = _paragraph_scoped_span_start(
            candidate_text, segment, raw_quote,
        ) if (bound and raw_quote and matched_segment
              and 1 <= int(matched_segment.group(1)) <= len(source_text.split("\n\n"))) else None
        owners = {
            index for index, (_decision, resulting, paragraph) in enumerate(applied)
            if span and resulting and (resulting in span or span in resulting)
            and (not bound or scope is not None and paragraph == scope[1])
        }
        # One explained finding must not excuse another unlocated regression.
        if not owners:
            return [], []
        excluded.update(owners)
    retained = [decision for index, (decision, _, _) in enumerate(applied) if index not in excluded]
    excluded_ids = list(dict.fromkeys(str(applied[index][0].get("issue_id", "")).strip()
                                      for index in sorted(excluded)))
    return retained, [issue_id for issue_id in excluded_ids if issue_id]


def _recover_non_regressed_local_edits(
    *,
    source: str,
    baseline: str,
    proposed: str,
    issue_details: list[dict[str, Any]],
    issue_decisions: list[dict[str, Any]],
    regressions: list[dict[str, Any]],
    integrity_gate: PostEditIntegrityGate,
    protected_terms: list[str],
    protect_inline_english: bool,
    allowed_inline_originals: list[str],
    source_metadata: dict[str, Any] | None = None,
    reviewed_matches: list[dict[str, Any]] | None = None,
) -> tuple[str, list[dict[str, Any]], dict[str, Any], list[str]]:
    """Replay only edits not implicated by a later grounded regression.

    This is deliberately conservative: if the later finding cannot be tied to
    a local resulting span, no edit is replayed.  The caller still records a
    review requirement because deterministic integrity is not a substitute for
    a fresh source-aware judgment.
    """
    retained, excluded = _decisions_without_regressed_edits(
        issue_decisions,
        regressions,
        source_text=source, previous_text=baseline, candidate_text=proposed,
        issue_details=issue_details,
    )
    if regressions and not excluded:
        return baseline, [], {
            "attempted_count": 0,
            "committed_count": 0,
            "attempts": [],
            "policy": "ambiguous_regression_restored_exact_baseline",
        }, []
    if not retained:
        return baseline, [], {
            "attempted_count": 0,
            "committed_count": 0,
            "attempts": [],
            "policy": "all_implicated_edits_rejected",
        }, excluded
    recovered, decisions, report = _salvage_local_refinement_edits(
        source=source,
        previous=baseline,
        proposed=proposed,
        issue_details=issue_details,
        issue_decisions=retained,
        source_metadata=source_metadata, reviewed_matches=reviewed_matches,
        integrity_gate=integrity_gate,
        protected_terms=protected_terms,
        protect_inline_english=protect_inline_english,
        allowed_inline_originals=allowed_inline_originals,
    )
    report["policy"] = (
        "Only non-implicated local edits were replayed from the exact valid "
        "baseline and each retained step passed deterministic integrity."
    )
    return recovered, decisions, report, excluded


def _objective_unmatched_readability_issues(
    issues: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Return exact-span objective evidence eligible for source-aware review.

    Reviewer severity is advisory because providers sometimes label broken
    dependencies as ``minor``.  A minor finding routes only when its rationale
    names an objective grammar or spacing defect.  Softer punctuation,
    repetition, nominalization, and stylistic observations still require a
    major/critical label and remain subject to source reconciliation.
    """
    findings: list[dict[str, Any]] = []
    for issue in issues:
        if not isinstance(issue, dict):
            continue
        severity = str(issue.get("severity", "")).casefold()
        raw_current = " ".join(
            str(issue.get("current_persian_quote", "")).split()
        )
        raw_suggested = " ".join(
            str(issue.get("suggested_correction", "")).split()
        )
        current = normalize_for_match(
            raw_current
        )
        suggested = normalize_for_match(
            raw_suggested
        )
        rationale = str(issue.get("rationale", ""))
        objective_rationale = bool(
            _OBJECTIVE_FLUENCY_RATIONALE_RE.search(rationale)
        )
        minor_grammar_rationale = bool(
            severity == "minor"
            and _OBJECTIVE_GRAMMAR_RATIONALE_RE.search(rationale)
        )
        meaningfully_changed = bool(
            current != suggested
            or (
                raw_current != raw_suggested
                and _OBJECTIVE_SURFACE_RATIONALE_RE.search(rationale)
            )
        )
        if (
            current
            and suggested
            and meaningfully_changed
            and objective_rationale
            and (
                severity in {"critical", "major"}
                or minor_grammar_rationale
            )
        ):
            findings.append(issue)
    return findings


def _grounded_objective_language_issues(critique: Any) -> list[dict[str, Any]]:
    """Return exact-span Persian defects eligible for one bounded final repair."""
    details = (
        critique.get("issue_details", [])
        if isinstance(critique, dict)
        else getattr(critique, "issue_details", [])
    )
    return [
        issue
        for issue in _objective_unmatched_readability_issues(
            [item for item in list(details or []) if isinstance(item, dict)]
        )
        if str(issue.get("category", "")).strip().casefold()
        in {"fluency", "readability", "register", "typography"}
    ]


_ACTIONABLE_STRUCTURE_CLASSIFICATIONS = frozenset({
    "translation_structure_mismatch",
    "unauthorized_source_correction",
})


def _actionable_structure_findings(
    source: str,
    candidate: str,
) -> list[dict[str, Any]]:
    """Return deterministic source-structure findings that can block admission."""
    if not (source or "").strip() or not (candidate or "").strip():
        return []
    try:
        payload = audit_payload(source, candidate)
    except Exception:
        logger.exception("Source-structure admission audit failed")
        return []
    return [
        finding
        for finding in list(payload.get("findings", []) or [])
        if isinstance(finding, dict)
        and str(finding.get("classification", ""))
        in _ACTIONABLE_STRUCTURE_CLASSIFICATIONS
    ]


def _blocking_structure_findings(
    findings: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Keep only exact typed evidence that may stop sequential admission."""
    return [
        finding for finding in findings
        if str((finding.get("details", {}) or {}).get("admission", "blocking"))
        == "blocking"
    ]


def _structure_findings_as_source_issues(
    findings: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Route objective structure evidence through the existing source-aware repair."""
    issues: list[dict[str, Any]] = []
    for position, finding in enumerate(findings):
        details = finding.get("details", {}) or {}
        paragraph = details.get("source_paragraph")
        segment = (
            f"p{int(paragraph) + 1}:s1"
            if isinstance(paragraph, int) and paragraph >= 0
            else ""
        )
        issues.append({
            "issue_id": (
                f"structure:{finding.get('check_id', 'unknown')}:{position}"
            ),
            "category": "number",
            "severity": "major",
            "confidence": 1.0,
            "source_segment_id": segment,
            "source_quote": str(details.get("source_excerpt", "")),
            "current_persian_quote": str(details.get("candidate_excerpt", "")),
            "rationale": str(finding.get("message", "")),
            "structure_classification": finding.get("classification"),
            "structure_details": details,
        })
    return issues


def _introduced_structure_conflicts(
    source: str,
    before: str,
    after: str,
) -> list[dict[str, Any]]:
    """Return source-structure risks introduced by one target-only suggestion."""
    if not (source or "").strip() or before == after:
        return []

    def signatures(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
        values: dict[str, dict[str, Any]] = {}
        for finding in list(payload.get("findings", []) or []):
            if not isinstance(finding, dict):
                continue
            classification = str(finding.get("classification", ""))
            if classification not in _ACTIONABLE_STRUCTURE_CLASSIFICATIONS:
                continue
            details = finding.get("details", {}) or {}
            if str(details.get("admission", "blocking")) != "blocking":
                continue
            signature = json.dumps(
                {
                    "check_id": finding.get("check_id"),
                    "classification": classification,
                    "source_announced": details.get("source_announced"),
                    "candidate_announced": details.get("candidate_announced"),
                    "source_items": details.get("source_items"),
                    "candidate_items": details.get("candidate_items"),
                },
                ensure_ascii=False,
                sort_keys=True,
            )
            values[signature] = finding
        return values

    previous = signatures(audit_payload(source, before))
    candidate = signatures(audit_payload(source, after))
    return [candidate[key] for key in candidate.keys() - previous.keys()]


def _promote_objective_readability_issues(
    critique: Any,
    issues: list[dict[str, Any]],
    translation: str,
    *,
    source_text: str = "",
    suppressed: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Route objective target-only grammar evidence through the source-aware refiner.

    The Persian-only reviewer has no authority over source meaning. Promotion
    therefore creates a non-blocking advisory issue with no source quote. The
    existing refiner must decide whether the proposed repair is source-faithful,
    and all accepted wording still passes integrity and final source review.
    """
    details = list(getattr(critique, "issue_details", []) or [])
    issue_lines = list(getattr(critique, "issues", []) or [])
    existing_ids = {
        str(detail.get("issue_id", "")).strip()
        for detail in details
        if isinstance(detail, dict)
    }
    promoted: list[dict[str, Any]] = []
    normalized_translation = normalize_for_match(translation)
    for issue in _objective_unmatched_readability_issues(issues):
        original_severity = str(
            issue.get("severity", "")
        ).strip().casefold()
        quote = str(issue.get("current_persian_quote", "")).strip()
        suggested = str(issue.get("suggested_correction", "")).strip()
        rationale = str(issue.get("rationale", "")).strip()
        if not quote or normalize_for_match(quote) not in normalized_translation:
            continue
        if source_text and quote in translation:
            suggested_candidate = translation.replace(quote, suggested, 1)
            conflicts = _introduced_structure_conflicts(
                source_text,
                translation,
                suggested_candidate,
            )
            if conflicts:
                if suppressed is not None:
                    suppressed.append({
                        "current_persian_quote": quote,
                        "suggested_correction": suggested,
                        "rationale": rationale,
                        "reason": "source_structure_conflict",
                        "classifications": sorted({
                            str(item.get("classification", ""))
                            for item in conflicts
                            if str(item.get("classification", ""))
                        }),
                        "findings": conflicts,
                    })
                continue
        material = f"readability\0{normalize_for_match(quote)}".encode()
        issue_id = "readability-" + hashlib.sha256(material).hexdigest()[:12]
        if issue_id in existing_ids:
            continue
        advisory = {
            "severity": "major",
            "original_severity": original_severity or None,
            "current_persian_quote": quote,
            "suggested_correction": suggested,
            "rationale": rationale,
            "authority": "target_only_advisory",
            "routing_basis": (
                "objective_minor_grammar"
                if original_severity == "minor"
                else "reviewer_major_objective"
            ),
        }
        detail: dict[str, Any] = {
            "issue_id": issue_id,
            "category": "readability",
            "severity": "major",
            "confidence": None,
            "current_persian_quote": quote,
            "suggested_correction": suggested,
            "rationale": rationale,
            "risk_flags": [],
            "readability_advisory": advisory,
        }
        details.append(detail)
        issue_lines.append(
            f"[MAJOR/readability] {quote}: {rationale} Suggested: {suggested}"
        )
        existing_ids.add(issue_id)
        promoted.append(detail)
    critique.issue_details = details
    critique.issues = issue_lines
    return promoted


def _readability_advisory_decision_summary(
    issue_details: list[dict[str, Any]],
    issue_decisions: list[dict[str, Any]],
) -> dict[str, Any]:
    """Summarize source-aware decisions for promoted target-only evidence."""
    promoted_ids = {
        str(detail.get("issue_id", "")).strip()
        for detail in issue_details
        if isinstance(detail, dict)
        and str(detail.get("category", "")).strip().casefold() == "readability"
        and str(
            (detail.get("readability_advisory", {}) or {}).get("authority", "")
        ).strip().casefold() == "target_only_advisory"
    }
    promoted_ids.discard("")
    decisions_by_id = {
        str(decision.get("issue_id", "")).strip(): decision
        for decision in issue_decisions
        if isinstance(decision, dict)
    }
    records: list[dict[str, Any]] = []
    for issue_id in sorted(promoted_ids):
        decision = decisions_by_id.get(issue_id, {})
        disposition = str(decision.get("decision", "")).strip().casefold()
        commit_status = str(decision.get("commit_status", "")).strip()
        if disposition == "rejected":
            resolution = "rejected_by_source_aware_refiner"
            resolved = True
        elif (
            disposition in {"accepted", "partially_applied"}
            and commit_status.startswith("committed")
        ):
            resolution = "source_aware_edit_committed"
            resolved = True
        else:
            resolution = "source_aware_edit_not_committed"
            resolved = False
        records.append({
            "issue_id": issue_id,
            "decision": disposition or "missing",
            "commit_status": commit_status or None,
            "resolution": resolution,
            "resolved": resolved,
            "rationale": _truncate_for_event(
                str(decision.get("rationale", "")), 500
            ),
        })
    return {
        "promoted_count": len(promoted_ids),
        "resolved_count": sum(bool(record["resolved"]) for record in records),
        "unresolved_count": sum(not bool(record["resolved"]) for record in records),
        "decisions": records,
    }


def _chunk_style_policy(
    db: Any,
    job_id: str,
    chunk_index: int,
    candidate_text: str = "",
) -> dict[str, Any]:
    """Select clean paragraph-level style evidence from finalized prose."""
    final_quality = _canonical_final_quality_record(
        db, job_id, chunk_index, candidate_text
    )
    events = db.get_chunk_events(job_id, chunk_index)
    last_start = 0
    for index, event in enumerate(events):
        if event.get("event_type") == "chunk_started":
            last_start = index
    candidate_hash = (
        _candidate_text_hash(candidate_text) if candidate_text else ""
    )
    critiques = [
        event.get("payload", {}) or {}
        for event in events[last_start:]
        if event.get("event_type") == "critique_completed"
        and (
            not candidate_hash
            or str(
                (event.get("payload", {}) or {}).get(
                    "candidate_target_hash", ""
                )
            ) == candidate_hash
        )
    ]
    if not critiques:
        if final_quality.get("critique_present") and not final_quality.get(
            "critique_candidate_match", True
        ):
            return {
                "approved": False,
                "excluded_paragraphs": [],
                "reason": "final_critique_candidate_mismatch",
            }
        if final_quality["review_required"]:
            return {
                "approved": False,
                "excluded_paragraphs": [],
                "reason": "chunk_needs_review_without_paragraph_evidence",
            }
        return {
            "approved": True,
            "excluded_paragraphs": [],
            "reason": "no_critique_required",
        }
    latest = critiques[-1]
    if not bool(latest.get("valid", True)):
        return {
            "approved": False,
            "excluded_paragraphs": [],
            "reason": "invalid_final_critique",
        }
    if int(final_quality.get("blocking_issue_count", 0) or 0):
        return {
            "approved": False,
            "excluded_paragraphs": [],
            "reason": "blocking_final_critique",
        }
    issue_details = list(latest.get("issue_details", []) or [])
    excluded: set[int] = set()
    if not final_quality["durable_authority"]:
        statuses = final_quality["issue_status_counts"]
        reason = (
            "major_or_critical_final_issue"
            if statuses.get("unresolved_serious")
            else "unresolved_grounded_quality_issue"
            if final_quality["unresolved_grounded_issue_ids"]
            else "final_quality_authority_withheld"
        )
        unresolved_ids = set(final_quality["unresolved_grounded_issue_ids"])
        review_events = [
            event for event in events[last_start:]
            if str(event.get("event_type", "")) in {
                "qa_unavailable", "integrity_edit_rejected",
                "integrity_final_failed", "language_quality_review",
                "back_translation_flagged", "glossary_needs_review",
                "chunk_review_required", "critique_needs_review",
            }
        ]
        review_event_types = {
            str(event.get("event_type", ""))
            for event in review_events
        }
        issue_paragraphs: dict[str, int] = {}
        for detail in issue_details:
            if not isinstance(detail, dict):
                continue
            match = re.fullmatch(
                r"p(?P<paragraph>\d+):s\d+",
                str(detail.get("source_segment_id", "")).strip(),
                re.IGNORECASE,
            )
            issue_id = str(detail.get("issue_id", "")).strip()
            if issue_id and match:
                issue_paragraphs[issue_id] = max(
                    0, int(match.group("paragraph")) - 1
                )
        scoped_language_paragraphs: set[int] = set()
        language_scoped = True
        for event in review_events:
            if event.get("event_type") != "language_quality_review":
                continue
            payload = event.get("payload", {}) or {}
            dash_findings = payload.get("unbalanced_explanatory_dash_artifacts", [])
            if (
                not candidate_hash
                or payload.get("candidate_target_hash") != candidate_hash
                or payload.get("review_reason") != "objective_final_language_artifact"
                or not isinstance(dash_findings, list)
                or len(dash_findings) != int(
                    payload.get("unbalanced_explanatory_dash_count", 0) or 0
                )
                or not dash_findings
                or any(
                    int(payload.get(field, 0) or 0)
                    for field in _LANGUAGE_QUALITY_COUNT_FIELDS
                    if field != "unbalanced_explanatory_dash_count"
                )
                or any(
                    not isinstance(item, dict)
                    or not isinstance(item.get("paragraph_index"), int)
                    or item["paragraph_index"] < 0
                    for item in dash_findings
                )
            ):
                language_scoped = False
                break
            scoped_language_paragraphs.update(
                item["paragraph_index"] for item in dash_findings
            )
        paragraph_scoped = bool(
            not final_quality.get("blocking_issue_count")
            and unresolved_ids <= set(issue_paragraphs)
            and review_event_types <= {
                "critique_needs_review", "language_quality_review"
            }
            and (
                "critique_needs_review" not in review_event_types
                or bool(unresolved_ids)
            )
            and language_scoped
            and (unresolved_ids or scoped_language_paragraphs)
        )
        if not paragraph_scoped:
            return {
                "approved": False,
                "excluded_paragraphs": [],
                "reason": reason,
                "issue_ids": sorted(unresolved_ids),
            }
        excluded.update(issue_paragraphs[issue_id] for issue_id in unresolved_ids)
        excluded.update(scoped_language_paragraphs)
    has_routed_issue_policy = (
        "high_confidence_minor_refinement_issue_ids" in latest
    )
    routed_issue_ids = {
        str(value)
        for value in list(
            latest.get("high_confidence_minor_refinement_issue_ids", []) or []
        )
        if value
    }
    for detail in issue_details:
        if not isinstance(detail, dict):
            continue
        if (
            has_routed_issue_policy
            and str(detail.get("issue_id", "")) not in routed_issue_ids
        ):
            continue
        match = re.fullmatch(
            r"p(?P<paragraph>\d+):s\d+",
            str(detail.get("source_segment_id", "")).strip(),
            re.IGNORECASE,
        )
        if match:
            excluded.add(max(0, int(match.group("paragraph")) - 1))
    scores = latest.get("scores", {}) or {}
    dimensions = ("accuracy", "fluency", "terminology", "register")
    normalized_scores: dict[str, float] = {}
    scores_valid = True
    for name in (*dimensions, "average"):
        try:
            normalized_scores[name] = float(scores.get(name, 0) or 0)
        except (TypeError, ValueError):
            normalized_scores[name] = 0.0
            scores_valid = False
    try:
        style_floor = max(9.0, float(latest.get("threshold", 9.0) or 9.0))
    except (TypeError, ValueError):
        style_floor = 9.0
    approved = bool(
        scores_valid
        and all(normalized_scores[name] >= style_floor for name in dimensions)
        and normalized_scores["average"] >= style_floor
    )
    return {
        "approved": approved,
        "excluded_paragraphs": sorted(excluded),
        "reason": "clean_final_critique" if approved else "style_score_below_floor",
        "minimum_dimension_score": style_floor,
        "final_scores": {
            name: normalized_scores[name] for name in dimensions
        },
        "unresolved_issue_paragraphs": {
            str(record.get("issue_id")): int(record["source_paragraph_index"])
            for record in list(final_quality.get("issues", []) or [])
            if str(record.get("status", "")).startswith("unresolved_")
            and record.get("issue_id")
            and isinstance(record.get("source_paragraph_index"), int)
        },
    }


def _chunk_style_approved(db: Any, job_id: str, chunk_index: int) -> bool:
    """Backward-compatible boolean view of paragraph-level style admission."""
    return bool(_chunk_style_policy(db, job_id, chunk_index)["approved"])


def _chunk_memory_admission(
    db: Any,
    job_id: str,
    chunk_index: int,
    critique_threshold: float = 9.0,
    candidate_text: str = "",
) -> dict[str, Any]:
    """Separate continuity context from durable wording/style authority."""
    events = db.get_chunk_events(job_id, chunk_index)
    last_start = 0
    for index, event in enumerate(events):
        if event.get("event_type") == "chunk_started":
            last_start = index
    current_events = events[last_start:]
    final_quality = _canonical_final_quality_record(
        db, job_id, chunk_index, candidate_text
    )
    needs_review = _chunk_needs_review(db, job_id, chunk_index)
    reasons: list[str] = []
    if needs_review:
        reasons.append("unresolved_qa_review")

    if any(
        event.get("event_type") == "mqm_minor_only_deferred"
        for event in current_events
    ):
        reasons.append("deferred_mqm_advice")

    candidate_hash = (
        _candidate_text_hash(candidate_text) if candidate_text else ""
    )
    critiques = [
        event.get("payload", {}) or {}
        for event in current_events
        if event.get("event_type") == "critique_completed"
        and (
            not candidate_hash
            or str(
                (event.get("payload", {}) or {}).get(
                    "candidate_target_hash", ""
                )
            ) == candidate_hash
        )
    ]
    if critiques:
        latest = critiques[-1]
        if not bool(latest.get("valid", True)):
            reasons.append("invalid_final_critique")
        if int(final_quality.get("blocking_issue_count", 0) or 0):
            reasons.append("blocking_critique_issue")
        scores = latest.get("scores", {}) or {}
        try:
            average = float(scores.get("average", 0) or 0)
            accuracy = float(scores.get("accuracy", 0) or 0)
            fluency = float(scores.get("fluency", 0) or 0)
            terminology = float(scores.get("terminology", 0) or 0)
            register = float(scores.get("register", 0) or 0)
        except (TypeError, ValueError):
            average = accuracy = fluency = terminology = register = 0.0
        if average < float(critique_threshold):
            reasons.append("final_critique_below_configured_threshold")
        if accuracy < 8.0 or terminology < 8.0:
            reasons.append("semantic_dimension_below_memory_floor")
        if fluency < 8.0 or register < 8.0:
            reasons.append("persian_prose_dimension_below_memory_floor")
        grounded_unresolved = final_quality["unresolved_grounded_issue_ids"]
        if grounded_unresolved:
            reasons.append("unresolved_grounded_quality_issue")
    else:
        grounded_unresolved = []

    if not final_quality["durable_authority"] and not needs_review:
        reasons.append("final_quality_authority_withheld")

    if any(
        event.get("event_type") == "language_quality_review"
        for event in current_events
    ):
        reasons.append("objective_final_language_artifact")

    reasons = list(dict.fromkeys(reasons))
    hard_reasons = [
        reason for reason in reasons
        if reason in _DISQUALIFYING_RELIABILITY_REASONS
    ]
    advisory_reasons = [
        reason for reason in reasons
        if reason in _ADVISORY_RELIABILITY_REASONS
    ]
    unknown_reasons = [
        reason for reason in reasons
        if reason not in _DISQUALIFYING_RELIABILITY_REASONS
        and reason not in _ADVISORY_RELIABILITY_REASONS
    ]
    # New or misspelled policy reasons fail closed until explicitly classified.
    hard_reasons.extend(unknown_reasons)
    hard_reasons = list(dict.fromkeys(hard_reasons))
    durable_reliable = not hard_reasons
    return {
        "quality_approved": not needs_review,
        "long_term_reliable": durable_reliable,
        "short_term_trust": (
            "trusted" if durable_reliable else "advisory_review"
        ),
        "reliability_reasons": reasons,
        "disqualifying_reliability_reasons": hard_reasons,
        "advisory_reliability_reasons": advisory_reasons,
        "grounded_unresolved_issue_ids": [
            str(issue_id) for issue_id in grounded_unresolved if str(issue_id)
        ],
        "continuity_retained": True,
        "final_quality": final_quality,
    }


def _chapter_summary_memory_admission(
    db: Any,
    job_id: str,
    chunks: list[Chunk],
    boundary_index: int,
    *, contributing_indices: list[int] | None = None,
) -> dict[str, Any]:
    """Describe source-memory trust for a chapter summary without omitting it."""
    chapter_position = int(
        chunks[boundary_index].metadata.get("chapter_position", 1)
    )
    reasons: list[str] = []
    contributing = 0
    for index, chunk in enumerate(chunks[:boundary_index + 1]):
        if (index not in contributing_indices if contributing_indices is not None
                else int(chunk.metadata.get("chapter_position", 1)) != chapter_position):
            continue
        policies = [
            event.get("payload", {}) or {}
            for event in db.get_chunk_events(job_id, index)
            if event.get("event_type") == "memory_update_policy"
        ]
        if not policies:
            reasons.append("missing_memory_policy")
            continue
        contributing += 1
        policy = policies[-1]
        if not bool(policy.get("long_term_reliable", False)):
            policy_reasons = list(policy.get("reliability_reasons", []) or [])
            reasons.extend(policy_reasons or ["advisory_contributing_chunk"])
    reasons = list(dict.fromkeys(str(reason) for reason in reasons if str(reason)))
    return {
        "input_trust": (
            "reviewed_inputs" if contributing and not reasons else "advisory_inputs"
        ),
        "trust_reasons": reasons,
        "contributing_chunks": contributing,
        "context_retained": True,
    }


def _reconcile_committed_terminology(
    db: Any,
    job_id: str,
    chunk_index: int,
    memory_manager: MemoryManager,
    source_text: str,
    final_translation: str,
    *, chunk: Chunk | None = None,
) -> dict[str, Any]:
    """Promote only committed, source-grounded corrections into safe memory."""
    report: dict[str, Any] = {
        "reconciled": [],
        "aliases_added": [],
        "context_deferred": [],
        "skipped": [],
        "source_sha256": _candidate_text_hash(source_text),
        "candidate_target_hash": _candidate_text_hash(final_translation),
    }
    if chunk is not None and callable(getattr(db, "get_chunk_events", None)):
        from tarjomeh.memory.final_entities import reconcile_final_entities

        identity_text, identity = _canonical_chunk_paragraph_identity(chunk, final_translation)
        final_entities = reconcile_final_entities(
            memory_manager.proper_nouns, source_text, final_translation,
            chunk_index=chunk_index,
            paragraph_identity=identity if identity_text == final_translation else {},
            quality=_canonical_final_quality_record(db, job_id, chunk_index, final_translation),
            events=db.get_chunk_events(job_id, chunk_index),
        )
        if final_entities["records"]:
            report["final_entities"] = final_entities
            db.log_chunk_event(
                job_id, chunk_index, "final_entity_memory_reconciled", final_entities,
            )
    if _chunk_needs_review(db, job_id, chunk_index):
        report["policy"] = "skipped_unresolved_chunk"
        return report

    issues = {
        str(item.get("issue_id", "")): item
        for item in db.get_qa_issues(job_id, chunk_index)
        if str(item.get("issue_id", ""))
    }
    known = memory_manager.proper_nouns.all_nouns()
    for decision in db.get_issue_decisions(job_id, chunk_index):
        decision_payload = decision.get("payload", {})
        if not isinstance(decision_payload, dict):
            decision_payload = {}
        commit_status = str(
            decision_payload.get("commit_status", "")
        )
        if not commit_status.startswith("committed"):
            continue
        issue_id = str(decision.get("issue_id", ""))
        issue = issues.get(issue_id, {})
        category = str(issue.get("category", "")).strip().lower()
        if category not in {"accuracy", "terminology", "name"}:
            continue
        source_quote = " ".join(str(issue.get("source_quote", "")).split())
        current_persian_quote = " ".join(
            str(issue.get("current_persian_quote", "")).split()
        )
        matching_sources = [
            source for source in known
            if re.search(
                rf"(?<!\w){re.escape(source)}(?!\w)",
                source_quote,
                flags=re.IGNORECASE,
            )
            and re.search(
                rf"(?<!\w){re.escape(source)}(?!\w)",
                source_text,
                flags=re.IGNORECASE,
            )
        ]
        derived_source = False
        container_sources: list[str] = []
        if matching_sources:
            aligned_sources = [
                candidate for candidate in matching_sources
                if (
                    normalize_for_match(source_quote)
                    == normalize_for_match(candidate)
                )
                or (
                    normalize_for_match(known.get(candidate, ""))
                    and normalize_for_match(known.get(candidate, ""))
                    in normalize_for_match(current_persian_quote)
                )
                or re.search(
                    rf"(?<!\w){re.escape(candidate)}(?!\w)",
                    current_persian_quote,
                    flags=re.IGNORECASE,
                )
            ]
            if len(aligned_sources) != 1:
                report["context_deferred"].append({
                    "issue_id": issue_id,
                    "sources": sorted(matching_sources),
                    "reason": "accepted_correction_source_alignment_not_unique",
                })
                continue
            source = aligned_sources[0]
        else:
            quote_words = re.findall(r"[A-Za-z][A-Za-z'\-]*", source_quote)
            if not (
                1 <= len(quote_words) <= 4
                and len(source_quote) <= 80
                and re.fullmatch(
                    r"[A-Za-z][A-Za-z'\-]*(?:\s+[A-Za-z][A-Za-z'\-]*){0,3}",
                    source_quote,
                )
                and re.search(
                    rf"(?<!\w){re.escape(source_quote)}(?!\w)",
                    source_text,
                    re.IGNORECASE,
                )
            ):
                continue
            source = source_quote
            derived_source = True
            container_sources = [
                known_source for known_source in known
                if re.search(
                    rf"(?<!\w){re.escape(source_quote)}(?!\w)",
                    known_source,
                    re.IGNORECASE,
                )
                and re.search(
                    rf"(?<!\w){re.escape(known_source)}(?!\w)",
                    source_text,
                    re.IGNORECASE,
                )
            ]
        if category == "accuracy":
            quote_words = re.findall(r"[A-Za-z][A-Za-z'\-]*", source_quote)
            source_words = re.findall(r"[A-Za-z][A-Za-z'\-]*", source)
            if len(quote_words) > len(source_words) + 2:
                continue

        target_candidates = [
            str(
                decision.get("resulting_span", "")
                or decision_payload.get("resulting_span", "")
            ).strip(),
            str(issue.get("suggested_correction", "")).strip(),
        ]
        target = next((
            value for value in target_candidates
            if value
            and len(value) <= 120
            and "\n" not in value
            and not re.search(r"[.!?\u061f]", value)
            and len(re.findall(r"[\u0600-\u06ff]+", value)) <= 10
            and normalize_for_match(value) in normalize_for_match(final_translation)
        ), "")
        if not target:
            report["skipped"].append({
                "issue_id": issue_id,
                "source": source,
                "reason": "no_compact_committed_target_in_final_translation",
            })
            continue

        memory_category = (
            "term" if derived_source
            else memory_manager.proper_nouns.category_for(source)
        )
        entity_categories = {
            "person", "place", "institution", "organization",
            "publication", "product", "legal_instrument",
            "source_grounded_entity", "proper_noun",
        }
        scope_risks = automatic_terminology_risk_reasons(source, target)
        reusable = (
            is_safe_automatic_entity_mapping(
                source,
                target,
                memory_category,
                source_text,
                translation=final_translation,
            )
            if memory_category in entity_categories
            else is_reusable_terminology_mapping(source, target)
        )
        if requires_bounded_name_target(
            str(memory_category), source
        ) and not is_bounded_person_name_target(source, target):
            reusable = False
        if not reusable or (
            memory_category not in entity_categories and scope_risks
        ):
            report["context_deferred"].append({
                "issue_id": issue_id,
                "source": source,
                "target": target,
                "reason": "contextual_correction_not_reusable_as_global_term",
                "risk_reasons": scope_risks,
            })
            continue

        provenance = memory_manager.proper_nouns.provenance_for(source)
        if int(provenance.get("authority", 50)) >= 100:
            report["skipped"].append({
                "issue_id": issue_id,
                "source": source,
                "reason": "curated_authority_preserved",
            })
            continue
        outcome = memory_manager.proper_nouns.add_noun(
            source,
            target,
            category=memory_category,
            provenance="accepted_correction",
            evidence_key=(
                "review:"
                + hashlib.sha256(source_text.encode("utf-8")).hexdigest()[:16]
            ),
            context_independent=True,
            source_surface=source_quote,
            semantic_role=(
                "terminology_correction"
                if derived_source else category
            ),
            alignment_status="exact_local",
        )
        if outcome.get("action") in {"added", "replaced_lower_authority", "confirmed"}:
            report["reconciled"].append({"issue_id": issue_id, **outcome})
        elif outcome.get("action") == "context_deferred":
            report["context_deferred"].append({"issue_id": issue_id, **outcome})
        elif memory_manager.proper_nouns.add_alias(source, target):
            report["aliases_added"].append({
                "action": "alias_added",
                "issue_id": issue_id,
                "source": source,
                "target": target,
            })
        else:
            report["skipped"].append({"issue_id": issue_id, **outcome})
        if outcome.get("action") in {
            "added", "replaced_lower_authority", "confirmed"
        }:
            for container in container_sources:
                if memory_manager.proper_nouns.mark_context_conflict(
                    container,
                    corrected_source=source,
                    corrected_target=target,
                ):
                    report["context_deferred"].append({
                        "issue_id": issue_id,
                        "source": container,
                        "conflict_source": source,
                        "accepted_target": target,
                    })
    report["policy"] = (
        "Only committed compact, context-independent terminology corrections from "
        "review-clean chunks may supersede lower-authority automatic memory; "
        "sentence-specific corrections remain in continuity memory and curated "
        "mappings remain protected."
    )
    return report


def _advisory_terminology_consistency(
    memory_manager: MemoryManager,
    source_text: str,
    final_translation: str,
) -> dict[str, Any]:
    """Report established rendering drift without forcing an automatic edit."""
    checked: list[dict[str, Any]] = []
    inconsistent: list[dict[str, Any]] = []
    noun_state = memory_manager.proper_nouns.serialize()
    for source, target in (noun_state.get("nouns", {}) or {}).items():
        if memory_manager.proper_nouns.is_context_deferred(source):
            continue
        if not re.search(
            rf"(?<!\w){re.escape(source)}(?!\w)", source_text, re.IGNORECASE
        ):
            continue
        if term_occurs_only_in_citations(source_text, source):
            continue
        variants = [target] + memory_manager.proper_nouns.aliases_for(source)
        present = next((
            value for value in variants
            if value and target_present(value, final_translation)
        ), "")
        evidence = {
            "source": source,
            "expected": target,
            "matched_variant": present,
            "provenance": memory_manager.proper_nouns.provenance_for(source),
        }
        checked.append(evidence)
        if not present:
            inconsistent.append(evidence)
    return {
        "checked_count": len(checked),
        "inconsistent_count": len(inconsistent),
        "inconsistencies": inconsistent[:50],
        "policy": (
            "Advisory evidence only; no translation is rewritten. Curated glossary "
            "compliance remains the mandatory terminology authority."
        ),
    }


def _chunk_review_reason_payload(
    db: Any,
    job_id: str,
    chunk_index: int,
) -> dict[str, Any] | None:
    """Build one explicit review summary from the current chunk attempt."""
    events = db.get_chunk_events(job_id, chunk_index)
    last_start = 0
    for index, event in enumerate(events):
        if event.get("event_type") == "chunk_started":
            last_start = index
    current = events[last_start:]
    reason_map = {
        "critique_needs_review": "quality_disagreement",
        "qa_unavailable": "qa_unavailable",
        "integrity_edit_rejected": "automatic_edit_rejected",
        "integrity_final_failed": "final_integrity_failed",
        "language_quality_review": "final_language_quality_risk",
        "back_translation_flagged": "back_translation_risk",
        "glossary_needs_review": "glossary_noncompliance",
    }
    reasons: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for event in current:
        event_type = str(event.get("event_type", ""))
        payload = event.get("payload", {}) or {}
        if event_type == "chunk_review_required":
            existing = list(payload.get("reasons", []) or [])
            if not existing and payload.get("reason"):
                existing = [{
                    "reason": str(payload.get("reason")),
                    "detail": str(payload.get("detail") or ""),
                    "source_event": event_type,
                }]
            for item in existing:
                reason = str(item.get("reason", "")).strip()
                detail = str(item.get("detail", "")).strip()
                if reason and (reason, detail) not in seen:
                    seen.add((reason, detail))
                    reasons.append({
                        "reason": reason,
                        "detail": detail,
                        "source_event": str(
                            item.get("source_event") or event_type
                        ),
                    })
            continue
        reason = reason_map.get(event_type)
        if not reason:
            continue
        detail = str(
            payload.get("review_reason")
            or payload.get("component")
            or payload.get("stage")
            or ""
        )
        key = (reason, detail)
        if key in seen:
            continue
        seen.add(key)
        reasons.append({
            "reason": reason,
            "detail": detail,
            "source_event": event_type,
        })
    if not reasons:
        return None
    return {
        "reasons": reasons,
        "reason_codes": [item["reason"] for item in reasons],
        "translation_available": True,
        "automatic_pipeline_continued": True,
        "human_review_required": True,
    }


def _explicit_chunk_review_payload(
    reason: str,
    *,
    detail: str = "",
    message: str = "",
    **evidence: Any,
) -> dict[str, Any]:
    """Build the canonical review schema for direct review decisions."""
    item = {
        "reason": str(reason).strip() or "unspecified",
        "detail": str(detail).strip(),
        "source_event": "chunk_review_required",
    }
    return {
        "reason": item["reason"],
        "reason_codes": [item["reason"]],
        "reasons": [item],
        "message": message,
        "translation_available": True,
        "automatic_pipeline_continued": True,
        "human_review_required": True,
        **evidence,
    }


def _ensure_chunk_review_reason(
    db: Any,
    job_id: str,
    chunk_index: int,
) -> dict[str, Any] | None:
    """Persist a canonical reason once for each current chunk attempt."""
    payload = _chunk_review_reason_payload(db, job_id, chunk_index)
    if payload is None:
        return None
    events = db.get_chunk_events(job_id, chunk_index)
    last_start = 0
    for index, event in enumerate(events):
        if event.get("event_type") == "chunk_started":
            last_start = index
    summaries = [
        event for event in events[last_start:]
        if event.get("event_type") == "chunk_review_required"
    ]
    if not summaries or summaries[-1].get("payload") != payload:
        db.log_chunk_event(
            job_id, chunk_index, "chunk_review_required", payload
        )
    return payload


def _compliance_report_for_event(report: Any) -> dict[str, Any]:
    violations = []
    for violation in getattr(report, "violations", []):
        violations.append({
            "term": getattr(violation, "term", ""),
            "expected": getattr(violation, "expected", ""),
            "actual": getattr(violation, "actual", ""),
            "status": getattr(violation, "status", ""),
            "chunk_location": getattr(violation, "chunk_location", ""),
        })
    return {
        "compliant": bool(getattr(report, "compliant", False)),
        "total_checked": int(getattr(report, "total_checked", 0)),
        "citation_exemptions": list(
            getattr(report, "citation_exemptions", []) or []
        ),
        "violation_count": len(violations),
        "violations": violations,
    }


class ParagraphIdentityError(ValueError):
    """Raised when a chunk translation violates strict paragraph identity.

    A ValueError subclass so existing handlers keep working unchanged.
    """


def _used_paragraph_protocol(chunk: Chunk) -> bool:
    """Whether *chunk* was actually translated under the marker protocol.

    Mirrors ``use_paragraph_protocol`` in ``_translate_single_chunk`` exactly:
    ``encode_paragraphs`` emits one marker per ``split_paragraphs`` element, so
    ``len(split_paragraphs(text)) > 1`` is the same condition.

    This alignment is the whole fix. Translation applies the protocol only when
    a chunk has MORE THAN ONE paragraph, but assembly used to enforce strict
    identity whenever paragraph_protocol_version was set -- which SemanticChunker
    sets on EVERY chunk. So a single-paragraph chunk was translated with no
    markers, no protocol instruction and no repair pass, then judged as if it
    had them. A model returning that one paragraph as two blank-line-separated
    blocks aborted the run after all LLM spend.
    """
    raw_version = chunk.metadata.get("paragraph_protocol_version", 0)
    # A non-integer version falls back to 0, i.e. NOT strict. That is the
    # fail-safe direction: lenient alignment degrades, strict alignment aborts.
    version = raw_version if isinstance(raw_version, int) else 0
    return bool(len(_chunk_source_paragraphs(chunk)) > 1 and version >= 1)


def _align_chunk_translation(
    *,
    original_paragraphs: list[Any],
    para_indices: list[int],
    tgt_paras: list[str],
    chunk_translation: str,
    strict_paragraph_identity: bool = False,
) -> list[tuple[int, str]]:
    """Align translated paragraphs to source paragraph ids, protecting headings.

    LLMs sometimes obey the paragraph count but omit a short heading at the
    start of a chunk. Without this guard, the first body paragraph becomes a
    DOCX heading and the real heading disappears.
    """
    has_heading = any(
        pid < len(original_paragraphs)
        and original_paragraphs[pid].heading_level is not None
        for pid in para_indices
    )
    if strict_paragraph_identity:
        if len(para_indices) != len(tgt_paras):
            raise ParagraphIdentityError(
                "Stable paragraph identity failed during assembly: "
                f"expected {len(para_indices)}, received {len(tgt_paras)}."
            )
        return list(zip(para_indices, tgt_paras))
    if not has_heading:
        if len(para_indices) == len(tgt_paras):
            return list(zip(para_indices, tgt_paras))

        src_paras_chunk = [
            original_paragraphs[pid].text.strip()
            for pid in para_indices
            if pid < len(original_paragraphs)
        ]
        weights = [len(s) for s in src_paras_chunk]
        parts = _distribute_translation(chunk_translation, len(para_indices), weights)
        return list(zip(para_indices, parts))

    aligned: list[tuple[int, str]] = []
    body_indices: list[int] = []
    target_pos = 0

    for pid in para_indices:
        if pid >= len(original_paragraphs):
            continue
        orig_para = original_paragraphs[pid]
        if orig_para.heading_level is None:
            body_indices.append(pid)
            continue

        candidate = tgt_paras[target_pos] if target_pos < len(tgt_paras) else ""
        if _looks_like_heading_translation(candidate, orig_para.text):
            aligned.append((pid, candidate))
            target_pos += 1
        else:
            aligned.append((pid, _fallback_heading_translation(orig_para.text)))

    remaining_targets = tgt_paras[target_pos:]
    if body_indices:
        if len(remaining_targets) == len(body_indices):
            body_parts = remaining_targets
        else:
            body_text = "\n\n".join(remaining_targets).strip()
            body_weights = [
                len(original_paragraphs[pid].text.strip())
                for pid in body_indices
                if pid < len(original_paragraphs)
            ]
            body_parts = _distribute_translation(body_text, len(body_indices), body_weights)
        aligned.extend(zip(body_indices, body_parts))
    elif remaining_targets and aligned:
        pid, current = aligned[-1]
        aligned[-1] = (pid, f"{current}\n\n" + "\n\n".join(remaining_targets))

    order = {pid: i for i, pid in enumerate(para_indices)}
    aligned.sort(key=lambda item: order.get(item[0], 10**9))
    return aligned


class PipelineResult:
    """The result returned upon successful pipeline completion."""

    def __init__(self, output_path: Path, total_chunks: int, duration: float, warnings: list[str] | None = None) -> None:
        self.output_path = output_path
        self.total_chunks = total_chunks
        self.duration = duration
        self.warnings = warnings or []

    @property
    def duration_str(self) -> str:
        minutes, seconds = divmod(int(self.duration), 60)
        return f"{minutes}m {seconds}s"


class TranslationPipeline:
    """The main entry point for running a translation job.

    Coordinates document parsing, chunking, LLM execution stages, and final file export.
    """

    def __init__(
        self,
        config: TarjomehConfig,
        *,
        worker_id: str | None = None,
    ) -> None:
        self.config = config
        self.llm_client = LLMClient(config)
        self.critic_client = self._build_critic_client(config)
        self.db = JobDatabase()
        self.current_job_id: str | None = None
        self.worker_id = worker_id or uuid.uuid4().hex
        self._worker_claimed = False
        self._worker_stage = "created"
        self._worker_chunk_index: int | None = None
        self._llm_observation_lock = threading.Lock()
        self._active_llm_calls: dict[tuple[str, int, str, int], dict[str, Any]] = {}
        self._lease_heartbeat_stop = threading.Event()
        self._lease_heartbeat_thread: threading.Thread | None = None
        self._async_loop: Any = None
        self._async_thread: threading.Thread | None = None
        self._async_loop_lock = threading.Lock()
        self._async_loop_ready = threading.Event()
        self._closed = False
        observed: set[int] = set()
        for client in (self.llm_client, self.critic_client):
            if id(client) not in observed:
                client.set_attempt_observer(self._record_llm_attempt)
                client.set_start_observer(self._record_llm_attempt)
                observed.add(id(client))

    def _record_llm_attempt(self, event: dict[str, Any]) -> None:
        """Persist sanitized provider completion evidence for the active job."""
        observation_lock = getattr(self, "_llm_observation_lock", None)
        if observation_lock is None:
            # Recovery tools and focused tests may construct a pipeline without
            # running the full client-building constructor.
            observation_lock = threading.Lock()
            self._llm_observation_lock = observation_lock
        if not hasattr(self, "_active_llm_calls"):
            self._active_llm_calls = {}
        payload = dict(event)
        quality_context = _QUALITY_ATTEMPT_CONTEXT.get()
        if quality_context:
            payload["quality_attempt_context"] = dict(quality_context)
        job_id = payload.pop("job_id", None) or self.current_job_id
        chunk_index = payload.pop("chunk_index", None)
        if not job_id:
            return
        if chunk_index is not None:
            payload["db_chunk_index"] = int(chunk_index)
            payload["ui_chunk_number"] = int(chunk_index) + 1
        payload["worker_stage_before_event"] = getattr(
            self, "_worker_stage", "unknown"
        )
        self._worker_heartbeat(
            str(payload.get("operation", "llm_call")),
            int(chunk_index) if chunk_index is not None else None,
        )
        payload["worker_id"] = self.worker_id
        phase = str(payload.pop("phase", ""))
        operation = str(payload.get("operation", "llm")).strip() or "llm"
        attempt = int(payload.get("attempt", 1) or 1)
        call_key = (
            str(job_id),
            int(chunk_index) if chunk_index is not None else -1,
            operation,
            attempt,
        )
        if phase == "started":
            with observation_lock:
                self._active_llm_calls[call_key] = {
                    "job_id": str(job_id),
                    "chunk_index": call_key[1],
                    "operation": operation,
                    "attempt": attempt,
                    "started_monotonic": time.monotonic(),
                    "last_progress_monotonic": time.monotonic(),
                }
            self._worker_heartbeat(
                f"llm:{operation}:attempt-{attempt}",
                int(chunk_index) if chunk_index is not None else None,
            )
            self.db.log_chunk_event(
                job_id,
                int(chunk_index) if chunk_index is not None else -1,
                "llm_call_started",
                payload,
            )
            return
        with observation_lock:
            active_call = self._active_llm_calls.pop(call_key, None)
        if active_call is not None:
            payload["observed_elapsed_seconds"] = round(
                max(
                    0.0,
                    time.monotonic()
                    - float(active_call.get("started_monotonic", 0.0) or 0.0),
                ),
                3,
            )
        if chunk_index is None:
            # Keep the human-readable log while also retaining the full
            # sanitized evidence used by VPS audits and QA diagnostics.
            self.db.log_chunk_event(
                job_id,
                -1,
                "llm_call_attempt",
                payload,
            )
            self.db.log_event(
                job_id,
                "INFO" if payload.get("success") else "WARNING",
                "LLM {operation} attempt {attempt}/{max_attempts}: {result}".format(
                    operation=payload.get("operation", "completion"),
                    attempt=payload.get("attempt", 1),
                    max_attempts=payload.get("max_attempts", 1),
                    result=(
                        payload.get("finish_reason") or "completed"
                        if payload.get("success")
                        else payload.get("failure_reason", "failed")
                    ),
                ),
            )
            return
        self.db.log_chunk_event(
            job_id,
            int(chunk_index),
            "llm_call_attempt",
            payload,
        )

    def _worker_heartbeat(
        self,
        stage: str,
        chunk_index: int | None = None,
    ) -> None:
        """Refresh this pipeline's durable ownership without changing job state."""
        self._worker_stage = stage
        self._worker_chunk_index = chunk_index
        current_job_id = getattr(self, "current_job_id", None)
        worker_claimed = bool(getattr(self, "_worker_claimed", False))
        if not current_job_id or not worker_claimed:
            return
        self.db.heartbeat_worker(
            current_job_id,
            getattr(self, "worker_id", ""),
            stage=stage,
            chunk_index=chunk_index,
        )

    def _start_lease_heartbeat(self, interval_seconds: float = 30.0) -> None:
        """Keep ownership live while a provider call or parser stage is busy."""
        existing = getattr(self, "_lease_heartbeat_thread", None)
        if existing is not None and existing.is_alive():
            return
        stop = getattr(self, "_lease_heartbeat_stop", None)
        if stop is None:
            stop = threading.Event()
            self._lease_heartbeat_stop = stop
        stop.clear()

        def maintain_lease() -> None:
            while not stop.wait(max(0.01, interval_seconds)):
                job_id = getattr(self, "current_job_id", None)
                claimed = bool(getattr(self, "_worker_claimed", False))
                if not job_id or not claimed:
                    return
                try:
                    self.db.heartbeat_worker(
                        job_id,
                        getattr(self, "worker_id", ""),
                        stage=getattr(self, "_worker_stage", "working"),
                        chunk_index=getattr(self, "_worker_chunk_index", None),
                    )
                    now = time.monotonic()
                    progress: list[tuple[int, dict[str, Any]]] = []
                    with self._llm_observation_lock:
                        for active in self._active_llm_calls.values():
                            started = float(
                                active.get("started_monotonic", now) or now
                            )
                            last = float(
                                active.get("last_progress_monotonic", started)
                                or started
                            )
                            if now - last < 120.0:
                                continue
                            active["last_progress_monotonic"] = now
                            active_chunk = active.get("chunk_index", -1)
                            progress.append((
                                int(active_chunk) if active_chunk is not None else -1,
                                {
                                    "operation": active.get("operation", "llm"),
                                    "attempt": int(
                                        active.get("attempt", 1) or 1
                                    ),
                                    "elapsed_seconds": round(now - started, 1),
                                    "worker_id": getattr(self, "worker_id", ""),
                                    "message": (
                                        "The provider call is still in progress; "
                                        "the worker lease remains healthy."
                                    ),
                                },
                            ))
                    for progress_chunk, progress_payload in progress:
                        self.db.log_chunk_event(
                            job_id,
                            progress_chunk,
                            "llm_call_in_progress",
                            progress_payload,
                        )
                except Exception:
                    logger.debug(
                        "Background worker heartbeat failed",
                        exc_info=True,
                    )

        thread = threading.Thread(
            target=maintain_lease,
            name=f"tarjomeh-lease-{getattr(self, 'worker_id', '')[:8]}",
            daemon=True,
        )
        self._lease_heartbeat_thread = thread
        thread.start()

    def _stop_lease_heartbeat(self) -> None:
        """Stop the lease keeper before releasing this worker generation."""
        stop = getattr(self, "_lease_heartbeat_stop", None)
        if stop is not None:
            stop.set()
        thread = getattr(self, "_lease_heartbeat_thread", None)
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        self._lease_heartbeat_thread = None

    def _pause_if_requested(
        self,
        job_id: str,
        *,
        stage: str,
        chunk_index: int | None = None,
    ) -> None:
        """Acknowledge pause only at a transaction-safe pipeline boundary."""
        job = self.db.get_job(job_id) or {}
        status = str(job.get("raw_status") or job.get("status") or "")
        if (stage == "chunk_start" and status == JobStatus.PAUSED
                and getattr(self, "_manual_start_paused", False)):
            lease = self.db.get_worker_lease(job_id) or {}
            if lease.get("worker_id") == self.worker_id and not lease.get("pause_requested_at"):
                self._worker_heartbeat(stage, chunk_index)
                return
        if status not in {JobStatus.PAUSING, JobStatus.PAUSED}:
            self._worker_heartbeat(stage, chunk_index)
            return
        if not bool(getattr(self, "_worker_claimed", False)):
            raise PipelinePausedException("Job paused cooperatively")
        acknowledged = self.db.acknowledge_job_pause(
            job_id,
            getattr(self, "worker_id", ""),
            stage=stage,
            chunk_index=chunk_index,
        )
        if acknowledged:
            self.db.log_chunk_event(
                job_id,
                chunk_index if chunk_index is not None else -1,
                "worker_pause_acknowledged",
                {
                    "worker_id": getattr(self, "worker_id", ""),
                    "stage": stage,
                    "chunk_index": chunk_index,
                    "message": (
                        "The owning worker acknowledged pause at an atomic "
                        "checkpoint."
                    ),
                },
            )
        raise PipelinePausedException("Job paused cooperatively")

    def _build_critic_client(self, config: TarjomehConfig) -> LLMClient:
        """Build the judge client for critique / back-translation QA.

        When ``[llm.critic]`` is active, a second :class:`LLMClient` is
        constructed against the critic model so translations are graded by an
        independent (ideally stronger) judge instead of the model scoring its
        own output. Unset critic fields inherit from the main ``[llm]`` block.
        Falls back to the translator client when the critic is not configured.
        """
        critic = getattr(config.llm, "critic", None)
        if critic is None or not critic.is_active:
            return self.llm_client

        import copy
        critic_config = copy.deepcopy(config)
        if critic.provider:
            critic_config.llm.provider = critic.provider
        if critic.model:
            critic_config.llm.model = critic.model
            # Ollama reads its model name from llm.ollama.model
            critic_config.llm.ollama.model = critic.model
        if any(k.strip() for k in critic.api_keys):
            critic_config.llm.openrouter.api_keys = list(critic.api_keys)
        if critic.api_base.strip():
            # Judge can use a different endpoint than the translator
            # (e.g. translator via 9router, judge via OpenRouter directly).
            critic_config.llm.openrouter.api_base = critic.api_base.strip()
        critic_config.llm.temperature = critic.temperature
        # Critic recovery is independent from translator recovery. Predictive
        # sizing may change only the allowance; bounded follow-ups use these.
        critic_config.llm.recovery.model = critic.recovery_model.strip()
        critic_config.llm.recovery.max_attempts = critic.recovery_max_attempts
        critic_config.llm.recovery.max_tokens = max(
            critic_config.llm.max_tokens,
            critic.recovery_max_tokens,
        )
        critic_config.llm.recovery.expanded_final_attempt = True

        logger.info(
            "Critic model active: %s via %s (translator: %s)",
            critic_config.llm.model if critic_config.llm.provider == "openrouter"
            else critic_config.llm.ollama.model,
            critic_config.llm.provider,
            config.llm.model,
        )
        return LLMClient(critic_config)

    def _get_parser(self, file_path: Path) -> BaseParser:
        """Resolve and instantiate the correct parser for the file extension."""
        suffix = file_path.suffix.lower()
        if suffix not in EXTENSION_PARSER_MAP:
            raise ValueError(f"Unsupported file format: {suffix}")

        import importlib
        module_path, class_name = EXTENSION_PARSER_MAP[suffix].rsplit(".", 1)
        module = importlib.import_module(module_path)
        parser_cls = getattr(module, class_name)
        return parser_cls()

    def _send_webhook(self, event: str, message: str, status: str) -> None:
        """Send webhook notification for pipeline status updates."""
        url = self.config.notifications.webhook_url
        if not url:
            return

        if status == JobStatus.COMPLETED and not self.config.notifications.notify_on_complete:
            return
        if status in (JobStatus.FAILED, JobStatus.PAUSED_ERROR) and not self.config.notifications.notify_on_error:
            return

        try:
            import httpx
            payload = {
                "event": event,
                "job_id": self.current_job_id,
                "status": status,
                "message": message,
                "timestamp": datetime.utcnow().isoformat(),
            }
            httpx.post(url, json=payload, timeout=5.0)
        except Exception as e:
            logger.warning("Failed to send pipeline webhook: %s", e)

    def _run_async(self, coro: Any) -> Any:
        """Run a coroutine on the pipeline's single owned event loop.

        One loop per operation defeats HTTP connection pooling and can bind a
        cached ``AsyncClient`` to a loop that has already been destroyed.  A
        dedicated loop also works when the caller already owns an event loop
        (ASGI, notebooks) without nesting ``run_until_complete``.
        """
        import asyncio

        if not hasattr(self, "_async_loop_lock"):
            self._async_loop = None
            self._async_thread = None
            self._async_loop_lock = threading.Lock()
            self._async_loop_ready = threading.Event()
            self._closed = False
        with self._async_loop_lock:
            if self._closed:
                close_coro = getattr(coro, "close", None)
                if callable(close_coro):
                    close_coro()
                raise RuntimeError("TranslationPipeline is closed.")
            if self._async_loop is None:
                loop = asyncio.new_event_loop()
                self._async_loop = loop
                self._async_loop_ready.clear()

                def run_loop() -> None:
                    asyncio.set_event_loop(loop)
                    self._async_loop_ready.set()
                    try:
                        loop.run_forever()
                    finally:
                        pending = asyncio.all_tasks(loop)
                        for task in pending:
                            task.cancel()
                        if pending:
                            loop.run_until_complete(
                                asyncio.gather(*pending, return_exceptions=True)
                            )
                        loop.run_until_complete(loop.shutdown_asyncgens())
                        loop.close()

                self._async_thread = threading.Thread(
                    target=run_loop,
                    name="tarjomeh-async",
                    daemon=True,
                )
                self._async_thread.start()
            loop = self._async_loop

        self._async_loop_ready.wait()
        return asyncio.run_coroutine_threadsafe(coro, loop).result()

    def _prepare_book_research(
        self,
        job_id: str,
        document: Document,
        progress_callback: Callable[[str, float, str], None] | None = None,
    ) -> dict[str, Any] | None:
        """Load or run the opt-in, one-time review-only research pass."""
        from tarjomeh.context.book_term_candidates import collect_book_term_candidates

        artifact = self.db.get_job_artifact(job_id, "book_research")
        if artifact is not None or not self.config.translation.enable_book_research:
            artifact = artifact or {"status": "disabled", "terms": []}
            if "source_term_candidates_version" not in artifact:
                existing = {
                    str(term.get("source", "")).casefold()
                    for term in artifact.get("terms", []) if isinstance(term, dict)
                }
                artifact["terms"].extend(
                    term for term in collect_book_term_candidates(document)
                    if term["source"].casefold() not in existing
                )
                artifact["source_term_candidates_version"] = 1
                self.db.save_job_artifact(job_id, "book_research", artifact)
            if artifact.get("status") != "disabled":
                from tarjomeh.context.book_researcher import BookResearcher

                projection = BookResearcher.project_cached_context(
                    artifact, book_title=document.title,
                    publication_evidence=BookResearcher._publication_metadata_evidence(document),
                )
                self.db.save_job_artifact(job_id, "research_context_projection", projection)
                artifact = {**artifact, "current_context_projection": projection}
            return artifact

        if progress_callback:
            progress_callback(
                "Research",
                0.08,
                "Researching book context and terminology suggestions...",
            )
        from tarjomeh.context.book_researcher import BookResearcher

        result = self._run_async(
            BookResearcher(self.config, self.llm_client).research(document)
        )
        artifact = result.to_dict()
        artifact["book_title"] = document.title
        existing = {
            str(term.get("source", "")).casefold()
            for term in artifact.get("terms", []) if isinstance(term, dict)
        }
        artifact["terms"].extend(
            term for term in collect_book_term_candidates(document)
            if term["source"].casefold() not in existing
        )
        artifact["source_term_candidates_version"] = 1
        self.db.save_job_artifact(job_id, "book_research", artifact)
        projection = BookResearcher.project_cached_context(
            artifact, book_title=document.title,
            publication_evidence=BookResearcher._publication_metadata_evidence(document),
        )
        self.db.save_job_artifact(job_id, "research_context_projection", projection)
        artifact = {**artifact, "current_context_projection": projection}
        if artifact.get("status") in {
            "completed", "completed_without_suggestions", "degraded", "partial"
        }:
            status = artifact.get("status")
            self.db.log_event(
                job_id,
                "WARNING" if status in {"degraded", "partial"} else "INFO",
                f"Book research {status} with "
                f"{len(artifact.get('terms', []))} reviewable suggestion(s) "
                f"and {len(artifact.get('sources', []))} source result(s).",
            )
        else:
            self.db.log_event(
                job_id,
                "WARNING",
                "Book research failed; translation will continue without a seed. "
                + str(artifact.get("error", "")),
            )
        return artifact

    def close(self) -> None:
        """Release HTTP resources held by the translator and critic clients.

        close()/aclose() previously had zero call sites anywhere in src/, so
        every job leaked its connection pools for the process lifetime.
        """
        if getattr(self, "_closed", False):
            return

        self._stop_lease_heartbeat()

        if (
            getattr(self, "_worker_claimed", False)
            and getattr(self, "current_job_id", None)
        ):
            try:
                job = self.db.get_job(self.current_job_id) or {}
                reason = str(
                    job.get("raw_status") or job.get("status") or "closed"
                )
                self.db.release_worker(
                    self.current_job_id,
                    self.worker_id,
                    reason=reason,
                )
                self._worker_claimed = False
            except Exception:
                logger.debug("Worker lease release failed", exc_info=True)

        seen: set[int] = set()
        for client in (
            getattr(self, "llm_client", None),
            getattr(self, "critic_client", None),
        ):
            # _build_critic_client returns self.llm_client when the critic is
            # disabled, so the same object can appear twice.
            if client is None or id(client) in seen:
                continue
            seen.add(id(client))
            try:
                self._run_async(client.aclose())
            except Exception:
                logger.debug("Async client close failed", exc_info=True)
            try:
                client.close()
            except Exception:
                logger.debug("Sync client close failed", exc_info=True)

        if not hasattr(self, "_async_loop_lock"):
            self._async_loop = None
            self._async_thread = None
            self._async_loop_lock = threading.Lock()
            self._async_loop_ready = threading.Event()
        with self._async_loop_lock:
            self._closed = True
            loop = self._async_loop
            thread = self._async_thread
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(loop.stop)
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=10.0)

    def __enter__(self) -> TranslationPipeline:
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()

    @staticmethod
    def _chunk_fingerprint(text: str) -> str:
        """Whitespace-insensitive fingerprint of chunk source text."""
        normalized = " ".join((text or "").split())
        return hashlib.sha256(normalized.encode("utf-8")).hexdigest()

    def _verify_resume_alignment(self, job_id: str, chunks: list[Chunk]) -> None:
        """Refuse to resume when the input no longer matches the saved chunks.

        Completed translations are reused by chunk index alone, so a source
        edit between pause and resume would silently attach translation N to
        different source text. Fail loudly instead of corrupting the book.
        """
        saved = {
            int(record["chunk_index"]): (record.get("text") or "")
            for record in self.db.get_chunks(job_id)
        }
        if not saved:
            return

        mismatched = [
            idx for idx, text in sorted(saved.items())
            if idx < len(chunks)
            and self._chunk_fingerprint(text)
            != self._chunk_fingerprint(chunks[idx].text)
        ]
        dropped = sorted(idx for idx in saved if idx >= len(chunks))
        added = max(0, len(chunks) - len(saved))
        if not mismatched and not dropped and not added:
            return

        message = (
            "Cannot resume: the input document no longer matches the chunks "
            f"saved for this job (saved={len(saved)} current={len(chunks)} "
            f"mismatched={mismatched[:10]} dropped={dropped[:10]} "
            f"added={added}). Resuming would attach existing translations to "
            "different source text. Restore the original input file, or start "
            "a new job."
        )
        self.db.log_event(job_id, "ERROR", message)
        self.db.update_job_status(job_id, JobStatus.PAUSED_ERROR, message)
        raise ResumeSourceMismatchError(message)

    def run(
        self,
        input_path: Path,
        output_path: Path | None = None,
        job_id: str | None = None,
        progress_callback: Callable[[str, float, str], None] | None = None,
    ) -> PipelineResult:
        """Execute the translation pipeline on the input document."""
        t0 = time.monotonic()
        input_path = Path(input_path)
        self.warnings = []

        # 1. Establish Job ID and Database Record
        is_resume = False
        if job_id:
            self.current_job_id = job_id
            job_record = self.db.get_job(job_id)
            if job_record:
                is_resume = True
                logger.info("Resuming existing job: %s", job_id)
            else:
                logger.info("Starting new job with supplied ID: %s", job_id)
                self.db.create_job(
                    job_id, input_path, self.config.to_dict(redact_secrets=True)
                )
        else:
            self.current_job_id = uuid.uuid4().hex[:12]
            self.db.create_job(
                self.current_job_id,
                input_path,
                self.config.to_dict(redact_secrets=True),
            )

        job_id = self.current_job_id
        lease = self.db.claim_worker(job_id, self.worker_id)
        if not lease.get("acquired"):
            owner = lease.get("worker", {}) or {}
            raise JobWorkerBusyError(
                "Another live worker owns this job "
                f"(worker={owner.get('worker_id', 'unknown')}, "
                f"stage={owner.get('stage', 'unknown')})."
            )
        self._worker_claimed = True
        self._record_settings_diagnostics(job_id)
        if not is_resume:
            self.db.save_job_artifact(job_id, "quality_policy_v2085", {"version": 1})
        self._start_lease_heartbeat()
        self.db.log_chunk_event(job_id, -1, "worker_claimed", {
            "worker_id": self.worker_id,
            "reclaimed": bool(lease.get("reclaimed")),
            "renewed": bool(lease.get("renewed")),
            "previous_worker": lease.get("previous_worker", {}),
        })
        # create_job() writes PENDING and only the resume branch used to write
        # RUNNING, so a fresh job stayed PENDING for its entire life. Both
        # render identically in the UI, which hid the difference. Mark every
        # path explicitly.
        self.db.update_job_status(job_id, JobStatus.RUNNING)
        self._worker_heartbeat("starting")

        # OCR runs AFTER the job record exists, so jobs.input_path holds the
        # ORIGINAL file (resume could not find the old temp path), and the
        # derived PDF lands in a durable, job-scoped directory instead of a
        # tempfile.mkdtemp() that nothing ever removed.
        if input_path.suffix.lower() == ".pdf" and getattr(
            self.config.pdf, "enable_ocr", False
        ):
            ocr_artifact = self.db.get_job_artifact(job_id, "ocr_output") or {}
            ocr_cached_path = (
                Path(ocr_artifact["path"]) if ocr_artifact.get("path") else None
            )
            if ocr_cached_path is not None and ocr_cached_path.is_file():
                logger.info("Reusing existing OCR output for job %s", job_id)
                input_path = ocr_cached_path
            else:
                if progress_callback:
                    progress_callback(
                        "Ingestion", 0.02, "Running OCR Preprocessing..."
                    )
                from tarjomeh.parsers.ocr_preprocessor import OCRPreprocessor

                ocr_processor = OCRPreprocessor(
                    output_dir=Path("jobs") / "ocr" / job_id
                )
                input_path = ocr_processor.preprocess(input_path)
                self.db.save_job_artifact(job_id, "ocr_output", {
                    "path": str(input_path),
                })

        # Determine default output path if not provided
        if output_path is None:
            fmt = self.config.output.format.lower()
            extension = _output_extension(fmt)
            output_path = input_path.parent / f"{input_path.stem}_translated.{extension}"
        else:
            output_path = Path(output_path)

        # 2. Parse and Chunk
        if progress_callback:
            progress_callback("Ingestion", 0.05, "Parsing document...")

        document: Document
        research_document: Document
        chunks: list[Chunk]

        if is_resume:
            # Reconstruct document structure and loaded chunks from DB
            parser = self._get_parser(input_path)
            structure_artifact = self.db.get_job_artifact(
                job_id, "document_structure_version"
            ) or {}
            structure_version = int(structure_artifact.get("version", 1))
            if hasattr(parser, "structure_version"):
                parser.structure_version = structure_version
            document = parser.parse(input_path)
            build_chapter_manifest(document)
            research_document = document
            document = apply_chapter_selection(
                document, self.config.translation.chapter_selection
            )
            
            # Re-generate chunks to match indices
            def token_counter(text: str) -> int:
                return self.llm_client.count_tokens(text)

            if self.config.chunking.strategy == "semantic":
                chunker = SemanticChunker(
                    max_tokens=self.config.chunking.max_chunk_tokens,
                    overlap_sentences=self.config.chunking.overlap_sentences,
                    token_counter=token_counter
                )
            else:
                chunker = FixedChunker(
                    max_tokens=self.config.chunking.max_chunk_tokens,
                    token_counter=token_counter
                )
            chunks = chunker.chunk(document)
            # Translations below are reused by chunk index alone. Verify the
            # source still matches before trusting any of them.
            self._verify_resume_alignment(job_id, chunks)
        else:
            # Fresh parse and chunk
            parser = self._get_parser(input_path)
            document = parser.parse(input_path)
            structure_version = int(getattr(parser, "structure_version", 1))
            self.db.save_job_artifact(job_id, "document_structure_version", {
                "version": structure_version,
                "parser": type(parser).__name__,
            })
            chapter_manifest = build_chapter_manifest(document)
            research_document = document
            self.db.save_job_artifact(job_id, "chapter_manifest", {
                "chapters": chapter_manifest,
                "selected_positions": list(
                    self.config.translation.chapter_selection
                ),
                "stop_after_chapter": self.config.translation.stop_after_chapter,
                "pause_after_each_chapter": (
                    self.config.translation.pause_after_each_chapter
                ),
            })
            document = apply_chapter_selection(
                document, self.config.translation.chapter_selection
            )

            def token_counter(text: str) -> int:
                return self.llm_client.count_tokens(text)

            if self.config.chunking.strategy == "semantic":
                chunker = SemanticChunker(
                    max_tokens=self.config.chunking.max_chunk_tokens,
                    overlap_sentences=self.config.chunking.overlap_sentences,
                    token_counter=token_counter
                )
            else:
                chunker = FixedChunker(
                    max_tokens=self.config.chunking.max_chunk_tokens,
                    token_counter=token_counter
                )
            chunks = chunker.chunk(document)
            self.db.save_chunks(job_id, chunks)

        attach_chunk_note_evidence(document, chunks)
        structure_audit = research_document.metadata.get(
            "pdf_structure_audit"
        )
        if isinstance(structure_audit, dict):
            self.db.save_job_artifact(
                job_id, "pdf_structure_audit", structure_audit
            )
            removed_count = int(
                structure_audit.get("removed_furniture_count", 0)
            )
            table_count = int(structure_audit.get("table_block_count", 0))
            self.db.log_event(
                job_id,
                "INFO",
                "PDF structure analysis removed "
                f"{removed_count} recurrent header/footer item(s) and detected "
                f"{table_count} table block(s).",
            )
            if table_count:
                self.db.log_event(
                    job_id,
                    "WARNING",
                    "Detected table-like PDF content is preserved in reading order; "
                    "complex table layout may require manual DOCX formatting.",
                )

        total_chunks = len(chunks)
        if total_chunks == 0:
            raise ValueError("Document contains no translatable content.")

        translations: dict[int, str] = {}
        if is_resume:
            for c_record in self.db.get_chunks(job_id):
                if c_record["status"] in (
                    ChunkStatus.COMPLETED,
                    ChunkStatus.NEEDS_REVIEW,
                ):
                    translations[c_record["chunk_index"]] = c_record["translation"]
        pending_checkpoint = (
            self._recover_pending_chapter_checkpoint(
                job_id, chunks, translations
            )
            if is_resume else None
        )

        # 3. Setup Glossary
        glossary_manager = GlossaryManager()
        glossary_paths: list[Path] = []
        primary_glossary = getattr(self.config.glossary, "path", "")
        if primary_glossary:
            glossary_paths.append(Path(primary_glossary))
        for extra_path in getattr(self.config.glossary, "paths", []) or []:
            p = Path(extra_path)
            if p not in glossary_paths:
                glossary_paths.append(p)
        glossary_manager.load_many(glossary_paths, ignore_missing=True)
        if not self.config.translation.review_book_terms_before_translating:
            _merge_approved_book_terms(self.db, job_id, glossary_manager)
        if is_resume:
            extracted_artifact = self.db.get_job_artifact(
                job_id, "auto_extracted_terms"
            ) or {}
            persisted_terms = extracted_artifact.get("terms", {})
            if (isinstance(persisted_terms, dict)
                    and not self.config.translation.review_book_terms_before_translating):
                glossary_manager.merge_auto_extracted(persisted_terms)

        # 4. Setup Memory Manager
        memory_manager = MemoryManager(self.config)
        if is_resume:
            saved_mem = self.db.get_memory_state(job_id)
            if saved_mem:
                memory_manager.from_dict(saved_mem)
        if (self.db.get_job_artifact(job_id, "quality_policy_v2085") or {}).get("version") == 1:
            memory_manager.quality_policy_version = 1
            self._synchronize_curated_policy(job_id, memory_manager, glossary_manager)

        # 5. Extract source-grounded body terms if configured and new job
        book_review_auto_terms: dict[str, dict[str, Any]] = {}
        if not is_resume and (
            self.config.glossary.enable_auto_extraction
            or self.config.translation.review_book_terms_before_translating
        ):
            if progress_callback:
                progress_callback("Glossary", 0.10, "Extracting specialized terms...")
            try:
                from tarjomeh.context.book_term_candidates import book_term_extraction_sample

                first_text = book_term_extraction_sample(research_document)
                if not first_text:
                    raise ValueError("No eligible body-prose term evidence")
                self.db.save_job_artifact(job_id, "auto_extraction_source_evidence_v1", {
                    "text": first_text,
                    "sha256": hashlib.sha256(first_text.encode("utf-8")).hexdigest(),
                    "chars": len(first_text), "complete": True,
                    "source_scope": "body_term_inventory", "authority": "source_evidence_only",
                })
                self.db.log_chunk_event(
                    job_id, 0, "auto_extraction_started", {
                        "source_chars": len(first_text),
                        "source_scope": "body_term_inventory",
                    }
                )
                sys_prompt = "You are a terminology extraction assistant."
                ner_response = self.llm_client.complete(
                    messages=[{"role": "user", "content": GLOSSARY_EXTRACT_PROMPT.format(text=first_text)}],
                    system_prompt=sys_prompt,
                    response_format={"type": "json_object"},
                    _operation="auto_term_extraction",
                )
                ner_data = parse_structured_output(
                    ner_response, expected=(list, dict)
                )
                # The model may return either a JSON object ({"terms": [...]})
                # or a bare JSON array of term objects — handle both shapes.
                if isinstance(ner_data, list):
                    extracted_terms = ner_data
                elif isinstance(ner_data, dict):
                    extracted_terms = ner_data.get("terms", []) or ner_data.get("extracted_terms", []) or []
                else:
                    extracted_terms = []
                auto_terms: dict[str, dict[str, Any]] = {}
                rejected_auto_terms: list[dict[str, str]] = []
                for item in extracted_terms:
                    term = item.get("term")
                    persian = item.get("suggested_persian")
                    if term and persian:
                        if not re.search(
                            rf"(?<!\w){re.escape(str(term).strip())}(?!\w)", first_text, re.I
                        ):
                            rejected_auto_terms.append(
                                {
                                    "source": str(term),
                                    "reason": "source_term_not_in_frozen_extraction_sample",
                                }
                            )
                            continue
                        category = str(item.get("category", "term"))
                        effective_category = low_authority_mapping_category(
                            str(term), str(persian), category
                        )
                        if (
                            effective_category == "term"
                            and not has_minimal_automatic_term_evidence(item)
                        ):
                            rejected_auto_terms.append({
                                "source": str(term),
                                "reason": "insufficient_minimal_lexical_evidence",
                            })
                            continue
                        if not is_safe_low_authority_mapping(
                            str(term), str(persian), category
                        ):
                            reasons = automatic_terminology_risk_reasons(
                                str(term), str(persian)
                            )
                            rejected_auto_terms.append({
                                "source": str(term),
                                "reason": reasons[0] if reasons else "unsafe_automatic_mapping",
                            })
                            continue
                        auto_terms[term] = {
                            "target": persian,
                            "context": item.get("context", ""),
                            "domain": item.get("domain", "") or self.config.translation.domain,
                            "sense": item.get("sense", ""),
                            "author": item.get("author", ""),
                            "category": category,
                            "evidence_status": "minimal_context_independent",
                        }
                        if self.config.translation.review_book_terms_before_translating:
                            continue
                        memory_manager.proper_nouns.add_noun(
                            term,
                            persian,
                            category=category,
                            provenance="auto_extraction",
                            evidence_key=(
                                "auto:"
                                + hashlib.sha256(
                                    first_text.encode("utf-8")
                                ).hexdigest()[:16]
                            ),
                            context_independent=bool(
                                item.get("context_independent")
                            ),
                            source_surface=str(
                                item.get("exact_source_span", "")
                            ),
                            semantic_role=str(
                                item.get("semantic_role", "")
                                or item.get("category", "")
                            ),
                        )
                if self.config.translation.review_book_terms_before_translating:
                    book_review_auto_terms = auto_terms
                else:
                    glossary_manager.merge_auto_extracted(auto_terms)
                    self.db.save_job_artifact(
                        job_id,
                        "auto_extracted_terms",
                        {"terms": auto_terms, "count": len(auto_terms)},
                    )
                self.db.log_chunk_event(
                    job_id, 0, "auto_extraction_completed", {
                        "model_candidates": len(extracted_terms),
                        "accepted_terms": len(auto_terms),
                        "rejected_terms": len(rejected_auto_terms),
                        "rejected_details": rejected_auto_terms[:50],
                        "terms": [
                            {
                                "source": source,
                                "target": value["target"],
                                "domain": value["domain"],
                            }
                            for source, value in list(auto_terms.items())[:50]
                        ],
                    }
                )
            except Exception as e:
                logger.warning("Automatic term extraction failed: %s", e)
                self.db.log_chunk_event(
                    job_id, 0, "auto_extraction_failed", {
                        "error": f"{type(e).__name__}: {e}",
                    }
                )
        elif not is_resume:
            self.db.log_chunk_event(
                job_id, 0, "auto_extraction_skipped", {"enabled": False}
            )

        # Curated glossary terms opt into English originals only explicitly.
        for entry in glossary_manager.entries:
            if (memory_manager.quality_policy_version < 1
                    and bool(getattr(entry, "include_original", False))):
                memory_manager.proper_nouns.add_noun(
                    entry.source,
                    entry.target,
                    category="approved_term",
                    provenance="curated_glossary",
                )

        if pending_checkpoint is not None:
            research_artifact = self.db.get_job_artifact(
                job_id, "book_research"
            )
        else:
            research_artifact = self._prepare_book_research(
                job_id,
                research_document,
                progress_callback,
            )
        if research_artifact and research_artifact.get("status") in {
            "completed", "completed_without_suggestions", "degraded", "partial"
        }:
            memory_manager.book_context = _research_context_for_memory(
                research_artifact,
                book_title=research_document.title,
                include_suggestions=(
                    not self.config.translation.review_book_terms_before_translating
                ),
            )

        if self.config.translation.review_book_terms_before_translating:
            review = self.db.get_job_artifact(job_id, "book_term_review_v1")
            if not is_resume:
                from tarjomeh.context.book_term_candidates import collect_book_term_candidates
                from tarjomeh.glossary.book_review import persian_option_defect

                proposals: list[dict[str, Any]] = []
                candidate_keys: set[str] = set()
                for candidate in collect_book_term_candidates(research_document):
                    source = str(candidate["source"])
                    candidate_keys.add(source.casefold())
                    proposed = next((value for key, value in book_review_auto_terms.items()
                                     if key.casefold() == source.casefold()), {})
                    proposed_target = str(proposed.get("target", ""))
                    target_defect = persian_option_defect(proposed_target)
                    proposals.append({
                        "source": source,
                        "target": "" if target_defect else proposed_target,
                        "withheld_target": proposed_target if target_defect else "",
                        "target_withheld_reason": target_defect,
                        "english_explanation": str(proposed.get("context", "")),
                        "source_evidence": candidate["source_evidence"],
                        "source_evidence_sha256": candidate["source_evidence_sha256"],
                        "source_count": candidate["source_count"],
                        "source_variants": candidate.get("source_variants", []),
                        "origin": candidate.get("origin", "source_candidate"),
                        "status": "proposed",
                        "chapter_positions": [],
                        "sense_id": "",
                        "keep_original": False,
                        "scope_mode": "book_wide_recommended",
                    })
                from tarjomeh.context.book_term_candidates import body_term_paragraphs

                for source, proposed in book_review_auto_terms.items():
                    if source.casefold() in candidate_keys:
                        continue
                    evidence_paragraph = next((paragraph.text.strip()
                                     for paragraph in body_term_paragraphs(research_document)
                                     if re.search(rf"(?<!\w){re.escape(source)}(?!\w)",
                                                  paragraph.text, re.IGNORECASE)), "")
                    if not evidence_paragraph:
                        continue
                    proposed_target = str(proposed.get("target", ""))
                    target_defect = persian_option_defect(proposed_target)
                    proposals.append({
                        "source": source,
                        "target": "" if target_defect else proposed_target,
                        "withheld_target": proposed_target if target_defect else "",
                        "target_withheld_reason": target_defect,
                        "english_explanation": str(proposed.get("context", "")),
                        "source_evidence": evidence_paragraph[:500],
                        "source_evidence_sha256": hashlib.sha256(
                            evidence_paragraph.encode("utf-8")
                        ).hexdigest(),
                        "source_count": 1,
                        "source_variants": [],
                        "origin": "source_grounded_auto_extraction",
                        "status": "proposed",
                        "chapter_positions": [],
                        "sense_id": "",
                        "keep_original": False,
                        "scope_mode": "book_wide_recommended",
                    })
                from tarjomeh.glossary.book_review import (
                    REVIEW_VERSION,
                    attest_book_term_proposals,
                    body_paragraph_index,
                )

                selected_body_index = body_paragraph_index(document, chunks)
                # Curated rows are proposals for explicit paragraph approval,
                # not automatic all-body authority or a new extraction call.
                curated_sources = {
                    entry.source.casefold()
                    for entry in glossary_manager.entries
                    if not entry.is_auto
                }
                alternatives: dict[str, list[dict[str, Any]]] = {}
                for proposal in proposals:
                    if proposal["source"].casefold() in curated_sources:
                        alternatives.setdefault(proposal["source"].casefold(), []).append(proposal)
                proposals = [proposal for proposal in proposals
                             if proposal["source"].casefold() not in curated_sources]
                for entry in glossary_manager.entries:
                    if entry.is_auto:
                        continue
                    proposals.append(
                        {
                            "source": entry.source,
                            "target": entry.target,
                            "english_explanation": " | ".join(
                                value for value in (entry.sense, entry.context) if value
                            ),
                            "sense_id": "curated-" + memory_manager.curated_identity(entry)[:12],
                            "curated_namespace": {
                                field: str(getattr(entry, field, ""))
                                for field in ("sense", "author", "domain")
                            },
                            "alternative_proposals": alternatives.get(entry.source.casefold(), []),
                            "origin": "curated_glossary",
                            "status": "proposed",
                            "chapter_positions": [],
                            "keep_original": bool(getattr(entry, "include_original", False)),
                            "scope_mode": "book_wide_recommended",
                        }
                    )
                proposals = attest_book_term_proposals(
                    proposals, selected_body_index,
                    {item.index: (item.text, item.metadata) for item in chunks},
                    review_version=REVIEW_VERSION,
                )
                from tarjomeh.glossary.book_review import partition_book_term_proposals

                proposals, withheld_proposals = partition_book_term_proposals(proposals)
                review = {
                    "phase": "awaiting",
                    "review_version": REVIEW_VERSION,
                    "source_sha256": self.db.get_job_source_hash(job_id),
                    "proposals": proposals,
                    "withheld_proposals": withheld_proposals,
                }
                # Locations (no text) of every body paragraph, so the reviewer
                # can list and verify each occurrence of any term.
                self.db.save_job_artifact(
                    job_id,
                    "book_term_body_index_v1",
                    {
                        "source_sha256": review["source_sha256"],
                        "entries": selected_body_index,
                    },
                )
                self.db.save_job_artifact(job_id, "book_term_review_v1", review)
            if not review or review.get("phase") == "awaiting":
                self.db.update_job_status(job_id, JobStatus.AWAITING_BOOK_TERM_REVIEW)
                self.db.log_event(job_id, "INFO", "Waiting for book-term review before chunk 1.")
                return PipelineResult(output_path, 0, time.monotonic() - t0,
                                      warnings=["Awaiting book-term review"])
            if review.get("phase") not in {"started", "skipped"}:
                raise ValueError("Book-term review is not ready to start")

        # 6. Translate Chunks (Sequential or Concurrent)
        # Run translation loop
        consecutive_errors = 0
        max_errors = self.config.retry.max_consecutive_errors

        web_searcher = WebContextSearcher(self.config, self.llm_client)
        if is_resume:
            saved_search_state = self.db.get_job_artifact(
                job_id, "web_search_state"
            )
            if saved_search_state:
                web_searcher.import_state(saved_search_state)
        compliance_checker = GlossaryComplianceChecker()
        # Critique and back-translation QA run on the independent judge model
        # (critic_client); translation and refinement stay on the translator.
        critique_tool = TranslationCritique(
            llm_client=self.critic_client,
            max_parse_retries=self.config.translation.qa_json_retries,
        )
        refiner_tool = TranslationRefiner(
            llm_client=self.llm_client,
            max_iterations=self.config.translation.max_refine_iterations,
            max_parse_retries=self.config.translation.qa_json_retries,
        )
        back_translator = BackTranslator(llm_client=self.critic_client, sample_pct=self.config.translation.back_translation_sample_pct)

        try:
            if pending_checkpoint is not None:
                raise ChapterCheckpointReached(pending_checkpoint)

            # Separate execution paths based on workers
            workers = self.config.translation.parallel_workers
            if (
                self.config.translation.stop_after_chapter > 0
                or self.config.translation.pause_after_each_chapter
            ):
                # Chapter checkpoints require deterministic source order. The
                # translation/QA stages themselves remain unchanged.
                workers = 1
            if workers > 1:
                # Concurrent Pass (Fast / Quality modes only)
                logger.info("Running parallel translation with %d workers", workers)
                lock = threading.Lock()

                def process_chunk_parallel(idx: int) -> tuple[int, str]:
                    chunk = chunks[idx]
                    translation = self._translate_single_chunk(
                        idx=idx,
                        chunk=chunk,
                        memory_manager=memory_manager,
                        web_searcher=web_searcher,
                        glossary_manager=glossary_manager,
                        compliance_checker=compliance_checker,
                        critique_tool=critique_tool,
                        refiner_tool=refiner_tool,
                        back_translator=back_translator,
                        translations=translations,
                        job_id=job_id,
                        lock=lock,
                        adjacent_source_context=_adjacent_source_context(chunks, idx),
                    )
                    checkpoint_translation, paragraph_identity = (
                        _canonical_chunk_paragraph_identity(chunk, translation)
                    )
                    if checkpoint_translation != translation:
                        raise ParagraphIdentityError(
                            "Reviewed final candidate changed during checkpoint "
                            "paragraph identity reconstruction."
                        )
                    # Update shared memory and database safely under lock
                    with lock:
                        translations[idx] = translation
                        memory_admission = _chunk_memory_admission(
                            self.db,
                            job_id,
                            idx,
                            self.config.translation.critique_threshold,
                            candidate_text=translation,
                        )
                        style_policy = _chunk_style_policy(
                            self.db, job_id, idx, candidate_text=translation
                        )
                        memory_policy = memory_manager.update_after_translation(
                            chunk,
                            translation,
                            quality_approved=memory_admission["quality_approved"],
                            style_approved=style_policy["approved"],
                            long_term_reliable=memory_admission["long_term_reliable"],
                            short_term_trust=memory_admission["short_term_trust"],
                            reliability_reasons=memory_admission["reliability_reasons"],
                            style_excluded_paragraphs=style_policy[
                                "excluded_paragraphs"
                            ],
                            style_evidence=style_policy,
                        )
                        memory_policy["style_policy_reason"] = style_policy["reason"]
                        memory_policy["disqualifying_reliability_reasons"] = (
                            memory_admission["disqualifying_reliability_reasons"]
                        )
                        memory_policy["advisory_reliability_reasons"] = (
                            memory_admission["advisory_reliability_reasons"]
                        )
                        memory_policy["grounded_unresolved_issue_ids"] = (
                            memory_admission["grounded_unresolved_issue_ids"]
                        )
                        memory_policy["final_quality_authority"] = (
                            memory_admission["final_quality"]["durable_authority"]
                        )
                        memory_policy["final_quality_issue_status_counts"] = (
                            memory_admission["final_quality"]["issue_status_counts"]
                        )
                        self.db.log_chunk_event(
                            job_id, idx, "memory_update_policy", memory_policy
                        )
                        
                        if self.config.memory.enable_4layer:
                            # Seen-state is grounded in the source occurrence and is
                            # safe even when the target remains advisory.
                            memory_manager.proper_nouns.mark_introduced_from_translation(
                                chunk.text, translation
                            )
                            if _chunk_needs_review(self.db, job_id, idx):
                                self.db.log_chunk_event(
                                    job_id,
                                    idx,
                                    "proper_noun_extraction",
                                    {
                                        "status": "deferred_untrusted_chunk",
                                        "reason": (
                                            "The translation remains available as "
                                            "advisory short-term context, but cannot "
                                            "teach durable noun mappings until review."
                                        ),
                                    },
                                )
                            elif _is_front_matter(chunk):
                                # 10.2/11.6: the copyright page taught 44 bogus
                                # mappings, which also authorised inline English
                                # glossing of street names and printers.
                                self.db.log_chunk_event(
                                    job_id,
                                    idx,
                                    "proper_noun_extraction",
                                    {
                                        "status": "skipped_front_matter",
                                        "reason": (
                                            "Front matter yields publisher and "
                                            "address noise, not book terminology."
                                        ),
                                        "chapter_title": (
                                            chunk.chapter_title or ""
                                        ),
                                    },
                                )
                            else:
                                try:
                                    noun_report = self._run_async(
                                        memory_manager.update_proper_nouns(
                                            self.llm_client,
                                            chunk.text,
                                            translation,
                                            source_categories=(
                                                _stored_source_entity_categories(
                                                    chunk
                                                )
                                            ),
                                        )
                                    )
                                    self.db.log_chunk_event(
                                        job_id, idx, "proper_noun_extraction",
                                        noun_report,
                                    )
                                except Exception as e:
                                    logger.warning(
                                        "Incremental proper noun extraction failed: %s", e
                                    )

                            is_chapter_end = False
                            if idx == total_chunks - 1:
                                is_chapter_end = True
                            else:
                                next_chunk = chunks[idx + 1]
                                # Titles are not unique: edited volumes repeat
                                # "Introduction", "Conclusion", "Notes". Two such
                                # chapters merged into one summary and this
                                # end-of-chapter test misfired. chapter_position
                                # is set by both chunkers and IS unique.
                                if self._chunk_chapter_position(
                                    next_chunk
                                ) != self._chunk_chapter_position(chunk):
                                    is_chapter_end = True

                            if is_chapter_end:
                                chap_source = []
                                chap_trans = []
                                for i in range(idx + 1):
                                    c = chunks[i]
                                    if self._chunk_chapter_position(
                                        c
                                    ) == self._chunk_chapter_position(chunk):
                                        chap_source.append(c.text)
                                        chap_trans.append(translations.get(i, ""))
                                
                                new_content = "\n\n".join(chap_source)
                                chap_translation = "\n\n".join(chap_trans)
                                coverage_refs = None
                                if memory_manager.quality_policy_version >= 1:
                                    new_content, chap_translation, coverage_refs = (
                                        memory_manager.pending_summary_inputs(idx)
                                    )
                                try:
                                    summary_admission = _chapter_summary_memory_admission(
                                        self.db,
                                        job_id,
                                        chunks,
                                        idx,
                                        contributing_indices=(
                                            [ref["chunk_index"] for ref in coverage_refs]
                                            if coverage_refs is not None
                                            else None
                                        ),
                                    )
                                    summary_report = self._run_async(memory_manager.update_bilingual_summary(
                                        self.llm_client,
                                        new_content=new_content,
                                        translation=chap_translation,
                                        input_trust=summary_admission["input_trust"],
                                        trust_reasons=summary_admission["trust_reasons"],
                                        coverage_refs=coverage_refs,
                                    ))
                                    summary_report.update({
                                        "contributing_chunks": summary_admission[
                                            "contributing_chunks"
                                        ],
                                    })
                                    self.db.log_chunk_event(
                                        job_id,
                                        idx,
                                        "bilingual_summary_memory_policy",
                                        summary_report,
                                    )
                                    if summary_report.get("replacement_count"):
                                        self.db.log_chunk_event(
                                            job_id,
                                            idx,
                                            "bilingual_summary_reconciled",
                                            summary_report,
                                        )
                                except Exception as e:
                                    logger.warning("Bilingual summary update failed: %s", e)

                        _ensure_chunk_review_reason(self.db, job_id, idx)
                        final_status = (
                            ChunkStatus.NEEDS_REVIEW
                            if _chunk_needs_review(self.db, job_id, idx)
                            else ChunkStatus.COMPLETED
                        )
                        chapter_checkpoint = self._chapter_checkpoint_intent(
                            job_id, chunks, idx
                        )
                        # One transaction: a crash between these three
                        # writes used to leave a COMPLETED chunk whose memory
                        # contribution was missing on resume.
                        self.db.commit_chunk_checkpoint(
                            job_id,
                            idx,
                            final_status,
                            translation,
                            memory_manager.to_dict(),
                            search_state=web_searcher.export_state(),
                            paragraph_identity=paragraph_identity,
                            candidate_selection=(
                                _candidate_selection_for_checkpoint(
                                    self.db,
                                    job_id,
                                    idx,
                                    translation,
                                    paragraph_identity,
                                )
                            ),
                            canonical_admission=(
                                _final_canonical_admission_payload(
                                    translation, paragraph_identity
                                )
                            ),
                            final_quality_admission=(
                                memory_admission["final_quality"]
                            ),
                            source_obligation_resolution=(
                                _source_obligation_resolution_payload(
                                    chunk.text, translation
                                )
                            ),
                            chapter_checkpoint=chapter_checkpoint,
                        )
                        if chapter_checkpoint is not None:
                            self.db.log_chunk_event(
                                job_id,
                                idx,
                                "chapter_checkpoint_pending",
                                chapter_checkpoint,
                            )
                            raise ChapterCheckpointReached(chapter_checkpoint)
                        self._pause_if_requested(
                            job_id,
                            stage="chunk_checkpoint_committed",
                            chunk_index=idx,
                        )
                    
                    return idx, translation

                # Submit remaining chunks
                pending_indices = [i for i in range(total_chunks) if i not in translations]
                
                with ThreadPoolExecutor(max_workers=workers) as executor:
                    future_to_idx = {
                        executor.submit(process_chunk_parallel, idx): idx for idx in pending_indices
                    }

                    completed_count = len(translations)
                    for future in as_completed(future_to_idx):
                        idx = future_to_idx[future]
                        try:
                            _, trans = future.result()
                            translations[idx] = trans
                            completed_count += 1
                            consecutive_errors = 0  # reset on success
                            
                            if progress_callback:
                                pct = 0.10 + (completed_count / total_chunks) * 0.80
                                progress_callback("Translation", pct, f"Translated chunk {completed_count}/{total_chunks}")
                        except Exception as e:
                            # Propagate cooperative pause exceptions out of parallel workers immediately
                            if isinstance(e, PipelinePausedException) or (hasattr(e, "__cause__") and isinstance(e.__cause__, PipelinePausedException)):
                                executor.shutdown(wait=False, cancel_futures=True)
                                raise PipelinePausedException("Job paused cooperatively")
                            
                            logger.error("Failed to translate chunk %d: %s", idx, e)
                            _log_chunk_terminal_failure(
                                self.db, job_id, idx, e
                            )
                            self.db.log_event(job_id, "ERROR", f"Chunk {idx} failed: {type(e).__name__}: {e}")
                            self.db.update_chunk(job_id, idx, ChunkStatus.ERROR)
                            consecutive_errors += 1
                            
                            if consecutive_errors >= max_errors:
                                # Pause and trigger error termination
                                self.db.update_job_status(job_id, JobStatus.PAUSED_ERROR, str(e))
                                self._send_webhook(
                                    "tarjomeh.job.paused_error",
                                    f"Pipeline paused after {consecutive_errors} consecutive failures: {e}",
                                    JobStatus.PAUSED_ERROR,
                                )
                                # Cancel remaining tasks
                                executor.shutdown(wait=False, cancel_futures=True)
                                raise RuntimeError(
                                    f"Pipeline terminated due to {consecutive_errors} consecutive failures. "
                                    f"Last error: {e}"
                                ) from e

            else:
                # Sequential Pass (Academic mode default)
                for idx in range(total_chunks):
                    if idx in translations:
                        continue

                    chunk = chunks[idx]
                    if progress_callback:
                        pct = 0.10 + (idx / total_chunks) * 0.80
                        chapter_position = self._chunk_chapter_position(chunk)
                        chapter_label = chunk.chapter_title or f"Chapter {chapter_position}"
                        progress_callback(
                            "Translation",
                            pct,
                            f"Chapter {chapter_position}: {chapter_label} - "
                            f"translating chunk {idx + 1}/{total_chunks}...",
                        )

                    try:
                        # Check pause and translate
                        translation = self._translate_single_chunk(
                            idx=idx,
                            chunk=chunk,
                            memory_manager=memory_manager,
                            web_searcher=web_searcher,
                            glossary_manager=glossary_manager,
                            compliance_checker=compliance_checker,
                            critique_tool=critique_tool,
                            refiner_tool=refiner_tool,
                            back_translator=back_translator,
                            translations=translations,
                            job_id=job_id,
                            adjacent_source_context=_adjacent_source_context(chunks, idx),
                        )
                        checkpoint_translation, paragraph_identity = (
                            _canonical_chunk_paragraph_identity(chunk, translation)
                        )
                        if checkpoint_translation != translation:
                            raise ParagraphIdentityError(
                                "Reviewed final candidate changed during checkpoint "
                                "paragraph identity reconstruction."
                            )
                        # Successful translation updates
                        translations[idx] = translation
                        consecutive_errors = 0

                        memory_admission = _chunk_memory_admission(
                            self.db,
                            job_id,
                            idx,
                            self.config.translation.critique_threshold,
                            candidate_text=translation,
                        )
                        style_policy = _chunk_style_policy(
                            self.db, job_id, idx, candidate_text=translation
                        )
                        memory_policy = memory_manager.update_after_translation(
                            chunk,
                            translation,
                            quality_approved=memory_admission["quality_approved"],
                            style_approved=style_policy["approved"],
                            long_term_reliable=memory_admission["long_term_reliable"],
                            short_term_trust=memory_admission["short_term_trust"],
                            reliability_reasons=memory_admission["reliability_reasons"],
                            style_excluded_paragraphs=style_policy[
                                "excluded_paragraphs"
                            ],
                            style_evidence=style_policy,
                        )
                        memory_policy["style_policy_reason"] = style_policy["reason"]
                        memory_policy["disqualifying_reliability_reasons"] = (
                            memory_admission["disqualifying_reliability_reasons"]
                        )
                        memory_policy["advisory_reliability_reasons"] = (
                            memory_admission["advisory_reliability_reasons"]
                        )
                        memory_policy["grounded_unresolved_issue_ids"] = (
                            memory_admission["grounded_unresolved_issue_ids"]
                        )
                        memory_policy["final_quality_authority"] = (
                            memory_admission["final_quality"]["durable_authority"]
                        )
                        memory_policy["final_quality_issue_status_counts"] = (
                            memory_admission["final_quality"]["issue_status_counts"]
                        )
                        self.db.log_chunk_event(
                            job_id, idx, "memory_update_policy", memory_policy
                        )

                        if self.config.memory.enable_4layer:
                            # Seen-state is grounded in the source occurrence and is
                            # safe even when the target remains advisory.
                            memory_manager.proper_nouns.mark_introduced_from_translation(
                                chunk.text, translation
                            )
                            if _chunk_needs_review(self.db, job_id, idx):
                                self.db.log_chunk_event(
                                    job_id,
                                    idx,
                                    "proper_noun_extraction",
                                    {
                                        "status": "deferred_untrusted_chunk",
                                        "reason": (
                                            "The translation remains available as "
                                            "advisory short-term context, but cannot "
                                            "teach durable noun mappings until review."
                                        ),
                                    },
                                )
                            elif _is_front_matter(chunk):
                                # 10.2/11.6: the copyright page taught 44 bogus
                                # mappings, which also authorised inline English
                                # glossing of street names and printers.
                                self.db.log_chunk_event(
                                    job_id,
                                    idx,
                                    "proper_noun_extraction",
                                    {
                                        "status": "skipped_front_matter",
                                        "reason": (
                                            "Front matter yields publisher and "
                                            "address noise, not book terminology."
                                        ),
                                        "chapter_title": (
                                            chunk.chapter_title or ""
                                        ),
                                    },
                                )
                            else:
                                try:
                                    noun_report = self._run_async(
                                        memory_manager.update_proper_nouns(
                                            self.llm_client,
                                            chunk.text,
                                            translation,
                                            source_categories=(
                                                _stored_source_entity_categories(
                                                    chunk
                                                )
                                            ),
                                        )
                                    )
                                    self.db.log_chunk_event(
                                        job_id, idx, "proper_noun_extraction",
                                        noun_report,
                                    )
                                except Exception as e:
                                    logger.warning(
                                        "Incremental proper noun extraction failed: %s", e
                                    )

                            is_chapter_end = False
                            if idx == total_chunks - 1:
                                is_chapter_end = True
                            else:
                                next_chunk = chunks[idx + 1]
                                # Titles are not unique: edited volumes repeat
                                # "Introduction", "Conclusion", "Notes". Two such
                                # chapters merged into one summary and this
                                # end-of-chapter test misfired. chapter_position
                                # is set by both chunkers and IS unique.
                                if self._chunk_chapter_position(
                                    next_chunk
                                ) != self._chunk_chapter_position(chunk):
                                    is_chapter_end = True

                            if is_chapter_end:
                                chap_source = []
                                chap_trans = []
                                for i in range(idx + 1):
                                    c = chunks[i]
                                    if self._chunk_chapter_position(
                                        c
                                    ) == self._chunk_chapter_position(chunk):
                                        chap_source.append(c.text)
                                        chap_trans.append(translations.get(i, ""))
                                
                                new_content = "\n\n".join(chap_source)
                                chap_translation = "\n\n".join(chap_trans)
                                coverage_refs = None
                                if memory_manager.quality_policy_version >= 1:
                                    new_content, chap_translation, coverage_refs = (
                                        memory_manager.pending_summary_inputs(idx)
                                    )
                                try:
                                    summary_admission = _chapter_summary_memory_admission(
                                        self.db,
                                        job_id,
                                        chunks,
                                        idx,
                                        contributing_indices=(
                                            [ref["chunk_index"] for ref in coverage_refs]
                                            if coverage_refs is not None
                                            else None
                                        ),
                                    )
                                    summary_report = self._run_async(memory_manager.update_bilingual_summary(
                                        self.llm_client,
                                        new_content=new_content,
                                        translation=chap_translation,
                                        input_trust=summary_admission["input_trust"],
                                        trust_reasons=summary_admission["trust_reasons"],
                                        coverage_refs=coverage_refs,
                                    ))
                                    summary_report.update({
                                        "contributing_chunks": summary_admission[
                                            "contributing_chunks"
                                        ],
                                    })
                                    self.db.log_chunk_event(
                                        job_id,
                                        idx,
                                        "bilingual_summary_memory_policy",
                                        summary_report,
                                    )
                                    if summary_report.get("replacement_count"):
                                        self.db.log_chunk_event(
                                            job_id,
                                            idx,
                                            "bilingual_summary_reconciled",
                                            summary_report,
                                        )
                                except Exception as e:
                                    logger.warning("Bilingual summary update failed: %s", e)

                        _ensure_chunk_review_reason(self.db, job_id, idx)
                        final_status = (
                            ChunkStatus.NEEDS_REVIEW
                            if _chunk_needs_review(self.db, job_id, idx)
                            else ChunkStatus.COMPLETED
                        )
                        chapter_checkpoint = self._chapter_checkpoint_intent(
                            job_id, chunks, idx
                        )
                        # One transaction: a crash between these three
                        # writes used to leave a COMPLETED chunk whose memory
                        # contribution was missing on resume.
                        self.db.commit_chunk_checkpoint(
                            job_id,
                            idx,
                            final_status,
                            translation,
                            memory_manager.to_dict(),
                            search_state=web_searcher.export_state(),
                            paragraph_identity=paragraph_identity,
                            candidate_selection=(
                                _candidate_selection_for_checkpoint(
                                    self.db,
                                    job_id,
                                    idx,
                                    translation,
                                    paragraph_identity,
                                )
                            ),
                            canonical_admission=(
                                _final_canonical_admission_payload(
                                    translation, paragraph_identity
                                )
                            ),
                            final_quality_admission=(
                                memory_admission["final_quality"]
                            ),
                            source_obligation_resolution=(
                                _source_obligation_resolution_payload(
                                    chunk.text, translation
                                )
                            ),
                            chapter_checkpoint=chapter_checkpoint,
                        )
                        if chapter_checkpoint is not None:
                            self.db.log_chunk_event(
                                job_id,
                                idx,
                                "chapter_checkpoint_pending",
                                chapter_checkpoint,
                            )
                            raise ChapterCheckpointReached(chapter_checkpoint)
                        self._pause_if_requested(
                            job_id,
                            stage="chunk_checkpoint_committed",
                            chunk_index=idx,
                        )

                    except PipelinePausedException as e:
                        raise e
                    except Exception as e:
                        logger.error("Failed to translate chunk %d: %s", idx, e)
                        _log_chunk_terminal_failure(
                            self.db, job_id, idx, e
                        )
                        self.db.log_event(job_id, "ERROR", f"Chunk {idx} failed: {type(e).__name__}: {e}")
                        self.db.update_chunk(job_id, idx, ChunkStatus.ERROR)
                        consecutive_errors += 1

                        pause_for_order = bool(
                            getattr(
                                self.config.retry,
                                "pause_on_sequential_error",
                                True,
                            )
                        )
                        if pause_for_order or consecutive_errors >= max_errors:
                            self.db.update_job_status(job_id, JobStatus.PAUSED_ERROR, str(e))
                            self._send_webhook(
                                "tarjomeh.job.paused_error",
                                (
                                    f"Pipeline paused at chunk {idx} to preserve "
                                    f"sequential memory order: {e}"
                                    if pause_for_order else
                                    f"Pipeline paused after {consecutive_errors} "
                                    f"consecutive failures: {e}"
                                ),
                                JobStatus.PAUSED_ERROR,
                            )
                            raise RuntimeError(
                                (
                                    f"Pipeline paused at chunk {idx} after a genuine "
                                    "chunk-stage failure so later chunks do not advance "
                                    f"without its memory. Last error: {e}"
                                    if pause_for_order else
                                    f"Pipeline terminated due to {consecutive_errors} "
                                    f"consecutive failures. Last error: {e}"
                                )
                            ) from e
        except ChapterCheckpointReached as checkpoint:
            partial_path = self._publish_chapter_checkpoint(
                job_id, checkpoint.checkpoint, output_path
            )
            message = (
                f"Review checkpoint after chapter {checkpoint.chapter_position}: "
                f"{checkpoint.chapter_title}. Partial output is ready."
            )
            self.db.log_event(job_id, "INFO", message)
            if progress_callback:
                progress_callback(
                    "Paused", len(translations) / total_chunks, message
                )
            duration = time.monotonic() - t0
            return PipelineResult(
                partial_path,
                len(translations),
                duration,
                warnings=["Chapter review checkpoint"],
            )
        except PipelinePausedException:
            logger.info("Pipeline paused cooperatively for job %s", job_id)
            if progress_callback:
                progress_callback("Paused", len(translations) / total_chunks, "Job paused cooperatively.")
            duration = time.monotonic() - t0
            return PipelineResult(output_path, len(translations), duration, warnings=["Job paused"])

        missing_indices = [
            idx for idx in range(total_chunks)
            if not translations.get(idx, "").strip()
        ]
        if missing_indices:
            preview = ", ".join(str(idx) for idx in missing_indices[:10])
            if len(missing_indices) > 10:
                preview += ", ..."
            message = (
                f"Translation incomplete: {len(missing_indices)}/{total_chunks} chunk(s) "
                f"have no completed translation. Missing chunk indices: {preview}. "
                "Output was not exported; resume the job after fixing the failed chunks."
            )
            logger.error(message)
            self.db.log_event(job_id, "ERROR", message)
            self.db.update_job_status(job_id, JobStatus.PAUSED_ERROR, message)
            self._send_webhook(
                "tarjomeh.job.paused_error",
                message,
                JobStatus.PAUSED_ERROR,
            )
            if progress_callback:
                progress_callback("Paused", len(translations) / total_chunks, message)
            raise RuntimeError(message)

        # 7. Assemble Document
        if progress_callback:
            progress_callback("Assembly", 0.90, "Reassembling translated paragraphs...")

        original_paragraphs = document.all_paragraphs
        paragraph_identity_artifact = self.db.get_job_artifact(
            job_id, "canonical_chunk_paragraphs_v1"
        ) or {}
        paragraph_identities = paragraph_identity_artifact.get("chunks", {})
        if not isinstance(paragraph_identities, dict):
            paragraph_identities = {}
        # Pre-populate translated paragraphs list
        translated_paragraphs: list[TranslatedParagraph | None] = [None] * len(original_paragraphs)

        # Track sequential index fallback
        fallback_idx = 0

        for idx in range(total_chunks):
            chunk = chunks[idx]
            chunk_translation = translations.get(idx, "")
            # chunk.metadata is dict[str, object], so narrow once here rather
            # than leaving every downstream len()/index/call site untyped.
            _raw_indices = chunk.metadata.get("paragraph_indices")
            para_indices: list[int] = (
                [int(value) for value in _raw_indices]
                if isinstance(_raw_indices, list) else []
            )
            tgt_paras = _target_units_from_identity(
                chunk_translation,
                paragraph_identities.get(str(idx)),
            )
            alignment_boundary = "persisted_identity"
            if tgt_paras is None:
                canonical_translation, reconstructed_identity = (
                    _canonical_chunk_paragraph_identity(chunk, chunk_translation)
                )
                chunk_translation = canonical_translation
                translations[idx] = canonical_translation
                tgt_paras = _target_units_from_identity(
                    canonical_translation, reconstructed_identity
                ) or []
                alignment_boundary = str(
                    reconstructed_identity.get("boundary", "reconstructed")
                )
                paragraph_identities[str(idx)] = reconstructed_identity
                self.db.save_job_artifact(
                    job_id,
                    "canonical_chunk_paragraphs_v1",
                    {"version": 1, "chunks": paragraph_identities},
                )
                if reconstructed_identity["reconstructed"]:
                    self.db.update_chunk(
                        job_id, idx, ChunkStatus.NEEDS_REVIEW,
                        canonical_translation,
                    )
                self.db.log_chunk_event(
                    job_id,
                    idx,
                    (
                        "paragraph_identity_reconstructed"
                        if reconstructed_identity["reconstructed"]
                        else "paragraph_identity_migrated"
                    ),
                    {
                        **reconstructed_identity,
                        "stage": "assembly_legacy_recovery",
                        "memory_eligible": False,
                    },
                )
            degraded_alignment = bool(
                para_indices and len(para_indices) != len(tgt_paras)
            )
            if alignment_boundary == "table_line_boundaries":
                self.db.log_chunk_event(
                    job_id,
                    idx,
                    "table_row_identity_recovered",
                    {
                        "row_count": len(tgt_paras),
                        "boundary": alignment_boundary,
                        "message": (
                            "Exact table-row identity was recovered from model-"
                            "preserved line boundaries without changing text."
                        ),
                    },
                )

            if para_indices:
                try:
                    aligned = _align_chunk_translation(
                        original_paragraphs=original_paragraphs,
                        para_indices=para_indices,
                        tgt_paras=tgt_paras,
                        chunk_translation=chunk_translation,
                        strict_paragraph_identity=True,
                    )
                except ParagraphIdentityError as exc:
                    # Never discard fully-paid translations over a formatting
                    # mismatch. Reconstruct the alignment, flag the chunk for
                    # human review, and finish the export.
                    logger.warning(
                        "Chunk %d: %s Falling back to proportional alignment.",
                        idx, exc,
                    )
                    self.db.log_chunk_event(
                        job_id, idx, "paragraph_identity_degraded", {
                            "expected": len(para_indices),
                            "received": len(tgt_paras),
                        },
                    )
                    self.db.update_chunk(
                        job_id, idx, ChunkStatus.NEEDS_REVIEW, chunk_translation
                    )
                    self.warnings.append(
                        f"Chunk {idx}: paragraph alignment was reconstructed "
                        "from an off-count translation; review recommended."
                    )
                    aligned = _align_chunk_translation(
                        original_paragraphs=original_paragraphs,
                        para_indices=para_indices,
                        tgt_paras=tgt_paras,
                        chunk_translation=chunk_translation,
                        strict_paragraph_identity=False,
                    )
                if len(para_indices) != len(tgt_paras):
                    logger.warning(
                        "Chunk %d: translation has %d paragraph(s) but source has %d; "
                        "redistributed proportionally across source paragraphs.",
                        idx, len(tgt_paras), len(para_indices),
                    )
                empty_table_placeholders = sum(
                    1
                    for pid, value in aligned
                    if not value.strip()
                    and pid < len(original_paragraphs)
                    and bool(original_paragraphs[pid].metadata.get("is_table"))
                )
                if degraded_alignment and empty_table_placeholders:
                    self.db.log_chunk_event(
                        job_id,
                        idx,
                        "table_alignment_placeholders_suppressed",
                        {
                            "placeholder_count": empty_table_placeholders,
                            "target_only_export": True,
                            "source_rows_preserved_in_bilingual_export": True,
                            "message": (
                                "Empty rows created only by degraded table alignment "
                                "will not become blank target-only DOCX paragraphs."
                            ),
                        },
                    )

                for pid, t in aligned:
                    if pid < len(original_paragraphs):
                        orig_para = original_paragraphs[pid]
                        existing = translated_paragraphs[pid]
                        if existing is None:
                            translated_paragraphs[pid] = TranslatedParagraph(
                                index=pid,
                                source_text=orig_para.text,
                                translated_text=t,
                                heading_level=orig_para.heading_level,
                                metadata=_translated_paragraph_metadata(
                                    orig_para.metadata,
                                    translated_text=t,
                                    degraded_alignment=degraded_alignment,
                                ),
                            )
                        elif t:
                            # Same paragraph index seen again (e.g. FixedChunker
                            # split one long paragraph into several sub-chunks):
                            # APPEND rather than overwrite so no sub-chunk
                            # translation is lost.
                            existing.translated_text = (
                                f"{existing.translated_text.rstrip()} {t}".strip()
                                if existing.translated_text.strip()
                                else t
                            )
            else:
                # Fallback to sequential mapping
                src_paras = [p.strip() for p in chunk.text.split("\n\n") if p.strip()]
                if len(src_paras) != len(tgt_paras):
                    aligned_pairs = []
                    for i in range(max(len(src_paras), len(tgt_paras))):
                        s = src_paras[i] if i < len(src_paras) else ""
                        t = tgt_paras[i] if i < len(tgt_paras) else ""
                        if s or t:
                            aligned_pairs.append((s, t))
                else:
                    aligned_pairs = list(zip(src_paras, tgt_paras))

                for s, t in aligned_pairs:
                    if fallback_idx < len(original_paragraphs):
                        orig_para = original_paragraphs[fallback_idx]
                        translated_paragraphs[fallback_idx] = TranslatedParagraph(
                            index=fallback_idx,
                            source_text=s,
                            translated_text=t,
                            heading_level=orig_para.heading_level,
                            metadata=_translated_paragraph_metadata(
                                orig_para.metadata,
                                translated_text=t,
                                degraded_alignment=degraded_alignment,
                            ),
                        )
                        fallback_idx += 1

        # Fill any missing/skipped paragraphs with empty translations
        final_translated_paragraphs: list[TranslatedParagraph] = []
        for pid in range(len(original_paragraphs)):
            pt = translated_paragraphs[pid]
            if pt is None:
                orig_para = original_paragraphs[pid]
                final_translated_paragraphs.append(
                    TranslatedParagraph(
                        index=pid,
                        source_text=orig_para.text,
                        translated_text="",
                        heading_level=orig_para.heading_level,
                        metadata=orig_para.metadata,
                    )
                )
            else:
                final_translated_paragraphs.append(pt)

        trans_doc = TranslatedDocument(
            title=document.title,
            author=document.author,
            paragraphs=final_translated_paragraphs,
            metadata={
                **document.metadata,
                "chapter_page_breaks": bool(
                    self.config.output.chapter_page_breaks
                ),
            },
        )
        self._bind_document_book_originals(trans_doc, chunks, job_id)

        # 8. Verify the already-canonical Persian text. Typography is applied
        # once per chunk before DB/memory admission; assembly must not rewrite it.
        if progress_callback:
            progress_callback(
                "Typography", 0.95,
                "Verifying canonical Persian typography...",
            )

        typographer = PersianTypographer(self.config.to_dict().get("persian"))
        final_orthography_edits: list[dict[str, Any]] = []
        remaining_orthography_issues = sum(
            orthography_issue_count(p.translated_text)
            for p in trans_doc.paragraphs
        )
        self.db.save_job_artifact(job_id, "persian_orthography_audit", {
            "edit_count": sum(
                int(edit.get("count", 0)) for edit in final_orthography_edits
            ),
            "remaining_issue_count": remaining_orthography_issues,
            "coverage": "deterministic_patterns_only",
            "ambiguous_forms_auto_classified": False,
            "edits": final_orthography_edits,
        })
        _save_canonical_document_identity(
            self.db, job_id, trans_doc, chunks, translations
        )
        if remaining_orthography_issues:
            warning = (
                "Persian orthography audit found "
                f"{remaining_orthography_issues} unresolved deterministic issue(s)."
            )
            self.warnings.append(warning)
            self.db.log_event(job_id, "WARNING", warning)

        render_ledger = RenderChangeLedger(trans_doc)
        protocol_audit = render_ledger.step(
            "protocol_sanitation", sanitize_document_protocol_artifacts
        )
        self.db.save_job_artifact(
            job_id, "protocol_integrity_audit", protocol_audit
        )
        if protocol_audit["safe_edit_count"]:
            self.db.log_event(
                job_id,
                "WARNING",
                "Removed recognized leading model-protocol wrapper(s) from "
                f"{protocol_audit['safe_edit_count']} paragraph(s).",
            )
        if protocol_audit["remaining_artifact_count"]:
            raise RuntimeError(
                "Export blocked: unresolved model-protocol artifacts remain "
                "in translated text."
            )

        requested_note_mode = self.config.output.term_notes
        note_mode = effective_term_notes_mode(
            requested_note_mode, self.config.output.format
        )
        note_formats = {"docx", "epub", "markdown"}
        noun_state = memory_manager.proper_nouns.serialize()
        proper_nouns = memory_manager.proper_nouns.inline_eligible_nouns()
        noun_aliases = memory_manager.proper_nouns.inline_eligible_aliases()
        noun_categories = dict(noun_state.get("categories", {}))
        render_ledger.set_authorized(dict(proper_nouns), noun_aliases)
        if note_mode in {"inline", "both"}:
            initial_anchor_audit = render_ledger.step(
                "inline_original_anchor",
                ensure_inline_proper_noun_originals,
                proper_nouns,
                typographer,
                noun_categories,
                aliases=noun_aliases,
                return_report=True,
            )
        citation_audit = render_ledger.step(
            "citation_merge", normalize_adjacent_original_citations, proper_nouns
        )
        fragment_audit = render_ledger.step(
            "original_fragment_reconciliation",
            reconcile_redundant_original_fragments, proper_nouns
        )
        self.db.save_job_artifact(
            job_id, "original_fragment_reconciliation", fragment_audit
        )
        self.db.save_job_artifact(
            job_id, "citation_format_audit", citation_audit
        )
        original_audit = render_ledger.step(
            "english_original_cleanup",
            audit_inline_english_originals,
            proper_nouns if note_mode in {"inline", "both"} else {},
        )
        original_audit["stage"] = "before_final_anchor_reconciliation"
        original_audit_passes = [original_audit]
        self.db.save_job_artifact(
            job_id,
            "english_original_audit",
            merge_inline_english_original_audits(original_audit_passes),
        )
        self.db.log_event(
            job_id,
            "INFO",
            "English-original audit: "
            f"unauthorized={original_audit['removed_unauthorized_count']}, "
            f"duplicates={original_audit['removed_duplicate_count']}, "
            f"citations_preserved={original_audit['preserved_citation_count']}.",
        )
        if note_mode in {"inline", "both"}:
            final_anchor_audit = render_ledger.step(
                "inline_original_anchor",
                ensure_inline_proper_noun_originals,
                proper_nouns,
                typographer,
                noun_categories,
                aliases=noun_aliases,
                return_report=True,
            )
            anchor_audit = {
                **final_anchor_audit,
                "initial_inserted_count": int(
                    initial_anchor_audit.get("inserted_count", 0)
                ),
                "initial_missing_target_count": int(
                    initial_anchor_audit.get("missing_target_count", 0)
                ),
                "final_reconciliation": True,
            }
            self.db.save_job_artifact(
                job_id, "english_original_anchor_audit", anchor_audit
            )
            restored = int(initial_anchor_audit.get("inserted_count", 0))
            restored += int(final_anchor_audit.get("inserted_count", 0))
            paired_repaired = int(
                initial_anchor_audit.get("paired_repair_count", 0)
            ) + int(final_anchor_audit.get("paired_repair_count", 0))
            if restored or paired_repaired or anchor_audit.get("repositioned_count"):
                self.db.log_event(
                    job_id, "INFO",
                    "Anchored first-occurrence English originals: "
                    f"inserted={restored}, "
                    f"paired_repaired={paired_repaired}, "
                    f"repositioned={anchor_audit.get('repositioned_count', 0)}, "
                    f"ambiguous={anchor_audit.get('ambiguous_count', 0)}.",
                )
            final_citation_audit = render_ledger.step(
                "citation_merge", normalize_adjacent_original_citations, proper_nouns
            )
            final_fragment_audit = render_ledger.step(
                "original_fragment_reconciliation",
                reconcile_redundant_original_fragments, proper_nouns
            )
            fragment_audit = {
                "removed_count": int(fragment_audit.get("removed_count", 0))
                + int(final_fragment_audit.get("removed_count", 0)),
                "changes": list(fragment_audit.get("changes", []) or [])
                + list(final_fragment_audit.get("changes", []) or []),
                "final_anchor_reconciliation": True,
            }
            self.db.save_job_artifact(
                job_id, "original_fragment_reconciliation", fragment_audit
            )
            citation_audit = {
                "normalized_count": int(citation_audit.get("normalized_count", 0))
                + int(final_citation_audit.get("normalized_count", 0)),
                "changes": list(citation_audit.get("changes", []) or [])
                + list(final_citation_audit.get("changes", []) or []),
                "final_anchor_reconciliation": True,
            }
            self.db.save_job_artifact(
                job_id, "citation_format_audit", citation_audit
            )
            post_fragment_anchor_audit = cast(
                dict[str, Any],
                render_ledger.step(
                    "inline_original_anchor",
                    ensure_inline_proper_noun_originals,
                    proper_nouns,
                    typographer,
                    noun_categories,
                    aliases=noun_aliases,
                    return_report=True,
                ),
            )
            post_fragment_citation_audit = render_ledger.step(
                "citation_merge", normalize_adjacent_original_citations, proper_nouns
            )
            anchor_audit.update({
                "post_fragment_inserted_count": int(
                    post_fragment_anchor_audit.get("inserted_count", 0)
                ),
                "post_fragment_missing_target_count": int(
                    post_fragment_anchor_audit.get("missing_target_count", 0)
                ),
                "final_reconciliation_stage": "after_fragment_cleanup",
            })
            self.db.save_job_artifact(
                job_id, "english_original_anchor_audit", anchor_audit
            )
            citation_audit = {
                "normalized_count": int(citation_audit.get("normalized_count", 0))
                + int(post_fragment_citation_audit.get("normalized_count", 0)),
                "changes": list(citation_audit.get("changes", []) or [])
                + list(post_fragment_citation_audit.get("changes", []) or []),
                "final_anchor_reconciliation": True,
                "final_reconciliation_stage": "after_fragment_cleanup",
            }
            self.db.save_job_artifact(
                job_id, "citation_format_audit", citation_audit
            )
            original_audit = render_ledger.step(
                "english_original_cleanup",
                audit_inline_english_originals, proper_nouns
            )
            original_audit["stage"] = "after_fragment_cleanup"
            original_audit_passes.append(original_audit)
            self.db.save_job_artifact(
                job_id,
                "english_original_audit",
                merge_inline_english_original_audits(original_audit_passes),
            )
        if note_mode != "inline" and self.config.output.format in note_formats:
            notes = apply_term_notes(
                trans_doc,
                glossary_manager,
                proper_nouns,
                typographer,
                domain=self.config.translation.domain,
                mode=note_mode,
                aliases=noun_aliases,
            )
            self.db.save_job_artifact(job_id, "term_notes", {
                "mode": note_mode,
                "notes": notes,
            })
            self.db.log_event(
                job_id,
                "INFO",
                f"Generated {len(notes)} first-occurrence term note(s).",
            )
        if requested_note_mode != note_mode:
            warning = (
                f"Term notes are not rendered for {self.config.output.format}; "
                "English originals were preserved inline instead."
            )
            self.warnings.append(warning)
            self.db.log_event(job_id, "WARNING", warning)

        rendered_language_repair = (
            render_ledger.step(
                "render_language_repair",
                repair_document_source_grounded_language_artifacts,
                allowed_originals=tuple(proper_nouns),
            )
        )
        self.db.save_job_artifact(
            job_id, "final_rendered_language_repair", rendered_language_repair
        )
        if rendered_language_repair["accepted_repair_count"]:
            self.db.log_event(
                job_id,
                "INFO",
                "Normalized source-grounded final-render language artifacts: "
                f"{rendered_language_repair['accepted_repair_count']} repair(s).",
            )

        identifier_audit = render_ledger.step(
            "identifier_restoration", restore_document_source_identifiers
        )
        self.db.save_job_artifact(
            job_id, "final_identifier_reconciliation", identifier_audit
        )
        if identifier_audit["repair_count"]:
            self.db.log_event(
                job_id, "INFO",
                "Restored exact source identifiers after final typography: "
                f"{identifier_audit['repair_count']} repair(s).",
            )

        final_original_audit = render_ledger.step(
            "english_original_cleanup",
            audit_inline_english_originals,
            proper_nouns if note_mode in {"inline", "both"} else {},
        )
        final_original_audit["stage"] = "final_rendered_document"
        original_audit_passes.append(final_original_audit)
        original_audit = merge_inline_english_original_audits(
            original_audit_passes
        )
        original_audit["final_reconciliation_stage"] = (
            "final_rendered_document"
        )
        self.db.save_job_artifact(
            job_id, "english_original_audit", original_audit
        )

        final_text_audit = audit_document_final_text(
            trans_doc,
            allowed_originals=tuple(proper_nouns),
            anchor_context={"authorized": dict(proper_nouns), "aliases": noun_aliases},
        )
        self.db.save_job_artifact(
            job_id, "final_text_quality_audit", final_text_audit
        )
        if final_text_audit["review_required"]:
            self.db.log_event(
                job_id,
                "WARNING",
                "Final text audit found review evidence: "
                f"language_findings={final_text_audit['language_finding_count']}, "
                "unresolved_identifiers="
                f"{final_text_audit['unresolved_identifier_count']}.",
            )

        # 9. Export
        if progress_callback:
            progress_callback("Export", 0.98, f"Exporting to {self.config.output.format.upper()}...")

        exporter_cls = get_exporter(self.config.output.format)
        exporter = exporter_cls(self.config.to_dict().get(self.config.output.format))
        self._export_with_render_identity(
            job_id, trans_doc, exporter, output_path, render_ledger, self.config.output.format
        )

        # Update Job Status in DB
        duration = time.monotonic() - t0
        self.db.update_job_status(job_id, JobStatus.COMPLETED, output_path=output_path)

        # Send Webhook complete notification
        self._send_webhook(
            "tarjomeh.job.completed",
            f"Translation completed in {duration:.1f}s. Output exported to {output_path}",
            JobStatus.COMPLETED,
        )

        if progress_callback:
            progress_callback("Complete", 1.0, f"Finished! Output at {output_path.name}")

        return PipelineResult(output_path, total_chunks, duration, warnings=self.warnings)

    def _export_with_render_identity(
        self,
        job_id: str,
        trans_doc: TranslatedDocument,
        exporter: Any,
        output_path: Path,
        render_ledger: RenderChangeLedger,
        output_format: str,
        *,
        pending_artifacts: dict[str, Any] | None = None,
    ) -> None:
        """Publish an export only when canonical, rendered and DOCX text agree.

        The file is written to a temporary sibling, the render ledger proves
        every canonical-to-rendered change, and a DOCX is read back with the
        exporter's own mapping. Only then does the file replace the output.
        """
        output_path = Path(output_path)
        temporary = output_path.with_name(
            f".{output_path.stem}.render-{uuid.uuid4().hex}.tmp{output_path.suffix}"
        )
        bilingual_mode = self.config.output.bilingual_mode

        def record_identity(value: dict[str, Any]) -> None:
            if pending_artifacts is None:
                self.db.save_job_artifact(job_id, "render_identity_audit", value)
            else:
                pending_artifacts["render_identity_audit"] = value

        try:
            render_audit = render_ledger.audit(document=trans_doc)
            if not render_audit["export_document_matches_ledger"]:
                record_identity({
                    "render": render_audit,
                    "delivered": {
                        "mapping": "not_exported",
                        "verified": False,
                        "passed": None,
                        "mismatches": [],
                    },
                    "passed": False,
                })
                raise RuntimeError(
                    "Export blocked: canonical-to-render proof failed; no output published "
                    "(see render_identity_audit)."
                )
            exporter.export(
                document=trans_doc,
                output_path=temporary,
                bilingual_mode=bilingual_mode,
            )
            render_audit = render_ledger.audit(document=trans_doc)
            if str(output_format).lower() == "docx":
                delivered_audit = compare_docx_to_rendered(
                    trans_doc, temporary, bilingual_mode,
                    canonical_texts=render_ledger.canonical,
                )
            else:
                delivered_audit = {
                    "mapping": "not_verified_for_format",
                    "format": str(output_format),
                    "verified": False,
                    "passed": None,
                    "mismatches": [],
                }
            identity = {
                "render": render_audit,
                "delivered": delivered_audit,
                "passed": bool(
                    render_audit["passed"]
                    and (delivered_audit["passed"] if str(output_format).lower() == "docx" else True)
                ),
            }
            record_identity(identity)
            if not identity["passed"]:
                failed_part = (
                    "canonical-to-render proof" if not render_audit["passed"] else "DOCX read-back"
                )
                raise RuntimeError(
                    f"Export blocked: {failed_part} failed; no output published "
                    "(see render_identity_audit)."
                )
            temporary.replace(output_path)
        finally:
            temporary.unlink(missing_ok=True)

    def export_completed_job(
        self,
        job_id: str,
        output_path: Path | None = None,
        *,
        output_format: str | None = None,
        bilingual_mode: str | None = None,
        chapter_positions: list[int] | None = None,
        persist_job_output: bool = True,
        saved_prefix: bool = False,
    ) -> Path:
        """Re-export a completed/partially-reviewed job without LLM calls."""
        if not saved_prefix:
            return self._export_completed_job_impl(
                job_id, output_path, output_format=output_format,
                bilingual_mode=bilingual_mode, chapter_positions=chapter_positions,
                persist_job_output=persist_job_output,
            )
        if ((output_format or self.config.output.format).lower() != 'docx'
                or chapter_positions is not None or not persist_job_output):
            raise ValueError('Saved-prefix export requires DOCX and the original job selection')
        job = self.db.get_job(job_id) or {}
        if job.get('raw_status', job.get('status')) not in {'paused', 'paused_error', 'completed'}:
            raise ValueError('Pause the job before requesting a saved-prefix export')
        lease = self.db.get_worker_lease(job_id) or {}
        if lease.get('state') in {'active', 'pausing'}:
            raise JobWorkerBusyError('Saved-prefix export cannot interrupt an active worker')
        claim = self.db.claim_worker(job_id, self.worker_id, allow_stale_reclaim=False)
        if not claim.get('acquired'):
            raise JobWorkerBusyError('Another worker owns this job')
        prior_job = getattr(self, 'current_job_id', None)
        prior_claim = getattr(self, '_worker_claimed', False)
        self.current_job_id, self._worker_claimed = job_id, True
        try:
            self._start_lease_heartbeat()
            return self._export_completed_job_impl(
                job_id, output_path, output_format=output_format,
                bilingual_mode=bilingual_mode, saved_prefix=True,
            )
        except Exception as exc:
            try:
                self.db.log_chunk_event(job_id, -1, "saved_prefix_export_failed", {
                    "error_type": type(exc).__name__, "publication_kind": "saved_prefix_review",
                })
            except Exception:
                logger.exception("Could not record saved-prefix export failure")
            raise
        finally:
            self._stop_lease_heartbeat()
            self.db.release_worker(job_id, self.worker_id, reason='saved_prefix_export_finished')
            self.current_job_id, self._worker_claimed = prior_job, prior_claim

    def _export_completed_job_impl(
        self, job_id: str, output_path: Path | None = None, *,
        output_format: str | None = None, bilingual_mode: str | None = None,
        chapter_positions: list[int] | None = None, persist_job_output: bool = True,
        saved_prefix: bool = False,
    ) -> Path:
        job = self.db.get_job(job_id)
        if not job:
            raise ValueError(f"Job {job_id} not found.")

        self._record_settings_diagnostics(job_id)

        input_path = Path(job["input_path"])
        if output_format:
            self.config.output.format = output_format
        if bilingual_mode:
            self.config.output.bilingual_mode = bilingual_mode

        fmt = self.config.output.format.lower()
        if output_path is None:
            extension = _output_extension(fmt)
            label = 'PARTIAL_REVIEW' if saved_prefix else 'reexported'
            output_path = input_path.parent / f"{input_path.stem}_{label}.{extension}"
        else:
            output_path = Path(output_path)

        if saved_prefix and (output_path.suffix.lower() != '.docx'
                             or output_path.is_symlink()
                             or output_path.resolve() == input_path.resolve()):
            raise ValueError('Saved-prefix export requires a separate regular DOCX output path')
        publication_source_hash = None
        pending_artifacts: dict[str, Any] = {}

        def record_artifact(job_id: str, key: str, value: Any) -> None:
            if saved_prefix:
                pending_artifacts[key] = value
            else:
                self.db.save_job_artifact(job_id, key, value)

        if saved_prefix:
            with input_path.open('rb') as source_stream:
                publication_source_hash = hashlib.file_digest(source_stream, 'sha256').hexdigest()
            if job.get('source_sha256') and publication_source_hash != job['source_sha256']:
                raise ValueError('Saved-prefix export source file changed after job creation')
        structure_artifact = self.db.get_job_artifact(
            job_id, "document_structure_version"
        ) or {}
        document, chunks = self._parse_and_chunk(
            input_path,
            chapter_positions=chapter_positions,
            structure_version=int(structure_artifact.get("version", 1)),
        )
        records = self.db.get_chunks(job_id)
        total_chunks = len(chunks)
        included_paragraphs: set[int] = set()
        if saved_prefix:
            from tarjomeh.jobs.saved_prefix import saved_prefix_count

            count = saved_prefix_count(chunks, records)
            saved_identity_artifact = self.db.get_job_artifact(job_id, 'canonical_chunk_paragraphs_v1') or {}
            identities = saved_identity_artifact.get('chunks', {})
            by_index = {r['chunk_index']: r for r in records}
            for chunk in chunks[:count]:
                identity = identities.get(str(chunk.index), {})
                indices = chunk.metadata.get('paragraph_indices')
                target_units = _target_units_from_identity(by_index[chunk.index]['translation'], identity)
                if (not isinstance(indices, list) or not indices
                        or any(type(i) is not int or i < 0 or i >= len(document.all_paragraphs) for i in indices)
                        or identity.get('paragraph_indices') != indices
                        or identity.get('reconstructed') is not False
                        or indices != sorted(set(indices))
                        or identity.get('source_count') != len(indices)
                        or identity.get('target_count') != len(indices)
                        or identity.get('source_hashes') != [
                            _candidate_text_hash(document.all_paragraphs[i].text) for i in indices]
                        or target_units is None or len(target_units) != len(indices)):
                    raise ValueError('Saved-prefix export requires exact saved paragraph identities')
                included_paragraphs.update(indices)
            chunks = chunks[:count]
        translations: dict[int, str] = {}
        for c_record in records:
            if c_record["status"] in (ChunkStatus.COMPLETED, ChunkStatus.NEEDS_REVIEW) and c_record.get("translation"):
                if not saved_prefix or c_record['chunk_index'] < len(chunks):
                    translations[int(c_record["chunk_index"])] = c_record["translation"]

        missing = [idx for idx in range(len(chunks)) if not translations.get(idx, "").strip()]
        if missing:
            raise RuntimeError(
                "Cannot re-export: missing completed translation for chunk(s) "
                + ", ".join(str(i) for i in missing[:20])
            )

        assembly_options = {"verified_identities": identities} if saved_prefix else {}
        trans_doc = self._assemble_translated_document(
            document, chunks, translations, job_id=job_id, **assembly_options,
        )
        if saved_prefix:
            trans_doc.paragraphs = [p for p in trans_doc.paragraphs if p.index in included_paragraphs]
            trans_doc.metadata['saved_prefix_export'] = {
                'finished_chunks': len(chunks), 'total_selected_chunks': total_chunks,
                'label': 'PARTIAL / REVIEW',
            }
            canonical_identity = audit_canonical_document_identity(trans_doc, chunks, translations)
            if not canonical_identity['lexically_identical']:
                raise RuntimeError('Export blocked: saved-prefix canonical assembly differs')
        else:
            _save_canonical_document_identity(self.db, job_id, trans_doc, chunks, translations)
        render_ledger = RenderChangeLedger(trans_doc)
        protocol_audit = render_ledger.step(
            "protocol_sanitation", sanitize_document_protocol_artifacts
        )
        record_artifact(
            job_id, "protocol_integrity_audit", protocol_audit
        )
        if protocol_audit["remaining_artifact_count"]:
            raise RuntimeError(
                "Re-export blocked: unresolved model-protocol artifacts remain "
                "in translated text."
            )
        note_mode = effective_term_notes_mode(self.config.output.term_notes, fmt)
        memory_state = self.db.get_memory_state(job_id) or {}
        noun_state = memory_state.get("proper_nouns", {})
        proper_nouns = _inline_eligible_nouns_from_state(noun_state)
        noun_categories = dict(noun_state.get("categories", {})) \
            if isinstance(noun_state, dict) else {}
        noun_aliases = _inline_aliases_from_state(noun_state)
        render_ledger.set_authorized(dict(proper_nouns), noun_aliases)

        typographer = PersianTypographer(self.config.to_dict().get("persian"))
        if note_mode in {"inline", "both"}:
            initial_anchor_audit = render_ledger.step(
                "inline_original_anchor",
                ensure_inline_proper_noun_originals,
                dict(proper_nouns),
                typographer,
                noun_categories,
                aliases=noun_aliases,
                return_report=True,
            )
        citation_audit = render_ledger.step(
            "citation_merge", normalize_adjacent_original_citations, dict(proper_nouns)
        )
        fragment_audit = render_ledger.step(
            "original_fragment_reconciliation",
            reconcile_redundant_original_fragments, dict(proper_nouns)
        )
        record_artifact(
            job_id, "original_fragment_reconciliation", fragment_audit
        )
        record_artifact(
            job_id, "citation_format_audit", citation_audit
        )
        original_audit = render_ledger.step(
            "english_original_cleanup",
            audit_inline_english_originals,
            dict(proper_nouns) if note_mode in {"inline", "both"} else {},
        )
        original_audit["stage"] = "before_final_anchor_reconciliation"
        original_audit_passes = [original_audit]
        record_artifact(
            job_id,
            "english_original_audit",
            merge_inline_english_original_audits(original_audit_passes),
        )
        if note_mode in {"inline", "both"}:
            anchor_audit = cast(
                dict[str, Any],
                render_ledger.step(
                    "inline_original_anchor",
                    ensure_inline_proper_noun_originals,
                    dict(proper_nouns),
                    typographer,
                    noun_categories,
                    aliases=noun_aliases,
                    return_report=True,
                ),
            )
            anchor_audit.update({
                "initial_inserted_count": int(
                    initial_anchor_audit.get("inserted_count", 0)
                ),
                "initial_missing_target_count": int(
                    initial_anchor_audit.get("missing_target_count", 0)
                ),
                "final_reconciliation": True,
            })
            record_artifact(
                job_id, "english_original_anchor_audit", anchor_audit
            )
            final_citation_audit = render_ledger.step(
                "citation_merge", normalize_adjacent_original_citations, dict(proper_nouns)
            )
            final_fragment_audit = render_ledger.step(
                "original_fragment_reconciliation",
                reconcile_redundant_original_fragments, dict(proper_nouns)
            )
            fragment_audit = {
                "removed_count": int(fragment_audit.get("removed_count", 0))
                + int(final_fragment_audit.get("removed_count", 0)),
                "changes": list(fragment_audit.get("changes", []) or [])
                + list(final_fragment_audit.get("changes", []) or []),
                "final_anchor_reconciliation": True,
            }
            record_artifact(
                job_id, "original_fragment_reconciliation", fragment_audit
            )
            citation_audit = {
                "normalized_count": int(citation_audit.get("normalized_count", 0))
                + int(final_citation_audit.get("normalized_count", 0)),
                "changes": list(citation_audit.get("changes", []) or [])
                + list(final_citation_audit.get("changes", []) or []),
                "final_anchor_reconciliation": True,
            }
            record_artifact(
                job_id, "citation_format_audit", citation_audit
            )
            post_fragment_anchor_audit = cast(
                dict[str, Any],
                render_ledger.step(
                    "inline_original_anchor",
                    ensure_inline_proper_noun_originals,
                    dict(proper_nouns),
                    typographer,
                    noun_categories,
                    aliases=noun_aliases,
                    return_report=True,
                ),
            )
            post_fragment_citation_audit = render_ledger.step(
                "citation_merge", normalize_adjacent_original_citations, dict(proper_nouns)
            )
            anchor_audit.update({
                "post_fragment_inserted_count": int(
                    post_fragment_anchor_audit.get("inserted_count", 0)
                ),
                "post_fragment_missing_target_count": int(
                    post_fragment_anchor_audit.get("missing_target_count", 0)
                ),
                "final_reconciliation_stage": "after_fragment_cleanup",
            })
            record_artifact(
                job_id, "english_original_anchor_audit", anchor_audit
            )
            citation_audit = {
                "normalized_count": int(citation_audit.get("normalized_count", 0))
                + int(post_fragment_citation_audit.get("normalized_count", 0)),
                "changes": list(citation_audit.get("changes", []) or [])
                + list(post_fragment_citation_audit.get("changes", []) or []),
                "final_anchor_reconciliation": True,
                "final_reconciliation_stage": "after_fragment_cleanup",
            }
            record_artifact(
                job_id, "citation_format_audit", citation_audit
            )
            original_audit = render_ledger.step(
                "english_original_cleanup",
                audit_inline_english_originals, dict(proper_nouns)
            )
            original_audit["stage"] = "after_fragment_cleanup"
            original_audit_passes.append(original_audit)
            record_artifact(
                job_id,
                "english_original_audit",
                merge_inline_english_original_audits(original_audit_passes),
            )
        if note_mode != "inline" and fmt in {"docx", "epub", "markdown"}:
            glossary_manager = GlossaryManager()
            glossary_paths = []
            if self.config.glossary.path:
                glossary_paths.append(Path(self.config.glossary.path))
            glossary_paths.extend(
                Path(path) for path in (self.config.glossary.paths or [])
                if Path(path) not in glossary_paths
            )
            glossary_manager.load_many(glossary_paths, ignore_missing=True)

            note_artifact = self.db.get_job_artifact(job_id, "term_notes") or {}
            persisted_terms = {
                str(note.get("original", "")): str(
                    note.get("transliteration", "")
                )
                for note in note_artifact.get("notes", [])
                if isinstance(note, dict)
                and note.get("original")
                and note.get("transliteration")
            }
            apply_term_notes(
                trans_doc,
                glossary_manager,
                dict(proper_nouns),
                typographer,
                domain=self.config.translation.domain,
                mode=note_mode,
                extra_terms=persisted_terms,
                aliases=noun_aliases,
            )
        rendered_language_repair = (
            render_ledger.step(
                "render_language_repair",
                repair_document_source_grounded_language_artifacts,
                allowed_originals=tuple(proper_nouns),
            )
        )
        record_artifact(
            job_id, "final_rendered_language_repair", rendered_language_repair
        )
        identifier_audit = render_ledger.step(
            "identifier_restoration", restore_document_source_identifiers
        )
        record_artifact(
            job_id, "final_identifier_reconciliation", identifier_audit
        )
        final_original_audit = render_ledger.step(
            "english_original_cleanup",
            audit_inline_english_originals,
            dict(proper_nouns) if note_mode in {"inline", "both"} else {},
        )
        final_original_audit["stage"] = "final_rendered_document"
        original_audit_passes.append(final_original_audit)
        original_audit = merge_inline_english_original_audits(
            original_audit_passes
        )
        original_audit["final_reconciliation_stage"] = (
            "final_rendered_document"
        )
        record_artifact(
            job_id, "english_original_audit", original_audit
        )
        final_text_audit = audit_document_final_text(
            trans_doc,
            allowed_originals=tuple(proper_nouns),
            anchor_context={"authorized": dict(proper_nouns), "aliases": noun_aliases},
        )
        record_artifact(
            job_id, "final_text_quality_audit", final_text_audit
        )
        exporter_cls = get_exporter(fmt)
        exporter = exporter_cls(self.config.to_dict().get(fmt))
        if saved_prefix:
            stem = output_path.stem.removesuffix('_PARTIAL_REVIEW')
            output_path = output_path.with_name(f'{stem}_{uuid.uuid4().hex}_PARTIAL_REVIEW.docx')
            self._export_with_render_identity(
                job_id, trans_doc, exporter, output_path, render_ledger, fmt,
                pending_artifacts=pending_artifacts,
            )
            with input_path.open('rb') as source_stream:
                if hashlib.file_digest(source_stream, 'sha256').hexdigest() != publication_source_hash:
                    raise ValueError('Saved-prefix source changed while rendering')
            # An ambiguous DB commit must never result in deleting a referenced file.
            self.db.publish_saved_prefix(
                job_id, self.worker_id, output_path, canonical_identity,
                total_selected_chunks=total_chunks,
                output_sha256=hashlib.sha256(output_path.read_bytes()).hexdigest(),
                output_bytes=output_path.stat().st_size,
                expected_source_hash=job.get('source_sha256'),
                expected_chunks=[(c.text, translations[c.index]) for c in chunks],
                saved_identity_artifact=saved_identity_artifact,
                publication_artifacts=pending_artifacts,
            )
            return output_path
        self._export_with_render_identity(
            job_id, trans_doc, exporter, output_path, render_ledger, fmt,
        )
        if persist_job_output:
            self.db.update_job_status(
                job_id,
                job.get("raw_status", job["status"]),
                output_path=output_path,
            )
            self.db.log_event(job_id, "INFO", f"Re-exported job to {output_path}")
        return output_path

    def _record_settings_diagnostics(self, job_id: str) -> None:
        for diagnostic in getattr(self.config, "_load_diagnostics", []):
            self.db.log_chunk_event(job_id, -1, "settings_env_difference", diagnostic)
        self.config._load_diagnostics = []

    def _synchronize_curated_policy(
        self, job_id: str, memory: MemoryManager, glossary: GlossaryManager,
    ) -> None:
        review = self.db.get_job_artifact(job_id, "book_term_review_v1") or {}
        conflicts = []
        for term in review.get("proposals", []):
            if term.get("status") != "approved":
                continue
            for entry in glossary.entries:
                if (
                    entry.is_auto
                    or entry.source.casefold() != str(term.get("source", "")).casefold()
                    or entry.target == term.get("target")
                ):
                    continue
                from tarjomeh.glossary.book_review import curated_conflicting_entries

                if not curated_conflicting_entries(str(term.get("source", "")),
                                                    str(term.get("target", "")), [entry], term):
                    continue
                conflicts.append({"source": entry.source, "sense_id": term.get("sense_id", ""),
                                  "reason": "curated_revision_conflicts_with_saved_approval"})
        if conflicts:
            self.db.log_chunk_event(
                job_id, -1, "curated_revision_conflict", {"conflicts": conflicts}
            )
            self.db.update_job_status(
                job_id,
                JobStatus.PAUSED_ERROR,
                "Curated glossary conflicts with saved book approvals",
            )
            raise ValueError(
                "Curated glossary conflicts with saved book approvals; "
                "restore the glossary or start a new job"
            )
        report = memory.synchronize_curated(glossary.entries)
        self.db.log_chunk_event(job_id, -1, "curated_revision_reconciled", report)

    def retranslate_chunk(self, job_id: str, chunk_index: int) -> str:
        policy = self.db.get_job_artifact(job_id, "quality_policy_v2085") or {}
        if policy.get("version") != 1:
            return self._retranslate_chunk_impl(job_id, chunk_index)
        from tarjomeh.jobs.retranslation import staged_retranslation

        original = self.db
        prior_job = getattr(self, "current_job_id", None)
        prior_claim = bool(getattr(self, "_worker_claimed", False))
        lease = original.claim_worker(job_id, self.worker_id)
        if not lease.get("acquired"):
            raise JobWorkerBusyError("Another worker owns this job")
        self.current_job_id, self._worker_claimed = job_id, True
        self._manual_start_paused = (original.get_job(job_id) or {}).get(
            "raw_status"
        ) == JobStatus.PAUSED
        self._start_lease_heartbeat()
        try:
            with staged_retranslation(original, job_id, chunk_index) as stage:
                self.db = stage
                self._manual_attempt_admitted = False
                result = self._retranslate_chunk_impl(job_id, chunk_index)
                stage.admitted = self._manual_attempt_admitted
            return result
        finally:
            self.db = original
            self._stop_lease_heartbeat()
            original.release_worker(job_id, self.worker_id, reason="manual_retranslation_finished")
            self.current_job_id, self._worker_claimed = prior_job, prior_claim
            self._manual_start_paused = False

    def _retranslate_chunk_impl(self, job_id: str, chunk_index: int) -> str:
        """Retranslate one chunk for editor review without touching others."""
        job = self.db.get_job(job_id)
        if not job:
            raise ValueError(f"Job {job_id} not found.")

        self._record_settings_diagnostics(job_id)

        structure_artifact = self.db.get_job_artifact(
            job_id, "document_structure_version"
        ) or {}
        document, chunks = self._parse_and_chunk(
            Path(job["input_path"]),
            structure_version=int(structure_artifact.get("version", 1)),
        )
        # Same index-only assumption as resume, so the same guard applies.
        self._verify_resume_alignment(job_id, chunks)
        if chunk_index < 0 or chunk_index >= len(chunks):
            raise ValueError(f"Chunk {chunk_index} is out of range.")

        translations: dict[int, str] = {}
        for c_record in self.db.get_chunks(job_id):
            if c_record.get("translation"):
                translations[int(c_record["chunk_index"])] = c_record["translation"]

        glossary_manager = GlossaryManager()
        glossary_paths: list[Path] = []
        primary_glossary = getattr(self.config.glossary, "path", "")
        if primary_glossary:
            glossary_paths.append(Path(primary_glossary))
        for extra_path in getattr(self.config.glossary, "paths", []) or []:
            p = Path(extra_path)
            if p not in glossary_paths:
                glossary_paths.append(p)
        glossary_manager.load_many(glossary_paths, ignore_missing=True)
        if not self.config.translation.review_book_terms_before_translating:
            _merge_approved_book_terms(self.db, job_id, glossary_manager)

        memory_manager = MemoryManager(self.config)
        saved_mem = self.db.get_memory_state(job_id)
        if saved_mem:
            memory_manager.from_dict(saved_mem)
        policy = self.db.get_job_artifact(job_id, "quality_policy_v2085") or {}
        full_memory = None
        prior_nouns = None
        if policy.get("version") == 1:
            memory_manager.quality_policy_version = 1
            self._synchronize_curated_policy(job_id, memory_manager, glossary_manager)
            full_memory = memory_manager
            memory_manager, isolation_report = full_memory.prior_context_view(
                chunk_index, self.db.get_chunks(job_id),
            )
            prior_nouns = deepcopy(memory_manager.proper_nouns.serialize())
            self.db.log_chunk_event(
                job_id, chunk_index, "retranslation_context_isolation", isolation_report
            )
        for entry in glossary_manager.entries:
            if (memory_manager.quality_policy_version < 1
                    and bool(getattr(entry, "include_original", False))):
                memory_manager.proper_nouns.add_noun(
                    entry.source,
                    entry.target,
                    category="approved_term",
                    provenance="curated_glossary",
                )
        research_artifact = self.db.get_job_artifact(job_id, "book_research")
        if research_artifact is not None:
            memory_manager.book_context = _research_context_for_memory(
                research_artifact,
                book_title=document.title,
                include_suggestions=(
                    not self.config.translation.review_book_terms_before_translating
                ),
            )

        web_searcher = WebContextSearcher(self.config, self.llm_client)
        saved_search_state = self.db.get_job_artifact(
            job_id, "web_search_state"
        )
        if saved_search_state:
            web_searcher.import_state(saved_search_state)
        compliance_checker = GlossaryComplianceChecker()
        critique_tool = TranslationCritique(
            llm_client=self.critic_client,
            max_parse_retries=self.config.translation.qa_json_retries,
        )
        refiner_tool = TranslationRefiner(
            llm_client=self.llm_client,
            max_iterations=self.config.translation.max_refine_iterations,
            max_parse_retries=self.config.translation.qa_json_retries,
        )
        back_translator = BackTranslator(
            llm_client=self.critic_client,
            sample_pct=self.config.translation.back_translation_sample_pct,
        )

        previous_translation = translations.get(chunk_index, "")
        try:
            translation = self._translate_single_chunk(
                idx=chunk_index,
                chunk=chunks[chunk_index],
                memory_manager=memory_manager,
                web_searcher=web_searcher,
                glossary_manager=glossary_manager,
                compliance_checker=compliance_checker,
                critique_tool=critique_tool,
                refiner_tool=refiner_tool,
                back_translator=back_translator,
                translations=(
                    {index: value for index, value in translations.items() if index < chunk_index}
                    if full_memory is not None else translations
                ),
                job_id=job_id,
                adjacent_source_context=_adjacent_source_context(chunks, chunk_index),
            )
        finally:
            if full_memory is not None:
                # Spending is not canonical authority and is never refunded by
                # a rejected candidate or an interrupted retranslation.
                self.db.save_job_artifact(job_id, "web_search_state", web_searcher.export_state())
        if (
            getattr(self.config.translation, "enable_integrity_gate", True)
            and previous_translation.strip()
        ):
            manual_gate = PostEditIntegrityGate(
                note_evidence=chunks[chunk_index].metadata.get("source_note_evidence_v1"),
                formula_evidence=chunks[chunk_index].metadata.get("source_formula_evidence_v1"),
                note_source=chunks[chunk_index].text,
                source_paragraphs=_chunk_source_paragraphs(chunks[chunk_index]),
                min_retention_ratio=getattr(
                    self.config.translation, "integrity_min_retention_ratio", 0.65
                ),
                max_growth_ratio=getattr(
                    self.config.translation, "integrity_max_growth_ratio", 1.75
                ),
            )
            eligible_originals = {
                value.casefold()
                for value in memory_manager.proper_nouns.inline_eligible_nouns()
            }
            manual_allowed_originals = [
                value for value in protected_english_originals(
                    chunks[chunk_index].text, previous_translation
                )
                if value.casefold() in eligible_originals
            ]
            manual_result = manual_gate.evaluate(
                chunks[chunk_index].text,
                translation,
                previous=previous_translation,
                stage="manual_retranslation",
                protect_inline_english=effective_term_notes_mode(
                    self.config.output.term_notes,
                    self.config.output.format,
                ) in {"inline", "both"},
                allowed_inline_originals=manual_allowed_originals,
            )
            self.db.log_chunk_event(
                job_id, chunk_index, "integrity_check_completed",
                manual_result.to_dict(),
            )
            if not manual_result.accepted:
                self.db.log_chunk_event(
                    job_id, chunk_index, "integrity_edit_rejected",
                    manual_result.to_dict(),
                )
                if full_memory is not None:
                    return previous_translation
                translation = previous_translation
        if full_memory is not None and prior_nouns is not None:
            full_memory.merge_admitted_mapping_changes(
                prior_nouns, memory_manager.proper_nouns.serialize()
            )
            memory_manager = full_memory
        checkpoint_translation, paragraph_identity = (
            _canonical_chunk_paragraph_identity(
                chunks[chunk_index], translation
            )
        )
        if checkpoint_translation != translation:
            raise ParagraphIdentityError(
                "Reviewed manual candidate changed during checkpoint paragraph "
                "identity reconstruction."
            )
        _ensure_chunk_review_reason(self.db, job_id, chunk_index)
        final_status = (
            ChunkStatus.NEEDS_REVIEW
            if _chunk_needs_review(self.db, job_id, chunk_index)
            else ChunkStatus.COMPLETED
        )
        memory_admission = _chunk_memory_admission(
            self.db,
            job_id,
            chunk_index,
            self.config.translation.critique_threshold,
            candidate_text=translation,
        )
        style_policy = _chunk_style_policy(
            self.db, job_id, chunk_index, candidate_text=translation
        )
        memory_policy = memory_manager.update_after_translation(
            chunks[chunk_index],
            translation,
            quality_approved=memory_admission["quality_approved"],
            style_approved=style_policy["approved"],
            long_term_reliable=memory_admission["long_term_reliable"],
            short_term_trust=memory_admission["short_term_trust"],
            reliability_reasons=memory_admission["reliability_reasons"],
            style_excluded_paragraphs=style_policy["excluded_paragraphs"],
            style_evidence=style_policy,
        )
        memory_policy["style_policy_reason"] = style_policy["reason"]
        memory_policy["disqualifying_reliability_reasons"] = (
            memory_admission["disqualifying_reliability_reasons"]
        )
        memory_policy["advisory_reliability_reasons"] = (
            memory_admission["advisory_reliability_reasons"]
        )
        memory_policy["grounded_unresolved_issue_ids"] = (
            memory_admission["grounded_unresolved_issue_ids"]
        )
        memory_policy["final_quality_authority"] = (
            memory_admission["final_quality"]["durable_authority"]
        )
        memory_policy["final_quality_issue_status_counts"] = (
            memory_admission["final_quality"]["issue_status_counts"]
        )
        self.db.log_chunk_event(
            job_id, chunk_index, "memory_update_policy", memory_policy
        )
        self.db.commit_chunk_checkpoint(
            job_id,
            chunk_index,
            final_status,
            translation,
            memory_manager.to_dict(),
            search_state=web_searcher.export_state(),
            paragraph_identity=paragraph_identity,
            candidate_selection=_candidate_selection_for_checkpoint(
                self.db,
                job_id,
                chunk_index,
                translation,
                paragraph_identity,
            ),
            canonical_admission=_final_canonical_admission_payload(
                translation, paragraph_identity
            ),
            final_quality_admission=memory_admission["final_quality"],
            source_obligation_resolution=_source_obligation_resolution_payload(
                chunks[chunk_index].text, translation
            ),
        )
        self.db.log_event(job_id, "INFO", f"Retranslated chunk {chunk_index}.")
        self._manual_attempt_admitted = True
        return translation

    def _canonicalize_final_translation(
        self,
        job_id: str,
        chunk_index: int,
        chunk: Chunk,
        translation: str,
    ) -> str:
        """Store the same source-safe final text later used by every exporter."""
        canonical = PersianTypographer(
            self.config.to_dict().get("persian")
        ).process(translation)
        typography_changed = canonical != translation
        # Paragraph-local repairs (optional affixes, orphan dashes) are
        # admitted here, before the canonical hash, one aligned paragraph at a
        # time with the same monotonic gate the final render uses.
        repair_candidate, repair_report = repair_source_grounded_paragraphs(
            chunk.text,
            canonical,
            _paragraph_structural_roles(chunk, len(split_paragraphs(canonical))),
            require_monotonic=True,
            allowed_originals=protected_english_originals(chunk.text, canonical),
            chapter_title=str(chunk.metadata.get("chapter_title", "")),
            whole_chunk_audit_role=str(chunk.metadata.get("structure_role", "body")),
        )
        repair_proposed = bool(
            repair_report.get("repairs") or repair_report.get("rejected")
        )
        repair_accepted = False
        structure_conflicts: list[dict[str, Any]] = []
        if repair_candidate != canonical:
            identifiers_unchanged = (
                extract_identifiers(repair_candidate)
                == extract_identifiers(canonical)
                and extract_labeled_identifier_surfaces(repair_candidate)
                == extract_labeled_identifier_surfaces(canonical)
            )
            repair_accepted = identifiers_unchanged
            if repair_accepted:
                canonical = repair_candidate
        canonical, citation_house_style_changes = (
            normalize_citation_house_style_text(canonical)
        )
        canonical, final_source_artifact_report = (
            _restore_source_bound_artifacts(
                chunk.text, canonical, note_evidence=chunk.metadata.get("source_note_evidence_v1"),
            )
        )
        canonical, proven_surface_edits = repair_proven_surface_artifacts(
            chunk.text,
            canonical,
            structural_role="mixed",
            paragraph_roles=_paragraph_structural_roles(
                chunk, len(split_paragraphs(canonical))
            ),
        )
        structure_conflicts = _introduced_structure_conflicts(
            chunk.text, translation, canonical
        )
        if structure_conflicts:
            canonical = translation
            repair_accepted = False
            proven_surface_edits = []
            citation_house_style_changes = []
            canonical, final_source_artifact_report = (
                _restore_source_bound_artifacts(
                    chunk.text, canonical, note_evidence=chunk.metadata.get("source_note_evidence_v1"),
                )
            )
        missing_identifiers = extract_identifiers(chunk.text) - extract_identifiers(
            canonical
        )
        missing_labeled_identifiers = (
            extract_labeled_identifier_surfaces(chunk.text)
            - extract_labeled_identifier_surfaces(canonical)
        )
        if missing_identifiers or missing_labeled_identifiers:
            raise ValueError(
                "Final source-identifier admission failed after deterministic "
                f"repair: identifiers={dict(missing_identifiers)}, "
                f"labeled={dict(missing_labeled_identifiers)}"
            )
        canonical_target_hash = hashlib.sha256(
            canonical.strip().encode("utf-8")
        ).hexdigest()
        self.db.log_chunk_event(
            job_id,
            chunk_index,
            "final_candidate_typography",
            {
                "stage": "pre_memory_final_typography",
                "changed": canonical != translation,
                "typography_changed": typography_changed,
                "accepted": True,
                "before_chars": len(translation),
                "after_chars": len(canonical),
                "source_grounded_repair_proposed": repair_proposed,
                "source_grounded_repair_accepted": repair_accepted,
                "proven_surface_edits": proven_surface_edits,
                "source_grounded_repairs": repair_report.get("repairs", []),
                "final_source_artifact_reconciliation": (
                    final_source_artifact_report
                ),
                "citation_house_style_changes": citation_house_style_changes,
                "canonical_target_hash": canonical_target_hash,
                "source_structure_conflicts": structure_conflicts,
                "policy": (
                    "The exact idempotent exporter typography, exact source "
                    "identifiers and only "
                    "identifier-preserving, monotonically improving deterministic "
                    "repairs are stored in DB continuity and all four memory layers."
                ),
            },
        )
        return canonical

    @staticmethod
    def _chunk_chapter_position(chunk: Chunk) -> int:
        return int(chunk.metadata.get("chapter_position", 1))

    def _chapter_checkpoint_intent(
        self,
        job_id: str,
        chunks: list[Chunk],
        chunk_index: int,
        *,
        recovery: str = "normal_boundary",
    ) -> dict[str, Any] | None:
        """Describe a requested, unreached chapter boundary without claiming it."""
        if chunk_index >= len(chunks) - 1:
            return None
        current = self._chunk_chapter_position(chunks[chunk_index])
        following = self._chunk_chapter_position(chunks[chunk_index + 1])
        if current == following:
            return None

        requested = (
            self.config.translation.pause_after_each_chapter
            or self.config.translation.stop_after_chapter == current
        )
        if not requested:
            return None

        artifact = self.db.get_job_artifact(job_id, "chapter_checkpoints") or {}
        reached = {
            int(value) for value in artifact.get("reached_positions", [])
        }
        if current in reached:
            return None
        manifest = self.db.get_job_artifact(job_id, "chapter_manifest") or {}
        manifest_title = next(
            (
                str(item.get("title", ""))
                for item in manifest.get("chapters", [])
                if isinstance(item, dict)
                and int(item.get("position", 0) or 0) == current
            ),
            "",
        )
        selected_positions = list(self.config.translation.chapter_selection)
        preview_positions = (
            [position for position in selected_positions if position <= current]
            if selected_positions else list(range(1, current + 1))
        )
        return {
            "chapter_position": current,
            "chapter_title": manifest_title or chunks[chunk_index].chapter_title,
            "boundary_chunk_index": int(chunk_index),
            "following_chapter_position": following,
            "preview_positions": preview_positions,
            "recovery": recovery,
        }

    def _recover_pending_chapter_checkpoint(
        self,
        job_id: str,
        chunks: list[Chunk],
        translations: dict[int, str],
    ) -> dict[str, Any] | None:
        """Return durable or inferred legacy checkpoint work before translation."""
        artifact = self.db.get_job_artifact(job_id, "chapter_checkpoints") or {}
        reached = {
            int(value) for value in artifact.get("reached_positions", [])
        }
        pending = artifact.get("pending")
        if isinstance(pending, dict):
            try:
                position = int(pending["chapter_position"])
                boundary = int(pending["boundary_chunk_index"])
            except (KeyError, TypeError, ValueError):
                pending = None
            else:
                if (
                    position not in reached
                    and 0 <= boundary < len(chunks) - 1
                    and boundary in translations
                    and self._chunk_chapter_position(chunks[boundary]) == position
                    and self._chunk_chapter_position(chunks[boundary + 1]) != position
                ):
                    fresh = self._chapter_checkpoint_intent(
                        job_id,
                        chunks,
                        boundary,
                        recovery=str(pending.get("recovery", "pending_retry")),
                    )
                    if fresh is not None:
                        for key in (
                            "created_at",
                            "failure_count",
                            "last_error",
                            "last_failure_at",
                            "late_recovery",
                        ):
                            if key in pending:
                                fresh[key] = pending[key]
                        return fresh

        for index in range(len(chunks) - 1):
            if index not in translations:
                continue
            intent = self._chapter_checkpoint_intent(
                job_id,
                chunks,
                index,
                recovery="legacy_completed_boundary",
            )
            if intent is None:
                continue
            later_completed = any(
                later_index in translations
                for later_index in range(index + 1, len(chunks))
            )
            intent["late_recovery"] = later_completed
            self.db.save_pending_chapter_checkpoint(job_id, intent)
            self.db.log_chunk_event(
                job_id,
                index,
                "legacy_checkpoint_recovered",
                {
                    **intent,
                    "message": (
                        "A completed requested chapter boundary had no durable "
                        "publication record. Preview publication was recovered "
                        "before any additional work in this worker generation."
                    ),
                },
            )
            if later_completed:
                self.db.log_chunk_event(
                    job_id,
                    index,
                    "late_chapter_checkpoint_recovery",
                    {
                        **intent,
                        "message": (
                            "Later completed chunks were preserved, but the "
                            "missed chapter preview is being published before "
                            "this worker can perform any new translation work."
                        ),
                    },
                )
            return intent
        return None

    def _publish_chapter_checkpoint(
        self,
        job_id: str,
        checkpoint: dict[str, Any],
        output_path: Path,
    ) -> Path:
        """Idempotently publish a verified preview before exposing PAUSED."""
        output_path = Path(output_path)
        suffix = output_path.suffix
        temporary_path = output_path.with_name(
            f".{output_path.stem}.checkpoint-{uuid.uuid4().hex}.tmp{suffix}"
        )
        chunk_index = int(checkpoint["boundary_chunk_index"])
        self.db.log_chunk_event(
            job_id,
            chunk_index,
            "chapter_checkpoint_preview_export_started",
            {**checkpoint, "temporary_path": str(temporary_path)},
        )
        try:
            partial_path = self.export_completed_job(
                job_id,
                temporary_path,
                chapter_positions=[
                    int(value)
                    for value in checkpoint.get("preview_positions", [])
                ],
                persist_job_output=False,
            )
            if not partial_path.is_file() or partial_path.stat().st_size <= 0:
                raise RuntimeError(
                    "Checkpoint exporter returned without a non-empty preview."
                )
            output_bytes = partial_path.stat().st_size
            output_digest = hashlib.sha256()
            with partial_path.open("rb") as preview_file:
                for block in iter(lambda: preview_file.read(1024 * 1024), b""):
                    output_digest.update(block)
            output_sha256 = output_digest.hexdigest()
            partial_path.replace(output_path)
            self.db.complete_chapter_checkpoint(
                job_id,
                checkpoint,
                output_path,
                output_sha256=output_sha256,
                output_bytes=output_bytes,
            )
        except Exception as exc:
            temporary_path.unlink(missing_ok=True)
            message = (
                "Chapter checkpoint preview export failed: "
                f"{type(exc).__name__}: {exc}"
            )
            self.db.fail_chapter_checkpoint(job_id, checkpoint, message)
            self.db.log_chunk_event(
                job_id,
                chunk_index,
                "chapter_checkpoint_preview_export_failed",
                {**checkpoint, "error": message, "retryable": True},
            )
            raise
        self.db.log_chunk_event(
            job_id,
            chunk_index,
            "chapter_checkpoint_preview_published",
            {
                **checkpoint,
                "output_path": str(output_path),
                "output_sha256": output_sha256,
                "output_bytes": output_bytes,
            },
        )
        return output_path

    def _parse_and_chunk(
        self,
        input_path: Path,
        chapter_positions: list[int] | None = None,
        structure_version: int = 6,
    ) -> tuple[Document, list[Chunk]]:
        parser = self._get_parser(input_path)
        if hasattr(parser, "structure_version"):
            parser.structure_version = max(1, int(structure_version))
        document = parser.parse(input_path)
        selection = (
            chapter_positions
            if chapter_positions is not None
            else self.config.translation.chapter_selection
        )
        document = apply_chapter_selection(document, selection)

        def token_counter(text: str) -> int:
            return self.llm_client.count_tokens(text)

        if self.config.chunking.strategy == "semantic":
            chunker = SemanticChunker(
                max_tokens=self.config.chunking.max_chunk_tokens,
                overlap_sentences=self.config.chunking.overlap_sentences,
                token_counter=token_counter,
            )
        else:
            chunker = FixedChunker(
                max_tokens=self.config.chunking.max_chunk_tokens,
                token_counter=token_counter,
            )
        chunks = chunker.chunk(document)
        attach_chunk_note_evidence(document, chunks)
        return document, chunks

    def _assemble_translated_document(
        self,
        document: Document,
        chunks: list[Chunk],
        translations: dict[int, str],
        *,
        job_id: str | None = None,
        verified_identities: dict[str, Any] | None = None,
    ) -> TranslatedDocument:
        """Assemble translated chunks into document paragraphs."""
        original_paragraphs = document.all_paragraphs
        translated_paragraphs: list[TranslatedParagraph | None] = [None] * len(original_paragraphs)
        fallback_idx = 0
        identity_artifact = (
            self.db.get_job_artifact(job_id, "canonical_chunk_paragraphs_v1")
            if job_id else None
        ) or {}
        identities = (
            verified_identities if verified_identities is not None
            else identity_artifact.get("chunks", {})
        )
        if not isinstance(identities, dict):
            identities = {}

        for idx, chunk in enumerate(chunks):
            chunk_translation = translations.get(idx, "")
            # chunk.metadata is dict[str, object], so narrow once here rather
            # than leaving every downstream len()/index/call site untyped.
            _raw_indices = chunk.metadata.get("paragraph_indices")
            para_indices: list[int] = (
                [int(value) for value in _raw_indices]
                if isinstance(_raw_indices, list) else []
            )
            tgt_paras = _target_units_from_identity(
                chunk_translation, identities.get(str(idx))
            )
            if tgt_paras is None:
                if verified_identities is not None:
                    raise ValueError("Saved-prefix export lost its verified paragraph identity")
                canonical_translation, reconstructed_identity = (
                    _canonical_chunk_paragraph_identity(chunk, chunk_translation)
                )
                chunk_translation = canonical_translation
                translations[idx] = canonical_translation
                tgt_paras = _target_units_from_identity(
                    canonical_translation, reconstructed_identity
                ) or []
                identities[str(idx)] = reconstructed_identity
                if job_id:
                    self.db.save_job_artifact(
                        job_id,
                        "canonical_chunk_paragraphs_v1",
                        {"version": 1, "chunks": identities},
                    )
                    if reconstructed_identity["reconstructed"]:
                        self.db.update_chunk(
                            job_id, idx, ChunkStatus.NEEDS_REVIEW,
                            canonical_translation,
                        )
                    self.db.log_chunk_event(
                        job_id,
                        idx,
                        (
                            "paragraph_identity_reconstructed"
                            if reconstructed_identity["reconstructed"]
                            else "paragraph_identity_migrated"
                        ),
                        {
                            **reconstructed_identity,
                            "stage": "reexport_legacy_recovery",
                            "memory_eligible": False,
                        },
                    )
            degraded_alignment = bool(
                para_indices and len(para_indices) != len(tgt_paras)
            )

            if para_indices:
                try:
                    aligned = _align_chunk_translation(
                        original_paragraphs=original_paragraphs,
                        para_indices=para_indices,
                        tgt_paras=tgt_paras,
                        chunk_translation=chunk_translation,
                        strict_paragraph_identity=True,
                    )
                except ParagraphIdentityError as exc:
                    # No job_id in scope here, so this path only warns and
                    # reconstructs; the run() assembly above records the event.
                    logger.warning(
                        "Chunk %d: %s Falling back to proportional alignment.",
                        idx, exc,
                    )
                    aligned = _align_chunk_translation(
                        original_paragraphs=original_paragraphs,
                        para_indices=para_indices,
                        tgt_paras=tgt_paras,
                        chunk_translation=chunk_translation,
                        strict_paragraph_identity=False,
                    )
                for pid, t in aligned:
                    if pid < len(original_paragraphs):
                        orig_para = original_paragraphs[pid]
                        existing = translated_paragraphs[pid]
                        if existing is None:
                            translated_paragraphs[pid] = TranslatedParagraph(
                                index=pid,
                                source_text=orig_para.text,
                                translated_text=t,
                                heading_level=orig_para.heading_level,
                                metadata=_translated_paragraph_metadata(
                                    orig_para.metadata,
                                    translated_text=t,
                                    degraded_alignment=degraded_alignment,
                                ),
                            )
                        elif t:
                            existing.translated_text = (
                                f"{existing.translated_text.rstrip()} {t}".strip()
                                if existing.translated_text.strip()
                                else t
                            )
            else:
                src_paras = [p.strip() for p in chunk.text.split("\n\n") if p.strip()]
                aligned_pairs = list(zip(src_paras, tgt_paras)) if len(src_paras) == len(tgt_paras) else [
                    (
                        src_paras[i] if i < len(src_paras) else "",
                        tgt_paras[i] if i < len(tgt_paras) else "",
                    )
                    for i in range(max(len(src_paras), len(tgt_paras)))
                ]
                for s, t in aligned_pairs:
                    if fallback_idx < len(original_paragraphs):
                        orig_para = original_paragraphs[fallback_idx]
                        translated_paragraphs[fallback_idx] = TranslatedParagraph(
                            index=fallback_idx,
                            source_text=s,
                            translated_text=t,
                            heading_level=orig_para.heading_level,
                            metadata=_translated_paragraph_metadata(
                                orig_para.metadata,
                                translated_text=t,
                                degraded_alignment=degraded_alignment,
                            ),
                        )
                        fallback_idx += 1

        final_translated_paragraphs: list[TranslatedParagraph] = []
        for pid, orig_para in enumerate(original_paragraphs):
            pt = translated_paragraphs[pid]
            final_translated_paragraphs.append(
                pt if pt is not None else TranslatedParagraph(
                    index=pid,
                    source_text=orig_para.text,
                    translated_text="",
                    heading_level=orig_para.heading_level,
                    metadata=orig_para.metadata,
                )
            )

        assembled = TranslatedDocument(
            title=document.title,
            author=document.author,
            paragraphs=final_translated_paragraphs,
            metadata={
                **document.metadata,
                "chapter_page_breaks": bool(
                    self.config.output.chapter_page_breaks
                ),
            },
        )
        if job_id:
            self._bind_document_book_originals(assembled, chunks, job_id)
        return assembled

    def _bind_document_book_originals(
        self, document: TranslatedDocument, chunks: list[Chunk], job_id: str,
    ) -> None:
        from tarjomeh.glossary.book_review import (
            bind_original_introductions,
            resolve_reviewed_book_terms,
        )

        review = self.db.get_job_artifact(job_id, "book_term_review_v1") or {}
        version = review.get("review_version")
        if (type(version) is not int or version not in {1, 2, 3, 4}
                or review.get("phase") not in {"started", "skipped"}
                or (version != 4 and review.get("phase") != "started")):
            return
        if review.get("source_sha256") != self.db.get_job_source_hash(job_id):
            raise ValueError("Book-term approval belongs to a different source")
        entries = (self.db.get_job_artifact(job_id, "book_term_body_index_v1") or {}).get(
            "entries", []
        )
        records = {item.index: (item.text, item.metadata) for item in chunks}
        locations: dict[int, list[dict[str, Any]]] = {}
        for chunk in chunks:
            matches, _ = resolve_reviewed_book_terms(
                chunk.text,
                chunk.metadata,
                self._chunk_chapter_position(chunk),
                review.get("proposals", []),
            )
            bind_original_introductions(matches, review, entries, records)
            for match in matches:
                if match.get("original_introduction_required") or match.get("legacy_original_review_version"):
                    locations.setdefault(match["global_paragraph_index"], []).append(match)
        for paragraph in document.paragraphs:
            paragraph.metadata = dict(paragraph.metadata)
            paragraph.metadata["book_term_original_approvals"] = [
                {**match, "paragraph_index": 0} for match in locations.get(paragraph.index, [])
                if match["source_paragraph_hash"] == _candidate_text_hash(paragraph.source_text)
            ]

    def _extra_final_quality_repair(
        self, job_id: str, chunk: Chunk, translation: str, *,
        critique_tool: Any, refiner_tool: Any, integrity_gate: PostEditIntegrityGate,
        terminology: str, review_context: str, enforced_entries: list[Any],
        enforce_auto: bool, protected_terms: list[str], protect_inline_english: bool,
        allowed_inline_originals: list[str], reviewed_matches: list[Any], threshold: float,
    ) -> str:
        """One persisted extra adjudication; unchanged text needs no new critique."""
        if not self.config.translation.enable_critique or (
            self.config.translation.extra_final_refine_attempts != 1
        ):
            return translation
        idx = chunk.index
        final = _canonical_final_quality_record(self.db, job_id, idx, translation)
        unresolved = {
            item["issue_id"] for item in final["issues"]
            if item["status"] == "unresolved_grounded"
        }
        if not unresolved or not final["critique_valid"]:
            return translation
        latest = next((
            event.get("payload", {}) for event in reversed(self.db.get_chunk_events(job_id, idx))
            if event.get("event_type") == "critique_completed"
            and event.get("payload", {}).get("candidate_target_hash")
            == _candidate_text_hash(translation)
        ), {})
        if not latest.get("valid", False) or not latest.get("coverage_complete", False):
            return translation
        actionable = [
            item for item in _unresolved_grounded_memory_issues(latest)
            if item.get("issue_id") in unresolved
        ]
        if not actionable:
            return translation
        reserve = getattr(self.db, "reserve_extra_final_refinement", None)
        if reserve is None or not reserve(
            job_id, idx, source_sha256=_candidate_text_hash(chunk.text),
            candidate_sha256=_candidate_text_hash(translation),
            issue_ids=sorted(unresolved), worker_id=self.worker_id,
        ):
            self.db.log_chunk_event(job_id, idx, "extra_final_refinement_skipped", {
                "reason": "budget_consumed_or_reservation_unavailable",
                "candidate_target_hash": _candidate_text_hash(translation),
            })
            return translation
        from tarjomeh.quality.critique import CritiqueResult

        baseline = CritiqueResult.from_dict({**latest, **latest.get("scores", {})})
        _annotate_reviewed_term_conflicts(baseline, chunk.text, translation, reviewed_matches)
        # Only existing grounded issues are adjudicated, not advisory synonyms
        # or findings already vetoed by the source-aware refiner.
        routed = CritiqueResult.from_dict({
            **baseline.to_dict(), "issue_details": actionable,
            "issues": [str(item.get("formatted") or item["issue_id"]) for item in actionable],
        })
        _annotate_reviewed_term_conflicts(routed, chunk.text, translation, reviewed_matches)
        report: dict[str, Any] = {
            "attempted": True, "accepted": False, "budget_consumed": 1,
            "baseline_target_hash": _candidate_text_hash(translation),
            "actionable_issue_ids": sorted(unresolved),
            "trigger": "exact_final_candidate_unresolved_grounded_issues",
            "decisions": [],
        }
        self.db.log_chunk_event(job_id, idx, "extra_final_refinement_reserved", report)
        started = time.monotonic()
        context_token = _QUALITY_ATTEMPT_CONTEXT.set({
            "stage": "extra_final_refinement", "db_chunk_index": idx,
            "ui_chunk_number": idx + 1, "baseline_target_hash": report["baseline_target_hash"],
        })
        retained = translation
        accepted_review = None
        accepted_review_details = []
        try:
            result = self._run_async(refiner_tool.refine_with_decision(
                chunk.text, translation, routed, terminology=terminology,
                review_context=review_context + note_prompt_guidance(
                    chunk.text, chunk.metadata.get("source_note_evidence_v1"),
                ),
            ))
            report.update({"refiner_valid": result.valid, "refiner_attempts": result.attempts})
            if result.valid:
                candidate, decisions, salvage = _salvage_local_refinement_edits(
                    source=chunk.text, previous=translation, proposed=result.translation,
                    issue_details=actionable,
                    issue_decisions=[item for item in result.issue_decisions
                                     if item.get("issue_id") in unresolved],
                    integrity_gate=integrity_gate, protected_terms=protected_terms,
                    protect_inline_english=protect_inline_english,
                    allowed_inline_originals=allowed_inline_originals,
                    source_metadata=chunk.metadata, reviewed_matches=reviewed_matches,
                )
                report.update({"decisions": decisions, "salvage": salvage})
                if candidate != translation:
                    candidate = self._canonicalize_final_translation(job_id, idx, chunk, candidate)
                    candidate, identity = _canonical_chunk_paragraph_identity(chunk, candidate)
                    integrity = integrity_gate.evaluate(
                        chunk.text, candidate, previous=translation,
                        stage="extra_final_refinement", protected_terms=protected_terms,
                        protect_inline_english=protect_inline_english,
                        allowed_inline_originals=allowed_inline_originals,
                        enforce_all_terms=self.config.glossary.enable_compliance_check,
                    )
                    structure = _actionable_structure_findings(chunk.text, candidate)
                    term_violations = []
                    term_uncertain = []
                    carried_term_reviews = []
                    if reviewed_matches:
                        from tarjomeh.glossary.book_review import check_reviewed_book_terms

                        compliance, term_uncertain = check_reviewed_book_terms(
                            candidate, chunk.text, chunk.metadata, reviewed_matches
                        )
                        term_violations = compliance.violations
                        term_uncertain, carried_term_reviews = _partition_unchanged_book_term_reviews(
                            chunk.text, translation, candidate, chunk.metadata,
                            reviewed_matches, term_uncertain,
                        )
                    report.update({
                        "integrity": integrity.to_dict(), "paragraph_identity": identity,
                        "structure_findings": structure,
                        "book_term_violation_count": len(term_violations),
                        "book_term_review_count": len(term_uncertain) + len(carried_term_reviews),
                        "book_term_blocking_review_count": len(term_uncertain),
                        "book_term_unchanged_reviews": carried_term_reviews,
                        "book_term_review_disposition": "unchanged_review_carried_not_resolved",
                        "candidate_target_hash": _candidate_text_hash(candidate),
                    })
                    # Deterministic admission is required before paying for the
                    # changed-candidate review. No failed candidate is published.
                    if (
                        integrity.accepted and not structure and not identity.get("reconstructed")
                        and not term_violations and not term_uncertain
                    ):
                        review = self._run_async(critique_tool.critique(
                            chunk.text, candidate, terminology=terminology,
                            review_context=review_context,
                        ))
                        if review.valid:
                            _filter_critique_policy_conflicts(
                                review, chunk.text, allowed_inline_originals
                            )
                            _filter_critique_glossary_conflicts(
                                review, enforced_entries, include_auto=enforce_auto
                            )
                        old_issues: list[dict[str, Any]] = []
                        regressions = _candidate_regression_details(
                            review, baseline, _changed_candidate_spans(translation, candidate),
                            source_text=chunk.text, previous_text=translation,
                            candidate_text=candidate, newly_observed_unchanged=old_issues,
                        )
                        raw_remaining = _unresolved_grounded_memory_issues(review)
                        veto_ids = {str(item.get("issue_id", "")) for item in decisions
                                    if item.get("decision") == "rejected"}
                        remaining, count_carried, count_vetoed, count_report = _classify_candidate_quality_change(
                            actionable, raw_remaining,
                            source_text=chunk.text,
                            previous_text=translation,
                            candidate_text=candidate,
                            r109_unchanged=old_issues,
                            before_blocking_issues=_blocking_issue_details(baseline),
                            after_blocking_issues=_blocking_issue_details(review),
                            vetoed_issues=[
                                *_same_candidate_refiner_vetoes(self.db, job_id, idx, translation),
                                *(
                                    item
                                    for item in actionable
                                    if str(item.get("issue_id", "")) in veto_ids
                                ),
                            ],
                        )
                        old_by_key: dict[str, dict[str, Any]] = {}
                        for item in [*old_issues, *count_carried]:
                            old_by_key.setdefault(_quality_issue_fingerprint(item), item)
                        excluded_items = [item for item in raw_remaining if item not in remaining]
                        old_blocking = {str(item.get("formatted") or item.get("issue_id") or item)
                                        for item in [*old_by_key.values(), *excluded_items]}
                        old_issues = list(old_by_key.values())
                        scores = [getattr(review, name) for name in
                                  ("accuracy", "fluency", "terminology", "register")]
                        report.update(
                            {
                                "regressions": regressions,
                                "newly_observed_unchanged_issues": old_issues,
                                **count_report,
                            }
                        )
                        reviewed = _critique_for_event(
                            review, threshold, -3, candidate_text=candidate,
                            candidate_stage="extra_final_refinement_validation",
                        )
                        accepted = bool(
                            review.valid and review.coverage_complete and not regressions
                            and count_report["after_actionable_count"] < count_report["before_actionable_count"]
                            and min(scores) >= 8.0
                            and set(_blocking_critique_issues(review)) <= old_blocking
                        )
                        self.db.log_chunk_event(
                            job_id, idx, "extra_final_candidate_review", reviewed
                        )
                        if accepted:
                            retained = candidate
                            report["accepted"] = True
                            accepted_review = reviewed
                            accepted_review_details = review.issue_details
                        for item in old_issues:
                            self.db.log_chunk_event(job_id, idx, "newly_observed_unchanged_issue", {
                                "issue": item, "stage": "extra_final_refinement",
                                "disposition": "review_without_vetoing_independent_edit",
                            })
                        for item in regressions:
                            self.db.log_chunk_event(
                                job_id, idx, "candidate_attribution_uncertain", {
                                    "issue": item, "stage": "extra_final_refinement",
                                    "edit_blocked": True,
                                },
                            )
                if retained == translation:
                    for decision in decisions:
                        if decision.get("decision") != "rejected":
                            decision["commit_status"] = "not_committed_final_admission"
                self.db.log_chunk_event(job_id, idx, "refinement_completed", {
                    "stage": "extra_final_refinement", "valid": True,
                    "candidate_target_hash": report["baseline_target_hash"],
                    "retained_target_hash": _candidate_text_hash(retained),
                    "issue_decisions": decisions,
                })
                self.db.save_issue_decisions(
                    job_id, idx, -3, -1, decisions, candidate_accepted=bool(report["accepted"])
                )
                # The changed-candidate critique supersedes the refiner's
                # optimistic accepted decisions, never the reverse.
                if accepted_review is not None:
                    self.db.log_chunk_event(job_id, idx, "critique_completed", accepted_review)
                    self.db.save_qa_issues(job_id, idx, -3, accepted_review_details)
        except _QUALITY_STAGE_ERRORS as exc:
            report.update({"failure_type": type(exc).__name__, "error": str(exc)})
        finally:
            _QUALITY_ATTEMPT_CONTEXT.reset(context_token)
            report["elapsed_seconds"] = round(time.monotonic() - started, 3)
            report["retained_target_hash"] = _candidate_text_hash(retained)
            reservation = self.db.get_job_artifact(job_id, "extra_final_refinement_v1") or {}
            entry = (reservation.get("entries", {}) or {}).get(str(idx), {})
            self.db.merge_job_artifact_entry(
                job_id, "extra_final_refinement_v1", "entries", str(idx),
                {**entry, "state": "finished", "result": report},
            )
            self.db.log_chunk_event(job_id, idx, "extra_final_refinement_completed", report)
        return retained

    def _translate_single_chunk(
        self,
        idx: int,
        chunk: Chunk,
        memory_manager: MemoryManager,
        web_searcher: WebContextSearcher,
        glossary_manager: GlossaryManager,
        compliance_checker: GlossaryComplianceChecker,
        critique_tool: TranslationCritique,
        refiner_tool: TranslationRefiner,
        back_translator: BackTranslator,
        translations: dict[int, str],
        job_id: str,
        lock: threading.Lock | None = None,
        adjacent_source_context: str = "",
    ) -> str:
        self._pause_if_requested(
            job_id, stage="chunk_start", chunk_index=idx
        )

        if hasattr(self.llm_client, "set_trace_context"):
            self.llm_client.set_trace_context(job_id, idx)
        critic_client = getattr(self, "critic_client", self.llm_client)
        if hasattr(critic_client, "set_trace_context"):
            critic_client.set_trace_context(job_id, idx)
        self.db.clear_chunk_qa_records(job_id, idx)
        self.db.log_chunk_event(job_id, idx, "chunk_started", {
            "worker_id": getattr(self, "worker_id", "legacy-direct-call"),
            "source_chars": len(chunk.text),
            "source_paragraphs": _paragraph_count(chunk.text),
            "paragraph_indices": chunk.metadata.get("paragraph_indices", []),
            "chapter_title": chunk.chapter_title,
            "section_title": chunk.section_title,
            "token_count": chunk.token_count,
        })

        # Translation memory retrieval
        if lock:
            with lock:
                mem_context = memory_manager.get_context_for_chunk(chunk)
        else:
            mem_context = memory_manager.get_context_for_chunk(chunk)
        qa_context = _bounded_qa_context(
            chunk, adjacent_source_context, mem_context
        )
        self.db.log_chunk_event(job_id, idx, "mqm_review_context", {
            "chars": len(qa_context),
            "has_adjacent_source": bool(adjacent_source_context),
            "has_style_rules": bool(mem_context.style_profile),
            "has_summary": bool(mem_context.bilingual_summary),
            "has_relevant_memory": bool(
                mem_context.proper_nouns
                or mem_context.long_term
                or mem_context.short_term
            ),
            "preview": _truncate_for_event(qa_context, 2400),
        })
        self.db.log_chunk_event(job_id, idx, "memory_context", {
            "has_style_profile": bool(mem_context.style_profile),
            "has_proper_nouns": bool(mem_context.proper_nouns),
            "has_long_term": bool(mem_context.long_term),
            "has_short_term": bool(mem_context.short_term),
            "has_bilingual_summary": bool(mem_context.bilingual_summary),
            "style_profile_preview": _truncate_for_event(mem_context.style_profile, 1000),
            "proper_nouns_preview": _truncate_for_event(mem_context.proper_nouns, 1000),
            "long_term_preview": _truncate_for_event(mem_context.long_term, 1000),
            "short_term_preview": _truncate_for_event(mem_context.short_term, 1000),
            "bilingual_summary_preview": _truncate_for_event(mem_context.bilingual_summary, 1000),
            "references": dict(mem_context.references),
        })

        # Web context (Aphra-style)
        web_context_str = ""
        if self.config.translation.enable_web_context:
            web_context_str = self._run_async(web_searcher.get_context_for_chunk(chunk, mem_context.format()))
            self.db.log_chunk_event(job_id, idx, "web_context", {
                "enabled": True,
                "has_context": bool(web_context_str.strip()),
                "chars": len(web_context_str),
                "preview": _truncate_for_event(web_context_str, 2000),
                "search_report": web_searcher.last_report,
            })
        else:
            self.db.log_chunk_event(job_id, idx, "web_context", {"enabled": False})

        # Prep prompts
        if lock:
            with lock:
                prev_trans = translations.get(idx - 1, "")
        else:
            prev_trans = translations.get(idx - 1, "")

        previous_reference = ""
        if prev_trans and any(
            item.get("chunk_index") == idx - 1
            for item in mem_context.references.get("short_term_identities", [])
            if isinstance(item, dict)
        ):
            persisted_previous = self.db.get_chunk(job_id, idx - 1)
            previous_policies = [
                event.get("payload", {})
                for event in self.db.get_chunk_events(job_id, idx - 1)
                if event.get("event_type") == "memory_update_policy"
            ]
            previous_reference = _previous_context_reference(
                prev_trans, idx - 1, persisted_previous,
                previous_policies[-1] if previous_policies else {},
                mem_context.references,
            )

        matched_entries = glossary_manager.find_terms(
            chunk.text,
            context=f"{chunk.chapter_title}\n{chunk.section_title}",
            domain=self.config.translation.domain,
        )
        contextual_advisories = getattr(
            glossary_manager, "last_contextual_advisories", []
        )
        if not isinstance(contextual_advisories, list):
            contextual_advisories = []
        citation_exempt_entries = [
            entry
            for entry in matched_entries
            if term_occurs_only_in_citations(chunk.text, entry.source)
        ]
        citation_exempt_sources = {
            entry.source.casefold() for entry in citation_exempt_entries
        }
        active_entries = [
            entry
            for entry in matched_entries
            if entry.source.casefold() not in citation_exempt_sources
        ]
        memory_reconciliations: list[dict[str, Any]] = []

        def reconcile_curated_memory() -> None:
            for entry in active_entries:
                if bool(getattr(entry, "is_auto", False)):
                    continue
                existing = memory_manager.proper_nouns.provenance_for(entry.source)
                include_original = bool(getattr(entry, "include_original", False))
                if not existing and not include_original:
                    continue
                if (memory_manager.quality_policy_version >= 1
                        and existing.get("context_deferred")):
                    continue
                outcome = memory_manager.proper_nouns.add_noun(
                    entry.source,
                    entry.target,
                    category=("approved_term" if include_original else "term"),
                    provenance="curated_glossary",
                    curated_revision_identity=(
                        memory_manager.curated_identity(entry)
                        if memory_manager.quality_policy_version >= 1
                        else ""
                    ),
                )
                if outcome.get("action") in {
                    "replaced_lower_authority", "confirmed"
                }:
                    memory_reconciliations.append(outcome)

        if lock:
            with lock:
                reconcile_curated_memory()
        else:
            reconcile_curated_memory()
        if memory_reconciliations:
            self.db.log_chunk_event(
                job_id,
                idx,
                "terminology_memory_reconciled",
                {
                    "count": len(memory_reconciliations),
                    "mappings": memory_reconciliations[:50],
                    "policy": (
                        "Curated terminology supersedes stale automatic memory; "
                        "automatic suggestions cannot overwrite curated mappings."
                    ),
                },
            )
        enforce_auto_terms = bool(
            getattr(
                self.config.glossary,
                "enforce_auto_extracted_terms",
                False,
            )
        )
        enforced_entries = [
            entry
            for entry in active_entries
            if not bool(getattr(entry, "is_auto", False)) or enforce_auto_terms
        ]
        reviewed_matches: list[dict[str, Any]] = []
        book_recommendations: list[dict[str, Any]] = []
        if self.config.translation.review_book_terms_before_translating:
            from tarjomeh.glossary.book_review import (
                nested_reviewed_term_evidence,
                resolve_reviewed_book_terms,
            )

            review_artifact = self.db.get_job_artifact(job_id, "book_term_review_v1") or {}
            if review_artifact.get("source_sha256") != self.db.get_job_source_hash(job_id):
                raise ValueError("Book-term approval belongs to a different source")
            if review_artifact.get("phase") == "started" or (
                review_artifact.get("phase") == "skipped"
                and review_artifact.get("review_version") == 4
            ):
                if int(review_artifact.get("review_version", 1)) not in {1, 2, 3, 4}:
                    raise ValueError("Unsupported book-term review version")
                reviewed_matches, scoped_review = resolve_reviewed_book_terms(
                    chunk.text,
                    chunk.metadata,
                    self._chunk_chapter_position(chunk),
                    review_artifact.get("proposals", []),
                )
                if review_artifact.get("review_version") == 4:
                    from tarjomeh.glossary.book_review import bind_original_introductions

                    bind_original_introductions(
                        reviewed_matches,
                        review_artifact,
                        (self.db.get_job_artifact(job_id, "book_term_body_index_v1") or {}).get(
                            "entries", []
                        ),
                        {
                            int(item["chunk_index"]): (
                                str(item["text"]),
                                item.get("metadata") or {},
                            )
                            for item in self.db.get_chunks(job_id)
                        },
                    )
                    scoped_review.extend({**item, "reason": "original_introduction_scope_unproven"}
                                         for item in reviewed_matches if item.get("original_policy")
                                         and not item.get("original_introduction_scope_proven"))
                else:
                    from tarjomeh.glossary.book_review import bind_original_introductions

                    bind_original_introductions(reviewed_matches, review_artifact, [], {})
                self.db.log_chunk_event(job_id, idx, "book_term_scope_resolved", {
                    "matched": reviewed_matches,
                    "review": scoped_review,
                    "policy": "verified_source_paragraph_only",
                    "nested_source_matches": nested_reviewed_term_evidence(
                        chunk.text, chunk.metadata, reviewed_matches,
                    ),
                })
                if scoped_review:
                    self.db.log_chunk_event(job_id, idx, "glossary_needs_review", {
                        "review_reason": "approved_book_term_scope_uncertain",
                        "review": scoped_review,
                        "message": "Approved book-term scope could not be proven for this source paragraph.",
                    })
                from tarjomeh.glossary.book_recommendations import resolve_book_recommendations

                recommendation_scope = resolve_book_recommendations(
                    chunk.text, chunk.metadata, idx, review_artifact,
                    self.db.get_job_artifact(job_id, "book_term_body_index_v1") or {},
                    [{"source": entry.source, "target": entry.target}
                     for entry in enforced_entries],
                )
                book_recommendations = recommendation_scope["recommendations"]
                self.db.log_chunk_event(
                    job_id, idx, "book_term_recommendations_resolved", recommendation_scope,
                )
            elif review_artifact.get("phase") != "skipped":
                raise ValueError("Book-term review is not complete")
        advisory_entries = [
            entry
            for entry in active_entries
            if bool(getattr(entry, "is_auto", False)) and not enforce_auto_terms
        ] + contextual_advisories
        if contextual_advisories:
            self.db.log_chunk_event(
                job_id,
                idx,
                "glossary_context_deferred",
                {
                    "count": len(contextual_advisories),
                    "entries": _glossary_entries_for_event(
                        contextual_advisories
                    ),
                    "policy": (
                        "Sense-qualified glossary rows without supporting author, "
                        "sense, or local-context evidence are advisory, not mandatory."
                    ),
                },
            )
        self.db.log_chunk_event(job_id, idx, "glossary_matches", {
            "matched_count": len(matched_entries) + len(contextual_advisories),
            "mandatory_count": len(enforced_entries),
            "advisory_count": len(advisory_entries),
            "auto_term_policy": (
                "mandatory" if enforce_auto_terms else "advisory"
            ),
            "entries": _glossary_entries_for_event(
                matched_entries + contextual_advisories
            ),
            "context_deferred_count": len(contextual_advisories),
            "citation_exemptions": [
                entry.source for entry in citation_exempt_entries
            ],
        })
        protected_targets = [
            str(getattr(entry, "target", "")).strip()
            for entry in enforced_entries
            if str(getattr(entry, "target", "")).strip()
            and (
                not bool(getattr(entry, "is_auto", False))
                or enforce_auto_terms
            )
        ]
        integrity_enabled = bool(
            getattr(self.config.translation, "enable_integrity_gate", True)
        )
        source_paragraphs = _chunk_source_paragraphs(chunk)
        integrity_gate = PostEditIntegrityGate(
            note_evidence=chunk.metadata.get("source_note_evidence_v1"),
            note_source=chunk.text,
            formula_evidence=chunk.metadata.get("source_formula_evidence_v1"),
            source_paragraphs=source_paragraphs,
            paragraph_originals=[item for item in reviewed_matches if item.get("original_policy")],
            min_retention_ratio=getattr(
                self.config.translation, "integrity_min_retention_ratio", 0.65
            ),
            max_growth_ratio=getattr(
                self.config.translation, "integrity_max_growth_ratio", 1.75
            ),
        )
        # Context-aware glossary table: includes each term's Context column
        # (author-specific sense, e.g. Marx's vs Bourdieu's "capital").
        glossary_prompt_parts = [
            glossary_manager.format_for_prompt(enforced_entries),
            (
                glossary_manager.format_advisory_for_prompt(advisory_entries)
                if advisory_entries
                else ""
            ),
        ]
        if reviewed_matches:
            from tarjomeh.glossary.book_review import format_reviewed_book_terms

            glossary_prompt_parts.append(format_reviewed_book_terms(reviewed_matches))
        if book_recommendations:
            from tarjomeh.glossary.book_recommendations import format_book_recommendations

            advice_context = format_book_recommendations(book_recommendations)
            glossary_prompt_parts.append(advice_context)
            self.db.log_chunk_event(job_id, idx, "book_term_recommendation_prompt", {
                "chars": len(advice_context), "authority": "advisory_only",
                "recommendation_ids": [item["recommendation_id"] for item in book_recommendations],
            })
        glossary_terms_str = "\n\n".join(
            part for part in glossary_prompt_parts if part
        ) or "(no glossary terms matched in this chunk)"

        style_register = self.config.translation.style_register
        if style_register == "academic":
            from tarjomeh.core.prompts import ACADEMIC_REGISTER_MODIFIER
            style_register_value = f"{style_register}\n{ACADEMIC_REGISTER_MODIFIER}"
            exemplars = ACADEMIC_EXEMPLARS
        else:
            style_register_value = style_register
            exemplars = ""

        term_notes_instruction = _term_notes_instruction(
            effective_term_notes_mode(
                self.config.output.term_notes,
                self.config.output.format,
            )
        )
        effective_notes_mode = effective_term_notes_mode(
            self.config.output.term_notes,
            self.config.output.format,
        )
        protect_inline_english = effective_notes_mode in {"inline", "both"}
        if lock:
            with lock:
                pending_originals = memory_manager.proper_nouns.pending_inline_originals(
                    chunk.text
                )
        else:
            pending_originals = memory_manager.proper_nouns.pending_inline_originals(
                chunk.text
            )
        known_source_entities = {
            value.casefold()
            for value in memory_manager.proper_nouns.all_nouns()
        }
        source_entity_candidates = (
            [
                value for value in _source_entity_inventory(chunk.text)
                if not memory_manager.proper_nouns.is_introduced(value)
                and value.casefold() not in known_source_entities
            ]
            if not _is_front_matter(chunk) else []
        )
        source_foreign_expressions = (
            _source_foreign_expression_inventory(chunk.text)
            if not _is_front_matter(chunk) else []
        )
        for expression in source_foreign_expressions:
            if (
                not memory_manager.proper_nouns.is_introduced(expression)
                and expression.casefold() not in known_source_entities
                and expression.casefold() not in {
                    value.casefold() for value in source_entity_candidates
                }
            ):
                source_entity_candidates.append(expression)
        source_entity_categories = _source_entity_categories(
            chunk.text, source_entity_candidates
        )
        source_entity_categories.update({
            expression: "technical_loanword"
            for expression in source_foreign_expressions
            if expression in source_entity_candidates
        })
        chunk.metadata["source_entity_categories"] = dict(
            source_entity_categories
        )
        required_person_candidates = _high_confidence_person_candidates(
            source_entity_candidates, chunk.text
        )
        required_instrument_candidates = _high_confidence_instrument_candidates(
            source_entity_candidates
        )
        required_foreign_expressions = [
            expression for expression in source_foreign_expressions
            if expression in source_entity_candidates
            or expression in pending_originals
        ]
        approved_originals = [
            str(match["source"])
            for match in reviewed_matches
            if match.get("keep_original")
            and not match.get("original_policy")
            and str(match["source"]) in chunk.text
        ]
        required_foreign_expressions = list(dict.fromkeys([
            *required_foreign_expressions, *approved_originals,
        ]))
        required_entity_candidates = list(dict.fromkeys([
            *required_person_candidates,
            *required_instrument_candidates,
            *required_foreign_expressions,
        ]))
        allowed_inline_originals = (
            sorted(
                set(pending_originals).union(source_entity_candidates).union(approved_originals),
                key=str.casefold,
            )
            if protect_inline_english else []
        )
        established_originals_text = (
            ", ".join(f"({value})" for value in pending_originals)
            or "(none)"
        )
        candidate_originals_text = (
            ", ".join(f"({value})" for value in source_entity_candidates)
            or "(none)"
        )
        required_originals_text = (
            ", ".join(f"({value})" for value in required_entity_candidates)
            or "(none)"
        )
        inline_policy_context = (
            "\n\n### Deterministic English-original allowlist for this chunk\n"
            f"Established pending originals: {established_originals_text}\n"
            f"Current-source entity candidates: {candidate_originals_text}\n"
            f"Required high-confidence people/instruments: {required_originals_text}\n"
            "For every candidate that is genuinely a person, place, institution, "
            "publication, product, or named theory in this passage, render it as "
            "Persian followed immediately by its exact English original in parentheses. "
            "A candidate is permission, not a command: reject title-cased ordinary "
            "prose that is not an entity. Only listed originals may be added. "
            "Every required high-confidence item must appear exactly once as its "
            "Persian rendering followed by the listed English original. "
            "Ordinary concepts and all unlisted terms must remain Persian-only. "
            "Source citations are separate and must be preserved."
        )
        if any(item.get("original_introduction_required") for item in reviewed_matches):
            inline_policy_context += (
                " Explicit approved book-term introductions above are a paragraph-only "
                "exception: use their Persian (original) pair at that approved location "
                "only, never as permission for Latin text elsewhere."
            )
        self.db.log_chunk_event(job_id, idx, "inline_original_policy", {
            "enabled": protect_inline_english,
            "allowed_originals": allowed_inline_originals,
            "established_originals": list(pending_originals),
            "source_entity_candidates": source_entity_candidates,
            "required_person_candidates": required_person_candidates,
            "required_instrument_candidates": required_instrument_candidates,
            "required_source_foreign_expressions": required_foreign_expressions,
            "required_entity_candidates": required_entity_candidates,
            "categories": {
                source: (
                    memory_manager.proper_nouns.category_for(source)
                    if source in pending_originals
                    else source_entity_categories.get(
                        source, "source_entity_candidate"
                    )
                )
                for source in allowed_inline_originals
            },
        })
        sys_prompt = TRANSLATE_SYSTEM_PROMPT.format(
            domain=self.config.translation.domain,
            style_register=style_register_value,
            country=self.config.translation.country,
            term_notes_instruction=term_notes_instruction,
        )
        n_source_paras = len(chunk.metadata.get("paragraph_indices", [])) or \
            len(source_paragraphs)
        encoded_source, paragraph_markers = encode_paragraph_units(
            source_paragraphs
        )
        use_paragraph_protocol = bool(
            len(paragraph_markers) > 1
            and int(chunk.metadata.get("paragraph_protocol_version", 0)) >= 1
        )
        paragraph_structural_roles = _paragraph_structural_roles(
            chunk, len(source_paragraphs)
        )
        recovery_request_profile = json.dumps(
            {
                "provider": self.config.llm.provider,
                "model": self.config.llm.model,
                "api_base": self.config.llm.openrouter.api_base,
            },
            sort_keys=True,
            separators=(",", ":"),
        )

        note_evidence = chunk.metadata.get("source_note_evidence_v1")
        note_guidance = note_prompt_guidance(chunk.text, note_evidence)
        keep_marked_units = bool(note_guidance or chunk.metadata.get("source_formula_evidence_v1"))

        def build_translation_prompt(
            source_text: str,
            previous: str,
            recovery_context: str = "",
            recovery_segment_id: str = "",
            note_source_segment: str | None = None,
        ) -> str:
            paragraph_count = len([
                paragraph for paragraph in source_text.split("\n\n")
                if paragraph.strip()
            ])
            prompt = TRANSLATE_CHUNK_PROMPT.format(
                exemplars=exemplars,
                glossary_terms=glossary_terms_str,
                memory_context=mem_context.format() + inline_policy_context,
                web_context=web_context_str,
                previous_translation=(
                    previous_reference if previous_reference and previous == prev_trans
                    else previous
                ),
                source_text=source_text,
                paragraph_count=paragraph_count,
                term_notes_instruction=term_notes_instruction,
            )
            if recovery_context:
                scope = (
                    "### CONTEXT ONLY - DO NOT TRANSLATE\n"
                    "The bounded text below is context, not a translation target.\n"
                    "<<<CONTEXT>>>\n"
                    f"{recovery_context[:600]}\n"
                    "<<<END CONTEXT>>>\n\n"
                )
                prompt = prompt.replace(
                    "### Source text to translate\n",
                    scope + "### Source text to translate\n",
                    1,
                )
            if recovery_segment_id:
                prompt += _recovery_segment_instruction(recovery_segment_id)
            return prompt + (
                note_guidance if note_source_segment is None else note_prompt_guidance(
                    chunk.text, note_evidence, segment=note_source_segment,
                )
            )

        user_content = build_translation_prompt(chunk.text, prev_trans)
        if use_paragraph_protocol:
            user_content = build_translation_prompt(encoded_source, prev_trans)
            user_content += protocol_instruction(paragraph_markers)

        prompt_components = {
            "source": encoded_source if use_paragraph_protocol else chunk.text,
            "exemplars": exemplars,
            "glossary": glossary_terms_str,
            "layer_1": mem_context.proper_nouns,
            "layer_2": mem_context.bilingual_summary,
            "layer_3": mem_context.long_term,
            "layer_4": mem_context.short_term,
            "style": mem_context.style_profile,
            "book_context": mem_context.book_context,
            "web_context": web_context_str,
            "previous_translation": previous_reference or prev_trans,
            "term_notes": term_notes_instruction,
            "inline_policy": inline_policy_context,
        }
        component_sizes = {}
        evidence_artifact = self.db.get_job_artifact(job_id, "prompt_component_evidence_v1")
        existing_evidence = (
            evidence_artifact.get("entries", {})
            if isinstance(evidence_artifact, dict) else {}
        )
        if not isinstance(existing_evidence, dict):
            existing_evidence = {}
        new_evidence, evidence_references = component_evidence(
            prompt_components, existing_evidence,
        )
        for evidence_key, evidence in new_evidence.items():
            saved = self.db.merge_job_artifact_entry(
                job_id, "prompt_component_evidence_v1", "entries", evidence_key,
                evidence, version=1, entry_limit=128,
            )
            if saved is False:
                reference = evidence_references[evidence["component"]]
                reference.pop("artifact_entry", None)
                reference.update({"available": False, "reason": "job_storage_bound"})
        for name, value in prompt_components.items():
            try:
                estimated_tokens = int(self.llm_client.count_tokens(value)) if value else 0
            except Exception:
                estimated_tokens = None
            component_sizes[name] = {
                "chars": len(value),
                "estimated_tokens": estimated_tokens,
            }
        try:
            total_estimated_tokens = int(self.llm_client.count_tokens(user_content))
        except Exception:
            total_estimated_tokens = None
        duplication = dict(
            (mem_context.references or {}).get("duplication", {}) or {}
        )
        previous_hash = hashlib.sha256(
            (prev_trans or "").strip().encode("utf-8")
        ).hexdigest()
        previous_in_layer4 = bool(prev_trans) and previous_hash in {
            str(value) for value in duplication.pop("short_term_translation_sha256", [])
        }
        duplication.update({
            "previous_translation_sha256": previous_hash if prev_trans else "",
            "previous_translation_in_layer4": previous_in_layer4,
            "previous_translation_duplicate_chars": (
                len(prev_trans) if previous_in_layer4 else 0
            ),
            "policy": "measurement_only_no_prompt_change",
        })
        self.db.log_chunk_event(job_id, idx, "translation_prompt_composition", {
            "previous_context_deduplication": {
                "applied": bool(previous_reference),
                "saved_chars": (
                    max(0, len(prev_trans) - len(previous_reference)) if previous_reference else 0
                ),
                "policy": "exact_committed_source_target_trust_identity_only",
            },
            "components": component_sizes,
            "component_evidence": evidence_references,
            "source_sha256": hashlib.sha256(chunk.text.encode("utf-8")).hexdigest(),
            **({"source_note_guidance": {
                "sha256": hashlib.sha256(note_guidance.encode("utf-8")).hexdigest(),
                "chars": len(note_guidance),
            }} if note_guidance else {}),
            "duplication": duplication,
            "total_chars": len(user_content),
            "total_estimated_tokens": total_estimated_tokens,
            "book_research_enabled": bool(self.config.translation.enable_book_research),
            "book_term_review_mode": (
                "opt_in" if self.config.translation.review_book_terms_before_translating
                else "off"
            ),
        })

        # Terminology context for the judge & refiner: matched glossary terms
        # plus the established proper-noun renderings, so the "terminology"
        # dimension is scored against the actual mandate instead of blind.
        terminology_ctx = glossary_terms_str
        if mem_context.proper_nouns:
            terminology_ctx += (
                "\n\n### Established proper-noun and terminology renderings "
                "(authority is stated on each line: curated/canonical entries are "
                "binding; advisory entries are evidence only, never mandates)\n"
                + mem_context.proper_nouns
            )
        terminology_ctx += (
            "\n\n### First-occurrence English-original policy\n"
            + term_notes_instruction
            + " During critique and refinement, preserve any required English "
              "original already present unless it is factually incorrect. Do "
              "not infer that every ordinary glossary concept requires an "
              "English parenthetical; follow the proper-noun state and the "
              "configured policy above exactly."
            + inline_policy_context
        )
        self.db.log_chunk_event(job_id, idx, "terminology_context", {
            "chars": len(terminology_ctx),
            "preview": _truncate_for_event(terminology_ctx, 2000),
        })

        # Translate
        self.db.update_chunk(job_id, idx, ChunkStatus.TRANSLATING)
        initial_integrity = None
        obligation_recovery, obligation_recovery_evidence = (
            _cached_source_obligation_candidate(
                self.db, job_id, idx, chunk.text
            )
        )
        resume_action = _source_obligation_resume_action(
            chunk.text, obligation_recovery, obligation_recovery_evidence
        )
        fresh_generation_count = int(
            obligation_recovery_evidence.get("fresh_generation_count", 0) or 0
        )
        if resume_action == "stop":
            self.db.log_chunk_event(
                job_id, idx, "source_obligation_recovery_exhausted", {
                    "candidate_sha256": _candidate_text_hash(obligation_recovery),
                    "source_sha256": _candidate_text_hash(chunk.text),
                    "same_candidate_failures": obligation_recovery_evidence.get(
                        "same_candidate_failures", 0
                    ),
                    "message": (
                        "The same source-structure defect survived bounded fresh "
                        "generation and review. Human correction is required."
                    ),
                },
            )
            raise SourceStructureAdmissionError(
                "The same source-structure defect survived bounded recovery; "
                "human correction is required."
            )
        if resume_action == "regenerate":
            fresh_generation_count += 1
            self.db.log_chunk_event(
                job_id, idx, "source_obligation_fresh_generation", {
                    "prior_candidate_sha256": _candidate_text_hash(
                        obligation_recovery
                    ),
                    "source_sha256": _candidate_text_hash(chunk.text),
                    "prior_failure_count": obligation_recovery_evidence.get(
                        "failure_count", 0
                    ),
                    "authority": "fresh_candidate_requires_full_admission",
                },
            )
            obligation_recovery = ""
            user_content += (
                "\n\nThe previous candidate did not pass source-structure review. "
                "Translate the complete source anew, preserving every explicit "
                "claim, quantity, list item, and relationship. Do not resolve "
                "any contradiction in the source. The normal quality and "
                "paragraph-identity requirements still apply."
            )
        try:
            if obligation_recovery:
                translation = obligation_recovery
                self.db.log_chunk_event(
                    job_id,
                    idx,
                    "source_obligation_recovery_reused",
                    {
                        "candidate_sha256": _candidate_text_hash(translation),
                        "source_sha256": hashlib.sha256(
                            chunk.text.encode("utf-8")
                        ).hexdigest(),
                        "prior_failure_count": int(
                            obligation_recovery_evidence.get("failure_count", 0) or 0
                        ),
                        "authority": "review_only_resume_input",
                        "message": (
                            "Reused the integrity-valid candidate that reached the "
                            "prior source-structure gate; translation generation was "
                            "not repeated, and every quality/admission gate will run "
                            "again before persistence."
                        ),
                    },
                )
            else:
                translation = self.llm_client.complete(
                    messages=[{"role": "user", "content": user_content}],
                    system_prompt=sys_prompt,
                    _operation="translation",
                    _recovery_source_text=chunk.text,
                )
            if use_paragraph_protocol and not obligation_recovery:
                protocol_result = decode_paragraphs(
                    translation, paragraph_markers, keep_marked_units=keep_marked_units,
                )
                self.db.log_chunk_event(
                    job_id, idx, "paragraph_protocol_checked", {
                        "stage": "initial_translation",
                        "valid": protocol_result.valid,
                        "expected_markers": paragraph_markers,
                        "errors": protocol_result.errors,
                    },
                )
                if not protocol_result.valid:
                    repaired = self.llm_client.complete(
                        messages=[{
                            "role": "user",
                            "content": paragraph_repair_prompt(
                                translation,
                                paragraph_markers,
                                protocol_result.errors,
                            ),
                        }],
                        system_prompt=(
                            "You repair paragraph labels only. Preserve every word "
                            "of the supplied Persian translation."
                        ),
                        _operation="translation_paragraph_repair",
                        _recovery_source_text=chunk.text,
                    )
                    protocol_result = decode_paragraphs(
                        repaired, paragraph_markers, keep_marked_units=keep_marked_units,
                    )
                    self.db.log_chunk_event(
                        job_id, idx, "paragraph_protocol_repair", {
                            "stage": "initial_translation",
                            "valid": protocol_result.valid,
                            "errors": protocol_result.errors,
                        },
                    )
                if not protocol_result.valid:
                    raise TruncatedCompletionError(
                        "Multi-paragraph output failed stable paragraph identity; "
                        "using bounded paragraph recovery."
                    )
                translation = protocol_result.text
        except (
            TruncatedCompletionError,
            EmptyCompletionError,
            IncompleteCompletionError,
        ) as recovery_trigger:
            recovery_paragraphs = source_paragraphs or [chunk.text.strip()]
            if isinstance(recovery_trigger, EmptyCompletionError):
                recovery_reason = "repeated_empty_completion"
            elif isinstance(recovery_trigger, IncompleteCompletionError):
                recovery_reason = "repeated_incomplete_stream"
            elif "paragraph identity" in str(recovery_trigger).casefold():
                recovery_reason = "paragraph_protocol_invalid"
            else:
                recovery_reason = "repeated_finish_reason_length"
            self.db.log_chunk_event(
                job_id,
                idx,
                "translation_adaptive_split",
                {
                    "reason": recovery_reason,
                    "part_count": len(recovery_paragraphs),
                    "message": (
                        "The complete chunk remained unusable after bounded "
                        "same-request recovery; validated paragraph-boundary "
                        "recovery was activated."
                    ),
                },
            )

            def request_recovery_part(
                source_text: str,
                previous: str,
                segment_id: str,
                source_context: str = "",
                structural_role: str = "body",
            ) -> str:
                last_diagnostics: dict[str, Any] = {}
                for validation_attempt in range(2):
                    effective_context = source_context if validation_attempt == 0 else ""
                    effective_previous = previous if validation_attempt == 0 else ""
                    prompt = build_translation_prompt(
                        source_text,
                        effective_previous,
                        recovery_context=effective_context,
                        recovery_segment_id=segment_id,
                        note_source_segment=source_text,
                    )
                    cache_identity = _recovery_segment_cache_identity(
                        segment_id=segment_id,
                        source=source_text,
                        prompt=prompt,
                        system_prompt=sys_prompt,
                        structural_role=structural_role,
                        request_profile=recovery_request_profile,
                    )
                    cache_artifact = self.db.get_job_artifact(
                        job_id, _RECOVERY_SEGMENT_CACHE_KEY
                    ) or {}
                    cached = _cached_recovery_candidate(
                        cache_artifact, cache_identity
                    )
                    if cached:
                        cached_check = _validate_recovery_part(
                            source_text,
                            cached,
                            previous_target=previous,
                            source_context=effective_context,
                            structural_role=structural_role,
                        )
                        self.db.log_chunk_event(
                            job_id,
                            idx,
                            "translation_recovery_part_reused",
                            {
                                **cached_check,
                                "segment_id": segment_id,
                                "cache_identity": cache_identity,
                                "validation_attempt": validation_attempt + 1,
                                "valid": bool(cached_check.get("valid")),
                            },
                        )
                        if cached_check.get("valid"):
                            return cached
                    raw = self.llm_client.complete(
                        messages=[{"role": "user", "content": prompt}],
                        system_prompt=sys_prompt,
                        _operation="translation_split_recovery",
                        _recovery_source_text=source_text,
                    ).strip()
                    candidate, envelope = _parse_recovery_segment(raw, segment_id)
                    content_check = _validate_recovery_part(
                        source_text,
                        candidate,
                        previous_target=previous,
                        source_context=effective_context,
                        structural_role=structural_role,
                    )
                    errors = list(envelope.get("errors", []))
                    errors.extend(content_check.get("errors", []))
                    last_diagnostics = {
                        **envelope,
                        **content_check,
                        "segment_id": segment_id,
                        "validation_attempt": validation_attempt + 1,
                        "strict_target_only": validation_attempt > 0,
                        "valid": not errors,
                        "errors": sorted(set(errors)),
                    }
                    self.db.log_chunk_event(
                        job_id,
                        idx,
                        "translation_recovery_part",
                        last_diagnostics,
                    )
                    if not errors:
                        cache_entry = {
                            "segment_id": segment_id,
                            "chunk_index": idx,
                            "structural_role": structural_role,
                            "source_sha256": hashlib.sha256(
                                source_text.encode("utf-8")
                            ).hexdigest(),
                            "prompt_sha256": hashlib.sha256(
                                prompt.encode("utf-8")
                            ).hexdigest(),
                            "candidate": candidate,
                            "candidate_sha256": hashlib.sha256(
                                candidate.encode("utf-8")
                            ).hexdigest(),
                        }
                        self.db.merge_job_artifact_entry(
                            job_id,
                            _RECOVERY_SEGMENT_CACHE_KEY,
                            "entries",
                            cache_identity,
                            cache_entry,
                            version=1,
                        )
                        return candidate
                raise ValueError(
                    f"Adaptive recovery segment {segment_id} failed validation: "
                    + ", ".join(last_diagnostics.get("errors", []))
                )

            def translate_sentence_groups(
                source_paragraph: str,
                previous: str,
                paragraph_index: int,
                reason: str,
                strict_target_only: bool = False,
                structural_role: str = "body",
            ) -> str:
                sentence_groups = _split_source_recovery_groups(source_paragraph)
                if len(sentence_groups) <= 1:
                    raise TruncatedCompletionError(
                        "Source paragraph cannot be split at sentence boundaries."
                    )
                self.db.log_chunk_event(
                    job_id,
                    idx,
                    "translation_sentence_split",
                    {
                        "paragraph_index": paragraph_index,
                        "part_count": len(sentence_groups),
                        "reason": reason,
                    },
                )
                sentence_translations: list[str] = []
                sentence_continuity = previous
                for sentence_index, sentence_group in enumerate(sentence_groups):
                    neighbors = ""
                    if not strict_target_only:
                        context_parts = []
                        if sentence_index > 0:
                            context_parts.append(
                                "Previous source sentence group:\n"
                                + sentence_groups[sentence_index - 1][-300:]
                            )
                        if sentence_index + 1 < len(sentence_groups):
                            context_parts.append(
                                "Next source sentence group:\n"
                                + sentence_groups[sentence_index + 1][:300]
                            )
                        neighbors = "\n\n".join(context_parts)[:600]
                    sentence_translation = request_recovery_part(
                        sentence_group,
                        sentence_continuity,
                        f"c{idx}.p{paragraph_index}.s{sentence_index}",
                        neighbors,
                        structural_role,
                    )
                    sentence_translations.append(sentence_translation)
                    sentence_continuity = sentence_translation
                return " ".join(sentence_translations).strip()

            def recover_all_parts(strict_target_only: bool = False) -> str:
                recovered_parts: list[str] = []
                continuity = prev_trans
                recovery_groups = _role_aware_recovery_groups(
                    recovery_paragraphs,
                    paragraph_structural_roles,
                )
                for group_index, (
                    source_offset, source_group, group_role
                ) in enumerate(recovery_groups):
                    if group_role == "table" and len(source_group) > 1:
                        group_source = "\n\n".join(source_group)
                        encoded_group, group_markers = encode_paragraphs(group_source)
                        group_previous = "" if strict_target_only else continuity
                        group_prompt = build_translation_prompt(
                            encoded_group, group_previous, note_source_segment=group_source,
                        ) + protocol_instruction(group_markers)
                        group_diagnostics: dict[str, Any] = {
                            "group_index": group_index,
                            "source_start": source_offset,
                            "row_count": len(source_group),
                            "strict_target_only": strict_target_only,
                        }
                        try:
                            raw_group = self.llm_client.complete(
                                messages=[{"role": "user", "content": group_prompt}],
                                system_prompt=sys_prompt,
                                _operation="translation_split_recovery",
                                _recovery_source_text=group_source,
                            )
                            decoded_group = decode_paragraphs(
                                raw_group, group_markers, keep_marked_units=keep_marked_units,
                            )
                            group_diagnostics.update({
                                "valid": decoded_group.valid,
                                "errors": decoded_group.errors,
                                "fallback_to_rows": not decoded_group.valid,
                            })
                            if not decoded_group.valid:
                                raise TruncatedCompletionError(
                                    "Grouped table recovery changed row identity."
                                )
                            recovered_group = decoded_group.paragraphs
                            row_checks = [
                                _validate_recovery_part(
                                    source_row,
                                    target_row,
                                    structural_role="table",
                                )
                                for source_row, target_row in zip(
                                    source_group, recovered_group, strict=True
                                )
                            ]
                            group_diagnostics["row_checks"] = row_checks
                            if not all(check["valid"] for check in row_checks):
                                raise ValueError(
                                    "Grouped table recovery failed row validation."
                                )
                        except (
                            TruncatedCompletionError,
                            EmptyCompletionError,
                            IncompleteCompletionError,
                            ValueError,
                        ) as exc:
                            group_diagnostics.update({
                                "valid": False,
                                "failure_type": type(exc).__name__,
                                "error": str(exc),
                                "fallback_to_rows": True,
                            })
                            recovered_group = []
                            row_continuity = group_previous
                            for row_offset, source_paragraph in enumerate(source_group):
                                part_index = source_offset + row_offset
                                recovered = request_recovery_part(
                                    source_paragraph,
                                    "" if strict_target_only else row_continuity,
                                    f"c{idx}.p{part_index}",
                                    structural_role="table",
                                )
                                recovered_group.append(recovered)
                                row_continuity = recovered
                        self.db.log_chunk_event(
                            job_id,
                            idx,
                            "translation_table_group_recovery",
                            group_diagnostics,
                        )
                        recovered_parts.extend(recovered_group)
                        continuity = recovered_group[-1]
                        continue

                    part_index = source_offset
                    source_paragraph = source_group[0]
                    part_previous = "" if strict_target_only else continuity
                    if len(recovery_paragraphs) == 1:
                        groups = _split_source_recovery_groups(source_paragraph)
                        if len(groups) > 1:
                            recovered = translate_sentence_groups(
                                source_paragraph,
                                part_previous,
                                part_index,
                                "single_paragraph_chunk_exhausted_output_budget",
                                strict_target_only,
                                group_role,
                            )
                            recovered_parts.append(recovered)
                            continuity = recovered
                            continue
                    try:
                        recovered = request_recovery_part(
                            source_paragraph,
                            part_previous,
                            f"c{idx}.p{part_index}",
                            structural_role=group_role,
                        )
                    except (TruncatedCompletionError, ValueError):
                        recovered = translate_sentence_groups(
                            source_paragraph,
                            part_previous,
                            part_index,
                            "paragraph_recovery_exhausted_output_budget",
                            strict_target_only,
                            group_role,
                        )
                    recovered_parts.append(recovered)
                    continuity = recovered
                assembled = "\n\n".join(recovered_parts)
                if _paragraph_count(assembled) != len(recovery_paragraphs):
                    raise ValueError(
                        "Adaptive recovery assembly changed paragraph count."
                    )
                return assembled

            def log_recovery_protocol(stage: str, assembled: str) -> None:
                if not use_paragraph_protocol:
                    return
                candidate_count = _paragraph_count(assembled)
                self.db.log_chunk_event(
                    job_id,
                    idx,
                    "paragraph_protocol_checked",
                    {
                        "stage": stage,
                        "valid": candidate_count == len(recovery_paragraphs),
                        "expected_paragraphs": len(recovery_paragraphs),
                        "candidate_paragraphs": candidate_count,
                        "recovery_assembly": True,
                    },
                )

            translation = recover_all_parts()
            log_recovery_protocol("adaptive_recovery_assembly", translation)

            translation, identifier_repairs = _restore_source_bound_artifacts(
                chunk.text, translation,
                note_evidence=chunk.metadata.get("source_note_evidence_v1"),
            )
            if identifier_repairs["repair_count"]:
                self.db.log_chunk_event(
                    job_id, idx, "source_identifiers_restored", {
                        "stage": "adaptive_recovery_assembly",
                        **identifier_repairs,
                    },
                )

            if integrity_enabled:
                initial_integrity = integrity_gate.evaluate(
                    chunk.text,
                    translation,
                    stage="adaptive_recovery_assembly",
                    protect_inline_english=protect_inline_english,
                    allowed_inline_originals=allowed_inline_originals,
                )
                self.db.log_chunk_event(
                    job_id, idx, "integrity_check_completed",
                    initial_integrity.to_dict(),
                )
                if not initial_integrity.accepted:
                    self.db.log_chunk_event(
                        job_id,
                        idx,
                        "translation_recovery_assembly_rejected",
                        {
                            **initial_integrity.to_dict(),
                            "action": "strict_target_only_retry",
                        },
                    )
                    translation = recover_all_parts(strict_target_only=True)
                    log_recovery_protocol(
                        "adaptive_recovery_strict_assembly", translation
                    )
                    translation, identifier_repairs = _restore_source_bound_artifacts(
                        chunk.text, translation,
                        note_evidence=chunk.metadata.get("source_note_evidence_v1"),
                    )
                    if identifier_repairs["repair_count"]:
                        self.db.log_chunk_event(
                            job_id, idx, "source_identifiers_restored", {
                                "stage": "adaptive_recovery_strict_assembly",
                                **identifier_repairs,
                            },
                        )
                    initial_integrity = integrity_gate.evaluate(
                        chunk.text,
                        translation,
                        stage="adaptive_recovery_strict_assembly",
                        protect_inline_english=protect_inline_english,
                        allowed_inline_originals=allowed_inline_originals,
                    )
                    self.db.log_chunk_event(
                        job_id, idx, "integrity_check_completed",
                        initial_integrity.to_dict(),
                    )
                    if not initial_integrity.accepted:
                        self.db.log_chunk_event(
                            job_id,
                            idx,
                            "translation_recovery_assembly_rejected",
                            {
                                **initial_integrity.to_dict(),
                                "action": "continue_to_quality_repair",
                            },
                        )
        if not translation or not translation.strip():
            raise ValueError(f"LLM returned an empty or whitespace-only translation for chunk {idx}.")
        translation, orthography_edits = apply_safe_persian_orthography(
            translation
        )
        translation, identifier_repairs = _restore_source_bound_artifacts(
            chunk.text, translation,
            note_evidence=chunk.metadata.get("source_note_evidence_v1"),
        )
        if identifier_repairs["repair_count"]:
            self.db.log_chunk_event(
                job_id, idx, "source_identifiers_restored", {
                    "stage": "initial_translation",
                    **identifier_repairs,
                },
            )
        if orthography_edits:
            self.db.log_chunk_event(
                job_id, idx, "persian_orthography_normalized", {
                    "stage": "initial_translation",
                    "edits": orthography_edits,
                    "edit_count": sum(
                        int(edit.get("count", 0)) for edit in orthography_edits
                    ),
                },
            )
        # Item 15: reconstruct corrupted numerals the source disambiguates
        # completely, BEFORE the integrity gate and before typography. Without
        # this, a single stray replacement character costs a human review even
        # when the source makes the fix unambiguous. Anything ambiguous is left
        # untouched, so it still blocks and still reaches a reviewer.
        # Guarded: a defect in a repair helper must never pause a book. The
        # translation is already valid without the repair, so on failure we log
        # and carry on rather than letting the exception reach the chunk loop -
        # where pause_on_sequential_error (default True) would stop the job on
        # the very first affected chunk.
        try:
            translation, corruption_repairs = repair_corruption(
                chunk.text, translation
            )
        except Exception:
            logger.exception("Corruption repair failed for chunk %s", idx)
            self.db.log_chunk_event(
                job_id, idx, "unicode_corruption_repair_failed", {
                    "stage": "initial_translation",
                }
            )
            corruption_repairs = []
        if corruption_repairs:
            self.db.log_chunk_event(
                job_id, idx, "unicode_corruption_repair", {
                    "stage": "initial_translation",
                    "repaired": sum(
                        1 for entry in corruption_repairs if entry["repaired"]
                    ),
                    "left_for_review": sum(
                        1 for entry in corruption_repairs if not entry["repaired"]
                    ),
                    "details": corruption_repairs[:10],
                },
            )
        # Always evaluate the finalized first draft after deterministic repairs.
        # Adaptive recovery may have evaluated an earlier assembly, but identifier,
        # orthography, and corruption repair can legitimately change that result.
        baseline_integrity_accepted = not integrity_enabled
        if integrity_enabled:
            initial_integrity = integrity_gate.evaluate(
                chunk.text,
                translation,
                stage="initial_translation",
                protect_inline_english=protect_inline_english,
                allowed_inline_originals=allowed_inline_originals,
            )
            self.db.log_chunk_event(
                job_id, idx, "integrity_check_completed", initial_integrity.to_dict()
            )
            if not initial_integrity.accepted:
                self.db.log_chunk_event(
                    job_id,
                    idx,
                    "integrity_initial_failed",
                    {
                        **initial_integrity.to_dict(),
                        "action": "quarantine_until_repaired",
                    },
                )
                self.db.log_chunk_event(
                    job_id,
                    idx,
                    "translation_baseline_quarantined",
                    {
                        "translation_chars": len(translation),
                        "repair_path": (
                            "targeted_integrity_then_critique_refinement_and_glossary"
                        ),
                        "memory_eligible": False,
                        "export_eligible": False,
                    },
                )

                repair_source = chunk.text
                repair_translation = translation
                repair_markers: list[str] = []
                marked_translation, target_markers = encode_paragraphs(translation)
                if use_paragraph_protocol and target_markers == paragraph_markers:
                    repair_source = encoded_source
                    repair_translation = marked_translation
                    repair_markers = paragraph_markers
                repair_prompt = _integrity_repair_prompt(
                    source=repair_source,
                    rejected_translation=repair_translation,
                    integrity_payload=initial_integrity.to_dict(),
                    terminology=terminology_ctx,
                    inline_policy=inline_policy_context,
                    paragraph_count=n_source_paras,
                    paragraph_instruction=(
                        protocol_instruction(repair_markers)
                        if repair_markers else ""
                    ),
                ) + note_guidance
                repair_event: dict[str, Any] = {
                    "stage": "initial_translation_integrity_repair",
                    "attempted": True,
                    "accepted": False,
                    "blocking_checks": [
                        finding.check_id for finding in initial_integrity.blocking
                    ],
                }
                try:
                    self.llm_client.limit_next_call_attempts(2)
                    repaired_translation = self.llm_client.complete(
                        messages=[{"role": "user", "content": repair_prompt}],
                        system_prompt=sys_prompt,
                        _operation="translation_integrity_repair",
                        _recovery_source_text=chunk.text,
                    )
                    protocol_valid = True
                    protocol_errors: list[str] = []
                    if repair_markers:
                        repair_protocol = decode_paragraphs(
                            repaired_translation, repair_markers, keep_marked_units=keep_marked_units,
                        )
                        protocol_valid = repair_protocol.valid
                        protocol_errors = repair_protocol.errors
                        self.db.log_chunk_event(
                            job_id, idx, "paragraph_protocol_checked", {
                                "stage": "initial_translation_integrity_repair",
                                "valid": protocol_valid,
                                "expected_markers": repair_markers,
                                "errors": protocol_errors,
                            },
                        )
                        if protocol_valid:
                            repaired_translation = repair_protocol.text
                    if protocol_valid and repaired_translation.strip():
                        repaired_translation, repair_orthography = (
                            apply_safe_persian_orthography(repaired_translation)
                        )
                        repaired_translation, repair_identifiers = (
                            _restore_source_bound_artifacts(
                                chunk.text, repaired_translation,
                                note_evidence=chunk.metadata.get("source_note_evidence_v1"),
                            )
                        )
                        try:
                            repaired_translation, repair_corruptions = (
                                repair_corruption(
                                    chunk.text, repaired_translation
                                )
                            )
                        except Exception:
                            logger.exception(
                                "Corruption repair failed during integrity recovery "
                                "for chunk %s",
                                idx,
                            )
                            repair_corruptions = []
                        repair_integrity = integrity_gate.evaluate(
                            chunk.text,
                            repaired_translation,
                            stage="initial_translation_integrity_repair",
                            protected_terms=protected_targets,
                            protect_inline_english=protect_inline_english,
                            allowed_inline_originals=allowed_inline_originals,
                            enforce_all_terms=False,
                        )
                        self.db.log_chunk_event(
                            job_id,
                            idx,
                            "integrity_check_completed",
                            repair_integrity.to_dict(),
                        )
                        repair_event.update({
                            "accepted": repair_integrity.accepted,
                            "translation_chars": len(repaired_translation),
                            "integrity": repair_integrity.to_dict(),
                            "orthography_edit_count": sum(
                                int(edit.get("count", 0))
                                for edit in repair_orthography
                            ),
                            "identifier_repair_count": int(
                                repair_identifiers.get("repair_count", 0)
                            ),
                            "corruption_repair_count": len(
                                repair_corruptions
                            ),
                        })
                        if repair_integrity.accepted:
                            translation = repaired_translation
                            initial_integrity = repair_integrity
                            self.db.log_chunk_event(
                                job_id,
                                idx,
                                "translation_baseline_repaired",
                                {
                                    "stage": (
                                        "initial_translation_integrity_repair"
                                    ),
                                    "translation_chars": len(translation),
                                },
                            )
                    else:
                        repair_event["protocol_errors"] = protocol_errors
                except _QUALITY_STAGE_ERRORS as exc:
                    repair_event.update({
                        "failure_type": type(exc).__name__,
                        "error": str(exc),
                    })
                except Exception as exc:
                    logger.exception(
                        "Targeted integrity recovery failed for chunk %s", idx
                    )
                    repair_event.update({
                        "failure_type": type(exc).__name__,
                        "error": str(exc),
                    })
                self.db.log_chunk_event(
                    job_id, idx, "translation_integrity_repair", repair_event
                )
            baseline_integrity_accepted = initial_integrity.accepted

        self.db.update_chunk(job_id, idx, ChunkStatus.TRANSLATED, translation)
        # A repairable first draft may reach the bounded quality loop, but it is
        # not trusted state.  Only an integrity-passing version can be restored,
        # committed to memory, or exported by the caller.
        last_accepted_translation: str | None = (
            translation if baseline_integrity_accepted else None
        )
        self.db.log_chunk_event(job_id, idx, "translation_completed", {
            "translation_chars": len(translation),
            "translation_paragraphs": _paragraph_count(translation),
            "expected_paragraphs": n_source_paras,
            "baseline_integrity_accepted": baseline_integrity_accepted,
        })

        # Critique and Refine (judge scores against the terminology mandate)
        final_critique_rep: Any = None
        evaluated_versions: list[tuple[str, Any]] = []
        if self.config.translation.enable_critique:
            threshold = getattr(self.config.translation, "critique_threshold", 9.0)
            current_integrity_accepted = baseline_integrity_accepted
            accepted_versions = [translation] if current_integrity_accepted else []
            pending_salvage: dict[str, Any] | None = None
            pending_salvage_baseline = ""
            pending_candidate: dict[str, Any] | None = None
            readability_reviewed = False
            for ref_iter in range(self.config.translation.max_refine_iterations + 1):
                try:
                    critique_rep = self._run_async(
                        critique_tool.critique(
                            chunk.text,
                            translation,
                            terminology=terminology_ctx,
                            review_context=qa_context,
                        )
                    )
                except _QUALITY_STAGE_ERRORS as exc:
                    payload = _qa_provider_failure_payload(
                        "critic", "critique", critic_client, exc
                    )
                    payload["iteration"] = ref_iter
                    self.db.log_chunk_event(
                        job_id, idx, "qa_unavailable", payload
                    )
                    self.db.log_event(
                        job_id,
                        "WARNING",
                        f"Critique unavailable for Chunk {idx}: {type(exc).__name__}",
                    )
                    break
                final_critique_rep = critique_rep
                self.db.update_chunk(job_id, idx, ChunkStatus.CRITIQUED)
                if getattr(critique_rep, "attempts", 1) > 1:
                    retry_payload = {
                        "attempts": critique_rep.attempts,
                        "recovered": bool(getattr(critique_rep, "valid", False)),
                        "validation_errors": list(
                            getattr(critique_rep, "validation_errors", []) or []
                        ),
                    }
                    self.db.log_chunk_event(
                        job_id, idx, "critic_response_invalid", retry_payload
                    )
                    self.db.log_chunk_event(
                        job_id, idx, "critic_response_retried", retry_payload
                    )
                policy_conflicts = []
                glossary_conflicts = []
                if getattr(critique_rep, "valid", True):
                    policy_conflicts = _filter_critique_policy_conflicts(
                        critique_rep, chunk.text, allowed_inline_originals
                    )
                    glossary_conflicts = _filter_critique_glossary_conflicts(
                        critique_rep,
                        enforced_entries,
                        include_auto=enforce_auto_terms,
                    )
                ignored_issues = list(
                    getattr(critique_rep, "ignored_issue_details", []) or []
                )
                if ignored_issues:
                    self.db.log_chunk_event(
                        job_id,
                        idx,
                        "critique_noop_issues_filtered",
                        {
                            "iteration": ref_iter,
                            "count": len(ignored_issues),
                            "issues": ignored_issues,
                            "reason_counts": {
                                reason: sum(
                                    1 for issue in ignored_issues
                                    if issue.get("ignored_reason") == reason
                                )
                                for reason in {
                                    str(issue.get("ignored_reason", "unknown"))
                                    for issue in ignored_issues
                                }
                            },
                            "message": (
                                "No-op, duplicate, excess, or ungrounded critic "
                                "items were withheld from refinement."
                            ),
                        },
                    )
                if policy_conflicts:
                    self.db.log_chunk_event(
                        job_id, idx, "critique_policy_conflicts_filtered", {
                            "iteration": ref_iter,
                            "count": len(policy_conflicts),
                            "allowed_originals": allowed_inline_originals,
                            "conflicts": policy_conflicts,
                            "message": (
                                "Only critic instructions contradicting deterministic "
                                "inline-original or source-apparatus policy were withheld "
                                "from refinement."
                            ),
                        }
                    )
                if glossary_conflicts:
                    self.db.log_chunk_event(
                        job_id, idx, "critique_glossary_conflicts_filtered", {
                            "iteration": ref_iter,
                            "count": len(glossary_conflicts),
                            "conflicts": glossary_conflicts,
                            "message": (
                                "Critic terminology advice that removed a curated "
                                "rendering was withheld from refinement."
                            ),
                        }
                    )
                candidate_changed = bool(pending_candidate or pending_salvage)
                candidate_regressions: list[dict[str, Any]] = []
                newly_observed_unchanged: list[dict[str, Any]] = []
                if pending_candidate is not None:
                    candidate_regressions = _candidate_regression_details(
                        critique_rep,
                        pending_candidate["baseline_critique"],
                        list(pending_candidate.get("changed_spans", []) or []),
                        source_text=chunk.text,
                        previous_text=str(pending_candidate["baseline"]),
                        candidate_text=translation,
                        newly_observed_unchanged=newly_observed_unchanged,
                    )
                will_refine = bool(
                    ref_iter < self.config.translation.max_refine_iterations
                    and _critique_requires_refinement(critique_rep, threshold)
                )
                readability_candidate = _readability_review_text(
                    chunk, translation
                )
                if (
                    not readability_reviewed
                    and not candidate_regressions
                    and hasattr(critique_tool, "review_persian_readability")
                    and _readability_review_eligible(
                        chunk,
                        critique_rep,
                        threshold,
                        candidate_changed=candidate_changed,
                        final_candidate=not will_refine,
                        candidate_text=translation,
                    )
                ):
                    readability_reviewed = True
                    readability_payload: dict[str, Any] = {
                        "iteration": ref_iter,
                        "attempted": True,
                        "authority": "target_only_advisory",
                    }
                    try:
                        readability = self._run_async(
                            critique_tool.review_persian_readability(
                                readability_candidate
                            )
                        )
                        readability_issues = list(
                            getattr(readability, "issues", []) or []
                        )
                        promoted_readability: list[dict[str, Any]] = []
                        suppressed_readability: list[dict[str, Any]] = []
                        if readability_issues:
                            matched, unmatched = _merge_readability_evidence(
                                critique_rep, readability_issues,
                                source_text=chunk.text, translation=translation,
                            )
                            promoted_readability = (
                                _promote_objective_readability_issues(
                                    critique_rep,
                                    unmatched,
                                    translation,
                                    source_text=chunk.text,
                                    suppressed=suppressed_readability,
                                )
                            )
                        else:
                            matched, unmatched = 0, []
                        promoted_quotes = {
                            normalize_for_match(
                                str(item.get("current_persian_quote", ""))
                            )
                            for item in promoted_readability
                        }
                        suppressed_quotes = {
                            normalize_for_match(
                                str(item.get("current_persian_quote", ""))
                            )
                            for item in suppressed_readability
                        }
                        readability_payload.update({
                            "valid": bool(getattr(readability, "valid", True)),
                            "validation_errors": list(
                                getattr(readability, "validation_errors", []) or []
                            ),
                            "issue_count": len(readability_issues),
                            "individually_valid_issue_count": len(
                                readability_issues
                            ),
                            "matched_source_grounded_count": matched,
                            "promoted_major_count": len(promoted_readability),
                            "promoted_issue_ids": [
                                item.get("issue_id")
                                for item in promoted_readability
                            ],
                            "source_conflict_suppressed_count": len(
                                suppressed_readability
                            ),
                            "source_conflict_suppressed": suppressed_readability,
                            "unmatched_advisory_count": len(unmatched),
                            "unmatched_advisories": unmatched,
                        })
                        objective_unmatched = (
                            _objective_unmatched_readability_issues(unmatched)
                        )
                        unrouted_objective = [
                            issue for issue in objective_unmatched
                            if normalize_for_match(
                                str(issue.get("current_persian_quote", ""))
                            ) not in promoted_quotes.union(suppressed_quotes)
                        ]
                        readability_payload["unrouted_objective_count"] = len(
                            unrouted_objective
                        )
                        if unrouted_objective:
                            self.db.log_chunk_event(
                                job_id,
                                idx,
                                "language_quality_review",
                                {
                                    "stage": "persian_readability_review",
                                    "iteration": ref_iter,
                                    "review_reason": (
                                        "unconfirmed_objective_persian_fluency"
                                    ),
                                    "authority": "target_only_advisory",
                                    "automatic_edit": False,
                                    "finding_count": len(unrouted_objective),
                                    "findings": unrouted_objective,
                                    "message": (
                                        "A bounded Persian-only review found an "
                                        "objective grammar risk that the source-aware "
                                        "critic did not confirm and that could not be "
                                        "safely routed. No text was changed; the final "
                                        "candidate requires human review."
                                    ),
                                },
                            )
                        if suppressed_readability:
                            self.db.log_chunk_event(
                                job_id,
                                idx,
                                "readability_advisory_suppressed_source_conflict",
                                {
                                    "iteration": ref_iter,
                                    "authority": "source_structure_audit",
                                    "finding_count": len(suppressed_readability),
                                    "findings": suppressed_readability,
                                    "message": (
                                        "Target-only advice conflicted with explicit "
                                        "source structure and was not sent to the "
                                        "source-aware refiner. The accepted wording "
                                        "was preserved."
                                    ),
                                },
                            )
                    except _QUALITY_STAGE_ERRORS as exc:
                        readability_payload.update({
                            "valid": False,
                            "failure_type": type(exc).__name__,
                            "error": str(exc),
                            "non_blocking": True,
                        })
                    self.db.log_chunk_event(
                        job_id,
                        idx,
                        "persian_readability_review",
                        readability_payload,
                    )
                concept_risks = _high_risk_concepts(critique_rep)
                if concept_risks:
                    self.db.log_chunk_event(
                        job_id, idx, "high_risk_concepts_flagged", {
                            "iteration": ref_iter,
                            "count": len(concept_risks),
                            "concepts": concept_risks,
                            "blocking": False,
                            "message": (
                                "Context-sensitive concepts were queued for review; "
                                "no translation was forced or paused."
                            ),
                        }
                    )
                if getattr(critique_rep, "valid", True):
                    self.db.save_qa_issues(
                        job_id,
                        idx,
                        ref_iter,
                        list(getattr(critique_rep, "issue_details", []) or []),
                    )
                self.db.log_chunk_event(
                    job_id,
                    idx,
                    "critique_completed",
                    _critique_for_event(
                        critique_rep,
                        threshold,
                        ref_iter,
                        candidate_text=translation,
                        candidate_stage="quality_iteration",
                    ),
                )
                if pending_candidate is not None:
                    for detail in newly_observed_unchanged:
                        self.db.log_chunk_event(
                            job_id, idx, "newly_observed_unchanged_issue",
                            {
                                "issue": detail,
                                "candidate_target_hash": _candidate_text_hash(
                                    translation
                                ),
                                "disposition": "review_without_vetoing_independent_edit",
                            },
                        )
                    for detail in candidate_regressions:
                        quote = normalize_for_match(str(
                            detail.get("current_persian_quote", "")
                        ))
                        overlaps = any(
                            span and (span in quote or quote in span)
                            for span in pending_candidate.get("changed_spans", [])
                        )
                        prior_quote = normalize_for_match(str(
                            detail.get("current_persian_quote", "")
                        )) in normalize_for_match(str(
                            pending_candidate.get("baseline", "")
                        ))
                        self.db.log_chunk_event(
                            job_id, idx,
                            "edit_introduced_issue" if overlaps and not prior_quote
                            else "candidate_attribution_uncertain",
                            {"issue": detail, "edit_blocked": True},
                        )
                    if candidate_regressions:
                        rejected_translation = translation
                        baseline_translation = str(pending_candidate["baseline"])
                        safe_decisions, excluded_issue_ids = (
                            _decisions_without_regressed_edits(
                                list(pending_candidate.get("issue_decisions", []) or []),
                                candidate_regressions,
                                source_text=chunk.text,
                                previous_text=baseline_translation,
                                candidate_text=str(pending_candidate.get("proposed", rejected_translation)),
                                issue_details=list(pending_candidate.get("issue_details", []) or []),
                            )
                        )
                        atomic_recovery: dict[str, Any] = {
                            "attempted_count": 0,
                            "committed_count": 0,
                            "attempts": [],
                        }
                        _recovered_decisions: list[dict[str, Any]] = []
                        recovered_translation = baseline_translation
                        if safe_decisions:
                            (
                                recovered_translation,
                                _recovered_decisions,
                                atomic_recovery,
                            ) = _salvage_local_refinement_edits(
                                source=chunk.text,
                                previous=baseline_translation,
                                proposed=str(
                                    pending_candidate.get(
                                        "proposed", rejected_translation
                                    )
                                ),
                                issue_details=list(
                                    pending_candidate.get("issue_details", []) or []
                                ),
                                issue_decisions=safe_decisions,
                                integrity_gate=integrity_gate,
                                protected_terms=protected_targets,
                                protect_inline_english=protect_inline_english,
                                allowed_inline_originals=allowed_inline_originals,
                                source_metadata=chunk.metadata, reviewed_matches=reviewed_matches,
                            )
                        translation = recovered_translation
                        last_accepted_translation = translation
                        current_integrity_accepted = True
                        self.db.update_chunk(
                            job_id, idx, ChunkStatus.REFINED, translation
                        )
                        self.db.log_chunk_event(
                            job_id,
                            idx,
                            "refinement_candidate_rolled_back",
                            {
                                "iteration": ref_iter,
                                "commit_mode": "full_candidate",
                                "rejected_chars": len(rejected_translation),
                                "restored_chars": len(translation),
                                "regression_count": len(candidate_regressions),
                                "regressions": candidate_regressions,
                                "excluded_regressed_issue_ids": excluded_issue_ids,
                                "atomic_recovery": atomic_recovery,
                                "message": (
                                    "The next source-aware review found a new "
                                    "grounded defect in wording changed by the full "
                                    "refiner candidate. Only unrelated, independently "
                                    "integrity-valid issue edits were recovered; the "
                                    "regressed edit itself was rejected."
                                ),
                            },
                        )
                        post_review_required = False
                        post_review_details: list[str] = []
                        post_validation: dict[str, Any] = {
                            "iteration": ref_iter,
                            "translation_chars": len(translation),
                            "atomic_edits_committed": int(
                                atomic_recovery.get("committed_count", 0) or 0
                            ),
                            "source_review_attempted": True,
                            "readability_review_attempted": False,
                        }
                        post_critique: Any | None = None
                        try:
                            post_critique = self._run_async(
                                critique_tool.critique(
                                    chunk.text,
                                    translation,
                                    terminology=terminology_ctx,
                                    review_context=qa_context,
                                )
                            )
                            if getattr(post_critique, "valid", True):
                                _filter_critique_policy_conflicts(
                                    post_critique,
                                    chunk.text,
                                    allowed_inline_originals,
                                )
                                _filter_critique_glossary_conflicts(
                                    post_critique,
                                    enforced_entries,
                                    include_auto=enforce_auto_terms,
                                )
                            post_critique_event = _critique_for_event(
                                post_critique,
                                threshold,
                                ref_iter,
                                candidate_text=translation,
                                candidate_stage="post_rollback_final_validation",
                            )
                            post_critique_event["stage"] = (
                                "post_rollback_final_validation"
                            )
                            post_validation["source_review"] = post_critique_event
                            self.db.log_chunk_event(
                                job_id,
                                idx,
                                "critique_completed",
                                post_critique_event,
                            )
                            baseline_critique = pending_candidate[
                                "baseline_critique"
                            ]
                            baseline_source_obligations = {
                                _source_obligation_identity(item)
                                for item in _grounded_source_fidelity_issues(
                                    baseline_critique
                                )
                            }
                            post_source_regressions = [
                                item
                                for item in _grounded_source_fidelity_issues(
                                    post_critique
                                )
                                if _source_obligation_identity(item)
                                not in baseline_source_obligations
                            ]
                            post_source_regressions, post_carried, post_vetoed = (
                                _classify_candidate_quality_count(
                                    post_source_regressions, source_text=chunk.text,
                                    previous_text=baseline_translation, candidate_text=translation,
                                    vetoed_issues=_same_candidate_refiner_vetoes(
                                        self.db, job_id, idx, baseline_translation,
                                    ),
                                )
                            )
                            post_validation["count_excluded_unchanged_issue_ids"] = [
                                item.get("issue_id") for item in post_carried
                            ]
                            post_validation["count_excluded_refiner_veto_issue_ids"] = [
                                item.get("issue_id") for item in post_vetoed
                            ]
                            if post_source_regressions:
                                post_rejected_translation = translation
                                (
                                    translation,
                                    post_recovered_decisions,
                                    post_atomic_recovery,
                                    post_excluded_issue_ids,
                                ) = _recover_non_regressed_local_edits(
                                    source=chunk.text,
                                    baseline=baseline_translation,
                                    proposed=post_rejected_translation,
                                    issue_details=list(
                                        pending_candidate.get("issue_details", []) or []
                                    ),
                                    issue_decisions=_recovered_decisions,
                                    source_metadata=chunk.metadata,
                                    reviewed_matches=reviewed_matches,
                                    regressions=post_source_regressions,
                                    integrity_gate=integrity_gate,
                                    protected_terms=protected_targets,
                                    protect_inline_english=protect_inline_english,
                                    allowed_inline_originals=(allowed_inline_originals),
                                )
                                last_accepted_translation = translation
                                self.db.update_chunk(
                                    job_id,
                                    idx,
                                    ChunkStatus.REFINED,
                                    translation,
                                )
                                atomic_recovery[
                                    "rolled_back_after_source_validation"
                                ] = True
                                atomic_recovery[
                                    "source_regression_count"
                                ] = len(post_source_regressions)
                                atomic_recovery[
                                    "post_validation_recovery"
                                ] = post_atomic_recovery
                                atomic_recovery[
                                    "post_validation_excluded_issue_ids"
                                ] = post_excluded_issue_ids
                                post_validation.update({
                                    "atomic_recovery_rolled_back": True,
                                    "atomic_recovery_mode": (
                                        "partial_non_regressed_replay"
                                        if translation != baseline_translation
                                        else "exact_baseline"
                                    ),
                                    "source_regressions": post_source_regressions,
                                    "translation_chars": len(translation),
                                })
                                self.db.log_chunk_event(
                                    job_id,
                                    idx,
                                    "refinement_atomic_recovery_rolled_back",
                                    {
                                        "iteration": ref_iter,
                                        "rejected_chars": len(
                                            post_rejected_translation
                                        ),
                                        "restored_chars": len(translation),
                                        "retained_edit_count": int(
                                            post_atomic_recovery.get(
                                                "committed_count", 0
                                            ) or 0
                                        ),
                                        "retained_issue_ids": [
                                            str(item.get("issue_id", ""))
                                            for item in post_recovered_decisions
                                            if str(item.get("issue_id", ""))
                                        ],
                                        "excluded_regressed_issue_ids": (
                                            post_excluded_issue_ids
                                        ),
                                        "source_regression_count": len(
                                            post_source_regressions
                                        ),
                                        "source_regressions": (
                                            post_source_regressions
                                        ),
                                        "message": (
                                            "Post-recovery source validation found "
                                            "a newly omitted or altered source "
                                            "obligation. The implicated edit was "
                                            "rejected; only unrelated edits that "
                                            "again passed integrity were retained."
                                        ),
                                    },
                                )
                                # The first post-rollback critique reviewed the
                                # candidate that has just been rejected. Review
                                # the exact text retained after this second
                                # rollback instead of rebinding stale baseline
                                # evidence to it.
                                post_validation[
                                    "secondary_source_review_attempted"
                                ] = True
                                post_critique = self._run_async(
                                    critique_tool.critique(
                                        chunk.text,
                                        translation,
                                        terminology=terminology_ctx,
                                        review_context=qa_context,
                                    )
                                )
                                if getattr(post_critique, "valid", True):
                                    _filter_critique_policy_conflicts(
                                        post_critique,
                                        chunk.text,
                                        allowed_inline_originals,
                                    )
                                    _filter_critique_glossary_conflicts(
                                        post_critique,
                                        enforced_entries,
                                        include_auto=enforce_auto_terms,
                                    )
                                retained_event = _critique_for_event(
                                    post_critique,
                                    threshold,
                                    ref_iter,
                                    candidate_text=translation,
                                    candidate_stage=(
                                        "post_secondary_rollback_validation"
                                    ),
                                )
                                retained_event["stage"] = (
                                    "post_secondary_rollback_validation"
                                )
                                post_validation["retained_source_review"] = (
                                    retained_event
                                )
                                self.db.log_chunk_event(
                                    job_id,
                                    idx,
                                    "critique_completed",
                                    retained_event,
                                )
                                critique_rep = post_critique
                                post_review_required = True
                                post_review_details.append(
                                    "atomic_recovery_source_regression"
                                )
                            else:
                                critique_rep = post_critique
                            if (
                                not getattr(post_critique, "valid", True)
                                or _critique_requires_refinement(
                                    post_critique, threshold
                                )
                            ):
                                post_review_required = True
                                post_review_details.append(
                                    "post_rollback_source_review"
                                )
                        except _QUALITY_STAGE_ERRORS as exc:
                            failure = _qa_provider_failure_payload(
                                "critic",
                                "post_rollback_source_validation",
                                critic_client,
                                exc,
                            )
                            post_validation["source_review_failure"] = failure
                            self.db.log_chunk_event(
                                job_id, idx, "qa_unavailable", failure
                            )
                            post_review_required = True
                            post_review_details.append(
                                "post_rollback_source_review_unavailable"
                            )

                        post_readability_candidate = _readability_review_text(
                            chunk, translation
                        )
                        if (
                            hasattr(critique_tool, "review_persian_readability")
                            and _readability_review_eligible(
                                chunk,
                                post_critique or critique_rep,
                                threshold,
                                candidate_changed=True,
                                final_candidate=True,
                                candidate_text=translation,
                            )
                        ):
                            post_validation["readability_review_attempted"] = True
                            try:
                                post_readability = self._run_async(
                                    critique_tool.review_persian_readability(
                                        post_readability_candidate
                                    )
                                )
                                readability_issues = list(
                                    getattr(post_readability, "issues", []) or []
                                )
                                matched_readability = 0
                                unmatched_readability = readability_issues
                                if (
                                    post_critique is not None
                                    and getattr(post_critique, "valid", True)
                                ):
                                    (
                                        matched_readability,
                                        unmatched_readability,
                                    ) = _merge_readability_evidence(
                                        post_critique, readability_issues,
                                        source_text=chunk.text, translation=translation,
                                    )
                                objective_readability: list[dict[str, Any]] = []
                                if readability_issues:
                                    if (
                                        post_critique is not None
                                        and getattr(post_critique, "valid", True)
                                    ):
                                        objective_readability = (
                                            _promote_objective_readability_issues(
                                                post_critique,
                                                unmatched_readability,
                                                translation,
                                                source_text=chunk.text,
                                            )
                                        )
                                    else:
                                        objective_readability = (
                                            _objective_unmatched_readability_issues(
                                                unmatched_readability
                                            )
                                        )
                                post_validation["readability_review"] = {
                                    "valid": bool(getattr(post_readability, "valid", True)),
                                    "issue_count": len(readability_issues),
                                    "validation_errors": list(
                                        getattr(post_readability, "validation_errors", []) or []
                                    ),
                                    "individually_valid_issue_count": len(readability_issues),
                                    "matched_source_grounded_count": (matched_readability),
                                    "unmatched_advisory_count": len(unmatched_readability),
                                    "objective_issue_count": len(objective_readability),
                                    "issues": readability_issues,
                                }
                                if objective_readability:
                                    post_review_required = True
                                    post_review_details.append(
                                        "post_rollback_readability"
                                    )
                            except _QUALITY_STAGE_ERRORS as exc:
                                post_validation["readability_review_failure"] = {
                                    "failure_type": type(exc).__name__,
                                    "error": str(exc),
                                }
                                post_review_required = True
                                post_review_details.append(
                                    "post_rollback_readability_unavailable"
                                )
                        # The final repair and memory gates must inspect the text
                        # actually retained after rollback, never the rejected
                        # full candidate that happened to trigger this branch.
                        if post_critique is not None:
                            critique_rep = post_critique
                            final_critique_rep = post_critique
                        merged_disposition = _post_rollback_review_evidence(
                            post_critique, threshold, ref_iter, translation,
                            post_review_required, post_review_details,
                        )
                        post_validation.update(merged_disposition)
                        post_review_required = merged_disposition["review_required"]
                        post_review_details = merged_disposition["review_details"]
                        self.db.log_chunk_event(
                            job_id,
                            idx,
                            "post_rollback_final_validation",
                            post_validation,
                        )
                        if post_review_required:
                            self.db.log_chunk_event(
                                job_id,
                                idx,
                                "critique_needs_review",
                                _explicit_chunk_review_payload(
                                    "refinement_candidate_regression",
                                    detail=",".join(post_review_details),
                                    message=(
                                        "The regressed candidate edit was rejected; "
                                        "the exact retained text still has grounded "
                                        "source or Persian-readability concerns."
                                    ),
                                ),
                            )
                        break
                    pending_candidate = None
                if pending_salvage is not None:
                    salvage_regressions = _salvage_regression_details(
                        critique_rep, pending_salvage
                    )
                    if salvage_regressions and pending_salvage_baseline:
                        rejected_translation = translation
                        (
                            translation,
                            retained_salvage_decisions,
                            retained_salvage,
                            excluded_salvage_issue_ids,
                        ) = _recover_non_regressed_local_edits(
                            source=chunk.text,
                            baseline=pending_salvage_baseline,
                            proposed=str(
                                pending_salvage.get(
                                    "proposed", rejected_translation
                                )
                            ),
                            issue_details=list(
                                pending_salvage.get("issue_details", []) or []
                            ),
                            issue_decisions=list(
                                pending_salvage.get("issue_decisions", []) or []
                            ),
                            regressions=salvage_regressions,
                            source_metadata=chunk.metadata, reviewed_matches=reviewed_matches,
                            integrity_gate=integrity_gate,
                            protected_terms=protected_targets,
                            protect_inline_english=protect_inline_english,
                            allowed_inline_originals=allowed_inline_originals,
                        )
                        last_accepted_translation = translation
                        current_integrity_accepted = True
                        self.db.update_chunk(
                            job_id, idx, ChunkStatus.REFINED, translation
                        )
                        self.db.log_chunk_event(
                            job_id,
                            idx,
                            "refinement_salvage_rolled_back",
                            {
                                "iteration": ref_iter,
                                "rejected_chars": len(rejected_translation),
                                "restored_chars": len(translation),
                                "rollback_mode": (
                                    "partial_non_regressed_replay"
                                    if translation != pending_salvage_baseline
                                    else "exact_baseline"
                                ),
                                "retained_edit_count": int(
                                    retained_salvage.get(
                                        "committed_count", 0
                                    ) or 0
                                ),
                                "retained_issue_ids": [
                                    str(item.get("issue_id", ""))
                                    for item in retained_salvage_decisions
                                    if str(item.get("issue_id", ""))
                                ],
                                "excluded_regressed_issue_ids": (
                                    excluded_salvage_issue_ids
                                ),
                                "regression_count": len(salvage_regressions),
                                "regressions": salvage_regressions,
                                "message": (
                                    "Source-aware review found a new serious "
                                    "defect in locally salvaged wording. The "
                                    "implicated edit was rejected; independent "
                                    "edits were replayed only if integrity-valid."
                                ),
                            },
                        )
                        self.db.log_chunk_event(
                            job_id,
                            idx,
                            "critique_needs_review",
                            _explicit_chunk_review_payload(
                                "refinement_salvage_regression",
                                detail="refinement_salvage_rolled_back",
                                message=(
                                    "A local refinement could not improve the "
                                    "translation monotonically; prior valid text "
                                    "was retained for human review."
                                ),
                            ),
                        )
                        break
                    pending_salvage = None
                    pending_salvage_baseline = ""
                if (
                    getattr(critique_rep, "issue_details", None)
                    and not critique_rep.passes_threshold(threshold)
                    and not _critique_requires_refinement(critique_rep, threshold)
                ):
                    self.db.log_chunk_event(
                        job_id,
                        idx,
                        "mqm_minor_only_deferred",
                        {
                            "iteration": ref_iter,
                            "critique_average": critique_rep.average,
                            "issue_ids": [
                                detail.get("issue_id")
                                for detail in critique_rep.issue_details
                            ],
                            "message": (
                                "Minor-only MQM advice was recorded without "
                                "starting another refinement loop."
                            ),
                        },
                    )
                if not getattr(critique_rep, "valid", True):
                    if getattr(critique_rep, "attempts", 1) <= 1:
                        self.db.log_chunk_event(
                            job_id, idx, "critic_response_invalid", {
                                "attempts": getattr(critique_rep, "attempts", 1),
                                "recovered": False,
                                "validation_errors": list(
                                    getattr(critique_rep, "validation_errors", []) or []
                                ),
                            },
                        )
                    self.db.log_chunk_event(job_id, idx, "qa_unavailable", {
                        "component": "critic",
                        "iteration": ref_iter,
                        "attempts": getattr(critique_rep, "attempts", 1),
                        "validation_errors": list(
                            getattr(critique_rep, "validation_errors", []) or []
                        ),
                        "message": (
                            "Critic output remained invalid after bounded repair; "
                            "translation kept and chunk requires human review."
                        ),
                    })
                    break
                if current_integrity_accepted:
                    evaluated_versions.append((translation, critique_rep))
                if (
                    current_integrity_accepted
                    and _critique_passes_quality_gate(critique_rep, threshold)
                ):
                    break
                if ref_iter == self.config.translation.max_refine_iterations:
                    blocking_issues = _blocking_critique_issues(critique_rep)
                    source_fidelity_issues = _grounded_source_fidelity_issues(
                        critique_rep
                    )
                    restored_version: int | None = None
                    if source_fidelity_issues:
                        selected = _best_source_faithful_version(
                            evaluated_versions,
                            source=chunk.text,
                        )
                        if selected is not None:
                            selected_index, selected_text, selected_critique = selected
                            selected_source_issues = (
                                _grounded_source_fidelity_issues(
                                    selected_critique
                                )
                            )
                            if (
                                len(selected_source_issues)
                                < len(source_fidelity_issues)
                                and _normalized_translation_version(selected_text)
                                != _normalized_translation_version(translation)
                            ):
                                rejected_translation = translation
                                translation = selected_text
                                last_accepted_translation = translation
                                current_integrity_accepted = True
                                critique_rep = selected_critique
                                final_critique_rep = selected_critique
                                restored_version = selected_index
                                self.db.update_chunk(
                                    job_id,
                                    idx,
                                    ChunkStatus.REFINED,
                                    translation,
                                )
                                self.db.log_chunk_event(
                                    job_id,
                                    idx,
                                    "refinement_best_source_version_restored",
                                    {
                                        "iteration": ref_iter,
                                        "selected_evaluated_version": selected_index,
                                        "evaluated_version_count": len(
                                            evaluated_versions
                                        ),
                                        "rejected_chars": len(
                                            rejected_translation
                                        ),
                                        "restored_chars": len(translation),
                                        "current_source_issue_count": len(
                                            source_fidelity_issues
                                        ),
                                        "restored_source_issue_count": len(
                                            selected_source_issues
                                        ),
                                        "message": (
                                            "A late grounded source-fidelity warning "
                                            "exposed refinement drift; the strongest "
                                            "earlier integrity-valid version was retained."
                                        ),
                                    },
                                )
                                restored_critique_event = _critique_for_event(
                                    selected_critique,
                                    threshold,
                                    ref_iter,
                                    candidate_text=translation,
                                    candidate_stage="restored_source_faithful_version",
                                )
                                restored_critique_event["stage"] = (
                                    "restored_source_faithful_version"
                                )
                                restored_critique_event[
                                    "selected_evaluated_version"
                                ] = selected_index
                                self.db.log_chunk_event(
                                    job_id,
                                    idx,
                                    "critique_completed",
                                    restored_critique_event,
                                )
                    review_reason = (
                        "blocking_critique_disagreement"
                        if blocking_issues else "quality_threshold_unmet"
                    )
                    message = (
                        "Unresolved blocking critique disagreement after maximum "
                        "refinement attempts; output kept but chunk needs human review."
                        if blocking_issues else
                        "Configured quality threshold remained unmet after maximum "
                        "refinement attempts; output kept but chunk needs human review."
                    )
                    self.db.log_chunk_event(job_id, idx, "critique_needs_review", {
                        "iteration": ref_iter,
                        "critique_average": critique_rep.average,
                        "blocking_issue_count": len(blocking_issues),
                        "source_fidelity_issue_count": len(
                            source_fidelity_issues
                        ),
                        "restored_evaluated_version": restored_version,
                        "blocking_issues": [
                            _truncate_for_event(str(issue), 1000)
                            for issue in blocking_issues
                        ],
                        "review_reason": review_reason,
                        "message": message,
                    })
                    break
                before_translation = translation
                before_chars = len(before_translation)
                refinement_source = chunk.text
                refinement_translation = translation
                refinement_context = qa_context + note_guidance
                refinement_markers: list[str] = []
                source_for_refinement, source_refinement_markers = (
                    encode_paragraph_units(_chunk_source_paragraphs(chunk))
                )
                translation_for_refinement, target_refinement_markers = (
                    encode_paragraphs(translation)
                )
                if (
                    len(source_refinement_markers) > 1
                    and source_refinement_markers == target_refinement_markers
                ):
                    refinement_source = source_for_refinement
                    refinement_translation = translation_for_refinement
                    refinement_markers = source_refinement_markers
                    refinement_context = (
                        qa_context + protocol_instruction(refinement_markers) + note_guidance
                    )
                try:
                    _annotate_reviewed_term_conflicts(
                        critique_rep, chunk.text, translation, reviewed_matches
                    )
                    refinement = self._run_async(
                        refiner_tool.refine_with_decision(
                            refinement_source,
                            refinement_translation,
                            critique_rep,
                            terminology=terminology_ctx,
                            review_context=refinement_context,
                        )
                    )
                except _QUALITY_STAGE_ERRORS as exc:
                    payload = _qa_provider_failure_payload(
                        "refiner", "refinement", self.llm_client, exc
                    )
                    payload["iteration"] = ref_iter + 1
                    self.db.log_chunk_event(
                        job_id, idx, "qa_unavailable", payload
                    )
                    self.db.log_event(
                        job_id,
                        "WARNING",
                        f"Refinement unavailable for Chunk {idx}: {type(exc).__name__}",
                    )
                    break
                if getattr(refinement, "attempts", 1) > 1:
                    refiner_retry_payload = {
                        "component": "refiner",
                        "operation": "refinement",
                        "failure_type": "structured_response_invalid",
                        "iteration": ref_iter + 1,
                        "attempts": refinement.attempts,
                        "recovered": bool(getattr(refinement, "valid", False)),
                        "validation_errors": list(
                            getattr(refinement, "validation_errors", []) or []
                        ),
                    }
                    self.db.log_chunk_event(
                        job_id, idx, "refiner_response_invalid",
                        refiner_retry_payload,
                    )
                    self.db.log_chunk_event(
                        job_id, idx, "refiner_response_retried",
                        refiner_retry_payload,
                    )
                if not getattr(refinement, "valid", True):
                    invalid_payload = {
                        "component": "refiner",
                        "operation": "refinement",
                        "failure_type": "structured_response_invalid",
                        "iteration": ref_iter + 1,
                        "attempts": getattr(refinement, "attempts", 1),
                        "validation_errors": list(
                            getattr(refinement, "validation_errors", []) or []
                        ),
                        "message": (
                            "Refiner output remained invalid after bounded repair; "
                            "prior translation retained."
                        ),
                    }
                    if getattr(refinement, "attempts", 1) <= 1:
                        self.db.log_chunk_event(
                            job_id, idx, "refiner_response_invalid", invalid_payload
                        )
                    self.db.log_chunk_event(
                        job_id, idx, "qa_unavailable",
                        invalid_payload,
                    )
                    break

                proposed_translation = refinement.translation
                if refinement_markers:
                    refinement_protocol = decode_paragraphs(
                        proposed_translation, refinement_markers, keep_marked_units=keep_marked_units,
                    )
                    self.db.log_chunk_event(
                        job_id, idx, "paragraph_protocol_checked", {
                            "stage": "refinement",
                            "iteration": ref_iter + 1,
                            "valid": refinement_protocol.valid,
                            "expected_markers": refinement_markers,
                            "errors": refinement_protocol.errors,
                        },
                    )
                    if not refinement_protocol.valid:
                        self.db.log_chunk_event(
                            job_id, idx, "integrity_edit_rejected", {
                                "stage": "refinement_paragraph_protocol",
                                "accepted": False,
                                "blocking_count": 1,
                                "findings": [{
                                    "check_id": "paragraph_identity_changed",
                                    "severity": "blocking",
                                    "message": (
                                        "Refinement changed stable paragraph identity."
                                    ),
                                    "errors": refinement_protocol.errors,
                                }],
                            },
                        )
                        proposed_translation = before_translation
                    else:
                        proposed_translation = refinement_protocol.text
                proposed_translation, orthography_edits = (
                    apply_safe_persian_orthography(proposed_translation)
                )
                proposed_translation, refinement_identifier_repairs = (
                    _restore_source_bound_artifacts(
                        chunk.text, proposed_translation,
                        note_evidence=chunk.metadata.get("source_note_evidence_v1"),
                    )
                )
                if refinement_identifier_repairs["repair_count"]:
                    self.db.log_chunk_event(
                        job_id,
                        idx,
                        "source_identifiers_restored",
                        {
                            "stage": "refinement_candidate",
                            "iteration": ref_iter + 1,
                            **refinement_identifier_repairs,
                        },
                    )
                if orthography_edits:
                    self.db.log_chunk_event(
                        job_id, idx, "persian_orthography_normalized", {
                            "stage": "refinement",
                            "iteration": ref_iter + 1,
                            "edits": orthography_edits,
                            "edit_count": sum(
                                int(edit.get("count", 0))
                                for edit in orthography_edits
                            ),
                        },
                    )
                edit_accepted = True
                integrity_payload: dict[str, Any] | None = None
                issue_details = list(
                    getattr(critique_rep, "issue_details", []) or []
                )
                issue_decisions = list(
                    getattr(refinement, "issue_decisions", []) or []
                )
                local_salvage: dict[str, Any] | None = None
                salvaged_translation = before_translation
                structure_conflicts = _introduced_structure_conflicts(
                    chunk.text,
                    before_translation,
                    proposed_translation,
                )
                if not integrity_enabled and structure_conflicts:
                    edit_accepted = False
                    integrity_payload = {
                        "accepted": False,
                        "blocking_count": 1,
                        "source_structure_conflicts": structure_conflicts,
                        "stage": "refinement_source_structure_admission",
                    }
                if integrity_enabled:
                    edit_integrity = integrity_gate.evaluate(
                        chunk.text,
                        proposed_translation,
                        previous=(
                            before_translation
                            if current_integrity_accepted else ""
                        ),
                        stage="refinement",
                        protected_terms=protected_targets,
                        protect_inline_english=protect_inline_english,
                        allowed_inline_originals=allowed_inline_originals,
                    )
                    integrity_payload = edit_integrity.to_dict()
                    self.db.log_chunk_event(
                        job_id, idx, "integrity_check_completed", integrity_payload
                    )
                    edit_accepted = edit_integrity.accepted
                    term_admission = _reviewed_term_candidate_admission(
                        chunk.text, before_translation, proposed_translation,
                        chunk.metadata, reviewed_matches,
                    )
                    integrity_payload["book_term_admission"] = term_admission
                    if not term_admission["accepted"]:
                        edit_accepted = False
                        integrity_payload.update({
                            "accepted": False,
                            "blocking_count": max(
                                1, int(integrity_payload.get("blocking_count", 0) or 0),
                            ),
                            "stage": "refinement_scoped_term_admission",
                            "reason": "approved_term_candidate_admission_failed",
                        })
                    if edit_accepted and structure_conflicts:
                        edit_accepted = False
                        integrity_payload = dict(integrity_payload or {})
                        integrity_payload.update({
                            "accepted": False,
                            "blocking_count": max(
                                1,
                                int(integrity_payload.get("blocking_count", 0) or 0),
                            ),
                            "source_structure_conflicts": structure_conflicts,
                            "stage": "refinement_source_structure_admission",
                        })
                    if not edit_accepted:
                        self.db.log_chunk_event(
                            job_id, idx, "integrity_edit_rejected", integrity_payload
                        )
                        if current_integrity_accepted:
                            (
                                salvaged_translation,
                                issue_decisions,
                                local_salvage,
                            ) = _salvage_local_refinement_edits(
                                source=chunk.text,
                                previous=before_translation,
                                proposed=proposed_translation,
                                source_metadata=chunk.metadata, reviewed_matches=reviewed_matches,
                                issue_details=issue_details,
                                issue_decisions=issue_decisions,
                                integrity_gate=integrity_gate,
                                protected_terms=protected_targets,
                                protect_inline_english=protect_inline_english,
                                allowed_inline_originals=allowed_inline_originals,
                            )
                            if local_salvage["committed_count"]:
                                self.db.log_chunk_event(
                                    job_id,
                                    idx,
                                    "refinement_local_edits_recovered",
                                    {
                                        "iteration": ref_iter + 1,
                                        **local_salvage,
                                    },
                                )
                term_admission = _reviewed_term_candidate_admission(
                    chunk.text, before_translation,
                    proposed_translation if edit_accepted else salvaged_translation,
                    chunk.metadata, reviewed_matches,
                )
                if not term_admission["accepted"]:
                    edit_accepted = False
                    salvaged_translation = before_translation
                    if local_salvage:
                        local_salvage["committed_count"] = 0
                    self.db.log_chunk_event(job_id, idx, "book_term_candidate_rejected", {
                        "stage": "refinement", **term_admission,
                    })
                if edit_accepted:
                    issue_decisions = _refinement_decisions_with_commit_state(
                        issue_decisions,
                        issue_details,
                        proposed_translation,
                        candidate_accepted=True,
                    )
                convergence_reason = ""
                translation = (
                    proposed_translation
                    if edit_accepted
                    else salvaged_translation
                    if (local_salvage or {}).get("committed_count")
                    else before_translation
                )
                readability_decisions = _readability_advisory_decision_summary(
                    issue_details,
                    issue_decisions,
                )
                if readability_decisions["promoted_count"]:
                    self.db.log_chunk_event(
                        job_id,
                        idx,
                        "readability_advisory_decisions",
                        {
                            "iteration": ref_iter + 1,
                            "authority": "source_aware_refiner",
                            **readability_decisions,
                        },
                    )
                if local_salvage and local_salvage.get("committed_count"):
                    pending_salvage = {
                        **local_salvage,
                        "issue_details": issue_details,
                        "issue_decisions": issue_decisions,
                        "proposed": proposed_translation,
                    }
                    pending_salvage_baseline = before_translation
                else:
                    pending_salvage = None
                    pending_salvage_baseline = ""
                baseline_was_quarantined = not current_integrity_accepted
                if edit_accepted or (local_salvage or {}).get("committed_count"):
                    current_integrity_accepted = True
                if baseline_was_quarantined and current_integrity_accepted:
                    self.db.log_chunk_event(
                        job_id,
                        idx,
                        "translation_baseline_repaired",
                        {
                            "stage": "refinement",
                            "iteration": ref_iter + 1,
                            "translation_chars": len(translation),
                        },
                    )
                translation_changed = (
                    _normalized_translation_version(translation)
                    != _normalized_translation_version(before_translation)
                )
                if translation_changed:
                    proposed_key = _normalized_translation_version(translation)
                    current_key = _normalized_translation_version(before_translation)
                    prior_keys = [
                        _normalized_translation_version(value)
                        for value in accepted_versions
                    ]
                    if proposed_key == current_key:
                        convergence_reason = "refinement_no_change"
                    elif proposed_key in prior_keys[:-1]:
                        convergence_reason = "refinement_oscillation"

                if (
                    edit_accepted
                    and translation_changed
                    and not baseline_was_quarantined
                    and not convergence_reason
                ):
                    pending_candidate = {
                        "baseline": before_translation,
                        "baseline_critique": critique_rep,
                        "proposed": translation,
                        "issue_details": issue_details,
                        "issue_decisions": issue_decisions,
                        "changed_spans": _changed_candidate_spans(
                            before_translation, translation
                        ),
                        "iteration": ref_iter + 1,
                    }
                elif not (local_salvage or {}).get("committed_count"):
                    pending_candidate = None

                self.db.save_issue_decisions(
                    job_id,
                    idx,
                    ref_iter + 1,
                    ref_iter,
                    issue_decisions,
                    candidate_accepted=edit_accepted,
                )
                if convergence_reason == "refinement_oscillation":
                    best_index, (translation, _) = max(
                        enumerate(evaluated_versions),
                        key=lambda item: (
                            -len(_actionable_structure_findings(
                                chunk.text, item[1][0]
                            )),
                            _critique_candidate_rank(item[1][1]),
                            item[0],
                        ),
                    )
                    current_integrity_accepted = True
                    last_accepted_translation = translation
                    self.db.log_chunk_event(
                        job_id,
                        idx,
                        "refinement_convergence_stopped",
                        {
                            "reason": convergence_reason,
                            "iteration": ref_iter + 1,
                            "selected_evaluated_version": best_index,
                            "candidate_count": len(accepted_versions) + 1,
                            "message": (
                                "A previously accepted translation reappeared; "
                                "the best integrity-passing evaluated version was retained."
                            ),
                        },
                    )
                elif (
                    translation_changed
                    and not convergence_reason
                    and current_integrity_accepted
                ):
                    accepted_versions.append(translation)
                    last_accepted_translation = translation

                self.db.update_chunk(job_id, idx, ChunkStatus.REFINED, translation)
                self.db.log_chunk_event(job_id, idx, "refinement_completed", {
                    "iteration": ref_iter + 1,
                    "accepted": bool(edit_accepted or (local_salvage or {}).get("committed_count")),
                    "baseline_target_hash": _candidate_text_hash(before_translation),
                    "candidate_target_hash": _candidate_text_hash(translation),
                    "retained_target_hash": _candidate_text_hash(translation),
                    "critique_average": critique_rep.average,
                    "critique_issue_count": len(critique_rep.issues),
                    "blocking_issue_count": len(_blocking_critique_issues(critique_rep)),
                    "decision": refinement.decision,
                    "rationale": _truncate_for_event(refinement.rationale, 1000),
                    "issue_decisions": issue_decisions,
                    "before_chars": before_chars,
                    "after_chars": len(translation),
                    "proposed_chars": len(proposed_translation),
                    "integrity_accepted": edit_accepted,
                    "candidate_integrity_accepted": edit_accepted,
                    "committed_edit_count": sum(
                        1 for decision in issue_decisions
                        if str(decision.get("commit_status", "")).startswith("committed")
                    ),
                    "commit_mode": (
                        "full_candidate" if edit_accepted
                        else "local_salvage"
                        if (local_salvage or {}).get("committed_count")
                        else "preserved"
                    ),
                    "local_salvage": local_salvage,
                    "integrity": integrity_payload,
                    "paragraphs_after": _paragraph_count(translation),
                    "convergence_reason": convergence_reason or None,
                })
                if convergence_reason:
                    self.db.log_chunk_event(
                        job_id,
                        idx,
                        "critique_needs_review",
                        {
                            "iteration": ref_iter + 1,
                            "critique_average": critique_rep.average,
                            "blocking_issue_count": len(
                                _blocking_critique_issues(critique_rep)
                            ),
                            "review_reason": convergence_reason,
                            "message": (
                                "Refinement stopped because another pass would "
                                "repeat or reverse an accepted edit."
                            ),
                        },
                    )
                    break
        else:
            self.db.log_chunk_event(job_id, idx, "critique_skipped", {"enabled": False})

        # Glossary Compliance
        if self.config.glossary.enable_compliance_check:
            report = compliance_checker.check(
                translation=translation,
                source_text=chunk.text,
                glossary_manager=glossary_manager,
                chunk_location=f"Chunk {idx}",
                entries=enforced_entries,
            )
            if reviewed_matches:
                from tarjomeh.glossary.book_review import check_reviewed_book_terms

                scoped_report, scoped_uncertain = check_reviewed_book_terms(
                    translation, chunk.text, chunk.metadata, reviewed_matches
                )
                report.violations.extend(scoped_report.violations)
                report.total_checked += scoped_report.total_checked
                if scoped_uncertain:
                    self.db.log_chunk_event(job_id, idx, "book_term_target_alignment_review", {
                        "review": scoped_uncertain,
                        "candidate_target_hash": _candidate_text_hash(translation),
                    })
            self.db.log_chunk_event(
                job_id,
                idx,
                "glossary_compliance_checked",
                _compliance_report_for_event(report),
            )
            if not report.compliant:
                enable_auto_correct = getattr(self.config.glossary, "enable_auto_correction", True)
                if enable_auto_correct:
                    attempts = 0
                    max_attempts = 2
                    correction_feedback = ""
                    while not report.compliant and attempts < max_attempts:
                        attempts += 1
                        violations_text = "\n".join(
                            f"- {v.chunk_location}: English: {v.term} -> expected Persian: {v.expected} (status: {v.status})"
                            for v in report.violations
                        )
                        allowed_originals_folded = {
                            value.casefold() for value in allowed_inline_originals
                        }
                        protected_originals = (
                            [
                                value
                                for value in protected_english_originals(
                                    chunk.text, translation
                                )
                                if value.casefold() in allowed_originals_folded
                            ]
                            if protect_inline_english else []
                        )
                        protected_originals_text = (
                            ", ".join(f"({value})" for value in protected_originals)
                            or "(none)"
                        )
                        correction_source = chunk.text
                        correction_translation = translation
                        correction_markers: list[str] = []
                        marked_source, source_markers = encode_paragraphs(
                            chunk.text
                        )
                        marked_translation, target_markers = encode_paragraphs(
                            translation
                        )
                        if len(source_markers) > 1 and source_markers == target_markers:
                            correction_source = marked_source
                            correction_translation = marked_translation
                            correction_markers = source_markers
                        correction_prompt = f"""\
The following translation violated the glossary compliance checks.

English Source:
{correction_source}

Current Translation:
{correction_translation}

Glossary violations found:
{violations_text}

Authorized first-occurrence English originals already present:
{protected_originals_text}

Do not add English parentheticals for any other term.

Please re-translate the text, ensuring that you use each required glossary term's
lexical rendering. Use standard Persian orthography and ZWNJ placement even if a
listed spacing variant is malformed; spacing-only equivalents remain compliant.
Preserve every protected English original above exactly once. Do not remove or relocate
those parentheticals while correcting glossary terminology. Preserve paragraph structure,
citations, numbers, names, and all text unrelated to the listed violations.
For a violation naming a paragraph, make its term correction only in that paragraph.
{correction_feedback}
Output ONLY the corrected Persian translation.
"""
                        correction_prompt += protocol_instruction(
                            correction_markers
                        )
                        before_correction = translation
                        try:
                            proposed_correction = self.llm_client.complete(
                                messages=[{"role": "user", "content": correction_prompt}],
                                system_prompt=sys_prompt,
                                _operation="glossary_auto_correction",
                            )
                        except _QUALITY_STAGE_ERRORS as exc:
                            self.db.log_chunk_event(
                                job_id,
                                idx,
                                "qa_unavailable",
                                _qa_provider_failure_payload(
                                    "glossary_auto_correction",
                                    "glossary_auto_correction",
                                    self.llm_client,
                                    exc,
                                ),
                            )
                            break
                        proposed_correction, orthography_edits = (
                            apply_safe_persian_orthography(proposed_correction)
                        )
                        correction_protocol_valid = True
                        correction_protocol_errors: list[str] = []
                        if correction_markers:
                            correction_protocol = decode_paragraphs(
                                proposed_correction, correction_markers, keep_marked_units=keep_marked_units,
                            )
                            correction_protocol_valid = correction_protocol.valid
                            correction_protocol_errors = correction_protocol.errors
                            self.db.log_chunk_event(
                                job_id, idx, "paragraph_protocol_checked", {
                                    "stage": "glossary_auto_correction",
                                    "attempt": attempts,
                                    "valid": correction_protocol.valid,
                                    "expected_markers": correction_markers,
                                    "errors": correction_protocol.errors,
                                },
                            )
                            if correction_protocol.valid:
                                proposed_correction = correction_protocol.text
                        if orthography_edits:
                            self.db.log_chunk_event(
                                job_id, idx, "persian_orthography_normalized", {
                                    "stage": "glossary_auto_correction",
                                    "attempt": attempts,
                                    "edits": orthography_edits,
                                    "edit_count": sum(
                                        int(edit.get("count", 0))
                                        for edit in orthography_edits
                                    ),
                                },
                            )
                        correction_changed = (
                            (proposed_correction or "").strip()
                            != (before_correction or "").strip()
                        )
                        correction_accepted = correction_protocol_valid
                        correction_integrity: dict[str, Any] | None = None
                        if not correction_protocol_valid:
                            correction_feedback = (
                                "The previous candidate changed paragraph labels: "
                                + ", ".join(correction_protocol_errors)
                                + ". Preserve every required label exactly."
                            )
                            self.db.log_chunk_event(
                                job_id, idx, "integrity_edit_rejected", {
                                    "stage": "glossary_paragraph_protocol",
                                    "accepted": False,
                                    "blocking_count": 1,
                                    "findings": [{
                                        "check_id": "paragraph_identity_changed",
                                        "severity": "blocking",
                                        "message": (
                                            "Glossary correction changed stable "
                                            "paragraph identity."
                                        ),
                                        "errors": correction_protocol_errors,
                                    }],
                                },
                            )
                        elif integrity_enabled:
                            correction_result = integrity_gate.evaluate(
                                chunk.text,
                                proposed_correction,
                                previous=(
                                    before_correction if before_correction == last_accepted_translation else ""
                                ),
                                stage="glossary_auto_correction",
                                protected_terms=protected_targets,
                                protect_inline_english=protect_inline_english,
                                allowed_inline_originals=allowed_inline_originals,
                                enforce_all_terms=True,
                            )
                            correction_integrity = correction_result.to_dict()
                            self.db.log_chunk_event(
                                job_id, idx, "integrity_check_completed",
                                correction_integrity,
                            )
                            correction_accepted = correction_result.accepted
                            if not correction_accepted:
                                self.db.log_chunk_event(
                                    job_id, idx, "integrity_edit_rejected",
                                    correction_integrity,
                                )
                                blocking_checks = [
                                    finding.get("check_id", "")
                                    for finding in correction_integrity.get("findings", [])
                                    if finding.get("severity") == "blocking"
                                ]
                                correction_feedback = (
                                    "The previous correction candidate was rejected by "
                                    "deterministic integrity checks: "
                                    + ", ".join(blocking_checks)
                                    + ". Produce a minimally edited correction that "
                                      "retains all protected content."
                                )
                        if correction_accepted:
                            baseline_was_quarantined = (
                                last_accepted_translation is None
                            )
                            translation = proposed_correction
                            last_accepted_translation = translation
                            if baseline_was_quarantined:
                                self.db.log_chunk_event(
                                    job_id,
                                    idx,
                                    "translation_baseline_repaired",
                                    {
                                        "stage": "glossary_auto_correction",
                                        "attempt": attempts,
                                        "translation_chars": len(translation),
                                    },
                                )
                            report = compliance_checker.check(
                                translation=translation,
                                source_text=chunk.text,
                                glossary_manager=glossary_manager,
                                chunk_location=f"Chunk {idx}",
                                entries=enforced_entries,
                            )
                            if reviewed_matches:
                                scoped_report, scoped_uncertain = check_reviewed_book_terms(
                                    translation, chunk.text, chunk.metadata, reviewed_matches
                                )
                                report.violations.extend(scoped_report.violations)
                                report.total_checked += scoped_report.total_checked
                            if not report.compliant:
                                remaining_terms = "; ".join(
                                    f"{v.term} -> {v.expected}"
                                    for v in report.violations
                                )
                                no_change = (
                                    "The previous correction made no textual change. "
                                    if not correction_changed else ""
                                )
                                correction_feedback = (
                                    no_change
                                    + "The candidate passed integrity, but these exact "
                                      "glossary requirements remain unmet: "
                                    + remaining_terms
                                    + ". Make only the minimum necessary edits and include "
                                      "each expected Persian form exactly."
                                )
                        self.db.log_chunk_event(job_id, idx, "glossary_auto_correct_attempt", {
                            "attempt": attempts,
                            "translation_chars": len(translation),
                            "proposed_chars": len(proposed_correction or ""),
                            "changed": correction_changed,
                            "integrity_accepted": correction_accepted,
                            "integrity": correction_integrity,
                            **_compliance_report_for_event(report),
                        })

                if not report.compliant:
                    for v in report.violations:
                        warn_msg = f"Glossary violation: Term '{v.term}' expected '{v.expected}'"
                        logger.warning("%s in %s", warn_msg, v.chunk_location)
                        if lock:
                            with lock:
                                self.warnings.append(f"{v.chunk_location}: {warn_msg}")
                        else:
                            self.warnings.append(f"{v.chunk_location}: {warn_msg}")
                    review_payload = _compliance_report_for_event(report)
                    review_payload["message"] = (
                        "Mandatory glossary requirements remained unmet after "
                        "the configured compliance and correction checks."
                    )
                    self.db.log_chunk_event(
                        job_id,
                        idx,
                        "glossary_needs_review",
                        review_payload,
                    )
            self.db.log_chunk_event(
                job_id,
                idx,
                "glossary_compliance_final",
                _compliance_report_for_event(report),
            )
        else:
            self.db.log_chunk_event(job_id, idx, "glossary_compliance_skipped", {"enabled": False})

        if integrity_enabled:
            translation, identifier_repairs = _restore_source_bound_artifacts(
                chunk.text, translation,
                note_evidence=chunk.metadata.get("source_note_evidence_v1"),
            )
            if identifier_repairs["repair_count"]:
                self.db.log_chunk_event(
                    job_id, idx, "source_identifiers_restored", {
                        "stage": "final_translation",
                        **identifier_repairs,
                    },
                )
            final_integrity = integrity_gate.evaluate(
                chunk.text,
                translation,
                # Supplying `previous` is what lets the gate tell damage this
                # last step introduced from damage carried in from earlier. The
                # corruption and duplicate checks both baseline against it.
                previous=last_accepted_translation or "",
                stage="final_translation",
                protected_terms=protected_targets,
                protect_inline_english=protect_inline_english,
                allowed_inline_originals=allowed_inline_originals,
                enforce_all_terms=bool(self.config.glossary.enable_compliance_check),
            )
            final_integrity_payload = final_integrity.to_dict()
            self.db.log_chunk_event(
                job_id, idx, "integrity_check_completed", final_integrity_payload
            )
            if not final_integrity.accepted:
                self.db.log_chunk_event(
                    job_id, idx, "integrity_final_failed", final_integrity_payload
                )
                # Rejection now restores the last text that passed a gate,
                # instead of returning the rejected text. Previously the final
                # gate could only log, so damage introduced after the last
                # accepted version was still what shipped.
                restored = (last_accepted_translation or "").strip()
                restored_is_valid = False
                if restored and restored != (translation or "").strip():
                    restored_integrity = integrity_gate.evaluate(
                        chunk.text,
                        restored,
                        stage="final_translation_restored",
                        protected_terms=protected_targets,
                        protect_inline_english=protect_inline_english,
                        allowed_inline_originals=allowed_inline_originals,
                        enforce_all_terms=bool(
                            self.config.glossary.enable_compliance_check
                        ),
                    )
                    self.db.log_chunk_event(
                        job_id,
                        idx,
                        "integrity_check_completed",
                        restored_integrity.to_dict(),
                    )
                    restored_is_valid = restored_integrity.accepted
                    if restored_is_valid:
                        self.db.log_chunk_event(
                            job_id, idx, "integrity_final_restored", {
                                "restored_from": "last_accepted_translation",
                                "rejected_chars": len(translation or ""),
                                "restored_chars": len(restored),
                            },
                        )
                        translation = restored
                _ensure_chunk_review_reason(self.db, job_id, idx)
                if not restored_is_valid:
                    raise ValueError(
                        "No integrity-valid translation remained after bounded "
                        "critique, refinement, and glossary repair."
                    )
            else:
                last_accepted_translation = translation

        if protect_inline_english:
            grounded_categories = _accepted_grounded_inline_originals(
                chunk.text, translation
            )
            if _is_front_matter(chunk):
                grounded_categories = {
                    source: category
                    for source, category in grounded_categories.items()
                    if category in {"person", "publication", "legal_instrument"}
                }
            for source, category in grounded_categories.items():
                if source.casefold() not in {
                    value.casefold() for value in source_entity_candidates
                }:
                    source_entity_candidates.append(source)
                source_entity_categories[source] = category

        # Canonicalize the accepted text before measuring required-anchor
        # coverage. This pass may remove an unauthorized parenthetical, so an
        # earlier coverage result would describe text that never reaches memory
        # or export.
        inline_reconciliation = {
            "stage": "pre_memory_inline_reconciliation",
            "valid": True,
            "changed": False,
            "reason": "policy_disabled",
        }
        if protect_inline_english:
            if lock:
                with lock:
                    translation, inline_reconciliation = (
                        _canonicalize_chunk_inline_originals(
                            memory_manager, chunk, translation
                        )
                    )
            else:
                translation, inline_reconciliation = (
                    _canonicalize_chunk_inline_originals(
                        memory_manager, chunk, translation
                    )
                )
        self.db.log_chunk_event(
            job_id,
            idx,
            "memory_export_consistency",
            inline_reconciliation,
        )

        entity_coverage: dict[str, Any] = {
            "candidate_count": len(source_entity_candidates),
            "observed_count": 0,
            "observed": [],
            "missing": [],
            "policy_enabled": protect_inline_english,
        }
        if protect_inline_english and source_entity_candidates:
            if lock:
                with lock:
                    entity_coverage.update(_reconcile_current_entity_anchors(
                        memory_manager,
                        source_entity_candidates,
                        translation,
                        source_entity_categories,
                        chunk.text,
                    ))
            else:
                entity_coverage.update(_reconcile_current_entity_anchors(
                    memory_manager,
                    source_entity_candidates,
                    translation,
                    source_entity_categories,
                    chunk.text,
                ))
        missing_required_anchors = [
            source for source in required_entity_candidates
            if not has_exact_observed_anchor(translation, source)
        ]
        anchor_repair_event: dict[str, Any] = {
            "attempted": False,
            "accepted": False,
            "missing": missing_required_anchors,
            "policy": "exact_parenthetical_insertions_only",
        }
        if protect_inline_english and missing_required_anchors:
            anchor_repair_event["attempted"] = True
            try:
                self.llm_client.limit_next_call_attempts(2)
                anchor_candidate = self.llm_client.complete(
                    messages=[{
                        "role": "user",
                        "content": _required_anchor_repair_prompt(
                            chunk.text,
                            translation,
                            missing_required_anchors,
                        ),
                    }],
                    system_prompt=sys_prompt,
                    _operation="translation_entity_anchor_repair",
                    _recovery_source_text=chunk.text,
                ).strip()
                insertion_only = _anchor_only_repair_is_valid(
                    translation,
                    anchor_candidate,
                    missing_required_anchors,
                    source_entity_categories,
                )
                anchor_integrity = integrity_gate.evaluate(
                    chunk.text,
                    anchor_candidate,
                    previous=translation,
                    stage="entity_anchor_repair",
                    protected_terms=protected_targets,
                    protect_inline_english=protect_inline_english,
                    allowed_inline_originals=allowed_inline_originals,
                    enforce_all_terms=bool(
                        self.config.glossary.enable_compliance_check
                    ),
                )
                self.db.log_chunk_event(
                    job_id,
                    idx,
                    "integrity_check_completed",
                    anchor_integrity.to_dict(),
                )
                anchor_repair_event.update({
                    "insertion_only": insertion_only,
                    "integrity_accepted": anchor_integrity.accepted,
                    "candidate_chars": len(anchor_candidate),
                })
                if insertion_only and anchor_integrity.accepted:
                    translation = anchor_candidate
                    last_accepted_translation = translation
                    anchor_repair_event["accepted"] = True
                    if lock:
                        with lock:
                            entity_coverage.update(
                                _reconcile_current_entity_anchors(
                                    memory_manager,
                                    source_entity_candidates,
                                    translation,
                                    source_entity_categories,
                                    chunk.text,
                                )
                            )
                    else:
                        entity_coverage.update(_reconcile_current_entity_anchors(
                            memory_manager,
                            source_entity_candidates,
                            translation,
                            source_entity_categories,
                            chunk.text,
                        ))
            except _QUALITY_STAGE_ERRORS as exc:
                anchor_repair_event.update({
                    "failure_type": type(exc).__name__,
                    "error": str(exc),
                })
            except Exception as exc:
                logger.exception("Entity-anchor repair failed for chunk %s", idx)
                anchor_repair_event.update({
                    "failure_type": type(exc).__name__,
                    "error": str(exc),
                })
        self.db.log_chunk_event(
            job_id, idx, "entity_anchor_repair", anchor_repair_event
        )
        if protect_inline_english:
            if lock:
                with lock:
                    memory_manager.proper_nouns.mark_introduced_from_translation(
                        chunk.text, translation
                    )
            else:
                memory_manager.proper_nouns.mark_introduced_from_translation(
                    chunk.text, translation
                )
        if protect_inline_english and entity_coverage.get("missing"):
            # The deterministic reconciliation above may have supplied an
            # established first-occurrence anchor that the model omitted. Judge
            # coverage from the canonical text that enters memory and export.
            entity_coverage["missing"] = [
                source
                for source in entity_coverage.get("missing", [])
                if not has_exact_observed_anchor(translation, str(source))
            ]
        entity_coverage["required_person_candidates"] = required_person_candidates
        entity_coverage["required_instrument_candidates"] = (
            required_instrument_candidates
        )
        entity_coverage["required_entity_candidates"] = required_entity_candidates
        missing_entities = entity_coverage.get("missing", [])
        if not isinstance(missing_entities, (list, tuple, set)):
            missing_entities = []
        entity_coverage["required_missing"] = [
            source for source in missing_entities
            if source in required_entity_candidates
        ]
        self.db.log_chunk_event(
            job_id, idx, "source_entity_coverage", entity_coverage
        )
        if protect_inline_english and entity_coverage.get("required_missing"):
            self.db.log_chunk_event(
                job_id,
                idx,
                "chunk_review_required",
                _explicit_chunk_review_payload(
                    "missing_first_occurrence_entity_original",
                    detail="source_entity_coverage",
                    missing=entity_coverage["required_missing"],
                    message=(
                        "One or more high-confidence current-source entities did "
                        "not produce an unambiguous Persian (English) anchor. The "
                        "translation was retained without guessing an insertion."
                    ),
                ),
            )

        language_candidate, safe_language_repair = (
            repair_source_grounded_paragraphs(
                chunk.text,
                translation,
                _paragraph_structural_roles(
                    chunk, len(split_paragraphs(translation))
                ),
                require_monotonic=False,
            )
        )
        language_candidate, source_bound_repairs = (
            _restore_source_bound_artifacts(
                chunk.text, language_candidate,
                note_evidence=chunk.metadata.get("source_note_evidence_v1"),
            )
        )
        safe_language_repair["source_bound_repairs"] = source_bound_repairs
        safe_language_repair["accepted"] = False
        if language_candidate != translation:
            language_integrity = integrity_gate.evaluate(
                chunk.text,
                language_candidate,
                previous=translation,
                stage="source_grounded_language_repair",
                protected_terms=protected_targets,
                protect_inline_english=protect_inline_english,
                allowed_inline_originals=allowed_inline_originals,
                enforce_all_terms=bool(
                    self.config.glossary.enable_compliance_check
                ),
            )
            self.db.log_chunk_event(
                job_id,
                idx,
                "integrity_check_completed",
                language_integrity.to_dict(),
            )
            safe_language_repair["integrity_accepted"] = (
                language_integrity.accepted
            )
            if language_integrity.accepted:
                translation = language_candidate
                last_accepted_translation = translation
                safe_language_repair["accepted"] = True
        self.db.log_chunk_event(
            job_id,
            idx,
            "source_grounded_language_repair",
            safe_language_repair,
        )

        # Audit deterministic source obligations before the one bounded final
        # repair. Findings are evidence for the existing source-aware repair,
        # never permission for a target-only rewrite.
        try:
            structure_payload = {
                "stage": "final_translation",
                **audit_payload(chunk.text, translation),
            }
        except Exception:
            logger.exception("Structure audit failed for chunk %s", idx)
            self.db.log_chunk_event(
                job_id, idx, "structure_audit_failed", {"stage": "final_translation"}
            )
            structure_payload = {"finding_count": 0, "classifications": []}
        self.db.log_chunk_event(
            job_id, idx, "structure_audit_pre_repair", structure_payload
        )
        objective_structure_findings = _actionable_structure_findings(
            chunk.text, translation
        )

        structural_roles = {
            str(role).casefold()
            for role in list(chunk.metadata.get("structural_roles", []) or [])
            if str(role).strip()
        }
        language_role = (
            next(iter(structural_roles))
            if len(structural_roles) == 1 and "body" not in structural_roles
            else "body"
        )
        source_applicable_originals = {
            source
            for source in memory_manager.proper_nouns.inline_eligible_nouns()
            if memory_manager.proper_nouns.applies_to_source(
                source, chunk.text
            )
        }
        allowed_language_originals = tuple(
            source_applicable_originals.union(source_entity_candidates)
        )
        language_anchor_context = {
            "scoped_book_originals": [item for item in reviewed_matches
                                     if item.get("original_policy")
                                     or item.get("legacy_original_review_version")],
            "authorized": {
                source: target
                for source, target in memory_manager.proper_nouns.inline_eligible_nouns().items()
                if source in source_applicable_originals
            },
            "aliases": {
                source: memory_manager.proper_nouns.aliases_for(source)
                for source in source_applicable_originals
            },
        }
        language_quality = audit_translation_language(
            chunk.text,
            translation,
            allowed_originals=allowed_language_originals,
            anchor_context=language_anchor_context,
            structural_role=language_role,
            chapter_title=chunk.chapter_title,
        )
        final_source_fidelity_findings = (
            _grounded_source_fidelity_issues(final_critique_rep)
            if final_critique_rep is not None else []
        )
        pre_repair_quality = _canonical_final_quality_record(
            self.db, job_id, idx
        )
        unresolved_source_ids = set(
            pre_repair_quality["unresolved_grounded_issue_ids"]
        )
        final_source_fidelity_findings = [
            finding for finding in final_source_fidelity_findings
            if not str(finding.get("issue_id", "")).strip()
            or str(finding.get("issue_id", "")).strip() in unresolved_source_ids
        ]
        final_objective_language_findings = (
            _grounded_objective_language_issues(final_critique_rep)
            if final_critique_rep is not None else []
        )
        final_objective_language_findings = [
            finding for finding in final_objective_language_findings
            if not str(finding.get("issue_id", "")).strip()
            or str(finding.get("issue_id", "")).strip() in unresolved_source_ids
        ]
        final_source_fidelity_findings.extend(
            _structure_findings_as_source_issues(objective_structure_findings)
        )
        repairable_language_finding = any(
            int(language_quality.get(key, 0) or 0)
            for key in (
                "mixed_script_count",
                "unexpected_latin_count",
                "repeated_word_count",
                "repeated_adjacent_span_count",
                "repeated_governed_span_count",
                "repeated_clause_count",
                "foreign_script_count",
                "markup_wrapper_count",
                "parenthesis_artifact_count",
                "detached_ezafe_count",
                "tatweel_separator_count",
                "unbalanced_explanatory_dash_count",
            )
        )
        targeted_language_repair: dict[str, Any] = {
            "attempted": False,
            "accepted_count": 0,
            "source_fidelity_finding_count": len(
                final_source_fidelity_findings
            ),
            "objective_language_finding_count": len(
                final_objective_language_findings
            ),
            "resolved_source_issue_ids": [],
            "resolved_objective_issue_ids": [],
            "paragraphs": [],
            "policy": (
                "one bounded paragraph-local target-only repair; unaffected "
                "paragraphs remain byte-identical and deterministic integrity "
                "must pass"
            ),
        }
        if (
            repairable_language_finding
            or final_source_fidelity_findings
            or final_objective_language_findings
        ):
            source_parts = split_paragraphs(chunk.text)
            target_parts = split_paragraphs(translation)
            targeted_language_repair["attempted"] = True
            targeted_language_repair["source_paragraphs"] = len(source_parts)
            targeted_language_repair["target_paragraphs"] = len(target_parts)
            if len(source_parts) == len(target_parts):
                final_paragraph_roles = _paragraph_structural_roles(
                    chunk, len(source_parts)
                )
                repaired_parts = list(target_parts)
                for paragraph_index, (source_part, target_part) in enumerate(
                    zip(source_parts, target_parts, strict=True)
                ):
                    paragraph_role = final_paragraph_roles[paragraph_index]
                    paragraph_source_findings: list[dict[str, Any]] = []
                    for finding in final_source_fidelity_findings:
                        segment = str(
                            finding.get("source_segment_id", "")
                        ).strip()
                        match = re.fullmatch(
                            r"p(?P<paragraph>\d+):s\d+",
                            segment,
                            re.IGNORECASE,
                        )
                        source_quote = str(
                            finding.get("source_quote", "")
                        ).strip()
                        if (
                            match
                            and int(match.group("paragraph")) - 1
                            == paragraph_index
                        ) or (
                            not match and source_quote and source_quote in source_part
                        ):
                            paragraph_source_findings.append(finding)
                    paragraph_objective_findings = [
                        finding
                        for finding in final_objective_language_findings
                        if (
                            str(finding.get("current_persian_quote", "")).strip()
                            and translation.count(
                                str(
                                    finding.get("current_persian_quote", "")
                                ).strip()
                            ) == 1
                            and str(
                                finding.get("current_persian_quote", "")
                            ).strip() in target_part
                        )
                    ]
                    paragraph_quality = audit_translation_language(
                        source_part,
                        target_part,
                        allowed_originals=allowed_language_originals,
                        anchor_context=language_anchor_context,
                        structural_role=paragraph_role,
                        chapter_title=chunk.chapter_title,
                    )
                    paragraph_repairable = any(
                        int(paragraph_quality.get(key, 0) or 0)
                        for key in (
                            "mixed_script_count",
                            "unexpected_latin_count",
                            "repeated_word_count",
                            "repeated_adjacent_span_count",
                            "repeated_governed_span_count",
                            "repeated_clause_count",
                            "foreign_script_count",
                            "markup_wrapper_count",
                            "parenthesis_artifact_count",
                            "detached_ezafe_count",
                            "tatweel_separator_count",
                            "unbalanced_explanatory_dash_count",
                        )
                    )
                    if (
                        not paragraph_repairable
                        and not paragraph_source_findings
                        and not paragraph_objective_findings
                    ):
                        continue
                    paragraph_event: dict[str, Any] = {
                        "paragraph_index": paragraph_index,
                        "accepted": False,
                        "source_issue_ids": [
                            str(item.get("issue_id", ""))
                            for item in paragraph_source_findings
                            if str(item.get("issue_id", ""))
                        ],
                        "objective_issue_ids": [
                            str(item.get("issue_id", ""))
                            for item in paragraph_objective_findings
                            if str(item.get("issue_id", ""))
                        ],
                    }
                    try:
                        self.llm_client.limit_next_call_attempts(1)
                        candidate_part = self.llm_client.complete(
                            messages=[{
                                "role": "user",
                                "content": _targeted_language_repair_prompt(
                                    source_part,
                                    target_part,
                                    paragraph_quality,
                                    structural_role=paragraph_role,
                                    source_fidelity_findings=(
                                        paragraph_source_findings
                                    ),
                                    objective_language_findings=(
                                        paragraph_objective_findings
                                    ),
                                ),
                            }],
                            system_prompt=sys_prompt,
                            _operation="translation_language_repair",
                            _recovery_source_text=source_part,
                        ).strip()
                        candidate_part, paragraph_source_repairs = (
                            _restore_source_bound_artifacts(
                                source_part, candidate_part
                            )
                        )
                        candidate_quality = audit_translation_language(
                            source_part,
                            candidate_part,
                            allowed_originals=allowed_language_originals,
                            anchor_context=language_anchor_context,
                            structural_role=paragraph_role,
                            chapter_title=chunk.chapter_title,
                        )
                        candidate_parts = list(repaired_parts)
                        candidate_parts[paragraph_index] = candidate_part
                        candidate_translation = "\n\n".join(candidate_parts)
                        candidate_integrity = integrity_gate.evaluate(
                            chunk.text,
                            candidate_translation,
                            previous="\n\n".join(repaired_parts),
                            stage="targeted_language_repair",
                            protected_terms=protected_targets,
                            protect_inline_english=protect_inline_english,
                            allowed_inline_originals=allowed_inline_originals,
                            enforce_all_terms=bool(
                                self.config.glossary.enable_compliance_check
                            ),
                        )
                        self.db.log_chunk_event(
                            job_id,
                            idx,
                            "integrity_check_completed",
                            candidate_integrity.to_dict(),
                        )
                        improved = _language_quality_strictly_improves(
                            paragraph_quality, candidate_quality
                        )
                        source_validation: dict[str, Any] = {
                            "attempted": False,
                            "accepted": not paragraph_source_findings,
                        }
                        source_improved = not paragraph_source_findings
                        objective_improved = not paragraph_objective_findings
                        validation_accepted = bool(
                            source_improved and objective_improved
                        )
                        if candidate_part != target_part:
                            structure_issue_count = sum(
                                bool(item.get("structure_classification"))
                                for item in paragraph_source_findings
                            )
                            candidate_structure_findings = (
                                _actionable_structure_findings(
                                    source_part, candidate_part
                                )
                            )
                            source_validation["attempted"] = True
                            validation_critique = self._run_async(
                                critique_tool.critique(
                                    source_part,
                                    candidate_part,
                                    terminology=terminology_ctx,
                                    review_context=qa_context,
                                )
                            )
                            remaining_source_findings = (
                                _grounded_source_fidelity_issues(
                                    validation_critique
                                )
                            )
                            remaining_objective_findings = (
                                _grounded_objective_language_issues(
                                    validation_critique
                                )
                            )
                            changed_spans = _changed_candidate_spans(
                                target_part, candidate_part
                            )
                            candidate_regressions = (
                                _candidate_regression_details(
                                    validation_critique,
                                    final_critique_rep,
                                    changed_spans,
                                )
                                if final_critique_rep is not None else []
                            )
                            source_improved = bool(
                                getattr(validation_critique, "valid", True)
                                and not _blocking_critique_issues(
                                    validation_critique
                                )
                                and (
                                    not paragraph_source_findings
                                    or len(remaining_source_findings)
                                    < len(paragraph_source_findings)
                                )
                                and float(
                                    getattr(validation_critique, "accuracy", 0.0)
                                    or 0.0
                                ) >= 8.0
                                and float(
                                    getattr(
                                        validation_critique, "terminology", 0.0
                                    ) or 0.0
                                ) >= 8.0
                                and (
                                    not paragraph_source_findings
                                    or not structure_issue_count
                                    or len(candidate_structure_findings)
                                    < structure_issue_count
                                )
                            )
                            objective_improved = bool(
                                not paragraph_objective_findings
                                or len(remaining_objective_findings)
                                < len(paragraph_objective_findings)
                            )
                            validation_accepted = bool(
                                source_improved
                                and objective_improved
                                and not candidate_regressions
                                and min(
                                    float(
                                        getattr(validation_critique, field, 0.0)
                                        or 0.0
                                    )
                                    for field in (
                                        "accuracy", "fluency",
                                        "terminology", "register",
                                    )
                                ) >= 8.0
                            )
                            source_validation.update({
                                "accepted": validation_accepted,
                                "before_issue_count": len(
                                    paragraph_source_findings
                                ),
                                "after_issue_count": len(
                                    remaining_source_findings
                                ),
                                "remaining_issue_ids": [
                                    str(item.get("issue_id", ""))
                                    for item in remaining_source_findings
                                    if str(item.get("issue_id", ""))
                                ],
                                "before_objective_issue_count": len(
                                    paragraph_objective_findings
                                ),
                                "after_objective_issue_count": len(
                                    remaining_objective_findings
                                ),
                                "remaining_objective_issue_ids": [
                                    str(item.get("issue_id", ""))
                                    for item in remaining_objective_findings
                                    if str(item.get("issue_id", ""))
                                ],
                                "candidate_regression_count": len(
                                    candidate_regressions
                                ),
                                "candidate_regressions": candidate_regressions,
                                "before_structure_issue_count": (
                                    structure_issue_count
                                ),
                                "after_structure_issue_count": len(
                                    candidate_structure_findings
                                ),
                                "critique": _critique_for_event(
                                    validation_critique,
                                    self.config.translation.critique_threshold,
                                    -1,
                                    candidate_text=candidate_part,
                                    candidate_stage="paragraph_repair_validation",
                                ),
                            })
                        paragraph_event.update({
                            "candidate_chars": len(candidate_part),
                            "integrity_accepted": candidate_integrity.accepted,
                            "strictly_improved": improved,
                            "source_fidelity_improved": source_improved,
                            "objective_language_improved": objective_improved,
                            "strict_validation_accepted": validation_accepted,
                            "source_validation": source_validation,
                            "local_edit": _language_repair_is_local(
                                target_part,
                                candidate_part,
                                structural_role=paragraph_role,
                            ),
                            "source_bound_repairs": paragraph_source_repairs,
                        })
                        full_candidate_parts = list(repaired_parts)
                        full_candidate_parts[paragraph_index] = candidate_part
                        term_admission = _reviewed_term_candidate_admission(
                            chunk.text, "\n\n".join(repaired_parts),
                            "\n\n".join(full_candidate_parts), chunk.metadata, reviewed_matches,
                        )
                        paragraph_event["book_term_admission"] = term_admission
                        if (
                            candidate_part
                            and len(split_paragraphs(candidate_part)) == 1
                            and candidate_integrity.accepted
                            and term_admission["accepted"]
                            and (
                                validation_accepted
                                and _language_quality_does_not_regress(
                                    paragraph_quality, candidate_quality
                                )
                                if (
                                    paragraph_source_findings
                                    or paragraph_objective_findings
                                )
                                else improved
                            )
                            and paragraph_event["local_edit"]
                        ):
                            repaired_parts[paragraph_index] = candidate_part
                            paragraph_event["accepted"] = True
                            targeted_language_repair["accepted_count"] += 1
                            targeted_language_repair[
                                "resolved_source_issue_ids"
                            ].extend(paragraph_event["source_issue_ids"])
                            targeted_language_repair[
                                "resolved_objective_issue_ids"
                            ].extend(paragraph_event["objective_issue_ids"])
                    except _QUALITY_STAGE_ERRORS as exc:
                        paragraph_event.update({
                            "failure_type": type(exc).__name__,
                            "error": str(exc),
                        })
                    except Exception as exc:
                        logger.exception(
                            "Targeted language repair failed for chunk %s paragraph %s",
                            idx,
                            paragraph_index,
                        )
                        paragraph_event.update({
                            "failure_type": type(exc).__name__,
                            "error": str(exc),
                        })
                    targeted_language_repair["paragraphs"].append(paragraph_event)
                if targeted_language_repair["accepted_count"]:
                    translation = "\n\n".join(repaired_parts)
                    last_accepted_translation = translation
                    language_quality = audit_translation_language(
                        chunk.text,
                        translation,
                        allowed_originals=allowed_language_originals,
                        anchor_context=language_anchor_context,
                        structural_role=language_role,
                        chapter_title=chunk.chapter_title,
                    )
            else:
                targeted_language_repair["reason"] = "paragraph_count_mismatch"
        targeted_language_repair["resolved_source_issue_ids"] = list(
            dict.fromkeys(targeted_language_repair["resolved_source_issue_ids"])
        )
        targeted_language_repair["resolved_objective_issue_ids"] = list(
            dict.fromkeys(
                targeted_language_repair["resolved_objective_issue_ids"]
            )
        )
        self.db.log_chunk_event(
            job_id,
            idx,
            "targeted_language_repair",
            targeted_language_repair,
        )
        translation, final_source_bound_repairs = (
            _restore_source_bound_artifacts(
                chunk.text, translation,
                note_evidence=chunk.metadata.get("source_note_evidence_v1"),
            )
        )
        self.db.log_chunk_event(
            job_id,
            idx,
            "source_bound_artifact_recovery",
            {
                "stage": "final_canonical_admission",
                **final_source_bound_repairs,
            },
        )
        if integrity_enabled:
            final_canonical_integrity = integrity_gate.evaluate(
                chunk.text,
                translation,
                stage="final_canonical_admission",
                protected_terms=protected_targets,
                protect_inline_english=protect_inline_english,
                allowed_inline_originals=allowed_inline_originals,
                enforce_all_terms=bool(
                    self.config.glossary.enable_compliance_check
                ),
            )
            self.db.log_chunk_event(
                job_id,
                idx,
                "integrity_check_completed",
                final_canonical_integrity.to_dict(),
            )
            if not final_canonical_integrity.accepted:
                self.db.log_chunk_event(
                    job_id,
                    idx,
                    "integrity_final_failed",
                    final_canonical_integrity.to_dict(),
                )
                raise ValueError(
                    "Final canonical translation failed deterministic integrity "
                    "after source-confirmed artifact recovery."
                )
        try:
            final_structure_payload = {
                "stage": "final_translation_after_bounded_repair",
                **audit_payload(chunk.text, translation),
            }
        except Exception:
            logger.exception("Final structure audit failed for chunk %s", idx)
            self.db.log_chunk_event(
                job_id,
                idx,
                "structure_audit_failed",
                {"stage": "final_translation_after_bounded_repair"},
            )
            final_structure_payload = {
                "stage": "final_translation_after_bounded_repair",
                "finding_count": 0,
                "classifications": [],
                "findings": [],
                "audit_available": False,
            }
        self.db.log_chunk_event(
            job_id, idx, "structure_audit", final_structure_payload
        )
        final_actionable_structure = _actionable_structure_findings(
            chunk.text, translation
        )
        blocking_structure = _blocking_structure_findings(
            final_actionable_structure
        )
        review_structure = [
            finding for finding in final_actionable_structure
            if finding not in blocking_structure
        ]
        if review_structure:
            self.db.log_chunk_event(
                job_id,
                idx,
                "language_quality_review",
                {
                    "stage": "final_source_structure_admission",
                    "review_reason": "uncertain_source_structure_evidence",
                    "finding_count": len(review_structure),
                    "findings": review_structure,
                    "message": (
                        "Potential structure drift lacked exact typed evidence. "
                        "The best integrity-valid translation was retained for "
                        "human review without stopping later chunks."
                    ),
                },
            )
        if blocking_structure:
            _ensure_chunk_review_reason(self.db, job_id, idx)
            unresolved_structure = {
                str(finding.get("classification", ""))
                for finding in blocking_structure
                if str(finding.get("classification", ""))
            }
            failure_payload = {
                "stage": "final_source_structure_admission",
                "accepted": False,
                "blocking_count": len(
                    blocking_structure
                ),
                "classifications": sorted(unresolved_structure),
                "findings": blocking_structure,
                "message": (
                    "Explicit source structure remained inaccurate after the "
                    "bounded source-aware repair; memory and complete export were "
                    "not committed."
                ),
            }
            recovery_entry = _persist_source_obligation_candidate(
                self.db,
                job_id,
                idx,
                chunk.text,
                translation,
                blocking_structure,
                fresh_generation_count=fresh_generation_count,
            )
            failure_payload["recovery_candidate_sha256"] = recovery_entry[
                "candidate_sha256"
            ]
            failure_payload["recovery_failure_count"] = recovery_entry[
                "failure_count"
            ]
            self.db.log_chunk_event(
                job_id, idx, "integrity_final_failed", failure_payload
            )
            raise SourceStructureAdmissionError(failure_payload["message"])

        # Canonical typography and source-bound restoration can change the
        # exact string after the ordinary critique loop. Make that operation
        # idempotent here so the final quality authority is always attached to
        # the same text later committed by the caller.
        precanonical_translation = translation
        translation = self._canonicalize_final_translation(
            job_id, idx, chunk, translation
        )
        # Paragraph identity is part of the exact candidate. Final quality,
        # memory, DB continuity, and export must all see this same string.
        translation, final_paragraph_identity = (
            _canonical_chunk_paragraph_identity(chunk, translation)
        )
        if final_paragraph_identity["reconstructed"]:
            _record_reconstructed_paragraph_identity_review(
                self.db,
                job_id,
                idx,
                final_paragraph_identity,
            )
        canonical_candidate_hash = _candidate_text_hash(translation)
        current_events = self.db.get_chunk_events(job_id, idx)
        last_start = 0
        for event_index, event in enumerate(current_events):
            if event.get("event_type") == "chunk_started":
                last_start = event_index
        matching_final_critique = next(
            (
                event.get("payload", {}) or {}
                for event in reversed(current_events[last_start:])
                if event.get("event_type") == "critique_completed"
                and str(
                    (event.get("payload", {}) or {}).get(
                        "candidate_target_hash", ""
                    )
                ) == canonical_candidate_hash
            ),
            None,
        )
        latest_candidate_critique = next(
            (
                event.get("payload", {}) or {}
                for event in reversed(current_events[last_start:])
                if event.get("event_type") == "critique_completed"
            ),
            None,
        )
        if (
            self.config.translation.enable_critique
            and matching_final_critique is None
            and latest_candidate_critique
            and str(
                latest_candidate_critique.get("candidate_target_hash", "")
            ) == _candidate_text_hash(precanonical_translation)
            and _critique_survives_canonicalization(
                precanonical_translation, translation
            )
        ):
            matching_final_critique = _rebind_canonical_critique(
                latest_candidate_critique, chunk.text, precanonical_translation, translation,
            )
            matching_final_critique.update({
                "iteration": -1,
                "candidate_target_hash": canonical_candidate_hash,
                "candidate_stage": "final_retained_candidate_validation",
                "stage": "final_retained_candidate_validation",
                "evidence_origin": "lexically_identical_canonical_rebind",
                "rebound_from_candidate_target_hash": str(
                    latest_candidate_critique.get("candidate_target_hash", "")
                ),
                "lexical_order_preserved": True,
            })
            self.db.log_chunk_event(
                job_id,
                idx,
                "critique_completed",
                matching_final_critique,
            )
            if matching_final_critique.get("canonical_quote_unmatched_issue_ids"):
                self.db.log_chunk_event(job_id, idx, "critique_needs_review", {
                    "reason": "quote_unmatched_after_canonicalization",
                    "issue_ids": matching_final_critique["canonical_quote_unmatched_issue_ids"],
                    "disposition": "unresolved_not_actionable_without_exact_quote",
                })
        if (
            self.config.translation.enable_critique
            and matching_final_critique is None
        ):
            try:
                final_critique_rep = self._run_async(
                    critique_tool.critique(
                        chunk.text,
                        translation,
                        terminology=terminology_ctx,
                        review_context=qa_context,
                    )
                )
                if getattr(final_critique_rep, "valid", True):
                    _filter_critique_policy_conflicts(
                        final_critique_rep,
                        chunk.text,
                        allowed_inline_originals,
                    )
                    _filter_critique_glossary_conflicts(
                        final_critique_rep,
                        enforced_entries,
                        include_auto=enforce_auto_terms,
                    )
                exact_event = _critique_for_event(
                    final_critique_rep,
                    threshold,
                    -1,
                    candidate_text=translation,
                    candidate_stage="final_retained_candidate_validation",
                )
                exact_event["stage"] = "final_retained_candidate_validation"
                self.db.log_chunk_event(
                    job_id, idx, "critique_completed", exact_event
                )
                if getattr(final_critique_rep, "valid", True):
                    self.db.save_qa_issues(
                        job_id,
                        idx,
                        -1,
                        list(
                            getattr(final_critique_rep, "issue_details", [])
                            or []
                        ),
                    )
                final_repair_accepted = False
                final_repair_actionable = [
                    *list(_grounded_source_fidelity_issues(final_critique_rep)),
                    *list(_grounded_objective_language_issues(final_critique_rep)),
                ]
                actionable_ids = {
                    str(item.get("issue_id", "")).strip()
                    for item in final_repair_actionable
                    if str(item.get("issue_id", "")).strip()
                }
                if (
                    getattr(final_critique_rep, "valid", True)
                    and _critique_requires_refinement(
                        final_critique_rep, threshold
                    )
                    and actionable_ids
                ):
                    final_repair_event: dict[str, Any] = {
                        "attempted": True,
                        "accepted": False,
                        "actionable_issue_ids": sorted(actionable_ids),
                        "policy": (
                            "one conditional exact-candidate pass; only independent "
                            "local edits may survive and every final gate is rerun"
                        ),
                    }
                    final_repair_newly_observed: list[dict[str, Any]] = []
                    final_repair_regressions: list[dict[str, Any]] = []
                    try:
                        _annotate_reviewed_term_conflicts(
                            final_critique_rep, chunk.text, translation, reviewed_matches
                        )
                        final_refinement = self._run_async(
                            refiner_tool.refine_with_decision(
                                chunk.text,
                                translation,
                                final_critique_rep,
                                terminology=terminology_ctx,
                                review_context=qa_context + note_guidance,
                            )
                        )
                        final_repair_event.update({
                            "refiner_valid": bool(
                                getattr(final_refinement, "valid", True)
                            ),
                            "refiner_attempts": int(
                                getattr(final_refinement, "attempts", 1) or 1
                            ),
                        })
                        if getattr(final_refinement, "valid", True):
                            scoped_decisions = [
                                decision
                                for decision in list(
                                    getattr(
                                        final_refinement,
                                        "issue_decisions",
                                        [],
                                    ) or []
                                )
                                if str(decision.get("issue_id", "")).strip()
                                in actionable_ids
                            ]
                            repaired_candidate, repaired_decisions, salvage = (
                                _salvage_local_refinement_edits(
                                    source=chunk.text,
                                    previous=translation,
                                    proposed=final_refinement.translation,
                                    source_metadata=chunk.metadata,
                                    reviewed_matches=reviewed_matches,
                                    issue_details=final_repair_actionable,
                                    issue_decisions=scoped_decisions,
                                    integrity_gate=integrity_gate,
                                    protected_terms=protected_targets,
                                    protect_inline_english=protect_inline_english,
                                    allowed_inline_originals=allowed_inline_originals,
                                )
                            )
                            final_repair_event.update({
                                "decisions": repaired_decisions,
                                "salvage": salvage,
                            })
                            if repaired_candidate != translation:
                                repaired_candidate = (
                                    self._canonicalize_final_translation(
                                        job_id, idx, chunk, repaired_candidate
                                    )
                                )
                                repaired_candidate, repaired_identity = (
                                    _canonical_chunk_paragraph_identity(
                                        chunk, repaired_candidate
                                    )
                                )
                                repaired_integrity = integrity_gate.evaluate(
                                    chunk.text,
                                    repaired_candidate,
                                    previous=translation,
                                    stage="exact_final_quality_repair",
                                    protected_terms=protected_targets,
                                    protect_inline_english=protect_inline_english,
                                    allowed_inline_originals=allowed_inline_originals,
                                    enforce_all_terms=bool(
                                        self.config.glossary.enable_compliance_check
                                    ),
                                )
                                repaired_structure = _actionable_structure_findings(
                                    chunk.text, repaired_candidate
                                )
                                term_admission = _reviewed_term_candidate_admission(
                                    chunk.text, translation, repaired_candidate,
                                    chunk.metadata, reviewed_matches,
                                )
                                final_repair_event["book_term_admission"] = term_admission
                                repaired_review = self._run_async(
                                    critique_tool.critique(
                                        chunk.text,
                                        repaired_candidate,
                                        terminology=terminology_ctx,
                                        review_context=qa_context,
                                    )
                                )
                                if getattr(repaired_review, "valid", True):
                                    _filter_critique_policy_conflicts(
                                        repaired_review,
                                        chunk.text,
                                        allowed_inline_originals,
                                    )
                                    _filter_critique_glossary_conflicts(
                                        repaired_review,
                                        enforced_entries,
                                        include_auto=enforce_auto_terms,
                                    )
                                repaired_actionable = [
                                    *_grounded_source_fidelity_issues(
                                        repaired_review
                                    ),
                                    *_grounded_objective_language_issues(
                                        repaired_review
                                    ),
                                ]
                                newly_observed_unchanged: list[dict[str, Any]] = []
                                regressions = _candidate_regression_details(
                                    repaired_review,
                                    final_critique_rep,
                                    _changed_candidate_spans(
                                        translation, repaired_candidate
                                    ),
                                    source_text=chunk.text,
                                    previous_text=translation,
                                    candidate_text=repaired_candidate,
                                    newly_observed_unchanged=(
                                        newly_observed_unchanged
                                    ),
                                )
                                final_repair_newly_observed = (
                                    newly_observed_unchanged
                                )
                                final_repair_regressions = regressions
                                veto_ids = {str(item.get("issue_id", ""))
                                            for item in repaired_decisions
                                            if item.get("decision") == "rejected"}
                                remaining_actionable, count_carried, count_vetoed, count_report = (
                                    _classify_candidate_quality_change(
                                        final_repair_actionable, repaired_actionable,
                                        source_text=chunk.text,
                                        previous_text=translation,
                                        candidate_text=repaired_candidate,
                                        r109_unchanged=newly_observed_unchanged,
                                        before_blocking_issues=_blocking_issue_details(final_critique_rep),
                                        after_blocking_issues=_blocking_issue_details(repaired_review),
                                        vetoed_issues=[
                                            *_same_candidate_refiner_vetoes(
                                                self.db, job_id, idx, translation
                                            ),
                                            *(
                                                item
                                                for item in final_repair_actionable
                                                if str(item.get("issue_id", "")) in veto_ids
                                            ),
                                        ],
                                    )
                                )
                                newly_observed_unchanged = list({
                                    _quality_issue_fingerprint(item): item
                                    for item in [*newly_observed_unchanged, *count_carried]
                                }.values())
                                final_repair_newly_observed = newly_observed_unchanged
                                old_blocking = {
                                    str(
                                        detail.get("formatted")
                                        or detail.get("issue_id") or detail
                                    )
                                    for detail in [*newly_observed_unchanged, *count_vetoed]
                                }
                                repaired_scores = [
                                    float(
                                        getattr(repaired_review, name, 0.0)
                                        or 0.0
                                    )
                                    for name in (
                                        "accuracy", "fluency",
                                        "terminology", "register",
                                    )
                                ]
                                final_repair_accepted = bool(
                                    repaired_integrity.accepted
                                    and term_admission["accepted"]
                                    and not repaired_structure
                                    and not repaired_identity.get("reconstructed")
                                    and getattr(repaired_review, "valid", True)
                                    and set(_blocking_critique_issues(
                                        repaired_review
                                    )) <= old_blocking
                                    and count_report["after_actionable_count"]
                                    < count_report["before_actionable_count"]
                                    and not regressions
                                    and min(repaired_scores, default=0.0) >= 8.0
                                )
                                repaired_event = _critique_for_event(
                                    repaired_review,
                                    threshold,
                                    -2,
                                    candidate_text=repaired_candidate,
                                    candidate_stage=(
                                        "exact_final_quality_repair_validation"
                                    ),
                                )
                                repaired_event["stage"] = (
                                    "exact_final_quality_repair_validation"
                                )
                                final_repair_event.update(
                                    {
                                        "accepted": final_repair_accepted,
                                        "integrity": repaired_integrity.to_dict(),
                                        "structure_findings": repaired_structure,
                                        "paragraph_identity": repaired_identity,
                                        **count_report,
                                        "newly_observed_unchanged_issues": (
                                            newly_observed_unchanged
                                        ),
                                        "regressions": regressions,
                                        "candidate_target_hash": _candidate_text_hash(
                                            repaired_candidate
                                        ),
                                    }
                                )
                                if final_repair_accepted:
                                    self.db.log_chunk_event(
                                        job_id,
                                        idx,
                                        "critique_completed",
                                        repaired_event,
                                    )
                                    translation = repaired_candidate
                                    language_quality = audit_translation_language(
                                        chunk.text,
                                        translation,
                                        allowed_originals=allowed_language_originals,
                                        anchor_context=language_anchor_context,
                                        structural_role=language_role,
                                        chapter_title=chunk.chapter_title,
                                    )
                                    final_source_fidelity_findings = (
                                        _grounded_source_fidelity_issues(
                                            repaired_review
                                        )
                                    )
                                    final_objective_language_findings = (
                                        _grounded_objective_language_issues(
                                            repaired_review
                                        )
                                    )
                                    canonical_candidate_hash = (
                                        _candidate_text_hash(translation)
                                    )
                                    final_critique_rep = repaired_review
                                    self.db.save_qa_issues(
                                        job_id,
                                        idx,
                                        -2,
                                        list(
                                            getattr(
                                                repaired_review,
                                                "issue_details",
                                                [],
                                            ) or []
                                        ),
                                    )
                    except _QUALITY_STAGE_ERRORS as exc:
                        final_repair_event.update({
                            "failure_type": type(exc).__name__,
                            "error": str(exc),
                        })
                    if final_repair_event.get("refiner_valid"):
                        decisions = final_repair_event.get("decisions", [])
                        if not final_repair_accepted:
                            for decision in decisions:
                                if decision.get("decision") != "rejected":
                                    decision["commit_status"] = "not_committed_final_admission"
                        self.db.log_chunk_event(job_id, idx, "refinement_completed", {
                            "stage": "exact_final_quality_repair", "valid": True,
                            "candidate_target_hash": _candidate_text_hash(translation),
                            "issue_decisions": [
                                decision for decision in decisions
                                if decision.get("decision") == "rejected"
                            ],
                        })
                    self.db.log_chunk_event(
                        job_id,
                        idx,
                        "exact_final_quality_repair",
                        final_repair_event,
                    )
                    for detail in final_repair_newly_observed:
                        self.db.log_chunk_event(
                            job_id, idx, "newly_observed_unchanged_issue",
                            {
                                "issue": detail,
                                "stage": "exact_final_quality_repair",
                                "disposition": "review_without_vetoing_independent_edit",
                            },
                        )
                    for detail in final_repair_regressions:
                        self.db.log_chunk_event(
                            job_id, idx, "candidate_attribution_uncertain",
                            {
                                "issue": detail,
                                "stage": "exact_final_quality_repair",
                                "edit_blocked": True,
                            },
                        )
            except _QUALITY_STAGE_ERRORS as exc:
                failure = _qa_provider_failure_payload(
                    "critic",
                    "final_retained_candidate_validation",
                    critic_client,
                    exc,
                )
                failure["candidate_target_hash"] = canonical_candidate_hash
                self.db.log_chunk_event(job_id, idx, "qa_unavailable", failure)
                self.db.log_chunk_event(
                    job_id,
                    idx,
                    "critique_needs_review",
                    _explicit_chunk_review_payload(
                        "final_retained_candidate_review_unavailable",
                        detail="candidate_hash_matched_final_critique",
                    ),
                )
        translation = self._extra_final_quality_repair(
            job_id, chunk, translation, critique_tool=critique_tool,
            refiner_tool=refiner_tool, integrity_gate=integrity_gate,
            terminology=terminology_ctx, review_context=qa_context,
            enforced_entries=enforced_entries, enforce_auto=enforce_auto_terms,
            protected_terms=protected_targets, protect_inline_english=protect_inline_english,
            allowed_inline_originals=allowed_inline_originals,
            reviewed_matches=reviewed_matches,
            threshold=self.config.translation.critique_threshold,
        )
        language_quality = audit_translation_language(
            chunk.text, translation, allowed_originals=allowed_language_originals,
            anchor_context=language_anchor_context,
            structural_role=language_role, chapter_title=chunk.chapter_title,
        )
        canonical_candidate_hash = _candidate_text_hash(translation)
        final_after_repair = _canonical_final_quality_record(self.db, job_id, idx, translation)
        if final_after_repair["unresolved_grounded_issue_ids"]:
            self.db.log_chunk_event(job_id, idx, "critique_needs_review", {
                **_explicit_chunk_review_payload(
                    "final_retained_candidate_quality",
                    detail="candidate_hash_matched_final_critique",
                ),
                "candidate_target_hash": canonical_candidate_hash,
                "unresolved_issue_ids": final_after_repair["unresolved_grounded_issue_ids"],
            })
        if reviewed_matches:
            from tarjomeh.glossary.book_review import check_reviewed_book_terms

            final_book_terms, final_book_uncertain = check_reviewed_book_terms(
                translation, chunk.text, chunk.metadata, reviewed_matches
            )
            self.db.log_chunk_event(job_id, idx, "book_term_final_compliance", {
                **_compliance_report_for_event(final_book_terms),
                "review": final_book_uncertain,
                "candidate_target_hash": _candidate_text_hash(translation),
            })
            if final_book_terms.violations or final_book_uncertain:
                self.db.log_chunk_event(job_id, idx, "glossary_needs_review", {
                    "review_reason": "approved_book_term_final_unresolved",
                    "violations": [vars(item) for item in final_book_terms.violations],
                    "review": final_book_uncertain,
                    "candidate_target_hash": _candidate_text_hash(translation),
                })
        if book_recommendations:
            from tarjomeh.glossary.book_recommendations import recommendation_presence

            identity_text, advice_identity = _canonical_chunk_paragraph_identity(chunk, translation)
            if identity_text != translation:
                advice_identity = {}
            self.db.log_chunk_event(job_id, idx, "book_term_recommendation_presence", {
                **recommendation_presence(
                    chunk.text, translation, chunk.metadata, book_recommendations, advice_identity,
                ),
                "candidate_target_hash": _candidate_text_hash(translation),
            })
        self.db.log_chunk_event(
            job_id,
            idx,
            "candidate_portfolio_selected",
            {
                "policy_version": 1,
                "selection_basis": (
                    "source_fidelity_then_objective_persian_then_quality"
                ),
                "evaluated_version_count": len(evaluated_versions),
                "canonical_target_hash": hashlib.sha256(
                    translation.encode("utf-8")
                ).hexdigest(),
                "pre_repair_source_issue_count": len(
                    final_source_fidelity_findings
                ),
                "pre_repair_objective_issue_count": len(
                    final_objective_language_findings
                ),
                "targeted_repair_attempted": bool(
                    targeted_language_repair.get("attempted")
                ),
                "targeted_repair_accepted_count": int(
                    targeted_language_repair.get("accepted_count", 0) or 0
                ),
                "final_structure_issue_count": len(final_actionable_structure),
                "final_blocking_structure_issue_count": 0,
            },
        )
        self.db.log_chunk_event(
            job_id, idx, "language_quality_checked", language_quality
        )
        if language_quality["review_required"]:
            self.db.log_chunk_event(
                job_id,
                idx,
                "language_quality_review",
                {
                    **language_quality,
                    "candidate_target_hash": _candidate_text_hash(translation),
                    "review_reason": "objective_final_language_artifact",
                    "message": (
                        "Objective language artifacts remained after deterministic "
                        "and bounded local repair. The text was retained for review "
                        "and was not admitted to trusted retrieval or style memory."
                    ),
                },
            )

        # Back translation verification
        if self.config.translation.enable_back_translation:
            if back_translator.should_sample():
                self.db.log_chunk_event(job_id, idx, "back_translation_sampled", {"sampled": True})
                try:
                    back_translated = self._run_async(
                        back_translator.back_translate(translation)
                    )
                except _QUALITY_STAGE_ERRORS as exc:
                    self.db.log_chunk_event(
                        job_id,
                        idx,
                        "qa_unavailable",
                        _qa_provider_failure_payload(
                            "back_translation",
                            "back_translation",
                            critic_client,
                            exc,
                        ),
                    )
                    back_translated = ""
                bt_result = (
                    back_translator.compare(
                        chunk.text,
                        back_translated,
                        translation,
                        entity_aliases={
                            source: [target]
                            + memory_manager.proper_nouns.aliases_for(source)
                            for source, target in memory_manager.proper_nouns
                            .inline_eligible_nouns().items()
                        },
                    )
                    if back_translated else None
                )
                if bt_result is not None:
                    self.db.log_chunk_event(job_id, idx, "back_translation_completed", {
                        "similarity_score": bt_result.similarity_score,
                        "flagged": bt_result.flagged,
                        "difference_count": len(bt_result.differences),
                        "differences_preview": bt_result.differences[:50],
                        "back_translated_preview": _truncate_for_event(bt_result.back_translated, 2000),
                        "diagnostics": bt_result.diagnostics,
                    })
                if bt_result is not None and bt_result.flagged:
                    self.db.log_chunk_event(job_id, idx, "back_translation_flagged", {
                        "risk_flags": bt_result.diagnostics.get("risk_flags", []),
                        "diagnostics": bt_result.diagnostics,
                        "message": (
                            "Structured back-translation diagnostics require human review; "
                            "the Persian translation was not changed automatically."
                        ),
                    })
                    self.db.log_event(
                        job_id,
                        "WARNING",
                        f"Back-translation flagged for Chunk {idx}: "
                        f"{bt_result.diagnostics.get('risk_flags', [])}",
                    )
            else:
                self.db.log_chunk_event(job_id, idx, "back_translation_skipped", {
                    "enabled": True,
                    "sampled": False,
                    "sample_pct": self.config.translation.back_translation_sample_pct,
                })
        else:
            self.db.log_chunk_event(job_id, idx, "back_translation_skipped", {"enabled": False})

        if lock:
            with lock:
                reconciliation_report = _reconcile_committed_terminology(
                    self.db,
                    job_id,
                    idx,
                    memory_manager,
                    chunk.text,
                    translation,
                    chunk=chunk,
                )
        else:
            reconciliation_report = _reconcile_committed_terminology(
                self.db,
                job_id,
                idx,
                memory_manager,
                chunk.text,
                translation,
                chunk=chunk,
            )
        if (
            reconciliation_report.get("reconciled")
            or reconciliation_report.get("aliases_added")
            or reconciliation_report.get("context_deferred")
            or reconciliation_report.get("skipped")
        ):
            self.db.log_chunk_event(
                job_id,
                idx,
                "accepted_terminology_reconciled",
                reconciliation_report,
            )
        summary_reconciliation = memory_manager.reconcile_bilingual_summary()
        if summary_reconciliation.get("replacement_count"):
            self.db.log_chunk_event(
                job_id,
                idx,
                "bilingual_summary_reconciled",
                summary_reconciliation,
            )

        consistency_report = _advisory_terminology_consistency(
            memory_manager, chunk.text, translation
        )
        self.db.log_chunk_event(
            job_id,
            idx,
            "terminology_consistency_advisory",
            consistency_report,
        )

        self.db.log_chunk_event(job_id, idx, "chunk_completed", {
            "final_translation_chars": len(translation),
            "final_translation_paragraphs": _paragraph_count(translation),
        })

        return translation
