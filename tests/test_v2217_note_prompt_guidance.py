import json
from types import SimpleNamespace

import pytest
from test_v20812_pipeline_export import run_chunk

from tarjomeh.core.paragraph_protocol import encode_paragraphs
from tarjomeh.quality.critique import CritiqueResult
from tarjomeh.quality.integrity import PostEditIntegrityGate
from tarjomeh.quality.note_evidence import (
    attach_chunk_note_evidence, note_prompt_guidance, note_prompt_reporting,
    paragraph_note_evidence, text_hash,
)
from tarjomeh.quality.refiner import RefinementResult


FIRST = 'The report Findings1 explains the result.'
SECOND = 'The ratio reached 46:1.3 The trend continued.'
SOURCE = f'{FIRST}\n\n{SECOND}'
TARGET = (
    '\u06af\u0632\u0627\u0631\u0634 \u06cc\u0627\u0641\u062a\u0647\u200c\u0647\u0627\u00b9 '
    '\u0646\u062a\u06cc\u062c\u0647 \u0631\u0627 \u0634\u0631\u062d \u0645\u06cc\u200c\u062f\u0647\u062f.\n\n'
    '\u0646\u0633\u0628\u062a \u0628\u0647 46 \u0628\u0647 1 \u0631\u0633\u06cc\u062f.\u00b3 '
    '\u0631\u0648\u0646\u062f \u0627\u062f\u0627\u0645\u0647 \u06cc\u0627\u0641\u062a.'
)


def _record(text, digit):
    i = text.rindex(digit)
    return {'text': digit, 'offset': i, 'context_before': text[:i], 'context_after': text[i + 1:]}


def _rows(guidance):
    return [json.loads(line) for line in guidance.splitlines() if line.startswith('{')]


def _chunk(pipeline_kwargs):
    chunk = pipeline_kwargs['chunk']
    start = len(FIRST) + 2
    chunk.metadata = {
        'paragraph_indices': [0, 1], 'structural_roles': ['body', 'body'],
        'source_paragraph_spans': [[0, len(FIRST)], [start, len(SOURCE)]],
        'source_paragraph_hashes': [text_hash(FIRST), text_hash(SECOND)],
    }
    paragraphs = [SimpleNamespace(text=p, metadata={'superscript_markers': [_record(p, n)]})
                  for p, n in [(FIRST, '1'), (SECOND, '3')]]
    attach_chunk_note_evidence(SimpleNamespace(all_paragraphs=paragraphs), [chunk])
    return chunk


def test_note_guidance_is_source_bound_and_local_to_the_requested_slice():
    _, kwargs = run_chunk(SOURCE, TARGET)
    evidence = _chunk(kwargs).metadata['source_note_evidence_v1']
    rows = _rows(note_prompt_guidance(SOURCE, evidence))
    assert [(r['paragraph'], r['note'], r['target_superscript']) for r in rows] == [(1, '1', '\u00b9'), (2, '3', '\u00b3')]
    assert rows[-1]['preceding_source'].endswith('46:1.')
    assert [(r['paragraph'], r['note']) for r in _rows(note_prompt_guidance(SOURCE, evidence, segment=SECOND))] == [(1, '3')]
    assert not note_prompt_guidance(SOURCE, evidence, segment='1.3 The trend')
    assert not note_prompt_guidance(SOURCE, evidence, segment='The trend continued.')
    assert not note_prompt_guidance(SOURCE + ' ', evidence)
    assert not note_prompt_guidance(SOURCE, None)
    assert not note_prompt_guidance(SOURCE, {'schema': 1, 'source_sha256': text_hash(SOURCE), 'paragraphs': [{}]})


def test_repeated_recovery_source_does_not_borrow_note_evidence():
    source = SECOND + '\n\n' + SECOND
    record = _record(SECOND, '3')
    evidence = paragraph_note_evidence(source, {'superscript_markers': [record]})
    assert not note_prompt_guidance(source, evidence, segment=SECOND)


@pytest.mark.parametrize('needs_repair', [False, True])
def test_real_translation_and_existing_integrity_repair_receive_same_guidance(needs_repair):
    pipeline, kwargs = run_chunk(SOURCE, TARGET)
    chunk = _chunk(kwargs)
    guidance = note_prompt_guidance(chunk.text, chunk.metadata['source_note_evidence_v1'])
    if needs_repair:
        pipeline.llm_client.complete.side_effect = [TARGET.replace('\u00b9', ''), TARGET]
    result = pipeline._translate_single_chunk(**kwargs)
    assert all(n in result for n in ('\u00b9', '\u00b3'))
    calls = pipeline.llm_client.complete.call_args_list
    assert [c.kwargs['_operation'] for c in calls] == ['translation'] + (['translation_integrity_repair'] if needs_repair else [])
    for call in calls:
        prompt = call.kwargs['messages'][0]['content']
        assert SOURCE in prompt and prompt.count(guidance) == 1
    events = [{'chunk_index': c.args[1], 'event_type': c.args[2], 'payload': c.args[3]}
              for c in pipeline.db.log_chunk_event.call_args_list]
    assert note_prompt_reporting(events) == [{'chunk_index': 0, 'source_sha256': text_hash(SOURCE),
                                               'chars': len(guidance), 'sha256': text_hash(guidance)}]
    assert not any(e['event_type'] == 'integrity_final_failed' for e in events)


@pytest.mark.parametrize('mutate', [lambda t: t.replace('\u00b9', ''), lambda t: t + '\u00b3',
                                     lambda t: t.replace('46', '47')])
def test_refinement_still_cannot_drop_duplicate_or_change_proven_artifacts(mutate):
    _, kwargs = run_chunk(SOURCE, TARGET)
    evidence = _chunk(kwargs).metadata['source_note_evidence_v1']
    gate = PostEditIntegrityGate(note_source=SOURCE, note_evidence=evidence)
    assert gate.evaluate(SOURCE, TARGET).accepted
    assert not gate.evaluate(SOURCE, mutate(TARGET), previous=TARGET).accepted


def test_real_refinement_receives_guidance_and_keeps_valid_baseline():
    pipeline, kwargs = run_chunk(SOURCE, TARGET)
    chunk = _chunk(kwargs)
    guidance = note_prompt_guidance(chunk.text, chunk.metadata['source_note_evidence_v1'])
    contexts = []
    pipeline.config.translation.enable_critique = True
    pipeline.config.translation.max_refine_iterations = 1

    class Critic:
        async def critique(self, *args, **kwargs):
            return CritiqueResult(accuracy=6, fluency=8, terminology=8, register=8, average=7.5,
                                  issues=['[MAJOR/accuracy] Review how the report is described.'])

    class Refiner:
        async def refine_with_decision(self, source, translation, critique, **kwargs):
            contexts.append(kwargs['review_context'])
            return RefinementResult(translation=encode_paragraphs(TARGET.replace('\u00b9', ''))[0],
                                    decision='revised', rationale='Dropped a required cue.')

    kwargs.update(critique_tool=Critic(), refiner_tool=Refiner())
    result = pipeline._translate_single_chunk(**kwargs)
    assert contexts and all(context.count(guidance) == 1 for context in contexts)
    assert '\u00b9' in result and '\u00b3' in result
    assert any(c.args[2] == 'integrity_edit_rejected' for c in pipeline.db.log_chunk_event.call_args_list)
