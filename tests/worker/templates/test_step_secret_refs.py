# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Secret fields a handler resolves itself, with the step's own values.

Pins the contract of :mod:`apps.worker.step_secret_refs`: a reference that
names no step value resolves as it always did; one that does is rendered
once with the step's names, every step value is checked as part of one path
segment, the backend and the run's own organization come from the written
text, and a resolved value is returned as data, never rendered or resolved
again.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import threading
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from jinja2 import StrictUndefined

from apps.worker import step_secret_refs, template_resolver
from apps.worker.secret_registry import (
    bind_step_secrets,
    current_step_secrets,
    install_resolver_observer,
    register_step_secrets,
    reset_step_secrets,
)
from apps.worker.step_handlers.services import WorkerHandlerServices
from apps.worker.step_secret_refs import (
    PATH_PART_MAX_CHARS,
    SecretReferenceError,
    StepSecretScope,
    bind_step_secret_scope,
    check_and_rewrite,
    check_path_part,
    current_step_secret_scope,
    own_namespace_prefix,
    reset_step_secret_scope,
    uses_step_values,
)
from apps.worker.template_resolver import (
    reset_run_org_context,
    resolve_step_secret_ref,
    resolve_step_templates,
    resolve_template_ref,
    set_run_org_context,
)
from packages.core.templates import (
    SecretLookupError,
    create_jinja_env,
    parse_secret_uri,
    set_secret_observer,
)
from packages.core.tenancy import DEFAULT_ORG_ID

KEY_REF = (
    "{{ secret('vault://orgs/acme/secrets/tls/certs/' ~ inputs.cert_name ~ '-current/key_b64') }}"
)
#: Long enough to clear the redaction floor.
KEY_VALUE = "LS0tLS1CRUdJTiBQUklWQVRFIEtFWS0tLS0tCk1JSUV2Z0lCQURBTkJn"
#: A secret used to select another secret (an input rendered from secret()).
SELECTOR = "DUMMY-SECRET-SELECTOR-123456789"


class _Backend:
    """A KV backend keyed by path; records every read."""

    def __init__(self, data: dict[str, dict[str, str]], delay: float = 0.0) -> None:
        self.data = data
        self.delay = delay
        self.reads: list[str] = []
        self._lock = threading.Lock()

    def read(self, path: str) -> dict[str, str] | None:
        if self.delay:
            time.sleep(self.delay)
        with self._lock:
            self.reads.append(path)
        return self.data.get(path)


def _store() -> dict[str, dict[str, str]]:
    return {
        "orgs/acme/secrets/tls/certs/web-current": {"key_b64": KEY_VALUE},
        "orgs/acme/secrets/tls/certs/db-current": {"key_b64": "db-" + KEY_VALUE},
        "orgs/acme/secrets/tls/certs/tricky-current": {
            "key_b64": "{{ inputs.cert_name }} {% raw %} vault://orgs/acme/secrets/x/y"
        },
        "orgs/acme/secrets/nested/path-web": {"key": "reached-through-a-variable-0123"},
        "orgs/acme/secrets/selector": {"name": SELECTOR},
        "orgs/shared/secrets/ca/root": {"pem": "shared-ca-pem-value-0123456789"},
        "secret/legacy/ca": {"pem": "legacy-ca-pem-value-0123456789"},
        # What a missing value would select once a filter turned it into text.
        "orgs/acme/secrets/Undefined": {"key": "selected-by-a-missing-value-0123"},
        "orgs/acme/secrets/0": {"key": "selected-by-a-missing-value-4567"},
    }


@pytest.fixture(autouse=True)
def _clean_caches():
    template_resolver.clear_resolver_cache()
    yield
    template_resolver.clear_resolver_cache()


@pytest.fixture
def backend(monkeypatch) -> _Backend:
    store = _Backend(_store())

    async def _fake_backends():
        return {"vault": store}

    async def _fake_vars(org_id):
        return {
            "TLS_PREFIX": "vault://orgs/acme/secrets/tls",
            "SHORT_PREFIX": "vault://orgs/",
            "NESTED_PREFIX": "{{ vars.TLS_PREFIX }}/certs",
            # Templated variables: rendered without step names or secret()
            # when they are part of a path built from step values.
            "DYNAMIC_PART": "{{ inputs.cert_name }}",
            "SECRET_PART": "{{ secret('vault://orgs/acme/secrets/tls/certs/web-current/key_b64') }}",
        }

    monkeypatch.setattr(template_resolver, "_get_secret_backends", _fake_backends)
    monkeypatch.setattr(template_resolver, "_fetch_variables_from_api", _fake_vars)
    return store


