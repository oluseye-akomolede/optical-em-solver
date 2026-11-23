# gpu-solves Specification

## Purpose

How an owner upload that needs a GPU is run on the cluster's RTX A4000s as a
bounded Kubernetes Job, and how a job that does not fit the card still reaches
the owner with an honest message.

## ADDED Requirements

### Requirement: A GPU job is a bounded Kubernetes Job on one A4000

A GPU solve SHALL run as a `batch/v1` Job in namespace `mode-search-engine`,
pinned by `nodeSelector` to `kubernetes.io/hostname: <gpu node>` and
`nvidia.com/gpu.product: NVIDIA-RTX-A4000`, and
SHALL request exactly one GPU with `requests` equal to `limits`.

The GPU node SHALL be set by the operator through the environment variable
`MSE_GPU_NODE`, read by the app at its impure boundary and passed into the
manifest builder, which stays a pure function of its arguments. The default
SHALL be `gpu-node-a`.

Which node the product's cards live on is a platform decision, not a code one.
The owner's 2026-10-16 pin to `gpu-node-b` (because `gpu-node-a` held the
hcm team's cards) was superseded on 2026-11-18, when worker2's A4000s were
reallocated to ComfyUI. Hardcoding the node made that reallocation a code
change; reading it from the environment makes it a Deployment variable, so the
product can move with the cards without a rebuild.

The `nvidia.com/gpu.product` selector SHALL remain on every GPU pod regardless
of the node, so a node that acquires a different card cannot silently serve the
product's jobs.

An empty or whitespace-only `MSE_GPU_NODE` SHALL fall back to the default
rather than pinning the pod to an empty hostname: such a pod sits `Pending` on
a name that matches nothing, which is indistinguishable from the capacity
problem this setting exists to avoid.

Because the quota is `requests.nvidia.com/gpu: '1'` and `count/jobs.batch: '1'`,
at most one GPU solve runs at a time. That is the owner's choice (one GPU, one
solve at a time), and it is enforced by the quota, not merely by the launcher.

The Job SHALL set `activeDeadlineSeconds`, so a run that hangs is stopped by the
cluster and not left occupying the single GPU slot indefinitely.

#### Scenario: the manifest a GPU job is submitted with
- **WHEN** a job routed to the GPU route is launched as a cluster Job
- **THEN** its container requests `nvidia.com/gpu: 1`
- **AND** `requests` and `limits` are equal for cpu, memory and the GPU
- **AND** `activeDeadlineSeconds` is a positive integer
- **AND** the pod's `nodeSelector` carries `kubernetes.io/hostname` set from
  `MSE_GPU_NODE` (default `gpu-node-a`) and
  `nvidia.com/gpu.product: NVIDIA-RTX-A4000`

#### Scenario: a reallocation reaches the manifest without a rebuild
- **WHEN** `MSE_GPU_NODE` names a different node
- **THEN** the Job manifest submitted through the app's launcher pins that node
- **AND** the `nvidia.com/gpu.product` selector is still present

#### Scenario: a blank node setting falls back to the default
- **WHEN** `MSE_GPU_NODE` is empty or whitespace
- **THEN** the manifest pins the default node, never an empty hostname

#### Scenario: the GPU Job pod is one the cluster will ADMIT
- **WHEN** a GPU solve's Job manifest is built by the launcher the app uses
- **THEN** the pod satisfies the cluster's `mse-worker1-gpu-priority` admission
  rule: it either carries `priorityClassName: mse-hlst-low` or is pinned off
  `gpu-node-a`

Pinning a GPU pod TO `gpu-node-a` does not satisfy that rule -- it defeats
both of its arms. So while the node setting names worker1, the priority class
is what makes the pod admissible. Without it the Job is refused at admission
with `FailedCreate`: no pod is created, no log line names the cause, and the
Job still occupies the app's single job slot. That is what the 2026-11-18
deploy produced, and why it was rolled back.

The class SHALL come from `MSE_GPU_PRIORITY_CLASS` (default `mse-hlst-low`),
read at the app's impure boundary like `MSE_GPU_NODE`, and SHALL be applied to
every GPU Job pod regardless of node: the class is the cluster's lowest
(`preemptionPolicy: Never`), so it is inert on a node without the policy, while
branching on the node name would be a second copy of the policy's rule and the
drift it invites. A blank value SHALL fall back to the default, because a
blank class is refused exactly like an absent one. CPU Jobs SHALL NOT carry it:
lowering their priority is a real scheduling change, not a harmless default.

The test SHALL evaluate the policy's rule against the manifest the launcher
actually builds, so a pod the cluster would refuse fails at commit time rather
than after a deploy.

