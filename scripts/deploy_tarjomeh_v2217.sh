#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

cd /opt/translate

command -v flock >/dev/null || { echo "STOPPED: flock is required."; exit 1; }
exec 9>/root/tarjomeh-deploy.lock
flock -n 9 || { echo "STOPPED: another Tarjomeh deployment is running."; exit 1; }
exec 8>/run/lock/9router-updater.lock
flock -n 8 || { echo "STOPPED: a 9router update is running."; exit 1; }

TAG="v22.17"
CONTAINER="translate_tarjomeh_1"
SERVICE="tarjomeh"
STAMP="$(date +%Y%m%d-%H%M%S)"
BACKUP_ROOT="/root/tarjomeh-backups"
BACKUP="$BACKUP_ROOT/v22.17-$STAMP"
ROLLBACK="translate_tarjomeh:rollback-v22.17-$STAMP"
CANDIDATE="translate_tarjomeh:candidate-v22.17-$STAMP"
OVERLAY_DOCKERFILE=""
DB_SNAPSHOT=""
ROUTER_EVIDENCE_READY=0

if docker compose version >/dev/null 2>&1; then
    COMPOSE=(docker compose)
else
    COMPOSE=(docker-compose)
fi

REPLACED=0
rollback_tarjomeh_on_error() {
    exit_code=$?
    [ -z "$OVERLAY_DOCKERFILE" ] || rm -f -- "$OVERLAY_DOCKERFILE"
    if [ -n "$DB_SNAPSHOT" ]; then
        rm -f -- "$DB_SNAPSHOT" "$BACKUP/jobs.db.gz"
    fi
    if [ "$REPLACED" -eq 1 ]; then
        echo "========== AUTOMATIC TARJOMEH ROLLBACK =========="
        docker rm -f "$CONTAINER" >/dev/null 2>&1 || true
        if docker image inspect "$ROLLBACK" >/dev/null 2>&1; then
            docker image tag "$ROLLBACK" translate_tarjomeh:latest
        else
            echo "ERROR: no Tarjomeh rollback image is available."
            exit "$exit_code"
        fi
        "${COMPOSE[@]}" up -d --no-deps "$SERVICE" || true
        echo "The previous Tarjomeh image was restored. 9router was not changed."
    fi
    exit "$exit_code"
}
trap rollback_tarjomeh_on_error ERR

echo "========== PRECHECK =========="
git rev-parse HEAD
git status --short
df -h /
docker ps --format "table {{.Names}}\t{{.Image}}\t{{.Status}}\t{{.Ports}}"

OTHER_TRACKED="$(
    git status --porcelain --untracked-files=no |
    grep -v '^ M glossary/academic_political_theory.csv$' || true
)"
if [ -n "$OTHER_TRACKED" ]; then
    echo "STOPPED: tracked files other than the local glossary are modified."
    printf '%s\n' "$OTHER_TRACKED"
    exit 1
fi

command -v python3 >/dev/null || { echo "STOPPED: python3 is required for SQLite backup."; exit 1; }
echo "========== VERIFY HOST JOBS BACKUP SOURCE =========="
docker inspect -f '{{json .Mounts}}' "$CONTAINER" | python3 -c '
import json
import sys

mounts = json.load(sys.stdin)
jobs = [mount for mount in mounts if mount.get("Destination") == "/app/jobs"]
if len(jobs) != 1 or jobs[0].get("Type") != "bind" or jobs[0].get("Source") != "/opt/translate/jobs":
    raise SystemExit("STOPPED: running Tarjomeh jobs bind differs from the host backup source.")
if any(mount.get("Destination") == "/app/jobs/jobs.db" for mount in mounts):
    raise SystemExit("STOPPED: a nested database mount overrides the jobs bind.")
print("Host SQLite backup source matches the running jobs bind.")
'
[ ! -L /opt/translate/jobs/jobs.db ] || { echo "STOPPED: jobs.db is a symlink."; exit 1; }

if ! ACTIVE_JOBS="$(
    docker exec -i "$CONTAINER" python - <<'PY'
import sqlite3
db = sqlite3.connect("file:/app/jobs/jobs.db?mode=ro", uri=True)
rows = db.execute(
    "SELECT id,status FROM jobs WHERE status IN ('pending','running','processing','pausing','resuming')"
).fetchall()
for job_id, status in rows:
    print(job_id, status)
if db.execute("SELECT 1 FROM sqlite_master WHERE name='job_workers' AND type='table'").fetchone():
    for job_id, stage, state in db.execute(
        "SELECT job_id,stage,state FROM job_workers WHERE state IN ('active','pausing')"
    ):
        print(job_id, "worker_lease", stage, state)
PY
)"; then
    echo "STOPPED: could not verify active Tarjomeh jobs."
    exit 1
fi
if [ -n "$ACTIVE_JOBS" ]; then
    echo "STOPPED: an active job must finish or pause before deployment."
    printf '%s\n' "$ACTIVE_JOBS"
    exit 1
fi

router_runtime_identity() {
    docker inspect 9router | python3 -c '
import json
import sys

rows = json.load(sys.stdin)
if not isinstance(rows, list) or len(rows) != 1:
    raise SystemExit("STOPPED: expected one 9router inspect record.")
row = rows[0]
mounts = row.get("Mounts")
if not isinstance(mounts, list) or not all(isinstance(item, dict) for item in mounts):
    raise SystemExit("STOPPED: 9router mount metadata is unavailable.")
identity = {"Id": row.get("Id"), "Image": row.get("Image"),
            "StartedAt": (row.get("State") or {}).get("StartedAt"),
            "Mounts": sorted(mounts, key=lambda item: json.dumps(item, sort_keys=True))}
if not all(isinstance(identity[key], str) and identity[key] for key in ("Id", "Image", "StartedAt")):
    raise SystemExit("STOPPED: incomplete 9router identity metadata.")
print(json.dumps(identity, sort_keys=True, separators=(",", ":")))
'
}

verify_router_unchanged() {
    local stage="$1"
    local after
    after="$(router_runtime_identity)" || return 1
    echo "9ROUTER AFTER $stage: $after"
    if [ "$ROUTER_EVIDENCE_READY" -eq 1 ]; then
        (set -o noclobber; printf '%s\n' "$after" > "$BACKUP/9router.after.$stage.json")
    fi
    if [ "$after" != "$NINE_STATE" ]; then
        echo "STOPPED: 9router runtime identity changed at $stage."
        echo "9ROUTER BEFORE: $NINE_STATE"
        python3 - "$NINE_STATE" "$after" <<'PY'
import json
import sys

before, after = (json.loads(value) for value in sys.argv[1:])
for key in sorted(before.keys() | after.keys()):
    if before.get(key) != after.get(key):
        print("9ROUTER CHANGED FIELD:", key)
PY
        return 1
    fi
}

NINE_STATE="$(router_runtime_identity)"
echo "9ROUTER BEFORE: $NINE_STATE"
NINE_IMAGE="$(docker inspect -f '{{.Image}}' 9router)"
NINE_STARTED="$(docker inspect -f '{{.State.StartedAt}}' 9router)"
NINE_CONTAINER_ID="$(docker inspect -f '{{.Id}}' 9router)"
OLD_IMAGE="$(docker inspect -f '{{.Image}}' "$CONTAINER")"

echo "========== VERIFIED TARJOMEH-ONLY PRE-BACKUP CLEANUP =========="
# Never use system/image/volume prune on this shared host. Tags are removed
# only from Tarjomeh's repository, after checking every container reference.
while IFS= read -r unused_tag; do
    [ -n "$unused_tag" ] || continue
    unused_id="$(docker image inspect -f '{{.Id}}' "$unused_tag")"
    [ "$unused_id" != "$OLD_IMAGE" ] || continue
    [ "$unused_id" != "$NINE_IMAGE" ] || continue
    container_references="$(docker ps -aq | xargs -r docker inspect -f '{{.Image}}')"
    if grep -Fxq "$unused_id" <<< "$container_references"; then
        continue
    fi
    docker image rm "$unused_tag"
done < <(docker image ls translate_tarjomeh --format '{{.Repository}}:{{.Tag}}' |
    grep -E '^translate_tarjomeh:(rollback|candidate)-' || true)
