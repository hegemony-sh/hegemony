// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * RunFlowForm Page - Create a new run (start a flow execution)
 *
 * The run's name lives in the page header, generated client-side in the
 * server's own format and editable in place; what the header shows is what
 * the request sends.
 *
 * Who chose the version decides how the "Flow Information" card (flow +
 * version) behaves. A link that names a flow has already made both choices -
 * a flow's own "Run" button means its newest committed version, "Run this
 * version" names one - so the page fills them in and the card starts folded,
 * rather than opening for an instant and folding itself away. A flow the
 * operator picks by hand is the other case: several committed versions are a
 * decision, so the page waits for it, and the card folds once that version's
 * run form has loaded. Reopening the card, or changing the selection, brings
 * it back either way.
 *
 * Supports URL query params for pre-filling:
 *   - rerun=true&flowId=...&version=...&params=...&relatedTargets=...
 *   - flowId=...&version=...  (from "Run this version" in flow editor)
 *   - flowId=...  (from a flow's "Run" button: its newest committed version)
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { useNavigate, useLocation } from 'react-router-dom';
import { AlertCircle } from 'lucide-react';
import { useFlows, useCreateRun, useInterfaceGraph } from '@/lib/queries';
import { getFlowVersions } from '@/api/client';
import { PageHeader } from '@/layout/PageHeader';
import { Button } from '@/components/ui/button';
import { usePermissions } from '@/auth';
import { RunAdvancedOptionsCard } from '@/components/runs/RunAdvancedOptionsCard';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { ErrorBanner } from '@/components/ui/error-banner';
import { EmptyState } from '@/components/EmptyState';
import {
  latestVersionOf,
  RunFlowInfoCard,
  type RunFlowVersionOption,
} from '@/components/runs/RunFlowInfoCard';
import { generateNewRunName } from '@/lib/runNames';
import { validateDisplayName } from '@/lib/validation';
import { collectContractIssues, contractValuesToSubmit } from './FlowInterfaceBuilder/validation';
import { RuntimeFormRenderer } from './FlowInterfaceBuilder/RuntimeFormRenderer';
import { FlowNameField } from './FlowGraphEditor/FlowNameField';

/**
 * A JSON blob from the query string, accepted only when it is a plain map.
 *
 * A link's payload is whatever the URL says, not what the app last wrote
 * there: `null`, a list or a bare number would otherwise be stored as the
 * form's state and thrown by the first reader that indexes it by key.
 */
function parseLinkRecord(raw: string | null): Record<string, unknown> | null {
  if (!raw) return null;
  try {
    const parsed: unknown = JSON.parse(raw);
    if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) return null;
    return parsed as Record<string, unknown>;
  } catch {
    return null;
  }
}

/**
 * The rerun link's device targets: role -> device ids.
 *
 * A role whose value is not a list of ids is dropped rather than stored - the
 * device pickers read this map by role and hand what they find to a field
 * that expects ids.
 */
function parseLinkTargets(raw: string | null): Record<string, string[]> | null {
  const record = parseLinkRecord(raw);
  if (!record) return null;
  const targets: Record<string, string[]> = {};
  for (const [role, ids] of Object.entries(record)) {
    if (Array.isArray(ids) && ids.every((id) => typeof id === 'string')) targets[role] = ids;
  }
  return targets;
}

