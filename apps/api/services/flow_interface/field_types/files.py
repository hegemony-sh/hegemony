# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The ``files.repository_file`` field: a file picked from the file repositories.

The value names a file by its repository and path
(:mod:`apps.api.services.file_refs`), not by id::

    {"repository": "Internal object storage", "path": "firmware/cat9k.bin"}

With ``multiple: true`` the value is a list of them. Run creation checks that
each file exists and that the run's organization may read it, and gives steps
the reference with the file's details added (``file_refs.FILE_VALUE_FIELDS``:
folder, file name, size, checksums, content type, tags and attributes, as at run
creation), so ``{{ inputs.firmware.filename }}`` and
``{{ inputs.firmware.size_bytes }}`` work. A download step takes the value as its
``file`` setting (``{{ inputs.firmware }}``).

Config:

- ``multiple`` - a list of files rather than one;
- ``repository`` - only files of the repository with this name;
- ``folder`` - only files in this folder or, unless ``include_subfolders`` is
  false, a folder below it;
- ``include_subfolders`` - whether files in folders below ``folder`` may be
  picked (default true); false with no folder allows only the repository
  root;
- ``folder_from`` / ``repository_from`` - set by the compiler from a
  "Filter options" edge: the id of the field whose value names a folder below
  ``folder`` (or the repository). An empty value adds no limit.
- ``validations`` - rules on the picked files (see
  :mod:`apps.api.services.flow_interface.validation`): how many, and each
  file's name, extension, size, content type, attributes and checksums.
