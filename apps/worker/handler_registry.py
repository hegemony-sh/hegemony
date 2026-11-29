# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Host-side step-handler registry glue.

The handler contract (``BaseHandler``, ``HandlerContext``, ``HandlerResult``)
and the services ABI (``HandlerServices``, ``Transport``) are owned by
``hegemony_step_sdk`` — re-exported here so host code and tests keep their
imports. The movable handlers live in the installed ``hegemony-steps-*``
namespace wheels and register through the ``hegemony.step_handlers``
entry-point group - that migration is complete, ``monitor.*`` included
(``hegemony-steps-monitor``). :func:`register_handler` is the legacy in-tree
path; it is still exported and tested but has no production callers, and
``monitor_handlers.py`` holds the monitor *runtime* (sampling loops), not
handler classes.

The canonical cross-process registry lives in
``packages.core.step_handlers.registry``; the module-level
``handler_registry`` singleton is a read/write view over it kept for existing
lookups (tests may still instantiate :class:`HandlerRegistry` for isolated
stores).
"""

from typing import cast

from hegemony_step_sdk import (
    MAX_CHAIN_OUTPUT_CHARS,
    BaseHandler,
    CommandResult,
    ContainerRuntime,
    HandlerContext,
    HandlerResult,
    HandlerServices,
    HandlerTargeting,
    Transport,
    resolve_target_devices_for_roles,
)
from packages.core.enums import StepKind
from packages.core.step_handlers import registry as step_handler_registry

#: Back-compat alias; prefer ``hegemony_step_sdk.MAX_CHAIN_OUTPUT_CHARS``.
_MAX_CHAIN_OUTPUT_CHARS = MAX_CHAIN_OUTPUT_CHARS

__all__ = [
    "_MAX_CHAIN_OUTPUT_CHARS",
    "MAX_CHAIN_OUTPUT_CHARS",
    "BaseHandler",
    "CommandResult",
    "ContainerRuntime",
    "HandlerContext",
    "HandlerRegistry",
    "HandlerResult",
    "HandlerServices",
    "HandlerTargeting",
    "Transport",
    "handler_registry",
    "register_handler",
    "resolve_target_devices_for_roles",
]


class HandlerRegistry:
    """Registry for step handlers.

    Handlers are registered by ID and looked up during step execution.
    Instantiate directly for an isolated store (tests); the module-level
    ``handler_registry`` singleton instead views the canonical core registry.
    """

    def __init__(self):
        self._handlers: dict[str, type[BaseHandler]] = {}

    def register(self, handler_class: type[BaseHandler]) -> None:
        """Register a handler class.

        Args:
            handler_class: Handler class to register
        """
        if not handler_class.handler_id:
            raise ValueError(f"Handler {handler_class.__name__} has no handler_id")

        if handler_class.handler_id in self._handlers:
            raise ValueError(f"Handler ID '{handler_class.handler_id}' already registered")

        self._handlers[handler_class.handler_id] = handler_class

    def get(self, handler_id: str) -> type[BaseHandler] | None:
        """Get handler class by ID.

        Args:
            handler_id: Handler ID to look up

        Returns:
            Handler class or None if not found
        """
        return self._handlers.get(handler_id)

    def get_instance(self, handler_id: str) -> BaseHandler | None:
        """Get handler instance by ID.

        Args:
            handler_id: Handler ID to look up

        Returns:
            Handler instance or None if not found
        """
        handler_class = self.get(handler_id)
        if handler_class:
            return handler_class()
        return None

    def list_handlers(self) -> list[str]:
        """List all registered handler IDs."""
        return list(self._handlers.keys())

    def list_handlers_by_kind(self, kind: StepKind) -> list[str]:
        """List handler IDs that support a given step kind."""
        return [
            handler_id
            for handler_id, handler_class in self._handlers.items()
            if kind in handler_class.supported_kinds
        ]


class _GlobalHandlerRegistry(HandlerRegistry):
    """View over the canonical core registry (entry-point wheels + in-tree handlers)."""

    def register(self, handler_class: type[BaseHandler]) -> None:
        step_handler_registry.register_handler_class(handler_class)

    def get(self, handler_id: str) -> type[BaseHandler] | None:
        info = step_handler_registry.get_handler_type(handler_id)
        # The core registry is duck-typed (stores plain ``type``); every class
        # registered here satisfies the BaseHandler contract.
        return cast("type[BaseHandler]", info.handler_class) if info is not None else None

    def get_instance(self, handler_id: str) -> BaseHandler | None:
        return step_handler_registry.build_handler(handler_id)

    def list_handlers(self) -> list[str]:
        return [info.handler_id for info in step_handler_registry.list_handler_types()]

    def list_handlers_by_kind(self, kind: StepKind) -> list[str]:
        return [
            info.handler_id
            for info in step_handler_registry.list_handler_types()
            if kind.value in info.supported_kinds
        ]


# Global registry instance (a view over the canonical core registry)
handler_registry = _GlobalHandlerRegistry()


def register_handler(handler_class: type[BaseHandler]) -> type[BaseHandler]:
    """Decorator registering an in-tree handler class with the canonical registry.

    Out-of-tree handlers register through the ``hegemony.step_handlers``
    entry-point group instead; this decorator is for the host-coupled
    monitor-lifecycle handlers that stay in-tree.

    Usage:
        @register_handler
        class MyHandler(BaseHandler):
            handler_id = "my.handler"
            ...
    """
    step_handler_registry.register_handler_class(handler_class)
    return handler_class
