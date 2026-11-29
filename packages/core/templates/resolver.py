# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Template and secret resolution utilities.

This module handles resolving secret references, global variables, and
Jinja template expressions to their actual values.  Resolution happens
just-in-time in the worker, never persisting resolved values.

Key principles:
- Never store resolved values in DB
- Never put resolved values in Temporal workflow history
- Redact secrets in logs
- Support recursive resolution for nested objects/lists

All references use Jinja ``{{ }}`` template syntax:

- ``{{ secret('scheme://path/key') }}`` — dynamic backends
- ``{{ vars.NAME }}`` — global variables
- ``{{ env('VAR_NAME') }}`` — environment variables (platform configuration only)
- ``{{ file('filename') }}`` — Docker secrets files (platform configuration only)

``env()`` and ``file()`` read the process's own environment and secrets
directory, which hold platform credentials. A :class:`TemplateResolver`
refuses both unless its caller opts in with ``allow_env_and_file=True``; only
platform-admin-managed configuration the platform resolves itself (secret
backend and inventory provider settings) opts in, never organization content.
"""

from __future__ import annotations

import contextvars
import logging
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from .filters import CUSTOM_FILTERS
from .parser import SecretLookupError, contains_jinja, parse_secret_uri
from .resolvers import EnvResolver, FileResolver

logger = logging.getLogger(__name__)

# Shown when org content reaches env()/file(). Kept free of the requested name
# and of any value so a refusal says nothing about the process environment.
ENV_AND_FILE_REFUSED_MESSAGE = (
    "{helper}() is only available in platform configuration (secret backend and "
    "inventory provider settings). Store the value as a secret and use "
    "{{{{ secret('backend://path/key') }}}}."
)

# Observer invoked with every value resolved by the ``secret()`` and
# ``file()`` template helpers. The embedding application (the worker)
# installs it to feed resolved secrets into its output-redaction registry;
# core stays framework-free by knowing only a plain callable. ``env()``
# resolutions are deliberately not observed — worker environment variables
# are infrastructure configuration, not flow secrets.
_secret_observer: Callable[[str], None] | None = None


def set_secret_observer(observer: Callable[[str], None] | None) -> None:
    """Install (or clear) the resolved-secret observer."""
    global _secret_observer
    _secret_observer = observer


# Set while a caller resolves a reference whose value is not a secret even
# though it is stored as one: a login name kept in the secret backend next to
# its password. A context variable, so it covers only the caller's own
# resolutions (and the threads it copies its context into), never a
# concurrent step's.
_secret_observer_suppressed: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "hegemony_secret_observer_suppressed", default=False
)


@contextmanager
def secret_observer_suppressed() -> Iterator[None]:
    """Resolve without notifying the secret observer, for the ``with`` block.

    For values that are stored as ``secret()`` references but are not secret
    and must not be redacted from output, such as device usernames: the
    caller registers the values that are secret itself.
    """
    token = _secret_observer_suppressed.set(True)
    try:
        yield
    finally:
        _secret_observer_suppressed.reset(token)


def _notify_secret_resolved(value: str) -> None:
    """Best-effort observer dispatch — never breaks template resolution."""
    if _secret_observer is None or not value or _secret_observer_suppressed.get():
        return
    try:
        _secret_observer(value)
    except Exception:  # noqa: BLE001 - observers must not fail resolution
        logger.debug("secret observer failed", exc_info=True)


# The reserved first path segment of per-organization secret namespaces.
# The platform only ever writes lowercase ``orgs/<slug>/…``; the runtime
# guard treats any casing of "orgs" as reserved so casing tricks cannot
# sidestep tenancy enforcement.
_ORG_NAMESPACE_SEGMENT = "orgs"


def validate_org_secret_path(
    path: str,
    org_slug: str | None,
    *,
    shared_org_slug: str | None = None,
    allow_unscoped: bool = False,
) -> None:
    """Enforce tenant confinement on a secret backend path.

    Multi-tenant deployments namespace per-organization secrets under
    ``orgs/<slug>/…`` in the shared backend. A run executing for one
    organization must never resolve another organization's namespace, no
    matter what a flow author writes in a template — templates can build
    strings dynamically, so this runtime check is the actual security
    boundary (save-time scanning cannot be).

    Rules (fail closed):
    - Any path containing an empty, ``.``, or ``..`` segment is rejected
      outright: no legitimate reference needs them, and backends may
      normalize such paths, which would make prefix checks bypassable.
    - Paths inside the ``orgs/`` namespace (first segment compared
      case-insensitively) require ``org_slug`` to be known and the second
      segment to equal it exactly — or to equal ``shared_org_slug`` when
      the deployment designates a shared organization whose secrets every
      org may read. With no org context there is no way to tell whose run
      this is, so the whole namespace (shared included) is denied.
    - Paths outside the ``orgs/`` namespace belong to the default
      organization: they are allowed only with ``allow_unscoped``, which a
      caller sets for the default organization and for no other. Secret
      backends are shared by all organizations, so without this rule a
      secret stored outside ``orgs/`` would be readable by every one of
      them. The shared organization's fallback covers its ``orgs/<slug>/``
      namespace only, never these paths.

    Raises:
        SecretLookupError: If the path is malformed or outside the caller's
            organization namespace. Raised before any backend I/O so the
            error never discloses whether a secret exists.
    """
    segments = path.split("/")
    if any(seg in ("", ".", "..") for seg in segments):
        raise SecretLookupError(
            f"Invalid secret path '{path}': empty, '.' or '..' path segments are not allowed"
        )
    if segments[0].lower() != _ORG_NAMESPACE_SEGMENT:
        if allow_unscoped:
            return
        raise SecretLookupError(
            f"Secret path '{path}' is outside the 'orgs/' namespace, which only the "
            "default organization may use, and cannot be resolved"
        )
    allowed = {org_slug}
    if shared_org_slug:
        allowed.add(shared_org_slug)
    if len(segments) < 2 or org_slug is None or segments[1] not in allowed:
        raise SecretLookupError(
            f"Secret path '{path}' is outside this run's organization namespace "
            "and cannot be resolved"
        )


class AttrNamespace:
    """Attribute-access wrapper around a dict for Jinja template contexts.

    Jinja resolves ``a.b`` as ``getattr(a, "b")`` first, falling back to
    ``a["b"]``. Exposing user-controlled maps (``run.vars``, ``loops``) as bare
    dicts is unsafe: a key named after a dict method (``items``, ``keys``,
    ``get``, ``update``, …) would resolve to the bound method instead of the
    stored value. This namespace deliberately defines ONLY dunder protocol
    methods (which named attribute access can never hit, and which the Jinja
    sandbox blocks by name), so attribute access always maps to the underlying
    data (or raises for a genuine miss, which StrictUndefined then surfaces).
    """

    __slots__ = ("_data",)

    def __init__(self, data: dict[str, Any]) -> None:
        object.__setattr__(self, "_data", dict(data or {}))

    def __getattr__(self, name: str) -> Any:
        try:
            return object.__getattribute__(self, "_data")[name]
        except KeyError as exc:
            raise AttributeError(name) from exc

    def __getitem__(self, name: str) -> Any:
        return object.__getattribute__(self, "_data")[name]

    def __contains__(self, name: object) -> bool:
        return name in object.__getattribute__(self, "_data")

    def __iter__(self):
        return iter(object.__getattribute__(self, "_data"))

    def __len__(self) -> int:
        return len(object.__getattribute__(self, "_data"))

    def __repr__(self) -> str:
        return f"AttrNamespace({object.__getattribute__(self, '_data')!r})"


def build_run_namespace(run_vars: dict[str, Any] | None) -> AttrNamespace:
    """Build the ``run`` template namespace: ``{{ run.vars.NAME }}``."""
    return AttrNamespace({"vars": AttrNamespace(run_vars or {})})


def build_loops_namespace(
    loop_frames: list[dict[str, Any]] | None,
) -> tuple[AttrNamespace | None, AttrNamespace | None]:
    """Build ``(loop, loops)`` namespaces from a token's loop-frame stack.

    ``loop`` is the innermost frame ({index, item}); ``loops`` maps every
    active loop id to its frame. Both use AttrNamespace so a loop id or field
    name can never collide with a dict method.
    """
    if not loop_frames:
        return None, None
    by_id: dict[str, Any] = {}
    for frame in loop_frames:
        if isinstance(frame, dict) and frame.get("loop_id"):
            by_id[frame["loop_id"]] = AttrNamespace(
                {"index": frame.get("index", 0), "item": frame.get("item")}
            )
    innermost = loop_frames[-1]
    loop_ns = (
        AttrNamespace({"index": innermost.get("index", 0), "item": innermost.get("item")})
        if isinstance(innermost, dict)
        else None
    )
    return loop_ns, AttrNamespace(by_id)


def wrap_loops_namespace(loops: dict[str, Any]) -> AttrNamespace:
    """Wrap an already-built ``loops`` mapping for Jinja exposure.

    Dict-valued frames get AttrNamespace so loop ids and frame fields can
    never collide with dict methods; other values pass through unchanged.
    """
    return AttrNamespace(
        {k: AttrNamespace(v) if isinstance(v, dict) else v for k, v in loops.items()}
    )


@dataclass
class StepTemplateContext:
    """Typed context for Jinja template resolution during step execution.

    Replaces ad-hoc ``dict.setdefault()`` chains with explicit, documented
    fields that the resolver injects into the Jinja globals.
    """

    vars: Any = field(default_factory=dict)  # dict or LazyVars
    inputs: dict[str, Any] = field(default_factory=dict)
    steps: dict[str, Any] = field(default_factory=dict)
    run_id: str | None = None
    step_id: str | None = None
    # The step's free-form key=value tags, exposed as {{ tags.<key> }}. The
    # conventional ``phase`` / ``kind`` keys are ordinary entries of this map
    # ({{ tags.phase }} / {{ tags.kind }}); there is no other spelling.
    tags: dict[str, str] = field(default_factory=dict)
    flow_name: str | None = None
    run_name: str | None = None
    device: dict[str, Any] = field(default_factory=dict)
    devices: list[dict[str, Any]] = field(default_factory=list)
    # Run-level bound devices by target role: {{ targets.<role> }}
    targets: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    # Run-scoped mutable variables exposed as {{ run.vars.NAME }}
    run_vars: dict[str, Any] = field(default_factory=dict)
    # Innermost loop iteration state exposed as {{ loop.index }} / {{ loop.item }}
    loop: dict[str, Any] = field(default_factory=dict)
    # Every active loop frame by id: {{ loops.<loop_id>.index }}
    loops: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Convert to a flat dict suitable for Jinja ``globals.update()``."""
        ctx: dict[str, Any] = {}
        if self.flow_name is not None:
            ctx["flow_name"] = self.flow_name
        if self.run_name is not None:
            ctx["run_name"] = self.run_name
        if self.run_id is not None:
            ctx["run_id"] = self.run_id
        if self.step_id is not None:
            ctx["step_id"] = self.step_id
        if self.tags:
            # AttrNamespace so a tag key named after a dict method still
            # resolves under Jinja's getattr-first lookup ({{ tags.items }}).
            ctx["tags"] = AttrNamespace(self.tags)
        if self.steps:
            ctx["steps"] = self.steps
        if self.vars:
            ctx["vars"] = self.vars
        if self.device:
            ctx["device"] = self.device
        if self.devices:
            ctx["devices"] = self.devices
        if self.targets:
            # AttrNamespace so a role named after a dict method still resolves
            # to its device list under Jinja's getattr-first lookup.
            ctx["targets"] = AttrNamespace(self.targets)
        # {{ run.vars.NAME }} — expose a `run` namespace carrying run vars.
        # AttrNamespace prevents a var/loop-id named after a dict method from
        # resolving to that method under Jinja's getattr-first lookup.
        ctx["run"] = build_run_namespace(self.run_vars)
        if self.loop:
            ctx["loop"] = AttrNamespace(self.loop)
        if self.loops:
            ctx["loops"] = wrap_loops_namespace(self.loops)
        # NOTE: ``inputs`` is intentionally omitted here.
        # It is injected separately after input pre-resolution by the
        # flow graph runtime (see ``_build_step_context`` in
        # ``flow_graph_runtime.py``) to avoid circular references
        # during variable pre-resolution.
        return ctx


