"""The deploy fact — which commit is actually serving traffic (tms#158 part 1).

``merged_at`` (#168) proves a fix merged. It does not prove the fix is *running*,
and the fleet has a documented failure class where those two differ:
``[CI gates decoupled]`` ("a green PR does not mean deployed"), and
``[deploy-drift]`` — the incident class ``tower-fleet/scripts/check-deploy-drift.sh``
was written for. So the register needs a second fact, read from the thing that
serves traffic, before anything may claim a fix is verified.

This module is the evidence half: it reads the image the **running pod** is
serving and resolves the commit that image was built from.

Why the pod and not the manifest
--------------------------------
``kustomization.yaml``'s ``images[].newTag`` overrides the tag written in
``deployment.yaml`` for every kustomized app in the fleet, so a verifier that
reads a manifest reports on the tag somebody *typed* — it never saw a pull. And
even a correct manifest tag is intent, not fact: ArgoCD Image Updater can stall
after the manifest has moved, which is precisely the drift this is meant to
catch. Both are wrong, so neither is read. The only input is
``kubectl get pods -n <namespace> -o json`` on live pods; a pod that is
terminating, not ``Running``, or belongs to a different workload (the
``garmin-doctor-purge`` CronJob pod runs ``postgres:16-alpine`` in the same
namespace) is not evidence about the app.

Why an image tag has to be resolved at all
------------------------------------------
The fleet does not serve sha tags. Live CI (``deploy-to-k8s.yml``) creates a
git tag ``vX.Y.Z`` on the commit it checked out, builds that same checkout and
pushes ``:<version>``; ArgoCD Image Updater then points ``newTag`` at that
version. So the pod's image tag names a **commit ref**, and
``gh api repos/<slug>/commits/<tag>`` resolves it to the commit the image was
built from — the same gh boundary #168 uses. A moving tag (``latest``) is
refused rather than resolved: "whatever ``latest`` points at now" is not a
claim about what this pod pulled.

Arms — each names a fact, and none of them is "not deployed"
------------------------------------------------------------
=================  ===========================================================
arm                fact
=================  ===========================================================
``resolved``       every pod of the workload serves one image, and that image's
                   tag resolved to exactly one commit sha
``unmapped``       the repo has no K8s deployment in :data:`DEPLOYMENTS`
                   (arr-stack, cron jobs, live checkouts — the #158 out-of-scope
                   list, which get the manual verb and nothing automatic)
``unreadable``     kubectl failed, no ``Running`` pod, or the container is absent
``unresolvable``   the image names no commit: no tag, a moving tag, or a tag
                   this repo does not publish (``gh-failure`` instead when gh
                   could not answer — an outage is not an unpublished tag)
``split``          workloads (or replicas) resolved to *different* commits
=================  ===========================================================

The absent arms are deliberately not ``not-deployed``. ADR-003: absence of
evidence may never select a negative claim. "I could not read this" and "the
running commit does not contain the merge" are different facts, and only the
second one may escalate to a follow-up (#158 part 3). #158 part 2
(``defect_verify``) is what turns a ``resolved`` sha into a containment
question against the merge commit.

CLI: ``tms defect deployed-sha <repo> [--json]`` (read-only; no database).
Exit 0 = ``resolved``, 1 = any other arm, 2 = usage error.
"""

import argparse
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass

from tms import defect_merge as _merge
from tms.wrap_on_terminal import REPO_TO_GH

# ── vocabulary ───────────────────────────────────────────────────

RESOLVED = "resolved"
UNMAPPED = "unmapped"
UNREADABLE = "unreadable"
UNRESOLVABLE = "unresolvable"
SPLIT = "split"

#: Ordered so every report prints the same table, zeros included.
ARMS = (RESOLVED, UNMAPPED, UNREADABLE, UNRESOLVABLE, SPLIT)

#: Reasons a workload produced no commit. They are the arm's evidence, printed
#: and asserted on — "unreadable" alone would not say whether kubectl was down
#: or the pod was simply gone.
KUBECTL_FAILURE = "kubectl-failure"
NO_RUNNING_POD = "no-running-pod"
CONTAINER_ABSENT = "container-absent"
TAG_ABSENT = "tag-absent"
MOVING_TAG = "moving-tag"
TAG_UNRESOLVED = "tag-unresolved"
REPO_UNREADABLE = "repo-unreadable"
GH_FAILURE = "gh-failure"
WORKLOADS_DISAGREE = "workloads-disagree"
NO_DEPLOYMENT = "no-deployment-registered"

