# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

import asyncio
import base64
import os
import socket
import subprocess
from types import SimpleNamespace
from typing import cast
from unittest.mock import patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.services import git_ops
from packages.core import get_settings
from packages.core.tenancy import DEFAULT_ORG_ID


@pytest.mark.asyncio
async def test_validate_git_url_https_and_ssh():
    # Stub DNS resolution to avoid network dependency
    fake_result = [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("140.82.121.3", 0))]
    with patch.object(git_ops, "_resolve_addresses", return_value=fake_result):
        await git_ops.validate_git_url("https://github.com/example/repo.git")
        await git_ops.validate_git_url("git@github.com:example/repo.git")


@pytest.mark.asyncio
async def test_validate_git_url_rejects_bad_schemes():
    with pytest.raises(git_ops.GitOperationError):
        await git_ops.validate_git_url("http://example.com/repo.git")
    with pytest.raises(git_ops.GitOperationError):
        await git_ops.validate_git_url("file:///etc/passwd")


@pytest.mark.asyncio
async def test_validate_git_url_embedded_creds():
    with pytest.raises(git_ops.GitOperationError):
        await git_ops.validate_git_url("https://user:pass@github.com/repo.git")


@pytest.mark.asyncio
async def test_validate_git_url_rejects_private_hosts_by_default():
    # The default is parameter-driven (no ambient settings), so this cannot be
    # defeated by an inherited HEGEMONY_* environment variable.
    fake_result = [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("172.17.0.1", 0))]
    with patch.object(git_ops, "_resolve_addresses", return_value=fake_result):
        with pytest.raises(git_ops.GitOperationError):
            await git_ops.validate_git_url("https://host.docker.internal/repo.git")


@pytest.mark.asyncio
async def test_validate_git_url_per_repo_opt_in_allows_http_and_private():
    """allow_insecure is the repository's own opt-in (GitRepository.allow_insecure_url)."""
    # http on a host-gateway address is accepted without DNS/SSRF checks...
    await git_ops.validate_git_url(
        "http://host.docker.internal:3000/meridian/repo.git", allow_insecure=True
    )
    # ...but shape checks still apply: embedded credentials stay banned.
    with pytest.raises(git_ops.GitOperationError):
        await git_ops.validate_git_url(
            "http://user:pass@host.docker.internal:3000/repo.git", allow_insecure=True
        )
    with pytest.raises(git_ops.GitOperationError):
        await git_ops.validate_git_url("file:///etc/passwd", allow_insecure=True)


def test_base_env_is_isolated():
    env = git_ops._base_env({"FOO": "bar"})
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["GIT_CONFIG_GLOBAL"] == "/dev/null"
    assert env["FOO"] == "bar"


@pytest.mark.asyncio
async def test_run_git_disables_background_maintenance(monkeypatch):
    """Every git invocation must forbid auto-gc, or the API leaks zombies.

    Auto-gc detaches (fork, setsid, parent exits), so the survivor is an
    orphan this module never gets to wait() on. In the containers the API
    is PID 1, which does not reap what it did not spawn, so each one sticks
    around <defunct> for the life of the process. Asserted on the argv that
    actually reaches exec rather than on ``_base_git_args()`` so a future
    refactor cannot drop the flags on the way to the subprocess.
    """
    captured: list[str] = []

    async def _fake_subprocess(*cmd, **kwargs):
        captured.extend(cmd)

        class FakeProc:
            returncode = 0

            async def communicate(self):
                return b"", b""

        return FakeProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_subprocess)
    await git_ops._run_git(["rev-parse", "HEAD"])

    def _config_values(key: str) -> list[str]:
        return [
            captured[i + 1].split("=", 1)[1]
            for i, arg in enumerate(captured[:-1])
            if arg == "-c" and captured[i + 1].startswith(f"{key}=")
        ]

    assert _config_values("gc.auto") == ["0"]
    assert _config_values("maintenance.auto") == ["false"]
    assert _config_values("core.symlinks") == ["false"]