#### Scenario: a GPU pod without the class fails before the deploy
- **WHEN** the priority class is dropped from the manifest the launcher builds
- **THEN** the policy test fails, naming the missing class
- **AND** the test that checks the policy rule itself still passes, so the
  failure is attributed to the manifest and not to the rule

#### Scenario: the priority class follows its setting
- **WHEN** `MSE_GPU_PRIORITY_CLASS` names a different class, or is empty
- **THEN** the manifest the launcher builds carries that class, or the default,
  and the pod remains admissible either way

#### Scenario: a preempted solve is not blamed on the object
- **WHEN** a GPU solve's pod terminates `Evicted`
- **THEN** the owner is told the graphics card was needed for other work and
  that retrying is the fix
- **AND** is NOT told to try a simpler object, which is advice for a different
  hardware failure about an object that is fine

Carrying the cluster's lowest priority class is what makes an owner's solve
preemptible on `gpu-node-a`. That is the deliberate trade: the card is
shared, and platform work wins. The consequence is that preemption must read as
preemption, not as the object being too complex.

#### Scenario: thread counts match the CPU limit
- **WHEN** the GPU Job manifest is built
- **THEN** `OMP_NUM_THREADS`, `MKL_NUM_THREADS`, `OPENBLAS_NUM_THREADS` and
  `NUMEXPR_NUM_THREADS` equal the container's CPU limit
- **AND** they are not left unset

#### Scenario: the backend name is one the solver accepts
- **WHEN** the GPU Job manifest is built
- **THEN** `MSE_SOLVER_BACKEND` is a member of `mse_backend.BACKENDS`
- **AND** it is not `mse_backend.CPU`

The value SHALL be taken from `mse_backend`, never written as a literal. A
literal agreed with the test that checked it and disagreed with the solver: the
manifest said `cuda`, the solver accepts only `cpu` and `gpu`, and every A4000
job died at backend selection while the suite stayed green.

#### Scenario: the GPU Job runs a CUDA-capable image
- **WHEN** a GPU Job is launched
- **THEN** its container image is `MSE_SOLVER_GPU_IMAGE`
- **AND** that is a separate setting from `MSE_SOLVER_IMAGE`, which is the CPU
  image and has no CUDA stack

`MSE_SOLVER_GPU_IMAGE` SHALL NOT fall back to `MSE_SOLVER_IMAGE`. Launching a
GPU job with no CUDA image SHALL be refused before the Job is created, rather
than run on the CPU image and fail at import after taking the single GPU slot.
The app SHALL still start when the setting is absent, so that a missing GPU
setting cannot take the site down for CPU solves that would have worked.

### Requirement: The GPU route is chosen by a setting, and the Jetson stays reachable

The environment variable `MSE_GPU_ROUTE` SHALL select where a GPU-needing job
runs, and SHALL take the values `cluster` (default), `jetson`, and `fallback`:

- `cluster`: the A4000 Job.
- `jetson`: the existing pull worker.
- `fallback`: the A4000 Job when the GPU quota slot is free, otherwise the
  Jetson.

An unrecognised value SHALL be treated as `cluster` rather than raising, so a
typo in a deployment environment cannot take the site down.

The Jetson route and its worker SHALL remain in place. This capability adds a
route; it does not remove the Jetson.

#### Scenario: the default sends a GPU job to the cluster
- **WHEN** `MSE_GPU_ROUTE` is unset and an upload's estimate is at or above
  `gpu_min_tets()`
- **THEN** the job is created with the cluster-GPU target

#### Scenario: the Jetson is still selectable
- **WHEN** `MSE_GPU_ROUTE` is `jetson`
- **THEN** the same upload is created with the Jetson target
- **AND** no GPU Job manifest is built for it

#### Scenario: an unknown value does not break uploads
- **WHEN** `MSE_GPU_ROUTE` is set to a value that is not one of the three
- **THEN** the job is created with the cluster-GPU target
- **AND** the upload does not fail

### Requirement: A job too big for the card ends with an honest message

When a GPU job fails because it does not fit the card's memory, the row's
`message` SHALL state that in plain language -- that the model did not fit the
GPU -- and SHALL NOT say "contact support" or leave a bare exception. This is
the same contract the Jetson GPU-out-of-memory path already meets.

#### Scenario: an out-of-memory GPU job is explained, not blamed on the user
- **WHEN** a GPU job fails with an error that names an out-of-memory condition
- **THEN** the job's `message` says the model did not fit the GPU
- **AND** the message is not the "contact support" text
