"""The deploy-evidence read (tms#158 part 1).

Both boundaries are injected — the kubectl runner and the gh runner — so no
test touches a cluster or the network. The fixture set is the fleet's own
traps, each of which makes a wrong implementation look right on one example:

* a **stale manifest** beside a correct pod (AC3: the verifier must read the
  pod, and ``kustomization.yaml``'s ``newTag`` overrides ``deployment.yaml``'s
  tag for every kustomized app, so a manifest read reports a tag nobody pulled);
* a **moving tag** (``:latest`` — what garmin-doctor's api serves live) and a
  **tag the repo does not publish** (palimpsest:v1.0.13 has no git tag);
* a **foreign pod in the same namespace** (the ``garmin-doctor-purge`` CronJob
  runs ``postgres:16-alpine``), a **terminating pod** on the old tag, and a
  **two-workload app** (palimpsest/garmin-doctor) where the halves can disagree.
"""

import builtins
import json

import pytest

from tms import defect_deploy as dd

SHA_316 = "ccb83dd54e662eed4a2c26f8b6f12d1dd72de91f"
SHA_317 = "1111111111111111111111111111111111111111"
SHA_OLD = "2222222222222222222222222222222222222222"
SHA_MANIFEST = "3333333333333333333333333333333333333333"
IMAGE_316 = "10.89.97.201:30500/home-portal:v1.1.316"
IMAGE_317 = "10.89.97.201:30500/home-portal:v1.1.317"


# ── fixture builders ────────────────────────────────────────────


def pod(name, container, image, phase="Running", terminating=False):
    meta = {"name": name}
    if terminating:
        meta["deletionTimestamp"] = "2026-11-28T00:00:00Z"
    return {"metadata": meta, "status": {"phase": phase},
            "spec": {"containers": [{"name": container, "image": image}]}}


def kubectl(pods_by_ns, calls=None, failure=()):
    """A kubectl runner answering ``get pods -n <ns> -o json``."""
    calls = [] if calls is None else calls

    def run(argv):
        calls.append(list(argv))
        assert argv[0] == "get", f"non-read-only kubectl verb: {argv}"
        ns = argv[argv.index("-n") + 1]
        if ns in failure:
            return 1, "", "Unable to connect to the server"
        return 0, json.dumps({"items": pods_by_ns.get(ns, [])}), ""

    return run, calls


def gh(tags, calls=None):
    """A gh runner resolving ``repos/<slug>/commits/<tag>``."""
    calls = [] if calls is None else calls

    def run(argv):
        calls.append(list(argv))
        assert argv[0] == "api", f"unexpected gh verb: {argv}"
        tag = argv[1].rsplit("/commits/", 1)[-1]
        sha = tags.get(tag)
        if sha is None:
            return 1, "", "gh: No commit found (HTTP 422)"
        return 0, json.dumps({"sha": sha}), ""

    return run, calls


HOME_PODS = {"home-portal": [pod("home-portal-79fb84fd8b-84qqt",
                                "home-portal", IMAGE_316)]}
HOME_TAGS = {"v1.1.316": SHA_316}


# ── resolved ────────────────────────────────────────────────────


def test_resolves_the_running_pods_commit():
    """AC1: the sha comes from the pod's image, resolved through the repo's tag."""
    kube, kube_calls = kubectl(HOME_PODS)
    gh_run, gh_calls = gh(HOME_TAGS)

    ev = dd.deploy_evidence("home-portal", kubectl=kube, gh=gh_run)

    assert (ev.arm, ev.deployed_sha) == (dd.RESOLVED, SHA_316)
    assert ev.images == (IMAGE_316,)
    assert ev.workloads == ("home-portal",)
    assert ev.resolved
    assert kube_calls == [["get", "pods", "-n", "home-portal", "-o", "json"]]
    assert gh_calls == [["api", "repos/bogocat/home-portal/commits/v1.1.316"]]