class TemplateResolver:
    """Unified resolver for secrets, variables, and Jinja templates.

    Handles **all** template resolution via Jinja ``{{ }}`` syntax:

    - ``{{ secret('backend://path/key') }}`` — dynamic backends
    - ``{{ vars.NAME }}`` — global variables
    - ``{{ env('VAR') }}`` — environment variables (only with ``allow_env_and_file``)
    - ``{{ file('name') }}`` — Docker secrets files (only with ``allow_env_and_file``)

    Example::

        resolver = TemplateResolver(backends={"vault": vault_client})
        resolved = resolver.resolve_string("{{ secret('vault://orgs/default/secrets/db/password') }}")
    """

    def __init__(
        self,
        backends: dict[str, Any] | None = None,
        variables: dict[str, Any] | None = None,
        jinja_env: Any | None = None,
        secrets_dir: str | None = None,
        secret_org_scope: str | None = None,
        secret_shared_org_scope: str | None = None,
        enforce_org_scope: bool = False,
        allow_unscoped_secret_paths: bool = False,
        allow_env_and_file: bool = False,
    ):
        """Initialize the template resolver.

        Args:
            backends: Dictionary mapping backend tags to backend clients.
                      Backends should have a read(path) method.
            variables: Global variables exposed as ``vars`` in Jinja context.
            jinja_env: Optional pre-configured Jinja2 environment.
            secrets_dir: Directory for file references (default: /run/secrets).
            secret_org_scope: Slug of the organization this resolver serves.
                Only meaningful with ``enforce_org_scope``.
            secret_shared_org_scope: Slug of the deployment's designated
                shared organization, whose ``orgs/<slug>/…`` secrets every
                org may read. Only meaningful with ``enforce_org_scope`` and
                a known ``secret_org_scope``.
            enforce_org_scope: When true, ``secret()`` references are confined
                to ``secret_org_scope``'s namespace (plus the shared org's,
                when configured) via :func:`validate_org_secret_path` —
                including denying the whole ``orgs/`` namespace when the
                scope is unknown (``None``). The worker always enables this;
                contexts that resolve only platform-admin-authored
                configuration may leave it off.
            allow_unscoped_secret_paths: When true, ``secret()`` paths
                outside ``orgs/`` resolve under ``enforce_org_scope``. Such
                paths belong to the default organization, so a caller sets
                this from :func:`packages.core.tenancy.is_default_org` and
                never for another organization. Without
                ``enforce_org_scope`` it changes nothing.
            allow_env_and_file: When true, ``env()`` and ``file()`` read the
                process environment and ``secrets_dir``. Off by default, so
                both helpers refuse: they expose platform credentials, and
                only platform-admin-managed configuration resolved by the
                platform itself (secret backend and inventory provider
                settings) may turn this on — never organization content.
        """
        self._backends = backends or {}
        self._variables = variables or {}
        self._jinja_env = jinja_env
        self._env_resolver = EnvResolver()
        self._file_resolver = FileResolver(secrets_dir=secrets_dir)
        self._secret_org_scope = secret_org_scope
        self._secret_shared_org_scope = secret_shared_org_scope
        self._enforce_org_scope = enforce_org_scope
        self._allow_unscoped_secret_paths = allow_unscoped_secret_paths
        self._allow_env_and_file = allow_env_and_file

    @property
    def variables(self) -> dict[str, Any]:
        """Public accessor for global variables."""
        return self._variables

    def resolve_env(self, var_name: str, default: str | None = None) -> str:
        """Resolve an environment variable by name.

        Args:
            var_name: Environment variable name
            default: Optional default value if the variable is not set

        Returns:
            The environment variable value

        Raises:
            ValueError: If env() is not allowed for this resolver, or the
                variable is not set and no default provided
        """
        # Refuse before the lookup and before the default fallback, so a
        # refused call cannot tell whether the variable exists.
        if not self._allow_env_and_file:
            raise ValueError(ENV_AND_FILE_REFUSED_MESSAGE.format(helper="env"))
        try:
            return self._env_resolver.resolve(var_name)
        except ValueError:
            if default is not None:
                return default
            raise

    def resolve_file(self, filename: str) -> str:
        """Resolve a Docker secrets file by filename.

        Args:
            filename: Filename within the secrets directory

        Returns:
            File contents (trailing whitespace stripped)

        Raises:
            ValueError: If file() is not allowed for this resolver, or the
                file does not exist or cannot be read
        """
        if not self._allow_env_and_file:
            raise ValueError(ENV_AND_FILE_REFUSED_MESSAGE.format(helper="file"))
        return self._file_resolver.resolve(filename)

    def resolve_dynamic(self, backend_tag: str, path: str, key: str) -> str:
        """Resolve a dynamic backend secret reference.

        Args:
            backend_tag: Backend identifier (e.g., 'vault')
            path: Secret path within the backend
            key: Key within the secret data

        Returns:
            The secret value

        Raises:
            SecretLookupError: If the path is outside the enforced
                organization scope, the backend is not configured, or the
                secret or key is not found.
            ValueError: A backend's own error, re-raised unchanged.
        """
        # Tenant confinement first — before any backend lookup or I/O, so a
        # denied path can never act as an existence oracle.
        if self._enforce_org_scope:
            validate_org_secret_path(
                path,
                self._secret_org_scope,
                shared_org_slug=self._secret_shared_org_scope,
                allow_unscoped=self._allow_unscoped_secret_paths,
            )

        backend = self._backends.get(backend_tag)
        if backend is None:
            raise SecretLookupError(
                f"Backend '{backend_tag}' is not configured. "
                f"Available backends: {list(self._backends.keys())}"
            )

        try:
            secret_data = backend.read(path)
            if secret_data is None:
                raise SecretLookupError(
                    f"Secret not found at path '{path}' in backend '{backend_tag}'"
                )

            if key not in secret_data:
                raise SecretLookupError(f"Key '{key}' not found in secret at path '{path}'.")

            return str(secret_data[key])

        except Exception as e:
            if isinstance(e, ValueError):
                raise
            if "not found" in str(e).lower() or "not exist" in str(e).lower():
                raise SecretLookupError(
                    f"Secret not found at path '{path}' in backend '{backend_tag}'"
                ) from e
            raise

    def resolve_string(self, value: str) -> Any:
        """Resolve a string value containing Jinja templates.

        Only ``{{ }}`` Jinja template syntax is supported.

        Args:
            value: String to resolve (may be a Jinja template or plain text)

        Returns:
            The resolved string
        """
        if not isinstance(value, str):
            raise TypeError(f"resolve_string expects a str, got {type(value).__name__}")

        # Check if it contains Jinja templates
        if contains_jinja(value):
            return self._render_jinja(value)

        # Plain string, return as-is
        return value

    def resolve_value(self, value: Any, *, _depth: int = 0) -> Any:
        """Recursively resolve a value, handling nested dicts and lists.

        Args:
            value: Any value to resolve (string, dict, list, or other)
            _depth: Internal recursion depth counter

        Returns:
            The resolved value with all references replaced
        """
        if _depth > 100:
            logger.warning("resolve_value reached max depth, returning value as-is")
            return value

        if isinstance(value, str):
            return self.resolve_string(value)

        if isinstance(value, dict):
            return {k: self.resolve_value(v, _depth=_depth + 1) for k, v in value.items()}

        if isinstance(value, list):
            return [self.resolve_value(item, _depth=_depth + 1) for item in value]

        # For other types (int, float, bool, None), return as-is
        return value

    def _render_jinja(self, template_str: str) -> str:
        """Render a Jinja template string with secret helpers.

        Args:
            template_str: Jinja template string

        Returns:
            Rendered string with all references resolved
        """
        jinja_env = self._get_jinja_env()
        template = jinja_env.from_string(template_str)
        return template.render()

    def _get_jinja_env(self) -> Any:
        """Get or create a Jinja environment with secret helpers.

        Returns:
            Configured Jinja2 Environment
        """
        if self._jinja_env is not None:
            return self._jinja_env

        self._jinja_env = create_jinja_env(self)
        return self._jinja_env

    def set_jinja_env(self, jinja_env: Any) -> None:
        """Set Jinja environment used for template rendering.

        This public method avoids direct private attribute mutation by callers.
        """
        self._jinja_env = jinja_env

    @property
    def jinja_env(self) -> Any | None:
        """Return configured Jinja environment, if any."""
        return self._jinja_env