@contextlib.asynccontextmanager
async def _step(
    inputs: dict[str, Any] | None = None,
    *,
    org_slug: str = "acme",
    shared_org_slug: str | None = "shared",
    org_id: str = "org-a",
    **render_kwargs: Any,
):
    """Render a step's settings as the activity does, and bind its scope."""
    org_token = set_run_org_context(org_id, org_slug, shared_org_slug)
    secrets_token = bind_step_secrets()
    scope = StepSecretScope()
    await resolve_step_templates(
        {},
        {},
        run_id="run-1",
        step_id="step-1",
        org_id=org_id,
        org_slug=org_slug,
        resolved_inputs=inputs if inputs is not None else {"cert_name": "web"},
        secret_scope=scope,
        **render_kwargs,
    )
    scope_token = bind_step_secret_scope(scope)
    try:
        yield scope
    finally:
        reset_step_secret_scope(scope_token)
        reset_step_secrets(secrets_token)
        reset_run_org_context(org_token)


# --- The written form --------------------------------------------------------


def _check(template: str) -> None:
    check_and_rewrite(create_jinja_env(), template)


class TestUsesStepValues:
    @pytest.mark.parametrize(
        "template",
        [
            "{{ secret('vault://orgs/acme/secrets/db/password') }}",
            "{{ vars.TOKEN }}",
            "Bearer {{ secret('vault://orgs/acme/secrets/api/token') }}",
            "{{ secret('vault://orgs/acme/' ~ vars.FOLDER ~ '/key') }}",
        ],
    )
    def test_references_without_step_values(self, template):
        assert uses_step_values(template) is False

    @pytest.mark.parametrize(
        "template",
        [
            KEY_REF,
            "{{ secret('vault://orgs/acme/x/' ~ loop.item.name ~ '/k') }}",
            "vault://orgs/acme/secrets/{{ inputs.cert_name }}/key",
            "{{ secret('vault://orgs/acme/x/' ~ run_id ~ '/k') }}",
        ],
    )
    def test_references_with_step_values(self, template):
        assert uses_step_values(template) is True


class TestAcceptedForms:
    @pytest.mark.parametrize(
        "template",
        [
            KEY_REF,
            "{{ secret(vars.TLS_PREFIX ~ '/certs/' ~ inputs.cert_name ~ '-current/key_b64') }}",
            "{{ secret('vault://orgs/acme/x/' ~ (inputs.cert_name | lower) ~ '/k') }}",
            "{{ secret('vault://orgs/acme/x/' ~ inputs['cert_name'] ~ '/k') }}",
            "{{ secret('vault://orgs/acme/x/' ~ targets.web[0].name ~ '/k') }}",
            "{{ secret('vault://orgs/acme/x/' ~ steps.fetch.output.name ~ '/k') | trim }}",
            "{{ secret('vault://orgs/acme/x/' ~ inputs.a ~ '-' ~ inputs.b ~ '/k') }}",
            "Bearer {{ secret('vault://orgs/acme/x/' ~ run.vars.token_name ~ '/k') }}",
            "{{ secret('vault://orgs/acme/fixed/k') }}{{ secret('vault://orgs/acme/x/' ~ loop.item ~ '/k') }}",
        ],
    )
    def test_accepted(self, template):
        _check(template)


class TestRefusedForms:
    @pytest.mark.parametrize(
        ("template", "message"),
        [
            (
                "vault://orgs/acme/secrets/tls/certs/{{ inputs.cert_name }}-current/key_b64",
                "cannot have {{ }} inside its text",
            ),
            ("{{ inputs.cert_name }}", "is used outside secret()"),
            (
                "{{ inputs.cert_name ~ secret('vault://orgs/acme/x/k') }}",
                "is used outside secret()",
            ),
            (
                "{% if true %}{{ secret('vault://orgs/acme/' ~ inputs.cert_name ~ '/k') }}{% endif %}",
                "takes no {% %} statements",
            ),
            (
                "{% set p = inputs.cert_name %}{{ secret('vault://orgs/acme/' ~ p ~ '/k') }}",
                "takes no {% %} statements",
            ),
            ("{{ secret('vault://orgs/acme/' + inputs.cert_name + '/k') }}", "with ~, not +"),
            (
                "{{ secret('vault://orgs/acme/' ~ secret('vault://orgs/acme/a/b') ~ '/k') }}",
                "cannot build a secret path",
            ),
            (
                "{{ secret('vault://orgs/acme/' ~ env('HOME') ~ inputs.x ~ '/k') }}",
                "cannot build a secret path",
            ),
            (
                "{{ secret('vault://orgs/acme/' ~ inputs[inputs.which] ~ '/k') }}",
                "cannot build a secret path",
            ),
            (
                "{{ secret('vault://orgs/acme/' ~ (inputs.x if inputs.y else 'a') ~ '/k') }}",
                "cannot build a secret path",
            ),
            (
                "{{ secret('vault://orgs/acme/' ~ (inputs.x | replace('a', inputs.y)) ~ '/k') }}",
                "cannot build a secret path",
            ),
            (
                "{{ secret('vault://orgs/acme/' ~ (inputs.x | default('web')) ~ '/k') }}",
                "inputs.x cannot have a fallback (default)",
            ),
            (
                "{{ secret('vault://orgs/acme/' ~ (inputs.x | lower | d('web')) ~ '/k') }}",
                "cannot have a fallback (d)",
            ),
            (
                "{{ secret('vault://orgs/acme/' ~ inputs.x ~ '/k', 'extra') }}",
                "exactly one reference",
            ),
            ("{{ lipsum() ~ secret('vault://orgs/acme/' ~ inputs.x ~ '/k') }}", "outside secret()"),
            (
                "{{ __hegemony_secret_from_parts__('vault://orgs/acme/', inputs.x) }}",
                "outside secret()",
            ),
        ],
    )
    def test_refused(self, template, message):
        with pytest.raises(SecretReferenceError, match=re.escape(message)):
            _check(template)


