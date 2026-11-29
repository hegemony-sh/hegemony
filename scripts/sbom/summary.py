# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A human-readable index of the bills of materials, for a licence reviewer.

WHY THIS FILE EXISTS. The six CycloneDX documents are the machine-readable
answer, and they are unusable by the person who most needs them: the platform
document alone is 920 components of JSON. Counsel reviewing a distribution asks
a small number of questions -- what do we ship, under what licences, which of
those carry obligations, and which claims are we unsure of -- and answering them
from the JSON means writing a script. This writes that answer down.

WHAT IT IS NOT. It states no legal conclusion. Grouping licences by obligation
family is an aid to reading a long list, not advice about what any obligation
requires: the authoritative text is the licence, so every identifier links to
it. The reviewer decides; this only arranges the facts and says how confident
each one is.

WHY IT IS GENERATED HERE rather than by its own script. Because it is derived
from the same `Document` objects the JSON is, `scripts/generate-sbom.py` emits
it as one more output, so `--check` compares it byte for byte and the existing
pre-commit hook and CI step already cover it. A separate script would have
needed its own gate, and a summary that can drift from the documents it
summarises is worse than none.
"""

from __future__ import annotations

import collections
import re

from scripts.sbom.model import REQUIRED, Document, license_kind

# The bucket in the tally holding required-scope-only counts. Not a document slug,
# and not "*", so it cannot collide with either.
REQUIRED_BUCKET = "*required"

OUTPUT_NAME = "README.md"
"""Named README so browsing ``sbom/`` on a forge renders this first.