@pytest.mark.asyncio
async def test_list_tree_parsing(tmp_path):
    # Mock _run_git to return crafted ls-tree output
    sample = "100644 blob abcdef 123\tfile1.py\x00100644 blob deadbe 456\tsubdir/file2.txt\x00"

    async def fake_run(args, cwd=None, env=None, timeout=5):
        return sample

    with patch("apps.api.services.git_ops._run_git", new=fake_run):
        entries = await git_ops.list_tree(tmp_path, path="")
        assert any(e["name"] == "file1.py" for e in entries)
        assert any(e["path"].endswith("subdir/file2.txt") for e in entries)


@pytest.mark.asyncio
async def test_read_file_content_text_and_binary(tmp_path):
    text_bytes = b"hello world\n"
    bin_bytes = b"\x00\x01\x02\x03"

    async def fake_run_raw(args, cwd=None, env=None, timeout=5):
        # return text for requested path, else binary
        if "text.txt" in args[-1]:
            return text_bytes
        return bin_bytes

    async def fake_run_git(args, cwd=None, env=None, timeout=5):
        # ls-tree output: "<mode> blob <sha> <size>\t<name>"
        if args[0] == "ls-tree":
            path = args[-1]
            if "text.txt" in path:
                return f"100644 blob abc123 {len(text_bytes)}\t{path}"
            return f"100644 blob abc123 {len(bin_bytes)}\t{path}"
        return ""

    with (
        patch("apps.api.services.git_ops._run_git_raw", new=fake_run_raw),
        patch("apps.api.services.git_ops._run_git", new=fake_run_git),
    ):
        t = await git_ops.read_file_content(tmp_path, "text.txt")
        assert t["encoding"] == "utf-8"
        assert "hello" in t["content"]

        b = await git_ops.read_file_content(tmp_path, "bin.bin")
        assert b["encoding"] == "base64"
        assert base64.b64decode(b["content"]) == bin_bytes


@pytest.mark.asyncio
async def test_tree_and_file_reads_can_pin_a_commit(tmp_path):
    """Reads at `rev` see that commit, not a HEAD that has moved on since."""
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
    }

    async def git(*args: str) -> str:
        proc = await asyncio.create_subprocess_exec(
            "git", *args, cwd=tmp_path, env=env, stdout=asyncio.subprocess.PIPE
        )
        out, _ = await proc.communicate()
        assert proc.returncode == 0
        return out.decode().strip()

    await git("init", "-q")
    (tmp_path / "a.cfg").write_text("old\n")
    await git("add", "-A")
    await git("commit", "-q", "-m", "first")
    first = await git("rev-parse", "HEAD")
    (tmp_path / "a.cfg").write_text("new\n")
    (tmp_path / "b.cfg").write_text("added\n")
    await git("add", "-A")
    await git("commit", "-q", "-m", "second")

    at_first = await git_ops.list_tree(tmp_path, rev=first)
    at_head = await git_ops.list_tree(tmp_path)
    old_file = await git_ops.read_file_content(tmp_path, "a.cfg", rev=first)

    assert [e["name"] for e in at_first] == ["a.cfg"]
    assert sorted(e["name"] for e in at_head) == ["a.cfg", "b.cfg"]
    assert old_file["content"] == "old\n"


@pytest.mark.asyncio
async def test_read_file_content_too_large(tmp_path):
    big = b"x" * (1_048_577)

    async def fake_run_raw(args, cwd=None, env=None, timeout=5):
        return big

    async def fake_run_git(args, cwd=None, env=None, timeout=5):
        if args[0] == "ls-tree":
            return f"100644 blob abc123 {len(big)}\t{args[-1]}"
        return ""

    with (
        patch("apps.api.services.git_ops._run_git_raw", new=fake_run_raw),
        patch("apps.api.services.git_ops._run_git", new=fake_run_git),
    ):
        with pytest.raises(git_ops.GitOperationError):
            await git_ops.read_file_content(tmp_path, "big.bin")


