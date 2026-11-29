# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""How the worker learns its own id.

The id names the worker's per-host task queue, so it must survive the
container being recreated: a run pinned to ``hegemony-host-<id>`` is stranded
when the id changes. The worker takes it from its Compose container name, and
reads that name from a reverse DNS lookup of its own address instead of asking
the Docker daemon, so it needs no host socket.

These tests pin the lookup itself. ``test_worker_id_docker_integration.py``
checks, against a real daemon, that the engine answers the way the lookup
expects.
"""

from __future__ import annotations

from types import SimpleNamespace

import dns.exception
import dns.name
import dns.resolver
import pytest

import apps.worker.run as worker_run

#: Kept before the fixture below replaces it for every other test.
_REAL_OWN_ADDRESSES = worker_run._own_addresses


def _ptr(*targets: str) -> list[SimpleNamespace]:
    """A reverse-lookup answer holding ``targets``, shaped like dnspython's."""
    return [SimpleNamespace(target=dns.name.from_text(target)) for target in targets]


@pytest.fixture
def own_address(monkeypatch: pytest.MonkeyPatch) -> str:
    """Give the worker a fixed hostname and address, as a container has."""
    monkeypatch.setattr(worker_run.socket, "gethostname", lambda: "3f2a9c1b7d44")
    monkeypatch.setattr(worker_run.socket, "gethostbyname", lambda _name: "172.28.100.131")
    return "172.28.100.131"


def test_derives_the_compose_container_name(
    monkeypatch: pytest.MonkeyPatch, own_address: str
) -> None:
    """The engine answers ``<container name>.<network name>``; the id is the name."""
    asked: dict[str, object] = {}

    def resolve_address(address: str, **kwargs: object) -> list[SimpleNamespace]:
        asked["address"] = address
        asked["kwargs"] = kwargs
        return _ptr("hegemony-prod-worker-2.hegemony-prod_default.")

    monkeypatch.setattr(worker_run.dns.resolver, "resolve_address", resolve_address)

    assert worker_run._derive_worker_id_from_container_name() == "hegemony-prod-worker-2"
    assert asked["address"] == own_address
    # A resolver that never answers must not hold up worker startup.
    assert asked["kwargs"] == {"lifetime": worker_run._WORKER_ID_LOOKUP_TIMEOUT_SECONDS}


def test_does_not_read_the_name_from_etc_hosts(
    monkeypatch: pytest.MonkeyPatch, own_address: str
) -> None:
    """``gethostbyaddr`` reads ``/etc/hosts`` first, where the address maps to
    the container ID — the name that changes on recreation. The lookup must go
    to the resolver directly.
    """

    def gethostbyaddr(_address: str) -> None:
        raise AssertionError("the worker id must not come from gethostbyaddr")

    monkeypatch.setattr(worker_run.socket, "gethostbyaddr", gethostbyaddr)
    monkeypatch.setattr(
        worker_run.dns.resolver,
        "resolve_address",
        lambda _address, **_kwargs: _ptr("hegemony-dev-worker-1.hegemony-dev_default."),
    )

    assert worker_run._derive_worker_id_from_container_name() == "hegemony-dev-worker-1"


def _forward(names: dict[str, str | list[str]]):
    """A forward resolver that knows ``names`` (name -> addresses) and nothing else."""

    def resolve(qname: str, rdtype: str, **kwargs: object) -> list[SimpleNamespace]:
        assert rdtype == "A"
        # Absolute, and without the host's search domains: the question is
        # about this exact name.
        assert qname.endswith(".")
        assert kwargs["search"] is False
        try:
            found = names[qname.rstrip(".")]
        except KeyError:
            raise dns.resolver.NXDOMAIN from None
        addresses = [found] if isinstance(found, str) else found
        return [SimpleNamespace(to_text=lambda a=a: a) for a in addresses]

    return resolve


