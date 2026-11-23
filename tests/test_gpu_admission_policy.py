"""Does the cluster ADMIT the Job pod this app builds?

`mse-worker1-gpu-priority` is a cluster ValidityAdmissionPolicy (owner rule
11-12) that refuses a pod requesting `nvidia.com/gpu` unless it names the
priority class `mse-hlst-low` or is pinned off gpu-node-a. A violation is
not a runtime error: the Job goes to `FailedCreate`, no pod ever exists, and
the app's single job slot stays held. The deploy that moved GPU solves to
worker1 was rolled back for exactly this (2026-11-18).

The tests here do not restate the policy's purpose. They implement its
rule -- transcribed from the live object, quoted below -- and apply it to the
manifest the launcher actually builds, so a pod the cluster would refuse fails
here instead of after a deploy.

THE RULE, from `kubectl get validatingadmissionpolicy mse-worker1-gpu-priority`:

  validation: '!variables.wantsGpu || variables.lowClass || variables.pinnedOffWorker1'
  wantsGpu:    any container (incl. initContainers) has 'nvidia.com/gpu' in
               resources.limits OR resources.requests
  lowClass:    spec.priorityClassName == 'mse-hlst-low'
  pinnedOffWorker1:
               (nodeName set and != 'gpu-node-a')
               OR (nodeName unset/empty AND nodeSelector['kubernetes.io/hostname']
                   is set and != 'gpu-node-a')

Note the asymmetry that caused the rollback: pinning a pod TO gpu-node-a
does not satisfy `pinnedOffWorker1` -- it defeats both arms. A pod on worker1
is admissible only by naming the class.
"""

import pathlib
import sys

import pytest

# Import the APP's jobs module explicitly. `import jobs` alone resolves by
# whatever `PYTHONPATH` happens to list first, and `dockerfiles/maxwell_solver`
# is on that path for the solver tests: a stray `jobs.py` there shadowed
# `web/jobs.py` and made this whole file exercise the wrong module (it passed
# under a mutant that stripped the priority class). Same preamble the other web
# tests use.
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "web"))
import jobs as JOBS  # noqa: E402

# NOT ``assert JOBS.__file__.endswith("web/jobs.py")``: with the insert above
# that can never fail, because `web` is unconditionally first on sys.path. An
# unfalsifiable assertion is worse than none -- it reads as a guard and bites
# nothing. This checks the module actually CARRIES the code under test, which
# is a real property: it fails if the import resolves to any other `jobs`
# module, which is precisely the defect that let a class-stripping mutant pass
# 11 tests.
assert callable(getattr(JOBS, "K8sJobLauncher", None)), (
    f"imported the wrong module (no K8sJobLauncher): {JOBS.__file__}")

WORKER1 = "gpu-node-a"
REQUIRED_CLASS = "mse-hlst-low"


def policy_admits(pod_spec: dict, required_class: str = REQUIRED_CLASS) -> bool:
    """The cluster policy's rule, applied to one pod spec.

    A direct transcription of the three variables below. Written as code
    rather than pulled from the cluster so the test runs without a cluster,
    and kept small so it is checkable against the quote above: if the rule
    changes, this is the one place to change, and a test asserts this
    function's own verdicts against known-good and known-bad pod specs.
    """
    containers = list(pod_spec.get("containers") or [])
    containers += list(pod_spec.get("initContainers") or [])

    wants_gpu = False
    for c in containers:
        res = c.get("resources") or {}
        for key in ("limits", "requests"):
            if "nvidia.com/gpu" in (res.get(key) or {}):
                wants_gpu = True

    low_class = pod_spec.get("priorityClassName") == required_class

    node_name = pod_spec.get("nodeName")
    on_named_node = bool(node_name) and node_name != WORKER1
    selector = pod_spec.get("nodeSelector") or {}
    pinned_off = (
        not node_name
        and "kubernetes.io/hostname" in selector
        and selector["kubernetes.io/hostname"] != WORKER1
    )

    return not wants_gpu or low_class or on_named_node or pinned_off


def _launcher():
    """The launcher as ``app.py`` constructs it, with a GPU image present."""
    return JOBS.K8sJobLauncher(
        namespace="mode-search-engine",
        image="registry/mse-solver:cpu",
        gpu_image="registry/mse-solver:gpu",
        pull_secret="mse-pull",
    )


def _gpu_manifest(gpu=True, **kwargs):
    """The launcher's real manifest, through its caller."""
    return _launcher().manifest(
        "mse-test-job", "upload-abc", 1.0, 6, gpu=gpu, kind="td", **kwargs,
    )


