// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * ExtensionPage - one page of an enabled extension, at `/x/<extension>/<page>`.
 *
 * Extensions ship no front-end code. Each describes its pages as data in
 * `GET /extensions`, and this page draws the one the URL names: a table of the
 * items a GET route returns, a detail view of one object, or a form that sends
 * its inputs to a route. Every call goes to one of the extension's own declared
 * routes (the API refuses an extension whose pages name any other), so the
 * buttons are gated on the caller's capabilities like the platform's own.
 *
 * Values fill a route's `{name}` placeholders and query parameters by key: from
 * the row or loaded object first, then from this page's URL query parameters.
 * After an action, the page it names opens with this page's URL query
 * parameters, plus a form's submitted values; with none, this page reloads.
 *
 * A link or button whose `when` conditions do not hold for its row or object is
 * left out. A download saves what its GET route answers as a file. A form with
 * a file input sends the file as the request body, with an upload progress
 * bar, and its other values in the path and query. A table's header links and
 * buttons read its whole response, and a page with `refresh_seconds` reloads
 * on its own while open.
 */

import { useState, type FormEvent } from 'react';
import { useNavigate, useParams, useSearchParams } from 'react-router-dom';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { Loader2, Puzzle } from 'lucide-react';
import { toast } from 'sonner';

import { extensionDownload, extensionRequest, extensionUpload } from '@/api/client';
import type {
  ExtensionPageActionRead,
  ExtensionPageInputRead,
  ExtensionPageLinkRead,
  ExtensionPageRead,
  ExtensionRead,
} from '@/api/contract';
import { usePermissions } from '@/auth';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { DataTable, type Column } from '@/components/DataTable';
import { EmptyState } from '@/components/EmptyState';
import { PermissionButton } from '@/components/PermissionButton';
import { PullProgressBar } from '@/components/PullProgressBar';
import { Button } from '@/components/ui/button';
import { Card, CardContent } from '@/components/ui/card';
import { Checkbox } from '@/components/ui/checkbox';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { PermissionDenied } from '@/components/ui/permission-denied';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { Textarea } from '@/components/ui/textarea';
import { PageHeader } from '@/layout/PageHeader';
import {
  conditionsHold,
  extensionPageUrl,
  fillPath,
  fillQuery,
  formatColumnValue,
  linkUrl,
  pageRequirement,
  useEnabledExtensions,
  valueAt,
} from '@/lib/extensions';

const PAGE_QUERY_KEY = 'extension-page';

function Loading() {
  return (
    <div className="flex items-center justify-center py-16" role="status" aria-label="Loading">
      <Loader2 className="h-6 w-6 animate-spin text-muted-foreground" aria-hidden="true" />
    </div>
  );
}

function errorMessage(error: unknown, fallback: string): string {
  return error instanceof Error ? error.message : fallback;
}

interface PageProps {
  extension: ExtensionRead;
  page: ExtensionPageRead;
  params: URLSearchParams;
}

/** A form's file, sent as the request body, and where its upload's progress goes. */
interface Upload {
  file: File;
  onProgress: (loaded: number, total: number) => void;
}

/** What a form sends: its values, and, for a form with a file input, its file. */
interface Submission {
  /** The entered values: the JSON body of a form without a file input, and the next page's parameters. */
  values: Record<string, unknown>;
  /**
   * Whether the form has a file input. Its values then never go in a body
   * (they reach the route through its path and query); without a chosen
   * file it sends no body at all.
   */
  fileForm: boolean;
  upload?: Upload;
}

/**
 * Calls an action's route, then opens the page it names or reloads this one.
 * A download saves what the route answers as a file and changes nothing else.
 */