export default function RunFlowForm() {
  const navigate = useNavigate();
  const location = useLocation();

  const { data: flows = [], error: flowsError } = useFlows();
  const createRun = useCreateRun();
  // Step mode needs run:debug; the Advanced card is shown only to those who hold it.
  const { can } = usePermissions();
  const mayDebugRuns = can('DELETE', '/runs/{run_id}/step-mode');
  const [stepMode, setStepMode] = useState(false);

  // Form state. The name is minted once per mount so the header shows the
  // same value from first paint to submit.
  const [runName, setRunName] = useState(generateNewRunName);
  // What the header input shows right now, saved or not. Start Run sends this,
  // so a name typed but never confirmed with Enter is still the run's name.
  const [runNameDraft, setRunNameDraft] = useState(runName);
  const [selectedFlowId, setSelectedFlowId] = useState('');
  const [selectedVersion, setSelectedVersion] = useState<number | null>(null);
  const [availableVersions, setAvailableVersions] = useState<RunFlowVersionOption[]>([]);
  const [loadingVersions, setLoadingVersions] = useState(false);
  const [versionsError, setVersionsError] = useState<string | null>(null);
  const [relatedTargets, setRelatedTargets] = useState<Record<string, string[]>>({});
  const [formInitialized, setFormInitialized] = useState(false);

  // Form-level validation errors
  const [validationErrors, setValidationErrors] = useState<string[]>([]);
  // Counts the submits a problem stopped, so the form turns its hints into errors.
  const [submitAttempt, setSubmitAttempt] = useState(0);

  const selectedFlow = flows.find((f) => f.id === selectedFlowId);

  // Contract-aware rendering: fetch the compiled contract for the selected
  // flow version. Without a version there is nothing to fetch - asking for
  // the draft's interface would show a form the run is not going to use.
  const {
    data: interfaceGraphData,
    isLoading: interfaceGraphLoading,
    error: interfaceGraphError,
  } = useInterfaceGraph(
    selectedFlowId && selectedVersion !== null ? selectedFlowId : undefined,
    selectedVersion,
  );
  const compiledContract = interfaceGraphData?.compiled_contract ?? null;
  const [contractValues, setContractValues] = useState<Record<string, unknown>>({});

  // What the entry link settles, read once: the URL cannot change under this
  // page without remounting it. `defaultsToLatest` is a flow's own "Run"
  // button - a bare flowId that is not a rerun - which means "run this flow",
  // and that is its newest committed version. A rerun link without a version
  // has none to offer, so it waits for a pick like a hand-picked flow does.
  const [entryLink] = useState(() => {
    const params = new URLSearchParams(location.search);
    const flowId = params.get('flowId');
    const parsed = Number.parseInt(params.get('version') ?? '', 10);
    const version = Number.isNaN(parsed) ? null : parsed;
    return {
      flowId,
      version,
      defaultsToLatest: flowId !== null && version === null && params.get('rerun') !== 'true',
    };
  });
  const linkSettlesSelection =
    entryLink.flowId !== null && (entryLink.version !== null || entryLink.defaultsToLatest);

  // Flow Information card. A link that settles both choices opens folded;
  // otherwise it folds itself away once per (flow, version) when that
  // version's form has loaded with at least one field. The user's own toggle
  // then wins until the selection changes again.
  const [flowInfoOpen, setFlowInfoOpen] = useState(!linkSettlesSelection);
  const [autoCollapsedFor, setAutoCollapsedFor] = useState<string | null>(null);
  // Whether the link's own selection has landed (or was never coming). Until
  // it has, an empty selection is the prefill still in flight, not a choice
  // the operator has yet to make, and must not pop the card open.
  const [prefillSettled, setPrefillSettled] = useState(!linkSettlesSelection);
  const selectionKey =
    selectedFlowId && selectedVersion !== null ? `${selectedFlowId}@${selectedVersion}` : null;
  // Instruction notes count as form content: a form may be only notes.
  const hasRunForm =
    Object.keys(compiledContract?.fields ?? {}).length > 0 ||
    Object.keys(compiledContract?.notes ?? {}).length > 0;

  useEffect(() => {
    if (!prefillSettled) return;
    if (selectionKey === null) {
      // Flow changed or version cleared: the card is the thing to look at.
      setFlowInfoOpen(true);
      setAutoCollapsedFor(null);
      return;
    }
    // A version without a form never hides the card: there is nothing else
    // on the page worth the space.
    if (!hasRunForm || autoCollapsedFor === selectionKey) return;
    setFlowInfoOpen(false);
    setAutoCollapsedFor(selectionKey);
  }, [prefillSettled, selectionKey, hasRunForm, autoCollapsedFor]);

  const selectedFlowNeedsCommit = selectedFlowId !== '' && selectedFlow?.committed_version == null;
  // The form is the last thing standing between every entry point and POST
  // /runs - a flow card, a version in History, a rerun, or a hand-edited URL all
  // land here - so it is where a flow that refuses hand-started runs has to say
  // so, rather than letting the API answer with a 409.
  const selectedFlowRefusesManualRuns =
    selectedFlowId !== '' && selectedFlow?.manual_runs_enabled === false;
  const interfaceContractBlocked =
    selectedFlowId !== '' &&
    !selectedFlowNeedsCommit &&
    (loadingVersions || selectedVersion === null || interfaceGraphLoading || !!interfaceGraphError);

  // On rerun, device targets arrive via relatedTargets. Hydrate the form-backed
  // device fields from them so their pickers show the prior selection.
  useEffect(() => {
    if (!compiledContract) return;
    const deviceFields = Object.entries(compiledContract.fields ?? {}).filter(
      ([, f]) => f.routes_to === 'related_targets',
    );
    if (deviceFields.length === 0) return;

    setContractValues((prev) => {
      let changed = false;
      const next = { ...prev };
      for (const [fieldId, field] of deviceFields) {
        const role = field.role || fieldId;
        const ids = relatedTargets[role];
        if (ids && ids.length > 0 && next[fieldId] === undefined) {
          next[fieldId] = field.multiple ? ids : ids[0];
          changed = true;
        }
      }
      return changed ? next : prev;
    });
  }, [compiledContract, relatedTargets]);

  const handleVersionSelect = useCallback(
    (version: number | null) => {
      // A different version has a different contract; drop any values entered
      // against the previous one. A first pick keeps them: a rerun link
      // without a version prefills the form before any version is chosen.
      if (selectedVersion !== null && selectedVersion !== version) {
        setContractValues({});
        setRelatedTargets({});
      }
      setSelectedVersion(version);
    },
    [selectedVersion],
  );

  // Version lists arrive asynchronously. Only the newest request may touch
  // the state: a slow answer for a flow picked earlier must not replace the
  // list of the flow picked since, nor end its loading state early - the
  // user could then choose a version number that belongs to another flow.
  const versionsRequestRef = useRef(0);
  const loadVersions = useCallback(async (flowId: string, selectLatest = false) => {
    const requestId = ++versionsRequestRef.current;
    setAvailableVersions([]);
    setLoadingVersions(true);
    setVersionsError(null);
    try {
      const versions = await getFlowVersions(flowId);
      if (requestId !== versionsRequestRef.current) return;
      setAvailableVersions(versions);
      // Only for a link that already said which flow to run; a flow the
      // operator picks by hand is offered the list and chooses - see the
      // page doc.
      if (selectLatest) {
        const latest = latestVersionOf(versions);
        if (latest !== null) setSelectedVersion(latest);
      }
    } catch {
      if (requestId !== versionsRequestRef.current) return;
      setAvailableVersions([]);
      setVersionsError('Failed to load flow versions. Try selecting the flow again.');
    } finally {
      if (requestId === versionsRequestRef.current) {
        setLoadingVersions(false);
        // Landed, whether or not there was a version to land on: an empty
        // list or a failed load is now the operator's to act on, so the card
        // may open.
        if (selectLatest) setPrefillSettled(true);
      }
    }
  }, []);

  const handleFlowSelect = useCallback(
    (flowId: string) => {
      // Whatever the link was going to fill in, the operator is choosing now.
      setPrefillSettled(true);
      setSelectedFlowId(flowId);
      setSelectedVersion(null);
      setAvailableVersions([]);
      setContractValues({});
      setRelatedTargets({});

      if (!flowId) {
        // Nothing to load, and an answer still in flight for the previous
        // flow must not land on the empty selection either.
        versionsRequestRef.current += 1;
        setLoadingVersions(false);
        setVersionsError(null);
        return;
      }
      void loadVersions(flowId);
    },
    [loadVersions],
  );

  // Pre-fill from the entry link, once there is a flow list to select in.
  useEffect(() => {
    if (formInitialized || flows.length === 0) return;

    if (entryLink.flowId) {
      setSelectedFlowId(entryLink.flowId);
      // A version the link named is the one to run; a bare flowId means the
      // newest, which only the loaded list can tell us.
      if (entryLink.version !== null) setSelectedVersion(entryLink.version);
      void loadVersions(entryLink.flowId, entryLink.defaultsToLatest);

      // A rerun carries the values the earlier run was started with. Anything
      // the link cannot be read as a map is left out rather than stored.
      const params = new URLSearchParams(location.search);
      if (params.get('rerun') === 'true') {
        const values = parseLinkRecord(params.get('params'));
        if (values) setContractValues(values);

        const targets = parseLinkTargets(params.get('relatedTargets'));
        if (targets) setRelatedTargets(targets);
      }
    }

    // The newest-version case settles when its list arrives; everything else
    // has settled by now.
    if (!entryLink.defaultsToLatest) setPrefillSettled(true);
    setFormInitialized(true);
  }, [location.search, entryLink, flows.length, formInitialized, loadVersions]);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    const errors: string[] = [];

    const nameCheck = validateDisplayName(runNameDraft, 'Run name');
    if (!nameCheck.valid && nameCheck.error) errors.push(nameCheck.error);
    if (!selectedFlowId) errors.push('A flow must be selected.');
    if (selectedFlowRefusesManualRuns) {
      errors.push(
        'Manual runs are turned off for this flow. It can be started by a schedule, a webhook, ' +
          "or another flow's Run Flow step.",
      );
    }
    if (selectedFlowNeedsCommit) {
      errors.push('Selected flow has no committed version. Commit the flow before starting a run.');
    } else if (selectedFlowId && selectedVersion === null) {
      errors.push('Select a version.');
    }
    if (interfaceContractBlocked) {
      errors.push(
        interfaceGraphError
          ? 'Flow parameters could not be loaded. Refresh or reselect the flow version before starting a run.'
          : 'Flow parameters are still loading. Wait for the selected version to finish loading.',
      );
    }

    if (compiledContract) {
      // Shared with the Start Run gate: skips hidden/disabled fields and surfaces
      // both required-but-empty and rule-validation failures.
      for (const issue of collectContractIssues(compiledContract, contractValues)) {
        errors.push(...issue.messages);
      }
    }

    if (errors.length > 0) {
      setValidationErrors(errors);
      setSubmitAttempt((count) => count + 1);
      return;
    }
    setValidationErrors([]);

    // A rerun or a version switch can leave values for fields this version
    // does not declare; those, and untouched template defaults, stay out.
    const params = compiledContract
      ? contractValuesToSubmit(compiledContract, contractValues)
      : contractValues;

    // Always the name on screen: a run that came back under a different
    // name than the one the operator just read would be a surprise.
    const result = await createRun.mutateAsync({
      request: {
        flow_id: selectedFlowId,
        name: runNameDraft.trim(),
        params,
        version: selectedVersion ?? undefined,
      },
      stepMode: mayDebugRuns && stepMode,
    });

    navigate(`/runs/${result.run_id}`);
  };

  const isPending = createRun.isPending;

  return (
    <div className="space-y-3">
      <PageHeader
        titleAction="New"
        titleEntity="Run"
        backTo={{ label: 'Runs', to: '/runs' }}
        itemContent={
          <FlowNameField
            name={runName}
            onSave={setRunName}
            onDraftChange={setRunNameDraft}
            entityLabel="run"
            saveLabel="Save name"
          />
        }
      />

      {/* Error banner for mutation errors */}
      {createRun.error && (
        <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive flex items-center gap-2">
          <AlertCircle className="h-4 w-4 flex-shrink-0" />
          {createRun.error instanceof Error ? createRun.error.message : 'Failed to create run'}
        </div>
      )}

      {/* Error banner for data loading errors */}
      {flowsError && (
        <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive flex items-center gap-2">
          <AlertCircle className="h-4 w-4 flex-shrink-0" />
          Failed to load flows.
        </div>
      )}

      {/* Validation errors */}
      {validationErrors.length > 0 && (
        <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          <div className="flex items-center gap-2 mb-1">
            <AlertCircle className="h-4 w-4 flex-shrink-0" />
            <span className="font-medium">Please fix the following errors:</span>
          </div>
          <ul className="list-disc list-inside pl-6">
            {validationErrors.map((err) => (
              <li key={err}>{err}</li>
            ))}
          </ul>
        </div>
      )}

      <form
        onSubmit={handleSubmit}
        // A required input the browser checks itself stops the submit before
        // handleSubmit runs: that is a refused attempt too.
        onInvalidCapture={() => setSubmitAttempt((count) => count + 1)}
        className="space-y-3"
      >
        <RunFlowInfoCard
          flows={flows}
          selectedFlowId={selectedFlowId}
          onFlowSelect={(flowId) => void handleFlowSelect(flowId)}
          selectedVersion={selectedVersion}
          onVersionSelect={handleVersionSelect}
          availableVersions={availableVersions}
          loadingVersions={loadingVersions}
          needsCommit={selectedFlowNeedsCommit}
          refusesManualRuns={selectedFlowRefusesManualRuns}
          open={flowInfoOpen}
          onOpenChange={setFlowInfoOpen}
        />

        {/* Flow Parameters */}
        {!selectedFlowId ? (
          <Card>
            <CardHeader>
              <CardTitle>Flow Parameters</CardTitle>
            </CardHeader>
            <CardContent>
              <EmptyState
                title="Select a flow"
                description="Choose a committed flow version to load its runtime form parameters."
                className="py-6"
              />
            </CardContent>
          </Card>
        ) : selectedFlowNeedsCommit ? (
          <Card>
            <CardHeader>
              <CardTitle>Flow Parameters</CardTitle>
            </CardHeader>
            <CardContent>
              <EmptyState
                title="Commit required"
                description="Commit this flow before loading runtime parameters for a new run."
                className="py-6"
              />
            </CardContent>
          </Card>
        ) : versionsError ? (
          <Card>
            <CardHeader>
              <CardTitle>Flow Parameters</CardTitle>
            </CardHeader>
            <CardContent>
              <ErrorBanner error={versionsError} />
            </CardContent>
          </Card>
        ) : selectedVersion === null && !loadingVersions ? (
          <Card>
            <CardHeader>
              <CardTitle>Flow Parameters</CardTitle>
            </CardHeader>
            <CardContent>
              <EmptyState
                title="Select a version"
                description="Choose which committed version to run; its runtime form parameters load here."
                className="py-6"
              />
            </CardContent>
          </Card>
        ) : loadingVersions || interfaceGraphLoading ? (
          <Card>
            <CardHeader>
              <CardTitle>Flow Parameters</CardTitle>
            </CardHeader>
            <CardContent>
              <div className="flex items-center justify-center py-8 text-sm text-muted-foreground">
                Loading flow parameters...
              </div>
            </CardContent>
          </Card>
        ) : interfaceGraphError ? (
          <Card>
            <CardHeader>
              <CardTitle>Flow Parameters</CardTitle>
            </CardHeader>
            <CardContent>
              <ErrorBanner
                error={
                  interfaceGraphError instanceof Error
                    ? interfaceGraphError.message
                    : 'Failed to load flow parameters.'
                }
              />
            </CardContent>
          </Card>
        ) : compiledContract ? (
          <Card>
            <CardHeader>
              <CardTitle>Flow Parameters</CardTitle>
            </CardHeader>
            <CardContent>
              <RuntimeFormRenderer
                contract={compiledContract}
                flowId={selectedFlowId}
                version={selectedVersion}
                mode="run"
                values={contractValues}
                onChange={setContractValues}
                submitAttempt={submitAttempt}
              />
            </CardContent>
          </Card>
        ) : (
          <Card>
            <CardHeader>
              <CardTitle>Flow Parameters</CardTitle>
            </CardHeader>
            <CardContent>
              <EmptyState
                title="No form defined yet"
                description="This flow version does not define any runtime form parameters."
                className="py-6"
              />
            </CardContent>
          </Card>
        )}

        {mayDebugRuns && (
          <RunAdvancedOptionsCard stepMode={stepMode} onStepModeChange={setStepMode} />
        )}

        {/* Actions */}
        <Card>
          <CardContent className="pt-6">
            <div className="flex gap-2">
              <Button type="button" variant="secondary" onClick={() => navigate('/runs')}>
                Cancel
              </Button>
              <Button
                type="submit"
                disabled={
                  isPending ||
                  selectedFlowNeedsCommit ||
                  selectedFlowRefusesManualRuns ||
                  interfaceContractBlocked
                }
              >
                {isPending ? 'Starting...' : 'Start Run'}
              </Button>
            </div>
          </CardContent>
        </Card>
      </form>
    </div>
  );
}