class TestPathPart:
    @pytest.mark.parametrize("value", ["web", "web-01", "db_main", "a.b", "_x", "9lives", 42])
    def test_valid(self, value):
        assert check_path_part(value, "inputs.x") == str(value)

    @pytest.mark.parametrize(
        ("value", "reason"),
        [
            ("", "it is empty"),
            ("x" * (PATH_PART_MAX_CHARS + 1), "longer than"),
            ("a/b", "only letters"),
            ("..", "only letters"),
            (".hidden", "only letters"),
            ("-dash", "only letters"),
            ("web 01", "only letters"),
            ("web\n", "only letters"),
            ("wéb", "only letters"),
            ("{{x}}", "only letters"),
            (True, "not text or a number"),
            (None, "not text or a number"),
            (["a"], "not text or a number"),
            ({"a": 1}, "not text or a number"),
        ],
    )
    def test_refused_without_echoing_the_value(self, value, reason):
        with pytest.raises(SecretReferenceError, match=reason) as excinfo:
            check_path_part(value, "inputs.cert_name")
        assert "inputs.cert_name" in str(excinfo.value)
        if isinstance(value, str) and value:
            assert value not in str(excinfo.value)

    def test_undefined(self):
        with pytest.raises(SecretReferenceError, match="not defined for this step"):
            check_path_part(StrictUndefined(name="cert_name"), "inputs.cert_name")

    def test_length_limit_is_inclusive(self):
        assert check_path_part("x" * PATH_PART_MAX_CHARS, "inputs.x")


class TestOwnNamespacePrefix:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("vault://orgs/acme/", True),
            ("vault://orgs/acme/secrets/tls/", True),
            ("vault://orgs/acmecorp/", False),
            ("vault://orgs/acme", False),
            ("vault://orgs/", False),
            ("vault://orgs/shared/", False),
            ("vault://secret/legacy/", False),
            ("vault://Orgs/acme/", False),
            ("orgs/acme/", False),
            ("", False),
        ],
    )
    def test_prefix(self, text, expected):
        assert own_namespace_prefix(text, "acme") is expected

    def test_unknown_org_has_no_namespace(self):
        assert own_namespace_prefix("vault://orgs/acme/", None) is False


def test_secret_refuses_template_syntax_inside_a_reference():
    with pytest.raises(ValueError, match="template syntax inside a reference is not rendered"):
        parse_secret_uri("vault://orgs/acme/secrets/{{ inputs.x }}/key")


# --- Resolving -----------------------------------------------------------------


