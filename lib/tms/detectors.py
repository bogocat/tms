"""The declared detector interface — how a re-check is invoked (tms#159, part 1).

`#159` makes `verified_at` falsifiable: a nightly sweep re-runs the check named in
a defect's `detector` column, and the fix is only "still fixed" if that check
still says the bug is gone. That makes the *invocation* part of the register's
soundness, so it is a declared interface — an id resolves to an argv — rather
than a line of shell someone grew in a cron file.

The result contract
-------------------

=====================  ==========================================
exit                   means
=====================  ==========================================
``0``                  the condition is **present** — the defect is
                       back (a regression, if it was verified)
``1``                  the condition is **absent** — checked, clear
anything else          the check itself is **broken**: a crash, a
                       usage error, a timeout, a signal, or a
                       command that could not be spawned
=====================  ==========================================

Why the third arm exists, and why it is not "absent": a check that could not
answer has not told us the bug is gone. Folding "broken" into "absent" reports
a healthy sweep over defects nothing re-checked — the `unsupported-assertion`
shape (`silent-success-failure-patterns`) this register exists to kill. So a
broken check files a defect **against the detector**; it never marks a defect
regressed and it never counts as checked-and-clear.

Exit `1` rather than the conventional `0`-for-clear is deliberate: the check is
a *predicate for the defect*, and the fleet's checks are already shaped that
way (`check-deploy-drift.sh` exits non-zero when drift is found). A contract
that said "0 = fine" would make every adapter invert a boolean and get it wrong
once.

**The trap that contract sets for Python detectors.** An uncaught Python
exception exits `1`, and `1` here means "the defect is gone" — so a traceback, an
`ImportError` under cron, or a `KeyError` in a rule would be read as a healthy
fix. Every Python detector must therefore catch its own failures and answer `2`:

::

    try:
        ...the check...
    except Exception:
        traceback.print_exc(file=sys.stderr)
        sys.exit(2)

`1` is only ever a definitive negative answer from a check that ran to
completion. Both live detectors in ``tms/producers`` do this, and
``test_*_check_mode_exits_2_when_the_check_cannot_run`` pins it.

Nothing here touches a database, a clock or a cluster. This module decides one
thing — what a check answered — and the sweep decides what that answer means. A
check's captured output is decoded with ``errors="replace"`` and its stdin is
``/dev/null``: a detector that emits a stray byte, or waits on a terminal, must
not be able to take the nightly sweep down with it.

Why the argv is a template, not a command line
----------------------------------------------
A check has to be told *which bug* to re-test, and the only identity the register
owns is the row itself. So an argv is a tuple of literals plus these declared
placeholders, expanded from the row and never through a shell:

===============  ====================================================
placeholder      value
===============  ====================================================
``{detector}``   the detector id (a slug)
``{repo}``       the defect's repo — the fleet short name in the row
``{signal}``     the middle segment of the fingerprint
``{key}``        everything after the second colon (colons allowed)
``{fingerprint}`` the row's whole fingerprint
===============  ====================================================

Any other ``{...}`` is refused **when the Detector is declared**, not when it is
run: a typo'd ``{fingerpint}`` left in an argv hands the check the literal string
and lets it answer "absent" for the wrong reason — a silent pass, which is the
`unsupported-assertion` shape this register exists to kill. Literal braces are
written ``{{`` / ``}}`` and expand to exactly one brace each.

The scan is a single left-to-right tokenizer, not a regex over the whole chunk.
The first implementation used lookarounds, and a *neighbouring* brace defeated
them: ``{fingerpint}}`` and ``--json={"id":{key}}`` both passed validation with
the placeholder text still in the argv. A scanner that a nearby character can
switch off is not a check.

The fingerprint is the only identity a check is given, which is why intake
(`tms/defects.py`) refuses a detector-shaped fingerprint that does not begin with
its own detector id: a check that cannot be told which bug to re-test will be
skipped forever.

Adding a detector to the inventory
----------------------------------

The inventory is the declaration block at the bottom of this module: one
``register(Detector(...))`` entry per id, and the command it names must honour
the exit-status contract. An id is *declared* only when both hold:

* **it is in :data:`REGISTRY`.** A register row naming an id that is declared
  nowhere sweeps as ``unregistered``: nothing is run, nothing is written, and no
  defect is filed against the detector — there is no command to blame. That is
  honest, but it means the row's coverage is zero, so the sweep prints the count
  every run rather than letting it read as a pass.
* **the command implements the contract**, including exit `2` for "I could not
  answer". See the authoring skeleton in the module for what that means for a
  Python detector: an uncaught exception exits `1`, which the contract reads as
  a definitive "the defect is gone".

An empty registry is a state, not a stub
----------------------------------------
:data:`REGISTRY` starts empty and stays empty until a command honours the
contract. Registering an id whose command does not would make every sweep file a
"broken detector" defect against the fleet's own tools — worse than the sweep
reporting the row as `unregistered`, which is the truth. A detector id that
appears in the register but not here is *unsweepable*, and the sweep says so per
row instead of counting it checked-and-clear.
"""

