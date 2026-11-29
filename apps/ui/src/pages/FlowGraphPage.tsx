// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Flow Graph Page - View/Edit a flow using the graph editor
 */
import { useState, useEffect, useCallback, useLayoutEffect, useMemo, useRef } from 'react';
import {
  useParams,
  Link,
  useLocation,
  useNavigate,
  useBeforeUnload,
  useBlocker,
} from 'react-router-dom';
import { useQueryClient } from '@tanstack/react-query';
import { ArrowLeft, Loader2, X } from 'lucide-react';
import { toast } from 'sonner';

import {
  createFlow,
  getFlow,
  updateFlow,
  commitFlow,
  getFlowVersioningInfo,
  getFlowVersions,
  getFlowVersion,
  restoreFlowVersion,
  revertFlowDraft,
  compareFlowVersions,
  validateInterfaceGraph,
} from '../api/client';
import { queryKeys, useInterfaceGraph } from '../lib/queries';
import type {
  CompiledInterfaceContract,
  FlowDetail,
  FlowDefinitionCreate,
  FlowOutputDefinition,
  FlowGraphDefinition as ApiFlowGraphDefinition,
  FlowNetworkPolicy,
  FlowNotificationTemplateOverride,
  FlowRunLimits,
  InterfaceGraph,
} from '../api/contract';
import { FlowGraphEditor } from './FlowGraphEditor';
import { FlowEditorShell } from './FlowGraphEditor/FlowEditorShell';
import { FlowNameField, generateNewFlowName } from './FlowGraphEditor/FlowNameField';
import { NewFlowGate } from './FlowGraphEditor/NewFlowGate';
import { FlowSettingsPanel } from './FlowGraphEditor/FlowSettingsPanel';
import { FilesTab, type FilesTabDraftState } from './FlowGraphEditor/FilesTab';
import FlowInterfaceBuilderPage from './FlowInterfaceBuilder/FlowInterfaceBuilderPage';
import { FlowGitPanel } from '@/components/git/FlowGitPanel';
import { GitSyncHistory } from '@/components/git/GitSyncHistory';
import { FlowYamlPreview } from '@/components/FlowYamlPreview';
import type {
  FlowGraphDefinition,
  FlowSavePayload,
  FlowVersioningInfo,
  FlowVersionSummary,
  FlowVersionComparison,
  FlowEditorSettingsState,
  FlowEditorVersioningState,
  TargetRoleHint,
} from './FlowGraphEditor/types';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { Button } from '@/components/ui/button';
import { VersioningToolbar } from './FlowGraphEditor/VersioningToolbar';

// Helper to safely fetch versioning info with consistent error logging
async function safeGetVersioningInfo(
  flowId: string,
): Promise<Awaited<ReturnType<typeof getFlowVersioningInfo>> | null> {
  try {
    return await getFlowVersioningInfo(flowId);
  } catch (err) {
    console.warn('Failed to load versioning info:', err);
    return null;
  }
}

const defaultNewFlowTargetRoles: TargetRoleHint[] = [];

// The tag-suggestion query in the step editor (StepTagsField). Saving a
// draft is what puts new tags where the endpoint reads them, so every save
// drops the cached answer.
const STEP_TAG_KEYS_QUERY_KEY = ['step-tag-keys'] as const;

type DraftInterfaceContractStatus = 'idle' | 'loading' | 'ready' | 'invalid' | 'error';

function showCommitGitPushNotification(commitResult: Awaited<ReturnType<typeof commitFlow>>): void {
  if (!commitResult.git_push) {
    return;
  }

  const gp = commitResult.git_push;
  if (gp.status === 'queued' || gp.status === 'running') {
    toast.info(
      gp.message ??
        (gp.status === 'queued'
          ? 'Git push queued for background execution'
          : 'Git push is in progress'),
    );
  } else if (gp.status === 'succeeded') {
    toast.success(gp.message ?? 'Pushed to Git');
  } else if (gp.status === 'failed') {
    toast.error(gp.message ?? 'Git push failed');
  } else if (gp.status === 'conflict') {
    toast.error(gp.message ?? 'Git push conflict — remote has diverged');
  } else if (gp.status === 'skipped') {
    toast.info(gp.message ?? 'No changes to push');
  }
}