def test_pod_image_wins_over_a_stale_manifest(tmp_path, monkeypatch):
    """AC3: a stale manifest + a correct pod passes, and nothing is read from disk.

    The fixture is the trap the issue names: ``kustomization.yaml`` carries a
    *newer* tag than the pod serves, and ``deployment.yaml`` carries the
    placeholder ``:latest``. A manifest reader therefore reports ``v9.9.9``
    (a deploy that has not happened) while the pod reports ``v1.1.316``.
    """
    manifests = tmp_path / "manifests" / "apps" / "home-portal"
    manifests.mkdir(parents=True)
    (manifests / "kustomization.yaml").write_text(
        "images:\n- name: 10.89.97.201:30500/home-portal\n  newTag: v9.9.9\n")
    (manifests / "deployment.yaml").write_text(
        "spec:\n  template:\n    spec:\n      containers:\n"
        "      - image: 10.89.97.201:30500/home-portal:latest\n")

    opened = []
    real_open = builtins.open

    def tracking_open(file, *args, **kwargs):
        opened.append(str(file))
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", tracking_open)
    kube, _ = kubectl(HOME_PODS)
    gh_run, gh_calls = gh({"v1.1.316": SHA_316, "v9.9.9": SHA_MANIFEST})

    ev = dd.deploy_evidence("home-portal", kubectl=kube, gh=gh_run)

    assert ev.deployed_sha == SHA_316
    assert IMAGE_316 in ev.images
    assert "v9.9.9" not in json.dumps(ev.as_dict())
    assert opened == [], "the evidence read opened a file — a manifest was read"
    assert gh_calls == [["api", "repos/bogocat/home-portal/commits/v1.1.316"]]


def test_two_workloads_agreeing_on_the_commit_resolve():
    """palimpsest serves api+web from one commit under two different tags."""
    kube, _ = kubectl({"palimpsest": [
        pod("palimpsest-api-77c7c8d476-9g5wm", "palimpsest-api",
            "10.89.97.201:30500/palimpsest-api:v1.0.13"),
        pod("palimpsest-web-5785485958-w5wbz", "palimpsest-web",
            "10.89.97.201:30500/palimpsest-web:v1.0.13"),
    ]})
    gh_run, _ = gh({"v1.0.13": SHA_316})

    ev = dd.deploy_evidence("palimpsest", kubectl=kube, gh=gh_run)

    assert ev.arm == dd.RESOLVED
    assert ev.deployed_sha == SHA_316
    assert ev.workloads == ("palimpsest-api", "palimpsest-web")


def test_terminating_and_foreign_pods_are_not_evidence():
    """A pod being deleted, and another workload's pod, say nothing about traffic."""
    kube, _ = kubectl({"home-portal": [
        pod("home-portal-79fb84fd8b-84qqt", "home-portal", IMAGE_316),
        pod("home-portal-5d8f9c7b6d-old", "home-portal", IMAGE_317,
            terminating=True),
        pod("home-portal-purge-29930610-5f648", "purge", "postgres:16-alpine"),
        pod("home-portal-migrate-1", "home-portal", IMAGE_317, phase="Succeeded"),
    ]})
    gh_run, gh_calls = gh({"v1.1.316": SHA_316, "v1.1.317": SHA_317})

    ev = dd.deploy_evidence("home-portal", kubectl=kube, gh=gh_run)

    assert (ev.arm, ev.deployed_sha) == (dd.RESOLVED, SHA_316)
    assert gh_calls == [["api", "repos/bogocat/home-portal/commits/v1.1.316"]]


# ── the absent arms: never "not deployed" ───────────────────────


def test_a_repo_with_no_deployment_is_unmapped_and_reads_nothing():
    """distillery is a cron pipeline: the manual verb is its only path (#158 OOS)."""
    kube, kube_calls = kubectl({})
    gh_run, gh_calls = gh({})

    ev = dd.deploy_evidence("distillery", kubectl=kube, gh=gh_run)

    assert (ev.arm, ev.reason) == (dd.UNMAPPED, dd.NO_DEPLOYMENT)
    assert (kube_calls, gh_calls) == ([], [])
    assert not ev.resolved


def test_kubectl_failure_is_unreadable_not_undeployed():
    kube, _ = kubectl({}, failure=("home-portal",))
    gh_run, gh_calls = gh({})

    ev = dd.deploy_evidence("home-portal", kubectl=kube, gh=gh_run)

    assert (ev.arm, ev.reason) == (dd.UNREADABLE, dd.KUBECTL_FAILURE)
    assert gh_calls == []