function useRunAction(extension: ExtensionRead, params: URLSearchParams) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  return async (
    action: ExtensionPageActionRead,
    source: unknown,
    submission?: Submission,
  ): Promise<void> => {
    const upload = submission?.upload;
    const path = fillPath(action.path, source, params);
    if (path === null) {
      toast.error(`${action.label}: a value the call needs is missing`);
      throw new Error('missing value');
    }
    const query = fillQuery(action.query, source, params);
    try {
      if (action.download) {
        await extensionDownload(path, { query });
      } else if (upload) {
        await extensionUpload(action.method, path, upload.file, {
          query,
          onProgress: upload.onProgress,
        });
      } else {
        const body = submission && !submission.fileForm ? submission.values : undefined;
        await extensionRequest(action.method, path, { query, body });
      }
    } catch (err) {
      toast.error(errorMessage(err, `${action.label} failed`));
      throw err;
    }
    if (action.download) {
      return;
    }
    toast.success(`${action.label}: done`);
    const queryKey = [PAGE_QUERY_KEY, extension.id];
    if (action.next_page) {
      // Mark what the extension's pages loaded as stale, without reloading this
      // page (its object may be gone): the next page then loads afresh rather
      // than showing what it cached a moment ago.
      await queryClient.invalidateQueries({ queryKey, refetchType: 'none' });
      const next: Record<string, string> = Object.fromEntries(params);
      for (const [key, value] of Object.entries(submission?.values ?? {})) {
        if (value !== undefined && value !== null && typeof value !== 'object') {
          next[key] = String(value);
        }
      }
      navigate(extensionPageUrl(extension.id, action.next_page, next));
    } else {
      await queryClient.invalidateQueries({ queryKey });
    }
  };
}

/**
 * A button for an action; left out when its conditions do not hold for the row
 * or object, or a value its route needs is missing.
 */
function ActionButton({
  action,
  source,
  params,
  run,
  size,
}: {
  action: ExtensionPageActionRead;
  source: unknown;
  params: URLSearchParams;
  run: (action: ExtensionPageActionRead, source: unknown) => Promise<void>;
  size?: 'sm';
}) {
  // What an open confirmation acts on, as it was when the button was clicked:
  // a reload may show another item in this place before the admin confirms.
  const [pending, setPending] = useState<{ source: unknown } | null>(null);
  const [busy, setBusy] = useState(false);
  const shown =
    conditionsHold(action.when, source, params) && fillPath(action.path, source, params) !== null;
  if (!shown && pending === null) {
    return null;
  }

  const runNow = async () => {
    setBusy(true);
    try {
      await run(action, source);
    } catch {
      // Reported by run.
    } finally {
      setBusy(false);
    }
  };

  return (
    <>
      {shown && (
        <PermissionButton
          requires={{ method: action.method, path: action.path }}
          variant="outline"
          size={size}
          className={action.destructive ? 'text-destructive hover:text-destructive' : undefined}
          disabled={busy}
          onClick={(event) => {
            event.stopPropagation();
            if (action.confirm) {
              setPending({ source });
            } else {
              void runNow();
            }
          }}
        >
          {action.label}
        </PermissionButton>
      )}
      {action.confirm && (
        <ConfirmDialog
          open={pending !== null}
          onOpenChange={(open) => {
            if (!open) setPending(null);
          }}
          title={action.label}
          description={action.confirm}
          confirmLabel={action.label}
          variant={action.destructive ? 'destructive' : 'default'}
          onConfirm={() => run(action, pending ? pending.source : source)}
        />
      )}
    </>
  );
}

/** Links in the page header, each gated on its conditions and the route its target page needs. */
function HeaderLinks({
  extension,
  links,
  source,
  params,
}: {
  extension: ExtensionRead;
  links: ExtensionPageLinkRead[];
  source: unknown;
  params: URLSearchParams;
}) {
  const navigate = useNavigate();
  return (
    <>
      {links.map((link) => {
        const target = extension.pages.find((candidate) => candidate.id === link.page);
        const requirement = target ? pageRequirement(target) : null;
        if (!requirement || !conditionsHold(link.when, source, params)) {
          return null;
        }
        return (
          <PermissionButton
            key={`${link.page}:${link.label}`}
            requires={requirement}
            variant="outline"
            onClick={() => navigate(linkUrl(extension.id, link, source, params))}
          >
            {link.label}
          </PermissionButton>
        );
      })}
    </>
  );
}

