# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Unit tests for the doc-claims checker's extraction and validation logic."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_script_module():
    spec = importlib.util.spec_from_file_location(
        "check_doc_claims", REPO_ROOT / "scripts/check-doc-claims.py"
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


check_doc_claims = _load_script_module()

ENV_TRUTH = {"HEGEMONY_DATABASE_URL", "HEGEMONY_SMTP_HOST", "HEGEMONY_SMTP_PORT"}
TASK_TRUTH = {"test", "py:lint", "compose:demo:up"}


def test_unknown_env_token_is_flagged() -> None:
    """A HEGEMONY_* token with no backing variable is an error."""
    unknown = check_doc_claims.check_env_tokens("Set `HEGEMONY_MADE_UP`.", ENV_TRUTH)
    assert unknown == {"HEGEMONY_MADE_UP"}


def test_known_env_token_and_shell_placeholder_pass() -> None:
    """Real variables pass; $-prefixed shell placeholders are not claims."""
    text = "Set `HEGEMONY_DATABASE_URL` then run curl $HEGEMONY_MY_URL/api"
    assert check_doc_claims.check_env_tokens(text, ENV_TRUTH) == set()


def test_env_prefix_claim_matches_real_prefix() -> None:
    """Trailing-underscore tokens are prefix claims (HEGEMONY_SMTP_*)."""
    assert check_doc_claims.check_env_tokens("`HEGEMONY_SMTP_*` vars", ENV_TRUTH) == set()
    assert check_doc_claims.check_env_tokens("`HEGEMONY_XYZ_*` vars", ENV_TRUTH) == {
        "HEGEMONY_XYZ_"
    }


def test_unknown_namespaced_task_is_flagged_but_prose_is_not() -> None:
    """Colon-namespaced typos fail; English after the word 'task' is ignored."""
    text = "Run `task py:lnt` because the task also runs `task test`."
    assert check_doc_claims.check_task_mentions(text, TASK_TRUTH) == {"py:lnt"}


def test_task_namespace_prefix_reference_passes() -> None:
    """`task compose:demo:*` style namespace references are valid."""
    text = "Lifecycle is the normal `task compose:demo:*` family."
    assert check_doc_claims.check_task_mentions(text, TASK_TRUTH) == set()


def test_api_path_placeholders_are_normalized() -> None:
    """Docs may use shorthand parameter names in path placeholders."""
    known = {"/runs/{}", "/api/runs/{}"}
    assert check_doc_claims.check_api_paths("`/api/runs/{id}`", known) == set()
    assert check_doc_claims.check_api_paths("`/api/nope/{id}`", known) == {"/api/nope/{id}"}


def test_handler_id_check_skips_filenames() -> None:
    """Dotted spans that are filenames are not handler-id claims."""
    ids = {"probe.http"}
    namespaces = {"probe", "flow"}
    assert check_doc_claims.check_handler_ids("`flow.yaml`", ids, namespaces) == set()
    assert check_doc_claims.check_handler_ids("`probe.gone`", ids, namespaces) == {"probe.gone"}


def test_a_retired_handler_id_is_flagged() -> None:
    """An id the handlers were renamed away from has no runtime alias; citing it is wrong."""
    retired = check_doc_claims.retired_handler_ids()
    assert retired["actions.sleep"] == "general.sleep"
    flagged = check_doc_claims.check_retired_handlers(
        "Wait with `actions.sleep`, then `connectivity_monitor.start` the probe.", retired
    )
    assert flagged == {"actions.sleep", "connectivity_monitor.start"}


def test_a_current_handler_id_or_a_longer_name_is_not_flagged() -> None:
    """The new ids, and names that begin or end with a retired id, are not citations of it."""
    retired = check_doc_claims.retired_handler_ids()
    text = (
        "`general.sleep`, `monitor.connectivity`, `upgrade.install_hooks`, `my-actions.sleep`, "
        "`vendor.upgrade.install` and `x.actions.sleep`."
    )
    assert check_doc_claims.check_retired_handlers(text, retired) == set()
    # Namespaced ids that end in a retired id (`vendor.upgrade.install` ends in
    # `upgrade.install`), and names that continue it with a hyphen, are not citations either.
    text = " ".join(f"`{new}` `{old}-for`" for old, new in retired.items())
    assert check_doc_claims.check_retired_handlers(text, retired) == set()


def test_the_retired_handler_list_is_a_rename_list() -> None:
    """Every entry is a dotted id that became a different one; the list is not empty."""
    retired = check_doc_claims.retired_handler_ids()
    assert retired
    assert all("." in old and old != new for old, new in retired.items())
    assert not set(retired) & set(retired.values())


def test_every_rename_target_is_a_live_handler_or_marked_dropped() -> None:
    """A rename target is a registered handler id, unless it is listed as since dropped.

    The error message points the author at the target; a target that no wheel registers
    (``monitor.start`` and friends) would send them to a handler that does not exist.
    """
    ids, _ = check_doc_claims.known_handlers()
    assert ids, "the handler fixture must be readable for this check"
    unregistered = {
        new for new in check_doc_claims.retired_handler_ids().values() if new not in ids
    }
    assert unregistered == check_doc_claims.DROPPED_HANDLER_IDS, (
        "rename targets that no wheel registers must be listed in DROPPED_HANDLER_IDS, "
        "and a listed id that is registered again must be removed from it"
    )


def test_the_message_does_not_send_the_author_to_a_dropped_handler() -> None:
    """A live target is named as the replacement; a dropped one is reported as dropped."""
    live = check_doc_claims.describe_retired_handler("actions.sleep", "general.sleep")
    assert (
        live == "retired handler id actions.sleep - renamed to general.sleep, with no runtime alias"
    )
    gone = check_doc_claims.describe_retired_handler("connectivity_monitor.start", "monitor.start")
    assert "since been dropped" in gone
    assert "no replacement" in gone


def test_the_old_ids_of_dropped_handlers_are_still_flagged() -> None:
    """A renamed id is a wrong citation whether or not its successor survived."""
    retired = check_doc_claims.retired_handler_ids()
    dropped = check_doc_claims.DROPPED_HANDLER_IDS
    old_ids = {old for old, new in retired.items() if new in dropped}
    assert old_ids == {
        "checks.poll_until",
        "hegemony.git.sync_repo",
        "connectivity_monitor.start",
        "connectivity_monitor.stop",
        "upgrade.preflight",
        "upgrade.stage",
        "upgrade.install",
        "upgrade.verify",
        "upgrade.cleanup",
    }
    text = " ".join(f"`{old}`" for old in sorted(old_ids))
    assert check_doc_claims.check_retired_handlers(text, retired) == old_ids


def test_an_empty_retired_handler_list_is_an_error(monkeypatch) -> None:
    """The check must not pass vacuously when its list is gone."""
    monkeypatch.setattr(check_doc_claims, "RETIRED_HANDLER_IDS", {})
    with pytest.raises(RuntimeError, match="RETIRED_HANDLER_IDS is empty"):
        check_doc_claims.retired_handler_ids()


def test_fences_and_spans_are_both_scanned() -> None:
    """Task mentions inside fenced blocks count like inline code spans."""
    text = "```bash\ntask py:lnt\n```\n"
    assert check_doc_claims.check_task_mentions(text, TASK_TRUTH) == {"py:lnt"}


def test_indented_fences_are_scanned() -> None:
    """List-nested (indented) fenced blocks are code chunks too."""
    text = "1. Run:\n\n   ```bash\n   task py:lnt\n   ```\n"
    assert check_doc_claims.check_task_mentions(text, TASK_TRUTH) == {"py:lnt"}


def test_allowlist_file_is_not_an_env_truth_source() -> None:
    """Tokens listed in docs/.claims-ignore.yaml must not become 'known' vars."""
    import yaml as yaml_module

    allowlist = yaml_module.safe_load(
        (REPO_ROOT / "docs/.claims-ignore.yaml").read_text(encoding="utf-8")
    )
    listed_env_tokens = {
        entry["token"]
        for entry in allowlist.get("ignore") or []
        if str(entry.get("token", "")).startswith("HEGEMONY_")
    }
    known = check_doc_claims.known_env_vars()
    leaked = listed_env_tokens & known
    assert not leaked, (
        f"Allowlisted tokens leaked into the env-var truth set: {sorted(leaked)} - "
        "the allowlist would then whitelist them repo-wide instead of per-file. "
        "(A token both allowlisted and genuinely used in code should have its "
        "allowlist entry removed instead.)"
    )


def test_malformed_allowlist_shapes_are_reported_not_raised(tmp_path) -> None:
    """Scalar roots, scalar 'ignore' values, and scalar list items are problems."""
    cases = {
        "just a string": "top level must be a mapping",
        "ignore: bad": "'ignore' must be a list",
        "ignore:\n  - bad\n": "entry must be a mapping",
    }
    original = check_doc_claims.ALLOWLIST_PATH
    try:
        for text, expected in cases.items():
            bad = tmp_path / "claims-ignore.yaml"
            bad.write_text(text, encoding="utf-8")
            check_doc_claims.ALLOWLIST_PATH = bad
            entries, problems = check_doc_claims.load_allowlist()
            assert entries == {}, f"no entries may load from: {text!r}"
            assert problems and expected in problems[0], f"{text!r} -> {problems}"
    finally:
        check_doc_claims.ALLOWLIST_PATH = original


def test_malformed_handler_fixture_fails_soft(tmp_path, capsys) -> None:
    """A malformed fixture warns and yields empty Tier-2 sets, never a traceback."""
    bad = tmp_path / "fixture.json"
    bad.write_text('{"items": [{"handler_id": 1}]}', encoding="utf-8")
    original = check_doc_claims.FIXTURE_PATH
    check_doc_claims.FIXTURE_PATH = bad
    try:
        ids, namespaces = check_doc_claims.known_handlers()
    finally:
        check_doc_claims.FIXTURE_PATH = original
    assert ids == set() and namespaces == set()
    assert "no usable handler fixture" in capsys.readouterr().out


def test_placeholder_in_prose_is_flagged() -> None:
    """`<word>` in prose is an HTML tag to the renderer, so the text vanishes."""
    text = "The handler appends sh -c <script> to the command."
    assert check_doc_claims.check_unrenderable_markup(text) == {"<script>"}


def test_placeholder_inside_code_is_not_flagged() -> None:
    """Code spans and fences render verbatim, so placeholders are safe there."""
    cases = [
        "The handler appends `sh -c <script>` to the command.",
        "Run it:\n\n```sh\ndocker exec <dind> sh -c 'docker ps'\n```\n",
        "Namespaced `` `task <name>` `` mentions must exist.",
        "Use `docker exec <dind> sh -c\n'docker ps -aq'` to list them.",
        "See <https://example.com/docs> for details.",
        "<!-- claims-ignore: <script> an example -->\n",
    ]
    for text in cases:
        assert check_doc_claims.check_unrenderable_markup(text) == set(), text


def test_vue_interpolation_in_prose_is_flagged() -> None:
    """The documentation site is Vue-based, so `{{ }}` in prose breaks it."""
    assert check_doc_claims.check_unrenderable_markup("Use {{ x }} for inputs.") == {"{{"}
    assert check_doc_claims.check_unrenderable_markup("Use `{{ x }}` for inputs.") == set()


def test_a_stray_backtick_does_not_invert_later_paragraphs() -> None:
    """One unpaired backtick must not turn every later code span into prose.

    A document-wide code-span match re-pairs delimiters after a stray
    backtick, so real code spans start reading as prose and real prose as
    code. Scoping matches to paragraphs bounds the damage the way CommonMark
    does - a code span cannot contain a blank line.
    """
    text = "An unbalanced ` backtick.\n\nThe trailer `Docs-Not-Needed: <reason>` is fine.\n"
    assert check_doc_claims.check_unrenderable_markup(text) == set()


def test_prose_extraction_preserves_line_numbers() -> None:
    """Removed code is blanked, not deleted, so reports can cite line numbers."""
    text = "one\n\n```py\nx = 1\n```\n\nfour `code` five\n"
    assert len(check_doc_claims.prose_outside_code(text).split("\n")) == len(text.split("\n"))
