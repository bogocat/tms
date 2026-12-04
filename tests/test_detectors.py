"""The declared detector declaration half (tms#159 part 1) — id, argv, registry.

No process is spawned and no database is read here; this file pins what a
detector *is*: an id that matches the fingerprint namespace, an argv of literals
plus declared placeholders, and one command per id.

The traps pinned here:

* an **undeclared placeholder** is refused at declaration time. Left in an argv,
  ``{fingerpint}`` reaches the check as a literal string, the check says
  "absent", and the register records a healthy fix it never re-tested. That is
  the silent pass this whole track exists to remove, so it fails at import.
* the stable key keeps any **colons** after the second separator: truncating
  ``152:retry`` to ``152`` would ask the check about a different bug.
* a fingerprint that does not name the row's detector is refused, because the
  check would be handed another bug's identity.
* an id that is not a slug is refused: the id is the fingerprint prefix and the
  register column, so a second spelling of one detector forks the namespace.
"""

import pytest

from tms import detectors as d


def _detector(command, *, detector_id="pipeline-health", timeout=30,
              owner_repo="tms"):
    return d.Detector(
        id=detector_id,
        command=tuple(command),
        owner_repo=owner_repo,
        description="a check, declared not improvised",
        timeout=timeout,
    )


FP = "pipeline-health:junction-drift:152"


# ── argv expansion ────────────────────────────────────────────────


def test_the_command_receives_repo_signal_and_key_from_the_fingerprint():
    detector = _detector(
        ["python3", "-m", "tms.producers.pipeline_health", "--check",
         "--repo", "{repo}", "--signal", "{signal}", "--key", "{key}",
         "{fingerprint}"])

    argv = d.expand(detector, repo="distillery", fingerprint=FP)

    assert argv[0] == "python3"
    assert argv[argv.index("--repo") + 1] == "distillery"
    assert argv[argv.index("--signal") + 1] == "junction-drift"
    assert argv[argv.index("--key") + 1] == "152"
    assert argv[-1] == FP
    assert "{" not in " ".join(argv), "an unexpanded placeholder reached argv"


def test_a_stable_key_may_itself_contain_colons():
    assert d.split_fingerprint("pipeline-health:junction-drift:152:retry") == (
        "pipeline-health", "junction-drift", "152:retry")


def test_a_fingerprint_that_does_not_name_its_detector_is_refused():
    with pytest.raises(ValueError) as excinfo:
        d.split_fingerprint(FP, detector_id="distillery-silent-success")
    assert "pipeline-health" in str(excinfo.value)

    with pytest.raises(ValueError):
        d.split_fingerprint("manual:" + "a" * 64)


def test_an_undeclared_placeholder_is_refused_at_declaration_time():
    with pytest.raises(ValueError) as excinfo:
        _detector(["check", "{fingerpint}"])
    assert "fingerpint" in str(excinfo.value)

    with pytest.raises(ValueError):
        d.Detector(id="empty", command=(), owner_repo="tms", description="x")


def test_literal_braces_survive_expansion():
    """`{{` / `}}` are real escapes: they restore ONE literal brace each."""
    detector = _detector(["check", "--fmt={{json}}", "{key}"])
    assert d.expand(detector, repo="r", fingerprint=FP) == (
        "check", "--fmt={json}", "152")
    assert d.placeholders_in("--fmt={{json}}") == ()


def test_a_detector_id_must_be_a_slug():
    with pytest.raises(ValueError):
        _detector(["check"], detector_id="Pipeline Health")


def test_a_detector_must_name_its_owner_and_a_usable_timeout():
    with pytest.raises(ValueError):
        _detector(["check"], owner_repo="  ")
    with pytest.raises(ValueError):
        _detector(["check"], timeout=0)


# ── the registry ─────────────────────────────────────────────────


def test_resolve_returns_none_for_an_id_nobody_declared():
    assert d.resolve("no-such-detector") is None


