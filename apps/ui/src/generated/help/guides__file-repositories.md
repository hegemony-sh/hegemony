<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
SPDX-License-Identifier: AGPL-3.0-or-later

GENERATED FILE - DO NOT EDIT. Regenerate with: task docs:generate.
Source: docs/guides/file-repositories.md (transformed for the in-app Help drawer).
-->

# File Repositories

A file repository is Hegemony's shared file store - the place for firmware
images, scripts, and other assets your flows need. It is backed by
S3-compatible object storage (the bundled Versity S3 Gateway by default),
supports folder hierarchies, and
records a SHA-256 checksum for every file.

File repositories are not the same as a flow's own **Files** tab: flow
files are small text attachments versioned with the flow, while repository
files are shared binaries available to every flow - see
[building flows](flows.md) for the former.

Repository names follow the platform's
[object name rules](../glossary.md#object-name): trimmed, not blank, at most
128 characters, no word longer than 64, and no control characters.

## Browse and organize

Pick a repository from the selector in the page header (the default one
is preselected). The folder tree on the left shows every folder and how many
files it holds; click one to open it, or use the breadcrumb bar above the
list. Drag the edge between the tree and the list to resize them. Each file
row shows its size, tags and creation date (hover the date for the exact
time). Click a file to open its detail page with its SHA-256 checksum,
source (upload or URL import), content type, folder, storage location, tags
and attributes.

Folder tools sit in the browser toolbar: **New folder**, **Rename folder**
for the current one, and **Delete folder** once it is empty. **Import from
URL** and **Upload** sit beside them. The line under the list says how many
files are shown and where.

### Work with files

Each file row has a **…** menu, which also opens when you right-click the
row:

- **Details** - open the file's detail page.
- **Download** - open the file's download link.
- **Copy file reference** - copy `{"repository": "…", "path": "folder/file"}`,
  the form a flow takes (see
  [Use repository files in flows](#use-repository-files-in-flows)).
- **Copy file ID** - copy the file's ID.
- **Edit tags…** - remove tags or add and change them.
- **Rename…** - give the file a new name in its folder. A name another
  file in the folder has is refused, and so is renaming a file a flow names
  by its path (change the flow first) or one a running step is downloading
  (rename it after the run).
- **Move…** - pick the destination in a folder tree.
- **Delete** - asks first; this cannot be undone.

Tick files to change several at once. The bar above the list offers
**Move…**, **Edit tags…** and **Delete** for all ticked files; the box in
the header ticks every file shown. If some files fail, the page names them
and the reason, and keeps just those ticked so you can try again. The
ticks clear when you open another folder, repository or search.

You can also drag a file onto a folder, in the tree or in the list (**..**
too), to move it there. Dragging a ticked file moves every ticked file. A
shared repository is read-only, so its files cannot be dragged.

Bulk download is not offered yet.

The search box above the list finds files by name. **This folder** searches
the folder you are in; **Whole repository** searches every folder and adds a
**Folder** column, whose link opens the folder a file is in. A folder lists
its newest 200 files first; **Load more files** fetches the next 200. The
file picker that flow steps and run forms open (**Browse File
Repositories...**) is the same browser, with the same search and paging.

## Add files

Files go into the folder that is open.

- **Drag files from your computer** onto the list to upload them into the
  open folder, or onto a folder in the tree to upload them there. A dropped
  folder keeps its structure: its subfolders are created under the target.
- **Upload** - pick one or more local files, optionally with tags
  (`role=firmware`) and attributes as JSON
  (`{"platform": "iosxe", "version": "17.09.01"}`).
- **Import from URL** - have the platform download the file from an
  HTTP(S) URL. You can override the filename, supply an expected
  SHA-256 (the import fails if the downloaded content does not match), and
  add tags and attributes as for an upload.

Uploads show in a panel at the bottom right: each file with its progress,
two at a time while the rest wait. **Cancel all** stops the batch; each file
can be cancelled on its own, and a failed one shows the reason and can be
retried. **Tags for this batch** sets tags on every file of the batch,
including the ones already uploaded; if saving them fails, the file says
so and can save them again. Leaving the page stops the uploads, so
the page asks first; changing folder or repository does not stop them.

Files go up in chunks of 16 MiB. When the connection drops, the browser
waits a moment, asks the API how much arrived and sends the rest; reloading
the page and adding the same file to the same folder again goes on from
where it stopped too. An upload left unfinished for
`HEGEMONY_FILE_UPLOAD_EXPIRY_HOURS` (24 by default) expires, and the
`file_upload_expiry` maintenance job removes what arrived of it. The job
also aborts any multipart upload in a repository's `.uploads/` staging prefix
that is older than that and that no upload record names (one whose record was
never saved, when the database failed as it started), so the store keeps no
parts nobody can resume. Each chunk
goes through the API to the store, so the browser never needs access to the
store itself. Scripts can use the same routes with any client of the
[tus protocol](https://tus.io/protocols/resumable-upload) (version 1.0.0):
`POST /file-repositories/{id}/uploads` starts an upload, `HEAD` on the
address it returns says the offset, `PATCH` sends the next chunk (at least
5 MiB, except the last) and `DELETE` cancels it (until every byte arrived:
then the file is being stored, and cancelling answers `409`). Upload-Metadata carries
`filename`, `folder_path`, `tags` and `attributes`; tags and attributes too
large for a header can instead go in a JSON body of the `POST`
(`{"tags": {...}, "attributes": {...}}`). When every chunk arrived but the
file could not be stored yet (the object store was unreachable), an empty
`PATCH` at the end of the upload stores it. A plain one-request upload
(`POST /file-repositories/{id}/files/upload`) still works.

A file whose content is already stored is not stored again: the panel says
where it already is. A different file under a name the folder already has is
refused (`409 Conflict`); rename one of them or pick another folder. Hegemony
1.0 accepted it; see
[Upgrading Hegemony](../operations/upgrading.md#what-works-differently) for
scripts that relied on that.

A file can be up to 4 GiB (`HEGEMONY_IMAGE_REPO_MAX_IMAGE_SIZE_BYTES`). The
UI's web server passes uploads of up to 8 GiB straight to the API, so an
administrator can raise that setting up to 8 GiB. A reverse proxy of your
own in front of the platform must allow uploads of the same size, and chunks
of resumable uploads of at least 16 MiB.

Managing files (upload, import, move, edit, delete, folder operations)
requires the admin role; browsing and downloading is open to all users.

## Tags and attributes

A file carries two kinds of data of its own, as a device does:

- **Tags** - a flat `key=value` list for grouping and finding files, such as
  `role=firmware` or `stage=golden`. A key starts with a letter or digit and
  holds only letters, digits, `_`, `.` and `-` (at most 64 characters); a
  value is text of at most 255 characters. A file has at most 64 tags.
- **Attributes** - any other facts about the file, such as its platform,
  version or minimum memory. A value can be text, a number, true or false, a
  list or an object. All of a file's attributes together take at most 256 KiB.

On the file's detail page, **Edit** in the **Tags and Attributes** card
changes them: add, change or remove one tag or attribute at a time. Saving
sends only the keys you changed, so someone editing other keys of the same
file at the same time keeps their change. The stored file itself is not
touched. The folder changes with **Move**, not here.

Renaming works through the same edit: `{"filename": "new-name.bin"}`. The
object in storage keeps its key; only the catalog name changes. The name
must be one path segment (no `/` or `\`), and the API answers 409 when the
folder already has a file of that name, a flow names the file by its path,
or a running step holds a download link to it (the link carries the name).

The file list's **Tags** column can be filtered by text. Through the API,
`GET /files?tags[role]=firmware&tags[stage]=golden` lists the files that
carry every named tag with exactly that value, and
`PATCH /files/{file_id}` makes an edit:

```json
{"tags": {"stage": "golden"}, "remove_tags": ["draft"],
 "attributes": {"min_ram_gb": 8}, "remove_attributes": ["notes"]}
```

Files stored before tags existed keep what they were uploaded with as their
attributes.

## Use repository files in flows

A flow names a repository file by its **repository and path**:

```json
{"repository": "Firmware", "path": "iosxe/17.9/cat9k_iosxe.17.09.05.SPA.bin"}
```

The path is the file's folder, a slash and its file name (just the file name
for a file in the root). A name reads well in a flow, and it still works after
the flow moves to another instance through Configuration Exchange, where file
ids differ. The repository is looked up in the organization the run belongs
to (for a shared organization's flow, the organization that runs it). The
shared organization's repository is used only when that organization has no
repository of the name; one of its own with the name hides the shared one,
even for a file only the shared one holds. If two files with the same name sit
in the same folder, the path is refused as ambiguous: delete or move the extra
copy, which stays allowed while the other copy keeps the path.

Moving a file, or renaming or moving its folder, changes its path, so it is
refused while a flow names the file by that path; the refusal lists the flows.
Change those flows first. Renaming a repository is refused the same way
while a flow names any of its files by repository name or limits a file field
to it, and so is creating, renaming or importing a repository to the name of
a shared one that this organization's flows find by that name. A flow that names the file only by id does not block
a move or a rename. Deleting a file that a flow still names, either way, is
refused.

Two steps download a repository file to a target: **Download File to Device**
(`netcli.file_download`) for network devices and **Download File to Host**
(`shell.file_download`) for Linux, Unix and Windows servers. Their **File** setting
takes the file in one of two ways:

- **Pick it in the step.** **Browse File Repositories...** opens the
  repository browser and stores the file's repository and path.
- **Let the operator pick it when the run starts.** Add a **Repository file**
  field to the flow's run form (Form tab, category *Files*) and set the step's
  **File** to that field, for example `{{ inputs.firmware }}`. The field can be
  limited to one repository or one folder (with or without the folders below
  it), and can take several files; a loop over `inputs.firmware` then runs the
  step once per file. A **Filter options** connection from another field can
  set the folder from that field's value, so a *Platform* select set to
  `cat9k` offers only the files in `firmware/cat9k`. On the field's
  **Validation** tab, rules can require an extension (such as `.bin`), a file
  name pattern, a size limit, a content type, an attribute value (for example
  `platform` equal to the *Platform* field), a stored MD5 or SHA-512 checksum,
  or a number of files.

A **Repository file** field also tells steps about the file, as it is when the
run starts: `{{ inputs.firmware.filename }}`, `folder`, `path`, `repository`,
`file_id`, `repository_id`, `size_bytes`, `sha256`, `sha512`, `md5`,
`content_type`, `tags` and `attributes` (also as `metadata`, their older
name). A field that takes several files holds a list:
`{{ inputs.firmware[0].size_bytes }}` is the first file's size. The download
step looks the file up again when it runs, so if someone replaces the file in
between, its output can differ from these values.

Each target downloads the file by itself, over HTTP or HTTPS, through a
short-lived link the platform issues for that one file. Targets need to reach
the platform (the address an administrator set as `HEGEMONY_API_EXTERNAL_URL`),
not the object store. The server step checks the file's SHA-256 on the host
itself. After the device step, add a step that verifies the file on the device.
See [Download links for targets](../features/file-repositories.md#download-links-for-targets).

A repository can instead send targets to a web server near them, such as an
object store at a remote site, so a large software image does not travel
through the platform. Set the repository's **Direct download URL**; targets
then fetch the file there without a login. See
[Direct download from the repository](../features/file-repositories.md#direct-download-from-the-repository).

The step's output describes the file it downloaded, so later steps can use it:
`file_id`, `filename`, `repository`, `path`, `folder`, `size_bytes`,
`sha256`, `sha512`, `md5`, `content_type`, `tags` (such as
`{"stage": "golden"}`), `attributes` (such as `{"version": "17.09.05"}`;
also as `metadata`, their older name), and `file`, a reference a later
download step can take as its **File**: `{{ steps.<step id>.output.file }}`.

The **Variable Picker** (the braces button next to a setting) lists
these keys under **Step Outputs** for each earlier download step, and the
file field's keys under **Flow Inputs**.

Older flows name the file by id (the step's **File by id (legacy)** setting,
`file_ids`). They keep working. Such a step leaves `path` and `file` empty
when the repository name and path would find another file: a shared
organization's file, picked by id, whose path your organization's own
repository of the same name also holds.

## History card

The detail page carries a **History** card listing the most recent
[audit log](../features/audit-log.md) entries about this object: how long ago, what the action
was, which fields changed, who did it, and a non-success outcome where there
was one. A row opens the same entry dialog the audit log uses, and the card
links into the log filtered to this object. It appears only for callers who
may read the audit log, so a viewer or approver sees the page without it.

## Repository configuration (Settings)

Each organization has its own repositories and its own default. One is
provisioned automatically against the deployment's shared object store and
is marked **Managed** - its connection settings come from the deployment
environment (`HEGEMONY_S3_*`) and are re-applied on every startup, so they
cannot be edited here.

**Settings → File Repositories** lists them with their kind, endpoint,
bucket, and prefix. Every signed-in user can open the list and a
repository's page; the Settings hub shows the tile to anyone who may list
repositories. An admin can add repositories, edit the ones that are not
managed, switch which one is the organization's default, and delete a
repository once it holds no files; for anyone else those controls appear
locked rather than failing.

Repositories published by the shared organization appear with a **Shared**
badge. They are readable from every organization - the same firmware image
can be staged once centrally - but read-only here: uploads, folder changes,
and edits are refused.

A repository either uses the deployment's own object storage or points at
storage of your own. In the second case you supply the endpoint plus two
secret references for the access key and secret key - the values themselves
are never stored, only the references, and they are resolved when the
repository is used. **Test Connection** on the repository page probes the
bucket and reports whether the failure was credentials, networking, or a
missing bucket.

The same test runs in the background, every 15 minutes unless an
administrator changed that. The **Health** column shows the last outcome:
**Healthy**, **Failing** with the reason, or **Not checked** when the
repository is new or its connection settings just changed. The test only
reads, so it does not prove that an upload would succeed.

For the full picture - storage kinds, connection modes, how shared-org
credentials resolve, and how repositories travel through Configuration
Exchange - see [File Repository Storage and
Connections](../features/file-repositories.md).