for unused_image in $(docker image ls --filter dangling=true --no-trunc -q | sort -u); do
    [ "$unused_image" != "$OLD_IMAGE" ] || continue
    [ "$unused_image" != "$NINE_IMAGE" ] || continue
    image_command="$(docker image inspect -f '{{json .Config.Cmd}}' "$unused_image")"
    case "$image_command" in
        '["tarjomeh",'*) ;;
        *) continue ;;
    esac
    container_references="$(docker ps -aq | xargs -r docker inspect -f '{{.Image}}')"
    if grep -Fxq "$unused_image" <<< "$container_references"; then
        continue
    fi
    docker image rm "$unused_image"
done
[ "$(docker inspect -f '{{.Id}}' 9router)" = "$NINE_CONTAINER_ID" ]
[ "$(docker inspect -f '{{.Image}}' 9router)" = "$NINE_IMAGE" ]
[ "$(docker inspect -f '{{.State.StartedAt}}' 9router)" = "$NINE_STARTED" ]
verify_router_unchanged pre_backup
df -h /
docker image tag "$OLD_IMAGE" "$ROLLBACK"

[ ! -e "$BACKUP" ] || { echo "STOPPED: backup path already exists: $BACKUP"; exit 1; }
command -v python3 >/dev/null || { echo "STOPPED: python3 is required for SQLite backup."; exit 1; }
mkdir -p "$BACKUP"
(set -o noclobber; printf '%s\n' "$NINE_STATE" > "$BACKUP/9router.before.json")
ROUTER_EVIDENCE_READY=1
DB_SOURCE="/opt/translate/jobs/jobs.db"
DB_SNAPSHOT="$BACKUP/jobs.db.snapshot"
DB_SIZE="$(stat -c %s "$DB_SOURCE")"
if [ -f "$DB_SOURCE-wal" ]; then
    DB_SIZE=$((DB_SIZE + $(stat -c %s "$DB_SOURCE-wal")))
fi
BACKUP_FREE="$(df --output=avail -B1 "$BACKUP_ROOT" | tail -1)"
# The snapshot and gzip coexist briefly. Keep 110 MB at peak and reserve
# 350 MB after the snapshot is removed, even if gzip saves almost no space.
MIN_BACKUP_FREE=$((DB_SIZE + 360000000))
PEAK_BACKUP_FREE=$((2 * DB_SIZE + 110000000))
if [ "$PEAK_BACKUP_FREE" -gt "$MIN_BACKUP_FREE" ]; then
    MIN_BACKUP_FREE="$PEAK_BACKUP_FREE"
fi
if [ "$BACKUP_FREE" -lt "$MIN_BACKUP_FREE" ]; then
    echo "STOPPED: insufficient space for a consistent Tarjomeh database backup."
    echo "Available: $BACKUP_FREE bytes; required: $MIN_BACKUP_FREE bytes."
    exit 1
fi
python3 - "$DB_SOURCE" "$DB_SNAPSHOT" <<'PY'
import sqlite3
import sys
from pathlib import Path

source = sqlite3.connect(Path(sys.argv[1]).as_uri() + "?mode=ro", uri=True)
if Path(sys.argv[2]).exists():
    source.close()
    raise RuntimeError("Refusing to overwrite an existing SQLite snapshot")
snapshot = sqlite3.connect(sys.argv[2])
try:
    source.backup(snapshot)
    result = snapshot.execute("PRAGMA integrity_check").fetchone()
    if result != ("ok",):
        raise RuntimeError(f"Tarjomeh database backup failed integrity check: {result}")
finally:
    snapshot.close()
    source.close()
PY
SNAPSHOT_SHA="$(sha256sum "$DB_SNAPSHOT" | awk '{print $1}')"
[ ! -e "$BACKUP/jobs.db.gz" ] || { echo "STOPPED: compressed backup already exists."; exit 1; }
gzip -c "$DB_SNAPSHOT" > "$BACKUP/jobs.db.gz"
gzip -t "$BACKUP/jobs.db.gz"
rm -f -- "$DB_SNAPSHOT"
python3 - "$BACKUP/jobs.db.gz" "$DB_SNAPSHOT" "$SNAPSHOT_SHA" <<'PY'
import gzip
import hashlib
import shutil
import sqlite3
import sys
from pathlib import Path

destination = Path(sys.argv[2])
with gzip.open(sys.argv[1], "rb") as compressed, destination.open("xb") as restored:
    shutil.copyfileobj(compressed, restored, length=1024 * 1024)
digest = hashlib.sha256()
with destination.open("rb") as restored:
    for block in iter(lambda: restored.read(1024 * 1024), b""):
        digest.update(block)
if digest.hexdigest() != sys.argv[3]:
    raise RuntimeError("Restored snapshot differs from the verified SQLite backup")
database = sqlite3.connect(destination.as_uri() + "?mode=ro", uri=True)
try:
    if database.execute("PRAGMA integrity_check").fetchone() != ("ok",):
        raise RuntimeError("Restored SQLite snapshot failed integrity check")
finally:
    database.close()
print("Consistent Tarjomeh backup restored and verified in isolation.")
PY
rm -f -- "$DB_SNAPSHOT"
DB_SNAPSHOT=""
POST_BACKUP_FREE="$(df --output=avail -B1 "$BACKUP_ROOT" | tail -1)"
if [ "$POST_BACKUP_FREE" -lt 350000000 ]; then
    echo "STOPPED: less than 350 MB remains after the verified database backup."
    exit 1
fi
cp -a .env config.toml "$BACKUP/"
GLOSSARY_COPY=""
if ! git diff --quiet -- glossary/academic_political_theory.csv; then
    GLOSSARY_COPY="/tmp/tarjomeh-glossary-$STAMP.csv"
    cp -a glossary/academic_political_theory.csv "$GLOSSARY_COPY"
fi

echo "========== UPDATE SOURCE =========="
git fetch origin main --tags
git checkout main
git merge --ff-only origin/main
[ "$(git rev-parse HEAD)" = "$(git rev-list -n 1 "$TAG")" ] || {
    echo "STOPPED: origin/main is not $TAG"
    exit 1
}
if [ -n "$GLOSSARY_COPY" ]; then
    cp -a "$GLOSSARY_COPY" glossary/academic_political_theory.csv
    rm -f -- "$GLOSSARY_COPY"
    echo "Local glossary restored byte-for-byte."
fi

echo "========== SAFE SPACE CLEANUP =========="
echo "Only verified Tarjomeh containers, images and old Tarjomeh backups are eligible."

# Remove only stopped containers from this Compose project, never a running
# service and never the 9router container.
while IFS= read -r stale_container; do
    [ -z "$stale_container" ] && continue
    [ "$stale_container" = "$(docker inspect -f '{{.Id}}' 9router)" ] && continue
    [ "$stale_container" = "$(docker inspect -f '{{.Id}}' "$CONTAINER")" ] && continue
    docker rm "$stale_container" >/dev/null 2>&1 || true
done < <(docker ps -aq \
    --filter "label=com.docker.compose.project=translate" \
    --filter "label=com.docker.compose.service=tarjomeh" \
    --filter "status=exited")

# Remove stale Tarjomeh rollback tags from older successful deployments. The
# current running image is retained under $ROLLBACK until this deployment is
# healthy. No 9router image name or container is ever passed to Docker removal.
while IFS= read -r stale_rollback; do
    [ -z "$stale_rollback" ] && continue
    [ "$stale_rollback" = "$ROLLBACK" ] && continue
    rollback_id="$(docker image inspect -f '{{.Id}}' "$stale_rollback")"
    [ "$rollback_id" = "$OLD_IMAGE" ] && continue
    [ "$rollback_id" = "$NINE_IMAGE" ] && continue
    container_references="$(docker ps -aq | xargs -r docker inspect -f '{{.Image}}')"
    if grep -Fxq "$rollback_id" <<< "$container_references"; then
        continue
    fi
    docker image rm "$stale_rollback" >/dev/null 2>&1 || true
done < <(docker images translate_tarjomeh --format '{{.Repository}}:{{.Tag}}' |
    grep '^translate_tarjomeh:rollback-' || true)