/** Loads a table or detail page's GET route with its placeholders and query filled. */
function usePageData(extension: ExtensionRead, page: ExtensionPageRead, params: URLSearchParams) {
  const path = fillPath(page.source, null, params);
  const query = fillQuery(page.source_query, null, params);
  const result = useQuery({
    queryKey: [PAGE_QUERY_KEY, extension.id, page.id, path, query],
    queryFn: () => extensionRequest('GET', path ?? '', { query }),
    enabled: path !== null,
    // A page that follows something in progress reloads on its own.
    refetchInterval: page.refresh_seconds > 0 ? page.refresh_seconds * 1000 : false,
  });
  return { ...result, missingValue: path === null };
}

function LoadProblem({ title, description }: { title: string; description: string }) {
  return (
    <EmptyState icon={<Puzzle className="h-8 w-8" />} title={title} description={description} />
  );
}

interface Row {
  key: string;
  value: unknown;
}

/**
 * A table's rows, keyed by the page's `item_key` where the item has one, so
 * a row keeps its place, and its buttons their item, when a reload reorders
 * the list; by position otherwise, and for a key seen twice.
 */
function tableRows(list: unknown[], itemKey: string): Row[] {
  const seen = new Set<string>();
  return list.map((value, index) => {
    const id = itemKey ? valueAt(value, itemKey) : undefined;
    let key = typeof id === 'string' || typeof id === 'number' ? `item:${id}` : `index:${index}`;
    if (seen.has(key)) key = `index:${index}`;
    seen.add(key);
    return { key, value };
  });
}

function TablePage({ extension, page, params }: PageProps) {
  const navigate = useNavigate();
  const { can } = usePermissions();
  const run = useRunAction(extension, params);
  const { data, isLoading, error, missingValue } = usePageData(extension, page, params);
  const loaded = !missingValue && !isLoading && !error;

  const list = page.items_key ? valueAt(data, page.items_key) : data;
  const rows = Array.isArray(list) ? tableRows(list, page.item_key) : [];

  const columns: Column<Row>[] = page.columns.map((column) => ({
    id: column.key,
    header: column.label,
    accessor: (row) => formatColumnValue(column, row.value, { compact: true }),
    sortValue: (row) => {
      const value = valueAt(row.value, column.key);
      return typeof value === 'number' ? value : value == null ? '' : String(value);
    },
    filterValue: (row) => {
      const value = valueAt(row.value, column.key);
      return value == null ? '' : String(value);
    },
  }));
  if (page.row_actions.length > 0) {
    columns.push({
      id: '__actions',
      header: 'Actions',
      sortable: false,
      filterable: false,
      // Clicks in the cell, the confirm dialog's included (React bubbles
      // through portals), must not open the row's link.
      accessor: (row) => (
        <div className="flex flex-wrap gap-2" onClick={(event) => event.stopPropagation()}>
          {page.row_actions.map((action) => (
            <ActionButton
              key={`${action.method} ${action.path} ${action.label}`}
              action={action}
              source={row.value}
              params={params}
              run={run}
              size="sm"
            />
          ))}
        </div>
      ),
    });
  }

  // Rows open their link only when the caller may load the page it leads to,
  // as header links do.
  const rowLinkTarget = page.row_link
    ? extension.pages.find((candidate) => candidate.id === page.row_link?.page)
    : undefined;
  const rowLinkRequirement = rowLinkTarget ? pageRequirement(rowLinkTarget) : null;
  const rowLink =
    rowLinkRequirement && can(rowLinkRequirement.method, rowLinkRequirement.path)
      ? page.row_link
      : null;
  let body;
  if (missingValue) {
    body = (
      <LoadProblem
        title="This page needs more information"
        description="Open it from a link that names what to show."
      />
    );
  } else if (isLoading) {
    body = <Loading />;
  } else if (error) {
    body = <LoadProblem title="Could not load this page" description={errorMessage(error, '')} />;
  } else if (!Array.isArray(list)) {
    body = (
      <LoadProblem
        title="Could not read this page's items"
        description={`The response has no list${page.items_key ? ` under "${page.items_key}"` : ''}.`}
      />
    );
  } else {
    body = (
      <Card>
        <CardContent className="pt-6">
          <DataTable
            columns={columns}
            data={rows}
            keyAccessor="key"
            emptyMessage="Nothing here yet."
            onRowClick={
              rowLink
                ? (row) => {
                    if (conditionsHold(rowLink.when, row.value, params)) {
                      navigate(linkUrl(extension.id, rowLink, row.value, params));
                    }
                  }
                : undefined
            }
          />
        </CardContent>
      </Card>
    );
  }

  return (
    <div className="space-y-6">
      <PageHeader title={page.title}>
        {(page.links.length > 0 || page.actions.length > 0) && (
          <div className="flex flex-wrap items-center gap-2">
            {/* A table's header links and buttons read its whole response. */}
            <HeaderLinks
              extension={extension}
              links={page.links}
              source={data ?? null}
              params={params}
            />
            {loaded &&
              page.actions.map((action) => (
                <ActionButton
                  key={`${action.method} ${action.path} ${action.label}`}
                  action={action}
                  source={data}
                  params={params}
                  run={run}
                />
              ))}
          </div>
        )}
      </PageHeader>
      {page.description && <p className="text-sm text-muted-foreground">{page.description}</p>}
      {body}
    </div>
  );
}