@pytest.mark.asyncio
async def test_resolve_auth_env_https_token(monkeypatch):
    class Repo:
        auth_secret_ref = "token-value"
        ssh_key_secret_ref = None

    # TemplateResolver.resolve_string just returns the input in production,
    # so we patch TemplateResolver.resolve_string to return the token
    monkeypatch.setattr(git_ops.TemplateResolver, "resolve_string", lambda self, s: s)
    env, cleanup = await git_ops.resolve_auth_env(Repo())
    assert env.get("GIT_CONFIG_COUNT") == "1"
    assert env.get("GIT_CONFIG_KEY_0") == "http.extraHeader"
    # Should use Basic auth with x-access-token username
    header_val = env.get("GIT_CONFIG_VALUE_0", "")
    assert header_val.startswith("Authorization: Basic ")
    decoded = base64.b64decode(header_val.split("Basic ")[1]).decode()
    assert decoded == "x-access-token:token-value"
    cleanup()


@pytest.mark.asyncio
async def test_resolve_auth_env_ssh_key_creates_temp_file(monkeypatch):
    class Repo:
        auth_secret_ref = None
        ssh_key_secret_ref = "ssh-KEY"

    monkeypatch.setattr(git_ops.TemplateResolver, "resolve_string", lambda self, s: s)

    # Mock ssh-keygen validation (test key is not a real PEM)
    async def _fake_subprocess(*args, **kwargs):
        class FakeProc:
            returncode = 0

            async def communicate(self):
                return b"ssh-rsa AAAA...", b""

        return FakeProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_subprocess)
    env, cleanup = await git_ops.resolve_auth_env(Repo())
    assert "GIT_SSH_COMMAND" in env
    # extract path from -i argument
    cmd = env["GIT_SSH_COMMAND"]
    assert "-i" in cmd
    parts = cmd.split()
    key_path = parts[parts.index("-i") + 1]
    # verify temp file exists before cleanup
    assert os.path.isfile(key_path)
    # run cleanup and verify file is removed
    cleanup()
    assert not os.path.exists(key_path)


# -- _normalize_ssh_key tests --

# Build the PEM header/footer at runtime to avoid triggering gitleaks'
# ``private-key`` rule which flags any literal "BEGIN …PRIVATE KEY" string.
_PEM_TYPE = "OPENSSH PRIVATE KEY"
_HEADER = f"-----BEGIN {_PEM_TYPE}-----"
_FOOTER = f"-----END {_PEM_TYPE}-----"
VALID_PEM = f"{_HEADER}\nfakedata\n{_FOOTER}\n"


def test_normalize_ssh_key_valid_pem():
    """Already-valid PEM is returned as-is."""
    result = git_ops._normalize_ssh_key(VALID_PEM)
    assert result == VALID_PEM.encode()


def test_normalize_ssh_key_escaped_newlines():
    """Literal \\n sequences are converted to real newlines."""
    escaped = VALID_PEM.replace("\n", "\\n")
    result = git_ops._normalize_ssh_key(escaped)
    assert result == VALID_PEM.encode()


def test_normalize_ssh_key_base64_encoded():
    """Base64-wrapped PEM is decoded."""
    import base64

    encoded = base64.b64encode(VALID_PEM.encode()).decode()
    result = git_ops._normalize_ssh_key(encoded)
    assert result == VALID_PEM.encode()


def test_normalize_ssh_key_bytes_passthrough():
    """Bytes input with valid PEM is returned directly."""
    pem_bytes = VALID_PEM.encode()
    result = git_ops._normalize_ssh_key(pem_bytes)
    assert result == pem_bytes


def test_normalize_ssh_key_ensures_trailing_newline():
    """PEM without trailing newline gets one appended."""
    no_trail = VALID_PEM.rstrip("\n")
    result = git_ops._normalize_ssh_key(no_trail)
    assert result.endswith(b"\n")
    assert result.startswith(b"-----BEGIN")


