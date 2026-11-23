"""What the owner is told when a GPU solve is preempted.

GPU solves carry the cluster's lowest priority class by design, so platform
work can reclaim the card mid-solve and the pod is Evicted. Before this, an
Evicted pod fell through to ``BackoffLimitExceeded`` and the owner was told to
"try a simpler object" -- advice for a problem they do not have, about an
object that was fine, sending them to redo work rather than retry.

These tests go through ``failure_message``, which is what the job page calls,
rather than asserting on ``FAILURE_MESSAGES`` directly: the dict being right
does not help if the key never reaches the message the owner reads.
"""

import pathlib
import sys

# See the note in test_gpu_admission_policy.py: a bare `import jobs` resolves by
# PYTHONPATH order and can pick up a stray copy outside `web/`.
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "web"))
import jobs as JOBS  # noqa: E402

# See test_gpu_admission_policy.py: a path check here would be unfalsifiable.
# Assert the module carries the function these tests exercise instead.
assert callable(getattr(JOBS, "_failed_reason", None)), (
    f"imported the wrong module (no _failed_reason): {JOBS.__file__}")


def _fake_job(condition_reason: str):
    """A Job whose only Failed condition carries ``condition_reason``."""
    return type("Job", (), {
        "status": type("Status", (), {
            "conditions": [
                type("Cond", (), {
                    "type": "Failed", "status": "True",
                    "reason": condition_reason,
                })()
            ],
        })(),
    })()


def _pod_with_terminated_reason(reason: str) -> dict:
    """A pod shaped the way the Python client returns one."""
    return {
        "status": {
            "container_statuses": [
                {"state": {"terminated": {"reason": reason, "exit_code": 137}}}
            ]
        }
    }


def test_a_preempted_solve_does_not_tell_the_owner_to_simplify_the_object():
    """The exact wrong advice the row named, pinned as absent."""
    reason = JOBS._failed_reason(
        _fake_job("BackoffLimitExceeded"),
        [_pod_with_terminated_reason("Evicted")],
    )
    assert reason == "Evicted", (
        "the pod's Evicted reason must beat the Job's unhelpful condition, "
        "which is what every failure under backoffLimit: 0 reports"
    )

    message = JOBS.failure_message(reason)
    assert "simpler object" not in message, (
        f"a preemption is not the object's fault, but the owner is told: {message!r}"
    )
    assert "retry" in message.lower(), "the fix is to retry, so say so"
    assert "graphics card" in message, "the message must say the machine was taken"


def test_an_eviction_is_not_confused_with_an_oom():
    """Two different hardware stories; the owner's next step differs.

    OOM means "this object needs more than the card has". Eviction means "the
    card went to someone else". Collapsing them would tell an owner to reduce
    modes for a run that was interrupted, which is the old bug in a new place.
    """
    oom = JOBS.failure_message("OOMKilled")
    evicted = JOBS.failure_message("Evicted")
    assert oom != evicted
    assert "memory" in oom.lower()
    assert "memory" not in evicted.lower()


def test_an_unknown_reason_still_falls_back_rather_than_leaking_a_token():
    """The existing contract, restated because this change touches the table."""
    assert JOBS.failure_message("SomeNewK8sReason") == JOBS.FAILURE_DEFAULT
    assert "SomeNewK8sReason" not in JOBS.failure_message("SomeNewK8sReason")