import os
import re
import subprocess
from dataclasses import dataclass

# ── vocabularies ─────────────────────────────────────────────────

#: The condition the detector watches is present again.
PRESENT = "present"
#: The detector ran and the condition is gone.
ABSENT = "absent"
#: The detector could not answer; nothing may be concluded about the bug.
BROKEN = "broken"

RESULTS = (PRESENT, ABSENT, BROKEN)

#: Exit-status mapping — the whole contract, in one place.
EXIT_PRESENT = 0
EXIT_ABSENT = 1

#: Why a result is ``broken``. Printed and filed, so an operator can tell a crash
#: from a hang from a command that is not installed.
REASON_TIMEOUT = "timeout"
REASON_SPAWN_FAILURE = "spawn-failure"

#: Declared placeholders. Expanding anything else is a declaration bug.
PLACEHOLDERS = frozenset({"detector", "repo", "signal", "key", "fingerprint"})

#: Enough for the fleet's detectors (all read one indexed view/table); overridable
#: per :class:`Detector`. A hang must become a `broken` result inside one nightly
#: run, not pin the job open — the runner enforces it.
DEFAULT_TIMEOUT = 120

_DETECTOR_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")

#: Token kinds produced by :func:`_tokens`.
_TEXT = "text"
_PLACEHOLDER = "placeholder"


# ── declaration ─────────────────────────────────────────────────


@dataclass(frozen=True)
class Detector:
    """One declared check: an id, an argv, and who owns it.

    ``owner_repo`` is the fleet repo a defect *about this detector* is filed
    against — a broken check is a defect in the code that runs it, not in the app
    it watches. It is not the repo the detector inspects: that comes from the
    register row, per invocation.
    """

    id: str
    command: tuple
    owner_repo: str
    description: str
    timeout: int = DEFAULT_TIMEOUT

    def __post_init__(self):
        if not isinstance(self.id, str) or not _DETECTOR_ID_RE.match(self.id):
            raise ValueError(
                "detector id must be a slug matching [a-z0-9][a-z0-9-]* "
                f"(no colons, no spaces — the fingerprint prefix is the id): "
                f"got {self.id!r}")
        command = tuple(self.command)
        if not command:
            raise ValueError(f"detector {self.id!r} declares no command — a "
                             "detector that cannot be invoked cannot be swept")
        for chunk in command:
            if not isinstance(chunk, str) or not chunk:
                raise ValueError(
                    f"detector {self.id!r} has a non-string or empty argv "
                    f"element: {chunk!r}")
            undeclared = [name for name in placeholders_in(chunk)
                          if name not in PLACEHOLDERS]
            if undeclared:
                raise ValueError(
                    f"detector {self.id!r} uses undeclared placeholder(s) "
                    f"{undeclared} in {chunk!r}; declared placeholders are "
                    f"{sorted(PLACEHOLDERS)} — write literal braces as {{{{ }}}}")
        if not isinstance(self.owner_repo, str) or not self.owner_repo.strip():
            raise ValueError(
                f"detector {self.id!r} must name an owner_repo — a broken check "
                "is filed as a defect in the repo that owns the detector")
        # `isinstance(True, int)` is True, so a bool would pass a bare int check
        # and reach subprocess as a 1-second timeout nobody declared.
        if (isinstance(self.timeout, bool)
                or not isinstance(self.timeout, int) or self.timeout <= 0):
            raise ValueError(
                f"detector {self.id!r} timeout must be a positive int (seconds), "
                f"got {self.timeout!r}")
        object.__setattr__(self, "command", command)

    def as_dict(self):
        return {
            "id": self.id,
            "command": list(self.command),
            "owner_repo": self.owner_repo,
            "description": self.description,
            "timeout": self.timeout,
        }