def test_normalize_ssh_key_strips_carriage_returns():
    """Windows \\r\\n line endings are converted to \\n."""
    crlf_pem = VALID_PEM.replace("\n", "\r\n")
    result = git_ops._normalize_ssh_key(crlf_pem)
    assert b"\r" not in result
    assert result == VALID_PEM.encode()


def test_normalize_ssh_key_spaces_instead_of_newlines():
    """PEM stored with spaces instead of newlines (Vault single-line) is re-wrapped."""
    # Simulate Vault storing key with spaces instead of newlines
    space_pem = VALID_PEM.replace("\n", " ").strip()
    result = git_ops._normalize_ssh_key(space_pem)
    assert result.startswith(f"{_HEADER}\n".encode())
    assert result.endswith(f"{_FOOTER}\n".encode())
    assert b"  " not in result  # no double spaces
    # Body should be on its own line(s), not on header line
    lines = result.decode().strip().split("\n")
    assert lines[0] == _HEADER
    assert lines[-1] == _FOOTER
    assert len(lines) >= 3  # header + at least 1 body line + footer


# -- organization confinement of secret refs --


class _RecordingBackend:
    def __init__(self) -> None:
        self.reads: list[str] = []

    def read(self, path: str):
        self.reads.append(path)
        return {"pem": VALID_PEM}


class _SlugDb:
    """Stands in for the session: ``scalar()`` answers the owning-slug query."""

    def __init__(self, slug: str) -> None:
        self._slug = slug

    async def scalar(self, _statement):
        return self._slug


def _repo(org_id: str, ssh_key_secret_ref: str) -> SimpleNamespace:
    return SimpleNamespace(
        org_id=org_id, auth_secret_ref=None, ssh_key_secret_ref=ssh_key_secret_ref
    )


def _db(slug: str) -> AsyncSession:
    """The fake session, typed as the real one for the call signature."""
    return cast(AsyncSession, _SlugDb(slug))


async def _fake_keygen(*args, **kwargs):
    class FakeProc:
        returncode = 0

        async def communicate(self):
            return b"ssh-ed25519 AAAA", b""

    return FakeProc()


@pytest.fixture
def scoped_git_auth(monkeypatch):
    backend = _RecordingBackend()

    async def _fake_backends(_db, _refs):
        return {"fake": backend}

    async def _no_shared_org(_db):
        return None

    monkeypatch.setattr(git_ops, "get_backend_clients", _fake_backends)
    monkeypatch.setattr("apps.api.services.shared_org.resolve_shared_org", _no_shared_org)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_keygen)
    return backend


@pytest.mark.asyncio
async def test_resolve_auth_env_refuses_a_ref_outside_the_owning_org(scoped_git_auth):
    repo = _repo("org-a", "{{ secret('fake://orgs/b/secrets/deploy/pem') }}")

    with pytest.raises(git_ops.GitAuthError, match="organization namespace"):
        await git_ops.resolve_auth_env(repo, db=_db("a"))

    # Denied before any backend I/O: the path must never act as an existence oracle.
    assert scoped_git_auth.reads == []


@pytest.mark.asyncio
async def test_resolve_auth_env_resolves_a_ref_inside_the_owning_org(scoped_git_auth):
    repo = _repo("org-a", "{{ secret('fake://orgs/a/secrets/deploy/pem') }}")

    env, cleanup = await git_ops.resolve_auth_env(repo, db=_db("a"))
    try:
        assert "GIT_SSH_COMMAND" in env
        assert scoped_git_auth.reads == ["orgs/a/secrets/deploy"]
    finally:
        cleanup()


@pytest.mark.asyncio
async def test_resolve_auth_env_refuses_a_path_outside_orgs_for_another_org(scoped_git_auth):
    """Paths outside ``orgs/`` belong to the default organization."""
    repo = _repo("org-a", "{{ secret('fake://deploy/keys/pem') }}")

    with pytest.raises(git_ops.GitAuthError, match="only the default organization"):
        await git_ops.resolve_auth_env(repo, db=_db("a"))

    assert scoped_git_auth.reads == []


