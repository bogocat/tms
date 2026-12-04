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
written ``{{`` / ``}}`` and are left alone.

The fingerprint is the only identity a check is given, which is why intake
(`tms/defects.py`) refuses a detector-shaped fingerprint that does not begin with
its own detector id: a check that cannot be told which bug to re-test will be
skipped forever.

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
_PLACEHOLDER_RE = re.compile(r"(?<!\{)\{(?!\{)([^{}]*)\}(?!\})")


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
        if not isinstance(self.timeout, int) or self.timeout <= 0:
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
    """Placeholder names in one argv element, ignoring escaped literal braces."""
    return tuple(_PLACEHOLDER_RE.findall(chunk))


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
    named, signal, key = split_fingerprint(fingerprint,
                                           detector_id=detector.id)
    values = {
        "detector": named,
        "repo": repo,
        "signal": signal,
        "key": key,
        "fingerprint": fingerprint,
    }
    return tuple(
        _PLACEHOLDER_RE.sub(lambda m: values[m.group(1)], chunk)
        for chunk in detector.command
    )


# ── the registry ────────────────────────────────────────────────


def register(detector, registry=None):
    """Declare ``detector`` in ``registry`` (default :data:`REGISTRY`).

    Returns the detector so a declaration reads as a value. Two entries for one
    id are refused: the sweep resolves an id to exactly one command, and a silent
    last-one-wins would make which check ran depend on import order.
    """
    if not isinstance(detector, Detector):
        raise TypeError(f"register() needs a Detector, got {type(detector)!r}")
    target = REGISTRY if registry is None else registry
    if target.get(detector.id, detector) is not detector:
        raise ValueError(f"detector {detector.id!r} is already declared — "
                         "an id must resolve to exactly one command")
    target[detector.id] = detector
    return detector


def resolve(detector_id, registry=None):
    """The declared :class:`Detector`, or ``None`` when nobody declared that id."""
    return (REGISTRY if registry is None else registry).get(detector_id)


def declared(registry=None):
    """Every declared detector, id-ordered (stable output for docs and reports)."""
    target = REGISTRY if registry is None else registry
    return tuple(target[key] for key in sorted(target))