#: Every declared detector, by id. Filled by :func:`register`; see the module
#: docstring for why it is empty until a command honours the result contract.
REGISTRY = {}


# ── helpers ─────────────────────────────────────────────────────


def placeholders_in(chunk):
    """Placeholder names in one argv element. Raises ``ValueError`` on a stray brace.

    Tokenised left to right (:func:`_tokens`): ``{{`` and ``}}`` are escapes and
    contribute no name, ``{name}`` is a placeholder, and any other brace is a
    declaration error. That is what makes ``{fingerpint}}`` and
    ``--json={"id":{key}}`` fail instead of sneaking an unexpanded literal past
    the scan.
    """
    return tuple(value for kind, value in _tokens(chunk)
                 if kind == _PLACEHOLDER)


def _tokens(chunk):
    """One argv element as (kind, value) pairs: text, placeholder, or nothing else.

    ``{{`` → literal ``{``, ``}}`` → literal ``}``, ``{name}`` → placeholder,
    every other ``{``/``}`` → ``ValueError``. A scanner whose verdict a
    neighbouring character can change is not a scanner.
    """
    tokens = []
    index, length = 0, len(chunk)
    while index < length:
        char = chunk[index]
        if char == "{":
            if chunk.startswith("{{", index):
                tokens.append((_TEXT, "{"))
                index += 2
                continue
            close = chunk.find("}", index + 1)
            name = chunk[index + 1:close] if close != -1 else ""
            if close == -1:
                raise ValueError(
                    f"unbalanced '{{' in {chunk!r} — write a literal brace as "
                    "'{{{{' and a placeholder as '{name}'")
            if "{" in name:
                raise ValueError(
                    f"nested '{{' inside the placeholder {name!r} in {chunk!r} "
                    "— a placeholder is one '{name}'; write literal braces as "
                    "'{{{{' and '}}}}'")
            if not name:
                raise ValueError(
                    f"empty placeholder '{{}}' in {chunk!r} — a placeholder needs "
                    f"a name ({', '.join(sorted(PLACEHOLDERS))}); write literal "
                    "braces as '{{{{' and '}}}}'")
            tokens.append((_PLACEHOLDER, name))
            index = close + 1
            continue
        if char == "}":
            if chunk.startswith("}}", index):
                tokens.append((_TEXT, "}"))
                index += 2
                continue
            raise ValueError(
                f"unbalanced '}}' in {chunk!r} — write a literal brace as "
                "'}}}}'")
        stop = min([position for position in (chunk.find("{", index),
                                              chunk.find("}", index))
                    if position != -1] or [length])
        tokens.append((_TEXT, chunk[index:stop]))
        index = stop
    return tokens


def lib_root():
    """The ``lib/`` directory this module lives in — the sweep's PYTHONPATH entry."""
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def split_fingerprint(fingerprint, detector_id=None):
    """``(detector, signal, key)`` from ``<detector>:<signal>:<stable-key>``.

    The key is everything after the second colon: a stable key may itself carry
    colons (an ``item:pass`` pair, a compound group key), and truncating it would
    hand a check a different bug's identity. Raises ``ValueError`` when the
    fingerprint cannot name a detector (a ``manual:`` row, or a row whose identity
    was written before intake enforced the prefix) — the sweep reports that as
    ``unregistered``, because no declared command can be invoked for an identity
    that does not name one.
    """
    if not isinstance(fingerprint, str) or not fingerprint:
        raise ValueError(f"fingerprint must be a non-empty string, "
                         f"got {fingerprint!r}")
    segments = fingerprint.split(":", 2)
    if len(segments) < 3 or not all(segments):
        raise ValueError(
            "fingerprint must be '<detector>:<signal>:<stable-key>' — a check "
            f"needs all three to be invoked: got {fingerprint!r}")
    named, signal, key = segments
    if detector_id is not None and named != detector_id:
        raise ValueError(
            f"fingerprint {fingerprint!r} names detector {named!r}, but the row "
            f"says {detector_id!r} — the check would be asked about a different "
            "bug than the one the register holds")
    return named, signal, key