def test_no_running_pod_is_unreadable():
    kube, _ = kubectl({"home-portal": [
        pod("home-portal-79fb84fd8b-84qqt", "home-portal", IMAGE_316,
            phase="Pending")]})

    ev = dd.deploy_evidence("home-portal", kubectl=kube, gh=gh({})[0])

    assert (ev.arm, ev.reason) == (dd.UNREADABLE, dd.NO_RUNNING_POD)


def test_a_pod_without_the_app_container_is_unreadable():
    kube, _ = kubectl({"home-portal": [
        pod("home-portal-79fb84fd8b-84qqt", "sidecar", IMAGE_316)]})

    ev = dd.deploy_evidence("home-portal", kubectl=kube, gh=gh({})[0])

    assert (ev.arm, ev.reason) == (dd.UNREADABLE, dd.CONTAINER_ABSENT)


def test_a_moving_tag_is_unresolvable_not_the_branch_head():
    """garmin-doctor's api really serves ``:latest``; that names no commit."""
    kube, _ = kubectl({"garmin-doctor": [
        pod("garmin-doctor-api-747dbd7c9d-hv9w8", "garmin-doctor-api",
            "10.89.97.201:30500/garmin-doctor-api:latest"),
        pod("garmin-doctor-web-59479f9c6b-gqc8g", "garmin-doctor-web",
            "10.89.97.201:30500/garmin-doctor-web:v0.0.6"),
    ]})
    gh_run, gh_calls = gh({"v0.0.6": SHA_316})

    ev = dd.deploy_evidence("garmin-doctor", kubectl=kube, gh=gh_run)

    assert (ev.arm, ev.reason) == (dd.UNRESOLVABLE, dd.MOVING_TAG)
    assert ev.deployed_sha is None
    assert gh_calls == [], "a moving tag must not be resolved to anything"


def test_an_unpublished_tag_is_unresolvable():
    """palimpsest's image tags have no matching git tag (checked live 2026-11-28)."""
    kube, _ = kubectl({"palimpsest": [
        pod("palimpsest-api-77c7c8d476-9g5wm", "palimpsest-api",
            "10.89.97.201:30500/palimpsest-api:v1.0.13")]})

    ev = dd.deploy_evidence("palimpsest", kubectl=kube,
                            gh=gh({"v1.0.9": SHA_316})[0])

    assert (ev.arm, ev.reason) == (dd.UNRESOLVABLE, dd.TAG_UNRESOLVED)
    assert ev.deployed_sha is None
    assert ev.images == ("10.89.97.201:30500/palimpsest-api:v1.0.13",)


def test_a_gh_outage_is_an_outage_not_an_unpublished_tag():
    """A rate limit or a rejected token is not "their CI does not tag releases".

    Both leave the arm ``unresolvable`` (nothing is claimed about the deploy),
    but the reason is what the register records and what an exit status reads.
    """
    kube, _ = kubectl({"home-portal": [
        pod("home-portal-79fb84fd8b-84qqt", "home-portal", IMAGE_316)]})

    def gh_outage(argv):
        assert argv[0] == "api"
        return 1, "", "gh: API rate limit exceeded (HTTP 403)"

    ev = dd.deploy_evidence("home-portal", kubectl=kube, gh=gh_outage)

    assert (ev.arm, ev.reason) == (dd.UNRESOLVABLE, dd.GH_FAILURE)
    assert ev.reason != dd.TAG_UNRESOLVED
    assert dd.GH_FAILURE in dd.TRANSIENT_REASONS