class LazyVars:
    """Dict-like namespace that renders variable values through Jinja on first access.

    Pure-reference chains (A -> B -> C) are already resolved by
    ``resolve_variables()``.  Mixed-content values
    (e.g. ``"https://{{ vars.HOST }}:8080"``) are rendered JIT through the
    full Jinja environment, supporting filters, conditionals, and helper
    functions (``secret``, plus ``env``/``file`` where the resolver allows
    them).

    Results are cached after first render.  Circular references are detected
    via a ``_resolving`` guard set and broken by returning the raw value.
    """

    def __init__(self, variables: dict[str, Any], jinja_env: Any) -> None:
        self._raw = dict(variables)
        self._cache: dict[str, Any] = {}
        self._jinja_env = jinja_env
        self._resolving: set[str] = set()

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        if name not in self._raw:
            from jinja2 import UndefinedError

            raise UndefinedError(f"'{name}' is undefined")
        return self._lookup(name)

    def _lookup(self, name: str) -> Any:
        """Return the rendered value of variable ``name`` from the variable map.

        Every variable read goes through here, so a variable named like an
        internal attribute (``_raw``, ``_cache``, ...) yields its own value.
        The caller must ensure ``name`` is in ``self._raw``.
        """
        if name in self._cache:
            return self._cache[name]
        if name in self._resolving:
            logger.warning("Circular variable reference detected: '%s'", name)
            return self._raw[name]
        value = self._raw[name]
        if isinstance(value, str) and contains_jinja(value):
            self._resolving.add(name)
            try:
                rendered = self._jinja_env.from_string(value).render()
                self._cache[name] = rendered
                return rendered
            finally:
                self._resolving.discard(name)
        self._cache[name] = value
        return value

    # -- dict-like protocol for compatibility with existing code ----------

    def __bool__(self) -> bool:
        return bool(self._raw)

    def __contains__(self, key: object) -> bool:
        return key in self._raw

    def __iter__(self):
        return iter(self._raw)

    def __len__(self) -> int:
        return len(self._raw)

    def keys(self):
        """Return the variable names without triggering any rendering."""
        return self._raw.keys()

    def items(self):
        """Yield ``(name, resolved_value)`` pairs."""
        for name in self._raw:
            yield name, self._lookup(name)

    def get(self, name: str, default: Any = None) -> Any:
        """Return the rendered value of ``name``, or ``default`` when unknown."""
        if name not in self._raw:
            return default
        return self._lookup(name)

    def __repr__(self) -> str:
        return f"LazyVars({list(self._raw.keys())})"