function DetailPage({ extension, page, params }: PageProps) {
  const run = useRunAction(extension, params);
  const { data, isLoading, error, missingValue } = usePageData(extension, page, params);
  const loaded = !missingValue && !isLoading && !error;

  let body;
  if (missingValue) {
    body = (
      <LoadProblem
        title="This page needs more information"
        description="Open it from a link that names what to show."
      />
    );
  } else if (isLoading) {
    body = <Loading />;
  } else if (error) {
    body = <LoadProblem title="Could not load this page" description={errorMessage(error, '')} />;
  } else {
    body = (
      <Card>
        <CardContent className="grid gap-4 pt-6 md:grid-cols-2">
          {page.columns.map((column) => (
            <div key={column.key} className="min-w-0">
              <p className="text-xs text-muted-foreground">{column.label}</p>
              <div className="break-words text-sm">{formatColumnValue(column, data)}</div>
            </div>
          ))}
        </CardContent>
      </Card>
    );
  }

  return (
    <div className="space-y-6">
      <PageHeader title={page.title}>
        {loaded && (page.links.length > 0 || page.actions.length > 0) && (
          <div className="flex flex-wrap items-center gap-2">
            <HeaderLinks extension={extension} links={page.links} source={data} params={params} />
            {page.actions.map((action) => (
              <ActionButton
                key={`${action.method} ${action.path} ${action.label}`}
                action={action}
                source={data}
                params={params}
                run={run}
              />
            ))}
          </div>
        )}
      </PageHeader>
      {page.description && <p className="text-sm text-muted-foreground">{page.description}</p>}
      {body}
    </div>
  );
}

type FormValue = string | boolean | File | null;

/** Starting values: a URL query parameter with an input's key fills it in (not a file). */
function initialValues(inputs: ExtensionPageInputRead[], params: URLSearchParams) {
  const values: Record<string, FormValue> = {};
  for (const input of inputs) {
    const given = params.get(input.key);
    values[input.key] =
      input.type === 'file' ? null : input.type === 'boolean' ? given === 'true' : (given ?? '');
  }
  return values;
}

/** A checked form: the JSON body (or, with a file, the values for path and query) and the file. */
interface PreparedForm {
  body: Record<string, unknown>;
  file?: { key: string; file: File };
}