class TestResolving:
    async def test_a_step_value_selects_the_secret(self, backend):
        async with _step({"cert_name": "web"}):
            value = await resolve_step_secret_ref(KEY_REF, source="test.secrets")
        assert value == KEY_VALUE
        assert backend.reads == ["orgs/acme/secrets/tls/certs/web-current"]

    async def test_values_from_every_step_namespace(self, backend):
        async with _step(
            {"cert_name": "nope"},
            loop_frames=[{"loop_id": "certs", "index": 0, "item": {"name": "db"}}],
            run_vars={"which": "web"},
            step_outputs={"fetch": {"output": {"name": "web"}}},
        ):
            from_loop = await resolve_step_secret_ref(
                "{{ secret('vault://orgs/acme/secrets/tls/certs/' ~ loop.item.name ~ '-current/key_b64') }}",
                source="test",
            )
            from_run = await resolve_step_secret_ref(
                "{{ secret(vars.TLS_PREFIX ~ '/certs/' ~ run.vars.which ~ '-current/key_b64') }}",
                source="test",
            )
            from_steps = await resolve_step_secret_ref(
                "{{ secret('vault://orgs/acme/secrets/tls/certs/' ~ steps.fetch.output.name ~ '-current/key_b64') }}",
                source="test",
            )
        assert from_loop == "db-" + KEY_VALUE
        assert from_run == KEY_VALUE
        assert from_steps == KEY_VALUE

    async def test_filters_apply_to_a_value_that_exists(self, backend):
        async with _step({"cert_name": " WEB "}):
            value = await resolve_step_secret_ref(
                "{{ secret('vault://orgs/acme/secrets/tls/certs/' ~ (inputs.cert_name | trim | lower) ~ '-current/key_b64') }}",
                source="test",
            )
        assert value == KEY_VALUE

    async def test_a_reference_without_step_values_resolves_as_before(self, backend):
        static = "{{ secret('vault://orgs/acme/secrets/tls/certs/web-current/key_b64') }}"
        async with _step():
            assert await resolve_step_secret_ref(static, source="test") == KEY_VALUE
            # The shared organization stays reachable when written out.
            assert (
                await resolve_step_secret_ref(
                    "{{ secret('vault://orgs/shared/secrets/ca/root/pem') }}", source="test"
                )
                == "shared-ca-pem-value-0123456789"
            )
        # And outside a step, as before.
        token = set_run_org_context("org-a", "acme")
        try:
            assert await resolve_step_secret_ref(static, source="test") == KEY_VALUE
        finally:
            reset_run_org_context(token)

    async def test_a_path_outside_orgs_resolves_in_the_default_organization_only(self, backend):
        """Such paths belong to the default organization, also when written out."""
        legacy = "{{ secret('vault://secret/legacy/ca/pem') }}"
        async with _step(org_id=DEFAULT_ORG_ID, org_slug="default"):
            value = await resolve_step_secret_ref(legacy, source="test")
        assert value == "legacy-ca-pem-value-0123456789"
        assert backend.reads == ["secret/legacy/ca"]

        # Elsewhere the reference fails as any unreadable one does: no value,
        # and the backend is never asked.
        backend.reads.clear()
        async with _step():
            assert await resolve_step_secret_ref(legacy, source="test") is None
        assert backend.reads == []

    async def test_literals_and_none_pass_through(self, backend):
        async with _step():
            assert await resolve_step_secret_ref(None, source="test") is None
            assert await resolve_step_secret_ref("plain text", source="test") == "plain text"
        assert backend.reads == []

    async def test_a_resolved_value_is_data(self, backend):
        """Text in a value that looks like a template or a reference is returned as it is."""
        async with _step({"cert_name": "tricky"}):
            value = await resolve_step_secret_ref(KEY_REF, source="test")
        assert value == "{{ inputs.cert_name }} {% raw %} vault://orgs/acme/secrets/x/y"
        assert backend.reads == ["orgs/acme/secrets/tls/certs/tricky-current"]

    async def test_each_reference_is_read_once(self, backend):
        async with _step():
            await resolve_step_secret_ref(KEY_REF, source="test")
        assert len(backend.reads) == 1

    async def test_resolved_values_join_the_step_redaction_registry(self, backend):
        install_resolver_observer()
        try:
            async with _step():
                await resolve_step_secret_ref(KEY_REF, source="test")
                assert current_step_secrets() == {KEY_VALUE}
        finally:
            set_secret_observer(None)

    async def test_through_the_handler_services(self, backend):
        async with _step():
            value = await WorkerHandlerServices().resolve_secret_ref(KEY_REF, source="test")
        assert value == KEY_VALUE


def _backend_error(error: type[Exception]) -> Exception:
    """A backend client error whose message quotes something it was sent."""
    if error is UnicodeDecodeError:
        return UnicodeDecodeError("utf-8", b"s.abcdef\xff", 8, 9, "token s.abcdef")
    return error("token s.abcdef leaked in a client message")