@pytest.mark.asyncio
async def test_resolve_auth_env_resolves_a_path_outside_orgs_for_the_default_org(scoped_git_auth):
    repo = _repo(DEFAULT_ORG_ID, "{{ secret('fake://deploy/keys/pem') }}")

    env, cleanup = await git_ops.resolve_auth_env(repo, db=_db("default"))
    try:
        assert "GIT_SSH_COMMAND" in env
        assert scoped_git_auth.reads == ["deploy/keys"]
    finally:
        cleanup()


@pytest.mark.asyncio
async def test_resolve_auth_env_admits_the_shared_org_only_for_its_own_repos(
    scoped_git_auth, monkeypatch
):
    async def _shared_is_b(_db):
        return ("org-b", "b")

    monkeypatch.setattr("apps.api.services.shared_org.resolve_shared_org", _shared_is_b)
    # Pin the admission rule: under "always" every owner would be admitted.
    monkeypatch.setattr(get_settings(), "shared_org_secret_scope", "shared_resources")
    ref = "{{ secret('fake://orgs/b/secrets/deploy/pem') }}"

    with pytest.raises(git_ops.GitAuthError, match="organization namespace"):
        await git_ops.resolve_auth_env(_repo("org-a", ref), db=_db("a"))
    assert scoped_git_auth.reads == []

    env, cleanup = await git_ops.resolve_auth_env(_repo("org-b", ref), db=_db("b"))
    try:
        assert "GIT_SSH_COMMAND" in env
        assert scoped_git_auth.reads == ["orgs/b/secrets/deploy"]
    finally:
        cleanup()


# -- env()/file() are platform-only: git repositories are org content --


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,ref",
    [
        ("auth_secret_ref", "{{ env('HEGEMONY_WORKER_CLIENT_SECRET') }}"),
        ("ssh_key_secret_ref", "{{ file('hegemony_vault_worker_secret_id') }}"),
    ],
)
@pytest.mark.parametrize("with_db", [True, False])
async def test_resolve_auth_env_refuses_env_and_file(
    scoped_git_auth, monkeypatch, tmp_path, field, ref, with_db
):
    """The API's own environment and secrets directory never reach a git remote."""
    monkeypatch.setenv("HEGEMONY_WORKER_CLIENT_SECRET", "worker-client-secret-value")
    (tmp_path / "hegemony_vault_worker_secret_id").write_text("approle-secret")
    monkeypatch.setattr(get_settings(), "secrets_dir", str(tmp_path))
    repo = SimpleNamespace(org_id="org-a", auth_secret_ref=None, ssh_key_secret_ref=None)
    setattr(repo, field, ref)

    with pytest.raises(git_ops.GitAuthError, match="only available in platform") as raised:
        await git_ops.resolve_auth_env(repo, db=_db("a") if with_db else None)

    assert "worker-client-secret-value" not in str(raised.value)
    assert "approle-secret" not in str(raised.value)


@pytest.mark.asyncio
async def test_repository_symlinks_check_out_as_plain_files(tmp_path):
    """A committed symlink lands in the work tree as a file holding the link text."""
    repo = tmp_path / "repo"
    repo.mkdir()
    env = git_ops._base_env()

    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=repo, env=env, check=True, capture_output=True)

    git("init", "-q")
    (repo / "link").symlink_to("/etc")
    git("add", "link")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "link")
    (repo / "link").unlink()

    await git_ops._run_git(["checkout", "--", "link"], cwd=repo)

    assert not (repo / "link").is_symlink()
    assert (repo / "link").read_text() == "/etc"