# Failed deployments can leave candidate tags behind. Remove only candidates
# whose image is not used by any container and is not either active runtime.
while IFS= read -r stale_candidate; do
    [ -z "$stale_candidate" ] && continue
    candidate_id="$(docker image inspect -f '{{.Id}}' "$stale_candidate")"
    [ "$candidate_id" = "$OLD_IMAGE" ] && continue
    [ "$candidate_id" = "$NINE_IMAGE" ] && continue
    container_references="$(docker ps -aq | xargs -r docker inspect -f '{{.Image}}')"
    if grep -Fxq "$candidate_id" <<< "$container_references"; then
        continue
    fi
    docker image rm "$stale_candidate" >/dev/null 2>&1 || true
done < <(docker images translate_tarjomeh --format '{{.Repository}}:{{.Tag}}' |
    grep '^translate_tarjomeh:candidate-' || true)

# Keep the fresh rollback backup and remove older Tarjomeh release backups.
# This is the largest safe source of space on the small VPS. The path guard
# prevents deletion outside BACKUP_ROOT; no 9router path is inspected or used.
mapfile -t OLD_BACKUPS < <(find "$BACKUP_ROOT" -mindepth 1 -maxdepth 1 \
    -type d -name 'v[0-9]*-*' ! -path "$BACKUP" -printf '%p\n')