class TestRefusals:
    """Each refusal happens before any backend read and names no value."""

    @pytest.mark.parametrize(
        ("inputs", "template", "message"),
        [
            pytest.param(
                {}, KEY_REF, "inputs.cert_name is not defined for this step", id="missing-input"
            ),
            pytest.param(
                {"cert_name": "../db"}, KEY_REF, "cannot be part of a secret path", id="traversal"
            ),
            pytest.param(
                {"cert_name": "web/../db"}, KEY_REF, "cannot be part of a secret path", id="slash"
            ),
            pytest.param(
                {},
                "{{ secret('vault://orgs/acme/secrets/' ~ (inputs.missing | pprint) ~ '/key') }}",
                "inputs.missing is not defined for this step",
                id="missing-input-through-pprint",
            ),
            pytest.param(
                {},
                "{{ secret('vault://orgs/acme/secrets/' ~ (inputs.missing | items | list | length) ~ '/key') }}",
                "inputs.missing is not defined for this step",
                id="missing-input-through-length",
            ),
            pytest.param(
                {"names": []},
                "{{ secret('vault://orgs/acme/secrets/' ~ (inputs.names | first | pprint) ~ '/key') }}",
                "inputs.names | first is not defined for this step",
                id="missing-first-item-through-pprint",
            ),
            pytest.param(
                {"cert": {"name": "web"}},
                "{{ secret('vault://orgs/acme/secrets/' ~ (inputs.cert | attr('missing') | pprint) ~ '/key') }}",
                "inputs.cert | attr is not defined for this step",
                id="missing-attribute-through-pprint",
            ),
            pytest.param(
                {"cert_name": "web"},
                "{{ secret('vault://orgs/acme/secrets/' ~ (inputs.cert_name | trim) ~ (vars.MISSING | pprint) ~ '/key') }}",
                # The variable lookup itself fails, before any filter runs.
                "the reference names a value this step does not have",
                id="missing-variable-through-pprint",
            ),
            pytest.param({"cert_name": ""}, KEY_REF, "it is empty", id="empty"),
            pytest.param({"cert_name": ["web"]}, KEY_REF, "not text or a number", id="list"),
            pytest.param(
                {"cert_name": "web"},
                "{{ secret('vault://orgs/other/secrets/tls/certs/' ~ inputs.cert_name ~ '-current/key_b64') }}",
                "this run's organization",
                id="other-org",
            ),
            pytest.param(
                {"cert_name": "web"},
                "{{ secret('vault://orgs/shared/secrets/' ~ inputs.cert_name ~ '/pem') }}",
                "this run's organization",
                id="shared-org",
            ),
            pytest.param(
                {"cert_name": "web"},
                "{{ secret('vault://secret/legacy/' ~ inputs.cert_name ~ '/pem') }}",
                "this run's organization",
                id="legacy-path",
            ),
            pytest.param(
                {"cert_name": "web"},
                "{{ secret('vault://orgs/acme/../other/' ~ inputs.cert_name ~ '-current/key_b64') }}",
                "the secret could not be resolved; the worker log has the detail",
                id="traversal-in-text",
            ),
            pytest.param(
                {"org": "acme", "cert_name": "web"},
                "{{ secret('vault://orgs/' ~ inputs.org ~ '/secrets/tls/certs/' ~ inputs.cert_name ~ '-current/key_b64') }}",
                "before the first step value",
                id="org-from-input",
            ),
            pytest.param(
                {"org": "acme"},
                "{{ secret(vars.SHORT_PREFIX ~ inputs.org ~ '/secrets/tls/certs/web-current/key_b64') }}",
                "before the first step value",
                id="org-after-vars-prefix",
            ),
            pytest.param(
                {"scheme": "vault"},
                "{{ secret(inputs.scheme ~ '://orgs/acme/secrets/tls/certs/web-current/key_b64') }}",
                "before the first step value",
                id="backend-from-input",
            ),
            pytest.param(
                {"cert_name": "web"},
                "vault://orgs/acme/secrets/tls/certs/{{ inputs.cert_name }}-current/key_b64",
                "cannot have {{ }} inside its text",
                id="templated-bare-reference",
            ),
            pytest.param(
                {"cert_name": "nothere"},
                KEY_REF,
                "the secret could not be resolved; the worker log has the detail",
                id="not-found",
            ),
        ],
    )
    async def test_refused(self, backend, inputs, template, message):
        async with _step(inputs):
            with pytest.raises(SecretReferenceError) as excinfo:
                await resolve_step_secret_ref(template, source="test.secrets")
        error = str(excinfo.value)
        assert error.startswith("test.secrets: ")
        assert message in error
        assert KEY_VALUE not in error
        # Like other resolution failures, the step's error quotes no backend path.
        assert "secrets/tls/certs" not in error
        if inputs.get("cert_name") != "nothere":
            assert backend.reads == []

    async def test_the_worker_log_has_the_detail(self, backend, caplog):
        async with _step({"cert_name": "nothere"}):
            with caplog.at_level("WARNING", logger="apps.worker.template_resolver"):
                with pytest.raises(SecretReferenceError):
                    await resolve_step_secret_ref(KEY_REF, source="test.secrets")
        # The path is logged as written: step values by name, not by value.
        assert any(
            "Secret not found at path 'orgs/acme/secrets/tls/certs/{inputs.cert_name}-current'"
            in record.getMessage()
            for record in caplog.records
        )
        assert not any("nothere" in record.getMessage() for record in caplog.records)

    @pytest.mark.parametrize(
        ("part", "logged", "written"),
        [
            pytest.param("inputs.cert_name", SELECTOR, "{inputs.cert_name}", id="secret"),
            pytest.param(
                "(inputs.cert_name | lower)",
                SELECTOR.lower(),
                "{inputs.cert_name | lower}",
                id="derived-from-a-secret",
            ),
        ],
    )
    async def test_a_secret_selector_stays_out_of_the_log(
        self, backend, caplog, part, logged, written
    ):
        """A step value rendered from secret() never reaches the log, even transformed."""
        install_resolver_observer()
        try:
            async with _step({"cert_name": SELECTOR}):
                # The input was rendered from a secret, so the step knows it.
                await resolve_template_ref(
                    "{{ secret('vault://orgs/acme/secrets/selector/name') }}"
                )
                assert SELECTOR in (current_step_secrets() or set())
                with caplog.at_level("DEBUG"):
                    with pytest.raises(SecretReferenceError):
                        await resolve_step_secret_ref(
                            "{{ secret('vault://orgs/acme/secrets/tls/certs/' ~ "
                            + part
                            + " ~ '-current/key_b64') }}",
                            source="test",
                        )
        finally:
            set_secret_observer(None)
        messages = [record.getMessage() for record in caplog.records]
        assert not any(logged in message for message in messages)
        assert any(
            f"orgs/acme/secrets/tls/certs/{written}-current" in message for message in messages
        )

    async def test_the_steps_known_secrets_are_redacted_from_the_log(
        self, backend, monkeypatch, caplog
    ):
        """Whatever a lookup error names, the step's known secrets are redacted."""

        def _failing_render(*_args):
            raise SecretLookupError(f"Secret not found at path 'orgs/acme/secrets/{SELECTOR}'")

        monkeypatch.setattr(step_secret_refs, "render_step_secret_ref", _failing_render)
        async with _step():
            register_step_secrets(SELECTOR)
            with caplog.at_level("WARNING", logger="apps.worker.template_resolver"):
                with pytest.raises(SecretReferenceError):
                    await resolve_step_secret_ref(KEY_REF, source="test")
        messages = [record.getMessage() for record in caplog.records]
        assert not any(SELECTOR in message for message in messages)
        assert any("orgs/acme/secrets/[redacted]" in message for message in messages)

    async def test_an_empty_scope_resolves_nothing(self, backend):
        """A scope with no names (rendering never filled it) refuses step values."""
        token = set_run_org_context("org-a", "acme")
        scope_token = bind_step_secret_scope(StepSecretScope())
        try:
            with pytest.raises(SecretReferenceError, match="names a value this step does not have"):
                await resolve_step_secret_ref(KEY_REF, source="test")
        finally:
            reset_step_secret_scope(scope_token)
            reset_run_org_context(token)
        assert backend.reads == []

    async def test_an_unknown_org_resolves_nothing(self, backend):
        token = set_run_org_context(None, None)
        scope_token = bind_step_secret_scope(StepSecretScope({"inputs": {"cert_name": "web"}}))
        try:
            with pytest.raises(SecretReferenceError, match="orgs/<org>/"):
                await resolve_step_secret_ref(KEY_REF, source="test")
        finally:
            reset_step_secret_scope(scope_token)
            reset_run_org_context(token)
        assert backend.reads == []

    @pytest.mark.parametrize("error", [RuntimeError, ValueError, UnicodeDecodeError])
    async def test_a_backend_error_is_reported_by_type(self, monkeypatch, error):
        class _Broken:
            def read(self, path):
                raise _backend_error(error)

        async def _fake_backends():
            return {"vault": _Broken()}

        async def _fake_vars(org_id):
            return {}

        monkeypatch.setattr(template_resolver, "_get_secret_backends", _fake_backends)
        monkeypatch.setattr(template_resolver, "_fetch_variables_from_api", _fake_vars)
        async with _step():
            with pytest.raises(SecretReferenceError) as excinfo:
                await resolve_step_secret_ref(KEY_REF, source="test")
        assert f"({error.__name__})" in str(excinfo.value)
        assert "s.abcdef" not in str(excinfo.value)
        assert excinfo.value.__cause__ is None

    @pytest.mark.parametrize("error", [RuntimeError, ValueError, UnicodeDecodeError])
    async def test_a_backend_error_message_stays_out_of_the_log(self, monkeypatch, caplog, error):
        class _Broken:
            def read(self, path):
                raise _backend_error(error)

        async def _fake_backends():
            return {"vault": _Broken()}

        async def _fake_vars(org_id):
            return {}

        monkeypatch.setattr(template_resolver, "_get_secret_backends", _fake_backends)
        monkeypatch.setattr(template_resolver, "_fetch_variables_from_api", _fake_vars)
        async with _step():
            with caplog.at_level("WARNING", logger="apps.worker.template_resolver"):
                with pytest.raises(SecretReferenceError):
                    await resolve_step_secret_ref(KEY_REF, source="test")
        assert not any("s.abcdef" in record.getMessage() for record in caplog.records)