def test_a_404_means_the_repo_could_not_be_read_not_that_the_tag_is_withheld():
    """404 is GitHub's "no such repo (or not visible to this token)", not "no such ref".

    Measured with the real ``gh`` against this fleet (2026-11-29): an unknown
    ref in a repo the token can read is **always 422**; 404 is the repo being
    absent or invisible — a wrong slug in ``DEPLOYMENTS``, or a token that lost
    access to a private repo (a *valid but unscoped* token gets 404, not 401).

    Recording that as ``tag-unresolved`` turns "we stopped being able to see
    the repo" into a permanent, decided, non-alerting "their CI does not tag
    its releases" — an assertion from a check that could not have falsified it.
    """
    kube, _ = kubectl({"home-portal": [
        pod("home-portal-79fb84fd8b-84qqt", "home-portal", IMAGE_316)]})

    ev = dd.deploy_evidence(
        "home-portal", kubectl=kube,
        gh=lambda argv: (1, "", "gh: Not Found (HTTP 404)"))

    assert (ev.arm, ev.reason) == (dd.UNRESOLVABLE, dd.REPO_UNREADABLE)
    assert ev.reason != dd.TAG_UNRESOLVED
    # The one property the downstream contracts read (#171, #173): a reason in
    # TRANSIENT_REASONS is an outage, never a per-row fact.
    assert dd.REPO_UNREADABLE in dd.TRANSIENT_REASONS
    assert dd.TAG_UNRESOLVED not in dd.TRANSIENT_REASONS


def test_a_422_is_the_only_ref_absence_answer():
    """422 (not 404) is what GitHub emits for an unknown ref in a readable repo."""
    kube, _ = kubectl({"home-portal": [
        pod("home-portal-79fb84fd8b-84qqt", "home-portal", IMAGE_316)]})

    ev = dd.deploy_evidence(
        "home-portal", kubectl=kube,
        gh=lambda argv: (1, "", "gh: No commit found for SHA: v9.9.9 (HTTP 422)"))

    assert (ev.arm, ev.reason) == (dd.UNRESOLVABLE, dd.TAG_UNRESOLVED)
    assert dd._TAG_ABSENT_HTTP == ("(HTTP 422)",), (
        "404 must not be read as a decided absence: it means the repo, not the "
        "ref, could not be read")


def test_a_gh_that_cannot_run_at_all_is_an_outage():
    """``_run_gh`` returns 127 for OSError/TimeoutExpired — not a tag fact."""
    kube, _ = kubectl({"home-portal": [
        pod("home-portal-79fb84fd8b-84qqt", "home-portal", IMAGE_316)]})

    ev = dd.deploy_evidence(
        "home-portal", kubectl=kube,
        gh=lambda argv: (127, "", "[Errno 2] No such file: 'gh'"))

    assert (ev.arm, ev.reason) == (dd.UNRESOLVABLE, dd.GH_FAILURE)


def test_a_two_hundred_answer_with_no_sha_is_still_an_unpublished_tag():
    """gh answered about this ref; the answer names no commit. That is decided."""
    kube, _ = kubectl({"home-portal": [
        pod("home-portal-79fb84fd8b-84qqt", "home-portal", IMAGE_316)]})

    ev = dd.deploy_evidence(
        "home-portal", kubectl=kube,
        gh=lambda argv: (0, json.dumps({"message": "Not Found"}), ""))

    assert (ev.arm, ev.reason) == (dd.UNRESOLVABLE, dd.TAG_UNRESOLVED)


def test_an_untagged_digest_image_names_no_commit():
    kube, _ = kubectl({"home-portal": [
        pod("home-portal-79fb84fd8b-84qqt", "home-portal",
            "10.89.97.201:30500/home-portal@sha256:" + "a" * 64)]})

    ev = dd.deploy_evidence("home-portal", kubectl=kube, gh=gh({})[0])

    assert (ev.arm, ev.reason) == (dd.UNRESOLVABLE, dd.TAG_ABSENT)


def test_two_replicas_on_different_commits_are_split():
    """A partial rollout is not a resolved fact, even within one workload."""
    kube, _ = kubectl({"home-portal": [
        pod("home-portal-79fb84fd8b-84qqt", "home-portal", IMAGE_316),
        pod("home-portal-5d8f9c7b6d-zzzzz", "home-portal", IMAGE_317),
    ]})
    gh_run, _ = gh({"v1.1.316": SHA_316, "v1.1.317": SHA_317})

    ev = dd.deploy_evidence("home-portal", kubectl=kube, gh=gh_run)

    assert (ev.arm, ev.reason) == (dd.SPLIT, dd.WORKLOADS_DISAGREE)
    assert ev.deployed_sha is None
    assert ev.images == (IMAGE_316, IMAGE_317)