"""

from __future__ import annotations

import json
from typing import Any

from packages.core.templates import contains_jinja

from ....schemas import FieldTypeCapabilities, FieldTypeManifest
from ...file_refs import (
    REPOSITORY_FILE_FIELD_TYPE,
    FileRef,
    FileRefError,
    file_value,
    is_within_folder,
    looks_like_file_ref,
    parse_file_ref,
    resolve_file_ref,
)
from ..base import FieldType, RequestContext
from ..validation import validate_field_value, validate_rule_definitions
from .core import build_op_specs

#: Most files one field may name: each is looked up when the run is created.
MAX_FILES = 100

_FILE_OP_LABELS: dict[str, tuple[str, str]] = {
    "count_eq": ("# files =", "number"),
    "count_gte": ("# files ≥", "number"),
    "count_lte": ("# files ≤", "number"),
    "name_regex": ("file name matches regex", "regex"),
    "ext_in": ("extension is one of", "text"),
    "size_lte": ("size ≤ (MB)", "number"),
    "size_gte": ("size ≥ (MB)", "number"),
    "content_type_eq": ("content type is", "text"),
    "metadata_eq": ("attribute value equals", "text"),
    "has_md5": ("has an MD5 checksum", "none"),
    "has_sha512": ("has a SHA-512 checksum", "none"),
}

_FILE_OP_OPERANDS: dict[str, dict[str, str]] = {
    "ext_in": {"operand_label": "Extensions"},
    "size_lte": {"operand_label": "Size (MB)"},
    "size_gte": {"operand_label": "Size (MB)"},
    "name_regex": {"operand_label": "Pattern"},
    "metadata_eq": {
        "operand_label": "Attribute",
        "operand2_label": "Value",
        "operand2_kind": "text",
    },
}


def _has_template(value: Any) -> bool:
    """Whether the part of ``value`` that names a file holds a template.

    Only ``repository`` and ``path`` count: other keys of a reference are
    ignored by everything that reads it, so a template there defers nothing.
    """
    if isinstance(value, str):
        return contains_jinja(value)
    if isinstance(value, dict):
        return any(
            isinstance(value.get(key), str) and contains_jinja(value[key])
            for key in ("repository", "path")
        )
    if isinstance(value, list):
        return any(_has_template(item) for item in value)
    return False


def _is_looked_up(value: Any) -> bool:
    """Whether ``value`` is a file the API looked up (it carries the file's details)."""
    return isinstance(value, dict) and isinstance(value.get("file_id"), str)


def _reference_only(value: Any) -> Any:
    """A looked-up file's reference without its details; anything else as it is."""
    if not _is_looked_up(value):
        return value
    return {key: value[key] for key in ("repository", "path", "folder", "filename")}


def _restriction(definition: dict[str, Any], key: str) -> str:
    value = definition.get(key) if isinstance(definition, dict) else None
    return value.strip() if isinstance(value, str) else ""


def _folder_problem(folder: str) -> str | None:
    """Why ``folder`` is not a folder path, or None when it is one."""
    trimmed = folder.strip().strip("/")
    if not trimmed:
        return None
    parts = trimmed.split("/")
    if any(part in ("", ".", "..") for part in parts) or "\\" in folder:
        return "folder must be a folder path such as firmware/iosxe"
    return None


def _linked_text(values: dict[str, Any], field_id: str, setting: str) -> str | None:
    """The text field ``field_id`` gives a linked setting; None when it gives none.

    Raises:
        ValueError: The field holds several values or something that is not text.
    """
    linked = values.get(field_id)
    if isinstance(linked, list):
        # A multi-select holding one value (or none) still names one folder.
        if len(linked) > 1:
            raise ValueError(
                f"The {setting} comes from field '{field_id}', which must hold one value, "
                "not several"
            )
        linked = linked[0] if linked else None
    if linked is None or (isinstance(linked, str) and not linked.strip()):
        return None
    if isinstance(linked, dict | bool):
        raise ValueError(f"The {setting} comes from field '{field_id}', which must hold text")
    text = str(linked).strip()
    # A template is rendered by the worker, so the limit it would set is not
    # known here; the download step checks the file when it runs.
    return None if contains_jinja(text) else text


class RepositoryFileField(FieldType):
    """A file (or files) from the file repositories, named by repository and path."""

    type_id = REPOSITORY_FILE_FIELD_TYPE

    def manifest(self) -> FieldTypeManifest:
        """Return the Repository file manifest."""
        return FieldTypeManifest(
            type=self.type_id,
            label="Repository file",
            category="Files",
            icon="file",
            capabilities=FieldTypeCapabilities(
                supports_multiple=True,
                supports_default=True,
                supports_validation=True,
                validation_ops=build_op_specs(self.type_id, _FILE_OP_LABELS, _FILE_OP_OPERANDS),
            ),
            default_config={"multiple": False},
        )

    def validate_definition(self, definition: dict[str, Any]) -> list[str]:
        """Check ``multiple``, ``repository``, ``folder`` and the validation rules."""
        config = definition if isinstance(definition, dict) else {}
        errors: list[str] = validate_rule_definitions(self.type_id, config)
        if "multiple" in config and not isinstance(config["multiple"], bool):
            errors.append("multiple must be true or false")
        if "include_subfolders" in config and not isinstance(config["include_subfolders"], bool):
            errors.append("include_subfolders must be true or false")
        for key in ("repository", "folder", "folder_from", "repository_from"):
            value = config.get(key)
            if value is not None and not isinstance(value, str):
                errors.append(f"{key} must be text")
        folder = config.get("folder")
        folder_problem = _folder_problem(folder) if isinstance(folder, str) else None
        if folder_problem:
            errors.append(folder_problem)
        return errors

    def finalize_value(self, value: Any) -> Any:
        """A list the worker renders keeps only each looked-up file's reference.

        A list with a templated reference is rendered by the worker, so the
        details of the other files (metadata an uploader wrote) are dropped
        here, after the validation rules have checked them.
        """
        if isinstance(value, list) and any(not _is_looked_up(item) for item in value):
            return [_reference_only(item) for item in value]
        return value

    def validate_default(self, default_value: Any, definition: dict[str, Any]) -> list[str]:
        """Check the default file(s) against the field's limits and rules.

        Only what is known without the database: the reference's shape, the
        number of files, the repository and folder limits, and the rules on the
        file name and count. A default with a template is left to the run.
        """
        config = definition if isinstance(definition, dict) else {}
        if default_value is None or default_value == [] or _has_template(default_value):
            return []
        items = default_value if isinstance(default_value, list) else [default_value]
        if len(items) > 1 and not config.get("multiple"):
            return ["the default names several files, but the field takes one"]
        refs: list[FileRef] = []
        for item in items:
            try:
                refs.append(parse_file_ref(item))
            except FileRefError as exc:
                return [f"the default is not a file reference: {exc}"]
        problems: list[str] = []
        for ref in refs:
            try:
                self._check_restrictions(ref, config)
            except ValueError as exc:
                problems.append(f"the default {exc}")
        values = [ref.as_value() for ref in refs]
        for message in validate_field_value(
            field_type=self.type_id,
            config=config,
            value=values if config.get("multiple") else values[0],
            values={},
            variables={},
        ):
            problems.append(f"the default breaks a validation rule: {message}")
        return problems

    def link_definition(self, definition: dict[str, Any], values: dict[str, Any]) -> dict[str, Any]:
        """Fill the folder and repository limits from the fields they come from.

        ``folder_from`` names a folder below ``folder``; ``repository_from``
        names the repository. An empty value adds no limit.

        Raises:
            ValueError: The other field holds several values, something that is
                not text, or a value that is not a folder path.
        """
        config = definition if isinstance(definition, dict) else {}
        linked = dict(config)
        folder_from = config.get("folder_from")
        if isinstance(folder_from, str) and folder_from:
            sub = _linked_text(values, folder_from, "folder")
            if sub is not None:
                if problem := _folder_problem(sub):
                    raise ValueError(
                        f"The folder comes from field '{folder_from}', whose value {sub!r} "
                        f"is not a folder path: {problem}"
                    )
                base = _restriction(config, "folder").strip("/")
                sub = sub.strip("/")
                linked["folder"] = f"{base}/{sub}" if base else sub
        repository_from = config.get("repository_from")
        if isinstance(repository_from, str) and repository_from:
            repository = _linked_text(values, repository_from, "repository")
            if repository is not None:
                linked["repository"] = repository
        return linked

    def validate_value(
        self,
        value: Any,
        definition: dict[str, Any],
        values: dict[str, Any],
        variables: dict[str, Any],
    ) -> list[str]:
        """Evaluate the field's rules on the looked-up file(s)."""
        return validate_field_value(
            field_type=self.type_id,
            config=definition,
            value=value,
            values=values,
            variables=variables,
        )

    def _check_restrictions(self, ref: FileRef, definition: dict[str, Any]) -> None:
        repository = _restriction(definition, "repository")
        if repository and ref.repository != repository:
            raise ValueError(f"{ref} is not in file repository {repository!r}")
        folder = _restriction(definition, "folder").strip("/")
        include_subfolders = definition.get("include_subfolders") is not False
        # Without subfolders an empty folder means the repository root itself.
        if (folder or not include_subfolders) and not is_within_folder(
            ref, folder, include_subfolders=include_subfolders
        ):
            where = f"folder {folder!r}" if folder else "the repository root"
            raise ValueError(f"{ref} is not in {where}")

    async def _resolve_one(
        self, value: Any, definition: dict[str, Any], context: RequestContext
    ) -> Any:
        if isinstance(value, dict) and not looks_like_file_ref(value):
            # Missing a key is wrong whatever the template in the other renders to.
            raise ValueError(
                'A file reference is {"repository": "<name>", "path": "<folder>/<file>"}'
            )
        if not context.literal_value and _has_template(value):
            # Rendered on the worker; the download step checks what it names.
            # Only the reference is kept: a file id or other detail the client
            # sent would make it look like a file the API looked up, which the
            # worker keeps literal (run_input_templates.resolved_file_input_keys).
            if isinstance(value, dict):
                return {key: value[key] for key in ("repository", "path")}
            return value
        try:
            ref = parse_file_ref(value)
        except FileRefError as exc:
            raise ValueError(str(exc)) from exc
        self._check_restrictions(ref, definition)
        if context.db is not None and context.org_id is not None:
            try:
                stored, repository = await resolve_file_ref(context.db, context.org_id, ref)
            except FileRefError as exc:
                raise ValueError(str(exc)) from exc
            # The names as stored (the reference was matched exactly, so this
            # only drops surrounding slashes the submitter typed), and what the
            # repository knows about the file: size, checksums, metadata.
            return file_value(stored, repository)
        return ref.as_value()

    async def resolve_value(
        self, value: Any, definition: dict[str, Any], context: RequestContext
    ) -> Any:
        """Check every named file and return the reference(s) with folder and file name.

        Raises:
            ValueError: A value that is not a reference, a file that does not
                exist or that the organization may not read, a path naming
                more than one file, or a file outside the field's repository or
                folder.
        """
        if value is None or value == [] or (isinstance(value, str) and not value.strip()):
            return None
        config = definition if isinstance(definition, dict) else {}
        if (
            isinstance(value, str)
            and (context.literal_value or not contains_jinja(value))
            and value.strip().startswith("[")
        ):
            try:
                value = json.loads(value)
            except ValueError as exc:
                raise ValueError(f"A list of file references is not valid JSON: {exc}") from exc
            if value == []:
                # "[]" picks nothing, like [] itself: a required field says so.
                return None
        if config.get("multiple"):
            items = value if isinstance(value, list) else [value]
            if len(items) > MAX_FILES:
                raise ValueError(f"At most {MAX_FILES} files may be picked")
            resolved = [await self._resolve_one(item, config, context) for item in items]
            if any(not _is_looked_up(item) for item in resolved):
                # The worker renders this list, so it must hold nothing an
                # uploader wrote: one whose stored repository name, folder or
                # file name reads as a template cannot be in it, and
                # finalize_value drops the other files' details once the
                # validation rules have read them.
                for item in resolved:
                    if _is_looked_up(item) and (
                        contains_jinja(item["repository"]) or contains_jinja(item["path"])
                    ):
                        raise ValueError(
                            f"{item['repository']}: {item['path']} has template braces in "
                            "its repository, folder or file name, so it cannot share a "
                            "list with a reference that has a template; pick the files "
                            "separately or rename the file or repository"
                        )
            seen: set[tuple[str, str]] = set()
            unique: list[Any] = []
            for item in resolved:
                # A checked reference is a dict with both keys; a deferred
                # template is kept as given, compared as a whole.
                if (
                    isinstance(item, dict)
                    and isinstance(item.get("repository"), str)
                    and isinstance(item.get("path"), str)
                ):
                    key = (item["repository"], item["path"])
                else:
                    key = (json.dumps(item, sort_keys=True, default=str), "")
                if key not in seen:
                    seen.add(key)
                    unique.append(item)
            return unique
        if isinstance(value, list):
            if len(value) != 1:
                raise ValueError("Pick one file")
            value = value[0]
        return await self._resolve_one(value, config, context)
