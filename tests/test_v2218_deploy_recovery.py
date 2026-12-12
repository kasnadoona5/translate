"""Verify deployment rollback without Docker or writes to deployment paths."""

import shutil
import subprocess
from pathlib import Path

import pytest

from tarjomeh.runtime import _v2218_behavior_probes, runtime_capabilities


ROOT = Path(__file__).resolve().parents[1]
INSTALLER = ROOT / "scripts" / "deploy_tarjomeh_v2218.sh"


@pytest.mark.parametrize(
    "mode, diagnostic",
    [
        ("healthy", "The previous Tarjomeh image was restored and is healthy."),
        ("compose_failure", "Compose could not start Tarjomeh."),
        ("wrong_rollback_tag", "rollback image does not match"),
        ("wrong_running_image", "previous image and healthy container were not confirmed"),
        ("unhealthy", "previous image and healthy container were not confirmed"),
        ("router_changed", "9router identity was not confirmed"),
    ],
)
def test_rollback_requires_exact_healthy_image_and_preserves_original_failure(mode, diagnostic):
    source = INSTALLER.read_text(encoding="utf-8")
    functions = source.split("wait_for_tarjomeh_health() {", 1)[1].split(
        'echo "========== PRECHECK', 1
    )[0]
    script = r"""
set -Eeuo pipefail
MODE=$1
CONTAINER=translate_tarjomeh_1
SERVICE=tarjomeh
OLD_IMAGE=sha256:old
ROLLBACK=translate_tarjomeh:rollback-offline
BACKUP=/unused/verified-backup
OVERLAY_DOCKERFILE=''
DB_SNAPSHOT=''
REPLACED=1
COMPOSE=(stub_compose)
sleep() { :; }
verify_router_unchanged() {
    [ "$1" = rollback ] && [ "$MODE" != router_changed ]
}
stub_compose() {
    [ "$*" = "up -d --no-deps tarjomeh" ] && [ "$MODE" != compose_failure ]
}
docker() {
    case "$1 $2" in
        'image inspect')
            [ "$*" = "image inspect -f {{.Id}} $ROLLBACK" ] || return 99
            if [ "$MODE" = wrong_rollback_tag ]; then echo sha256:other; else echo "$OLD_IMAGE"; fi ;;
        'image tag') [ "$*" = "image tag $ROLLBACK translate_tarjomeh:latest" ] ;;
        'inspect -f')
            [ "$4" = "$CONTAINER" ] || return 99
            case "$3" in
                '{{.Id}}') echo container ;;
                *)
                    case "$MODE" in
                        wrong_running_image) echo "sha256:other true healthy" ;;
                        unhealthy) echo "$OLD_IMAGE true unhealthy" ;;
                        *) echo "$OLD_IMAGE true healthy" ;;
                    esac ;;
            esac ;;
        'rm -f') [ "$3" = "$CONTAINER" ] ;;
        *) return 99 ;;
    esac
}
""" + "wait_for_tarjomeh_health() {" + functions + "\n(exit 23)\n"
    bash = shutil.which("bash")
    assert bash
    result = subprocess.run(
        [bash, "-s", "--", mode], input=script, text=True, capture_output=True, check=False,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 23, output
    assert diagnostic in output
    assert "Recovery backup retained: /unused/verified-backup" in output
    assert ("The previous Tarjomeh image was restored" in output) == (mode == "healthy")


def test_installer_preserves_recovery_resources_and_existing_space_gates():
    source = INSTALLER.read_text(encoding="utf-8")
    assert "rm -rf" not in source
    assert "OLD_BACKUPS" not in source and "JOB_BACKUP_ROOT" not in source
    assert "stale_rollback" not in source and "(rollback|candidate)" not in source
    assert "docker system prune" not in source and "docker volume prune" not in source
    assert source.index("MIN_BACKUP_FREE=") < source.index("source.backup(snapshot)")
    assert source.index("Restored SQLite snapshot failed integrity check") < source.index(
        "REPLACED=1"
    )
    assert 'docker image tag "$OLD_IMAGE" "$ROLLBACK"' in source
    assert 'wait_for_tarjomeh_health "$CANDIDATE_IMAGE"' in source
    assert "verify_router_unchanged post_install" in source
    assert "verify_router_unchanged post_cleanup" in source


def test_release_runtime_probe_exercises_source_bound_admission():
    assert runtime_capabilities()["capabilities"]["source_bound_paragraph_admission"]
    assert _v2218_behavior_probes() == {"source_bound_paragraph_admission": True}