class TestTemplatedVariables:
    """A variable in a path built from step values renders without step names or secret()."""

    async def test_a_variable_cannot_carry_an_unchecked_step_value(self, backend):
        template = (
            "{{ secret('vault://orgs/acme/secrets/' ~ vars.DYNAMIC_PART ~ '-' ~ "
            "inputs.suffix ~ '/key') }}"
        )
        async with _step({"cert_name": "nested/path", "suffix": "web"}):
            with pytest.raises(SecretReferenceError, match="names a value this step does not have"):
                await resolve_step_secret_ref(template, source="test")
        # orgs/acme/secrets/nested/path-web exists, and is never read.
        assert backend.reads == []

    async def test_a_variable_cannot_call_secret(self, backend):
        template = "{{ secret(vars.SECRET_PART ~ '/' ~ inputs.cert_name ~ '/k') }}"
        async with _step():
            with pytest.raises(SecretReferenceError, match="cannot call secret()"):
                await resolve_step_secret_ref(template, source="test")
        assert backend.reads == []

    async def test_a_variable_built_from_variables_still_works(self, backend):
        template = "{{ secret(vars.NESTED_PREFIX ~ '/' ~ inputs.cert_name ~ '-current/key_b64') }}"
        async with _step():
            assert await resolve_step_secret_ref(template, source="test") == KEY_VALUE

    async def test_references_without_step_values_keep_templated_variables(self, backend):
        """Unchanged: a fixed reference still renders variables as it always did."""
        async with _step():
            assert await resolve_step_secret_ref("{{ vars.SECRET_PART }}", source="test") == (
                KEY_VALUE
            )


