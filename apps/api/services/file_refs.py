# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""File references: a file-repository file named by repository and path.

A reference is ``{"repository": "<repository name>", "path": "<folder>/<file>"}``.
A file in the repository's root has its file name as its path. Unlike a file
id, a reference reads well in a flow, travels between instances with
Configuration Exchange, and keeps working when a file is uploaded again under
the same name.

Who uses it:

- the ``files.repository_file`` run-form field (its value is a reference, or a
  list of them);
- the download steps' ``file`` setting, through the internal file-link API
  (:mod:`apps.api.services.file_links`);
- the guard that refuses to delete a file a flow still names
  (:func:`definition_references_file_ref`).

A reference is looked up in the organization's own repositories first, then in
the shared organization's. Two live files with the same name in the same
folder make the reference ambiguous, and it is refused rather than guessed.
"""

from __future__ import annotations

import ast
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any, cast
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import FileRepository, StoredFile
from .shared_org import resolve_shared_org_id

#: Longest path a reference may carry: a 500-character folder, a slash and a
#: 255-character file name.
MAX_PATH_LENGTH = 756
#: Longest repository name (the column's length).
MAX_REPOSITORY_LENGTH = 255


#: The form field type that takes file references.
REPOSITORY_FILE_FIELD_TYPE = "files.repository_file"


class FileRefError(ValueError):
    """A reference that is malformed, names no file, or names more than one."""


@dataclass(frozen=True)
class FileRef:
    """A file named by repository and path."""

    repository: str
    path: str

    @property
    def folder(self) -> str:
        """The folder part of the path ("" for the repository root)."""
        return self.path.rpartition("/")[0]

    @property
    def filename(self) -> str:
        """The file name part of the path."""
        return self.path.rpartition("/")[2]

    def as_value(self) -> dict[str, str]:
        """The reference as a run input gives it to steps."""
        return {
            "repository": self.repository,
            "path": self.path,
            "folder": self.folder,
            "filename": self.filename,
        }

    def __str__(self) -> str:
        return f"{self.repository}: {self.path}"


def _normalize_path(path: str) -> str:
    """``path`` without surrounding slashes; refuses what no stored file can have."""
    if any(ch in path for ch in ("\\", "\x00")):
        raise FileRefError("A file path must not contain a backslash or a NUL character")
    # Only slashes are trimmed: a stored file name may end in a space, and
    # the path must still name that file.
    trimmed = path.strip("/")
    if not trimmed.strip():
        raise FileRefError("A file reference needs a path: the folder and the file name")
    segments = trimmed.split("/")
    if any(segment in ("", ".", "..") for segment in segments):
        raise FileRefError(
            f"File path {path!r} has an empty, '.' or '..' part; "
            "write it as folder/subfolder/file-name"
        )
    if len(trimmed) > MAX_PATH_LENGTH:
        raise FileRefError(f"A file path may be at most {MAX_PATH_LENGTH} characters long")
    return trimmed


def parse_file_ref(value: Any) -> FileRef:
    """The reference ``value`` holds: a dict, or a JSON text of one.

    Keys other than ``repository`` and ``path`` are ignored, so a resolved
    form value (which adds ``folder`` and ``filename``) is a reference too.

    Raises:
        FileRefError: When ``value`` is not a reference.
    """
    if isinstance(value, str):
        text = value.strip()
        if not text.startswith("{"):
            raise FileRefError(
                'A file reference is {"repository": "<name>", "path": "<folder>/<file>"}'
            )
        try:
            value = json.loads(text)
        except ValueError as exc:
            raise FileRefError(f"A file reference is not valid JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise FileRefError(
            'A file reference is {"repository": "<name>", "path": "<folder>/<file>"}'
        )
    repository = value.get("repository")
    path = value.get("path")
    if not isinstance(repository, str) or not repository.strip():
        raise FileRefError("A file reference needs the repository's name")
    if not isinstance(path, str):
        raise FileRefError("A file reference needs a path: the folder and the file name")
    repository = repository.strip()
    if len(repository) > MAX_REPOSITORY_LENGTH:
        raise FileRefError(
            f"A repository name may be at most {MAX_REPOSITORY_LENGTH} characters long"
        )
    return FileRef(repository=repository, path=_normalize_path(path))


def looks_like_file_ref(value: Any) -> bool:
    """Whether ``value`` is shaped like a reference (both keys, as text)."""
    return (
        isinstance(value, dict)
        and isinstance(value.get("repository"), str)
        and isinstance(value.get("path"), str)
    )


def is_within_folder(ref: FileRef, folder: str, *, include_subfolders: bool = True) -> bool:
    """Whether the file ``ref`` names is in ``folder`` (or, by default, below it).

    An empty ``folder`` is the repository root: with ``include_subfolders``
    false, only files in the root itself are in it.
    """
    wanted = folder.strip().strip("/")
    if not include_subfolders:
        return ref.folder == wanted
    if not wanted:
        return True
    return ref.folder == wanted or ref.folder.startswith(f"{wanted}/")


def _folder_expr() -> Any:
    return StoredFile.folder_path


async def readable_repository(db: AsyncSession, org_id: UUID, name: str) -> FileRepository | None:
    """The repository called ``name``: the organization's own, else the shared one's."""
    own = (
        await db.execute(
            select(FileRepository).where(
                FileRepository.org_id == org_id, FileRepository.name == name
            )
        )
    ).scalar_one_or_none()
    if own is not None:
        return own
    shared_org_id = await resolve_shared_org_id(db, exclude_org_id=org_id)
    if shared_org_id is None:
        return None
    return (
        await db.execute(
            select(FileRepository).where(
                FileRepository.org_id == shared_org_id, FileRepository.name == name
            )
        )
    ).scalar_one_or_none()


async def resolve_file_ref(
    db: AsyncSession, org_id: UUID, ref: FileRef
) -> tuple[StoredFile, FileRepository]:
    """The live file ``ref`` names, as the organization ``org_id`` may read it.

    Raises:
        FileRefError: No such repository or file, or more than one file
            matches.
    """
    repository = await readable_repository(db, org_id, ref.repository)
    if repository is None:
        raise FileRefError(f"No file repository named {ref.repository!r}")
    folder_expr = _folder_expr()
    query = select(StoredFile).where(
        StoredFile.file_repository_id == repository.id,
        StoredFile.org_id == repository.org_id,
        StoredFile.deleted_at.is_(None),
        StoredFile.filename == ref.filename,
    )
    if ref.folder:
        query = query.where(folder_expr == ref.folder)
    else:
        query = query.where(or_(folder_expr.is_(None), folder_expr == ""))
    # Two are enough to tell "one" from "more than one".
    matches = list((await db.execute(query.limit(2))).scalars())
    if not matches:
        raise FileRefError(f"No file {ref.path!r} in file repository {ref.repository!r}")
    if len(matches) > 1:
        raise FileRefError(
            f"More than one file is stored as {ref.path!r} in file repository "
            f"{ref.repository!r}; delete or move the extra copies so the path names one file"
        )
    return matches[0], repository


#: The keys of a resolved ``files.repository_file`` value, as
#: ``(name, description, type)``: the reference, then what the file repository
#: knows about the file when the run is created. The names match the download
#: steps' output, so ``inputs.<field>.size_bytes`` and
#: ``steps.<id>.output.size_bytes`` mean the same.
FILE_VALUE_FIELDS: tuple[tuple[str, str, str], ...] = (
    ("repository", "Name of the file repository", "string"),
    ("path", "Path of the file in the repository (folder and name)", "string"),
    ("folder", "Folder of the file (empty for the repository root)", "string"),
    ("filename", "Name of the file", "string"),
    ("file_id", "Id of the stored file", "string"),
    ("repository_id", "Id of the file repository", "string"),
    ("size_bytes", "Size of the file in bytes", "int"),
    ("sha256", "SHA-256 of the file", "string"),
    ("md5", "MD5 of the file (null if not stored)", "string"),
    ("sha512", "SHA-512 of the file (null if not stored)", "string"),
    ("content_type", "Content type of the file", "string"),
    ("metadata", "Attributes of the file (the older name of attributes)", "object"),
    ("tags", "Key=value tags of the file", "object"),
    ("attributes", "Attributes of the file", "object"),
)


def file_value(stored: StoredFile, repository: FileRepository) -> dict[str, Any]:
    """The run-input value for ``stored``: its reference plus the file's details.

    The details are as the file is when the run is created. A download step
    looks the reference up again when it runs, so a file replaced in between
    can differ from them.
    """
    value: dict[str, Any] = dict(
        FileRef(repository=repository.name, path=file_path(stored)).as_value()
    )
    value.update(
        {
            "file_id": str(stored.id),
            "repository_id": str(stored.file_repository_id),
            "size_bytes": stored.size_bytes,
            "sha256": stored.sha256,
            "md5": stored.md5,
            "sha512": stored.sha512,
            "content_type": stored.content_type,
            # ``metadata`` is the name the file's attributes had before
            # ``tags`` and ``attributes``; input rules (metadata_eq) and
            # recorded runs read it, so it stays beside them.
            "metadata": dict(stored.attributes or {}),
            "tags": dict(stored.tags or {}),
            "attributes": dict(stored.attributes or {}),
        }
    )
    return value


def file_path(stored: StoredFile) -> str:
    """The path a reference uses for ``stored``: its folder, a slash and its name."""
    folder = (stored.folder_path or "").strip("/")
    return f"{folder}/{stored.filename}" if folder else stored.filename


def _valid_ref(value: object) -> FileRef | None:
    """The reference ``value`` is, or None when it is not a valid one.

    Something shaped like a reference that is not valid is no match; the walk
    in :func:`iter_file_refs` still goes on inside it.
    """
    if not looks_like_file_ref(value):
        return None
    try:
        return parse_file_ref(value)
    except FileRefError:
        return None


def _structure_of_text(text: str) -> object:
    """What ``text`` holds as JSON, else as a Python literal; None if neither.

    The step SDK reads a file setting the same two ways.
    """
    try:
        return json.loads(text)
    except RecursionError:
        return None
    except ValueError:
        pass
    try:
        return ast.literal_eval(text)
    except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
        return None


def iter_file_refs(definition: object) -> Iterator[FileRef]:
    """Every file reference anywhere in ``definition``.

    A reference can sit in a step's settings, a form field's default, or a
    list of either, so the whole JSON document is walked. A reference stored
    as text counts too: JSON (``'{"repository": ..., "path": ...}'`` or a
    list of them), as run creation and the steps read it, or a Python
    literal (``"{'repository': ..., 'path': ...}"``), which the step SDK also
    reads. Something shaped like a reference that is not a valid one is not
    a match, and the walk goes on inside it.
    """
    if isinstance(definition, str):
        text = definition.strip()
        # Not a test for the literal keys: the text may spell them with escapes.
        if (text[:1], text[-1:]) in (("{", "}"), ("[", "]")):
            parsed = _structure_of_text(text)
            if isinstance(parsed, (dict, list, tuple)):
                yield from iter_file_refs(list(parsed) if isinstance(parsed, tuple) else parsed)
        return
    if isinstance(definition, dict):
        ref = _valid_ref(definition)
        if ref is not None:
            yield ref
        for value in definition.values():
            yield from iter_file_refs(value)
    elif isinstance(definition, list):
        for item in definition:
            yield from iter_file_refs(item)


def definition_references_file_ref(
    definition: object, repository_names: set[str], path: str
) -> bool:
    """Whether a reference anywhere in ``definition`` names the file at ``path``.

    ``repository_names`` holds the names the file's repository may be called
    by (it is one name; a set keeps the call cheap for callers).
    """
    return any(
        ref.repository in repository_names and ref.path == path
        for ref in iter_file_refs(definition)
    )


def iter_field_repository_limits(definition: object) -> Iterator[str]:
    """The repository each repository-file form field in ``definition`` is limited to.

    A field is stored as an interface node (``field_type``) or a compiled
    field (``type``), its limit in its ``config``.
    """
    if isinstance(definition, dict):
        node = cast("dict[str, Any]", definition)
        kind = node.get("field_type", node.get("type"))
        config = node.get("config")
        if kind == REPOSITORY_FILE_FIELD_TYPE and isinstance(config, dict):
            limit = config.get("repository")
            if isinstance(limit, str) and limit.strip():
                yield limit.strip()
        for value in definition.values():
            yield from iter_field_repository_limits(value)
    elif isinstance(definition, list):
        for item in definition:
            yield from iter_field_repository_limits(item)


def definition_names_repository(definition: object, repository_name: str) -> bool:
    """Whether ``definition`` names the repository ``repository_name``.

    By a file reference anywhere in it, or as the repository a
    repository-file form field is limited to.
    """
    return any(ref.repository == repository_name for ref in iter_file_refs(definition)) or any(
        limit == repository_name for limit in iter_field_repository_limits(definition)
    )


def text_fragments(value: str) -> list[tuple[str, ...]]:
    """How ``value`` can appear in a flow definition's JSON text.

    Each fragment is a tuple of pieces that appear in that order, with
    anything between them: a LIKE pre-filter matching any fragment lets every
    reference through to the exact check.

    A reference may be stored as JSON text, and a list of such text as JSON
    text again, so a quote or a backslash in ``value`` can be escaped any
    number of times. ``value`` is therefore split at those characters, and the
    escapes may fill the gaps. Text may also spell any character with an
    escape (JSON's ``\\uXXXX`` or ``\\/``, a Python literal's ``\\x46`` or
    octal); such text is stored with its backslash escaped, so any definition
    holding a backslash in a value is let through too.
    """
    pieces = tuple(piece for piece in re.split(r'["\\]+', value) if piece) or ("",)
    return [pieces, *((escape,) for escape in _ESCAPES_IN_JSON_TEXT)]


# How a backslash in a value (the start of any escape in JSON or
# Python-literal text stored inside a definition) appears in the
# definition's own JSON text: escaped once more.
_ESCAPES_IN_JSON_TEXT = ("\\\\",)