@pytest.fixture(autouse=True)
def _only_the_hostname_address(monkeypatch: pytest.MonkeyPatch) -> None:
    """The test host's interfaces are not the container's: use its one address."""
    monkeypatch.setattr(worker_run, "_own_addresses", lambda address: frozenset({address}))


def test_a_dotted_container_name_is_kept_whole(
    monkeypatch: pytest.MonkeyPatch, own_address: str
) -> None:
    """Compose service names may contain dots, and so may network names.

    Cutting at the first dot would turn ``stack-worker.prague-1`` and
    ``stack-worker.prague-2`` into one identity.
    """
    monkeypatch.setattr(
        worker_run.dns.resolver,
        "resolve_address",
        lambda _address, **_kwargs: _ptr("stack-worker.prague-1.stack_net.internal."),
    )
    monkeypatch.setattr(
        worker_run.dns.resolver,
        "resolve",
        _forward(
            {
                "stack-worker.prague-1": own_address,
                "stack-worker.prague-1.stack_net.internal": own_address,
            }
        ),
    )

    assert worker_run._derive_worker_id_from_container_name() == "stack-worker.prague-1"


def test_another_container_with_a_shorter_name_is_passed_over(
    monkeypatch: pytest.MonkeyPatch, own_address: str
) -> None:
    """``worker`` exists too, at another address: it is not this worker."""
    monkeypatch.setattr(
        worker_run.dns.resolver,
        "resolve_address",
        lambda _address, **_kwargs: _ptr("worker.prague-1.stack_default."),
    )
    monkeypatch.setattr(
        worker_run.dns.resolver,
        "resolve",
        _forward({"worker": "172.28.100.200", "worker.prague-1": own_address}),
    )

    assert worker_run._derive_worker_id_from_container_name() == "worker.prague-1"


def test_an_alias_shared_by_replicas_is_not_an_identity(
    monkeypatch: pytest.MonkeyPatch, own_address: str
) -> None:
    """``stack-worker`` is an alias both replicas carry: it is not this one's name.

    Taking it would put both replicas on one host queue.
    """
    monkeypatch.setattr(
        worker_run.dns.resolver,
        "resolve_address",
        lambda _address, **_kwargs: _ptr("stack-worker.prague-1.stack_net."),
    )
    monkeypatch.setattr(
        worker_run.dns.resolver,
        "resolve",
        _forward(
            {
                "stack-worker": [own_address, "172.28.100.132"],
                "stack-worker.prague-1": own_address,
            }
        ),
    )

    assert worker_run._derive_worker_id_from_container_name() == "stack-worker.prague-1"


def test_a_name_answered_with_another_of_its_own_addresses_counts(
    monkeypatch: pytest.MonkeyPatch, own_address: str
) -> None:
    """On two networks the engine may answer with the container's other address."""
    second_address = "172.29.240.17"
    monkeypatch.setattr(
        worker_run, "_own_addresses", lambda address: frozenset({address, second_address})
    )
    monkeypatch.setattr(
        worker_run.dns.resolver,
        "resolve_address",
        lambda _address, **_kwargs: _ptr("worker.prague-1.stack_default."),
    )
    monkeypatch.setattr(
        worker_run.dns.resolver,
        "resolve",
        _forward({"worker.prague-1": [own_address, second_address]}),
    )

    assert worker_run._derive_worker_id_from_container_name() == "worker.prague-1"


def test_own_addresses_are_read_from_the_interfaces() -> None:
    """The kernel's view, and never without the address the hostname gave."""
    own = _REAL_OWN_ADDRESSES("10.255.255.1")

    assert "10.255.255.1" in own
    # Every Linux network namespace has a loopback interface.
    assert "127.0.0.1" in own