def create_jinja_env(resolver: TemplateResolver | None = None) -> Any:
    """Create a Jinja2 environment with template resolution helpers.

    The environment includes:
    - ``secret(ref)``: Resolve a dynamic backend secret reference
    - ``env(var_name, default=None)``: Resolve an environment variable
      (refused unless the resolver has ``allow_env_and_file``)
    - ``file(filename)``: Resolve a Docker secrets file (same rule)

        SECURITY WARNING:
        - Templates are treated as *untrusted input*.
        - This environment uses Jinja2's SandboxedEnvironment to reduce the risk of
            Server-Side Template Injection (SSTI), bounded by
            :class:`~packages.core.templates.sandbox.BoundedSandboxedEnvironment`
            so a template cannot build oversized values.

        NOTE: autoescape=False is intentional because this is meant for
        configuration/template rendering, NOT HTML output. Do NOT use this for
        rendering content that will be displayed in a web UI without proper
        escaping.

    Args:
        resolver: TemplateResolver to use for secret() calls. If not provided,
                 the secret() helper will raise ValueError when called.

    Returns:
        Configured Jinja2 Environment
    """
    try:
        from jinja2 import StrictUndefined

        from .sandbox import BoundedSandboxedEnvironment
    except ImportError as e:
        raise ImportError(
            "Jinja2 is required for template resolution. Install with: pip install jinja2"
        ) from e

    def secret_helper(ref_str: str) -> str:
        """Resolve a dynamic backend secret from within a Jinja template.

        Usage: {{ secret("vault://orgs/default/secrets/db/password") }}
        """
        if resolver is None:
            raise ValueError("No resolver configured for secret() helper")

        backend_tag, path, key = parse_secret_uri(ref_str)
        value = resolver.resolve_dynamic(backend_tag, path, key)
        _notify_secret_resolved(value)
        return value

    def env_helper(var_name: str, default: str | None = None) -> str:
        """Resolve an environment variable from within a Jinja template.

        Usage: {{ env('VAR_NAME') }} or {{ env('VAR_NAME', 'default_value') }}
        """
        if resolver is None:
            raise ValueError("No resolver configured for env() helper")

        return resolver.resolve_env(var_name, default)

    def file_helper(filename: str) -> str:
        """Resolve a Docker secrets file from within a Jinja template.

        Usage: {{ file('vault_token') }}
        """
        if resolver is None:
            raise ValueError("No resolver configured for file() helper")

        value = resolver.resolve_file(filename)
        _notify_secret_resolved(value)
        return value

    # NOTE: SandboxedEnvironment is critical defense-in-depth against SSTI.
    # NOTE: autoescape=False is intentional for config rendering (not HTML).
    env = BoundedSandboxedEnvironment(
        undefined=StrictUndefined,
        autoescape=False,
    )

    # ── Custom filters (Ansible-inspired, config-oriented) ──────────
    env.filters.update(CUSTOM_FILTERS)

    # Add helper functions as globals
    env.globals["secret"] = secret_helper
    env.globals["env"] = env_helper
    env.globals["file"] = file_helper

    # Expose global variables as {{ vars.NAME }}.
    # Pure-reference chains (A = "{{ vars.B }}") are pre-resolved for speed.
    # Mixed-content values (e.g. "https://{{ vars.HOST }}:8080") and values
    # using filters/conditionals are rendered JIT by LazyVars when accessed.
    if resolver is not None and resolver.variables:
        pre_resolved = resolve_variables(resolver.variables)
        env.globals["vars"] = LazyVars(pre_resolved, env)

    return env