def expand(detector, *, repo, fingerprint):
    """The argv for one invocation: declared literals + placeholders, no shell."""
    if not isinstance(repo, str) or not repo.strip():
        # The repo reaches a child process as argv; a blank or non-string value
        # would either become the literal 'None' or silently vanish.
        raise ValueError(
            f"repo must be a non-empty string, got {repo!r}")
    named, signal, key = split_fingerprint(fingerprint,
                                           detector_id=detector.id)
    values = {
        "detector": named,
        "repo": repo,
        "signal": signal,
        "key": key,
        "fingerprint": fingerprint,
    }
    argv = []
    for chunk in detector.command:
        parts = [values[value] if kind == _PLACEHOLDER else value
                 for kind, value in _tokens(chunk)]
        argv.append("".join(parts))
    return tuple(argv)


# ── the registry ────────────────────────────────────────────────


def register(detector, registry=None):
    """Declare ``detector`` in ``registry`` (default :data:`REGISTRY`).

    Returns the detector so a declaration reads as a value. Re-declaring an
    *equal* detector is idempotent (a module reload re-runs the declaration with
    an equal, not identical, object); a *different* command for the same id is
    refused, because the sweep resolves an id to exactly one command and a silent
    last-one-wins would make which check ran depend on import order.
    """
    if not isinstance(detector, Detector):
        raise TypeError(f"register() needs a Detector, got {type(detector)!r}")
    target = REGISTRY if registry is None else registry
    existing = target.get(detector.id)
    if existing is not None and existing != detector:
        raise ValueError(f"detector {detector.id!r} is already declared with a "
                         "different command — an id must resolve to exactly "
                         "one command")
    target[detector.id] = detector
    return detector


def resolve(detector_id, registry=None):
    """The declared :class:`Detector`, or ``None`` when nobody declared that id."""
    return (REGISTRY if registry is None else registry).get(detector_id)


def declared(registry=None):
    """Every declared detector, id-ordered (stable output for docs and reports)."""
    target = REGISTRY if registry is None else registry
    return tuple(target[key] for key in sorted(target))


# ── the result of one invocation ─────────────────────────────────────


@dataclass(frozen=True)
class DetectorResult:
    """What one invocation of one check answered.

    ``result`` is always one of :data:`RESULTS`; ``exit_code`` is ``None`` only
    when there was no exit status to have (a spawn failure or a timeout). Nothing
    here is a database fact — the sweep turns ``PRESENT`` into a write, ``BROKEN``
    into a filing against the detector, and ``ABSENT`` into neither.
    """

    result: str
    detector: str
    argv: tuple
    exit_code: int | None = None
    reason: str | None = None
    stdout: str = ""
    stderr: str = ""

    def __post_init__(self):
        if self.result not in RESULTS:
            raise ValueError(f"result must be one of {list(RESULTS)}, "
                             f"got {self.result!r}")
        object.__setattr__(self, "argv", tuple(self.argv))

    @property
    def present(self):
        return self.result == PRESENT

    @property
    def absent(self):
        return self.result == ABSENT

    @property
    def broken(self):
        return self.result == BROKEN

    def as_dict(self):
        return {
            "result": self.result,
            "detector": self.detector,
            "argv": list(self.argv),
            "exit_code": self.exit_code,
            "reason": self.reason,
            "stdout": self.stdout,
            "stderr": self.stderr,
        }

    def __str__(self):
        parts = [self.result, f"detector={self.detector}"]
        if self.exit_code is not None:
            parts.append(f"exit={self.exit_code}")
        if self.reason:
            parts.append(f"reason={self.reason}")
        return " ".join(parts)


# ── invocation ───────────────────────────────────────────────────────


def _environment(enviro=None):
    """The child environment: ours, with ``lib/`` importable and only once.

    Pre-pended rather than appended so a stale ``PYTHONPATH`` pointing at another
    checkout of this package cannot shadow the installed one, and de-duplicated
    so repeated invocations in one process do not grow the value without bound.
    """
    env = dict(os.environ if enviro is None else enviro)
    existing = [entry for entry in env.get("PYTHONPATH", "").split(os.pathsep)
                if entry]
    root = lib_root()
    env["PYTHONPATH"] = os.pathsep.join(
        [root] + [entry for entry in existing if entry != root])
    return env