Handing counsel one directory link and having the guide appear above the files
it describes is the whole point; a differently named file makes them find it.
"""

_SPDX_URL = "https://spdx.org/licenses/{identifier}.html"

# Obligation families, in the order a reviewer triages them: the ones that reach
# your own code first. Matched most-specific first, which is why LGPL precedes
# GPL -- "LGPL-2.1-or-later" starts with neither "GPL" nor "AGPL", but a prefix
# test written the other way round would still be a trap for the next editor.
_FAMILIES: tuple[tuple[str, tuple[str, ...], str], ...] = (
    (
        "source-available",
        ("BUSL", "SSPL", "Elastic-", "RSAL-", "Commons-Clause"),
        "Not open source. Redistribution and hosted use are restricted by terms the "
        "licence sets out; read it before relying on the component.",
    ),
    (
        "network copyleft",
        ("AGPL",),
        "Copyleft that is triggered by use over a network, not only by distribution.",
    ),
    (
        "weak copyleft",
        ("LGPL", "MPL-", "EPL-", "CDDL"),
        "Copyleft bounded to the component's own files or to relinking, rather than "
        "reaching the whole combined work.",
    ),
    (
        "strong copyleft",
        ("GPL",),
        "Copyleft over the whole combined work when the work is distributed.",
    ),
)

# Everything else is named explicitly rather than defaulted to "permissive". An
# unrecognised identifier reports as `unclassified` and a test fails on it, so a
# new licence arriving with a dependency bump is looked at by a person instead of
# being quietly filed under the harmless heading.
_PUBLIC_DOMAIN = frozenset({"CC0-1.0", "Unlicense", "0BSD", "MIT-0"})
_PERMISSIVE = frozenset(
    {
        "Apache-2.0",
        "BSD-2-Clause",
        "BSD-3-Clause",
        "BlueOak-1.0.0",
        "ISC",
        "MIT",
        "PSF-2.0",
        "PostgreSQL",
        "Python-2.0",
        "SSH-OpenSSH",
        "curl",
    }
)

_FAMILY_NOTE = {
    "public domain equivalent": "No conditions worth tracking; no attribution required.",
    "permissive": "Use and redistribution allowed on condition of preserving notices.",
    "unclassified": "Not recognised by this generator. Needs a human decision, and a "
    "test fails until one is recorded.",
}


# What each licence text asks of a distributor, as short codes. This is a
# summary of what the licences SAY, written to orient a reader before they read
# them -- not a view on what any of it means here, and not a claim that Hegemony
# has discharged it. The licence is the authority and every row links to it;
# where this repository has already taken a position, the row says where that is
# recorded so it can be checked.
#
# Keyed per identifier rather than per family, because families disagree on the
# detail that matters: GPL-3.0 adds a patent clause GPL-2.0 has not, LGPL adds a
# relinking right no other copyleft licence has, and BSD-3-Clause adds a
# non-endorsement term BSD-2-Clause does not.
_OBLIGATIONS: dict[str, frozenset[str]] = {
    "0BSD": frozenset(),
    "AGPL-3.0-or-later": frozenset({"notice", "source", "changes", "work", "network", "patent"}),
    "Apache-2.0": frozenset({"notice", "changes", "patent"}),
    "BSD-2-Clause": frozenset({"notice"}),
    "BSD-3-Clause": frozenset({"notice", "endorse"}),
    # `terms` deliberately stands alone for the rest: a source-available licence
    # does not decompose into open-source-shaped columns, and pretending it does
    # would let a reader tick boxes and think they were finished. `notice` is the
    # one duty that is plainly stated and checkable: "You must conspicuously
    # display this License on each original or modified copy of the Licensed Work."
    "BUSL-1.1": frozenset({"notice", "terms"}),
    "BlueOak-1.0.0": frozenset({"notice"}),
    "CC0-1.0": frozenset(),
    "EPL-2.0": frozenset({"notice", "source", "file", "patent"}),
    "GPL-2.0-only": frozenset({"notice", "source", "changes", "work"}),
    "GPL-2.0-or-later": frozenset({"notice", "source", "changes", "work"}),
    "GPL-3.0-or-later": frozenset({"notice", "source", "changes", "work", "patent"}),
    "ISC": frozenset({"notice"}),
    "LGPL-2.1-or-later": frozenset({"notice", "source", "changes", "file", "relink"}),
    "MIT": frozenset({"notice"}),
    "MIT-0": frozenset(),
    "MPL-2.0": frozenset({"notice", "source", "file", "patent"}),
    "PSF-2.0": frozenset({"notice", "changes"}),
    "PostgreSQL": frozenset({"notice"}),
    "Python-2.0": frozenset({"notice", "changes"}),
    # "Any derived versions of this software must be clearly marked as such, and if
    # the derived work is incompatible with the protocol description in the RFC
    # file, it must be called by a name other than 'ssh' or 'Secure Shell'."
    "SSH-OpenSSH": frozenset({"notice", "changes"}),
    "Unlicense": frozenset(),
    # An MIT/X derivative, and the X half is the part that matters: "Except as
    # contained in this notice, the name of a copyright holder shall not be used in
    # advertising or otherwise to promote the sale, use or other dealings in this
    # Software without prior written authorization" -- materially the clause that
    # earns BSD-3-Clause its `endorse` mark.
    "curl": frozenset({"notice", "endorse"}),
}

# Ordered by how much work the obligation is, heaviest first, so the checklist
# reads top-down as "what do I actually have to build a process for".
_OBLIGATION_TEXT: tuple[tuple[str, str, str], ...] = (
    (
        "network",
        "Offer source to users over a network",
        "Someone interacts with a modified version remotely, without any copy being distributed.",
    ),
    (
        "work",
        "The combined work carries this licence",
        "The component is combined into a larger work that is then distributed. What "
        "counts as combined is the question; how the component is used decides it.",
    ),
    (
        "source",
        "Make the corresponding source available",
        "The component is distributed in binary form.",
    ),
    (
        "file",
        "Modified files of this component keep this licence",
        "Files of the component itself are changed and distributed. Other files are not reached.",
    ),
    (
        "relink",
        "The recipient can replace the component",
        "The component is linked into a program that is distributed. Satisfied by "
        "shipping it as a replaceable module rather than statically bound.",
    ),
    ("changes", "State that files were changed", "Modified files are distributed."),
    (
        "notice",
        "Reproduce the copyright notice and licence text",
        "Any distribution, source or binary.",
    ),
    (
        "patent",
        "Patent grant ends if you litigate",
        "Not a duty: a condition. Asserting a patent over the component against a "
        "contributor terminates the grant.",
    ),
    (
        "endorse",
        "Do not use the authors' names to endorse",
        "Marketing and product naming, not distribution.",
    ),
    (
        "terms",
        "Read the licence: it is not open source",
        "Redistribution or hosted use. The terms are specific to this licence and "
        "have no standard shape.",
    ),
)


def obligations(value: str) -> frozenset[str]:
    """Every obligation code the identifiers in ``value`` carry between them.

    A conjunction (``AND``) accumulates: both licences apply, so both sets of
    conditions do. A disjunction (``OR``) also accumulates here, deliberately --
    the union is what a reader has to consider before deciding which arm to elect,
    and narrowing it to the elected arm would hide the choice being made.
    """
    carried: set[str] = set()
    for identifier in identifiers(value):
        carried |= _OBLIGATIONS.get(identifier, frozenset())
    return frozenset(carried)


def classify(identifier: str) -> str:
    """The obligation family of one SPDX identifier.

    A grouping aid, not a legal reading. ``unclassified`` is a deliberate outcome
    rather than a fallback bucket: it is how a licence nobody here has considered
    becomes visible.
    """
    for family, prefixes, _ in _FAMILIES:
        if any(identifier.startswith(prefix) for prefix in prefixes):
            return family
    if identifier in _PUBLIC_DOMAIN:
        return "public domain equivalent"
    if identifier in _PERMISSIVE:
        return "permissive"
    return "unclassified"


def identifiers(value: str) -> list[str]:
    """The SPDX identifiers inside a licence value, in order, without duplicates.

    Deduplicated because an expression may name the same licence twice and a
    reader wants one link per licence, and ordered because a stable order is what
    makes the generated file comparable byte for byte.

    ``WITH`` is not a separator here. SPDX defines it as joining a licence to an
    *exception* -- ``GPL-2.0-only WITH Classpath-exception-2.0`` is one licence
    with a carve-out, not two licences -- so splitting on it handed
    ``Classpath-exception-2.0`` to :func:`classify` as though it were a licence in
    its own right. It classified as ``unclassified`` and had no obligation entry,
    so the two gates that exist to catch an unrecognised licence would have failed
    the build on a perfectly valid expression. The exception is dropped: what it
    does is narrow the obligations of the licence it attaches to, and this file
    summarises what a licence asks before a reader turns to its text. The full
    value, exception included, is still rendered in every table.

    This matches :func:`scripts.image_inventory.license_identifiers`, which the
    licence gate uses, so the two cannot disagree about what an expression names.
    """
    cleaned = re.sub(r"[()]", " ", value)
    parts = re.split(r"\s+(?:AND|OR)\s+", cleaned)
    seen: dict[str, None] = {}
    for part in parts:
        stripped = part.split(" WITH ", 1)[0].strip()
        if stripped:
            seen.setdefault(stripped, None)
    return list(seen)


def _shape(value: str) -> str:
    """How a licence value combines, in words a non-specialist can act on."""
    if " OR " in value:
        return "choice"
    if " AND " in value:
        return "cumulative"
    return "single"


# SPDX identifiers are made of these characters, so a match flanked by one is a
# longer identifier that merely contains the one being looked for.
_IDENTIFIER_EDGE = r"[A-Za-z0-9.+-]"


def _link(value: str) -> str:
    """A licence value with each identifier linked to its authoritative text.

    Substituted in one regex pass with a boundary check rather than by repeated
    ``str.replace``. Replacing plain substrings is wrong here, not merely
    inelegant: ``GPL-2.0-or-later`` occurs inside ``LGPL-2.0-or-later``, and
    ``MIT`` inside ``MIT-0``, so a value naming both would have had the shorter
    identifier linked inside the longer one and produced a broken link to a
    licence that is not the one named.

    The identifiers are deliberately NOT sorted longest-first. That is the usual
    guard for leftmost-alternation, and the boundary assertions make it
    unnecessary: matching ``MIT`` inside ``MIT-0`` fails on the character that
    follows, so the alternation backtracks to the longer identifier whatever order
    it was given. Sorting would have looked like it was doing the work.

    That argument holds because ``_IDENTIFIER_EDGE`` covers every character an SPDX
    identifier is built from, so a longer identifier can never continue past the
    lookahead. It is therefore a guarantee about SPDX expressions, not about
    arbitrary text: a value containing ``MIT`` followed by an underscore or a colon
    would link the shorter identifier inside the longer token. Nothing reaches here
    that is not an identifier or a well-formed expression --
    ``test_no_licence_is_emitted_as_free_text`` is what keeps that true -- and the
    order-independence test pins the property this code actually relies on.
    """
    present = identifiers(value)
    if not present:
        return value
    alternatives = "|".join(re.escape(identifier) for identifier in present)
    pattern = rf"(?<!{_IDENTIFIER_EDGE})(?:{alternatives})(?!{_IDENTIFIER_EDGE})"

    def substitute(match: re.Match[str]) -> str:
        identifier = match.group(0)
        if license_kind(identifier) != "id":
            return identifier
        return f"[{identifier}]({_SPDX_URL.format(identifier=identifier)})"

    return re.sub(pattern, substitute, value)


def _provenance(repo_root) -> dict[str, str]:
    """``{"name==version": how the licence was decided}`` for PyPI distributions.

    The committed licence map records whether each value is a reviewed reading of
    the shipped licence files, an SPDX expression the author published, free text
    from the legacy metadata field, or an inference from a trove classifier. That
    is the difference between an assertion and a guess, and CycloneDX has nowhere
    to put it, so it is surfaced here instead of being lost.
    """
    import json
    from pathlib import Path

    path = Path(repo_root) / "THIRD-PARTY-LICENSES.json"
    if not path.exists():
        return {}
    document = json.loads(path.read_text(encoding="utf-8"))
    return {key: entry.get("source", "") for key, entry in document.get("packages", {}).items()}


_SCOPE_MEANING = (
    ("required", "In the artefact, always. This is what is distributed."),
    (
        "optional",
        "In the artefact but not needed by it: build tooling left in the image, or a "
        "service only a named overlay starts.",
    ),
    (
        "excluded",
        "Known **not** to be in the artefact: build tooling, a discarded build stage, or a "
        "development-only dependency. Listed so the absence is on the record.",
    ),
)


def _counts(documents: tuple[Document, ...]) -> dict[str, collections.Counter]:
    """Component counts per licence value, per document slug, plus distinct totals.

    The ``"*"`` bucket counts each component ONCE across the whole set, keyed on
    its bom-ref, rather than summing the per-document counts. Summing would
    double-count every package that appears in an image document and again in the
    platform document: it reported "1342 MIT components" for a set that holds 670,
    a number a reviewer would reasonably read as how many notices they owe.

    The ``REQUIRED_BUCKET`` bucket counts only the components at ``required`` scope.
    Most obligations are triggered by distribution, so a total that mixes in the
    development tree and discarded build stages answers a different question from
    the one a reviewer is asking. Both are shown rather than one substituted for the
    other: the total is what the documents describe, and the required count is what
    is shipped.
    """
    tally: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    distinct: dict[str, set[str]] = collections.defaultdict(set)
    shipped: dict[str, set[str]] = collections.defaultdict(set)
    for document in documents:
        for component in document.components:
            for value in component.licenses:
                tally[document.slug][value] += 1
                distinct[value].add(component.key)
                if component.scope == REQUIRED:
                    shipped[value].add(component.key)
    for value, keys in distinct.items():
        tally["*"][value] = len(keys)
        tally[REQUIRED_BUCKET][value] = len(shipped.get(value, ()))
    return tally


def _rows(
    counter: collections.Counter, shipped: collections.Counter | None = None
) -> list[tuple[str, int, str, str] | tuple[str, int, int, str, str]]:
    """``(value, count[, required], family, shape)``, by family severity then count.

    Ordered so the families that need a decision sit at the top of every table,
    which is the order a reviewer works in. Ties break on the value so the file
    is byte-stable.
    """
    order = {family: index for index, (family, _, _) in enumerate(_FAMILIES)}
    order.setdefault("unclassified", -1)

    def key(item: tuple[str, int]) -> tuple[int, int, str]:
        value, count = item
        families = {classify(identifier) for identifier in identifiers(value)}
        severity = min((order.get(family, 99) for family in families), default=99)
        return (severity, -count, value)

    rendered: list[tuple] = []
    for value, count in sorted(counter.items(), key=key):
        families = " + ".join(sorted({classify(identifier) for identifier in identifiers(value)}))
        if shipped is None:
            rendered.append((value, count, families, _shape(value)))
        else:
            rendered.append((value, count, shipped[value], families, _shape(value)))
    return rendered


def _attention(documents: tuple[Document, ...]) -> list[tuple[str, str, str, str, str]]:
    """Components a reviewer has to make a decision about, with the facts to hand.

    The filter is the obligation family, not the component's importance: anything
    that is not permissive or public-domain-equivalent lands here, wherever it
    sits. Rows carry how the component is used, because for copyleft that is the
    question -- a program executed over a process boundary and a library linked
    into a Hegemony process carry the same licence and different consequences.

    Keyed on the component key, which is unique, and not on ``(name, licence)``,
    which is not: an image referenced at two tags is one name, and where the two
    tags share a licence row the second silently replaced the first. There are 36
    such collisions in the platform document, and the one that mattered dropped
    an overlay's only non-permissive component (a GPL-2.0-only Alpine image) out
    of a table this file introduces with "so nothing is missed". The rendered
    tuple is sorted explicitly rather than by key, because the key orders by
    package URL and a reader reads down the name column.
    """
    benign = {"permissive", "public domain equivalent"}
    seen: dict[tuple[str, str], tuple[str, str, str, str, str]] = {}
    for document in documents:
        if document.slug != "platform":
            continue
        for component in document.components:
            for value in component.licenses:
                families = {classify(identifier) for identifier in identifiers(value)}
                if families <= benign:
                    continue
                properties = dict(component.properties)
                usage = (
                    properties.get("hegemony:os:tier")
                    or properties.get("hegemony:image:role")
                    or ("python module" if component.purl.startswith("pkg:pypi/") else "")
                    or ("npm package" if component.purl.startswith("pkg:npm/") else "")
                )
                # Repeatable: `alpine/socat` is declared by both the
                # openbao-internal and the s3 overlay. Rendering one of them under
                # a column headed "Only in overlay" states something false about
                # where the component can appear.
                overlays = [
                    value
                    for name, value in component.properties
                    if name == "hegemony:image:overlay"
                ]
                seen[(component.key, value)] = (
                    _display_name(component),
                    value,
                    component.scope,
                    usage or "-",
                    ", ".join(sorted(overlays)),
                )
    return sorted(seen.values())


def _display_name(component) -> str:
    """The component's name, disambiguated by tag where the name alone is not.

    Two rows reading ``python`` with different licences are not a table a reviewer
    can act on; the tag is the thing that tells them apart.
    """
    reference = dict(component.properties).get("hegemony:image:reference", "")
    # Strip the digest first, then read the tag from the last path segment. Taking
    # the first colon of the whole reference renders `python@sha256:abc` as
    # `python:abc` -- a digest presented as a tag -- and `localhost:5000/foo` as
    # `localhost:5000/foo`, where the colon is the registry port.
    without_digest = reference.split("@", 1)[0]
    _, _, tag = without_digest.rpartition("/")[2].partition(":")
    return f"{component.name}:{tag}" if tag and "$" not in tag else component.name


def _unlicensed(documents: tuple[Document, ...]) -> list[tuple[str, str, str]]:
    """``(name, scope, why)`` for platform components that assert no licence.

    An absent licence is a statement in these documents -- "nobody here knows" --
    so the reviewer needs the list and, more importantly, the reason, because the
    reasons differ and only one of them is a gap worth chasing.
    """
    rows: dict[str, tuple[str, str, str]] = {}
    for document in documents:
        if document.slug != "platform":
            continue
        for component in document.components:
            if component.licenses:
                continue
            properties = dict(component.properties)
            if properties.get("hegemony:first-party") == "true":
                why = "First-party: licensed by its own repository, not asserted here."
            elif component.purl.startswith("pkg:golang/"):
                why = "Built from upstream source; see THIRD-PARTY-NOTICES.md for its licence."
            elif component.purl.startswith("pkg:npm/"):
                why = "Upstream package declares no licence field."
            else:
                why = "No licence recorded by any input."
            rows[component.name] = (component.name, component.scope, why)
    return [rows[key] for key in sorted(rows)]


def _table(header: tuple[str, ...], rows: list[tuple]) -> list[str]:
    """A Markdown table, or a plain sentence when there is nothing to show."""
    if not rows:
        return ["_None._", ""]
    lines = ["| " + " | ".join(header) + " |", "|" + "|".join(["---"] * len(header)) + "|"]
    lines += ["| " + " | ".join(str(cell) for cell in row) + " |" for row in rows]
    lines.append("")
    return lines


def render(documents: tuple[Document, ...], repo_root, version: str) -> str:
    """The whole summary, as Markdown.

    Ends with a trailing newline and contains no timestamp, for the same reason
    the JSON documents do not: the output has to be a pure function of the
    repository or the synchronization check fails on the clock.
    """
    tally = _counts(documents)
    provenance = _provenance(repo_root)
    out: list[str] = []
    add = out.append

    add("<!-- SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o. -->")
    add("<!-- SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com> -->")
    add("<!--")
    add("SPDX" + "-License-Identifier: AGPL-3.0-or-later")
    add("-->")
    add("")
    add("# Software bill of materials — licence summary")
    add("")
    add(
        f"Hegemony {version}. GENERATED FILE — run `task sbom:generate` to rebuild it; "
        "`task sbom:verify` fails if it drifts from the documents it describes."
    )
    add("")
    add(
        f"The version is the one `pyproject.toml` declares, which is the release this "
        f"tree is heading for rather than a claim about a published image. Between "
        f"releases the component lists describe the commit these files were generated "
        f"from, and only the release commit makes {version} and the contents describe "
        f'the same artefacts. Read it as "the state of the tree", and use the git '
        f"history of this directory for what changed and when."
    )
    add("")
    add(
        "This is a reading guide for the six CycloneDX documents in this directory. "
        "It is written for whoever reviews the licence position — the documents "
        "themselves are the authoritative machine-readable answer, and the licence "
        "texts are the authoritative legal one."
    )
    add("")
    add(
        "**It states no legal conclusion.** Grouping licences into obligation families "
        "below is an aid to reading a long list, not a claim about what any obligation "
        "requires. Every identifier links to its text at SPDX. Where a judgement has "
        "already been made in this repository — which arm of a dual licence is elected, "
        "whether a copyleft program is executed or linked — this file points at where "
        "it is recorded, so it can be checked rather than assumed. It does not restate "
        "the judgement, so the record stays in one place."
    )
    add("")

    add("## How to read the numbers")
    add("")
    add(
        "Every component carries a **scope**, and it is the first thing to look at "
        "because it decides whether an obligation attaches at all:"
    )
    add("")
    out.extend(_table(("Scope", "Meaning"), [(name, meaning) for name, meaning in _SCOPE_MEANING]))
    add(
        "A count in this file is a count of components, not of packages on disk: one "
        "component is one name at one version in one document."
    )
    add("")
    add(
        "Hegemony is licensed under AGPL-3.0-or-later — see [LICENSING.md](../LICENSING.md). "
        "Where a value below reads `choice`, a dependency is itself dual-licensed and "
        "both arms' obligations are shown, because electing either is open to a "
        "distributor; [THIRD-PARTY-NOTICES.md](../THIRD-PARTY-NOTICES.md) records which "
        "arm this repository elects."
    )
    add("")

    add("## The documents")
    add("")
    add(
        "One per published container image, plus one for the platform as a whole. The "
        "platform document is a superset: everything in an image document appears in it, "
        "and it adds development-only dependencies and the services an operator runs "
        "alongside Hegemony, all marked with the scope that says so."
    )
    add("")
    rows = []
    for document in sorted(documents, key=lambda d: (d.slug != "platform", d.slug)):
        name = f"hegemony-{document.slug}.cdx.json"
        licensed = sum(1 for component in document.components if component.licenses)
        rows.append(
            (
                f"[`{name}`]({name})",
                document.subject.name,
                len(document.components),
                licensed,
                len(document.components) - licensed,
                len(tally[document.slug]),
            )
        )
    out.extend(
        _table(
            (
                "Document",
                "Describes",
                "Components",
                "With a licence",
                "Without",
                "Distinct licences",
            ),
            rows,
        )
    )
    add(
        "Beside them, [`hegemony-cryptography.cbom.json`](hegemony-cryptography.cbom.json) "
        "is a cryptography bill of materials: the algorithms, keys and protocols Hegemony "
        "uses, which [docs/reference/cryptography.md](../docs/reference/cryptography.md) "
        "explains. It lists no packages, so the licence counts below leave it out."
    )
    add("")
    add("## Every licence, across all six documents")
    add("")
    add(
        "Ordered so the families that need a decision come first. **Shape** says how a "
        "value combines: `single` is one licence, `cumulative` (`AND`) means every named "
        "licence applies at once, and `choice` (`OR`) means the distributor may elect one "
        "of them."
    )
    add("")
    out.extend(
        _table(
            ("Licence", "Components", "Of those, required", "Family", "Shape"),
            [
                (_link(value), count, shipped, family, shape)
                for value, count, shipped, family, shape in _rows(
                    tally["*"], tally[REQUIRED_BUCKET]
                )
            ],
        )
    )
    add("### What the families mean")
    add("")
    notes = [(family, note) for family, _, note in _FAMILIES]
    notes += [(family, note) for family, note in sorted(_FAMILY_NOTE.items())]
    present = {classify(identifier) for value in tally["*"] for identifier in identifiers(value)}
    out.extend(_table(("Family", "In plain words"), [(f, n) for f, n in notes if f in present]))

    add("## Obligation checklist")
    add("")
    add(
        "What each licence present here asks of a distributor. This summarises what the "
        "licence texts **say**, to orient a reader before they read them. It is not a "
        "view on what any of it means for Hegemony, and not a claim that anything has "
        "been discharged — where this repository has taken a position, "
        "[THIRD-PARTY-NOTICES.md](../THIRD-PARTY-NOTICES.md) records it and the licence "
        "itself remains the authority."
    )
    add("")
    present_ids = sorted({identifier for value in tally["*"] for identifier in identifiers(value)})
    codes = [code for code, _, _ in _OBLIGATION_TEXT]
    used = {code for identifier in present_ids for code in _OBLIGATIONS.get(identifier, ())}
    columns = [code for code in codes if code in used]
    header = ("Licence", "Components", "Of those, required", *(code for code in columns))
    rows = []
    for identifier in present_ids:
        if license_kind(identifier) != "id":
            continue
        carried = _OBLIGATIONS.get(identifier, frozenset())
        count = sum(
            occurrences
            for value, occurrences in tally["*"].items()
            if identifier in identifiers(value)
        )
        shipped = sum(
            occurrences
            for value, occurrences in tally[REQUIRED_BUCKET].items()
            if identifier in identifiers(value)
        )
        rows.append(
            (
                f"[{identifier}]({_SPDX_URL.format(identifier=identifier)})",
                count,
                shipped,
                *("**yes**" if code in carried else "-" for code in columns),
            )
        )
    out.extend(_table(header, rows))
    add(
        "A licence with no mark in any column asks nothing beyond what it grants. "
        "**Of those, required** is how many of the components carrying that licence are "
        "at `required` scope: most of these obligations are triggered by distribution, "
        "and a component marked `excluded` is not distributed."
    )
    add("")
    add("### What each column means, and what sets it off")
    add("")
    out.extend(
        _table(
            ("Column", "What it asks", "Triggered by"),
            [(code, asks, trigger) for code, asks, trigger in _OBLIGATION_TEXT if code in used],
        )
    )
    add(
        "A component's own row in [what needs a decision](#what-needs-a-decision) gives "
        "the other half of the picture: whether it is distributed at all, and how it is "
        "used. An obligation that attaches on distribution does not attach to something "
        "marked `excluded`."
    )
    add("")

    add("## What needs a decision")
    add("")
    add(
        "Everything that is not permissive or public-domain-equivalent, taken from the "
        "platform document so nothing is missed. **How it is used** matters most for "
        "copyleft: a program Hegemony executes over a process boundary and a library "
        "linked into a Hegemony process carry the same licence and do not carry the same "
        "consequence. `exec`, `linked` and `build-only` are the reviewed tiers recorded in "
        "[`../deploy/.os-packages-allowed.txt`](../deploy/.os-packages-allowed.txt)."
    )
    add("")
    out.extend(
        _table(
            ("Component", "Licence", "Scope", "How it is used", "Only in overlay"),
            [
                (name, _link(value), scope, usage, overlay or "-")
                for name, value, scope, usage, overlay in _attention(documents)
            ],
        )
    )
    add(
        "The position taken on each of these, and the written offer that discharges the "
        "source-code obligations, are in "
        "[THIRD-PARTY-NOTICES.md](../THIRD-PARTY-NOTICES.md). That file is prose reviewed "
        "by a person, not generated, and it is shipped inside every published image "
        "at `/usr/share/doc/hegemony/THIRD-PARTY-NOTICES.md` -- beside a generated "
        "per-package attribution list, in the images that install a dependency "
        "closure to attribute."
    )
    add("")

    add("## Components that assert no licence")
    add("")
    add(
        "An absent licence is a statement here, not an omission: it means nobody in this "
        "repository knows. The reasons differ, and only the last kind is a gap worth "
        "chasing."
    )
    add("")
    out.extend(_table(("Component", "Scope", "Why"), _unlicensed(documents)))

    add("## How far each licence claim can be trusted")
    add("")
    add(
        "For Python distributions the committed licence map records how each value was "
        "decided. CycloneDX has nowhere to carry that, so it is reported here: it is the "
        "difference between a fact upstream published, a reading someone did, and an "
        "inference."
    )
    add("")
    meaning = {
        "reviewed": "A person read the licence files the distribution ships and recorded the result.",
        "expression": "The author published a machine-readable SPDX expression. An assertion.",
        "declared": "The author's free-text licence field, already a valid identifier.",
        "classifier": "Inferred from a trove classifier because nothing better was published.",
        "unknown": "Nothing usable was published; no licence is asserted.",
    }
    counts = collections.Counter(provenance.values())
    out.extend(
        _table(
            ("Basis", "Distributions", "What it means"),
            [(basis, counts[basis], meaning.get(basis, "")) for basis in sorted(counts)],
        )
    )
    add(
        "Licences for npm packages come from `apps/ui/package-lock.json`, and licences for "
        "container images and operating-system packages from the two reviewed allowlists "
        "under [`../deploy/`](../deploy/) — in both cases the value is whatever that "
        "source states."
    )
    add("")

    add("## Per document")
    add("")
    for document in sorted(documents, key=lambda d: (d.slug != "platform", d.slug)):
        name = f"hegemony-{document.slug}.cdx.json"
        add(f"### [`{name}`]({name})")
        add("")
        add(f"{document.subject.name} — {len(document.components)} components.")
        add("")
        if document.subject.description:
            # Without this the ui document reads as 490 npm packages at `required`
            # scope under a glossary line saying "This is what is distributed" --
            # when the runtime image contains no npm package at all. The sentence
            # that says so existed only in the JSON.
            add(f"_{document.subject.description}_")
            add("")
        scopes = collections.Counter(component.scope for component in document.components)
        out.extend(
            _table(
                ("Scope", "Components"),
                [(scope, scopes[scope]) for scope, _ in _SCOPE_MEANING if scopes[scope]],
            )
        )
        out.extend(
            _table(
                ("Licence", "Components", "Family", "Shape"),
                [
                    (_link(value), count, family, shape)
                    for value, count, family, shape in _rows(tally[document.slug])
                ],
            )
        )
        if document.inputs:
            add(
                "Generated from: "
                + ", ".join(f"[`{path}`](../{path})" for path in sorted(document.inputs))
                + "."
            )
            add("")
    # Collapse blank-line runs once, here, rather than making every section
    # reason about the spacing its neighbour left behind. markdownlint rejects
    # consecutive blanks (MD012) and this file is linted like any other.
    body = re.sub(r"\n{3,}", "\n\n", "\n".join(out))
    return body.rstrip("\n") + "\n"
