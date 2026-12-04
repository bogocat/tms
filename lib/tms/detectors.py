"""The declared detector interface — how a re-check is invoked (tms#159, part 1).

`#159` makes `verified_at` falsifiable: a nightly sweep re-runs the check named in
a defect's `detector` column, and the fix is only "still fixed" if that check
still says the bug is gone. That makes the *invocation* part of the register's
soundness, so it is a declared interface — an id resolves to an argv — rather
than a line of shell someone grew in a cron file.

The result contract (exit `0` = the condition is **present**, exit `1` =
**absent**, anything else = **broken**) is this module's sibling concern:
a declaration can be written down without ever running anything, and this part
of `#159` is deliberately pure — no database, no clock, no cluster, no process.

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
from dataclasses import dataclass

# ── vocabularies ─────────────────────────────────────────────────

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