_VARS_REF_PATTERN = re.compile(r"\{\{\s*vars\.(\w+)\s*\}\}")

# Maximum nesting depth for variable resolution to prevent infinite loops
_MAX_VAR_DEPTH = 10


def resolve_variables(variables: dict[str, Any]) -> dict[str, Any]:
    """Pre-resolve pure inter-variable references in global variables.

    Handles multi-level chains like ``A -> {{ vars.B }} -> {{ vars.C }} -> "value"``
    using iterative resolution with cycle detection.  Only **pure references**
    (the entire value is ``{{ vars.X }}``) are resolved here.

    Mixed-content values (e.g. ``"prefix-{{ vars.X }}-suffix"``) and values
    using Jinja filters/conditionals are handled later by :class:`LazyVars`,
    which renders them JIT through the full Jinja environment on first access.

    Args:
        variables: Raw variable name-to-value mapping

    Returns:
        New dict with pure inter-variable references resolved
    """
    resolved: dict[str, Any] = dict(variables)

    for _ in range(_MAX_VAR_DEPTH):
        changed = False
        for name, value in resolved.items():
            if not isinstance(value, str):
                continue
            match = _VARS_REF_PATTERN.fullmatch(value.strip())
            if not match:
                continue
            ref_name = match.group(1)
            if ref_name == name:
                # Self-reference — leave as-is to avoid infinite loop
                logger.warning("Variable '%s' references itself, skipping", name)
                continue
            if ref_name in resolved:
                resolved[name] = resolved[ref_name]
                changed = True
        if not changed:
            break

    return resolved