def _run(argv, timeout, env):
    """Default runner: argv, no shell, captured output, bounded by ``timeout``.

    Three deliberate details:

    * ``errors="replace"`` — a check's stdout is bytes, and a detector that emits
      invalid UTF-8 (a binary artifact in a message, a truncated traceback) must
      not raise ``UnicodeDecodeError`` out of the module and kill the sweep.
    * ``stdin=subprocess.DEVNULL`` — under cron the inherited stdin is
      /dev/null anyway, but an interactive `tms defect sweep` would hand a check
      the operator's terminal, and a check that reads stdin would hold the run.
    * ``check=False`` — a failing check is an answer, not an exception.
    """
    completed = subprocess.run(  # noqa: S603 — argv tuple, never a shell
        list(argv), capture_output=True, text=True, errors="replace",
        timeout=timeout, env=env, stdin=subprocess.DEVNULL, check=False,
    )
    return completed.returncode, completed.stdout, completed.stderr


def _text(value):
    """``TimeoutExpired`` can hand back bytes; the rest of the fleet reads str."""
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", "replace")
    return str(value)


def run_detector(detector, *, repo, fingerprint, runner=None, env=None):
    """Invoke one declared detector and map its exit status to the contract.

    ``runner`` is ``(argv, timeout, env) -> (returncode, stdout, stderr)`` and is
    injected by every test in this repo's suite, so the contract is pinned without
    spawning a process. Raising, timing out, or exiting outside ``{0, 1}`` all
    become ``broken`` — never ``absent``.
    """
    argv = expand(detector, repo=repo, fingerprint=fingerprint)
    child_env = _environment(env)
    run = runner or _run
    try:
        returncode, stdout, stderr = run(argv, detector.timeout, child_env)
    except subprocess.TimeoutExpired as exc:
        return DetectorResult(
            BROKEN, detector.id, argv, exit_code=None, reason=REASON_TIMEOUT,
            stdout=_text(exc.stdout), stderr=_text(exc.stderr))
    except OSError as exc:
        return DetectorResult(
            BROKEN, detector.id, argv, exit_code=None,
            reason=REASON_SPAWN_FAILURE, stderr=str(exc))

    returncode = int(returncode)
    if returncode == EXIT_PRESENT:
        result, reason = PRESENT, None
    elif returncode == EXIT_ABSENT:
        result, reason = ABSENT, None
    elif returncode < 0:
        # Killed by a signal (OOM, SIGSEGV, a stray SIGTERM): the check was
        # interrupted, which is not an answer about the bug.
        result, reason = BROKEN, f"signal-{abs(returncode)}"
    else:
        result, reason = BROKEN, f"exit-{returncode}"
    return DetectorResult(result, detector.id, argv, exit_code=returncode,
                          reason=reason, stdout=_text(stdout),
                          stderr=_text(stderr))


# ── declarations ────────────────────────────────────────────────
#
# The inventory. An id may only appear here once its command honours the
# exit-status contract above; an id that appears in the register but not here is
# reported by the sweep as `unregistered` and is never counted checked-and-clear.
#
# Both entries are detectors that already existed (#157's producers, which file
# findings into the register). This is wiring, not new detection: each grows a
# `--check <fingerprint>` mode that re-asks *its own rules* about the one
# `(signal, stable-key)` a register row names, and answers 0 / 1 / 2.
#
# `owner_repo` is `tms` because the command that runs the check is tms code: a
# broken check is a defect in the tool, not in the pipeline it watches.

register(Detector(
    id="pipeline-health",
    command=("python3", "-m", "tms.producers.pipeline_health", "--check",
             "{fingerprint}"),
    owner_repo="tms",
    description="home-portal's book-pipeline health signals, re-asked about one "
                "book: junction drift, quote decay, missing distillation, "
                "stalled runs",
))

register(Detector(
    id="distillery-silent-success",
    command=("python3", "-m", "tms.producers.distillery_silent_success",
             "--check", "{fingerprint}"),
    owner_repo="tms",
    description="distillery runs that recorded success while their required "
                "content fields were empty, re-asked about one item",
))