/** The checked form, or the first problem with the values. */
function formBody(
  inputs: ExtensionPageInputRead[],
  values: Record<string, FormValue>,
): PreparedForm | { problem: string } {
  const body: Record<string, unknown> = {};
  let file: PreparedForm['file'];
  for (const input of inputs) {
    const value = values[input.key];
    if (input.type === 'file') {
      if (value instanceof File) {
        file = { key: input.key, file: value };
      } else if (input.required) {
        return { problem: `${input.label} is required` };
      }
      continue;
    }
    if (input.type === 'boolean') {
      body[input.key] = value === true;
      continue;
    }
    const text = typeof value === 'string' ? value : '';
    if (text.trim() === '') {
      if (input.required) {
        return { problem: `${input.label} is required` };
      }
      continue;
    }
    if (input.type === 'number') {
      const number = Number(text);
      if (!Number.isFinite(number)) {
        return { problem: `${input.label} must be a number` };
      }
      body[input.key] = number;
    } else {
      body[input.key] = text;
    }
  }
  return file ? { body, file } : { body };
}

function FormInput({
  input,
  value,
  onChange,
}: {
  input: ExtensionPageInputRead;
  value: FormValue;
  onChange: (value: FormValue) => void;
}) {
  const id = `extension-input-${input.key}`;
  const label = (
    <Label htmlFor={id}>
      {input.label}
      {input.required && <span className="text-destructive"> *</span>}
    </Label>
  );
  const help = input.help && <p className="text-xs text-muted-foreground">{input.help}</p>;
  const text = typeof value === 'string' ? value : '';

  if (input.type === 'file') {
    return (
      <div className="space-y-2">
        {label}
        <Input
          id={id}
          type="file"
          accept={input.accept || undefined}
          onChange={(event) => onChange(event.target.files?.[0] ?? null)}
        />
        {help}
      </div>
    );
  }

  if (input.type === 'boolean') {
    return (
      <div className="space-y-1">
        <label htmlFor={id} className="flex items-center gap-2 text-sm font-medium">
          <Checkbox
            id={id}
            checked={value === true}
            onCheckedChange={(checked) => onChange(checked === true)}
          />
          {input.label}
        </label>
        {help}
      </div>
    );
  }
  return (
    <div className="space-y-2">
      {label}
      {input.type === 'textarea' ? (
        <Textarea id={id} value={text} onChange={(event) => onChange(event.target.value)} />
      ) : input.type === 'select' ? (
        <Select value={text} onValueChange={onChange}>
          <SelectTrigger id={id}>
            <SelectValue placeholder="Choose…" />
          </SelectTrigger>
          <SelectContent>
            {input.options.map((option) => (
              <SelectItem key={option} value={option}>
                {option}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      ) : (
        <Input
          id={id}
          type={input.type === 'number' ? 'number' : 'text'}
          value={text}
          onChange={(event) => onChange(event.target.value)}
        />
      )}
      {help}
    </div>
  );
}

function FormPage({ extension, page, params }: PageProps) {
  const run = useRunAction(extension, params);
  const [values, setValues] = useState(() => initialValues(page.inputs, params));
  // Bumped to clear the inputs, a file input's chosen file included.
  const [generation, setGeneration] = useState(0);
  const [problem, setProblem] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [progress, setProgress] = useState<{ loaded: number; total: number } | null>(null);
  // The checked form while the submit action's confirmation is open.
  const [pending, setPending] = useState<PreparedForm | null>(null);
  const submit = page.submit;
  // The submit's conditions read what is entered (a file input's value is its
  // file, so "archive.name" works), then the page's URL parameters, like a
  // button's read its row: the button shows only while they hold, and nothing
  // is sent otherwise.
  const submitAllowed = (source: unknown) =>
    !!submit && conditionsHold(submit.when, source, params);

  /** Sends the form; rejects on failure (reported by run), so a confirmation stays open. */
  const send = async (prepared: PreparedForm) => {
    const { body, file } = prepared;
    // Values for the path and query: a file's name is the key "<input>.name".
    const source = file ? { ...body, [file.key]: file.file } : body;
    if (!submit || !submitAllowed(source)) {
      return;
    }
    setSaving(true);
    try {
      await run(submit, source, {
        values: body,
        fileForm: page.inputs.some((input) => input.type === 'file'),
        upload: file
          ? {
              file: file.file,
              onProgress: (loaded, total) => setProgress({ loaded, total }),
            }
          : undefined,
      });
      if (!submit.next_page) {
        setValues(initialValues(page.inputs, params));
        setGeneration((current) => current + 1);
      }
    } finally {
      setSaving(false);
      setProgress(null);
    }
  };

  const handleSubmit = async (event: FormEvent) => {
    event.preventDefault();
    // Enter submits a form even without its button: the conditions are
    // checked here too.
    if (!submit || !submitAllowed(values)) {
      return;
    }
    const result = formBody(page.inputs, values);
    if ('problem' in result) {
      setProblem(result.problem);
      return;
    }
    setProblem(null);
    if (submit.confirm) {
      // Asked first, like an action button; Enter submits through here too.
      setPending(result);
      return;
    }
    try {
      await send(result);
    } catch {
      // Reported by run.
    }
  };

  return (
    <div className="space-y-6">
      <PageHeader title={page.title}>
        {page.links.length > 0 && (
          <div className="flex flex-wrap items-center gap-2">
            <HeaderLinks extension={extension} links={page.links} source={null} params={params} />
          </div>
        )}
      </PageHeader>
      {page.description && <p className="text-sm text-muted-foreground">{page.description}</p>}
      <Card>
        <CardContent className="pt-6">
          <form className="max-w-xl space-y-4" onSubmit={handleSubmit} noValidate>
            {page.inputs.map((input) => (
              <FormInput
                key={`${input.key}:${generation}`}
                input={input}
                value={values[input.key] ?? ''}
                onChange={(value) => setValues((current) => ({ ...current, [input.key]: value }))}
              />
            ))}
            {problem && (
              <p role="alert" className="text-sm text-destructive">
                {problem}
              </p>
            )}
            {progress && (
              <PullProgressBar
                pct={progress.total > 0 ? (progress.loaded / progress.total) * 100 : null}
                label="Uploading"
                bytesCurrent={progress.loaded}
                bytesTotal={progress.total}
              />
            )}
            {submit && submitAllowed(values) && (
              <Button type="submit" disabled={saving}>
                {saving ? 'Working…' : submit.label}
              </Button>
            )}
          </form>
          {submit?.confirm && (
            <ConfirmDialog
              open={pending !== null}
              onOpenChange={(open) => {
                if (!open) {
                  setPending(null);
                }
              }}
              title={submit.label}
              description={submit.confirm}
              confirmLabel={submit.label}
              variant={submit.destructive ? 'destructive' : 'default'}
              onConfirm={() => send(pending ?? { body: {} })}
            />
          )}
        </CardContent>
      </Card>
    </div>
  );
}

export default function ExtensionPage() {
  const { extensionId = '', pageId = '' } = useParams();
  const [params] = useSearchParams();
  const { data: extensions, isLoading, isError } = useEnabledExtensions();
  const { can, isLoading: permissionsLoading } = usePermissions();

  if (isLoading || permissionsLoading) {
    return <Loading />;
  }
  if (isError) {
    return (
      <LoadProblem
        title="Could not load extensions"
        description="The list of enabled extensions is unavailable."
      />
    );
  }
  const extension = extensions?.find((candidate) => candidate.id === extensionId);
  const page = extension?.pages.find((candidate) => candidate.id === pageId);
  if (!extension || !page) {
    return (
      <LoadProblem
        title="Page not available"
        description="This page does not exist, or its extension is not enabled."
      />
    );
  }
  const requirement = pageRequirement(page);
  if (requirement && !can(requirement.method, requirement.path)) {
    return <PermissionDenied message="You do not have permission to open this page." />;
  }

  // Keyed by page and query, so moving between an extension's pages starts afresh.
  const key = `${extension.id}/${page.id}?${params.toString()}`;
  const props = { extension, page, params };
  switch (page.kind) {
    case 'table':
      return <TablePage key={key} {...props} />;
    case 'detail':
      return <DetailPage key={key} {...props} />;
    default:
      return <FormPage key={key} {...props} />;
  }
}