def redact_secrets_in_dict(
    data: dict[str, Any],
    redaction: str = "***REDACTED***",
) -> dict[str, Any]:
    """Create a copy of a dict with secret references redacted.

    This is useful for logging - it replaces the values of any keys
    that look like they contain secrets with a redaction marker.

    Args:
        data: Dictionary to redact
        redaction: String to replace secret values with

    Returns:
        New dictionary with secrets redacted
    """
    sensitive_keys = {
        "password",
        "secret",
        "token",
        "key",
        "api_key",
        "apikey",
        "auth",
        "credential",
        "private",
        "bearer",
        "jwt",
        "access",
        "refresh",
        "session",
    }

    def should_redact_key(key: str) -> bool:
        """Check if a key name suggests it contains sensitive data."""
        key_lower = key.lower()
        return any(s in key_lower for s in sensitive_keys)

    def redact_value(key: str, value: Any) -> Any:
        """Redact a value if it appears to be sensitive."""
        # Key-based redaction takes priority — redact the entire value even if it's a dict/list.
        if should_redact_key(key):
            return redaction

        # For dicts, always recurse first
        if isinstance(value, dict):
            return {k: redact_value(k, v) for k, v in value.items()}

        if isinstance(value, list):
            return [redact_value(key, item) for item in value]

        if isinstance(value, str) and ("secret(" in value or "env(" in value or "file(" in value):
            return redaction

        return value

    return {k: redact_value(k, v) for k, v in data.items()}
