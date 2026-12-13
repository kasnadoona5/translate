"""Tarjomeh Web UI — Flask application with REST API and SSE progress streaming.

Token-based authentication via UI_SECRET_TOKEN environment variable.
Bound to 127.0.0.1 by default for VPS security (access via SSH tunnel).
"""

from __future__ import annotations

import copy
import csv
import json
import logging
import os
import queue
import re
import secrets
import threading
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime
from functools import wraps
from pathlib import Path
from threading import Timer
from typing import Any

from flask import (
    Flask,
    Response,
    jsonify,
    render_template,
    request,
    send_file,
    session,
)
from werkzeug.utils import secure_filename

logger = logging.getLogger(__name__)

# Global job executor — bounded to 2 concurrent workers
_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="tarjomeh-job")
_active_jobs: dict[str, Future | _JobClaim] = {}
_job_worker_ids: dict[str, str] = {}
_active_jobs_lock = threading.Lock()
# Every glossary route does load -> mutate -> full rewrite. Without one lock
# around that whole sequence, concurrent edits silently lose updates.
_glossary_write_lock = threading.Lock()
_progress_queues: dict[str, queue.Queue] = {}
_PROGRESS_QUEUE_TTL_SECONDS = 300.0
_QUERY_SECRET_RE = re.compile(
    r"(?P<prefix>[?&](?:token|api_key|key)=)[^&\s\"']+",
    re.IGNORECASE,
)