class TestConcurrentSteps:
    async def test_concurrent_steps_resolve_with_their_own_values(self, monkeypatch):
        store = _Backend(_store(), delay=0.05)

        async def _fake_backends():
            return {"vault": store}

        async def _fake_vars(org_id):
            return {}

        monkeypatch.setattr(template_resolver, "_get_secret_backends", _fake_backends)
        monkeypatch.setattr(template_resolver, "_fetch_variables_from_api", _fake_vars)
        install_resolver_observer()
        started = asyncio.Event()
        seen: dict[str, Any] = {}

        async def _run(cert: str) -> None:
            async with _step({"cert_name": cert}):
                started.set()
                await asyncio.sleep(0)
                values = await asyncio.gather(
                    *(resolve_step_secret_ref(KEY_REF, source="test") for _ in range(3))
                )
                seen[cert] = (values, set(current_step_secrets() or ()))
                assert current_step_secret_scope() is not None

        try:
            await asyncio.gather(_run("web"), _run("db"), _run("web"), _run("db"))
        finally:
            set_secret_observer(None)
        assert seen["web"] == ([KEY_VALUE] * 3, {KEY_VALUE})
        assert seen["db"] == (["db-" + KEY_VALUE] * 3, {"db-" + KEY_VALUE})
        assert current_step_secret_scope() is None


# --- The step activity -----------------------------------------------------------


class _RawSecretHandler:
    """Keeps ``secrets`` raw and resolves it through the host, like container.run."""

    raw_config_keys = frozenset({"secrets"})
    template_errors = None

    def __init__(self) -> None:
        self.resolved: dict[str, str | None] = {}
        self.raw_seen: dict[str, Any] = {}

    async def execute(self, ctx):
        from hegemony_step_sdk import HandlerResult

        self.raw_seen = dict(ctx.config["secrets"])
        for name, raw in ctx.config["secrets"].items():
            self.resolved[name] = await ctx.services.resolve_secret_ref(raw, source="fake.secrets")
        return HandlerResult(success=True, summary="ok", output={"names": sorted(self.resolved)})


async def _execute(handler: Any, step_input: Any):
    from apps.worker.flow_activities import execute_step

    fake_activity = MagicMock()
    fake_activity.info.return_value = MagicMock(attempt=1)
    with (
        patch("apps.worker.flow_activities._stamp_step_worker_id", new=AsyncMock()),
        patch(
            "apps.worker.flow_activities.step_handler_registry.build_handler",
            return_value=handler,
        ),
        patch(
            "apps.worker.flow_activities._emit_step_egress_report",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "apps.worker.flow_activities._emit_worker_egress_report",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "apps.worker.flow_activities._read_step_egress_baseline",
            new=AsyncMock(return_value={}),
        ),
        patch("apps.worker.flow_activities._save_egress_artifacts", new=AsyncMock()),
        patch("apps.worker.flow_activities.activity", fake_activity),
        patch(
            "apps.worker.flow_activities.bind_log_context",
            return_value=contextlib.nullcontext(),
        ),
        patch(
            "apps.worker.flow_activities.tracer.start_as_current_span",
            return_value=contextlib.nullcontext(MagicMock()),
        ),
    ):
        return await execute_step(step_input)


def _step_input(secrets: dict[str, str], inputs: dict[str, Any]) -> Any:
    from apps.worker.flow_activities import StepInput

    return StepInput(
        run_id="run-1",
        flow_id="flow-1",
        step_run_id="step-run-1",
        step_id="deploy",
        name="Deploy",
        handler="fake.raw_secrets",
        config={"secrets": secrets},
        params={},
        timeout_seconds=300,
        target_devices_by_role={},
        org_id="org-a",
        org_slug="acme",
        resolved_inputs=inputs,
    )


class TestStepActivity:
    async def test_the_handler_resolves_with_the_steps_inputs(self, backend):
        install_resolver_observer()
        handler = _RawSecretHandler()
        try:
            result = await _execute(
                handler, _step_input({"tls_key_b64": KEY_REF}, {"cert_name": "web"})
            )
        finally:
            set_secret_observer(None)
        assert result.success is True, result.error
        # The field reached the handler as written, and resolved once, with this step's input.
        assert handler.raw_seen == {"tls_key_b64": KEY_REF}
        assert handler.resolved == {"tls_key_b64": KEY_VALUE}
        assert backend.reads == ["orgs/acme/secrets/tls/certs/web-current"]
        assert current_step_secret_scope() is None

    async def test_a_backend_value_error_reaches_neither_the_step_nor_the_log(
        self, monkeypatch, caplog
    ):
        token = "DUMMY-BACKEND-TOKEN-123456789"

        class _Broken:
            def read(self, path):
                raise ValueError(f"backend credential {token}")

        async def _fake_backends():
            return {"vault": _Broken()}

        async def _fake_vars(org_id):
            return {}

        monkeypatch.setattr(template_resolver, "_get_secret_backends", _fake_backends)
        monkeypatch.setattr(template_resolver, "_fetch_variables_from_api", _fake_vars)
        with caplog.at_level("DEBUG"):
            result = await _execute(
                _RawSecretHandler(), _step_input({"tls_key_b64": KEY_REF}, {"cert_name": "web"})
            )
        assert result.success is False
        assert "the secret backend failed (ValueError)" in (result.error or "")
        assert token not in (result.error or "") + (result.summary or "")
        assert not any(token in record.getMessage() for record in caplog.records)

    async def test_a_refused_reference_fails_the_step_with_its_reason(self, backend):
        handler = _RawSecretHandler()
        result = await _execute(
            handler, _step_input({"tls_key_b64": KEY_REF}, {"cert_name": "../db"})
        )
        assert result.success is False
        assert "inputs.cert_name cannot be part of a secret path" in (result.error or "")
        assert backend.reads == []