def test_a_dotted_name_that_cannot_be_confirmed_gives_no_name(
    monkeypatch: pytest.MonkeyPatch, own_address: str
) -> None:
    """No guess: a wrong cut could give two workers one identity."""
    monkeypatch.setattr(
        worker_run.dns.resolver,
        "resolve_address",
        lambda _address, **_kwargs: _ptr("worker.prague-1.stack_default."),
    )
    monkeypatch.setattr(worker_run.dns.resolver, "resolve", _forward({}))

    assert worker_run._derive_worker_id_from_container_name() is None


def test_an_undotted_name_needs_no_second_lookup(
    monkeypatch: pytest.MonkeyPatch, own_address: str
) -> None:
    """The usual case has one place to cut, so it asks the resolver once."""

    def resolve(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("one dot leaves nothing to confirm")

    monkeypatch.setattr(
        worker_run.dns.resolver,
        "resolve_address",
        lambda _address, **_kwargs: _ptr("hegemony-prod-worker-1.hegemony-prod_default."),
    )
    monkeypatch.setattr(worker_run.dns.resolver, "resolve", resolve)

    assert worker_run._derive_worker_id_from_container_name() == "hegemony-prod-worker-1"


def test_several_records_give_the_same_id_every_time(
    monkeypatch: pytest.MonkeyPatch, own_address: str
) -> None:
    """A container on two networks may be named once per network. The id must
    not depend on the order the records arrive in.
    """
    first = _ptr("worker-1.stack_openbao.", "worker-1.stack_default.")
    second = list(reversed(first))
    answers = iter([first, second])
    monkeypatch.setattr(
        worker_run.dns.resolver, "resolve_address", lambda _address, **_kwargs: next(answers)
    )

    assert worker_run._derive_worker_id_from_container_name() == "worker-1"
    assert worker_run._derive_worker_id_from_container_name() == "worker-1"


@pytest.mark.parametrize(
    "failure",
    [dns.resolver.NXDOMAIN(), dns.resolver.NoNameservers(), dns.exception.Timeout()],
    ids=["no-record", "no-resolver", "timeout"],
)
def test_no_answer_gives_no_name(
    monkeypatch: pytest.MonkeyPatch, own_address: str, failure: Exception
) -> None:
    """Outside a Compose network there is no reverse record: no name, no crash."""

    def resolve_address(_address: str, **_kwargs: object) -> None:
        raise failure

    monkeypatch.setattr(worker_run.dns.resolver, "resolve_address", resolve_address)

    assert worker_run._derive_worker_id_from_container_name() is None


def test_an_unresolvable_hostname_gives_no_name(monkeypatch: pytest.MonkeyPatch) -> None:
    def gethostbyname(_name: str) -> str:
        raise OSError("Name or service not known")

    monkeypatch.setattr(worker_run.socket, "gethostbyname", gethostbyname)

    assert worker_run._derive_worker_id_from_container_name() is None


def test_configured_id_wins_and_asks_nobody(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker_run, "settings", SimpleNamespace(worker_id="  edge-prague-1  "))

    def derive() -> None:
        raise AssertionError("an explicit HEGEMONY_WORKER_ID must skip the lookup")

    monkeypatch.setattr(worker_run, "_derive_worker_id_from_container_name", derive)

    assert worker_run.resolve_worker_id() == "edge-prague-1"


def test_derived_name_is_used_when_no_id_is_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker_run, "settings", SimpleNamespace(worker_id=""))
    monkeypatch.setattr(
        worker_run, "_derive_worker_id_from_container_name", lambda: "hegemony-prod-worker-1"
    )

    assert worker_run.resolve_worker_id() == "hegemony-prod-worker-1"


def test_falls_back_to_the_hostname(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker_run, "settings", SimpleNamespace(worker_id=""))
    monkeypatch.setattr(worker_run, "_derive_worker_id_from_container_name", lambda: None)
    monkeypatch.setattr(worker_run.socket, "gethostname", lambda: "3f2a9c1b7d44")

    assert worker_run.resolve_worker_id() == "3f2a9c1b7d44"