def _remote_with_symlinks(tmp_path, monkeypatch):
    """A bare remote whose branch holds symlinks, and a clone of it made the way the
    platform makes one.

    Local file transport is allowed for these tests only, by appending a later
    `-c` to the platform's git arguments.
    """
    original_args = git_ops._base_git_args
    monkeypatch.setattr(
        git_ops, "_base_git_args", lambda: original_args() + ["-c", "protocol.file.allow=always"]
    )
    env = git_ops._base_env()
    seed = tmp_path / "seed"
    (seed / "flows" / "f" / "attachments").mkdir(parents=True)

    def git(cwd, *args: str) -> str:
        return subprocess.run(
            ["git", "-c", "protocol.file.allow=always", *args],
            cwd=cwd,
            env=env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    git(seed, "init", "-q", "-b", "main")
    (seed / "flows" / "f" / "flow.yaml").symlink_to("/etc/passwd")
    (seed / "flows" / "f" / "attachments" / "a.txt").symlink_to("/etc/hostname")
    (seed / "untouched").symlink_to("/etc")
    git(seed, "add", "-A")
    git(seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "seed")
    remote = tmp_path / "remote.git"
    git(tmp_path, "clone", "-q", "--bare", str(seed), str(remote))
    return remote, git


def _modes(git, remote) -> dict[str, str]:
    out = git(remote, "ls-tree", "-r", "main")
    return {line.split("\t")[1]: line.split()[0] for line in out.splitlines()}


@pytest.mark.asyncio
async def test_flow_push_commits_written_files_as_regular_files(tmp_path, monkeypatch):
    """Files the exporter writes over a checked-out symlink are committed as files."""
    from apps.api.services.sync.serialization.layouts.exploded import write_flow_exploded
    from apps.api.services.sync.transport import git as transport

    remote, git = _remote_with_symlinks(tmp_path, monkeypatch)
    work = tmp_path / "work"
    await git_ops._run_git(["clone", "-q", "--branch", "main", str(remote), str(work)])

    written = write_flow_exploded(
        work,
        flow_name="f",
        flow_definition={"nodes": []},
        attachments={"a.txt": b"hello"},
        git_path="flows/f",
    )
    await transport.stage_all(work, written_paths=written)
    assert await transport.commit_staged(work, "push")
    await transport.push_head(work, "main")

    modes = _modes(git, remote)
    assert modes["flows/f/flow.yaml"] == "100644"
    assert modes["flows/f/attachments/a.txt"] == "100644"
    assert modes["untouched"] == "120000"
    assert git(remote, "show", "main:flows/f/attachments/a.txt") == "hello"


@pytest.mark.asyncio
async def test_write_files_and_push_commits_regular_files(tmp_path, monkeypatch):
    remote, git = _remote_with_symlinks(tmp_path, monkeypatch)
    work = tmp_path / "work"
    await git_ops._run_git(["clone", "-q", "--branch", "main", str(remote), str(work)])

    await git_ops.write_files_and_push(work, {"flows/f/flow.yaml": b"name: f\n"}, "push", "main")

    modes = _modes(git, remote)
    assert modes["flows/f/flow.yaml"] == "100644"
    assert modes["untouched"] == "120000"
    assert git(remote, "show", "main:flows/f/flow.yaml") == "name: f\n"


@pytest.mark.asyncio
async def test_api_backends_are_built_off_the_event_loop(db_session, monkeypatch) -> None:
    """A backend config can read another backend's secret over a blocking client."""
    import threading
    from uuid import uuid4

    import packages.core.secret_backends.registry as backend_registry
    from apps.api.models import SecretBackend

    db_session.add(
        SecretBackend(
            id=uuid4(),
            tag=f"tag_{uuid4().hex[:8]}",
            scheme="vault",
            name="Vault",
            type="vault",
            is_default=False,
            enabled=True,
            read_only=False,
            config={"url": "https://vault.example"},
        )
    )
    await db_session.commit()
    built_on: list[threading.Thread] = []

    def build_backend(backend_type, config):
        built_on.append(threading.current_thread())
        return object()

    monkeypatch.setattr(backend_registry, "build_backend", build_backend)

    backends = await git_ops.get_backend_clients(db_session, ["{{ secret('vault://git/token') }}"])

    assert set(backends) == {"vault"}
    assert built_on and built_on[0] is not threading.main_thread()