#: Reasons that mean "the tooling could not answer", as distinct from a fact
#: about the app. A gh outage, an unreadable repo and an unpublished tag all
#: leave the arm ``unresolvable``, but only the first two are outages a cron must
#: not mistake for a healthy sweep — so the reason, not the arm, is what an exit
#: status reads (#171's verifier and #173's sweep alias this frozenset).
TRANSIENT_REASONS = frozenset({KUBECTL_FAILURE, GH_FAILURE, REPO_UNREADABLE})

_ARM_FOR_REASON = {
    WORKLOADS_DISAGREE: SPLIT,
    TAG_ABSENT: UNRESOLVABLE,
    MOVING_TAG: UNRESOLVABLE,
    TAG_UNRESOLVED: UNRESOLVABLE,
    REPO_UNREADABLE: UNRESOLVABLE,
    GH_FAILURE: UNRESOLVABLE,
}

#: The **only** status that is a gh *answer* about this ref. Measured with the
#: real ``gh`` against this fleet (2026-11-29): an unknown ref in a repo the
#: token can read is always 422 — ``palimpsest:v1.0.13``, ``home-portal:v0.0.0-nope``
#: and ``tms:nonexistent-tag-xyz`` all return
#: ``gh: No commit found for SHA: <tag> (HTTP 422)``.
_TAG_ABSENT_HTTP = ("(HTTP 422)",)

#: 404 is not an answer about the ref. GitHub returns it when the **repo** is
#: absent or invisible to this token (``bogocat/nonexistent-xyz`` → 404; a valid
#: but unscoped token also gets 404, while a bogus one gets 401 ``Bad
#: credentials``). A wrong slug in :data:`DEPLOYMENTS` or a lost repo grant must
#: therefore never be recorded as "their CI does not tag its releases" — that is
#: a permanent, decided claim produced by a check that could not falsify it.
_REPO_UNREADABLE_HTTP = ("(HTTP 404)",)

#: Tags that name no commit by construction. ``latest`` is what garmin-doctor's
#: api serves today; reading it as "the newest commit" would be an assertion
#: the pod cannot support.
MOVING_TAGS = frozenset({"latest", "stable", "edge", "main", "master", "dev"})

_FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


# ── the deployment registry ──────────────────────────────────────


@dataclass(frozen=True)
class Deployment:
    """One workload whose pods serve a registered app's traffic.

    ``container`` is the container in that workload that runs the app image —
    a pod can carry sidecars, and picking ``containers[0]`` would silently
    report the wrong image the first time one is added.
    """

    repo: str
    namespace: str
    workload: str
    container: str


#: The K8s half of the fleet: repo → the workloads that serve it. Adding an app
#: is one entry here. A repo that is **absent** is ``unmapped`` — not
#: "not deployed" — and reaches the register only through the manual verb.
#:
#: Read from the live cluster (``kubectl get deploy -A``, 2026-11-28): the
#: palimpsest and garmin-doctor apps each serve from two workloads, which is
#: why a repo maps to a tuple and every workload has to agree.
DEPLOYMENTS = {
    "home-portal": (
        Deployment("home-portal", "home-portal", "home-portal", "home-portal"),
    ),
    "garden": (
        Deployment("garden", "garden", "garden", "garden"),
    ),
    "garmin-doctor": (
        Deployment("garmin-doctor", "garmin-doctor", "garmin-doctor-api",
                   "garmin-doctor-api"),
        Deployment("garmin-doctor", "garmin-doctor", "garmin-doctor-web",
                   "garmin-doctor-web"),
    ),
    "palimpsest": (
        Deployment("palimpsest", "palimpsest", "palimpsest-api",
                   "palimpsest-api"),
        Deployment("palimpsest", "palimpsest", "palimpsest-web",
                   "palimpsest-web"),
    ),
}


# ── the evidence record ──────────────────────────────────────────