def test_the_test_rule_itself_refuses_the_pod_that_was_rolled_back():
    """Guard the guard: the transcribed rule must reject the real failure.

    Without this, a rule copied wrongly -- say `pinnedOffWorker1` returning
    True for worker1 -- would pass every test below and certify the very pod
    the cluster refused.
    """
    rolled_back = {
        "containers": [{"resources": {
            "requests": {"nvidia.com/gpu": 1},
            "limits": {"nvidia.com/gpu": 1}}}],
        "nodeSelector": {"kubernetes.io/hostname": WORKER1},
    }
    assert policy_admits(rolled_back) is False

    # And it must ACCEPT what the cluster accepts, or it is just "always say
    # no" -- which would pass the test above and fail the app.
    assert policy_admits(
        {**rolled_back, "priorityClassName": REQUIRED_CLASS}) is True
    assert policy_admits(
        {"containers": rolled_back["containers"],
         "nodeSelector": {"kubernetes.io/hostname": "gpu-node-b"}}) is True
    assert policy_admits(
        {"containers": [{}]}) is True, "a CPU pod is not the policy's business"


def test_the_gpu_job_the_app_builds_is_admitted_by_the_cluster_policy():
    """The Job a GPU upload produces must pass the cluster's admission rule.

    This is the regression test for the rollback: if the class is ever
    dropped from the manifest, or the node moves back to worker1 without one,
    this fails at commit time rather than as a FailedCreate after a deploy.
    """
    pod_spec = _gpu_manifest()["spec"]["template"]["spec"]
    assert policy_admits(pod_spec), (
        "the cluster would refuse this pod (FailedCreate, no pods). "
        f"nodeSelector={pod_spec.get('nodeSelector')!r} "
        f"priorityClassName={pod_spec.get('priorityClassName')!r}"
    )


@pytest.mark.parametrize("env_value,expected", [
    (None, REQUIRED_CLASS),          # unset: the default applies
    ("", REQUIRED_CLASS),            # blank is not a class; falls back
    ("   ", REQUIRED_CLASS),         # whitespace is not a class either
    ("mse-other-class", "mse-other-class"),
])
def test_the_class_comes_from_the_setting(env_value, expected):
    """MSE_GPU_PRIORITY_CLASS decides the class, through the app's caller.

    Tested at the launcher rather than in ``build_job_manifest`` alone: a
    manifest-only test stays green under a launcher that accepts the variable
    and never passes it, which is the defect this setting could ship.
    """
    import os
    from unittest import mock

    env = {} if env_value is None else {"MSE_GPU_PRIORITY_CLASS": env_value}
    cleared = {k: v for k, v in os.environ.items()
               if k != "MSE_GPU_PRIORITY_CLASS"}
    cleared.update(env)
    with mock.patch.dict(os.environ, cleared, clear=True):
        pod_spec = _gpu_manifest()["spec"]["template"]["spec"]
    assert pod_spec.get("priorityClassName") == expected


def test_a_blank_class_is_still_admissible():
    """A blank setting must not produce an inadmissible pod.

    A blank class string is not "no class": the policy compares the string to
    `mse-hlst-low`, so `priorityClassName: ""` is refused exactly like an
    absent one -- but only after a deploy, which is the failure mode this whole
    change exists to prevent.
    """
    import os
    from unittest import mock

    cleared = {k: v for k, v in os.environ.items()
               if k != "MSE_GPU_PRIORITY_CLASS"}
    cleared["MSE_GPU_PRIORITY_CLASS"] = ""
    with mock.patch.dict(os.environ, cleared, clear=True):
        pod_spec = _gpu_manifest()["spec"]["template"]["spec"]
    assert pod_spec.get("priorityClassName") == REQUIRED_CLASS
    assert policy_admits(pod_spec)


def test_a_cpu_job_still_carries_no_priority_class():
    """CPU Jobs are deliberately out of scope; the policy does not touch them.

    Adding the class to every Job would be a real change to CPU scheduling
    (a lower priority means other work can evict those too), not a harmless
    default, so it is pinned here as the stated scope of the setting.
    """
    pod_spec = _gpu_manifest(gpu=False)["spec"]["template"]["spec"]
    assert "priorityClassName" not in pod_spec
    resources = pod_spec["containers"][0]["resources"]
    assert "nvidia.com/gpu" not in resources["limits"]
    assert "nvidia.com/gpu" not in resources["requests"]
    # A CPU pod that names no GPU is admissible by the policy's first arm,
    # which is why leaving it alone is safe.
    assert policy_admits(pod_spec)