def test_the_two_workloads_disagreeing_is_split():
    kube, _ = kubectl({"palimpsest": [
        pod("palimpsest-api-77c7c8d476-9g5wm", "palimpsest-api",
            "10.89.97.201:30500/palimpsest-api:v1.0.13"),
        pod("palimpsest-web-5785485958-w5wbz", "palimpsest-web",
            "10.89.97.201:30500/palimpsest-web:v1.0.14"),
    ]})
    gh_run, _ = gh({"v1.0.13": SHA_316, "v1.0.14": SHA_317})

    ev = dd.deploy_evidence("palimpsest", kubectl=kube, gh=gh_run)

    assert (ev.arm, ev.reason) == (dd.SPLIT, dd.WORKLOADS_DISAGREE)


def test_two_workloads_on_one_tag_ask_gh_once():
    """palimpsest's api and web share a tag; gh quota is what causes gh-failure."""
    kube, _ = kubectl({"palimpsest": [
        pod("palimpsest-api-77c7c8d476-9g5wm", "palimpsest-api",
            "10.89.97.201:30500/palimpsest-api:v1.0.13"),
        pod("palimpsest-web-5785485958-w5wbz", "palimpsest-web",
            "10.89.97.201:30500/palimpsest-web:v1.0.13"),
    ]})
    gh_run, calls = gh({"v1.0.13": SHA_316})

    ev = dd.deploy_evidence("palimpsest", kubectl=kube, gh=gh_run)

    assert (ev.arm, ev.deployed_sha) == (dd.RESOLVED, SHA_316)
    assert calls == [["api", "repos/bogocat/palimpsest/commits/v1.0.13"]]


def test_a_failing_tag_keeps_every_sibling_image_in_the_record():
    """A workload serving two images must not lose the one that did resolve."""
    kube, _ = kubectl({"home-portal": [
        pod("home-portal-79fb84fd8b-84qqt", "home-portal", IMAGE_316),
        pod("home-portal-79fb84fd8b-other", "home-portal", IMAGE_317),
    ]})
    gh_run, _ = gh({"v1.1.317": SHA_317})

    ev = dd.deploy_evidence("home-portal", kubectl=kube, gh=gh_run)

    assert (ev.arm, ev.reason) == (dd.UNRESOLVABLE, dd.TAG_UNRESOLVED)
    assert ev.images == (IMAGE_316, IMAGE_317)


# ── vocabulary + CLI ────────────────────────────────────────────


def test_an_unknown_arm_is_rejected():
    with pytest.raises(ValueError, match="arm must be one of"):
        dd.DeployEvidence("looks-deployed", "home-portal")


def test_cli_exits_zero_only_when_resolved(monkeypatch, capsys):
    monkeypatch.setattr(dd, "_run_kubectl", kubectl(HOME_PODS)[0])
    monkeypatch.setattr(dd._merge, "_run_gh", gh(HOME_TAGS)[0])
    assert dd.main(["deployed-sha", "home-portal", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["deployed_sha"] == SHA_316

    monkeypatch.setattr(dd, "_run_kubectl", kubectl({})[0])
    assert dd.main(["deployed-sha", "distillery"]) == 1
    captured = capsys.readouterr()
    assert captured.out.startswith("unmapped repo=distillery")
    # "no deployment registered" must not read as "this repo does not exist":
    # the known keys go to stderr so a typo is visible without touching --json.
    assert "home-portal" in captured.err
    assert "known:" in captured.err


def test_the_known_repos_are_never_echoed_into_the_json_contract(monkeypatch, capsys):
    monkeypatch.setattr(dd, "_run_kubectl", kubectl({})[0])
    assert dd.main(["deployed-sha", "distillery", "--json"]) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {
        "arm": "unmapped", "repo": "distillery", "deployed_sha": None,
        "images": [], "workloads": [], "reason": "no-deployment-registered"}
    assert "known:" in captured.err