@dataclass(frozen=True)
class DeployEvidence:
    """What the cluster proves about one repo's running commit."""

    arm: str
    repo: str
    deployed_sha: str | None = None
    images: tuple = ()
    workloads: tuple = ()
    reason: str | None = None

    def __post_init__(self):
        if self.arm not in ARMS:
            raise ValueError(f"arm must be one of {list(ARMS)}, "
                             f"got {self.arm!r}")
        object.__setattr__(self, "images", tuple(self.images))
        object.__setattr__(self, "workloads", tuple(self.workloads))

    @property
    def resolved(self):
        return self.arm == RESOLVED

    def as_dict(self):
        return {
            "arm": self.arm,
            "repo": self.repo,
            "deployed_sha": self.deployed_sha,
            "images": list(self.images),
            "workloads": list(self.workloads),
            "reason": self.reason,
        }

    def __str__(self):
        parts = [self.arm, f"repo={self.repo}"]
        if self.deployed_sha:
            parts.append(f"deployed_sha={self.deployed_sha}")
        if self.images:
            parts.append("image=" + ",".join(self.images))
        if self.workloads:
            parts.append("workloads=" + ",".join(self.workloads))
        if self.reason:
            parts.append(f"reason={self.reason}")
        return " ".join(parts)


@dataclass(frozen=True)
class WorkloadEvidence:
    """One workload's answer: an image and its commit, or a reason neither."""

    workload: str
    image: str | None = None
    sha: str | None = None
    reason: str | None = None
    images: tuple = ()

    def __post_init__(self):
        object.__setattr__(self, "images", tuple(self.images))

    @property
    def reported_images(self):
        """Every image this workload served — more than one only on a split."""
        if self.images:
            return self.images
        return (self.image,) if self.image else ()


# ── the boundaries (both injected in tests) ──────────────────────