export default function FlowGraphPage() {
  const { flowId } = useParams<{ flowId: string }>();
  const navigate = useNavigate();
  const location = useLocation();
  const queryClient = useQueryClient();
  const isNew = !flowId;

  const [flow, setFlow] = useState<FlowDetail | null>(null);
  const [loading, setLoading] = useState(!isNew);
  const [saving, setSaving] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [graphDefinition, setGraphDefinition] = useState<FlowGraphDefinition | null>(null);
  const [versioningInfo, setVersioningInfo] = useState<FlowVersioningInfo | null>(null);
  // The revision of the draft the editor holds: it comes with the flow itself,
  // so it always matches the canvas (a separate request could return the
  // revision of a draft saved meanwhile). Read at save time through a ref.
  const draftRevisionRef = useRef<string | null>(null);
  useLayoutEffect(() => {
    draftRevisionRef.current = flow?.draft_revision ?? null;
  }, [flow]);
  const [settingsState, setSettingsState] = useState<FlowEditorSettingsState | null>(null);
  const [editorVersioningState, setEditorVersioningState] =
    useState<FlowEditorVersioningState | null>(null);
  const [filesDraftState, setFilesDraftState] = useState<FilesTabDraftState | null>(null);
  const [filesRevisionToken, setFilesRevisionToken] = useState(0);
  // Form interface builder graph: edited in the Form tab, saved as part of the
  // flow draft. Form edits mark the flow dirty via interfaceFormDirty.
  const [interfaceGraph, setInterfaceGraph] = useState<InterfaceGraph | null>(null);
  const [interfaceFormDirty, setInterfaceFormDirty] = useState(false);
  // Bumped on revert/restore to force the Form builder to reseed its canvas
  // even when React Query structural-sharing returns an unchanged data ref.
  const [interfaceReseedNonce, setInterfaceReseedNonce] = useState(0);
  // Edits in the YAML tab that are not applied to the draft yet.
  const [yamlEditDirty, setYamlEditDirty] = useState(false);
  // A YAML apply is saving or the page is reloading after it.
  const [yamlApplying, setYamlApplying] = useState(false);
  const [draftCompiledContract, setDraftCompiledContract] =
    useState<CompiledInterfaceContract | null>(null);
  const [draftInterfaceContractStatus, setDraftInterfaceContractStatus] =
    useState<DraftInterfaceContractStatus>('idle');
  const [draftInterfaceContractError, setDraftInterfaceContractError] = useState<string | null>(
    null,
  );
  const allowPostSaveNavigationRef = useRef(false);
  const draftInterfaceRequestIdRef = useRef(0);
  const flowNameSaveInFlightRef = useRef(false);

  // Suggested name for an uncreated flow. Minted once per mount so it stays
  // stable while the user looks at it, and seeded into the editor so the
  // header field, the dirty hash and the create payload all read the same
  // value.
  const [suggestedNewFlowName] = useState(generateNewFlowName);
  // Live text in the header's name field, mirrored so the gate's Create
  // button acts on exactly what the user sees.
  const [headerNameDraft, setHeaderNameDraft] = useState(suggestedNewFlowName);

  // Compiled interface contract for the saved draft. Used to show the form's
  // parameters in the Settings tab (targets + input fields are derived
  // from the form graph, not editable directly here).
  const { data: interfaceGraphData } = useInterfaceGraph(flowId);
  const contractFields = interfaceFormDirty
    ? draftCompiledContract?.fields
    : interfaceGraphData?.compiled_contract?.fields;
  const derivedTargetRoles: TargetRoleHint[] = contractFields
    ? Object.entries(contractFields)
        .filter(([, field]) => field.routes_to === 'related_targets')
        .map(([fieldId, field]) => ({
          role: field.role || fieldId,
          description: field.description || field.label,
          required: Boolean(field.required),
          multiple: Boolean(field.multiple),
        }))
    : [];
  const initialOutputs = useMemo(
    () => (flow?.definition_json?.outputs ?? {}) as Record<string, FlowOutputDefinition>,
    [flow?.definition_json?.outputs],
  );

  const refreshVersioningInfo = useCallback(async () => {
    if (!flowId) return;
    const verInfo = await safeGetVersioningInfo(flowId);
    if (!verInfo) return;
    setVersioningInfo({
      committedVersion: verInfo.committed_version,
      draftHash: verInfo.draft_hash,
      committedHash: verInfo.committed_hash,
      draftUpdatedAt: verInfo.draft_updated_at,
      isDirty: verInfo.is_dirty,
    });
  }, [flowId]);

  // Load flow data and versioning info
  useEffect(() => {
    if (isNew) {
      setFlow(null);
      setGraphDefinition(null);
      setVersioningInfo(null);
      // settingsState / editorVersioningState are owned by the graph editor:
      // it pushes them from its own effects, which run before this one, and
      // clears them when it unmounts. Resetting them here would wipe what it
      // just pushed — and behind the new-flow gate nothing re-renders the
      // hidden canvas to push again, which left the page unable to save.
      setFilesDraftState(null);
      setInterfaceGraph(null);
      setInterfaceFormDirty(false);
      setDraftCompiledContract(null);
      setDraftInterfaceContractStatus('idle');
      setDraftInterfaceContractError(null);
      setLoading(false);
      return;
    }

    if (!flowId) return;

    async function loadFlow() {
      try {
        setLoading(true);
        setError(null);
        setFlow(null);
        setGraphDefinition(null);

        // Load flow and versioning info in parallel
        const [data, verInfo] = await Promise.all([
          getFlow(flowId!),
          safeGetVersioningInfo(flowId!),
        ]);

        setFlow(data);

        // Map versioning info to editor format
        if (verInfo) {
          setVersioningInfo({
            committedVersion: verInfo.committed_version,
            draftHash: verInfo.draft_hash,
            committedHash: verInfo.committed_hash,
            draftUpdatedAt: verInfo.draft_updated_at,
            isDirty: verInfo.is_dirty,
          });
        }

        // Extract graph from definition_json
        const defJson = data.definition_json;
        if (defJson?.graph) {
          setGraphDefinition(defJson.graph as unknown as FlowGraphDefinition);
        } else {
          // Flow without graph yet - start with default
          setGraphDefinition(null);
        }

        // Extract form interface builder graph (versioned with the flow)
        setInterfaceGraph((defJson?.form as InterfaceGraph | undefined) ?? null);
        setInterfaceFormDirty(false);
        setDraftCompiledContract(null);
        setDraftInterfaceContractStatus('idle');
        setDraftInterfaceContractError(null);
      } catch (err) {
        setError(err instanceof Error ? err.message : 'Failed to load flow');
      } finally {
        setLoading(false);
      }
    }

    loadFlow();
  }, [flowId, isNew]);

  // Core draft persistence logic (create for new flows, update for existing flows)
  const persistDraft = useCallback(
    async (payload: FlowSavePayload): Promise<FlowDetail> => {
      const name = payload.name.trim();
      if (!name) {
        throw new Error('Flow name is required — set it in the editor header');
      }

      const updatePayload: FlowDefinitionCreate = {
        name,
        description: payload.description.trim() || undefined,
        // Sent on every save: the editor holds the whole set, so the backend
        // replacing it wholesale is what removing a tag looks like.
        tags: payload.tags,
        graph: payload.graph as unknown as ApiFlowGraphDefinition,
        step_timeout_seconds: payload.stepTimeoutSeconds,
        // Forwarded as authored; the backend drops run_limits entirely when
        // every limit is off, so an all-zero payload still leaves an unlimited
        // flow's definition identical to before the feature existed. Keeping
        // that predicate in one place stops the two copies from drifting.
        run_limits: payload.runLimits,
        // Same contract as run_limits: the backend drops an all-defaults
        // (open, no rules) policy from definition_json entirely.
        network_policy: payload.networkPolicy,
        execution_affinity: payload.executionAffinity,
        notification_templates:
          payload.notificationTemplates &&
          (payload.notificationTemplates.title || payload.notificationTemplates.body)
            ? payload.notificationTemplates
            : undefined,
        execution_worker:
          payload.executionAffinity === 'explicit'
            ? payload.executionWorker.trim() || undefined
            : undefined,
        // Persist the form interface builder graph as part of the flow draft.
        // Backend recompiles the runtime contract. Omit when absent so the
        // backend carries forward any existing graph.
        form: (interfaceGraph as FlowDefinitionCreate['form']) ?? undefined,
        outputs: payload.outputs as FlowDefinitionCreate['outputs'],
      };

      if (isNew) {
        const created = await createFlow(updatePayload);
        queryClient.invalidateQueries({ queryKey: STEP_TAG_KEYS_QUERY_KEY });
        return created;
      }

      if (!flowId) {
        throw new Error('Missing flow ID');
      }

      // The revision this editor loaded: the save is refused (409) if the
      // draft changed since, rather than replacing that newer draft. Without
      // one there is no way to tell, so the save waits for a reload.
      const baseRevision = draftRevisionRef.current;
      if (!baseRevision) {
        throw new Error(
          'The flow did not finish loading, so this save could replace newer changes. Reload the page and try again.',
        );
      }
      // Take the draft from the save's own response, not from a fresh GET:
      // a GET could return a later save from another session, and adopting
      // its revision beside this editor's fields would let the next save
      // replace that change without a 409.
      const updated = await updateFlow(flowId, updatePayload, baseRevision);
      setFlow(updated);
      if (updated.definition_json?.graph) {
        setGraphDefinition(updated.definition_json.graph as unknown as FlowGraphDefinition);
      }
      // Form draft is now persisted: clear dirty + refresh the form's compiled
      // contract (Form tab Preview reads it via the interfaceGraph query).
      setInterfaceFormDirty(false);
      // `flowId` is non-null from the guard above, which throws without it.
      queryClient.invalidateQueries({ queryKey: queryKeys.interfaceGraph(flowId) });
      // The saved draft is what the tag-suggestion endpoint scans, so a tag
      // typed a moment ago is on offer in the next editor without waiting
      // out the cache.
      queryClient.invalidateQueries({ queryKey: STEP_TAG_KEYS_QUERY_KEY });

      await refreshVersioningInfo();
      return updated;
    },
    [flowId, isNew, refreshVersioningInfo, interfaceGraph, queryClient],
  );

  const navigateToSavedFlow = useCallback(
    (savedFlowId: string) => {
      allowPostSaveNavigationRef.current = true;
      navigate(`/flows/${savedFlowId}/edit`, { replace: true });
    },
    [navigate],
  );

  const navigateToFlowDetail = useCallback(
    (savedFlowId: string) => {
      allowPostSaveNavigationRef.current = true;
      navigate(`/flows/${savedFlowId}`, { replace: true });
    },
    [navigate],
  );

  // Release the post-save navigation bypass once that navigation has landed.
  //
  // Creating a flow replaces /flows/new with /flows/<id>/edit, and both routes
  // render the same element type at the same position, so this component is
  // *not* remounted — the ref would otherwise stay true for the rest of its
  // life and disable the unsaved-changes blocker permanently. Editing on after
  // a draft save and then leaving (Cancel edit, the back link, the sidebar)
  // would discard that work with no prompt.
  useEffect(() => {
    allowPostSaveNavigationRef.current = false;
  }, [location.pathname]);

  // Handle save (wraps doSave with saving state management)
  const handleSave = useCallback(
    async (payload: FlowSavePayload) => {
      try {
        setSaving(true);
        setError(null);

        const savedFlow = await persistDraft(payload);
        if (isNew) {
          navigateToSavedFlow(savedFlow.id);
        }
      } catch (err) {
        setError(err instanceof Error ? err.message : 'Failed to save flow');
        // Rethrow after banner: the editor marks its draft clean once this
        // resolves, so swallowing would report a failed save as persisted and
        // take the dirty state, the Save Draft button and the navigate-away
        // guard with it — leaving the work one click from being lost.
        throw err;
      } finally {
        setSaving(false);
      }
    },
    [isNew, navigateToSavedFlow, persistDraft],
  );

  // Handle save draft (same as save, but called from versioning toolbar)
  const handleSaveDraft = useCallback(
    async (payload: FlowSavePayload) => {
      await handleSave(payload);
    },
    [handleSave],
  );

  // Handle commit
  const handleCommit = useCallback(
    async (payload: FlowSavePayload, message: string) => {
      try {
        setSaving(true);
        setError(null);

        const savedFlow = await persistDraft(payload);

        try {
          const commitResult = await commitFlow(savedFlow.id, message);
          showCommitGitPushNotification(commitResult);
          queryClient.invalidateQueries({ queryKey: STEP_TAG_KEYS_QUERY_KEY });
        } catch (err) {
          if (isNew) {
            toast.error(err instanceof Error ? err.message : 'Failed to commit flow');
            navigateToSavedFlow(savedFlow.id);
            return;
          }
          throw err;
        }

        navigateToFlowDetail(savedFlow.id);
      } catch (err) {
        setError(err instanceof Error ? err.message : 'Failed to commit flow');
        // Rethrow for the same reason as handleSave: a failed commit must not
        // look like a clean draft.
        throw err;
      } finally {
        setSaving(false);
      }
    },
    [isNew, navigateToFlowDetail, navigateToSavedFlow, persistDraft, queryClient],
  );

  // Reload the editor after the server changed the draft (revert, restore,
  // YAML apply), replacing what every tab shows.
  const reloadDraftFromServer = useCallback(async () => {
    if (!flowId) return;
    const [updated, verInfo] = await Promise.all([getFlow(flowId), safeGetVersioningInfo(flowId)]);

    setFlow(updated);
    if (updated.definition_json?.graph) {
      setGraphDefinition(updated.definition_json.graph as unknown as FlowGraphDefinition);
    }
    setInterfaceGraph((updated.definition_json?.form as InterfaceGraph | undefined) ?? null);
    setInterfaceFormDirty(false);
    // The Form tab's builder seeds its canvas from this query — refetch so the
    // new graph replaces any in-memory edits. Bump the reseed nonce too: when
    // only unsaved in-memory edits existed the query data is unchanged (React
    // Query structural sharing) and the edited canvas would otherwise stay in
    // place.
    await queryClient.invalidateQueries({ queryKey: queryKeys.interfaceGraph(flowId) });
    // The new definition is what the tag suggestions scan.
    await queryClient.invalidateQueries({ queryKey: STEP_TAG_KEYS_QUERY_KEY });
    setInterfaceReseedNonce((n) => n + 1);

    if (verInfo) {
      setVersioningInfo({
        committedVersion: verInfo.committed_version,
        draftHash: verInfo.draft_hash,
        committedHash: verInfo.committed_hash,
        draftUpdatedAt: verInfo.draft_updated_at,
        isDirty: verInfo.is_dirty,
      });
    }
    setFilesRevisionToken((current) => current + 1);
  }, [flowId, queryClient]);

  // Handle revert draft to committed version
  const handleRevertDraft = useCallback(async () => {
    if (!flowId) return;

    try {
      await revertFlowDraft(flowId);
      await reloadDraftFromServer();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to revert draft');
    }
  }, [flowId, reloadDraftFromServer]);

  // Handle restore version
  const handleRestoreVersion = useCallback(
    async (version: number) => {
      if (!flowId) return;

      try {
        await restoreFlowVersion(flowId, version);
        await reloadDraftFromServer();
      } catch (err) {
        setError(err instanceof Error ? err.message : 'Failed to restore version');
      }
    },
    [flowId, reloadDraftFromServer],
  );

  const handleToolbarSaveDraft = useCallback(async () => {
    await filesDraftState?.savePendingChanges();
    await editorVersioningState?.saveDraft();
  }, [editorVersioningState, filesDraftState]);

  const handleToolbarCommit = useCallback(
    async (message: string) => {
      await filesDraftState?.savePendingChanges();
      await editorVersioningState?.commit(message);
    },
    [editorVersioningState, filesDraftState],
  );

  const handleToolbarRevert = useCallback(async () => {
    await editorVersioningState?.revertDraft();
  }, [editorVersioningState]);

  // The header's name field is the only place the flow name is edited.
  // On an uncreated flow, confirming it creates the flow — that first save is
  // what unlocks the rest of the editor (see NewFlowGate). Afterwards it only
  // updates the draft, which Save Draft / Commit persist like any other edit.
  const handleFlowNameSave = useCallback(
    async (name: string) => {
      // The editor hands these up from its own effects, which land after the
      // first paint. Confirming before then must say so rather than quietly
      // doing nothing — this is the only way to create a flow.
      const notReady = 'The flow editor is still loading — try again in a moment.';
      if (!settingsState) {
        setError(notReady);
        return;
      }
      settingsState.setFlowName(name);
      if (!isNew) return;
      if (!editorVersioningState) {
        setError(notReady);
        return;
      }
      // One create at a time. `saving` disables both buttons, but that only
      // takes effect on the next render, so a fast double-click could
      // otherwise POST twice and leave two flows behind.
      if (flowNameSaveInFlightRef.current) return;
      flowNameSaveInFlightRef.current = true;
      setError(null);
      try {
        await editorVersioningState.saveDraft({ name });
      } catch {
        // handleSave already put the reason in the error banner; it rethrows
        // so the editor does not record a failed create as saved.
      } finally {
        flowNameSaveInFlightRef.current = false;
      }
    },
    [editorVersioningState, isNew, settingsState],
  );

  // Stable handler so the embedded form editor's bubble effect doesn't churn.
  const handleInterfaceGraphChange = useCallback((graph: InterfaceGraph, dirty: boolean) => {
    setInterfaceGraph(graph);
    setInterfaceFormDirty(dirty);
  }, []);

  useEffect(() => {
    draftInterfaceRequestIdRef.current += 1;
    const requestId = draftInterfaceRequestIdRef.current;

    if (!flowId || !interfaceFormDirty) {
      setDraftCompiledContract(null);
      setDraftInterfaceContractStatus('idle');
      setDraftInterfaceContractError(null);
      return;
    }

    if (!interfaceGraph) {
      setDraftCompiledContract(null);
      setDraftInterfaceContractStatus('ready');
      setDraftInterfaceContractError(null);
      return;
    }

    const timer = window.setTimeout(() => {
      setDraftInterfaceContractStatus('loading');
      setDraftInterfaceContractError(null);

      void validateInterfaceGraph(flowId, interfaceGraph)
        .then((result) => {
          if (draftInterfaceRequestIdRef.current !== requestId) return;

          setDraftCompiledContract(result.compiled_contract ?? null);
          setDraftInterfaceContractError(null);
          setDraftInterfaceContractStatus(
            result.compiled_contract || result.valid ? 'ready' : 'invalid',
          );
        })
        .catch((err) => {
          if (draftInterfaceRequestIdRef.current !== requestId) return;

          setDraftCompiledContract(null);
          setDraftInterfaceContractStatus('error');
          setDraftInterfaceContractError(
            err instanceof Error
              ? err.message
              : 'Failed to refresh generated settings from the draft form.',
          );
        });
    }, 350);

    return () => window.clearTimeout(timer);
  }, [flowId, interfaceFormDirty, interfaceGraph]);

  const initialFlowStepTimeoutSeconds = isNew
    ? undefined
    : typeof flow?.definition_json?.step_timeout_seconds === 'number'
      ? flow.definition_json.step_timeout_seconds
      : undefined;
  const initialFlowExecutionAffinity = isNew
    ? 'distributed'
    : ((flow?.definition_json?.execution_affinity as
        | 'distributed'
        | 'shared'
        | 'explicit'
        | undefined) ?? 'distributed');
  const initialFlowExecutionWorker = isNew
    ? ''
    : (flow?.definition_json?.execution_worker as string | undefined) || '';
  const initialFlowNotificationTemplates =
    !isNew && flow?.definition_json?.notification_templates
      ? (flow.definition_json.notification_templates as FlowNotificationTemplateOverride)
      : undefined;
  const initialFlowRunLimits =
    !isNew && flow?.definition_json?.run_limits
      ? (flow.definition_json.run_limits as FlowRunLimits)
      : undefined;
  const initialFlowNetworkPolicy =
    !isNew && flow?.definition_json?.network_policy
      ? (flow.definition_json.network_policy as FlowNetworkPolicy)
      : undefined;

  // Name shown by the header field: the editor's live draft once it has pushed
  // its state up, and the seeded/loaded name before that first push.
  const currentFlowName =
    settingsState?.flowName ?? (isNew ? suggestedNewFlowName : (flow?.name ?? ''));
  // Saving the name goes through state the editor pushes up after it mounts,
  // so the confirm stays disabled for the moment before that arrives.
  // Not while a YAML apply saves: the reload after it would replace the name.
  const canSaveFlowName =
    settingsState != null && (!isNew || editorVersioningState != null) && !yamlApplying;

  const hasUnsavedChanges =
    (editorVersioningState?.hasUnsavedChanges ?? false) ||
    (filesDraftState?.hasUnsavedChanges ?? false) ||
    interfaceFormDirty;
  const hasDraftChanges =
    isNew ||
    (editorVersioningState?.hasDraftChanges ?? false) ||
    (filesDraftState?.hasUnsavedChanges ?? false) ||
    interfaceFormDirty;
  // YAML tab edits are kept apart from hasUnsavedChanges: Save Draft does not
  // save them (Apply in the tab does), but leaving would still lose them.
  const leaveLosesWork = hasUnsavedChanges || yamlEditDirty;
  // The bypass after a save covers only what that save wrote: a save or
  // commit from the toolbar does not apply YAML edits, so they still block.
  const navigationBlocker = useBlocker(
    useCallback(
      () => (hasUnsavedChanges && !allowPostSaveNavigationRef.current) || yamlEditDirty,
      [hasUnsavedChanges, yamlEditDirty],
    ),
  );

  useBeforeUnload(
    useCallback(
      (event) => {
        if (!leaveLosesWork) return;
        event.preventDefault();
        event.returnValue = '';
      },
      [leaveLosesWork],
    ),
  );

  const handleDiscardAndNavigate = useCallback(async () => {
    filesDraftState?.discardPendingChanges();
    navigationBlocker.proceed?.();
  }, [filesDraftState, navigationBlocker]);

  const handleCancelNavigation = useCallback(() => {
    navigationBlocker.reset?.();
  }, [navigationBlocker]);

  // Leave the editor without saving. Deliberately does NOT bypass the
  // navigation blocker: with unsaved changes the "Discard unsaved changes?"
  // dialog intercepts, so nothing is lost silently.
  const handleCancelEdit = useCallback(() => {
    navigate(!isNew && flowId ? `/flows/${flowId}` : '/flows');
  }, [navigate, isNew, flowId]);

  // Handle load versions
  const handleLoadVersions = useCallback(async (): Promise<FlowVersionSummary[]> => {
    if (!flowId) return [];

    const versions = await getFlowVersions(flowId);
    return versions.map((v) => ({
      version: v.version,
      message: v.message,
      createdAt: v.created_at,
      createdBy: v.created_by,
    }));
  }, [flowId]);

  // Handle compare versions
  const handleCompareVersions = useCallback(
    async (fromVersion: number, toVersion: number): Promise<FlowVersionComparison> => {
      if (!flowId) throw new Error('No flow ID');
      return await compareFlowVersions(flowId, fromVersion, toVersion);
    },
    [flowId],
  );

  // Handle load version definition (for readonly view)
  const handleLoadVersionDefinition = useCallback(
    async (version: number): Promise<{ definition_json: Record<string, unknown> }> => {
      if (!flowId) throw new Error('No flow ID');
      const versionDetail = await getFlowVersion(flowId, version);
      return { definition_json: versionDetail.definition_json as Record<string, unknown> };
    },
    [flowId],
  );

  // Handle run specific version
  const handleRunVersion = useCallback(
    (version: number) => {
      if (!flowId) return;
      // Navigate to runs page with flow selected and version specified
      navigate(`/runs/new?flowId=${flowId}&version=${version}`);
    },
    [flowId, navigate],
  );

  // Refresh flow data (used by FlowGitPanel after sync mode changes)
  const refreshFlow = useCallback(async () => {
    if (!flowId) return;
    setRefreshing(true);
    try {
      // A Git change can rewrite any part of the draft, so reload every tab
      // (form included) together with the revision that describes it.
      await reloadDraftFromServer();
    } catch (err) {
      console.warn('Failed to refresh flow:', err);
    } finally {
      setRefreshing(false);
    }
  }, [flowId, reloadDraftFromServer]);

  if (loading) {
    return (
      <div className="flex items-center justify-center h-96">
        <Loader2 className="w-8 h-8 animate-spin text-muted-foreground" />
      </div>
    );
  }

  if (error && !flow && !isNew) {
    return (
      <div className="p-6">
        <div className="flex items-center gap-4 mb-6">
          <Link to="/flows">
            <Button variant="ghost" size="sm">
              <ArrowLeft className="w-4 h-4 mr-2" />
              Back to Flows
            </Button>
          </Link>
        </div>
        <div className="bg-destructive/10 text-destructive px-4 py-3 rounded-lg">{error}</div>
      </div>
    );
  }

  return (
    <>
      <FlowEditorShell
        nameContent={
          <FlowNameField
            name={currentFlowName}
            onSave={handleFlowNameSave}
            onDraftChange={setHeaderNameDraft}
            alwaysEditing={isNew}
            saveLabel={isNew ? 'Create flow' : 'Save name'}
            busy={saving || yamlApplying}
            disabled={!canSaveFlowName}
            readOnly={!isNew && flow?.git?.sync_mode === 'readonly'}
          />
        }
        gateContent={
          isNew ? (
            <NewFlowGate
              name={headerNameDraft}
              saving={saving}
              disabled={!canSaveFlowName}
              onCreate={() => handleFlowNameSave(headerNameDraft.trim())}
            />
          ) : undefined
        }
        isNew={isNew}
        saving={saving || yamlApplying}
        lockTab={yamlApplying}
        error={error}
        backTo={
          !isNew && flowId
            ? { label: 'Flow detail', to: `/flows/${flowId}` }
            : { label: 'Flows', to: '/flows' }
        }
        hasUnsavedFileChanges={!isNew && (filesDraftState?.hasUnsavedChanges ?? false)}
        onDiscardFileChanges={!isNew ? () => filesDraftState?.discardPendingChanges() : undefined}
        headerActions={
          <>
            <Button variant="outline" onClick={handleCancelEdit}>
              <X className="w-4 h-4 mr-2" />
              Cancel edit
            </Button>
            {editorVersioningState && !isNew ? (
              <VersioningToolbar
                flowId={flowId}
                versioningInfo={versioningInfo ?? undefined}
                hasUnsavedChanges={hasUnsavedChanges}
                hasDraftChanges={hasDraftChanges}
                onSaveDraft={handleToolbarSaveDraft}
                onCommit={handleToolbarCommit}
                onRevertDraft={handleToolbarRevert}
                onRestoreVersion={editorVersioningState.restoreVersion}
                onLoadVersions={editorVersioningState.loadVersions}
                onCompareVersions={editorVersioningState.compareVersions}
                onRunVersion={editorVersioningState.runVersion}
                onLoadVersionDefinition={editorVersioningState.loadVersionDefinition}
                gitRepoName={
                  !isNew && flow?.git?.sync_mode === 'synced'
                    ? (flow.git.git_repo_name ?? undefined)
                    : undefined
                }
                gitBranch={
                  !isNew && flow?.git?.sync_mode === 'synced'
                    ? (flow.git.git_branch ?? undefined)
                    : undefined
                }
              />
            ) : undefined}
          </>
        }
        graphContent={
          <FlowGraphEditor
            key={flowId ?? 'new-flow'}
            flowId={flowId}
            initialName={isNew ? suggestedNewFlowName : flow?.name || ''}
            initialDescription={isNew ? '' : flow?.description || ''}
            initialTags={isNew ? {} : ((flow?.tags as Record<string, string>) ?? {})}
            initialDefinition={graphDefinition || undefined}
            targetRoles={isNew ? defaultNewFlowTargetRoles : derivedTargetRoles}
            initialStepTimeoutSeconds={initialFlowStepTimeoutSeconds}
            initialExecutionAffinity={initialFlowExecutionAffinity}
            initialExecutionWorker={initialFlowExecutionWorker}
            initialOutputs={initialOutputs}
            initialNotificationTemplates={initialFlowNotificationTemplates}
            initialRunLimits={initialFlowRunLimits}
            initialNetworkPolicy={initialFlowNetworkPolicy}
            readOnly={isNew ? false : flow?.git?.sync_mode === 'readonly'}
            versioningInfo={isNew ? undefined : (versioningInfo ?? undefined)}
            onSave={handleSave}
            onSaveDraft={handleSaveDraft}
            onCommit={handleCommit}
            onRevertDraft={handleRevertDraft}
            onRestoreVersion={handleRestoreVersion}
            onLoadVersions={handleLoadVersions}
            onCompareVersions={handleCompareVersions}
            onRunVersion={handleRunVersion}
            onLoadVersionDefinition={handleLoadVersionDefinition}
            onSettingsStateChange={setSettingsState}
            onVersioningStateChange={setEditorVersioningState}
          />
        }
        filesContent={
          isNew ? (
            <FilesTab readOnly />
          ) : (
            <FilesTab
              flowId={flowId}
              revisionToken={filesRevisionToken}
              onAttachmentsChanged={refreshVersioningInfo}
              onDraftStateChange={setFilesDraftState}
            />
          )
        }
        settingsContent={
          settingsState ? (
            <div className="h-full bg-background flex flex-col">
              {interfaceFormDirty && draftInterfaceContractStatus === 'loading' && (
                <div className="border-b border-border bg-muted/40 px-4 py-2 text-xs text-muted-foreground">
                  Updating generated parameters from the draft form…
                </div>
              )}
              {interfaceFormDirty && draftInterfaceContractStatus === 'invalid' && (
                <div className="border-b border-border bg-warning/10 px-4 py-2 text-xs text-warning">
                  Draft form changes currently have validation problems, so generated parameters are
                  temporarily unavailable until the form compiles again.
                </div>
              )}
              {interfaceFormDirty && draftInterfaceContractStatus === 'error' && (
                <div className="border-b border-border bg-destructive/10 px-4 py-2 text-xs text-destructive">
                  {draftInterfaceContractError ??
                    'Failed to refresh generated parameters from the draft form.'}
                </div>
              )}
              <div className="min-h-0 flex-1">
                <FlowSettingsPanel
                  // A git read-only flow refuses every write at the API, so
                  // its settings must not look editable here either.
                  readOnly={!isNew && flow?.git?.sync_mode === 'readonly'}
                  flowId={settingsState.flowId}
                  flowDescription={settingsState.flowDescription}
                  flowTags={settingsState.flowTags}
                  stepTimeoutSeconds={settingsState.stepTimeoutSeconds}
                  executionAffinity={settingsState.executionAffinity}
                  executionWorker={settingsState.executionWorker}
                  outputs={settingsState.outputs}
                  parameters={contractFields}
                  subscriptions={settingsState.subscriptions}
                  availableDestinations={settingsState.availableDestinations}
                  notificationTemplates={settingsState.notificationTemplates}
                  runLimits={settingsState.runLimits}
                  networkPolicy={settingsState.networkPolicy}
                  graphSettings={settingsState.graphSettings}
                  onFlowDescriptionChange={settingsState.setFlowDescription}
                  onFlowTagsChange={settingsState.setFlowTags}
                  onStepTimeoutSecondsChange={settingsState.setStepTimeoutSeconds}
                  onExecutionAffinityChange={settingsState.setExecutionAffinity}
                  onExecutionWorkerChange={settingsState.setExecutionWorker}
                  onOutputsChange={settingsState.setOutputs}
                  onNotificationTemplatesChange={settingsState.setNotificationTemplates}
                  onRunLimitsChange={settingsState.setRunLimits}
                  onNetworkPolicyChange={settingsState.setNetworkPolicy}
                  onGraphSettingsChange={settingsState.setGraphSettings}
                  onSubscriptionsChange={settingsState.setSubscriptions}
                  onClose={() => {}}
                  mode="tab"
                />
              </div>
            </div>
          ) : (
            <div className="flex items-center justify-center h-full text-muted-foreground">
              Loading settings...
            </div>
          )
        }
        yamlContent={
          !isNew && flowId ? (
            <FlowYamlPreview
              flowId={flowId}
              editable={flow?.git?.sync_mode !== 'readonly'}
              // Applying reloads every tab from the saved draft, which would
              // drop unsaved edits made elsewhere, so they must be saved first.
              editBlockedReason={
                hasUnsavedChanges
                  ? 'Save or discard your unsaved changes in the other tabs first.'
                  : null
              }
              onApplied={reloadDraftFromServer}
              onDirtyChange={setYamlEditDirty}
              onApplyingChange={setYamlApplying}
              committedVersion={versioningInfo?.committedVersion}
              draftRevision={
                versioningInfo
                  ? `${versioningInfo.draftHash ?? ''}:${versioningInfo.draftUpdatedAt ?? ''}`
                  : null
              }
            />
          ) : undefined
        }
        formContent={
          !isNew && flowId ? (
            <FlowInterfaceBuilderPage
              embedded
              managed
              readOnly={flow?.git?.sync_mode === 'readonly'}
              onGraphChange={handleInterfaceGraphChange}
              reseedNonce={interfaceReseedNonce}
            />
          ) : undefined
        }
        gitContent={
          !isNew && flow ? (
            <div className="overflow-auto h-full p-6 space-y-6">
              <FlowGitPanel
                flowId={flow.id}
                git={flow.git ?? null}
                flowName={flow.name}
                onRefresh={refreshFlow}
                isRefreshing={refreshing}
                mode="manage"
              />
              <GitSyncHistory flowId={flow.id} limit={10} collapsible />
            </div>
          ) : undefined
        }
      />
      <ConfirmDialog
        open={navigationBlocker.state === 'blocked'}
        onOpenChange={(open) => {
          if (!open) handleCancelNavigation();
        }}
        title="Discard unsaved changes?"
        description="You have unsaved changes. Discard them and leave this page?"
        confirmLabel="Discard changes"
        cancelLabel="Stay on page"
        variant="destructive"
        onConfirm={handleDiscardAndNavigate}
      />
    </>
  );
}