# --- The handlers that keep secret fields raw ---------------------------------------


class _Ctx:
    """The slice of HandlerContext the handlers' secret helpers use."""

    def __init__(self) -> None:
        self.services = WorkerHandlerServices()

    def require_services(self) -> WorkerHandlerServices:
        return self.services


def _container_resolver(module: str):
    def _resolve(services_ctx: _Ctx, raw: str):
        mod = pytest.importorskip(module)
        return mod.resolve_secret_values(services_ctx, {"value": raw}, source=f"{module}.secrets")

    return _resolve


async def _resolved(helper: str, raw: str) -> str:
    ctx = _Ctx()
    if helper in {
        "hegemony_steps_container.run",
        "hegemony_steps_container.build",
        "hegemony_steps_ansible.playbook",
        "hegemony_steps_tf.plan",
        "hegemony_steps_tf.common",
    }:
        return (await _container_resolver(helper)(ctx, raw))["value"]
    if helper == "hegemony_steps_http.security":
        mod = pytest.importorskip(helper)
        return await mod.resolve_secret_text(ctx.services, raw, field="auth_secret", source="http")
    if helper == "hegemony_steps_probe.tls_check":
        mod = pytest.importorskip(helper)
        if not hasattr(mod, "resolve_ca_bundle"):
            pytest.skip("probe.tls is not in the pinned step-plugins release")
        return await mod.resolve_ca_bundle(ctx, raw)
    if helper == "hegemony_steps_secret.values":
        mod = pytest.importorskip(helper)
        return (await mod.resolve_values(ctx.services, {"value": raw}, source="secret.write"))[
            "value"
        ]
    raise AssertionError(helper)


HANDLER_HELPERS = [
    # container.run, container.build, ansible.playbook (secrets, group_secrets,
    # vault ids), tf.plan and tf.apply share container.run's helper.
    "hegemony_steps_container.run",
    "hegemony_steps_container.build",
    "hegemony_steps_ansible.playbook",
    "hegemony_steps_tf.plan",
    "hegemony_steps_tf.common",
    # Handlers with their own secret fields (installed with the platform since 0.31).
    "hegemony_steps_http.security",
    "hegemony_steps_probe.tls_check",
    "hegemony_steps_secret.values",
]


class TestHandlerSecretFields:
    @pytest.mark.parametrize("helper", HANDLER_HELPERS)
    async def test_a_step_value_selects_the_secret(self, backend, helper):
        async with _step({"cert_name": "web"}):
            assert await _resolved(helper, KEY_REF) == KEY_VALUE
        assert backend.reads == ["orgs/acme/secrets/tls/certs/web-current"]

    @pytest.mark.parametrize("helper", HANDLER_HELPERS)
    async def test_a_value_that_looks_like_a_reference_is_not_resolved_again(self, backend, helper):
        async with _step({"cert_name": "tricky"}):
            value = await _resolved(helper, KEY_REF)
        assert value == "{{ inputs.cert_name }} {% raw %} vault://orgs/acme/secrets/x/y"
        assert backend.reads == ["orgs/acme/secrets/tls/certs/tricky-current"]

    @pytest.mark.parametrize("helper", HANDLER_HELPERS)
    async def test_a_templated_bare_reference_is_refused(self, backend, helper):
        async with _step({"cert_name": "web"}):
            with pytest.raises(ValueError, match="cannot have"):
                await _resolved(
                    helper,
                    "vault://orgs/acme/secrets/tls/certs/{{ inputs.cert_name }}-current/key_b64",
                )
        assert backend.reads == []

    @pytest.mark.parametrize("helper", HANDLER_HELPERS)
    async def test_a_bare_reference_still_resolves(self, backend, helper):
        async with _step():
            value = await _resolved(
                helper, "vault://orgs/acme/secrets/tls/certs/web-current/key_b64"
            )
        assert value == KEY_VALUE

    @pytest.mark.parametrize("helper", HANDLER_HELPERS)
    async def test_an_invalid_step_value_is_refused(self, backend, helper):
        async with _step({"cert_name": "web/../db"}):
            with pytest.raises(
                ValueError, match="inputs.cert_name cannot be part of a secret path"
            ):
                await _resolved(helper, KEY_REF)
        assert backend.reads == []