def _redact_query_secrets(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    return _QUERY_SECRET_RE.sub(r"\g<prefix>[REDACTED]", value)


class _QuerySecretLogFilter(logging.Filter):
    """Prevent URL authentication secrets from entering request logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = _redact_query_secrets(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(_redact_query_secrets(arg) for arg in record.args)
        elif isinstance(record.args, dict):
            record.args = {
                key: _redact_query_secrets(value)
                for key, value in record.args.items()
            }
        return True


def _install_request_log_redaction() -> None:
    werkzeug_logger = logging.getLogger("werkzeug")
    if not any(
        isinstance(item, _QuerySecretLogFilter)
        for item in werkzeug_logger.filters
    ):
        werkzeug_logger.addFilter(_QuerySecretLogFilter())


def _remove_progress_queue_if_current(
    job_id: str,
    expected_queue: queue.Queue | None,
) -> bool:
    """Remove a queue only while it is still the same stream generation."""
    if expected_queue is not None and _progress_queues.get(job_id) is expected_queue:
        _progress_queues.pop(job_id, None)
        return True
    return False


def _schedule_progress_queue_cleanup(
    job_id: str,
    expected_queue: queue.Queue | None = None,
    delay: float = _PROGRESS_QUEUE_TTL_SECONDS,
) -> None:
    """Drop finished-job SSE queues even if the browser never consumed them."""
    expected = expected_queue or _progress_queues.get(job_id)
    timer = Timer(
        delay,
        lambda: _remove_progress_queue_if_current(job_id, expected),
    )
    timer.daemon = True
    timer.start()


def _safe_glossary_upload_path(filename: str) -> Path:
    """Return a safe glossary upload path restricted to the glossary folder."""
    safe_name = secure_filename(filename)
    if not safe_name or not safe_name.lower().endswith(".csv"):
        raise ValueError("Must be a CSV file")

    glossary_dir = Path("glossary")
    glossary_dir.mkdir(exist_ok=True)
    root = glossary_dir.resolve()
    save_path = (glossary_dir / safe_name).resolve()
    if save_path.parent != root:
        raise ValueError("Invalid glossary filename")
    return save_path


def _job_critique_threshold(job: dict[str, Any]) -> float:
    """Read the configured critique threshold for review UI flagging."""
    try:
        return float(job.get("config", {}).get("translation", {}).get("critique_threshold", 9.0))
    except (TypeError, ValueError):
        # Must match the default above: falling back to 7.0 silently
        # loosened review flagging by two points on a malformed config.
        return 9.0


class _JobClaim:
    """Placeholder holding an ``_active_jobs`` slot until the Future exists.

    Reports itself as not-done so a racing request loses the claim check.
    """

    def done(self) -> bool:
        return False

    def cancel(self) -> bool:
        return False


def _try_claim_job(job_id: str, *, persist: bool = True) -> bool:
    """Reserve exclusive worker ownership of *job_id*.

    Returns False when another worker already owns it. The check and the
    reservation happen under one lock, so two concurrent requests cannot both
    win - the previous check-then-submit sequence allowed exactly that.
    """
    with _active_jobs_lock:
        existing = _active_jobs.get(job_id)
        if existing is not None and not existing.done():
            return False
        worker_id = uuid.uuid4().hex
        _active_jobs[job_id] = _JobClaim()
        _job_worker_ids[job_id] = worker_id
    if persist:
        from tarjomeh.jobs.database import JobDatabase

        lease = JobDatabase().claim_worker(job_id, worker_id)
        if not bool(lease.get("acquired")):
            with _active_jobs_lock:
                _active_jobs.pop(job_id, None)
                _job_worker_ids.pop(job_id, None)
            return False
    return True


def _job_worker_id(job_id: str) -> str:
    """Return the reserved worker generation for pipeline attribution."""
    with _active_jobs_lock:
        return _job_worker_ids.get(job_id, "")


def _assign_job_worker(job_id: str, future: Future) -> None:
    """Replace a claim placeholder with the real Future."""
    with _active_jobs_lock:
        _active_jobs[job_id] = future


def _release_job_claim(job_id: str, expected: Any = None) -> None:
    """Drop the claim, but only if it is still the same one."""
    with _active_jobs_lock:
        current = _active_jobs.get(job_id)
        if expected is None or current is expected:
            _active_jobs.pop(job_id, None)
            worker_id = _job_worker_ids.pop(job_id, "")
        else:
            worker_id = ""
    if worker_id:
        try:
            from tarjomeh.jobs.database import JobDatabase

            JobDatabase().release_worker(
                job_id, worker_id, reason="web_worker_finished"
            )
        except Exception:
            logger.debug("Durable worker lease release failed", exc_info=True)


def _serialise_glossary_writes(f):
    """Serialise a glossary handler's whole read-modify-write sequence.

    The lock has to span gm.load() through _save_glossary_entries(): the read
    is part of the transaction, so locking only the write would still lose
    concurrent edits.
    """
    @wraps(f)
    def wrapper(*args, **kwargs):
        with _glossary_write_lock:
            return f(*args, **kwargs)

    return wrapper


def _close_pipeline(pipeline: Any) -> None:
    """Release a pipeline's HTTP connection pools, never raising."""
    if pipeline is None:
        return
    try:
        pipeline.close()
    except Exception:
        logger.debug("Pipeline close failed", exc_info=True)


def _record_job_failure(job_id: str, error: str) -> None:
    """Persist FAILED unless the pipeline already set a terminal status.

    PAUSED / PAUSED_ERROR / COMPLETED are deliberate states the pipeline
    recorded on its way out; only an otherwise-unreported crash becomes
    FAILED. Without this, JobStatus.FAILED was never written by any code path
    and a crashed job showed as "processing" forever.
    """
    try:
        from tarjomeh.jobs.database import JobDatabase, JobStatus

        db = JobDatabase()
        current = db.get_job(job_id)
        terminal = {
            JobStatus.PAUSED,
            JobStatus.PAUSED_ERROR,
            JobStatus.COMPLETED,
            JobStatus.FAILED,
        }
        # get_job() rewrites `status` for the frontend; raw_status is the truth.
        if current and current.get("raw_status") in terminal:
            return
        db.update_job_status(job_id, JobStatus.FAILED, error)
        db.log_event(job_id, "ERROR", f"Job failed: {error}")
    except Exception:
        logger.exception("Could not record FAILED status for job %s", job_id)


def create_app(config: Any = None) -> Flask:
    """Create and configure the Flask application.

    Args:
        config: TarjomehConfig instance. If None, loads defaults.

    Returns:
        Configured Flask application.
    """
    if config is None:
        from tarjomeh.core.config import TarjomehConfig
        config = TarjomehConfig()
    _install_request_log_redaction()
    app = Flask(
        __name__,
        template_folder=str(Path(__file__).parent / "templates"),
        static_folder=str(Path(__file__).parent / "static"),
    )

    flask_secret = os.environ.get("FLASK_SECRET_KEY", "").strip()
    if not flask_secret:
        flask_secret = uuid.uuid4().hex
        logger.warning(
            "FLASK_SECRET_KEY is not set; using a per-process key. Every "
            "signed-in browser session will be invalidated on restart."
        )
    app.secret_key = flask_secret
    app.config["TARJOMEH_CONFIG"] = config
    app.config["MAX_CONTENT_LENGTH"] = 500 * 1024 * 1024  # 500MB max upload
    app.config["UPLOAD_FOLDER"] = Path("jobs") / "uploads"
    app.config["UPLOAD_FOLDER"].mkdir(parents=True, exist_ok=True)

    _register_auth(app)
    _register_routes(app)
    _register_api(app)

    return app


def _insecure_ui_allowed() -> bool:
    """Whether the operator explicitly opted out of UI authentication."""
    return os.environ.get(
        "TARJOMEH_ALLOW_INSECURE_UI", ""
    ).strip().lower() in ("1", "true", "yes", "on")


def _tokens_match(candidate: str, secret: str) -> bool:
    """Constant-time token comparison that tolerates non-ASCII input."""
    return secrets.compare_digest(
        candidate.encode("utf-8"), secret.encode("utf-8")
    )


def _require_auth(f):
    """Decorator to require authentication for a route."""
    @wraps(f)
    def decorated(*args, **kwargs):
        secret = os.environ.get("UI_SECRET_TOKEN", "").strip()
        if not secret:
            # Fail CLOSED. An unset token used to authorize every request,
            # which is remotely exploitable under the shipped Docker config
            # (binds 0.0.0.0, publishes 8080).
            if _insecure_ui_allowed():
                return f(*args, **kwargs)
            logger.error(
                "Rejected request to %s: UI_SECRET_TOKEN is not set.",
                request.path,
            )
            return jsonify({
                "error": (
                    "This server has no UI token configured. Set "
                    "UI_SECRET_TOKEN and restart. For a trusted "
                    "localhost-only session, set "
                    "TARJOMEH_ALLOW_INSECURE_UI=true."
                )
            }), 503

        if session.get("authenticated"):
            return f(*args, **kwargs)

        token = request.args.get("token", "")
        if token and _tokens_match(token, secret):
            session["authenticated"] = True
            session.permanent = True
            return f(*args, **kwargs)

        auth_header = request.headers.get("Authorization", "")
        if auth_header and _tokens_match(auth_header, f"Bearer {secret}"):
            return f(*args, **kwargs)

        return jsonify({"error": "Authentication required. Pass ?token=YOUR_TOKEN"}), 401

    return decorated


def _register_auth(app: Flask) -> None:
    """Register authentication middleware."""

    @app.before_request
    def check_health():
        """Allow health check without auth."""
        if request.path == "/api/health":
            return None


def _register_routes(app: Flask) -> None:
    """Register web UI routes."""

    @app.route("/")
    @_require_auth
    def index():
        """Serve the main dashboard."""
        runtime_config = app.config["TARJOMEH_CONFIG"]
        return render_template("index.html", ui_defaults={
            "qa_json_retries": runtime_config.translation.qa_json_retries,
            "extra_final_refine_attempts": runtime_config.translation.extra_final_refine_attempts,
            "translation_reasoning": runtime_config.llm.translation_reasoning,
            "enforce_auto_extracted_terms": (
                runtime_config.glossary.enforce_auto_extracted_terms
            ),
            "critic_recovery_tokens": max(
                runtime_config.llm.critic.recovery_max_tokens,
                runtime_config.llm.recovery.predictive_min_tokens,
            ),
            "predictive_min_tokens": (
                runtime_config.llm.recovery.predictive_min_tokens
            ),
            "adaptive_max_tokens": (
                runtime_config.llm.recovery.adaptive_max_tokens
            ),
        })


def _register_api(app: Flask) -> None:
    """Register REST API endpoints."""

    @app.route("/api/health")
    def api_health():
        """Health check endpoint (no auth required)."""
        return jsonify({
            "status": "ok",
            "version": "0.1.0",
            "timestamp": datetime.utcnow().isoformat(),
        })

    @app.route("/api/chapters", methods=["POST"])
    @_require_auth
    def api_chapters():
        """Parse an upload and return its detected chapter manifest only."""
        if "file" not in request.files or not request.files["file"].filename:
            return jsonify({"error": "No file provided"}), 400

        from tarjomeh.core.pipeline import build_chapter_manifest
        from tarjomeh.parsers.base import EXTENSION_PARSER_MAP

        upload = request.files["file"]
        suffix = Path(upload.filename).suffix.lower()
        if suffix not in EXTENSION_PARSER_MAP:
            return jsonify({"error": f"Unsupported file format: {suffix}"}), 400

        inspection_path = (
            app.config["UPLOAD_FOLDER"]
            / f"chapter-inspection-{uuid.uuid4().hex[:12]}{suffix}"
        )
        try:
            upload.save(str(inspection_path))
            import importlib

            module_path, class_name = EXTENSION_PARSER_MAP[suffix].rsplit(".", 1)
            parser_cls = getattr(importlib.import_module(module_path), class_name)
            document = parser_cls().parse(inspection_path)
            chapters = build_chapter_manifest(document)
            warnings = []
            if len(chapters) == 1:
                warnings.append(
                    "Only one chapter was detected. Check source bookmarks or heading styles."
                )
            return jsonify({
                "title": document.title,
                "format": document.format_type,
                "chapters": chapters,
                "warnings": warnings,
            })
        except Exception as exc:
            logger.exception("Chapter inspection failed: %s", exc)
            return jsonify({"error": f"Chapter inspection failed: {exc}"}), 400
        finally:
            inspection_path.unlink(missing_ok=True)

    @app.route("/api/translate", methods=["POST"])
    @_require_auth
    def api_translate():
        """Start a new translation job.

        Accepts multipart form data with:
        - file: the document to translate
        - config: JSON string with config overrides (optional)
        """
        if "file" not in request.files:
            return jsonify({"error": "No file provided"}), 400

        file = request.files["file"]
        if not file.filename:
            return jsonify({"error": "Empty filename"}), 400

        # Save uploaded file
        upload_dir = app.config["UPLOAD_FOLDER"]
        job_id = uuid.uuid4().hex[:12]
        file_ext = Path(file.filename).suffix
        saved_path = upload_dir / f"{job_id}{file_ext}"
        file.save(str(saved_path))

        def _reject(message: str, code: int = 400):
            """Delete the just-saved upload before rejecting the request.

            Nothing else can clean these up: validation runs before the job row
            exists, so a rejected upload would linger with no owner, and
            MAX_CONTENT_LENGTH allows 500 MB per attempt.
            """
            saved_path.unlink(missing_ok=True)
            return jsonify({"error": message}), code

        # Build config overrides from the individual UI form fields and/or a
        # `config` JSON blob (for API callers). The web UI sends flat fields
        # (mode/format/bilingual_mode); map them to dotted config keys so they
        # actually reach the pipeline. Individual fields take precedence.
        config_overrides: dict[str, Any] = {}
        if "config" in request.form:
            try:
                config_overrides.update(json.loads(request.form["config"]))
            except json.JSONDecodeError:
                return _reject("Invalid config JSON")

        _form_field_map = {
            "mode": "translation.mode",
            "format": "output.format",
            "bilingual_mode": "output.bilingual_mode",
            "term_notes": "output.term_notes",
            "search_provider": "web_search.provider",
            "recovery_model": "llm.recovery.model",
            "critic_recovery_model": "llm.critic.recovery_model",
            "translation_reasoning": "llm.translation_reasoning",
        }
        for form_key, dotted_key in _form_field_map.items():
            value = request.form.get(form_key)
            if value:
                config_overrides[dotted_key] = value
        _boolean_field_map = {
            "enable_book_research": "translation.enable_book_research",
            "review_book_terms_before_translating": (
                "translation.review_book_terms_before_translating"
            ),
            "enable_critique": "translation.enable_critique",
            "enable_back_translation": "translation.enable_back_translation",
            "enable_integrity_gate": "translation.enable_integrity_gate",
            "enable_web_context": "translation.enable_web_context",
            "enable_auto_extraction": "glossary.enable_auto_extraction",
            "enforce_auto_extracted_terms": (
                "glossary.enforce_auto_extracted_terms"
            ),
            "enable_compliance_check": "glossary.enable_compliance_check",
            "enable_auto_correction": "glossary.enable_auto_correction",
            "scholarly_mode": "persian.scholarly_mode",
            "pause_after_each_chapter": (
                "translation.pause_after_each_chapter"
            ),
            "chapter_page_breaks": "output.chapter_page_breaks",
        }
        for form_key, dotted_key in _boolean_field_map.items():
            value = request.form.get(form_key, "").lower()
            if value in ("true", "false"):
                config_overrides[dotted_key] = value == "true"

        _numeric_field_map = {
            "extra_final_refine_attempts": ("translation.extra_final_refine_attempts", int),
            "max_refine_iterations": (
                "translation.max_refine_iterations",
                int,
            ),
            "critique_threshold": ("translation.critique_threshold", float),
            "qa_json_retries": ("translation.qa_json_retries", int),
            "critic_recovery_max_tokens": (
                "llm.critic.recovery_max_tokens",
                int,
            ),
            "back_translation_sample_pct": (
                "translation.back_translation_sample_pct",
                int,
            ),
            "phase7_max_queries": ("web_search.phase7_max_queries", int),
            "max_queries_per_chunk": (
                "web_search.max_queries_per_chunk",
                int,
            ),
            "max_queries_per_book": (
                "web_search.max_queries_per_book",
                int,
            ),
            "stop_after_chapter": (
                "translation.stop_after_chapter",
                int,
            ),
        }
        for form_key, (dotted_key, converter) in _numeric_field_map.items():
            value = request.form.get(form_key)
            if value not in (None, ""):
                try:
                    config_overrides[dotted_key] = converter(value)
                except ValueError:
                    return _reject(f"Invalid numeric setting: {form_key}")
        extra_budget = config_overrides.get("translation.extra_final_refine_attempts")
        if extra_budget is not None and extra_budget not in (0, 1):
            return _reject("extra_final_refine_attempts must be 0 or 1")

        selected_raw = request.form.get("selected_chapters", "").strip()
        if selected_raw:
            try:
                selected = json.loads(selected_raw)
                if not isinstance(selected, list):
                    raise ValueError
                selected = sorted({int(value) for value in selected})
                if any(value < 1 for value in selected):
                    raise ValueError
                config_overrides["translation.chapter_selection"] = selected
            except (TypeError, ValueError, json.JSONDecodeError):
                return _reject(
                    "selected_chapters must be a JSON list of positive integers"
                )

        # Reserve this new job locally; the pipeline persists the same worker
        # generation immediately after creating the job row.
        if not _try_claim_job(job_id, persist=False):
            return _reject("Unable to reserve a worker for this job", 409)

        # Create progress queue for SSE
        worker_queue = queue.Queue()
        _progress_queues[job_id] = worker_queue

        # Submit translation job to thread pool
        def run_job():
            # Hoisted so the finally can close it even if setup fails.
            pipeline = None
            try:
                from tarjomeh.core.config import TarjomehConfig
                from tarjomeh.core.pipeline import TranslationPipeline
                from tarjomeh.jobs.database import JobDatabase, JobStatus

                base_config = app.config.get("TARJOMEH_CONFIG") or TarjomehConfig()
                # Deep-copy so per-job overrides never mutate the shared global
                # config (which would otherwise leak settings into later jobs).
                config = copy.deepcopy(base_config)
                if config_overrides:
                    config.update_from_overrides(config_overrides)

                pipeline = TranslationPipeline(
                    config, worker_id=_job_worker_id(job_id)
                )

                def progress_callback(stage: str, pct: float, message: str = "") -> None:
                    worker_queue.put({
                        "stage": stage, "progress": pct, "message": message
                    })

                result = pipeline.run(
                    input_path=saved_path,
                    job_id=job_id,
                    progress_callback=progress_callback,
                )

                db = JobDatabase()
                current_job = db.get_job(job_id)
                if current_job and current_job.get("status") in {
                    JobStatus.PAUSED, JobStatus.AWAITING_BOOK_TERM_REVIEW
                }:
                    worker_queue.put({
                        "stage": "book_term_review" if current_job.get("status") == JobStatus.AWAITING_BOOK_TERM_REVIEW else "paused",
                        "progress": current_job.get("pct", 0),
                        "message": "Job paused. Resume when ready.",
                    })
                    return

                # Signal completion
                worker_queue.put({
                    "stage": "complete",
                    "progress": 1.0,
                    "message": f"Output: {result.output_path}",
                    "output_path": str(result.output_path),
                })

                # Send webhook notification
                _send_webhook(app.config.get("TARJOMEH_CONFIG"), job_id, "completed")

            except Exception as e:
                logger.exception(f"Job {job_id} failed: {e}")
                _record_job_failure(job_id, str(e))
                worker_queue.put({
                    "stage": "error", "progress": 0, "message": str(e)
                })
                _send_webhook(app.config.get("TARJOMEH_CONFIG"), job_id, "failed", str(e))
            finally:
                _close_pipeline(pipeline)
                _release_job_claim(job_id)
                _schedule_progress_queue_cleanup(job_id, worker_queue)

        try:
            future = _executor.submit(run_job)
        except Exception:
            _release_job_claim(job_id)
            raise
        _assign_job_worker(job_id, future)

        return jsonify({
            "job_id": job_id,
            "status": "submitted",
            "file": file.filename,
            "stream_url": f"/api/jobs/{job_id}/stream",
        }), 202

    @app.route("/api/jobs")
    @_require_auth
    def api_list_jobs():
        """List all translation jobs."""
        from tarjomeh.jobs.database import JobDatabase
        db = JobDatabase()
        jobs = db.list_jobs()
        from tarjomeh.jobs.output_coverage import read_output_coverage
        for job in jobs:
            job["output_coverage"] = read_output_coverage(db, job)
        return jsonify({"jobs": jobs})

    @app.route("/api/jobs/<job_id>")
    @_require_auth
    def api_job_detail(job_id: str):
        """Get detailed job status."""
        from tarjomeh.jobs.database import JobDatabase
        db = JobDatabase()
        job = db.get_job(job_id)
        if not job:
            return jsonify({"error": "Job not found"}), 404

        chunks = db.get_chunk_summary(job_id)
        from tarjomeh.jobs.output_coverage import read_output_coverage
        return jsonify({
            "job": job,
            "chunks": chunks,
            "worker": db.get_worker_lease(job_id),
            "output_coverage": read_output_coverage(db, job),
        })

    @app.route("/api/jobs/<job_id>/events")
    @_require_auth
    def api_job_events(job_id: str):
        """Get structured per-chunk QA/progress events for a job."""
        from tarjomeh.jobs.database import JobDatabase
        db = JobDatabase()
        job = db.get_job(job_id)
        if not job:
            return jsonify({"error": "Job not found"}), 404

        chunk_index_raw = request.args.get("chunk")
        chunk_index = None
        if chunk_index_raw not in (None, ""):
            try:
                chunk_index = int(chunk_index_raw)
            except ValueError:
                return jsonify({"error": "chunk must be an integer"}), 400

        return jsonify({"events": db.get_chunk_events(job_id, chunk_index)})

    @app.route("/api/evaluations", methods=["POST"])
    @_require_auth
    def api_create_evaluation():
        """Create a persisted deterministic comparison between two jobs."""
        from tarjomeh.quality.evaluation import QualityEvaluator

        data = request.get_json(silent=True) or {}
        baseline = str(data.get("baseline_job_id", "")).strip()
        candidate = str(data.get("candidate_job_id", "")).strip()
        if not baseline or not candidate:
            return jsonify({"error": "baseline_job_id and candidate_job_id are required"}), 400
        try:
            evaluation = QualityEvaluator().evaluate(baseline, candidate)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify({
            "evaluation_id": evaluation["id"],
            "summary": evaluation["summary"],
        }), 201

    @app.route("/api/evaluations/<evaluation_id>")
    @_require_auth
    def api_get_evaluation(evaluation_id: str):
        """Return blind A/B translations and deterministic evidence."""
        from tarjomeh.jobs.database import JobDatabase

        evaluation = JobDatabase().get_evaluation(evaluation_id)
        if not evaluation:
            return jsonify({"error": "Evaluation not found"}), 404
        blind_chunks = []
        for item in evaluation.get("chunks", []):
            candidate_first = bool(item.get("a_is_candidate"))
            blind_chunks.append({
                "chunk_index": item["chunk_index"],
                "source": item.get("source", ""),
                "source_aligned": item.get("source_aligned", False),
                "translation_a": item.get(
                    "candidate_translation" if candidate_first else "baseline_translation", ""
                ),
                "translation_b": item.get(
                    "baseline_translation" if candidate_first else "candidate_translation", ""
                ),
                "regression_count": len(item.get("regressions", [])),
                "improvement_count": len(item.get("improvements", [])),
                "preference": item.get("preference"),
            })
        return jsonify({
            "id": evaluation["id"],
            "created_at": evaluation["created_at"],
            "summary": evaluation["summary"],
            "chunks": blind_chunks,
        })

    @app.route("/api/evaluations/<evaluation_id>/report")
    @_require_auth
    def api_evaluation_report(evaluation_id: str):
        """Download a text, JSON, or CSV regression report."""
        from tarjomeh.jobs.database import JobDatabase
        from tarjomeh.quality.evaluation import (
            evaluation_csv_report,
            evaluation_json_report,
            evaluation_text_report,
        )

        evaluation = JobDatabase().get_evaluation(evaluation_id)
        if not evaluation:
            return jsonify({"error": "Evaluation not found"}), 404
        report_format = request.args.get("format", "text").lower()
        renderers = {
            "text": (evaluation_text_report, "text/plain", "txt"),
            "json": (evaluation_json_report, "application/json", "json"),
            "csv": (evaluation_csv_report, "text/csv", "csv"),
        }
        if report_format not in renderers:
            return jsonify({"error": "format must be text, json, or csv"}), 400
        renderer, mimetype, extension = renderers[report_format]
        return Response(
            renderer(evaluation), mimetype=f"{mimetype}; charset=utf-8",
            headers={
                "Content-Disposition":
                    f"attachment; filename={evaluation_id}_evaluation.{extension}"
            },
        )

    @app.route(
        "/api/evaluations/<evaluation_id>/chunks/<int:chunk_index>/preference",
        methods=["POST"],
    )
    @_require_auth
    def api_evaluation_preference(evaluation_id: str, chunk_index: int):
        """Persist a blind human choice and optionally add it to the benchmark."""
        from tarjomeh.jobs.database import JobDatabase
        from tarjomeh.quality.evaluation import source_hash

        db = JobDatabase()
        evaluation = db.get_evaluation(evaluation_id)
        if not evaluation:
            return jsonify({"error": "Evaluation not found"}), 404
        chunk = next(
            (item for item in evaluation.get("chunks", [])
             if int(item["chunk_index"]) == chunk_index),
            None,
        )
        if not chunk:
            return jsonify({"error": "Evaluation chunk not found"}), 404

        data = request.get_json(silent=True) or {}
        preference = str(data.get("preference", "")).lower()
        if preference not in {"a", "b", "equal", "both_need_edit"}:
            return jsonify({"error": "Invalid preference"}), 400
        edited = str(data.get("edited_translation", "")).strip() or None
        notes = str(data.get("notes", "")).strip() or None
        db.save_evaluation_preference(
            evaluation_id, chunk_index, preference, edited, notes,
        )

        approved = edited
        if not approved and preference in {"a", "b"}:
            a_is_candidate = bool(chunk.get("a_is_candidate"))
            selected_candidate = (preference == "a") == a_is_candidate
            approved = chunk.get(
                "candidate_translation" if selected_candidate else "baseline_translation"
            )
        saved_to_benchmark = bool(data.get("save_to_benchmark") and approved)
        if saved_to_benchmark:
            db.save_approved_benchmark(
                source_hash(chunk.get("source", "")),
                chunk.get("source", ""),
                approved or "",
                {
                    "evaluation_id": evaluation_id,
                    "chunk_index": chunk_index,
                    "preference": preference,
                    "baseline_job_id": evaluation["baseline_job_id"],
                    "candidate_job_id": evaluation["candidate_job_id"],
                    "notes": notes or "",
                },
            )
        return jsonify({
            "status": "saved",
            "preference": preference,
            "saved_to_benchmark": saved_to_benchmark,
        })

    @app.route("/api/evaluation-benchmark")
    @_require_auth
    def api_evaluation_benchmark():
        """Return private approved examples for regression administration."""
        from tarjomeh.jobs.database import JobDatabase

        items = JobDatabase().list_approved_benchmark()
        return jsonify({"count": len(items), "items": items})

    @app.route("/api/jobs/<job_id>/review")
    @_require_auth
    def api_job_review(job_id: str):
        """Return chunks plus QA flags for editor review."""
        from tarjomeh.jobs.database import JobDatabase
        db = JobDatabase()
        job = db.get_job(job_id)
        if not job:
            return jsonify({"error": "Job not found"}), 404

        events = db.get_chunk_events(job_id)
        events_by_chunk: dict[int, list[dict[str, Any]]] = {}
        for event in events:
            events_by_chunk.setdefault(int(event["chunk_index"]), []).append(event)
        issues_by_chunk: dict[int, list[dict[str, Any]]] = {}
        for issue in db.get_qa_issues(job_id):
            issues_by_chunk.setdefault(int(issue["chunk_index"]), []).append(issue)
        decisions_by_chunk: dict[int, list[dict[str, Any]]] = {}
        for decision in db.get_issue_decisions(job_id):
            decisions_by_chunk.setdefault(
                int(decision["chunk_index"]), []
            ).append(decision)

        critique_threshold = _job_critique_threshold(job)
        review_chunks = []
        for chunk in db.get_chunks(job_id):
            idx = int(chunk["chunk_index"])
            all_chunk_events = events_by_chunk.get(idx, [])
            last_start = 0
            for i, event in enumerate(all_chunk_events):
                if event.get("event_type") == "chunk_started":
                    last_start = i
            chunk_events = all_chunk_events[last_start:]
            critique_events = [
                e for e in chunk_events
                if e["event_type"] == "critique_completed"
            ]
            latest_critique = critique_events[-1] if critique_events else None
            scores = [
                e["payload"].get("scores", {}).get("average")
                for e in critique_events
            ]
            scores = [float(s) for s in scores if s is not None]
            blocking_critique_issues = [
                issue
                for e in ([latest_critique] if latest_critique else [])
                for issue in _blocking_critique_issues(e.get("payload", {}))
            ]
            needs_review_events = [
                e for e in chunk_events
                if e["event_type"] == "critique_needs_review"
            ]
            qa_unavailable_events = [
                e for e in chunk_events if e["event_type"] == "qa_unavailable"
            ]
            integrity_rejections = [
                e for e in chunk_events if e["event_type"] == "integrity_edit_rejected"
            ]
            integrity_final_failures = [
                e for e in chunk_events if e["event_type"] == "integrity_final_failed"
            ]
            language_quality_reviews = [
                e for e in chunk_events if e["event_type"] == "language_quality_review"
            ]
            final_glossary_events = [
                e for e in chunk_events
                if e["event_type"] == "glossary_compliance_final"
            ]
            glossary_events = final_glossary_events or [
                e for e in chunk_events
                if e["event_type"] == "glossary_compliance_checked"
            ]
            glossary_violations = sum(
                int(e["payload"].get("violation_count", 0))
                for e in glossary_events
            )
            bt_flagged = any(
                bool(e["payload"].get("flagged"))
                for e in chunk_events
                if e["event_type"] == "back_translation_completed"
            )
            concept_risks: list[dict[str, Any]] = []
            concept_keys: set[tuple[str, str, str]] = set()
            for event in chunk_events:
                if event["event_type"] != "high_risk_concepts_flagged":
                    continue
                for concept in event["payload"].get("concepts", []):
                    key = (
                        str(concept.get("term", "")).casefold(),
                        str(concept.get("reason", "")),
                        str(concept.get("source_segment_id", "")),
                    )
                    if key in concept_keys:
                        continue
                    concept_keys.add(key)
                    concept_risks.append(concept)
            low_score = bool(scores and min(scores) < critique_threshold)
            flagged = (
                chunk["status"] != "completed"
                or low_score
                or bool(blocking_critique_issues)
                or bool(needs_review_events)
                or bool(qa_unavailable_events)
                or bool(integrity_rejections)
                or bool(integrity_final_failures)
                or bool(language_quality_reviews)
                or glossary_violations > 0
                or bt_flagged
                or bool(concept_risks)
            )
            review_chunks.append({
                "chunk_index": idx,
                "status": chunk["status"],
                "source": chunk.get("text") or "",
                "translation": chunk.get("translation") or "",
                "critique_average": min(scores) if scores else None,
                "critique_threshold": critique_threshold,
                "blocking_critique_issues": blocking_critique_issues,
                "needs_review": bool(
                    needs_review_events
                    or qa_unavailable_events
                    or integrity_rejections
                    or integrity_final_failures
                    or language_quality_reviews
                    or bt_flagged
                ),
                "qa_unavailable": bool(qa_unavailable_events),
                "integrity_rejections": len(integrity_rejections),
                "integrity_final_failures": len(integrity_final_failures),
                "language_quality_reviews": len(language_quality_reviews),
                "glossary_violations": glossary_violations,
                "back_translation_flagged": bt_flagged,
                "high_risk_concepts": concept_risks,
                "flagged": flagged,
                "qa_issues": issues_by_chunk.get(idx, []),
                "issue_decisions": decisions_by_chunk.get(idx, []),
                "events": chunk_events,
            })

        return jsonify({"job": job, "critique_threshold": critique_threshold, "chunks": review_chunks})

    @app.route("/api/jobs/<job_id>/qa-report")
    @_require_auth
    def api_job_qa_report(job_id: str):
        """Download a text QA scorecard for a job."""
        from tarjomeh.jobs.database import JobDatabase
        db = JobDatabase()
        job = db.get_job(job_id)
        if not job:
            return jsonify({"error": "Job not found"}), 404

        lines = [
            f"Tarjomeh QA Report",
            f"Job: {job_id}",
            f"Input: {job.get('input_path')}",
            f"Status: {job.get('status')}",
            "",
        ]
        job_config = job.get("config", {})
        translation_config = job_config.get("translation", {})
        glossary_config = job_config.get("glossary", {})
        output_config = job_config.get("output", {})
        search_config = job_config.get("web_search", {})
        llm_config = job_config.get("llm", {})
        recovery_config = llm_config.get("recovery", {})
        transport_config = llm_config.get("transport", {})
        critic_config = llm_config.get("critic", {})
        lines.extend([
            "Job Configuration:",
            f"  mode={translation_config.get('mode')}",
            f"  output={output_config.get('format')} term_notes={output_config.get('term_notes')} "
            f"chapter_page_breaks={output_config.get('chapter_page_breaks', True)}",
            f"  translator_reasoning={llm_config.get('translation_reasoning', 'auto')}",
            f"  critique={translation_config.get('enable_critique')} "
            f"threshold={translation_config.get('critique_threshold')} "
            f"refinements={translation_config.get('max_refine_iterations')}",
            "  extra_final_refine_attempts="
            + str(translation_config.get("extra_final_refine_attempts", 0)),
            f"  critic_recovery_attempts={critic_config.get('recovery_max_attempts')} "
            f"fallback={critic_config.get('recovery_model') or '(same model)'} "
            f"final_tokens={critic_config.get('recovery_max_tokens')}",
            f"  predictive_budget={recovery_config.get('predictive_first_attempt')} "
            f"minimum={recovery_config.get('predictive_min_tokens')} "
            f"bootstrap_reasoning={recovery_config.get('bootstrap_reasoning_tokens')} "
            f"ceiling={recovery_config.get('adaptive_max_tokens')}",
            f"  streaming={transport_config.get('streaming', True)} "
            f"read_inactivity_timeout="
            f"{transport_config.get('read_timeout_seconds', 900)}s "
            f"unknown_outcome_retries="
            f"{transport_config.get('unknown_outcome_retries', 1)}",
            f"  integrity_gate={translation_config.get('enable_integrity_gate')}",
            f"  back_translation={translation_config.get('enable_back_translation')} "
            f"sample_pct={translation_config.get('back_translation_sample_pct')}",
            f"  book_research={translation_config.get('enable_book_research')} "
            f"web_context={translation_config.get('enable_web_context')}",
            f"  chapter_selection={translation_config.get('chapter_selection') or 'all'} "
            f"stop_after={translation_config.get('stop_after_chapter') or 0} "
            f"pause_each={translation_config.get('pause_after_each_chapter', False)}",
            f"  glossary_compliance={glossary_config.get('enable_compliance_check')} "
            f"auto_correction={glossary_config.get('enable_auto_correction')} "
            "auto_terms="
            + (
                "mandatory"
                if glossary_config.get("enforce_auto_extracted_terms", False)
                else "advisory"
            ),
            f"  search_provider={search_config.get('provider')} "
            f"research_queries={search_config.get('phase7_max_queries')} "
            f"chunk_queries={search_config.get('max_queries_per_chunk')} "
            f"book_query_budget={search_config.get('max_queries_per_book')}",
            "",
        ])
        from tarjomeh.core.evidence_audit import settings_and_token_diagnostics

        diagnostics = settings_and_token_diagnostics(db.get_chunk_events(job_id))
        lines.append("Settings and Token Diagnostics (report only):")
        for item in diagnostics["settings_differences"]:
            lines.append("  Saved job policy retained; ignored environment names: "
                         + ", ".join(item["ignored_environment_variables"]))
        for item in diagnostics["inconsistent_token_counters"]:
            lines.append(
                "  Inconsistent provider counters: " + json.dumps(item, ensure_ascii=False)
            )
        lines.extend(["  Component sums are diagnostic, not billed tokens.", ""])
        from tarjomeh.jobs.output_coverage import read_output_coverage
        lines.extend([
            "Published Output Coverage (not export permission or semantic certification):",
            "  " + json.dumps(read_output_coverage(db, job), ensure_ascii=False), "",
        ])
        research = db.get_job_artifact(job_id, "book_research")
        book_term_snapshot = db.get_job_artifact(job_id, "book_term_snapshot_v1")
        structure_audit = db.get_job_artifact(job_id, "pdf_structure_audit")
        chapter_manifest = db.get_job_artifact(job_id, "chapter_manifest")
        chapter_checkpoints = db.get_job_artifact(job_id, "chapter_checkpoints")
        if chapter_manifest is not None:
            checkpoint_state = chapter_checkpoints or {}
            pending_checkpoint = checkpoint_state.get("pending")
            latest_publication = checkpoint_state.get("latest_publication")
            lines.extend([
                "Chapter Scope:",
                f"  detected={len(chapter_manifest.get('chapters', []))}",
                f"  selected={chapter_manifest.get('selected_positions') or 'all'}",
                "  checkpoints_reached="
                + str(checkpoint_state.get("reached_positions", [])),
                f"  checkpoint_state_version={checkpoint_state.get('version', 1)}",
                "  pending_checkpoint="
                + (
                    json.dumps(
                        pending_checkpoint,
                        ensure_ascii=False,
                        sort_keys=True,
                    )
                    if isinstance(pending_checkpoint, dict)
                    else "none"
                ),
                "  latest_publication="
                + (
                    json.dumps(
                        latest_publication,
                        ensure_ascii=False,
                        sort_keys=True,
                    )
                    if isinstance(latest_publication, dict)
                    else "none"
                ),
                "",
            ])
        if research is not None:
            suggested = [
                term for term in research.get("terms", [])
                if isinstance(term, dict) and term.get("status") == "suggested"
            ]
            approved = [
                term for term in research.get("terms", [])
                if isinstance(term, dict) and term.get("status") == "approved"
            ]
            candidates = [
                term for term in research.get("terms", [])
                if isinstance(term, dict) and term.get("status") == "candidate"
            ]
            lines.extend([
                "Book Research:",
                f"  status={research.get('status')}",
                f"  sources={len(research.get('sources', []))}",
                f"  queries={len(research.get('queries', []))}",
                "  providers="
                + ", ".join(research.get("providers_used", [])),
                f"  suggestions={len(suggested)} approved={len(approved)}",
                # Each kind of evidence is reported on its own: a supported
                # book identity or an attested English term is not proof of a
                # Persian rendering, and nothing is approved without the user.
                "  authority: identity_supported="
                + str(sum(bool(term.get("identity_supported")) for term in suggested))
                + " english_term_attested="
                + str(sum(bool(term.get("term_supported")) for term in suggested))
                + " exact_english_evidence_quote="
                + str(sum(bool(term.get("exact_evidence_quote")) for term in suggested))
                + " persian_option_quote_present="
                + str(sum(bool(term.get("persian_option_quote_present")) for term in suggested))
                + " persian_semantic_accuracy=unverified"
                + f" user_approved={len(approved)}"
                + " malformed_persian_withheld="
                + str(sum(
                    bool(term.get("target_withheld_reason"))
                    for term in research.get("terms", []) if isinstance(term, dict)
                )),
                f"  source_family_candidates={len(candidates)}",
                "  legacy_snapshot_approved_entries="
                + str(len((book_term_snapshot or {}).get("applied", []))),
                "  curated_conflicts="
                + str((book_term_snapshot or {}).get("conflicts", [])),
                f"  context={research.get('book_context', '')}",
                "",
            ])
            for term in candidates[:30]:
                lines.append(
                    "  REVIEW TERM FAMILY: source={source!r} count={count} "
                    "status={status} evidence={evidence!r}".format(
                        source=term.get("source", ""),
                        count=term.get("source_count", 0),
                        status=term.get("status", "candidate"),
                        evidence=str(term.get("source_evidence", ""))[:200],
                    )
                )
        if structure_audit is not None:
            lines.extend([
                "PDF Structure:",
                f"  recurrent_furniture_removed="
                f"{structure_audit.get('removed_furniture_count', 0)}",
                f"  table_blocks_detected="
                f"{structure_audit.get('table_block_count', 0)}",
                f"  structure_version={structure_audit.get('structure_version', 1)}",
                f"  canonical_chapter_headings="
                f"{structure_audit.get('canonical_chapter_headings', 0)}",
                f"  chapter_heading_duplicates_removed="
                f"{structure_audit.get('chapter_heading_duplicates_removed', 0)}",
                f"  rotated_table_pages="
                f"{structure_audit.get('rotated_table_pages', [])}",
                f"  reading_order_modes="
                f"{structure_audit.get('reading_order_modes', {})}",
                f"  recurrence_minimum_pages="
                f"{structure_audit.get('recurrence_minimum_pages', 0)}",
                "  complex_tables=preserved in reading order; manual DOCX "
                "formatting may be required",
                "",
            ])
        original_audit = db.get_job_artifact(job_id, "english_original_audit")
        if original_audit is not None:
            lines.extend([
                "English-original audit:",
                f"  authorized={original_audit.get('authorized_count', 0)} kept={original_audit.get('kept_authorized', 0)}",
                f"  unauthorized_removed={original_audit.get('removed_unauthorized_count', 0)} duplicates_removed={original_audit.get('removed_duplicate_count', 0)}",
                f"  citations_preserved={original_audit.get('preserved_citation_count', 0)}",
                "  source_grounded_preserved="
                f"{original_audit.get('preserved_source_grounded_count', 0)} "
                "ungrounded_review="
                f"{original_audit.get('unapproved_ungrounded_count', 0)}",
                f"  audit_passes={original_audit.get('pass_count', 1)} "
                "final_stage="
                f"{original_audit.get('final_reconciliation_stage', 'legacy')}",
                "",
            ])
        anchor_audit = db.get_job_artifact(
            job_id, "english_original_anchor_audit"
        )
        if anchor_audit is not None:
            lines.extend([
                "English-original anchors:",
                f"  anchored={anchor_audit.get('anchored_count', 0)} "
                f"inserted={anchor_audit.get('inserted_count', 0)} "
                f"paired_repaired={anchor_audit.get('paired_repair_count', 0)} "
                f"repositioned={anchor_audit.get('repositioned_count', 0)} "
                f"ambiguous={anchor_audit.get('ambiguous_count', 0)} "
                f"missing_target={anchor_audit.get('missing_target_count', 0)} "
                f"citation_only={anchor_audit.get('citation_only_count', 0)} "
                f"nested_suppressed={anchor_audit.get('overlap_suppressed_count', 0)}",
            ])
            for missing in anchor_audit.get("missing_targets", []) or []:
                lines.append(
                    "  MISSING TARGET: paragraph={paragraph} source={source!r} "
                    "target={target!r} category={category} reason={reason}".format(
                        paragraph=missing.get("paragraph_index"),
                        source=missing.get("source", ""),
                        target=missing.get("target", ""),
                        category=missing.get("category", ""),
                        reason=missing.get("reason", ""),
                    )
                )
            lines.append("")
        citation_audit = db.get_job_artifact(job_id, "citation_format_audit")
        if citation_audit is not None:
            lines.extend([
                "Citation formatting:",
                f"  adjacent_originals_normalized="
                f"{citation_audit.get('normalized_count', 0)}",
                "",
            ])
        orthography_audit = db.get_job_artifact(
            job_id, "persian_orthography_audit"
        )
        if orthography_audit is not None:
            lines.extend([
                "Persian orthography:",
                f"  final_safe_edits={orthography_audit.get('edit_count', 0)}",
                f"  remaining_deterministic_issues="
                f"{orthography_audit.get('remaining_issue_count', 0)}",
                "  coverage=deterministic patterns only; ambiguous forms are "
                "not auto-classified",
                "",
            ])
        protocol_audit = db.get_job_artifact(
            job_id, "protocol_integrity_audit"
        )
        if protocol_audit is not None:
            lines.extend([
                "Model protocol integrity:",
                f"  safe_wrappers_removed="
                f"{protocol_audit.get('safe_edit_count', 0)}",
                f"  remaining_artifacts="
                f"{protocol_audit.get('remaining_artifact_count', 0)}",
                "",
            ])
        final_text_audit = db.get_job_artifact(
            job_id, "final_text_quality_audit"
        )
        if final_text_audit is not None:
            lines.extend([
                "Final assembled-text audit:",
                f"  language_findings="
                f"{final_text_audit.get('language_finding_count', 0)}",
                f"  unresolved_identifiers="
                f"{final_text_audit.get('unresolved_identifier_count', 0)}",
                f"  report_only_findings="
                f"{final_text_audit.get('report_only_finding_count', 0)}",
                "  policy=evidence only; unexplained foreign prose is retained for "
                "review, while exact source identifiers are restored deterministically",
            ])
            for finding in final_text_audit.get("report_only_findings", []) or []:
                lines.append(
                    "  REVIEW (report only): paragraph={paragraph} check={check} "
                    "span={span!r}".format(
                        paragraph=finding.get("paragraph_index"),
                        check=finding.get("check_id", ""),
                        span=finding.get("target_span", finding.get("text", "")),
                    )
                )
            for finding in final_text_audit.get("paragraph_findings", []) or []:
                tokens = [
                    item.get("token", "")
                    for item in finding.get("unexpected_latin", []) or []
                ]
                lines.append(
                    f"  REVIEW: paragraph={finding.get('paragraph_index')} "
                    f"unexpected_latin={tokens} "
                    f"mixed={finding.get('mixed_script_artifacts', [])} "
                    f"repeated={finding.get('repeated_word_artifacts', [])} "
                    f"foreign_scripts={finding.get('foreign_script_artifacts', [])} "
                    f"markup={finding.get('markup_wrapper_artifacts', [])} "
                    f"parentheses={finding.get('parenthesis_artifacts', [])} "
                    f"detached_ezafe={finding.get('detached_ezafe_artifacts', [])} "
                    f"spaced_optional_plural={finding.get('spaced_optional_plural_artifacts', [])} "
                    f"unbalanced_dashes={finding.get('unbalanced_explanatory_dash_artifacts', [])}"
                )
            for finding in final_text_audit.get("unresolved_identifiers", []) or []:
                lines.append(
                    f"  IDENTIFIER MISSING: paragraph={finding.get('paragraph_index')} "
                    f"values={finding.get('missing', [])}"
                )
            lines.append("")
        all_events = db.get_chunk_events(job_id)
        all_chunks = db.get_chunks(job_id)
        from tarjomeh.core.evidence_audit import extra_final_refinement_evidence, narrow_release_reporting
        from tarjomeh.glossary.book_review import book_term_review_evidence

        term_evidence = book_term_review_evidence(
            db.get_job_artifact(job_id, "book_term_review_v1") or {}, all_events, all_chunks
        )
        lines.extend([
            "Book-Term Approval Evidence (current review record):",
            "  approved_proposals=" + str(term_evidence["approved_proposal_count"]),
            "  ticked_occurrences=" + str(term_evidence["ticked_occurrence_count"]),
            "  scoped_paragraphs=" + str(term_evidence["scoped_paragraph_count"]),
            "  lexically_present_paragraph_terms="
            + str(term_evidence["lexically_present_paragraph_term_count"]),
            "  Semantic accuracy still requires source-based human review.",
            "  Authority: mandatory in proven paragraphs only; advice elsewhere is non-binding.",
            "",
        ])
        for item in term_evidence.get("nested_source_matches", []):
            lines.append(
                "  Nested source match (report only): " + json.dumps(item, ensure_ascii=False)
            )
        for item in term_evidence.get("original_introduction_notes", []):
            lines.append("  Original introduction (report only): " + json.dumps(item, ensure_ascii=False))
        lines.extend([
            "Withheld Book-Term Proposals (report only; no approval authority):",
            "  recording_status=" + term_evidence["withheld_recording_status"],
            "  count=" + str(term_evidence["withheld_proposal_count"]),
        ])
        for item in term_evidence["withheld_proposals"]:
            lines.append("  " + json.dumps(item, ensure_ascii=False))
        lines.append("")
        lines.extend([
            "Bounded Local / Post-Rollback Evidence (recorded only):",
            "  " + json.dumps(narrow_release_reporting(all_events, all_chunks), ensure_ascii=False),
            "",
        ])
        extra_evidence = extra_final_refinement_evidence(
            db.get_job_artifact(job_id, "extra_final_refinement_v1") or {},
            all_events, int(translation_config.get("extra_final_refine_attempts", 0)),
        )
        lines.extend([
            "Extra Final Repair Accounting:",
            "  Subset of total physical attempts below; do not add these counts again.",
            "  consumed_chunks=" + str(extra_evidence["consumed_chunk_count"]),
            "  active=" + json.dumps(extra_evidence["active"], ensure_ascii=False),
            "  lifetime=" + json.dumps(extra_evidence["lifetime"], ensure_ascii=False),
            "  budget_violations=" + str(extra_evidence["budget_violations"]),
            "",
        ])
        for event in extra_evidence.get("outcomes", []):
            if event.get("event_type") == "extra_final_refinement_completed":
                payload = event.get("payload", {})
                lines.append(
                    f"  chunk={event.get('chunk_index')} "
                    "after_actionable_count_raw="
                    f"{payload.get('after_actionable_count_raw', 'unavailable')} "
                    "after_actionable_count="
                    f"{payload.get('after_actionable_count', 'unavailable')} "
                    "count_excluded_unchanged_issue_ids="
                    f"{payload.get('count_excluded_unchanged_issue_ids', 'unavailable')}"
                )
        events_by_chunk: dict[int, list[dict[str, Any]]] = {}
        for event in all_events:
            events_by_chunk.setdefault(int(event["chunk_index"]), []).append(event)
        current_events_by_chunk: dict[int, list[dict[str, Any]]] = {}
        for chunk_index, chunk_events in events_by_chunk.items():
            last_start = 0
            for index, event in enumerate(chunk_events):
                if event.get("event_type") == "chunk_started":
                    last_start = index
            current_events_by_chunk[chunk_index] = chunk_events[last_start:]
        current_events = [
            event
            for chunk_events in current_events_by_chunk.values()
            for event in chunk_events
        ]
        from tarjomeh.core.evidence_audit import refiner_recovery_reporting

        lines.extend([
            "Refiner JSON Recovery Diagnostics (report only; physical sends are subsets of totals):",
            "  active=" + json.dumps(refiner_recovery_reporting(current_events), ensure_ascii=False),
            "  lifetime=" + json.dumps(refiner_recovery_reporting(all_events), ensure_ascii=False),
            "",
        ])

        def operation_counts(events: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
            counts: dict[str, dict[str, Any]] = {}
            for event in events:
                if event.get("event_type") != "llm_call_attempt":
                    continue
                payload = event.get("payload", {}) or {}
                name = str(payload.get("operation") or "unknown")
                row = counts.setdefault(name, {
                    "attempts": 0, "failures": 0,
                    "served_models": set(), "requested_models": set(),
                })
                row["attempts"] += 1
                row["failures"] += not bool(payload.get("success"))
                served = payload.get("response_model")
                if served:
                    row["served_models"].add(str(served))
                requested = payload.get("model")
                if requested:
                    row["requested_models"].add(str(requested))
            return counts

        active_operations = operation_counts(current_events)
        lifetime_operations = operation_counts(all_events)
        lines.append(
            "Physical attempt totals: active="
            + str(sum(row["attempts"] for row in active_operations.values()))
            + " lifetime=" + str(sum(row["attempts"] for row in lifetime_operations.values()))
            + " (completed attempt records; not all successful; starts excluded)"
        )
        lines.append(
            "Critique/refinement/readability detail lines are recorded events, not a call count; "
            "cached or re-logged reviews must not be added as requests."
        )
        lines.append("LLM attempts by operation (completed attempts; starts excluded):")
        for name in sorted(set(active_operations) | set(lifetime_operations)):
            active = active_operations.get(name, {})
            lifetime = lifetime_operations.get(name, {})
            lines.append(
                "  {name}: active={active} active_failures={active_failures} "
                "lifetime={lifetime} lifetime_failures={lifetime_failures} "
                "served_models={served_models} requested_models={requested_models}".format(
                    name=name,
                    active=active.get("attempts", 0),
                    active_failures=active.get("failures", 0),
                    lifetime=lifetime.get("attempts", 0),
                    lifetime_failures=lifetime.get("failures", 0),
                    served_models=sorted(lifetime.get("served_models", set())),
                    requested_models=sorted(lifetime.get("requested_models", set())),
                )
            )
        lines.append("")

        reached_positions = [
            int(value) for value in
            (chapter_checkpoints or {}).get("reached_positions", [])
        ]
        latest_checkpoint = max(reached_positions, default=0)
        later_chunks_advanced = any(
            int((chunk.get("metadata") or {}).get("chapter_position", 0) or 0)
            > latest_checkpoint
            and chunk.get("status") != "pending"
            for chunk in all_chunks
        ) if latest_checkpoint else False
        intentional_checkpoint = bool(
            job.get("status") == "paused"
            and latest_checkpoint
            and not later_chunks_advanced
        )

        consistency_events = [
            event for event in current_events
            if event["event_type"] == "terminology_consistency_advisory"
        ]
        from tarjomeh.glossary.book_recommendations import recommendation_evidence

        optional_consistency = recommendation_evidence(
            current_events, all_chunks,
            (db.get_job_artifact(job_id, "canonical_chunk_paragraphs_v1") or {}).get("chunks", {}),
        )
        lines.extend([
            "Optional book-term wording consistency (report only):",
            "  No issue, REVIEW, memory/style penalty or automatic correction from non-use.",
            "  Lexical presence does not verify meaning or repeated-occurrence alignment.",
            "  normalization=" + optional_consistency["normalization"],
            "  count_scope=" + optional_consistency["count_scope"],
            "  occurrence_counts=" + json.dumps(optional_consistency["occurrence_counts"]),
        ])
        for location in optional_consistency["locations"]:
            if (location["presence"] != "lexically_present"
                    or location["occurrence_usage"] == "not_proven_for_repeated_source"):
                lines.append("  " + json.dumps(location, ensure_ascii=False))
        for deferred in optional_consistency["deferred"]:
            lines.append("  advice unavailable: " + json.dumps(deferred, ensure_ascii=False))
        lines.append("")
        consistency_issues = [
            issue
            for event in consistency_events
            for issue in (event.get("payload", {}).get("inconsistencies", []) or [])
        ]
        if consistency_events:
            lines.extend([
                "Terminology consistency (advisory):",
                f"  checked={sum(int(event.get('payload', {}).get('checked_count', 0) or 0) for event in consistency_events)}",
                f"  unresolved={len(consistency_issues)}",
                "  policy=review evidence only; no automatic rewrite",
            ])
            for issue in consistency_issues[:20]:
                lines.append(
                    f"  REVIEW: source={issue.get('source')!r} "
                    f"expected={issue.get('expected')!r}"
                )
            lines.append("")

        review_reasons: set[str] = set()
        if (
            anchor_audit is not None
            and int(anchor_audit.get("missing_target_count", 0) or 0) > 0
        ):
            review_reasons.add("first_occurrence_target_missing")
        if intentional_checkpoint:
            review_reasons.add("checkpoint_partial")
        elif job.get("status") != "completed":
            review_reasons.add(f"job_{job.get('status')}")
        if any(chunk.get("status") == "needs_review" for chunk in all_chunks):
            review_reasons.add("chunk_needs_review")
        if not intentional_checkpoint and any(
            chunk.get("status") not in {"completed", "needs_review"}
            for chunk in all_chunks
        ):
            review_reasons.add("incomplete_chunk")
        review_event_reasons = {
            "qa_unavailable": "qa_unavailable",
            "glossary_needs_review": "glossary_needs_review",
            "integrity_final_failed": "integrity_final_failed",
            "language_quality_review": "final_language_quality_risk",
            "chunk_review_required": "explicit_chunk_review_reason",
            "paragraph_identity_degraded": "paragraph_alignment_reconstructed",
        }
        for event in current_events:
            reason = review_event_reasons.get(event["event_type"])
            if reason:
                review_reasons.add(reason)
        if final_text_audit and final_text_audit.get("review_required"):
            review_reasons.add("final_text_quality_risk")

        # Item 19. Structural-audit findings are reported for every
        # classification, but only two of the four are actionable. A source that
        # contradicts itself is preserved and NOTED, so it must never create
        # review load, and neither may "cannot be established".
        structure_counts: dict[str, int] = {}
        structure_findings: list[dict[str, Any]] = []
        actionable_structure = {
            "translation_structure_mismatch",
            "unauthorized_source_correction",
        }
        for event in current_events:
            if event["event_type"] != "structure_audit":
                continue
            for finding in event.get("payload", {}).get("findings", []) or []:
                if isinstance(finding, dict):
                    structure_findings.append({
                        "chunk_index": event.get("chunk_index"),
                        **finding,
                    })
                classification = str(finding.get("classification", "unknown"))
                structure_counts[classification] = (
                    structure_counts.get(classification, 0) + 1
                )
        for classification in sorted(structure_counts):
            if classification in actionable_structure:
                review_reasons.add(classification)

        # Corruption that was reconstructed from an unambiguous source needs no
        # human at all; only what was deferred does.
        corruption_repaired = 0
        corruption_deferred = 0
        for event in current_events:
            if event["event_type"] != "unicode_corruption_repair":
                continue
            payload = event.get("payload", {}) or {}
            corruption_repaired += int(payload.get("repaired", 0) or 0)
            corruption_deferred += int(payload.get("left_for_review", 0) or 0)
        if corruption_deferred:
            review_reasons.add("unicode_corruption_unresolved")
        missing_output = any(
            "translation" in chunk
            and chunk.get("status") in {"completed", "needs_review"}
            and not str(chunk.get("translation") or "").strip()
            for chunk in all_chunks
        )
        incomplete_output = not intentional_checkpoint and any(
            chunk.get("status") not in {"completed", "needs_review"}
            for chunk in all_chunks
        )
        content_fail = bool(
            missing_output
            or incomplete_output
            or job.get("status") in {"failed", "paused_error"}
        )
        quality_fail = any(
            event["event_type"] == "integrity_final_failed"
            for event in current_events
        ) or bool(
            final_text_audit
            and int(final_text_audit.get("unresolved_identifier_count", 0) or 0) > 0
        )
        if missing_output:
            review_reasons.add("missing_output")
        substantive_review_reasons = review_reasons - {"checkpoint_partial"}
        if content_fail:
            verdict_status = "content_fail"
        elif quality_fail:
            verdict_status = "quality_fail"
        elif intentional_checkpoint and substantive_review_reasons:
            verdict_status = "partial_checkpoint_review"
        elif intentional_checkpoint:
            verdict_status = "partial_checkpoint"
        elif review_reasons:
            verdict_status = "review_required"
        else:
            verdict_status = "pass"
        verdict_labels = {
            "pass": "PASS",
            "review_required": "REVIEW REQUIRED",
            "quality_fail": "QUALITY FAIL",
            "content_fail": "CONTENT FAIL",
            "partial_checkpoint": "PARTIAL CHECKPOINT",
            "partial_checkpoint_review": "PARTIAL CHECKPOINT - REVIEW REQUIRED",
        }
        lines.extend([
            "QA Verdict:",
            "  status=" + verdict_status,
            "  classification=" + verdict_labels[verdict_status],
            "  reasons=" + (
                ", ".join(sorted(review_reasons)) if review_reasons else "none"
            ),
            "",
        ])

        if structure_counts or corruption_repaired or corruption_deferred:
            lines.append("Structural and Unicode audit:")
            for classification in sorted(structure_counts):
                actionable = classification in actionable_structure
                lines.append(
                    f"  {classification}={structure_counts[classification]}"
                    + ("  (review required)" if actionable else "  (note only)")
                )
            for finding in structure_findings[:20]:
                details = finding.get("details", {}) or {}
                lines.append(
                    "  EVIDENCE: chunk={chunk} check={check} class={classification} "
                    "source={source!r} candidate={candidate!r}".format(
                        chunk=finding.get("chunk_index"),
                        check=finding.get("check_id", ""),
                        classification=finding.get("classification", ""),
                        source=str(details.get("source_excerpt", ""))[:240],
                        candidate=str(details.get("candidate_excerpt", ""))[:240],
                    )
                )
            if corruption_repaired or corruption_deferred:
                lines.append(
                    f"  unicode_repaired_from_source={corruption_repaired}"
                    "  (no review needed)"
                )
                lines.append(
                    f"  unicode_left_for_review={corruption_deferred}"
                    + ("  (review required)" if corruption_deferred else "")
                )
            lines.append("")

        for chunk in all_chunks:
            idx = int(chunk["chunk_index"])
            # A resumed chunk can have obsolete generations. The verdict already
            # uses the latest generation; render the same slice in its details.
            chunk_events = current_events_by_chunk.get(idx, [])
            lines.append(f"Chunk {idx} [{chunk['status']}]")
            for event in chunk_events:
                payload = event["payload"]
                if event["event_type"] == "translation_prompt_composition":
                    lines.append(
                        "  Translation prompt: chars={chars} estimated_tokens={tokens} "
                        "research={research} term_review={review}".format(
                            chars=payload.get("total_chars"),
                            tokens=payload.get("total_estimated_tokens"),
                            research=payload.get("book_research_enabled"),
                            review=payload.get("book_term_review_mode", "off"),
                        )
                    )
                    for name, size in sorted((payload.get("components") or {}).items()):
                        lines.append(
                            f"    {name}: chars={size.get('chars')} "
                            f"estimated_tokens={size.get('estimated_tokens')}"
                        )
                if event["event_type"] == "llm_call_attempt" and (
                    payload.get("recovery") or not payload.get("success", False)
                ):
                    lines.append(
                        f"  LLM attempt: operation={payload.get('operation')} "
                        f"attempt={payload.get('attempt')}/{payload.get('max_attempts')} "
                        f"success={payload.get('success')} "
                        f"finish={payload.get('finish_reason')} "
                        f"failure={payload.get('failure_reason', '')} "
                        f"model={payload.get('model')} "
                        f"response_model={payload.get('response_model', '')} "
                        f"max_tokens={payload.get('max_tokens')} "
                        f"prompt_tokens={payload.get('prompt_tokens', 0)} "
                        f"prompt_hash={str(payload.get('prompt_sha256', ''))[:12]} "
                        f"tokens={payload.get('completion_tokens', 0)}"
                    )
                    preflight = payload.get("preflight_calculation") or {}
                    if preflight:
                        lines.append(
                            "    Preflight budget: answer={answer} reasoning={reasoning} "
                            "evidence={evidence} samples={samples} "
                            "calculated={calculated} applied={applied} ceiling={ceiling}".format(
                                answer=preflight.get("answer_headroom_tokens"),
                                reasoning=preflight.get("reasoning_headroom_tokens"),
                                evidence=preflight.get("reasoning_evidence"),
                                samples=preflight.get("history_samples"),
                                calculated=preflight.get("calculated_max_tokens"),
                                applied=preflight.get("applied_max_tokens"),
                                ceiling=preflight.get("configured_ceiling"),
                            )
                        )
                    calculation = payload.get("recovery_calculation") or {}
                    if calculation:
                        lines.append(
                            "    Recovery budget: answer={answer} reasoning={reasoning} "
                            "calculated={calculated} applied={applied} "
                            "ceiling={ceiling} multiplier={multiplier}".format(
                                answer=calculation.get("answer_headroom_tokens"),
                                reasoning=calculation.get("reasoning_headroom_tokens"),
                                calculated=calculation.get("calculated_max_tokens"),
                                applied=calculation.get("applied_max_tokens"),
                                ceiling=calculation.get("configured_ceiling"),
                                multiplier=calculation.get("uncertainty_multiplier"),
                            )
                        )
                elif event["event_type"] == "translation_adaptive_split":
                    lines.append(
                        f"  Adaptive recovery: parts={payload.get('part_count')} "
                        f"reason={payload.get('reason')}"
                    )
                elif event["event_type"] == "translation_recovery_part":
                    lines.append(
                        f"  Recovery part {payload.get('segment_id')}: "
                        f"attempt={payload.get('validation_attempt')} "
                        f"strict={payload.get('strict_target_only')} "
                        f"source={payload.get('source_chars')} "
                        f"output={payload.get('output_chars')} "
                        f"ratio={payload.get('size_ratio')} "
                        f"valid={payload.get('valid')} "
                        f"errors={payload.get('errors', [])}"
                    )
                elif event["event_type"] == "translation_recovery_assembly_rejected":
                    lines.append(
                        "  RECOVERY ASSEMBLY REJECTED: "
                        f"blocking={payload.get('blocking_count')} "
                        f"action={payload.get('action')}"
                    )
                elif event["event_type"] in {
                    "paragraph_protocol_checked", "paragraph_protocol_repair"
                }:
                    lines.append(
                        f"  Paragraph identity: stage={payload.get('stage')} "
                        f"valid={payload.get('valid')} "
                        f"errors={payload.get('errors', [])}"
                    )
                elif event["event_type"] == "memory_update_policy":
                    lines.append(
                        "  Memory update: short_term={short} trust={trust} "
                        "continuity_retained={continuity} long_term_reliable={long} "
                        "long_term_trust={long_trust} style_sample={style} "
                        "structure_eligible={structure} quality_approved={quality} "
                        "reasons={reasons}".format(
                            short=payload.get("short_term_added"),
                            trust=payload.get("short_term_trust", "legacy"),
                            continuity=payload.get("continuity_retained", True),
                            long=payload.get("long_term_reliable"),
                            long_trust=payload.get("long_term_trust", "legacy"),
                            style=payload.get("style_sample_added"),
                            structure=payload.get("structure_eligible"),
                            quality=payload.get("quality_approved"),
                            reasons=payload.get("reliability_reasons", []),
                        )
                    )
                elif event["event_type"] == "bilingual_summary_memory_policy":
                    lines.append(
                        "  Summary memory: trust={trust} context_retained={retained} "
                        "authority={authority} contributing_chunks={chunks} "
                        "reasons={reasons}".format(
                            trust=payload.get("input_trust", "advisory_inputs"),
                            retained=payload.get("context_retained", True),
                            authority=payload.get(
                                "authority", "argument_orientation_only"
                            ),
                            chunks=payload.get("contributing_chunks", 0),
                            reasons=payload.get("trust_reasons", []),
                        )
                    )
                elif event["event_type"] == "critique_completed":
                    scores = payload.get("scores", {})
                    diagnostic = payload.get("diagnostic_evidence")
                    lines.append(
                        "    Score/grounding diagnostics (report only): "
                        + (json.dumps(diagnostic, ensure_ascii=False)
                           if diagnostic is not None else "unavailable in historical event")
                    )
                    lines.append(
                        "  Critique: valid={valid} attempts={attempts} avg={average} accuracy={accuracy} fluency={fluency} "
                        "terminology={terminology} register={register} issues={issues} "
                        "blocking={blocking}".format(
                            valid=payload.get("valid", True),
                            attempts=payload.get("attempts", 1),
                            average=scores.get("average"),
                            accuracy=scores.get("accuracy"),
                            fluency=scores.get("fluency"),
                            terminology=scores.get("terminology"),
                            register=scores.get("register"),
                            issues=payload.get("issue_count"),
                            blocking=payload.get("blocking_issue_count", 0),
                        )
                    )
                    routed_minor_count = payload.get(
                        "high_confidence_minor_refinement_count", 0
                    )
                    if routed_minor_count:
                        lines.append(
                            "    High-confidence semantic minor routed for "
                            f"bounded refinement: {routed_minor_count} "
                            f"issue(s) {payload.get('high_confidence_minor_refinement_issue_ids', [])}"
                        )
                    for issue in payload.get("issue_details", []):
                        lines.append(
                            "    MQM {issue_id}: {severity}/{category} "
                            "confidence={confidence}".format(
                                issue_id=issue.get("issue_id"),
                                severity=issue.get("severity"),
                                category=issue.get("category"),
                                confidence=issue.get("confidence"),
                            )
                        )
                        lines.append(
                            f"      Source: {issue.get('source_quote', '')}"
                        )
                        lines.append(
                            "      Current: "
                            f"{issue.get('current_persian_quote', '')}"
                        )
                        lines.append(
                            "      Suggested: "
                            f"{issue.get('suggested_correction', '')}"
                        )
                        if issue.get("source_segment_id"):
                            lines.append(
                                "      Segment: "
                                f"{issue.get('source_segment_id')}"
                            )
                        for risk in issue.get("risk_flags", []) or []:
                            lines.append(
                                "      Concept risk: "
                                f"{risk.get('term')} ({risk.get('reason')})"
                            )
                elif event["event_type"] == "high_risk_concepts_flagged":
                    lines.append(
                        f"  Concept review queue: {payload.get('count', 0)} "
                        "non-blocking item(s)"
                    )
                    for concept in payload.get("concepts", []):
                        lines.append(
                            "    "
                            f"{concept.get('source_segment_id')}: "
                            f"{concept.get('term')} [{concept.get('reason')}]"
                        )
                elif event["event_type"] == "refinement_completed":
                    lines.append(
                        f"  Refinement: stage={payload.get('stage', 'ordinary_refinement')} "
                        f"iteration={payload.get('iteration', 'not_applicable')} "
                        f"decision={payload.get('decision', 'per_issue')} "
                        f"before={payload.get('before_chars', 'not_recorded')} "
                        f"after={payload.get('after_chars', 'not_recorded')}"
                    )
                    lines.append(
                        f"    Commit: mode={payload.get('commit_mode', 'legacy')} "
                        f"committed_issues={payload.get('committed_edit_count', 0)} "
                        f"candidate_integrity={payload.get('candidate_integrity_accepted')}"
                    )
                    if payload.get("rationale"):
                        lines.append(f"    Rationale: {payload.get('rationale')}")
                    for decision in payload.get("issue_decisions", []):
                        lines.append(
                            f"    Decision {decision.get('issue_id')}: "
                            f"{decision.get('decision')} -> "
                            f"{decision.get('resulting_span')} "
                            f"[commit={decision.get('commit_status', 'legacy')}; "
                            f"integrity={decision.get('integrity_status', 'legacy')}]"
                        )
                        if decision.get("rationale"):
                            lines.append(
                                f"      {decision.get('rationale')}"
                            )
                        for key in ("coherent_term_admission", "term_admission"):
                            evidence = decision.get(key)
                            if evidence is not None:
                                lines.append(
                                    f"      {key} (report only): "
                                    + json.dumps(evidence, ensure_ascii=False)
                                )
                elif event["event_type"] == "critique_needs_review":
                    raw_reasons = payload.get("reason_codes", []) or []
                    reason_codes = (
                        [raw_reasons] if isinstance(raw_reasons, str)
                        else list(raw_reasons)
                    )
                    if not reason_codes and payload.get("reason"):
                        reason_codes = [str(payload["reason"])]
                    if not reason_codes and payload.get("review_reason"):
                        reason_codes = [str(payload["review_reason"])]
                    lines.append(
                        f"  NEEDS REVIEW: reason={','.join(reason_codes or ['legacy_unresolved'])} "
                        f"blocking={payload.get('blocking_issue_count')} "
                        f"after iteration={payload.get('iteration')}"
                    )
                    if payload.get("message"):
                        lines.append(f"    {payload.get('message')}")
                elif event["event_type"] == "persian_readability_review":
                    lines.append(
                        "  Persian readability review: "
                        f"valid={payload.get('valid')} "
                        f"issues={payload.get('issue_count', 0)} "
                        "source_grounded_matches="
                        f"{payload.get('matched_source_grounded_count', 0)} "
                        "individually_valid="
                        f"{payload.get('individually_valid_issue_count', 0)} "
                        "authority=target-only advisory"
                    )
                    if payload.get("validation_errors"):
                        lines.append(
                            f"    Validation errors: {payload['validation_errors']}"
                        )
                    if payload.get("failure_type"):
                        lines.append(
                            "    Non-blocking reviewer failure: "
                            f"{payload.get('failure_type')}"
                        )
                elif event["event_type"] in {
                    "newly_observed_unchanged_issue",
                    "edit_introduced_issue",
                    "candidate_attribution_uncertain",
                }:
                    issue = payload.get("issue", {}) or {}
                    lines.append(
                        f"  {event['event_type']}: "
                        f"source={issue.get('source_quote', '')} "
                        f"target={issue.get('current_persian_quote', '')} "
                        f"edit_blocked={payload.get('edit_blocked', False)}"
                    )
                elif event["event_type"] == "refinement_salvage_rolled_back":
                    lines.append(
                        "  Refinement salvage rolled back: "
                        f"regressions={payload.get('regression_count', 0)}; "
                        "previous integrity-valid translation retained"
                    )
                elif event["event_type"] == "glossary_compliance_final":
                    lines.append(
                        f"  Glossary: compliant={payload.get('compliant')} "
                        f"violations={payload.get('violation_count')}"
                    )
                    for violation in payload.get("violations", []):
                        lines.append(
                            "    "
                            f"{violation.get('term')} -> {violation.get('expected')} "
                            f"status={violation.get('status')}"
                        )
                    for term in payload.get("citation_exemptions", []):
                        lines.append(
                            f"    Citation preserved (not terminology): {term}"
                        )
                elif event["event_type"] == "glossary_needs_review":
                    lines.append(
                        "  GLOSSARY NEEDS REVIEW: "
                        f"violations={payload.get('violation_count')}"
                    )
                    if payload.get("message"):
                        lines.append(f"    {payload.get('message')}")
                elif event["event_type"] == "back_translation_completed":
                    diagnostics = payload.get("diagnostics", {})
                    lines.append(
                        f"  Back-translation: score={payload.get('similarity_score')} "
                        f"flagged={payload.get('flagged')} "
                        f"risks={diagnostics.get('risk_flags', [])} "
                        f"below_similarity_threshold="
                        f"{diagnostics.get('below_similarity_threshold')} "
                        f"threshold={diagnostics.get('similarity_threshold')} "
                        f"policy={diagnostics.get('similarity_policy', 'advisory_only')}"
                    )
                    if diagnostics.get("missing_entities"):
                        lines.append(
                            "    Missing entities: "
                            + ", ".join(diagnostics["missing_entities"])
                        )
                    if diagnostics.get("entities_reconciled_by_memory"):
                        lines.append(
                            "    Reconciled entities: "
                            + ", ".join(
                                f"{item.get('source')} -> {item.get('target')}"
                                for item in diagnostics["entities_reconciled_by_memory"]
                            )
                        )
                elif event["event_type"] == "integrity_edit_rejected":
                    lines.append(
                        f"  INTEGRITY REJECTED: stage={payload.get('stage')} "
                        f"blocking={payload.get('blocking_count')} prior translation retained"
                    )
                    for finding in payload.get("findings", []):
                        if finding.get("severity") == "blocking":
                            lines.append(
                                f"    {finding.get('check_id')}: {finding.get('message')}"
                            )
                elif event["event_type"] == "source_identifiers_restored":
                    lines.append(
                        f"  IDENTIFIERS RESTORED: stage={payload.get('stage')} "
                        f"repairs={payload.get('repair_count', 0)}"
                    )
                    for repair in payload.get("repairs", []) or []:
                        lines.append(
                            f"    {repair.get('before')!r} -> {repair.get('after')!r}"
                        )
                elif event["event_type"] == "integrity_final_failed":
                    lines.append(
                        f"  INTEGRITY FINAL: blocking={payload.get('blocking_count')} "
                        "chunk requires review"
                    )
                    for finding in payload.get("findings", []):
                        if finding.get("severity") == "blocking":
                            details = finding.get("details", {}) or {}
                            lines.append(
                                f"    {finding.get('check_id')}: "
                                f"{finding.get('message')} details={details}"
                            )
                elif event["event_type"] == "language_quality_review":
                    lines.append(
                        "  LANGUAGE REVIEW: objective final-language artifacts "
                        "retained for human review"
                    )
                    for finding in payload.get("unexpected_latin", []) or []:
                        lines.append(
                            f"    token={finding.get('token')!r} "
                            f"context={finding.get('context')!r}"
                        )
                    for finding in payload.get("mixed_script_artifacts", []) or []:
                        lines.append(f"    mixed_script={finding!r}")
                    for finding in payload.get("repeated_word_artifacts", []) or []:
                        lines.append(f"    repeated_word={finding!r}")
                    for finding in payload.get("foreign_script_artifacts", []) or []:
                        lines.append(f"    foreign_script={finding!r}")
                    for finding in payload.get("markup_wrapper_artifacts", []) or []:
                        lines.append(f"    markup_wrapper={finding!r}")
                    for finding in payload.get("parenthesis_artifacts", []) or []:
                        lines.append(f"    parenthesis={finding!r}")
                    for finding in payload.get("detached_ezafe_artifacts", []) or []:
                        lines.append(f"    detached_ezafe={finding!r}")
                elif event["event_type"] == "chunk_review_required":
                    reason_codes = list(payload.get("reason_codes", []) or [])
                    if not reason_codes and payload.get("reason"):
                        reason_codes = [str(payload.get("reason"))]
                    lines.append(
                        "  REVIEW REQUIRED: reasons="
                        + ", ".join(reason_codes or ["unspecified"])
                    )
                    reasons = list(payload.get("reasons", []) or [])
                    if not reasons and payload.get("reason"):
                        reasons = [{
                            "reason": payload.get("reason"),
                            "detail": payload.get("detail", ""),
                        }]
                    for reason in reasons:
                        detail = reason.get("detail")
                        lines.append(
                            "    "
                            + str(reason.get("reason", "unspecified"))
                            + (f" ({detail})" if detail else "")
                        )
                elif event["event_type"] == "qa_unavailable":
                    lines.append(
                        f"  QA UNAVAILABLE: component={payload.get('component')} "
                        f"attempts={payload.get('attempts')}"
                    )
                    if payload.get("message"):
                        lines.append(f"    {payload.get('message')}")
            lines.append("")

        report = "\n".join(lines)
        return Response(
            report.encode("utf-8-sig"),
            content_type="text/plain; charset=utf-8",
            headers={
                "Content-Disposition":
                    f'attachment; filename="{job_id}_qa_report.txt"'
            },
        )

    @app.route("/api/jobs/<job_id>/chunks/<int:chunk_index>/retranslate", methods=["POST"])
    @_require_auth
    def api_retranslate_chunk(job_id: str, chunk_index: int):
        """Retranslate a single chunk and update its DB translation."""
        from tarjomeh.core.config import TarjomehConfig
        from tarjomeh.core.pipeline import TranslationPipeline
        from tarjomeh.jobs.database import JobDatabase

        db = JobDatabase()
        job = db.get_job(job_id)
        if not job:
            return jsonify({"error": "Job not found"}), 404

        # Retranslation writes chunk rows, memory state and QA events.
        # Running it while the pipeline owns the job interleaves those writes.
        if not _try_claim_job(job_id):
            return jsonify({
                "error": "Job is busy",
                "job_id": job_id,
                "message": "A worker is already processing this job. "
                           "Pause it before retranslating a chunk.",
            }), 409

        pipeline = None
        try:
            config = TarjomehConfig.from_dict(
                job.get("config", {}),
                credential_source=app.config.get("TARJOMEH_CONFIG"),
                persisted_job=True,
            )
            pipeline = TranslationPipeline(
                config, worker_id=_job_worker_id(job_id)
            )
            translation = pipeline.retranslate_chunk(job_id, chunk_index)
        finally:
            _close_pipeline(pipeline)
            _release_job_claim(job_id)

        return jsonify({
            "status": "retranslated",
            "job_id": job_id,
            "chunk_index": chunk_index,
            "translation": translation,
        })

    @app.route("/api/jobs/<job_id>/export", methods=["POST"])
    @_require_auth
    def api_export_job(job_id: str):
        """Re-export a job from completed chunks without translating."""
        from tarjomeh.core.config import TarjomehConfig
        from tarjomeh.core.pipeline import TranslationPipeline
        from tarjomeh.jobs.database import JobDatabase

        db = JobDatabase()
        job = db.get_job(job_id)
        if not job:
            return jsonify({"error": "Job not found"}), 404

        data = request.get_json(silent=True) or {}
        scope = data.get('scope', 'complete')
        if scope not in ('complete', 'saved_prefix'):
            return jsonify({'error': 'Unknown export scope'}), 400
        fmt = data.get("format") or job.get("config", {}).get("output", {}).get("format", "docx")
        bilingual = data.get("bilingual_mode") or job.get("config", {}).get("output", {}).get("bilingual_mode")
        if not _try_claim_job(job_id, persist=(scope != 'saved_prefix')):
            return jsonify(
                {"error": "Job is busy; wait for its canonical checkpoint before exporting"}
            ), 409
        pipeline = None
        try:
            config = TarjomehConfig.from_dict(
                job.get("config", {}),
                credential_source=app.config.get("TARJOMEH_CONFIG"),
                persisted_job=True,
            )
            pipeline = TranslationPipeline(config)
            input_path = Path(job["input_path"])
            extension = "md" if fmt == "markdown" else fmt
            label = 'PARTIAL_REVIEW' if scope == 'saved_prefix' else 'reviewed'
            output_path = input_path.parent / f"{input_path.stem}_{label}.{extension}"
            options = {'saved_prefix': True} if scope == 'saved_prefix' else {}
            exported = pipeline.export_completed_job(
                job_id,
                output_path,
                output_format=fmt,
                bilingual_mode=bilingual,
                **options,
            )
        except (ValueError, RuntimeError) as exc:
            if scope != 'saved_prefix':
                raise
            from tarjomeh.core.pipeline import JobWorkerBusyError
            return jsonify({'error': str(exc)}), 409 if isinstance(exc, JobWorkerBusyError) else 422
        finally:
            _close_pipeline(pipeline)
            _release_job_claim(job_id)
        return jsonify({"status": "exported", "output_path": str(exported)})

    @app.route("/api/jobs/<job_id>/stream")
    @_require_auth
    def api_job_stream(job_id: str):
        """SSE endpoint for real-time job progress."""
        stream_queue = _progress_queues.get(job_id)

        def generate():
            q = stream_queue
            if not q:
                # Job already finished (queue cleaned up) — tell the client the
                # stream is done so its EventSource stops reconnecting.
                yield f"data: {json.dumps({'stage': 'closed'})}\n\n"
                return

            while True:
                try:
                    data = q.get(timeout=30)
                    yield f"data: {json.dumps(data)}\n\n"

                    if data.get("stage") in ("complete", "error", "paused"):
                        # Terminal event delivered — drop the queue so a
                        # reconnecting EventSource gets 'closed' and stops,
                        # instead of looping on keepalives forever.
                        _remove_progress_queue_if_current(job_id, q)
                        break
                except queue.Empty:
                    # Comment-only keepalive: keeps the connection alive without
                    # emitting a bogus "message" event to the client.
                    yield ": keepalive\n\n"

        return Response(generate(), mimetype="text/event-stream")

    @app.route("/api/jobs/<job_id>/pause", methods=["POST"])
    @_require_auth
    def api_pause_job(job_id: str):
        """Pause a running job."""
        from tarjomeh.jobs.database import JobDatabase
        db = JobDatabase()
        job = db.get_job(job_id)
        if not job:
            return jsonify({"error": "Job not found"}), 404

        pause = db.request_job_pause(job_id)
        db.log_event(job_id, "INFO", "Pause requested by user.")

        if pause.get("active_worker"):
            return jsonify({
                "status": "pausing",
                "job_id": job_id,
                "worker_id": pause.get("worker_id"),
                "message": (
                    "Pause requested. The worker will finish the current "
                    "chunk's complete quality pipeline and persist its atomic "
                    "checkpoint before pausing; no active LLM call is cancelled."
                ),
            })
        return jsonify({"status": "paused", "job_id": job_id})

    @app.route("/api/jobs/<job_id>/resume", methods=["POST"])
    @_require_auth
    def api_resume_job(job_id: str):
        """Resume a paused job."""
        from tarjomeh.jobs.database import JobDatabase, JobStatus
        db = JobDatabase()
        job = db.get_job(job_id)
        if not job:
            return jsonify({"error": "Job not found"}), 404
        if job.get("raw_status") == JobStatus.AWAITING_BOOK_TERM_REVIEW:
            return jsonify({"error": "Review book terms or Skip before resuming"}), 409

        # Claiming under a lock is what makes this safe: the old
        # check-then-submit let two concurrent POSTs both pass and both submit,
        # so two writers raced on the same chunks, memory state and output.
        if not _try_claim_job(job_id):
            db.log_event(job_id, "WARNING", "Resume requested while an existing worker was still running.")
            return jsonify({
                "error": "Job is still pausing",
                "status": "pausing",
                "job_id": job_id,
                "message": (
                    "Wait until the current chunk's complete quality pipeline "
                    "is persisted, then resume again. Active LLM calls are not "
                    "cancelled."
                ),
            }), 409

        # Update DB status to RUNNING
        db.update_job_status(job_id, JobStatus.RUNNING)
        db.log_event(job_id, "INFO", "Resume requested by user.")

        # Re-submit to executor
        worker_queue = queue.Queue()
        _progress_queues[job_id] = worker_queue

        def run_resume():
            pipeline = None
            try:
                from tarjomeh.core.config import TarjomehConfig
                from tarjomeh.core.pipeline import TranslationPipeline

                config = TarjomehConfig.from_dict(
                    job.get("config", {}),
                    credential_source=app.config.get("TARJOMEH_CONFIG"),
                    persisted_job=True,
                )
                pipeline = TranslationPipeline(
                    config, worker_id=_job_worker_id(job_id)
                )

                def progress_callback(stage: str, pct: float, message: str = "") -> None:
                    worker_queue.put({
                        "stage": stage, "progress": pct, "message": message
                    })

                result = pipeline.run(
                    input_path=Path(job["input_path"]),
                    job_id=job_id,
                    progress_callback=progress_callback,
                )

                db_after = JobDatabase()
                current_job = db_after.get_job(job_id)
                if current_job and current_job.get("status") in {
                    JobStatus.PAUSED, JobStatus.AWAITING_BOOK_TERM_REVIEW
                }:
                    worker_queue.put({
                        "stage": "paused",
                        "progress": current_job.get("pct", 0),
                        "message": "Job paused. Resume when ready.",
                    })
                    return

                worker_queue.put({
                    "stage": "complete",
                    "progress": 1.0,
                    "output_path": str(result.output_path),
                })
            except Exception as e:
                logger.exception(f"Resume job {job_id} failed: {e}")
                _record_job_failure(job_id, str(e))
                worker_queue.put({
                    "stage": "error", "progress": 0, "message": str(e)
                })
            finally:
                _close_pipeline(pipeline)
                _release_job_claim(job_id)
                _schedule_progress_queue_cleanup(job_id, worker_queue)

        try:
            future = _executor.submit(run_resume)
        except Exception:
            _release_job_claim(job_id)
            raise
        _assign_job_worker(job_id, future)

        return jsonify({"status": "resumed", "job_id": job_id}), 202

    @app.route("/api/jobs/<job_id>/download")
    @_require_auth
    def api_download(job_id: str):
        """Download translated output file."""
        from tarjomeh.jobs.database import JobDatabase
        db = JobDatabase()
        job = db.get_job(job_id)
        if not job:
            return jsonify({"error": "Job not found"}), 404
        if not job.get("output_path"):
            return jsonify({"error": "Output not ready"}), 404

        output_path = Path(job["output_path"])
        if not output_path.exists():
            return jsonify({"error": "Output file missing"}), 404

        return send_file(str(output_path.resolve()), as_attachment=True)

    @app.route("/api/jobs/<job_id>/research")
    @_require_auth
    def api_job_research(job_id: str):
        """Return the persisted, review-only book research artifact."""
        from tarjomeh.core.paragraph_protocol import split_paragraphs
        from tarjomeh.jobs.database import JobDatabase

        db = JobDatabase()
        if not db.get_job(job_id):
            return jsonify({"error": "Job not found"}), 404
        artifact = db.get_job_artifact(job_id, "book_research")
        if artifact:
            artifact = copy.deepcopy(artifact)
            chunks = db.get_chunks(job_id)
            for term in artifact.get("terms", []):
                source = str(term.get("source", "")).strip()
                if not source:
                    continue
                pattern = re.compile(
                    rf"(?<!\w){re.escape(source)}(?!\w)", re.IGNORECASE
                )
                examples = []
                for chunk in chunks:
                    if not pattern.search(str(chunk.get("text", ""))):
                        continue
                    source_parts = split_paragraphs(str(chunk.get("text", "")))
                    target_parts = split_paragraphs(str(chunk.get("translation", "")))
                    aligned = len(source_parts) == len(target_parts)
                    for paragraph_index, paragraph in enumerate(source_parts):
                        if pattern.search(paragraph):
                            examples.append({
                                "chunk_index": chunk["chunk_index"],
                                "source_excerpt": paragraph[:300],
                                "target_excerpt": (
                                    target_parts[paragraph_index][:300]
                                    if aligned else ""
                                ),
                                "alignment": "paragraph" if aligned else "unverified",
                            })
                            break
                    if len(examples) >= 2:
                        break
                term["checkpoint_examples"] = examples
        return jsonify({
            "job_id": job_id,
            "research": artifact,
            "book_term_snapshot": db.get_job_artifact(
                job_id, "book_term_snapshot_v1"
            ),
        })

    @app.route("/api/jobs/<job_id>/book-term-review", methods=["GET", "POST"])
    @_require_auth
    @_serialise_glossary_writes
    def api_book_term_review(job_id: str):
        from tarjomeh.glossary.book_review import (
            BOOK_WIDE_RECOMMENDED,
            REVIEW_VERSION,
            REVIEWED_OCCURRENCES,
            verify_ticked_occurrences,
        )
        from tarjomeh.glossary.manager import GlossaryManager
        from tarjomeh.jobs.database import JobDatabase, JobStatus

        db = JobDatabase()
        job = db.get_job(job_id)
        if not job:
            return jsonify({"error": "Job not found"}), 404
        review = db.get_job_artifact(job_id, "book_term_review_v1")
        if review is None:
            return jsonify({"error": "This job has no book-term review"}), 404
        review_version = int(review.get("review_version", 1) or 1)

        def job_curated_glossary() -> GlossaryManager:
            base = app.config.get("TARJOMEH_CONFIG")
            stored = (job.get("config") or {}).get("glossary") or {}
            primary = stored.get("path", base.glossary.path if base else "")
            extras = stored.get("paths", base.glossary.paths if base else []) or []
            curated = GlossaryManager()
            paths = [primary, *extras]
            curated.load_many([path for path in paths if path], ignore_missing=True)
            return curated

        def term_occurrences(source: str, *, include_paragraph: bool = False):
            """Recompute every body occurrence from stored chunks, or None."""
            from tarjomeh.glossary.book_review import find_term_occurrences

            index = db.get_job_artifact(job_id, "book_term_body_index_v1") or {}
            if (
                review_version not in {2, 3, 4}
                or index.get("source_sha256") != review.get("source_sha256")
            ):
                return None
            records = {
                int(record["chunk_index"]): (
                    str(record.get("text", "")), dict(record.get("metadata") or {})
                )
                for record in db.get_chunks(job_id)
            }
            return find_term_occurrences(
                source,
                list(index.get("entries", []) or []),
                records,
                include_paragraph=include_paragraph,
            )

        if request.method == "GET":
            occurrence_index = request.args.get("occurrences")
            if occurrence_index is None:
                display_review = copy.deepcopy(review)
                for term in display_review.get("proposals", []):
                    known = term_occurrences(str(term.get("source", "")))
                    if known is None:
                        continue
                    known = [item for item in known if not term.get("chapter_positions")
                             or item["chapter_position"] in term["chapter_positions"]]
                    evidence_count = sum(
                        item["paragraph_sha256"] == term.get("source_evidence_sha256")
                        for item in known
                    )
                    term["scope_counts"] = {"matched": len(known), "evidence": evidence_count,
                                            "elsewhere": len(known) - evidence_count}
                return jsonify({"job_id": job_id, "review": display_review})
            proposals = review.get("proposals", [])
            try:
                proposal = proposals[int(occurrence_index)]
            except (ValueError, IndexError, TypeError):
                return jsonify({"error": "Unknown proposal"}), 404
            occurrences = term_occurrences(
                str(proposal.get("source", "")), include_paragraph=True
            )
            if occurrences is None:
                return jsonify({
                    "error": "Occurrence review needs a review created by v10.40.3 or later"
                }), 409
            return jsonify({
                "job_id": job_id,
                "index": int(occurrence_index),
                "source": proposal.get("source", ""),
                "occurrences": occurrences,
                "count": len(occurrences),
            })
        if job.get("raw_status") != JobStatus.AWAITING_BOOK_TERM_REVIEW or review.get("phase") != "awaiting":
            return jsonify({"error": "Book-term review is no longer awaiting decisions"}), 409
        if review_version not in {1, 2, 3, REVIEW_VERSION}:
            return jsonify({"error": "Unsupported book-term review version"}), 409
        try:
            if db.get_job_source_hash(job_id) != review.get("source_sha256"):
                return jsonify({"error": "Source identity changed"}), 409
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 409
        payload = request.get_json(silent=True) or {}
        action = str(payload.get("action", ""))
        proposals = review.get("proposals", [])
        if not isinstance(proposals, list):
            return jsonify({"error": "Invalid review artifact"}), 409
        if action == "add":
            # A job-scoped term found in this book's body text; it never
            # touches the shared glossary.
            source = " ".join(str(payload.get("source", "")).split())
            target = str(payload.get("target", "")).strip()
            keep_original = payload.get("keep_original") is True
            if not source or len(source) > 120:
                return jsonify({"error": "Enter an English term (at most 120 characters)"}), 400
            if not target and (review_version >= 4 or not keep_original):
                return jsonify({"error": "Enter a Persian rendering or keep the original"}), 400
            if (
                review_version >= 4
                and keep_original
                and not re.search(r"[\u0621-\u063a\u0641-\u06d3]", target)
            ):
                return jsonify(
                    {"error": "Enter the Persian rendering; the original is kept separately"}
                ), 400
            if any(
                str(item.get("source", "")).casefold() == source.casefold()
                for item in proposals
            ):
                index = next(
                    position for position, item in enumerate(proposals)
                    if str(item.get("source", "")).casefold() == source.casefold()
                )
                return jsonify({
                    "error": f"{source} is already proposed; review that entry",
                    "index": index,
                }), 409
            occurrences = term_occurrences(source, include_paragraph=True)
            if occurrences is None:
                return jsonify({
                    "error": "Adding terms needs a review created by v10.40.3 or later"
                }), 409
            if not occurrences:
                return jsonify({"error": f"{source} does not occur in the book's body text"}), 400
            curated = job_curated_glossary()
            if any(
                entry.source.casefold() == source.casefold()
                and not entry.is_auto
                and entry.target != (source if keep_original and review_version < 4 else target)
                for entry in curated.entries
            ):
                return jsonify({"error": f"Curated glossary conflict: {source}"}), 409
            first = occurrences[0]
            proposals.append(
                {
                    "source": source,
                    "target": source if keep_original and review_version < 4 else target,
                    "english_explanation": " ".join(str(payload.get("sense", "")).split())[:300],
                    "source_evidence": str(first["paragraph"])[:500],
                    "source_evidence_sha256": first["paragraph_sha256"],
                    "source_count": len(occurrences),
                    "source_variants": [],
                    "origin": "user_added",
                    "status": "proposed",
                    "chapter_positions": [],
                    "sense_id": "",
                    "keep_original": keep_original,
                    "scope_mode": BOOK_WIDE_RECOMMENDED
                    if review_version >= 4
                    else "evidence_paragraph",
                }
            )
            review["proposals"] = proposals
        elif action == "decide":
            from tarjomeh.glossary.book_review import (
                collision_has_explicit_resolution,
                curated_conflicting_entries,
            )
            decisions = payload.get("decisions", [])
            if not isinstance(decisions, list) or not decisions:
                return jsonify({"error": "Select one or more proposals"}), 400
            if len(decisions) == len(proposals) and any(
                item.get("status") == "approved" for item in decisions
            ) and payload.get("confirm_bulk") is not True:
                return jsonify({"error": "Confirm bulk approval explicitly"}), 409
            curated = job_curated_glossary()
            updated = copy.deepcopy(proposals)
            seen: set[int] = set()
            for decision in decisions:
                if not isinstance(decision, dict) or not isinstance(decision.get("index"), int):
                    return jsonify({"error": "Invalid proposal index"}), 400
                index = decision["index"]
                if index in seen or not 0 <= index < len(updated):
                    return jsonify({"error": "Duplicate or missing proposal index"}), 400
                seen.add(index)
                status = str(decision.get("status", ""))
                if status not in {"approved", "rejected"}:
                    return jsonify({"error": "Decision must be approved or rejected"}), 400
                item = updated[index]
                source = str(item.get("source", ""))
                target = str(decision.get("target", item.get("target", ""))).strip()
                keep_original = decision.get("keep_original") is True
                if keep_original and review_version < 4:
                    target = source
                if status == "approved" and not target:
                    return jsonify({"error": f"Persian term missing for {source}"}), 400
                if (status == "approved" and review_version >= 4 and keep_original
                        and not re.search(r"[\u0621-\u063a\u0641-\u06d3]", target)):
                    return jsonify(
                        {
                            "error": f"Persian rendering missing for {source}; "
                                     "the original is separate"
                        }
                    ), 400
                if status == "approved" and curated_conflicting_entries(
                    source, target, curated.entries, item if review_version >= 4 else None,
                ):
                    return jsonify({"error": f"Curated glossary conflict: {source}"}), 409
                positions = decision.get("chapter_positions", [])
                if (not isinstance(positions, list)
                        or any(type(value) is not int or value < 1 for value in positions)):
                    return jsonify({"error": "Invalid chapter positions"}), 400
                scope_mode = str(
                    decision.get(
                        "scope_mode",
                        item.get(
                            "scope_mode",
                            BOOK_WIDE_RECOMMENDED if review_version >= 4 else "evidence_paragraph",
                        ),
                    )
                )
                allowed_scopes = {"evidence_paragraph", REVIEWED_OCCURRENCES}
                if review_version == 1:
                    # Previously saved legacy approvals still resolve unchanged;
                    # a new decision may not create another all-body mandate.
                    allowed_scopes = {"evidence_paragraph"}
                elif review_version in {3, 4}:
                    allowed_scopes.add(BOOK_WIDE_RECOMMENDED)
                if scope_mode not in allowed_scopes:
                    if scope_mode == "all_body":
                        return jsonify({
                            "error": "All-body approval is not accepted; review "
                                     "each occurrence instead"
                        }), 409
                    return jsonify({"error": "Invalid book-term scope"}), 400
                if (status == "approved" and scope_mode == "all_body"
                        and payload.get("confirm_broad_scope") is not True):
                    return jsonify({"error": "Confirm all-body scope explicitly"}), 409
                approved_occurrences = []
                if status == "approved" and scope_mode == REVIEWED_OCCURRENCES:
                    ticked = decision.get("occurrences", [])
                    if not isinstance(ticked, list) or not ticked:
                        return jsonify({
                            "error": f"Tick at least one reviewed occurrence for {source}"
                        }), 400
                    known = term_occurrences(source)
                    if known is None:
                        return jsonify({"error": "Occurrence index unavailable"}), 409
                    approved_occurrences, failure = verify_ticked_occurrences(
                        ticked, known
                    )
                    if failure:
                        return jsonify({
                            "error": f"Occurrence check failed for {source}: {failure}"
                        }), 409
                evidence_hash = str(item.get("source_evidence_sha256", ""))
                if status == "approved" and review_version in {2, 3, 4}:
                    known = term_occurrences(source)
                    unavailable = item.get("evidence_unavailable_reason")
                    if (review_version >= 4 and unavailable == "colliding_source_proposals"
                            and collision_has_explicit_resolution(index, updated, decisions)):
                        unavailable = ""
                    if unavailable or not known or (
                        scope_mode in {"evidence_paragraph", BOOK_WIDE_RECOMMENDED}
                        and not any(entry["paragraph_sha256"] == evidence_hash for entry in known)
                    ):
                        return jsonify(
                            {"error": f"No unambiguous selected-body evidence for {source}"}
                        ), 409
                if status == "approved" and (
                    len(evidence_hash) != 64
                    or any(char not in "0123456789abcdef" for char in evidence_hash)
                ):
                    return jsonify({"error": f"Missing source evidence for {source}"}), 409
                if status == "approved" and positions:
                    from tarjomeh.glossary.book_review import book_term_scope_failure

                    scope_failure = book_term_scope_failure(
                        scope_mode, positions, evidence_hash, term_occurrences(source),
                        approved_occurrences,
                    )
                    if scope_failure:
                        return jsonify({
                            "error": f"Chapter selection excludes approval evidence for {source}",
                            "index": index, **scope_failure,
                        }), 409
                item.update({
                    "status": status, "target": target if status == "approved" else "",
                    "keep_original": keep_original if status == "approved" else False,
                    "chapter_positions": sorted(set(positions)),
                    "sense_id": str(decision.get("sense_id", item.get("sense_id", "")
                                                 if review_version >= 4 else "")).strip()[:60],
                    "scope_mode": scope_mode,
                    "approved_occurrences": approved_occurrences,
                })
            review["proposals"] = updated
        elif action in {"start", "skip"}:
            review["phase"] = "started" if action == "start" else "skipped"
            if action == "skip":
                from tarjomeh.glossary.book_review import skip_pending_proposals

                review["proposals"] = skip_pending_proposals(proposals, review_version)
            if not db.complete_book_term_review(job_id, review):
                return jsonify({"error": "Book-term review changed; reload it"}), 409
            db.log_event(job_id, "INFO", f"Book-term review {review['phase']} by user.")
            return jsonify({"job_id": job_id, "review": review})
        else:
            return jsonify({"error": "Unsupported review action"}), 400
        db.save_job_artifact(job_id, "book_term_review_v1", review)
        return jsonify({"job_id": job_id, "review": review})

    @app.route(
        "/api/jobs/<job_id>/research/terms/<int:index>/<action>",
        methods=["POST"],
    )
    @_require_auth
    @_serialise_glossary_writes
    def api_job_research_term(job_id: str, index: int, action: str):
        """Review a suggestion; approval is book-scoped unless explicitly shared."""
        from tarjomeh.glossary.manager import GlossaryEntry, GlossaryManager
        from tarjomeh.jobs.database import JobDatabase

        if action not in ("approve", "reject"):
            return jsonify({"error": "action must be approve or reject"}), 400
        db = JobDatabase()
        artifact = db.get_job_artifact(job_id, "book_research")
        if artifact is None:
            return jsonify({"error": "Research artifact not found"}), 404
        terms = artifact.get("terms", [])
        if not isinstance(terms, list) or index < 0 or index >= len(terms):
            return jsonify({"error": "Research term not found"}), 404
        term = terms[index]
        if not isinstance(term, dict):
            return jsonify({"error": "Invalid research term"}), 400
        payload = request.get_json(silent=True) or {}
        scope = str(payload.get("scope", "book")).strip().lower()
        if scope not in {"book", "shared"}:
            return jsonify({"error": "scope must be book or shared"}), 400
        if action == "reject" and scope == "shared":
            return jsonify({"error": "Rejection is book-scoped"}), 400
        proposed_target = str(payload.get("target", term.get("target", ""))).strip()
        if action == "approve" and proposed_target:
            term["target"] = proposed_target

        if action == "approve":
            if (
                term.get("status") == "context_only"
                or not str(term.get("target", "")).strip()
            ):
                return jsonify({
                    "error": (
                        "This research item has no source-supported Persian target "
                        "and is context-only; it cannot be approved as terminology."
                    )
                }), 409
            path = _working_glossary_path(app.config.get("TARJOMEH_CONFIG"))
            gm = GlossaryManager()
            if path.exists():
                gm.load(path)
            source_key = str(term.get("source", "")).strip().casefold()
            curated = [
                entry for entry in gm.entries
                if entry.source.casefold() == source_key and not entry.is_auto
            ]
            if curated:
                return jsonify({
                    "error": "A curated glossary term already exists; it was not overwritten.",
                    "existing": _glossary_entry_payload(0, curated[0]),
                }), 409
            if scope == "shared":
                if payload.get("confirm_shared") is not True:
                    return jsonify({"error": "Shared approval requires explicit confirmation"}), 409
                entries = [
                    entry for entry in gm.entries
                    if entry.source.casefold() != source_key
                ]
                entries.append(GlossaryEntry(
                    source=str(term.get("source", "")).strip(),
                    target=str(term.get("target", "")).strip(),
                    context=str(term.get("context", "")).strip(),
                    domain=str(term.get("domain", "")).strip(),
                    sense=str(term.get("sense", "")).strip(),
                    author=str(term.get("author", "")).strip(),
                    glossary="book_research_approved",
                    is_auto=False,
                    include_original=False,
                ))
                _save_glossary_entries(path, entries)
            else:
                try:
                    term["source_sha256"] = db.save_book_term_decision(
                        job_id, term, "approved"
                    )
                except ValueError as exc:
                    return jsonify({"error": str(exc)}), 409
        else:
            try:
                term["source_sha256"] = db.save_book_term_decision(
                    job_id, term, "rejected"
                )
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 409

        term["status"] = "approved" if action == "approve" else "rejected"
        term["approval_scope"] = scope
        db.save_job_artifact(job_id, "book_research", artifact)
        db.log_event(
            job_id,
            "INFO",
            f"Research term {index} {term['status']}: "
            + str(term.get("source", "")),
        )
        return jsonify({"status": term["status"], "scope": scope, "term": term})

    @app.route("/api/glossary/upload", methods=["POST"])
    @_require_auth
    def api_upload_glossary():
        """Upload a custom glossary CSV."""
        if "file" not in request.files:
            return jsonify({"error": "No file provided"}), 400

        file = request.files["file"]
        if not file.filename:
            return jsonify({"error": "Must be a CSV file"}), 400

        try:
            save_path = _safe_glossary_upload_path(file.filename)
        except ValueError as e:
            return jsonify({"error": str(e)}), 400

        from tarjomeh.glossary.manager import GlossaryManager

        # Validate a staged copy, then swap it in atomically. Saving straight to
        # save_path destroyed the existing glossary whenever the replacement
        # turned out to be invalid - same filename means same path, and the
        # error branch then unlinked the destination.
        staged = save_path.with_name(f"{save_path.name}.{uuid.uuid4().hex[:8]}.part")
        file.save(str(staged))
        try:
            gm = GlossaryManager()
            gm.load(staged)
        except Exception as e:
            staged.unlink(missing_ok=True)
            return jsonify({"error": f"Invalid glossary: {e}"}), 400

        # Same directory, therefore same filesystem, therefore atomic.
        os.replace(staged, save_path)
        return jsonify({
            "status": "uploaded",
            "path": str(save_path),
            "terms": len(gm.entries),
        })

    @app.route("/api/glossary/terms", methods=["GET", "POST"])
    @_require_auth
    @_serialise_glossary_writes
    def api_glossary_terms():
        """List or add terms in the working glossary."""
        from tarjomeh.glossary.manager import GlossaryEntry, GlossaryManager

        path = _working_glossary_path(app.config.get("TARJOMEH_CONFIG"))
        gm = GlossaryManager()
        if path.exists():
            gm.load(path)

        if request.method == "GET":
            return jsonify({
                "path": str(path),
                "terms": [_glossary_entry_payload(i, e) for i, e in enumerate(gm.entries)],
            })

        data = request.get_json(silent=True) or {}
        entry = GlossaryEntry(
            source=str(data.get("source", "")).strip(),
            target=str(data.get("target", "")).strip(),
            tgt_lng=str(data.get("tgt_lng", "fa")).strip() or "fa",
            context=str(data.get("context", "")).strip(),
            domain=str(data.get("domain", "")).strip(),
            sense=str(data.get("sense", "")).strip(),
            author=str(data.get("author", "")).strip(),
            is_auto=bool(data.get("is_auto", False)),
            include_original=bool(data.get("include_original", False)),
        )
        if not entry.source or not entry.target:
            return jsonify({"error": "source and target are required"}), 400
        entries = gm.entries + [entry]
        _save_glossary_entries(path, entries)
        return jsonify({"status": "created", "term": _glossary_entry_payload(len(entries) - 1, entry)}), 201

    @app.route("/api/glossary/terms/<int:index>", methods=["PUT", "DELETE"])
    @_require_auth
    @_serialise_glossary_writes
    def api_glossary_term(index: int):
        """Update or delete a working glossary term by row index."""
        from tarjomeh.glossary.manager import GlossaryEntry, GlossaryManager

        path = _working_glossary_path(app.config.get("TARJOMEH_CONFIG"))
        gm = GlossaryManager()
        if path.exists():
            gm.load(path)
        entries = gm.entries
        if index < 0 or index >= len(entries):
            return jsonify({"error": "term index not found"}), 404

        if request.method == "DELETE":
            removed = entries.pop(index)
            _save_glossary_entries(path, entries)
            return jsonify({"status": "deleted", "term": _glossary_entry_payload(index, removed)})

        data = request.get_json(silent=True) or {}
        current = entries[index]
        entries[index] = GlossaryEntry(
            source=str(data.get("source", current.source)).strip(),
            target=str(data.get("target", current.target)).strip(),
            tgt_lng=str(data.get("tgt_lng", current.tgt_lng)).strip() or "fa",
            context=str(data.get("context", current.context)).strip(),
            domain=str(data.get("domain", current.domain)).strip(),
            sense=str(data.get("sense", current.sense)).strip(),
            author=str(data.get("author", current.author)).strip(),
            glossary=current.glossary,
            is_auto=bool(data.get("is_auto", current.is_auto)),
            include_original=bool(data.get("include_original", current.include_original)),
        )
        if not entries[index].source or not entries[index].target:
            return jsonify({"error": "source and target are required"}), 400
        _save_glossary_entries(path, entries)
        return jsonify({"status": "updated", "term": _glossary_entry_payload(index, entries[index])})

    @app.route("/api/glossary/terms/<int:index>/approve", methods=["POST"])
    @_require_auth
    @_serialise_glossary_writes
    def api_glossary_approve(index: int):
        """Approve an auto-extracted glossary term."""
        from tarjomeh.glossary.manager import GlossaryEntry, GlossaryManager

        path = _working_glossary_path(app.config.get("TARJOMEH_CONFIG"))
        gm = GlossaryManager()
        if path.exists():
            gm.load(path)
        entries = gm.entries
        if index < 0 or index >= len(entries):
            return jsonify({"error": "term index not found"}), 404

        e = entries[index]
        entries[index] = GlossaryEntry(
            source=e.source,
            target=e.target,
            tgt_lng=e.tgt_lng,
            context=e.context,
            domain=e.domain,
            sense=e.sense,
            author=e.author,
            glossary=e.glossary,
            is_auto=False,
            include_original=e.include_original,
        )
        _save_glossary_entries(path, entries)
        return jsonify({"status": "approved", "term": _glossary_entry_payload(index, entries[index])})

    @app.route("/api/glossary/download")
    @_require_auth
    def api_glossary_download():
        """Download the working glossary CSV."""
        path = _working_glossary_path(app.config.get("TARJOMEH_CONFIG"))
        if not path.exists():
            return jsonify({"error": "Working glossary not found"}), 404
        return send_file(str(path.resolve()), as_attachment=True)


def _working_glossary_path(config: Any) -> Path:
    if config is not None and hasattr(config, "glossary"):
        path = getattr(config.glossary, "path", "")
        if path:
            return Path(path)
    return Path("glossary") / "academic_political_theory.csv"


def _glossary_entry_payload(index: int, entry: Any) -> dict[str, Any]:
    return {
        "index": index,
        "source": entry.source,
        "target": entry.target,
        "tgt_lng": entry.tgt_lng,
        "context": entry.context,
        "domain": entry.domain,
        "sense": entry.sense,
        "author": entry.author,
        "glossary": entry.glossary,
        "is_auto": entry.is_auto,
        "include_original": entry.include_original,
    }


def _blocking_critique_issues(payload: dict[str, Any]) -> list[str]:
    if payload.get("force_refinement"):
        issues = [str(issue) for issue in payload.get("blocking_issues", [])]
        return issues or ["Critique forced refinement."]

    issues = payload.get("issues", []) or []
    blocking_prefixes = (
        "[MAJOR/accuracy]",
        "[CRITICAL/accuracy]",
        "[MAJOR/terminology]",
        "[CRITICAL/terminology]",
    )
    return [
        str(issue)
        for issue in issues
        if str(issue).strip().lower().startswith(tuple(p.lower() for p in blocking_prefixes))
    ]


def _save_glossary_entries(path: Path, entries: list[Any]) -> None:
    from tarjomeh.glossary.manager import _entry_to_row, _fieldnames_for_entries

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(
            fh,
            fieldnames=_fieldnames_for_entries(entries),
            extrasaction="ignore",
        )
        writer.writeheader()
        for entry in entries:
            writer.writerow(_entry_to_row(entry))


def _send_webhook(config: Any, job_id: str, status: str, error: str = "") -> None:
    """Send webhook notification for job events."""
    if not config:
        return

    webhook_url = ""
    if hasattr(config, "notifications"):
        webhook_url = getattr(config.notifications, "webhook_url", "")
    if not webhook_url:
        return

    notify_complete = getattr(config.notifications, "notify_on_complete", True)
    notify_error = getattr(config.notifications, "notify_on_error", True)

    if status == "completed" and not notify_complete:
        return
    if status == "failed" and not notify_error:
        return

    try:
        import httpx
        payload = {
            "event": f"tarjomeh.job.{status}",
            "job_id": job_id,
            "status": status,
            "timestamp": datetime.utcnow().isoformat(),
        }
        if error:
            payload["error"] = error

        httpx.post(webhook_url, json=payload, timeout=10)
    except Exception as e:
        logger.warning(f"Webhook notification failed: {e}")