for old in "${OLD_BACKUPS[@]}"; do
    case "$old" in
        "$BACKUP_ROOT"/*) rm -rf -- "$old" ;;
        *) echo "Refusing unexpected backup path: $old"; exit 1 ;;
    esac
done

# Keep the two newest legacy Tarjomeh database backups and remove only older
# files from Tarjomeh's own backup directory. Current jobs and uploads remain.
JOB_BACKUP_ROOT="/opt/translate/jobs/backups"
if [ -d "$JOB_BACKUP_ROOT" ]; then
    mapfile -t JOB_BACKUPS < <(find "$JOB_BACKUP_ROOT" -maxdepth 1 -type f -name 'jobs.db*' \
        -printf '%T@ %p\n' | sort -nr | cut -d' ' -f2-)
    for ((index=2; index<${#JOB_BACKUPS[@]}; index++)); do
        old_job_backup="${JOB_BACKUPS[$index]}"
        case "$old_job_backup" in
            "$JOB_BACKUP_ROOT"/*) rm -f -- "$old_job_backup" ;;
            *) echo "Refusing unexpected job-backup path: $old_job_backup"; exit 1 ;;
        esac
    done
fi

# Remove only dangling images whose configured command identifies Tarjomeh.
# An unrelated dangling image, including any historical 9router image, is left
# untouched even when the VPS is short on space.
for image in $(docker images --filter dangling=true --no-trunc -q | sort -u); do
    [ "$image" = "$NINE_IMAGE" ] && continue
    [ "$image" = "$OLD_IMAGE" ] && continue
    image_command="$(
        docker image inspect -f '{{json .Config.Cmd}}' "$image" 2>/dev/null \
        || true
    )"
    case "$image_command" in
        '["tarjomeh",'*) ;;
        *) continue ;;
    esac
    container_references="$(docker ps -aq | xargs -r docker inspect -f '{{.Image}}')"
    if grep -Fxq "$image" <<< "$container_references"; then
        continue
    fi
    docker image rm "$image" >/dev/null 2>&1 || true
done

AVAILABLE_KB="$(df -Pk / | awk 'NR==2 {print $4}')"
df -h /
if [ "$AVAILABLE_KB" -lt 350000 ]; then
    echo "STOPPED: less than 350 MB remains for the shared-layer build."
    echo "The running Tarjomeh image and 9router were not removed or changed."
    exit 1
fi

echo "========== BUILD SHARED-LAYER TARJOMEH CANDIDATE =========="
# This release is code-only. Build on the exact running image instead of
# depending on Docker's optional build cache. This creates only a small code
# layer and remains safe after an unrelated 9router update removes cache layers.
# Refuse the overlay path if runtime dependency metadata changed since the
# release currently running on this VPS.
git diff --quiet v10.27.0 "$TAG" -- Dockerfile pyproject.toml || {
    echo "STOPPED: dependency metadata changed; overlay build is unsafe."
    exit 1
}
OVERLAY_DOCKERFILE="$(mktemp /tmp/tarjomeh-v22.17-overlay.XXXXXX.Dockerfile)"
cat > "$OVERLAY_DOCKERFILE" <<'DOCKERFILE'
ARG BASE_IMAGE
FROM ${BASE_IMAGE}
WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src/ src/
COPY glossary/ glossary/
COPY config.example.toml ./
RUN pip install --no-cache-dir --no-deps .
RUN mkdir -p /app/jobs /app/output
EXPOSE 8080
CMD ["tarjomeh", "serve", "--host", "0.0.0.0", "--port", "8080"]
DOCKERFILE
docker build --pull=false \
    --label "org.opencontainers.image.revision=$(git rev-parse HEAD)" \
    --label "org.opencontainers.image.version=$TAG" \
    --build-arg "BASE_IMAGE=$ROLLBACK" \
    -f "$OVERLAY_DOCKERFILE" \
    -t "$CANDIDATE" .
rm -f -- "$OVERLAY_DOCKERFILE"
OVERLAY_DOCKERFILE=""

echo "========== VERIFY IMAGE =========="
docker run --rm "$CANDIDATE" tarjomeh capabilities --verify --json
docker run --rm --entrypoint python "$CANDIDATE" -c '
from pathlib import Path
import tarjomeh
import tarjomeh.glossary
import tarjomeh.memory
import tarjomeh.quality
from tarjomeh.memory import MemoryManager
from tarjomeh.core.term_notes import normalize_citation_house_style_text
from tarjomeh.quality.integrity import restore_source_note_markers
r = Path(tarjomeh.__file__).resolve().parent
sources = {
    "pipeline": (r / "core" / "pipeline.py").read_text(encoding="utf-8"),
    "client": (r / "core" / "llm_client.py").read_text(encoding="utf-8"),
    "config": (r / "core" / "config.py").read_text(encoding="utf-8"),
    "prompts": (r / "core" / "prompts.py").read_text(encoding="utf-8"),
    "manager": (r / "memory" / "manager.py").read_text(encoding="utf-8"),
    "proper": (r / "memory" / "proper_nouns.py").read_text(encoding="utf-8"),
    "research": (r / "context" / "book_researcher.py").read_text(encoding="utf-8"),
    "summary": (r / "memory" / "bilingual_summary.py").read_text(encoding="utf-8"),
    "typography": (r / "persian" / "typography.py").read_text(encoding="utf-8"),
    "critique": (r / "quality" / "critique.py").read_text(encoding="utf-8"),
    "integrity": (r / "quality" / "integrity.py").read_text(encoding="utf-8"),
    "structure": (r / "quality" / "structure_audit.py").read_text(encoding="utf-8"),
    "exporter": (r / "exporters" / "docx_exporter.py").read_text(encoding="utf-8"),
    "web": (r / "web" / "app.py").read_text(encoding="utf-8"),
    "database": (r / "jobs" / "database.py").read_text(encoding="utf-8"),
    "term_notes": (r / "core" / "term_notes.py").read_text(encoding="utf-8"),
}
checks = {
    "heading_font_policy_wired": (
        "size = target_run_font_size(r_obj._parent.style.name)" in sources["exporter"]
    ),
    "atomic_local_salvage": (
        "_salvage_local_refinement_edits" in sources["pipeline"]
        and "coherent_local_edits_committed" in sources["pipeline"]
    ),
    "salvage_rollback": "refinement_salvage_rolled_back" in sources["pipeline"],
    "bounded_readability": "review_persian_readability" in sources["critique"],
    "readability_advisory": "target_only_advisory" in sources["pipeline"],
    "promoted_readability": (
        "_promote_objective_readability_issues" in sources["pipeline"]
        and "readability_advisory_decisions" in sources["pipeline"]
    ),
    "objective_minor_readability": (
        "_OBJECTIVE_GRAMMAR_RATIONALE_RE" in sources["pipeline"]
        and "objective_minor_grammar" in sources["pipeline"]
    ),
    "final_body_readability": (
        "candidate_changed or final_candidate" in sources["pipeline"]
    ),
    "conservative_memory_reliability": (
        "_DISQUALIFYING_RELIABILITY_REASONS" in sources["pipeline"]
        and "disqualifying_reliability_reasons" in sources["pipeline"]
    ),
    "derived_false_mi_repair": "segments = joined.split" in sources["typography"],
    "flattened_note_markers": "available_note_markers" in sources["integrity"],
    "grouped_table_recovery": "_table_recovery_groups" in sources["pipeline"],
    "latest_generation_qa": "current_events_by_chunk" in sources["web"],
    "context_memory_gate": "_context_bound_persian_target" in sources["proper"],
    "diacritic_preservation": "_PERSIAN_COMBINING_MARK_RE" in sources["typography"],
    "hazm_false_mi_repair": "_repair_false_mi_splits" in sources["typography"],
    "paragraph_anchor_guard": "before_paragraphs" in sources["pipeline"],
    "backcheck_advisory_report": "below_similarity_threshold=" in sources["web"],
    "four_layer_memory": "style_excluded_paragraphs" in sources["manager"],
    "summary_memory": "_DIRECTIONAL_CONTROL_RE" in sources["summary"],
    "accuracy_before_fluency": "Accuracy and completeness outrank fluency" in sources["prompts"],
    "full_candidate_rollback": "refinement_candidate_rolled_back" in sources["pipeline"],
    "late_readability_review": "readability_reviewed" in sources["pipeline"],
    "balanced_source_dash_audit": "unbalanced_explanatory_dash_count" in sources["pipeline"],
    "canonical_memory_typography": "final_candidate_typography" in sources["pipeline"],
    "citation_tail_protection": "_AUTHOR_YEAR_CITATION_RE" in sources["typography"],
    "latin_scholarly_abbreviations": (
        "_LATIN_SCHOLARLY_ABBREVIATION_RE" in sources["typography"]
    ),
    "semantic_tatweel_dash": "_SEMANTIC_TATWEEL_SEPARATOR_RE" in sources["typography"],
    "contextual_source_term_gate": "_SOURCE_NONTERM_TRAILERS" in sources["proper"],
    "table_line_identity": "_target_paragraphs_for_alignment" in sources["pipeline"],
    "table_placeholder_suppression": (
        "suppress_empty_target_export" in sources["pipeline"]
        and "suppress_empty_target_export" in sources["exporter"]
    ),
    "atomic_regression_salvage": (
        "_decisions_without_regressed_edits" in sources["pipeline"]
    ),
    "second_stage_transactional_replay": (
        "_recover_non_regressed_local_edits" in sources["pipeline"]
        and "partial_non_regressed_replay" in sources["pipeline"]
    ),
    "typed_dash_attachment_audit": (
        "_SPACED_EM_DASH_RE" in sources["pipeline"]
        and "object_marker_dash_artifacts" in sources["pipeline"]
        and "persian_object_marker_detached_by_dash" in sources["integrity"]
    ),
    "source_scoped_originals": (
        "source_applicable_originals" in sources["pipeline"]
        and "authorized_original_not_grounded_in_source_paragraph"
        in sources["term_notes"]
    ),
    "role_scoped_entity_memory": (
        "semantic_role" in sources["proper"]
        and "source_target_number_scope_mismatch" in sources["proper"]
    ),
    "normalized_english_summary_digits": (
        "_normalize_english_summary_digits" in sources["summary"]
    ),
    "long_llm_call_progress": "llm_call_in_progress" in sources["pipeline"],
    "research_role_evidence": (
        "semantic_role" in sources["research"]
        and "exact_evidence_quote" in sources["research"]
    ),
    "post_rollback_validation": (
        "post_rollback_final_validation" in sources["pipeline"]
    ),
    "source_announcement_fidelity": (
        "announced_count_lexical_mismatch" in sources["structure"]
        and "source-authored announced quantity" in sources["prompts"]
    ),
    "short_span_duplicate_guard": (
        "newly_source_unjustified_repeated_adjacent_spans"
        in sources["integrity"]
        and "repeated_adjacent_span_count" in sources["pipeline"]
    ),
    "local_predicate_guard": (
        "local_predicate_evidence_removed" in sources["pipeline"]
        and "predicate_regressions" in sources["pipeline"]
    ),
    "source_relative_governed_repetition": (
        "newly_source_unjustified_repeated_governed_spans"
        in sources["integrity"]
        and "repeated_governed_span_count" in sources["pipeline"]
    ),
    "coordinated_proposition_review": (
        "matrix action, coordinated actions" in sources["prompts"]
        and "verify every coordinated source member separately"
        in sources["prompts"]
    ),
    "terminology_authority_classes": (
        "_mapping_authority_class" in sources["proper"]
        and "recurring_advisory" in sources["proper"]
        and "canonical_reviewed" in sources["proper"]
    ),
    "quality_ranked_style_memory": (
        "_style_sample_quality" in sources["manager"]
        and "weaker_style_sample_replaced" in sources["manager"]
    ),
    "style_memory_floor": (
        "style_min_score" in sources["config"]
        and "style_score_below_floor" in sources["manager"]
    ),
    "conceptual_family_contract": (
        "recurring coordinated conceptual series" in sources["prompts"]
    ),
    "attributable_advisory_research": (
        "identity_supported" in sources["research"]
        and "supporting_excerpts" in sources["research"]
        and "advisory_context_only" in sources["research"]
    ),
    "readability_source_authority": (
        "readability_advisory_suppressed_source_conflict"
        in sources["pipeline"]
    ),
    "structural_reference_localization": (
        "source_structural_reference" in sources["integrity"]
    ),
    "matrix_predicate_prompt": (
        "matrix predicate" in sources["prompts"]
        and "relative clause" in sources["prompts"]
    ),
    "source_faithful_version_recovery": (
        "refinement_best_source_version_restored" in sources["pipeline"]
        and "_best_source_faithful_version" in sources["pipeline"]
    ),
    "grounded_memory_quarantine": (
        "unresolved_grounded_quality_issue" in sources["pipeline"]
    ),
    "sense_scoped_entity_memory": (
        "_strip_redundant_entity_original" in sources["proper"]
        and "_mapping_applies_to_source" in sources["proper"]
    ),
    "term_specific_research_evidence": (
        "term_supporting_excerpts" in sources["research"]
        and "term_supported" in sources["research"]
    ),
    "durable_worker_lease": (
        "CREATE TABLE IF NOT EXISTS job_workers" in sources["database"]
        and "worker_pause_acknowledged" in sources["pipeline"]
        and "_start_lease_heartbeat" in sources["pipeline"]
        and "request_job_pause" in sources["web"]
    ),
    "checkpoint_preview_atomic_publish": (
        "_publish_chapter_checkpoint" in sources["pipeline"]
        and "partial_path.replace(output_path)" in sources["pipeline"]
        and "persist_job_output=False" in sources["pipeline"]
        and "complete_chapter_checkpoint" in sources["pipeline"]
    ),
    "durable_chapter_checkpoint_recovery": (
        "chapter_checkpoint=chapter_checkpoint" in sources["pipeline"]
        and "_recover_pending_chapter_checkpoint" in sources["pipeline"]
        and "save_pending_chapter_checkpoint" in sources["database"]
        and "fail_chapter_checkpoint" in sources["database"]
        and "pending_export" in sources["database"]
    ),
    "canonical_final_quality_authority": (
        "_canonical_final_quality_record" in sources["pipeline"]
        and "final_quality_admission" in sources["pipeline"]
        and "final_quality_authority" in sources["pipeline"]
    ),
    "bounded_source_obligation_repair": (
        "source_fidelity_findings" in sources["pipeline"]
        and "resolved_source_issue_ids" in sources["pipeline"]
        and "_language_quality_does_not_regress" in sources["pipeline"]
    ),
    "diacritic_aware_duplicate_repair": (
        "_repeat_token_key" in sources["integrity"]
        and "adjacent_duplicate_phrase" in sources["integrity"]
    ),
    "observable_llm_stage": (
        "\"phase\": \"started\"" in sources["client"]
        and "llm_call_started" in sources["pipeline"]
        and "get_worker_lease(job_id)" in sources["web"]
    ),
    "monotonic_source_obligations": (
        "_source_obligation_identity" in sources["pipeline"]
        and "refinement_atomic_recovery_rolled_back" in sources["pipeline"]
    ),
    "short_token_duplicate_repair": (
        "lexical_length < 2" in sources["integrity"]
        and "adjacent_duplicate_phrase" in sources["integrity"]
    ),
    "transactional_summary_admission": (
        "candidate_quality" in sources["summary"]
        and "candidate_committed" in sources["manager"]
    ),
    "complete_worker_lifecycle": (
        "worker_lease_released" in sources["database"]
        and "worker_pause_requested" in sources["database"]
        and "state!=\x27released\x27" in sources["database"]
    ),
    "citation_bound_governed_repetition": (
        "contiguous_phrase" in sources["integrity"]
    ),
    "source_grounded_original_preservation": (
        "preserved_source_grounded" in sources["term_notes"]
        and "merge_inline_english_original_audits" in sources["pipeline"]
    ),
    "representative_style_source_gate": (
        "source_genre_not_representative_of_body_voice" in sources["manager"]
    ),
    "durable_chunk_terminal_failure": (
        "chunk_terminal_failure" in sources["pipeline"]
    ),
    "source_monotonic_structure_admission": (
        "_actionable_structure_findings" in sources["pipeline"]
        and "refinement_source_structure_admission" in sources["pipeline"]
        and "final_source_structure_admission" in sources["pipeline"]
    ),
    "paragraph_scoped_style_evidence": (
        "source_paragraph_index" in sources["manager"]
    ),
    "parenthetical_anchor_deferral": (
        "parenthetical_deferred" in sources["term_notes"]
    ),
    "source_grounded_units": "_MEASUREMENT_UNIT_TOKENS" in sources["integrity"],
    "latin_title_punctuation": "_LATIN_PUNCTUATED_RUN_RE" in sources["typography"],
    "lazy_public_memory_import": MemoryManager.__name__ == "MemoryManager",
    "unique_note_marker_recovery": (
        "restore_source_note_markers" in sources["integrity"]
        and "note_marker_repair_count" in sources["pipeline"]
    ),
    "final_canonical_admission": (
        "source_bound_artifact_recovery" in sources["pipeline"]
        and "final_canonical_admission" in sources["pipeline"]
    ),
    "independent_refiner_salvage": (
        "coherent_local_edits_committed" in sources["pipeline"]
        and "local_edit_committed" in sources["pipeline"]
    ),
    "two_stage_observed_entity_authority": (
        "_SEMANTICALLY_TRANSLATED_ENTITY_CATEGORIES" in sources["proper"]
        and "observed_entity_advisory" in sources["proper"]
    ),
    "bilingual_summary_source_guard": (
        "_summary_lexical_near_misses" in sources["manager"]
        and "bilingual_summary_structure_mismatch" in sources["manager"]
    ),
    "source_genre_style_filter": (
        "style_source_genre_excluded_paragraphs" in sources["manager"]
    ),
    "aligned_sentence_note_recovery": (
        restore_source_note_markers(
            "First source sentence.2 Second source sentence.",
            "نخستین جملهٔ مقصد. دومین جملهٔ مقصد.",
        )[1]["repairs"][0]["type"]
        == "aligned_sentence_terminal_note_marker"
    ),
    "boundary_safe_local_salvage": (
        "_replace_local_span_with_boundary_guard" in sources["pipeline"]
        and "boundary_deduplication" in sources["pipeline"]
    ),
    "grounded_objective_language_repair": (
        "_grounded_objective_language_issues" in sources["pipeline"]
        and "resolved_objective_issue_ids" in sources["pipeline"]
    ),
    "canonical_citation_memory_text": (
        normalize_citation_house_style_text(
            "(see Example 1990, 2002)"
        )[0] == "(ر.ک. Example 1990, 2002)"
        and "canonical_target_hash" in sources["pipeline"]
        and "canonical_target_hash" in sources["manager"]
    ),
    "first_person_dedication_style_filter": (
        "(?:I|we)\\s+dedicate" in sources["manager"]
    ),
    "academic_ezafe_examples": (
        sources["prompts"].count("هٔ") >= 2
        and "never add blanket diacritics" in sources["prompts"]
    ),
    "canonical_paragraph_identity": (
        "_canonical_chunk_paragraph_identity" in sources["pipeline"]
        and "canonical_chunk_paragraphs_v1" in sources["database"]
    ),
    "reconstructed_identity_review_only": (
        "_record_reconstructed_paragraph_identity_review"
        in sources["pipeline"]
        and "paragraph_identity_reconstructed" in sources["pipeline"]
    ),
    "verified_source_coverage": (
        "checked_source_segment_ids" in sources["critique"]
        and "coverage_gap_without_grounded_issue" in sources["critique"]
    ),
    "final_identifier_admission": (
        "final_source_artifact_reconciliation" in sources["pipeline"]
        and "Final source-identifier admission failed" in sources["pipeline"]
    ),
    "paragraph_scoped_refiner_salvage": (
        "_paragraph_scoped_span_start" in sources["pipeline"]
    ),
    "post_rollback_final_evidence": (
        "final_critique_rep = post_critique" in sources["pipeline"]
        and "post_rollback_final_validation" in sources["pipeline"]
    ),
    "objective_candidate_ranking": (
        "_grounded_objective_language_issues(critique)" in sources["pipeline"]
        and "final_candidate_selection" in sources["pipeline"]
    ),
    "contextual_morphology_quarantine": (
        "contextual_productive_suffix" in sources["proper"]
    ),
    "representative_only_established_style": (
        "active_records" in sources["manager"]
        and "unresolved_final_quality_issue" in sources["manager"]
    ),
    "candidate_bound_final_quality": (
        "candidate_target_hash" in sources["pipeline"]
        and "issue_fingerprint" in sources["pipeline"]
        and "final_retained_candidate_validation" in sources["pipeline"]
    ),
    "atomic_candidate_selection": (
        "candidate_selection is not None" in sources["database"]
        and "candidate_selection=(" in sources["pipeline"]
    ),
    "paragraph_scoped_readability": (
        "_readability_review_text" in sources["pipeline"]
    ),
    "lexical_scope_memory_quarantine": (
        "target_omits_source_lexical_member" in sources["proper"]
        and "foreign_expression_requires_review" in sources["proper"]
    ),
    "source_aligned_note_marker_relocation": (
        "relocated_aligned_sentence_terminal_note_marker"
        in sources["integrity"]
    ),
    "lexically_safe_critique_rebind": (
        "_critique_survives_canonicalization" in sources["pipeline"]
        and "lexically_identical_canonical_rebind" in sources["pipeline"]
    ),
    "identity_before_final_quality": (
        "Paragraph identity is part of the exact candidate" in sources["pipeline"]
        and sources["pipeline"].find("_canonical_chunk_paragraph_identity(chunk, translation)")
        < sources["pipeline"].find("canonical_candidate_hash = _candidate_text_hash")
    ),
    "atomic_final_quality_checkpoint": (
        "final_quality_admission is not None" in sources["database"]
        and "final_quality_admission=(" in sources["pipeline"]
    ),
    "resumable_source_obligation_repair": (
        "source_obligation_recovery_v1" in sources["pipeline"]
        and "source_obligation_recovery_reused" in sources["pipeline"]
        and "source_obligation_resolution=" in sources["pipeline"]
        and "source_obligation_resolution is not None" in sources["database"]
    ),
    "exact_final_quality_repair": (
        "exact_final_quality_repair" in sources["pipeline"]
        and "_minimal_unique_local_edit" in sources["pipeline"]
    ),
    "aligned_reviewed_memory": (
        "alignment_status" in sources["proper"]
        and "_reconcile_committed_terminology" in sources["pipeline"]
    ),
    "source_bounded_notes": "_PLAIN_TRAILING_NOTE_RE" in sources["integrity"],
    "dimension_gated_style": "final_scores" in sources["manager"],
}
print(checks)
assert all(checks.values()), checks
print("IMAGE_V2217_CONFIRMED")
'

echo "========== RECREATE TARJOMEH ONLY =========="
ACTIVE_JOBS="$(docker exec -i "$CONTAINER" python - <<'PY'
import sqlite3
database = sqlite3.connect("file:/app/jobs/jobs.db?mode=ro", uri=True)
active = database.execute(
    "SELECT count(*) FROM jobs WHERE status IN (?,?,?,?,?)",
    ("pending", "running", "processing", "pausing", "resuming"),
).fetchone()[0]
if database.execute("SELECT 1 FROM sqlite_master WHERE name='job_workers' AND type='table'").fetchone():
    active += database.execute(
        "SELECT count(*) FROM job_workers WHERE state IN ('active','pausing')"
    ).fetchone()[0]
print(active)
PY
)"
[ "$ACTIVE_JOBS" = "0" ] || { echo "STOPPED: a job became active during build."; exit 1; }
REPLACED=1
docker rm -f "$CONTAINER" >/dev/null 2>&1 || true
docker image tag "$CANDIDATE" translate_tarjomeh:latest
"${COMPOSE[@]}" up -d --no-deps "$SERVICE"

echo "========== WAIT FOR HEALTH =========="
for attempt in $(seq 1 30); do
    status="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$CONTAINER")"
    echo "Attempt $attempt: $status"
    [ "$status" = "healthy" ] && break
    sleep 5
done
[ "$(docker inspect -f '{{.State.Health.Status}}' "$CONTAINER")" = "healthy" ]

echo "========== VERIFY RUNNING V22.17 =========="
[ "$(docker inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$CONTAINER")" = "$(git rev-parse HEAD)" ]
[ "$(docker inspect -f '{{index .Config.Labels "org.opencontainers.image.version"}}' "$CONTAINER")" = "$TAG" ]
docker exec -i "$CONTAINER" tarjomeh capabilities --verify --json
docker exec -i "$CONTAINER" python -c '
from tarjomeh.runtime import runtime_behavior_probes, runtime_capabilities
manifest = runtime_capabilities()
probes = runtime_behavior_probes()
assert manifest["release"] == "v22.17", manifest["release"]
assert manifest["revision"] == 1, manifest["revision"]
failed = [name for name, ok in probes.items() if not ok]
assert not failed, failed
required = (
    "versioned_body_footnote_classification",
    "wrapped_note_marker_boundaries",
    "bounded_approved_original_pair_spelling",
    "protected_raw_term_segments",
    "reference_tail_list_boundaries",
    "legacy_paragraph_original_permissions",
    "original_introduction_reason_reporting",
    "refiner_json_recovery_reporting",
    "geometry_bound_numeric_artifacts",
    "verified_note_prompt_guidance",
    "source_bound_surplus_note_reporting",
    "export_document_ledger_binding",
    "position_scoped_note_resolution",
    "geometry_scoped_note_reporting",
    "structured_note_rejection_reporting",
    "geometry_bound_note_admission",
    "grouped_integer_spacing",
    "approved_canonical_text_revision",
    "source_bound_saved_prefix_export",
    "context_proven_local_contraction",
    "eligible_local_overlap_classification",
    "merged_post_rollback_disposition",
    "approval_evidence_chapter_consistency",
    "withheld_book_proposal_reporting",
    "note_marker_evidence_precision",
    "retranslation_conflict_keyword_merge",
    "symmetric_candidate_quality_counts",
    "applied_edit_regression_attribution",
    "atomic_summary_commit", "cumulative_summary_input_trust", "reviewed_summary_revision",
    "numeral_boundary_preservation", "source_metalinguistic_token_protection",
    "published_output_coverage",
        "compound_chapter_count_evidence", "arabic_indic_chapter_references",
        "cross_segment_quote_grounding", "offline_grouped_integer_evaluation",
    "empty_memory_pair_retention", "docx_heading_font_inheritance",
        "localized_number_evaluation", "score_grounding_diagnostics_only",
        "source_scoped_admission_reporting",
    "numeric_announcement_boundaries",
    "final_entity_local_issue_scope",
    "final_candidate_entity_memory",
    "first_occurrence_evidence_classification",
    "shared_original_keeper_eligibility",
    "document_scoped_duplicate_proof",
    "closing_parenthesis_list_evidence",
    "paired_object_marker_dash_classification",
    "inflected_multiword_anchor_proof",
    "organization_lexical_boundary",
    "book_identity_date_guard",
    "source_eligible_style_memory", "historical_style_source_quarantine",
    "order_independent_readability_evidence", "identical_term_proposal_dedup",
    "fresh_term_scope_default", "persian_plus_scoped_original", "pending_only_term_skip",
    "curated_revision_authority", "prior_only_retranslation_context",
    "active_memory_version_replacement", "pending_canonical_summary_coverage",
    "paragraph_role_style_evidence", "raw_token_counter_diagnostics",
    "actual_ignored_policy_diagnostics",
    "persisted_job_policy_isolation",
    "memory_category_and_conflict_authority",
    "accepted_entity_not_lexical_plural",
    "accepted_only_surface_salvage",
    "shared_raw_paragraph_admission",
    "canonical_quote_diff_binding",
    "matched_readability_advisory_routing",
    "selected_body_proposal_evidence",
    "paragraph_term_candidate_admission",
    "summary_exact_section_headers",
    "explicit_hyphen_name_group_alignment",
    "final_heh_ezafe_name_edges",
    "source_local_annotation_syntax",
    "shared_source_entity_inventory_contract",
    "lexical_annotation_memory_deferral",
    "complete_terminology_reconciliation_events",
    "optional_book_term_recommendations",
    "advisory_term_observations_nonblocking",
    "report_only_book_term_presence",
    "publisher_before_date_research_guard",
    "r109_serious_unchanged_count_preserved",
    "bounded_name_suffix_components",
    "conservative_automatic_name_ambiguity",
    "quoted_suffix_source_scope",
    "dash_clause_bounded_person_names",
    "extra_final_unchanged_minor_not_counted",
    "quoted_suffix_review_reporting",
    "bounded_extra_final_refinement",
    "candidate_diff_bound_refinement_spans",
    "rejected_summary_full_evidence",
    "current_book_term_review_audit",
    "native_contents_unit_audit",
    "complete_style_pairs",
    "per_paragraph_precanonical_affix_repair",
    "render_identity_audit",
    "reviewed_book_term_occurrences",
    "job_scoped_book_term_add",
    "imprint_name_grounding",
    "malformed_persian_option_screening",
    "prompt_duplication_measurement",
    "selected_chapter_term_index",
    "bilingual_docx_identity",
    "funding_disclaimer_style_exclusion",
    "quantified_object_term_quarantine",
    "exact_previous_context_reference",
    "source_edition_metadata_guard",
    "precanonical_duplicate_comma_repair",
    "machine_json_separate_logging",
    "reference_scoped_count_evidence",
    "shared_object_marker_dash_style_evidence",
    "bounded_prompt_component_export",
    "requested_and_returned_model_reporting",
    "report_only_semantic_evidence_labels",
)
missing = [name for name in required if not manifest["capabilities"].get(name)]
assert not missing, missing
print("RUNTIME_V2217_BEHAVIOR_CONFIRMED", len(probes))
'
docker exec -i "$CONTAINER" python -c '
from pathlib import Path
import tarjomeh
import tarjomeh.glossary
import tarjomeh.memory
import tarjomeh.quality
from tarjomeh.memory import MemoryManager
from tarjomeh.core.term_notes import normalize_citation_house_style_text
from tarjomeh.quality.integrity import restore_source_note_markers
r = Path(tarjomeh.__file__).resolve().parent
p = (r / "core" / "pipeline.py").read_text(encoding="utf-8")
cfg = (r / "core" / "config.py").read_text(encoding="utf-8")
m = (r / "memory" / "manager.py").read_text(encoding="utf-8")
n = (r / "memory" / "proper_nouns.py").read_text(encoding="utf-8")
rsearch = (r / "context" / "book_researcher.py").read_text(encoding="utf-8")
s = (r / "memory" / "bilingual_summary.py").read_text(encoding="utf-8")
t = (r / "persian" / "typography.py").read_text(encoding="utf-8")
c = (r / "quality" / "critique.py").read_text(encoding="utf-8")
i = (r / "quality" / "integrity.py").read_text(encoding="utf-8")
x = (r / "exporters" / "docx_exporter.py").read_text(encoding="utf-8")
a = (r / "quality" / "structure_audit.py").read_text(encoding="utf-8")
q = (r / "core" / "prompts.py").read_text(encoding="utf-8")
w = (r / "web" / "app.py").read_text(encoding="utf-8")
d = (r / "jobs" / "database.py").read_text(encoding="utf-8")
l = (r / "core" / "llm_client.py").read_text(encoding="utf-8")
o = (r / "core" / "term_notes.py").read_text(encoding="utf-8")
checks = {
    "heading_font_policy_wired": (
        "size = target_run_font_size(r_obj._parent.style.name)" in x
    ),
    "atomic_local_salvage": (
        "_salvage_local_refinement_edits" in p
        and "coherent_local_edits_committed" in p
    ),
    "salvage_rollback": "refinement_salvage_rolled_back" in p,
    "bounded_readability": "review_persian_readability" in c,
    "promoted_readability": (
        "_promote_objective_readability_issues" in p
        and "readability_advisory_decisions" in p
    ),
    "objective_minor_readability": (
        "_OBJECTIVE_GRAMMAR_RATIONALE_RE" in p
        and "objective_minor_grammar" in p
    ),
    "final_body_readability": "candidate_changed or final_candidate" in p,
    "conservative_memory_reliability": (
        "_DISQUALIFYING_RELIABILITY_REASONS" in p
        and "disqualifying_reliability_reasons" in p
    ),
    "derived_false_mi_repair": "segments = joined.split" in t,
    "flattened_note_markers": "available_note_markers" in i,
    "grouped_table_recovery": "_table_recovery_groups" in p,
    "latest_generation_qa": "current_events_by_chunk" in w,
    "context_memory_gate": "_context_bound_persian_target" in n,
    "diacritic_preservation": "_PERSIAN_COMBINING_MARK_RE" in t,
    "hazm_false_mi_repair": "_repair_false_mi_splits" in t,
    "paragraph_anchor_guard": "before_paragraphs" in p,
    "backcheck_advisory_report": "below_similarity_threshold=" in w,
    "four_layer_memory": "style_excluded_paragraphs" in m,
    "summary_memory": "_DIRECTIONAL_CONTROL_RE" in s,
    "full_candidate_rollback": "refinement_candidate_rolled_back" in p,
    "late_readability_review": "readability_reviewed" in p,
    "balanced_source_dash_audit": "unbalanced_explanatory_dash_count" in p,
    "canonical_memory_typography": "final_candidate_typography" in p,
    "citation_tail_protection": "_AUTHOR_YEAR_CITATION_RE" in t,
    "latin_scholarly_abbreviations": "_LATIN_SCHOLARLY_ABBREVIATION_RE" in t,
    "semantic_tatweel_dash": "_SEMANTIC_TATWEEL_SEPARATOR_RE" in t,
    "contextual_source_term_gate": "_SOURCE_NONTERM_TRAILERS" in n,
    "table_line_identity": "_target_paragraphs_for_alignment" in p,
    "table_placeholder_suppression": (
        "suppress_empty_target_export" in p
        and "suppress_empty_target_export" in x
    ),
    "atomic_regression_salvage": "_decisions_without_regressed_edits" in p,
    "second_stage_transactional_replay": (
        "_recover_non_regressed_local_edits" in p
        and "partial_non_regressed_replay" in p
    ),
    "typed_dash_attachment_audit": (
        "_SPACED_EM_DASH_RE" in p
        and "object_marker_dash_artifacts" in p
        and "persian_object_marker_detached_by_dash" in i
    ),
    "source_scoped_originals": (
        "source_applicable_originals" in p
        and "authorized_original_not_grounded_in_source_paragraph" in o
    ),
    "role_scoped_entity_memory": (
        "semantic_role" in n
        and "source_target_number_scope_mismatch" in n
    ),
    "normalized_english_summary_digits": (
        "_normalize_english_summary_digits" in s
    ),
    "long_llm_call_progress": "llm_call_in_progress" in p,
    "research_role_evidence": (
        "semantic_role" in rsearch and "exact_evidence_quote" in rsearch
    ),
    "post_rollback_validation": "post_rollback_final_validation" in p,
    "source_announcement_fidelity": (
        "announced_count_lexical_mismatch" in a
        and "source-authored announced quantity" in q
    ),
    "short_span_duplicate_guard": (
        "newly_source_unjustified_repeated_adjacent_spans" in i
        and "repeated_adjacent_span_count" in p
    ),
    "local_predicate_guard": (
        "local_predicate_evidence_removed" in p
        and "predicate_regressions" in p
    ),
    "source_relative_governed_repetition": (
        "newly_source_unjustified_repeated_governed_spans" in i
        and "repeated_governed_span_count" in p
    ),
    "coordinated_proposition_review": (
        "matrix action, coordinated actions" in q
        and "verify every coordinated source member separately" in q
    ),
    "terminology_authority_classes": (
        "_mapping_authority_class" in n
        and "recurring_advisory" in n
        and "canonical_reviewed" in n
    ),
    "quality_ranked_style_memory": (
        "_style_sample_quality" in m
        and "weaker_style_sample_replaced" in m
    ),
    "style_memory_floor": (
        "style_min_score" in cfg and "style_score_below_floor" in m
    ),
    "conceptual_family_contract": (
        "recurring coordinated conceptual series" in q
    ),
    "attributable_advisory_research": (
        "identity_supported" in rsearch
        and "supporting_excerpts" in rsearch
        and "advisory_context_only" in rsearch
    ),
    "readability_source_authority": (
        "readability_advisory_suppressed_source_conflict" in p
    ),
    "structural_reference_localization": (
        "source_structural_reference" in i
    ),
    "matrix_predicate_prompt": (
        "matrix predicate" in q and "relative clause" in q
    ),
    "source_faithful_version_recovery": (
        "refinement_best_source_version_restored" in p
        and "_best_source_faithful_version" in p
    ),
    "grounded_memory_quarantine": "unresolved_grounded_quality_issue" in p,
    "sense_scoped_entity_memory": "_strip_redundant_entity_original" in n,
    "term_specific_research_evidence": (
        "term_supporting_excerpts" in rsearch and "term_supported" in rsearch
    ),
    "durable_worker_lease": (
        "CREATE TABLE IF NOT EXISTS job_workers" in d
        and "worker_pause_acknowledged" in p
        and "_start_lease_heartbeat" in p
        and "request_job_pause" in w
    ),
    "checkpoint_preview_atomic_publish": (
        "_publish_chapter_checkpoint" in p
        and "partial_path.replace(output_path)" in p
        and "persist_job_output=False" in p
        and "complete_chapter_checkpoint" in p
    ),
    "durable_chapter_checkpoint_recovery": (
        "chapter_checkpoint=chapter_checkpoint" in p
        and "_recover_pending_chapter_checkpoint" in p
        and "save_pending_chapter_checkpoint" in d
        and "fail_chapter_checkpoint" in d
        and "pending_export" in d
    ),
    "canonical_final_quality_authority": (
        "_canonical_final_quality_record" in p
        and "final_quality_admission" in p
        and "final_quality_authority" in p
    ),
    "bounded_source_obligation_repair": (
        "source_fidelity_findings" in p
        and "resolved_source_issue_ids" in p
        and "_language_quality_does_not_regress" in p
    ),
    "diacritic_aware_duplicate_repair": (
        "_repeat_token_key" in i and "adjacent_duplicate_phrase" in i
    ),
    "observable_llm_stage": (
        "\"phase\": \"started\"" in l
        and "llm_call_started" in p
        and "get_worker_lease(job_id)" in w
    ),
    "monotonic_source_obligations": (
        "_source_obligation_identity" in p
        and "refinement_atomic_recovery_rolled_back" in p
    ),
    "short_token_duplicate_repair": (
        "lexical_length < 2" in i and "adjacent_duplicate_phrase" in i
    ),
    "transactional_summary_admission": (
        "candidate_quality" in s and "candidate_committed" in m
    ),
    "complete_worker_lifecycle": (
        "worker_lease_released" in d
        and "worker_pause_requested" in d
        and "state!=\x27released\x27" in d
    ),
    "citation_bound_governed_repetition": "contiguous_phrase" in i,
    "source_grounded_original_preservation": (
        "preserved_source_grounded" in o
        and "merge_inline_english_original_audits" in p
    ),
    "representative_style_source_gate": (
        "source_genre_not_representative_of_body_voice" in m
    ),
    "durable_chunk_terminal_failure": "chunk_terminal_failure" in p,
    "source_monotonic_structure_admission": (
        "_actionable_structure_findings" in p
        and "refinement_source_structure_admission" in p
        and "final_source_structure_admission" in p
    ),
    "paragraph_scoped_style_evidence": "source_paragraph_index" in m,
    "parenthetical_anchor_deferral": "parenthetical_deferred" in o,
    "source_grounded_units": "_MEASUREMENT_UNIT_TOKENS" in i,
    "latin_title_punctuation": "_LATIN_PUNCTUATED_RUN_RE" in t,
    "lazy_public_memory_import": MemoryManager.__name__ == "MemoryManager",
    "unique_note_marker_recovery": (
        "restore_source_note_markers" in i
        and "note_marker_repair_count" in p
    ),
    "final_canonical_admission": (
        "source_bound_artifact_recovery" in p
        and "final_canonical_admission" in p
    ),
    "independent_refiner_salvage": (
        "coherent_local_edits_committed" in p
        and "local_edit_committed" in p
    ),
    "two_stage_observed_entity_authority": (
        "_SEMANTICALLY_TRANSLATED_ENTITY_CATEGORIES" in n
        and "observed_entity_advisory" in n
    ),
    "bilingual_summary_source_guard": (
        "_summary_lexical_near_misses" in m
        and "bilingual_summary_structure_mismatch" in m
    ),
    "source_genre_style_filter": (
        "style_source_genre_excluded_paragraphs" in m
    ),
    "aligned_sentence_note_recovery": (
        restore_source_note_markers(
            "First source sentence.2 Second source sentence.",
            "نخستین جملهٔ مقصد. دومین جملهٔ مقصد.",
        )[1]["repairs"][0]["type"]
        == "aligned_sentence_terminal_note_marker"
    ),
    "boundary_safe_local_salvage": (
        "_replace_local_span_with_boundary_guard" in p
        and "boundary_deduplication" in p
    ),
    "grounded_objective_language_repair": (
        "_grounded_objective_language_issues" in p
        and "resolved_objective_issue_ids" in p
    ),
    "canonical_citation_memory_text": (
        normalize_citation_house_style_text(
            "(see Example 1990, 2002)"
        )[0] == "(ر.ک. Example 1990, 2002)"
        and "canonical_target_hash" in p
        and "canonical_target_hash" in m
    ),
    "first_person_dedication_style_filter": "(?:I|we)\\s+dedicate" in m,
    "academic_ezafe_examples": (
        q.count("هٔ") >= 2 and "never add blanket diacritics" in q
    ),
    "canonical_paragraph_identity": (
        "_canonical_chunk_paragraph_identity" in p
        and "canonical_chunk_paragraphs_v1" in d
    ),
    "reconstructed_identity_review_only": (
        "_record_reconstructed_paragraph_identity_review" in p
        and "paragraph_identity_reconstructed" in p
    ),
    "verified_source_coverage": (
        "checked_source_segment_ids" in c
        and "coverage_gap_without_grounded_issue" in c
    ),
    "final_identifier_admission": (
        "final_source_artifact_reconciliation" in p
        and "Final source-identifier admission failed" in p
    ),
    "paragraph_scoped_refiner_salvage": (
        "_paragraph_scoped_span_start" in p
    ),
    "post_rollback_final_evidence": (
        "final_critique_rep = post_critique" in p
        and "post_rollback_final_validation" in p
    ),
    "objective_candidate_ranking": (
        "_grounded_objective_language_issues(critique)" in p
        and "final_candidate_selection" in p
    ),
    "contextual_morphology_quarantine": (
        "contextual_productive_suffix" in n
    ),
    "representative_only_established_style": (
        "active_records" in m
        and "unresolved_final_quality_issue" in m
    ),
    "candidate_bound_final_quality": (
        "candidate_target_hash" in p
        and "issue_fingerprint" in p
        and "final_retained_candidate_validation" in p
    ),
    "atomic_candidate_selection": (
        "candidate_selection is not None" in d
        and "candidate_selection=(" in p
    ),
    "paragraph_scoped_readability": "_readability_review_text" in p,
    "lexical_scope_memory_quarantine": (
        "target_omits_source_lexical_member" in n
        and "foreign_expression_requires_review" in n
    ),
    "source_aligned_note_marker_relocation": (
        "relocated_aligned_sentence_terminal_note_marker" in i
    ),
    "lexically_safe_critique_rebind": (
        "_critique_survives_canonicalization" in p
        and "lexically_identical_canonical_rebind" in p
    ),
    "identity_before_final_quality": (
        "Paragraph identity is part of the exact candidate" in p
        and p.find("_canonical_chunk_paragraph_identity(chunk, translation)")
        < p.find("canonical_candidate_hash = _candidate_text_hash")
    ),
    "atomic_final_quality_checkpoint": (
        "final_quality_admission is not None" in d
        and "final_quality_admission=(" in p
    ),
    "resumable_source_obligation_repair": (
        "source_obligation_recovery_v1" in p
        and "source_obligation_recovery_reused" in p
        and "source_obligation_resolution=" in p
        and "source_obligation_resolution is not None" in d
    ),
    "exact_final_quality_repair": (
        "exact_final_quality_repair" in p
        and "_minimal_unique_local_edit" in p
    ),
    "aligned_reviewed_memory": (
        "alignment_status" in n
        and "_reconcile_committed_terminology" in p
    ),
    "source_bounded_notes": "_PLAIN_TRAILING_NOTE_RE" in i,
    "dimension_gated_style": "final_scores" in m,
    "unchanged_issue_attribution": (
        "_proven_unchanged_issue" in p
        and "newly_observed_unchanged_issue" in p
        and "candidate_attribution_uncertain" in p
    ),
    "partial_readability_evidence": (
        "individually_valid_issue_count" in p
        and "readability_issues" in p
    ),
    "source_scoped_optional_plural": (
        "spaced_optional_plural_artifacts" in i
        and "source_optional_plural_spacing" in i
    ),
    "focused_reviewer_trial_only": (
        "review_attachment" in c
        and "review_attachment" not in p
    ),
}
print(checks)
assert all(checks.values()), checks
print("RUNNING_V2217_CONFIRMED")
'

echo "========== VERIFY 9ROUTER UNCHANGED =========="
[ "$(docker inspect -f '{{.Image}}' 9router)" = "$NINE_IMAGE" ]
[ "$(docker inspect -f '{{.State.StartedAt}}' 9router)" = "$NINE_STARTED" ]
[ "$(docker inspect -f '{{.Id}}' 9router)" = "$NINE_CONTAINER_ID" ]
verify_router_unchanged post_install
REPLACED=0

echo "========== TARJOMEH-ONLY FINAL CLEANUP =========="
echo "Previous Tarjomeh image retained for rollback: $ROLLBACK"
echo "Only the candidate alias is removed. No 9router resource is changed."
docker image rm "$CANDIDATE" >/dev/null 2>&1 || true
[ "$(docker inspect -f '{{.Id}}' 9router)" = "$NINE_CONTAINER_ID" ]
[ "$(docker inspect -f '{{.Image}}' 9router)" = "$NINE_IMAGE" ]
[ "$(docker inspect -f '{{.State.StartedAt}}' 9router)" = "$NINE_STARTED" ]
verify_router_unchanged post_cleanup

echo "========== FINAL STATE =========="
git rev-parse HEAD
git tag --points-at HEAD
docker ps --format "table {{.Names}}\t{{.Image}}\t{{.Status}}\t{{.Ports}}"
df -h /
docker system df
echo "Deployment $TAG completed. Running 9router was unchanged."
