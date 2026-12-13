import pytest

from tarjomeh.jobs.output_coverage import publication_audit_state, publication_file_is_valid


@pytest.mark.parametrize(
    "job,valid,checkpoints,events,error,state,hard",
    [
        ({"status": "paused"}, False, {}, [], "", "not_published", None),
        ({"status": "paused_error"}, False, {}, [], "", "not_published", None),
        ({"status": "paused"}, False, {"pending": {"state": "pending_export"}}, [], "", "pending", None),
        ({"status": "paused_error"}, False, {"pending": {"last_error": "export failed"}}, [], "",
         "failed", "checkpoint_publication_failed"),
        ({"status": "paused"}, False, {"latest_publication": {"output_path": "preview.docx"}}, [], "",
         "invalid", "output_missing_or_invalid"),
        ({"status": "completed"}, False, {}, [], "", "invalid", "output_missing_or_invalid"),
        ({"status": "paused", "output_path": "preview.docx"}, True, {}, [], "", "unverified_history", None),
        ({"status": "paused", "output_path": "prior.docx"}, True, {}, [],
         "published_preview_hash_mismatch", "invalid", "published_preview_hash_mismatch"),
        ({"status": "paused"}, True, {}, [{"event_type": "saved_prefix_export_failed"}], "",
         "failed", "saved_prefix_export_failed"),
        ({"status": "paused", "output_path": "new.docx"}, True, {"latest_publication": {"output_path": "new.docx"}},
         [{"event_type": "saved_prefix_export_failed"}, {"event_type": "saved_prefix_published"}], "",
         "artifact_present", None),
    ],
)
def test_publication_expectation(job, valid, checkpoints, events, error, state, hard):
    report = publication_audit_state(job, 3, valid, checkpoints, events, error)
    assert (report["state"], report["hard_failure"]) == (state, hard)


def test_arbitrary_zip_is_not_a_valid_docx(tmp_path):
    from zipfile import ZipFile

    path = tmp_path / "not-a-docx.docx"
    with ZipFile(path, "w") as archive:
        archive.writestr("not-a-document", "body")
    assert not publication_file_is_valid(path)