def _run_kubectl(argv, timeout=20):
    """Run ``kubectl <argv>`` read-only. Never raises.

    Only ``get`` verbs are ever issued by this module — the verifier has no
    write path to the cluster, by construction.
    """
    try:
        proc = subprocess.run(["kubectl", *argv], capture_output=True,
                              text=True, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return 127, "", str(exc)
    return proc.returncode, proc.stdout, proc.stderr


class _Pods:
    """``kubectl get pods`` per namespace, cached for one evidence read."""

    def __init__(self, runner):
        self.runner = runner
        self._cache = {}

    def items(self, namespace):
        """The pod list, or ``None`` when the read failed or was unparseable.

        ``None`` is not an empty list on purpose: "kubectl is down" and "the
        namespace has no pods" are the same arm but different reasons, and a
        verifier that conflated them would report a broken kubeconfig as an
        empty deployment.
        """
        if namespace not in self._cache:
            rc, out, _err = self.runner(
                ["get", "pods", "-n", namespace, "-o", "json"])
            items = None
            if rc == 0:
                try:
                    payload = json.loads(out)
                except (TypeError, ValueError):
                    payload = None
                if isinstance(payload, dict):
                    candidate = payload.get("items")
                    items = candidate if isinstance(candidate, list) else None
            self._cache[namespace] = items
        return self._cache[namespace]


class _Commits:
    """Tag → commit, cached for one evidence read.

    An app served by two workloads resolves the same tag twice (palimpsest's
    api and web both run ``v1.0.13``), and gh quota is exactly what produces
    ``gh-failure`` — so the answer, failures included, is memoised the way the
    pod list is.
    """

    def __init__(self, runner):
        self.runner = runner
        self._cache = {}

    def resolve(self, repo, tag):
        key = (repo, tag)
        if key not in self._cache:
            self._cache[key] = resolve_commit(repo, tag, runner=self.runner)
        return self._cache[key]


def parse_image(ref):
    """``(name, tag)`` for an image reference. A digest is not a tag."""
    name, _, _digest = (ref or "").partition("@")
    colon = name.rfind(":")
    if colon > name.rfind("/"):
        return name[:colon], name[colon + 1:]
    return name, None


def _gh_slug(repo):
    return REPO_TO_GH.get(repo) or f"bogocat/{repo}"


def _is_tag_absent_answer(returncode, stderr):
    """True when gh answered "no such ref" rather than failing to answer.

    ``gh api`` exits non-zero for both, so the exit code alone cannot tell a gh
    outage from an unpublished tag. Only 422 is GitHub's answer about *this ref*
    (see :data:`_TAG_ABSENT_HTTP`); 404 belongs to the repo, not the ref, and is
    handled by :func:`_is_repo_unreadable_answer`; 127 is ``_run_gh``'s "could
    not run gh at all"; everything else (429, 5xx, rejected token) is the outage.
    """
    if returncode == 0:
        return False
    return any(marker in (stderr or "") for marker in _TAG_ABSENT_HTTP)


def _is_repo_unreadable_answer(returncode, stderr):
    """True when gh could not see the *repo*, so the tag was never asked about."""
    if returncode == 0:
        return False
    return any(marker in (stderr or "") for marker in _REPO_UNREADABLE_HTTP)


def resolve_commit(repo, tag, *, runner=None):
    """``(sha, reason)`` — the commit the image tag was built from.

    Exactly one of the two is set. A tag this repo does not publish is a
    reason, not an exception: an absent mapping is a fact to report, and the
    caller must never substitute "the branch head" for it.

    Three ways to come back empty-handed, and they are not interchangeable:

    ``tag-unresolved`` (422)      the repo publishes no such tag — decided.
    ``repo-unreadable`` (404)     the repo itself was not visible — an outage.
    ``gh-failure``    (anything
                      else, incl. 127)
                                  gh could not answer — an outage.

    Collapsing either outage into ``tag-unresolved`` is an assertion from a
    check that could not have falsified it (a 429, an expired token or a wrong
    slug would be recorded as "their CI does not tag its releases").
    """
    if not tag:
        return None, TAG_ABSENT
    if tag.lower() in MOVING_TAGS:
        return None, MOVING_TAG
    returncode, stdout, stderr = (runner or _merge._run_gh)(
        ["api", f"repos/{_gh_slug(repo)}/commits/{tag}"])
    if returncode != 0:
        # A gh *answer* about this ref keeps the decided reason; an unreadable
        # repo and a failed call are outages and must not be laundered into a
        # fact about the repo's tagging.
        if _is_tag_absent_answer(returncode, stderr):
            return None, TAG_UNRESOLVED
        if _is_repo_unreadable_answer(returncode, stderr):
            return None, REPO_UNREADABLE
        return None, GH_FAILURE
    try:
        payload = json.loads(stdout)
    except (TypeError, ValueError):
        return None, GH_FAILURE
    sha = payload.get("sha") if isinstance(payload, dict) else None
    if not isinstance(sha, str) or not _FULL_SHA_RE.match(sha):
        return None, TAG_UNRESOLVED
    return sha, None


# ── the read ─────────────────────────────────────────────────────


def _live_pods(pods, deployment):
    """This workload's pods that are actually serving traffic right now.

    A terminating pod, a non-``Running`` phase and another workload's pod are
    all excluded — the last two because a namespace commonly carries pods that
    have nothing to do with the app (``garmin-doctor-purge`` runs
    ``postgres:16-alpine`` beside the API).
    """
    live = []
    for pod in pods or ():
        meta = pod.get("metadata") or {}
        if meta.get("deletionTimestamp"):
            continue
        if not str(meta.get("name") or "").startswith(
                deployment.workload + "-"):
            continue
        if (pod.get("status") or {}).get("phase") != "Running":
            continue
        live.append(pod)
    return live


def _running_images(live, deployment):
    """The app container's image in each live pod, sorted and deduped."""
    images = set()
    for pod in live:
        for container in ((pod.get("spec") or {}).get("containers") or ()):
            if container.get("name") == deployment.container:
                if container.get("image"):
                    images.add(container["image"])
    return sorted(images)


def _workload_evidence(deployment, pods, gh, commits=None):
    commits = commits or _Commits(gh)
    items = pods.items(deployment.namespace)
    if items is None:
        return WorkloadEvidence(deployment.workload, reason=KUBECTL_FAILURE)
    live = _live_pods(items, deployment)
    if not live:
        return WorkloadEvidence(deployment.workload, reason=NO_RUNNING_POD)
    images = _running_images(live, deployment)
    if not images:
        # Pods are up, but none carries the container this app runs: the
        # registry entry, not the deployment, is what is wrong.
        return WorkloadEvidence(deployment.workload, reason=CONTAINER_ABSENT)

    shas = {}
    for image in images:
        _name, tag = parse_image(image)
        sha, reason = commits.resolve(deployment.repo, tag)
        if sha is None:
            # Every image this workload served is carried into the record: the
            # failing one is the reason, the others are the "is this a split?"
            # hint, and dropping them loses it.
            return WorkloadEvidence(deployment.workload, image=image,
                                    reason=reason, images=tuple(images))
        shas[image] = sha
    distinct = set(shas.values())
    if len(distinct) > 1:
        # Two replicas of one workload serving different commits is a partial
        # rollout, not a resolved fact.
        return WorkloadEvidence(deployment.workload, image=images[0],
                                reason=WORKLOADS_DISAGREE, images=tuple(images))
    # One commit; the images are reported so a reviewer sees the tag.
    return WorkloadEvidence(deployment.workload, image=images[0],
                            sha=distinct.pop())


def deploy_evidence(repo, *, kubectl=None, gh=None):
    """Resolve the commit serving ``repo``'s traffic. Returns :class:`DeployEvidence`."""
    deployments = DEPLOYMENTS.get(repo)
    if not deployments:
        return DeployEvidence(UNMAPPED, repo, reason=NO_DEPLOYMENT)

    pods = _Pods(kubectl or _run_kubectl)
    commits = _Commits(gh or _merge._run_gh)
    workloads = []
    for deployment in deployments:
        evidence = _workload_evidence(deployment, pods, commits.runner, commits)
        workloads.append(evidence)
        if evidence.reason:
            return DeployEvidence(
                _ARM_FOR_REASON.get(evidence.reason, UNREADABLE), repo,
                images=evidence.reported_images,
                workloads=(evidence.workload,), reason=evidence.reason)

    shas = {evidence.sha for evidence in workloads}
    if len(shas) > 1:
        return DeployEvidence(
            SPLIT, repo,
            images=tuple(sorted({e.image for e in workloads})),
            workloads=tuple(e.workload for e in workloads),
            reason=WORKLOADS_DISAGREE)

    return DeployEvidence(
        RESOLVED, repo, deployed_sha=shas.pop(),
        images=tuple(sorted({e.image for e in workloads})),
        workloads=tuple(e.workload for e in workloads))


# ── CLI ──────────────────────────────────────────────────────────


def _build_parser():
    parser = argparse.ArgumentParser(
        prog="tms defect deployed-sha",
        description="Read the commit actually serving an app's traffic, from "
                    "the running pod's image (read-only; no database). Arms: "
                    + ", ".join(ARMS) + ".",
        epilog="Exit 0 = resolved; 1 = any other arm (unmapped / unreadable / "
               "unresolvable / split — nothing is claimed); 2 = usage error.",
    )
    parser.add_argument("repo", help="fleet short name (home-portal, garden, "
                                     "palimpsest, garmin-doctor)")
    parser.add_argument("--json", action="store_true",
                        help="machine-readable output")
    return parser


def main(argv=None):
    """Entry point for ``tms defect deployed-sha``. Returns an exit status."""
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "deployed-sha":
        argv = argv[1:]
    try:
        args = _build_parser().parse_args(argv)
        evidence = deploy_evidence(args.repo)
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 — the CLI's edge, by design
        if os.environ.get("TMS_DEBUG"):
            raise
        print(f"tms defect deployed-sha: {exc}", file=sys.stderr)
        return 2
    if evidence.arm == UNMAPPED:
        # ``unmapped`` means "no K8s deployment registered", not "no such repo":
        # a typo produces the same arm as a genuinely non-K8s app, so the known
        # keys are echoed on stderr (never into --json's contract) to make the
        # difference visible.
        print("known: " + " ".join(sorted(DEPLOYMENTS)), file=sys.stderr)
    print(json.dumps(evidence.as_dict()) if args.json else evidence)
    return 0 if evidence.resolved else 1


if __name__ == "__main__":
    sys.exit(main())