def test_register_then_resolve_round_trips():
    registry = {}
    declared = _detector(["check", "{fingerprint}"], detector_id="round-trip")
    d.register(declared, registry=registry)
    assert d.resolve("round-trip", registry=registry) is declared
    assert d.resolve("round-trip") is None, "register() must not leak defaults"
    assert d.declared(registry=registry) == (declared,)


def test_two_commands_for_one_id_are_refused():
    registry = {}
    d.register(_detector(["check"], detector_id="twice"), registry=registry)
    with pytest.raises(ValueError):
        d.register(_detector(["other"], detector_id="twice"),
                   registry=registry)


def test_every_registered_argv_uses_only_declared_placeholders():
    for detector in d.declared():
        assert detector.command, f"{detector.id} declares no command"
        for chunk in detector.command:
            for placeholder in d.placeholders_in(chunk):
                assert placeholder in d.PLACEHOLDERS, (detector.id, placeholder)


# ── review round 1: the scanner must not be bypassable ───────────
#
# The first implementation used a regex with lookarounds for `{{`/`}}`, and a
# *neighbouring* brace defeated it: `{fingerpint}}` and `{"id":{key}}` both
# passed validation with the placeholder text left in the argv. A check handed
# a literal `{fingerpint}` answers "absent" for the wrong reason, which is the
# silent pass this whole track exists to remove. The scanner is now a single
# left-to-right tokenizer: `{{`/`}}` are escapes, `{name}` is a placeholder, and
# any other brace is refused.


@pytest.mark.parametrize("chunk", [
    "{fingerpint}}",              # a typo with a trailing brace
    "--json={\"id\":{key}}",       # nested braces in a JSON literal
    "{key",                       # unbalanced open
    "key}",                       # stray close
    "{}",                         # empty placeholder
    "{key}{",                     # trailing unbalanced open
])
def test_a_malformed_or_undeclared_brace_is_refused(chunk):
    with pytest.raises(ValueError):
        _detector(["check", chunk])


def test_the_empty_placeholder_says_how_to_write_literal_braces():
    with pytest.raises(ValueError) as excinfo:
        _detector(["check", "{}"])
    message = str(excinfo.value)
    assert "empty" in message
    assert "{{" in message, "the error must show the escape for literal braces"


def test_adjacent_braces_cannot_smuggle_a_placeholder_into_the_argv():
    """`{fingerpint}}` must never reach the child as an unexpanded literal."""
    with pytest.raises(ValueError) as excinfo:
        _detector(["check", "{fingerpint}}"])
    assert "fingerpint" in str(excinfo.value)


def test_escaped_braces_are_real_escapes_that_expand_to_one_brace_each():
    detector = _detector(["check", "--json={{\"id\":{key}}}", "{key}"])
    assert d.expand(detector, repo="r", fingerprint=FP) == (
        "check", "--json={\"id\":152}", "152")
    assert d.placeholders_in("--json={{\"id\":{key}}}") == ("key",)


def test_a_brace_inside_a_placeholder_name_is_refused():
    with pytest.raises(ValueError):
        _detector(["check", "{ke{y}"])


# ── review round 1: the boundaries the contract depends on ───────


@pytest.mark.parametrize("repo", ["", "   ", None, 7])
def test_expand_refuses_a_blank_or_non_string_repo(repo):
    detector = _detector(["check", "{repo}"])
    with pytest.raises(ValueError):
        d.expand(detector, repo=repo, fingerprint=FP)


def test_a_bool_is_not_a_valid_timeout():
    """`isinstance(True, int)` is True — a bool timeout must not slip through."""
    with pytest.raises(ValueError):
        _detector(["check"], timeout=True)


def test_declaring_the_same_equal_detector_twice_is_idempotent():
    registry = {}
    first = _detector(["check"], detector_id="equal")
    d.register(first, registry=registry)
    # A module reload re-runs the declaration with an equal (not identical)
    # object; that must not be an error, or importing twice fails.
    again = _detector(["check"], detector_id="equal")
    assert again is not first and again == first
    assert d.register(again, registry=registry) is again
    assert registry["equal"] is again
