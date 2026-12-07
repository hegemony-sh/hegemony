// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * ContainerStepFilesTab - shows a container step which flow files it will
 * mount, and where.
 *
 * Container steps mount the flow's attachments into the container filesystem,
 * and the mapping is easy to get wrong. This tab renders the flow's attachment
 * tree next to the predicted mount paths and the artifacts the step is
 * expected to produce, so an author can see the result before running
 * anything.
 */

import { useCallback, useEffect, useMemo, useState } from 'react';
import { ChevronDown, Loader2 } from 'lucide-react';
import { listFlowAttachments } from '@/api/client';
import type { FlowAttachmentRead } from '@/api/contract';
import {
  buildAttachmentTree,
  matchesMountedFiles,
  type FileTreeNode,
} from '@/components/files/attachmentTree';
import { FileTree } from '@/components/files/FileTree';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from '@/components/ui/collapsible';
import { ErrorBanner } from '@/components/ui/error-banner';
import type { StepNodeData } from './types';

interface ArtifactSourceNodePreview {
  id: string;
  name: string;
  type: string;
  handler?: string;
  params?: Record<string, unknown>;
  target_selectors?: Array<Record<string, unknown>>;
}

interface PredictedArtifactPreview {
  name: string;
  kind?: string;
  usesTargetPlaceholder?: boolean;
}

interface ArtifactMountPreview {
  stepId: string;
  stepLabel: string;
  absolutePath: string;
  files: PredictedArtifactPreview[];
}

interface StepOutputMountPreview {
  stepId: string;
  stepLabel: string;
  absolutePath: string;
  files: PredictedArtifactPreview[];
}

interface ContainerStepFilesTabProps {
  nodeId: string;
  data: StepNodeData;
  flowId?: string;
  artifactSourceNodes: ArtifactSourceNodePreview[];
  hasSharedWorkspace: boolean;
}

const ARTIFACT_FILENAME_SANITIZER = /[^A-Za-z0-9._-]+/g;
const TARGET_NAME_PREVIEW_PLACEHOLDER = 'device_name';
const STEP_OUTPUT_PREVIEW_FILES = [
  'details.json',
  'output.json',
  'metrics.json',
  'status.txt',
  'summary.txt',
  'step_id.txt',
] as const;
const LOADING_NOTICE_CLASS_NAME = [
  'flex items-center gap-2 rounded-md border border-border',
  'bg-background/70 px-3 py-2 text-sm text-muted-foreground',
].join(' ');
const INFO_PANEL_CLASS_NAME =
  'space-y-2 rounded-md border border-border bg-background/70 p-3 text-xs text-muted-foreground';
const HELP_TRIGGER_CLASS_NAME = [
  'flex w-full items-start justify-between gap-3 px-3 py-3 text-left transition-colors',
  'hover:bg-muted/40',
].join(' ');
const HELP_CHEVRON_CLASS_NAME = [
  'mt-0.5 h-4 w-4 shrink-0 text-muted-foreground transition-transform',
  '[[data-state=open]>&]:rotate-180',
].join(' ');
const STEP_OUTPUT_FILE_DESCRIPTIONS = [
  {
    name: 'details.json',
    description: [
      'Pretty-printed JSON snapshot of the full upstream step output object,',
      'including status, summary, output, metrics, and any handler-specific',
      'keys that were recorded.',
    ].join(' '),
  },
  {
    name: 'output.json',
    description: [
      "Pretty-printed JSON copy of the upstream step's output object only.",
      'For actions.run_container, this is the chain-friendly output snapshot and',
      'currently includes stdout and stderr keys when the handler returned them.',
      'If no output object was produced, this file contains {}.',
    ].join(' '),
  },
  {
    name: 'metrics.json',
    description: [
      "Pretty-printed JSON copy of the upstream step's metrics object only.",
      'If that section is missing or not an object, this file contains {}.',
    ].join(' '),
  },
  {
    name: 'status.txt',
    description: 'Plain-text copy of the upstream step status field.',
  },
  {
    name: 'summary.txt',
    description: 'Plain-text copy of the upstream step summary field.',
  },
  {
    name: 'step_id.txt',
    description: [
      'Plain-text copy of the original upstream step ID, even if the folder',
      'name had to be sanitized for filesystem safety.',
    ].join(' '),
  },
] as const;

export function ContainerStepFilesTab({
  nodeId,
  data,
  flowId,
  artifactSourceNodes,
  hasSharedWorkspace,
}: ContainerStepFilesTabProps) {
  const [attachments, setAttachments] = useState<FlowAttachmentRead[]>([]);
  const [loadingAttachments, setLoadingAttachments] = useState(false);
  const [attachmentsError, setAttachmentsError] = useState<string | null>(null);

  const attachmentsPath = useMemo(
    () => normalizeContainerPath(data.params?.attachments_path, '/attachments'),
    [data.params?.attachments_path],
  );
  const artifactsPath = useMemo(
    () => normalizeContainerPath(data.params?.artifacts_path, '/artifacts'),
    [data.params?.artifacts_path],
  );
  const newArtifactsPath = useMemo(
    () =>
      normalizeContainerPath(
        data.params?.new_artifacts_path,
        joinContainerPath(artifactsPath, 'new'),
      ),
    [artifactsPath, data.params?.new_artifacts_path],
  );
  const workingDir = useMemo(
    () => normalizeContainerPath(data.params?.working_dir, '/workspace'),
    [data.params?.working_dir],
  );
  const stepOutputsPath = useMemo(
    () => normalizeContainerPath(data.params?.step_outputs_path, '/step_outputs'),
    [data.params?.step_outputs_path],
  );
  const sharedPath = useMemo(
    () => normalizeContainerPath(data.params?.shared_path, '/shared'),
    [data.params?.shared_path],
  );
  const mountedFiles = data.mounted_files;
  const hasMountedArtifactsParam = useMemo(
    () => hasParamKey(data.params, 'mounted_artifacts'),
    [data.params],
  );
  const mountedStepOutputs = useMemo(() => {
    if (!Array.isArray(data.params?.mounted_step_outputs)) {
      return null;
    }

    return normalizeStringArray(data.params.mounted_step_outputs);
  }, [data.params?.mounted_step_outputs]);

  const loadAttachments = useCallback(async () => {
    if (!flowId) {
      setAttachments([]);
      setAttachmentsError(null);
      setLoadingAttachments(false);
      return;
    }

    setLoadingAttachments(true);
    setAttachmentsError(null);
    try {
      const nextAttachments = await listFlowAttachments(flowId);
      setAttachments(nextAttachments);
    } catch (error) {
      setAttachments([]);
      setAttachmentsError(error instanceof Error ? error.message : 'Failed to load attachments');
    } finally {
      setLoadingAttachments(false);
    }
  }, [flowId]);

  useEffect(() => {
    void loadAttachments();
  }, [loadAttachments]);

  const filteredAttachments = useMemo(() => {
    if (mountedFiles === null || mountedFiles === undefined) {
      return attachments;
    }
    if (mountedFiles.length === 0) {
      return [];
    }
    return attachments.filter((attachment) =>
      matchesMountedFiles(attachment.filename, mountedFiles),
    );
  }, [attachments, mountedFiles]);

  const attachmentTree = useMemo(
    () => buildAttachmentTree(filteredAttachments),
    [filteredAttachments],
  );

  const legacyArtifactMounts = useMemo(
    () =>
      parseLegacyArtifactMountPreviews(
        data.params?.mount_step_artifacts,
        artifactSourceNodes,
        workingDir,
      ),
    [artifactSourceNodes, data.params?.mount_step_artifacts, workingDir],
  );

  const usesLegacyArtifactMounts = !hasMountedArtifactsParam && legacyArtifactMounts.length > 0;

  const mountedArtifacts = useMemo(() => {
    if (usesLegacyArtifactMounts) {
      return Array.from(new Set(legacyArtifactMounts.map((entry) => entry.stepId)));
    }

    if (!Array.isArray(data.params?.mounted_artifacts)) {
      return null;
    }

    return normalizeStringArray(data.params.mounted_artifacts);
  }, [data.params?.mounted_artifacts, legacyArtifactMounts, usesLegacyArtifactMounts]);

  const artifactDirectories = useMemo(() => {
    if (usesLegacyArtifactMounts) {
      return legacyArtifactMounts;
    }

    return buildArtifactDirectoryPreviews({
      artifactSourceNodes,
      mountedArtifacts,
      artifactsPath,
    });
  }, [
    artifactSourceNodes,
    artifactsPath,
    legacyArtifactMounts,
    mountedArtifacts,
    usesLegacyArtifactMounts,
  ]);

  const attachmentModeBadge = useMemo(() => {
    if (mountedFiles === null || mountedFiles === undefined) {
      return 'All flow files';
    }
    if (mountedFiles.length === 0) {
      return 'No flow files';
    }
    return `${mountedFiles.length} selected`;
  }, [mountedFiles]);

  const artifactModeBadge = useMemo(() => {
    if (usesLegacyArtifactMounts) {
      const mountSuffix = legacyArtifactMounts.length === 1 ? '' : 's';
      return `${legacyArtifactMounts.length} legacy mount${mountSuffix}`;
    }
    if (mountedArtifacts === null) {
      return artifactSourceNodes.length > 0 ? 'All upstream artifacts' : 'No upstream steps';
    }
    if (mountedArtifacts.length === 0) {
      return 'No upstream artifacts';
    }
    return `${mountedArtifacts.length} selected`;
  }, [
    artifactSourceNodes.length,
    legacyArtifactMounts.length,
    mountedArtifacts,
    usesLegacyArtifactMounts,
  ]);
  const stepOutputModeBadge = useMemo(() => {
    if (mountedStepOutputs === null) {
      return artifactSourceNodes.length > 0 ? 'All step outputs' : 'No upstream steps';
    }
    if (mountedStepOutputs.length === 0) {
      return 'No step outputs';
    }
    return `${mountedStepOutputs.length} selected`;
  }, [artifactSourceNodes.length, mountedStepOutputs]);
  const artifactPreviewUsesTargetPlaceholder = useMemo(
    () =>
      artifactDirectories.some((directory) =>
        directory.files.some((file) => file.usesTargetPlaceholder),
      ),
    [artifactDirectories],
  );
  const stepsWithRuntimeOnlyArtifactPreview = useMemo(
    () =>
      artifactDirectories
        .filter((directory) => directory.files.length === 0)
        .map((directory) => directory.stepLabel),
    [artifactDirectories],
  );
  const stepOutputDirectories = useMemo(
    () =>
      buildStepOutputDirectoryPreviews({
        stepNodes: artifactSourceNodes,
        mountedStepOutputs,
        stepOutputsPath,
      }),
    [artifactSourceNodes, mountedStepOutputs, stepOutputsPath],
  );

  const containerTree = useMemo(
    () =>
      buildContainerFilesystemTree({
        attachmentsPath,
        attachmentTree,
        artifactsPath,
        artifactDirectories,
        newArtifactsPath,
        sharedPath,
        stepOutputsPath,
        stepOutputDirectories,
        usesLegacyArtifactMounts,
        workingDir,
        hasSharedWorkspace,
      }),
    [
      artifactDirectories,
      attachmentTree,
      attachmentsPath,
      artifactsPath,
      hasSharedWorkspace,
      newArtifactsPath,
      sharedPath,
      stepOutputDirectories,
      stepOutputsPath,
      usesLegacyArtifactMounts,
      workingDir,
    ],
  );

  const containerTreeRootPaths = useMemo(
    () => containerTree.map((node) => node.path),
    [containerTree],
  );

  const stepOutputScope = `steps.${nodeId}`;
  const stepOutputFolderPattern = useMemo(
    () => `${joinContainerPath(stepOutputsPath, '<step-id>')}/`,
    [stepOutputsPath],
  );
  const newArtifactFilePattern = useMemo(
    () => joinContainerPath(newArtifactsPath, '<relative-file>'),
    [newArtifactsPath],
  );

  return (
    <div className="space-y-4">
      <div className="space-y-3 rounded-md border border-border bg-muted/20 p-3">
        <div className="flex items-start justify-between gap-3">
          <div className="space-y-1">
            <p className="text-sm font-medium">Container filesystem view</p>
            <p className="text-xs text-muted-foreground">
              Shows the paths this step sees inside the container at runtime.
            </p>
          </div>
          <div className="flex flex-wrap items-center justify-end gap-2">
            <Badge variant="outline">{attachmentModeBadge}</Badge>
            <Badge variant="outline">{artifactModeBadge}</Badge>
            <Badge variant="outline">{stepOutputModeBadge}</Badge>
            {hasSharedWorkspace ? <Badge variant="secondary">{sharedPath} mounted</Badge> : null}
          </div>
        </div>

        {loadingAttachments ? (
          <div className={LOADING_NOTICE_CLASS_NAME}>
            <Loader2 className="h-4 w-4 animate-spin" />
            Loading attachment preview…
          </div>
        ) : null}

        {attachmentsError ? (
          <div className="space-y-2">
            <ErrorBanner error={attachmentsError} />
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={() => void loadAttachments()}
            >
              Retry
            </Button>
          </div>
        ) : null}

        <div className="rounded-md border border-border bg-background/70 p-3">
          <FileTree
            tree={containerTree}
            selectedPath={null}
            onOpenFile={() => undefined}
            getCopyPath={(node) => node.path}
            virtualRootPaths={containerTreeRootPaths}
            readOnly
          />
        </div>

        {!flowId ? (
          <p className="text-xs text-muted-foreground">
            Save the flow first to preview which attachment files will appear here.
          </p>
        ) : mountedFiles !== null && mountedFiles !== undefined && mountedFiles.length === 0 ? (
          <p className="text-xs text-muted-foreground">
            This step is configured to mount no flow attachments.
          </p>
        ) : attachments.length === 0 ? (
          <p className="text-xs text-muted-foreground">
            No flow attachments exist yet. Add files in the flow Files tab.
          </p>
        ) : filteredAttachments.length === 0 ? (
          <p className="text-xs text-muted-foreground">
            None of the current flow attachments match this step’s attachment selectors.
          </p>
        ) : null}

        {usesLegacyArtifactMounts ? (
          <p className="text-xs text-muted-foreground">
            This step still uses legacy custom artifact mount paths from an older flow definition.
            Editing the artifact controls below will migrate it to the shared{' '}
            <code className="mx-1">{artifactsPath}</code>
            root model.
          </p>
        ) : Array.isArray(mountedArtifacts) && mountedArtifacts.length === 0 ? (
          <p className="text-xs text-muted-foreground">
            This step is configured to mount no upstream step artifacts.
          </p>
        ) : artifactSourceNodes.length === 0 ? (
          <p className="text-xs text-muted-foreground">
            No upstream steps are available yet, so the artifacts root is currently empty.
          </p>
        ) : null}

        {stepsWithRuntimeOnlyArtifactPreview.length > 0 ? (
          <p className="text-xs text-muted-foreground">
            Some upstream steps only determine artifact filenames at runtime—or may not emit
            artifacts for this handler—so this preview can currently show only their folders:{' '}
            {stepsWithRuntimeOnlyArtifactPreview.join(', ')}.
          </p>
        ) : null}

        {artifactPreviewUsesTargetPlaceholder ? (
          <p className="text-xs text-muted-foreground">
            Files shown with <code className="mx-1">{TARGET_NAME_PREVIEW_PLACEHOLDER}</code> are
            per-target previews; actual device names are resolved when the run starts.
          </p>
        ) : null}
      </div>

      <Collapsible defaultOpen={false} className="rounded-md border border-border bg-muted/20">
        <CollapsibleTrigger asChild>
          <button type="button" className={HELP_TRIGGER_CLASS_NAME}>
            <div className="space-y-1">
              <p className="text-sm font-medium">How file mounts work</p>
              <p className="text-xs text-muted-foreground">
                Expand for the full guide to effective mount paths, selection behavior, edit/sync
                rules, and step output snapshot files.
              </p>
            </div>
            <ChevronDown className={HELP_CHEVRON_CLASS_NAME} />
          </button>
        </CollapsibleTrigger>
        <CollapsibleContent className="border-t border-border px-3 pb-3 pt-3">
          <div className={INFO_PANEL_CLASS_NAME}>
            <div className="space-y-1">
              <p className="font-medium text-foreground">Effective paths and selection rules</p>
              <ul className="list-disc space-y-1 pl-5">
                <li>
                  The roots shown in this preview already reflect this step’s current mount-path
                  overrides, so changing the path fields below changes both the preview and the
                  runtime container paths.
                </li>
                <li>
                  Flow attachments are copied under <code className="mx-1">{attachmentsPath}</code>{' '}
                  and follow this step’s flow-file selector. If nothing is selected, the root still
                  exists but stays empty.
                </li>
                <li>
                  {usesLegacyArtifactMounts ? (
                    <>
                      Legacy artifact mounts keep their saved custom paths inside{' '}
                      <code className="mx-1">{workingDir}</code>
                      until you switch them to the shared{' '}
                      <code className="mx-1">{artifactsPath}</code> root model.
                    </>
                  ) : (
                    <>
                      Upstream artifacts are copied under{' '}
                      <code className="mx-1">{artifactsPath}</code> with one folder per upstream
                      predecessor step. “All” means all upstream predecessors for this step; “None”
                      leaves the root present but empty. Current mode:{' '}
                      <span className="font-medium">{artifactModeBadge}</span>.
                    </>
                  )}
                </li>
                <li>
                  New text artifacts produced by this step are harvested only from{' '}
                  <code className="mx-1">{newArtifactsPath}</code>. That folder is precreated even
                  when empty so scripts can reliably drop files there.
                </li>
                <li>
                  Completed upstream step outputs are copied under{' '}
                  <code className="mx-1">{stepOutputsPath}</code> with one folder per upstream
                  predecessor step. Current mode:{' '}
                  <span className="font-medium">{stepOutputModeBadge}</span>.
                </li>
                <li>
                  {hasSharedWorkspace ? (
                    <>
                      Shared run data is mounted at <code className="mx-1">{sharedPath}</code>.
                      Files written there remain available to later shared or explicit container
                      steps in the same run.
                    </>
                  ) : (
                    <>
                      Shared run data is not mounted for this step right now because its execution
                      affinity is not shared or explicit. If you switch to a shared-capable
                      affinity, it will appear at <code className="mx-1">{sharedPath}</code>.
                    </>
                  )}
                </li>
                <li>
                  Container commands run with <code className="mx-1">{workingDir}</code> as the
                  working directory.
                </li>
              </ul>
            </div>

            <div className="space-y-1">
              <p className="font-medium text-foreground">If you edit files in the container</p>
              <ul className="list-disc space-y-1 pl-5">
                <li>
                  Files under attachments, artifacts, and step outputs are regular files inside the
                  container, so your commands can read and modify them.
                </li>
                <li>
                  Those edits stay local to this container step. They do not sync back to the
                  original flow attachments, upstream artifacts, or upstream step-output records
                  automatically.
                </li>
                <li>
                  Write newly generated UTF-8 text files into{' '}
                  <code className="mx-1">{newArtifactsPath}</code> when you want the platform to
                  upload them as step artifacts after the container exits. Files written elsewhere
                  are not auto-uploaded.
                </li>
                <li>
                  To carry modified or generated files forward, copy or write them into{' '}
                  <code className="mx-1">{sharedPath}</code> when the shared workspace is mounted,
                  or emit artifacts / structured step output from this step.
                </li>
              </ul>
            </div>

            <div className="space-y-1">
              <p className="font-medium text-foreground">Inside each step output folder</p>
              <p>
                Each selected upstream predecessor step gets a folder like{' '}
                <code className="mx-1">{stepOutputFolderPattern}</code>. Folder names are sanitized
                for filesystem safety, so <code className="mx-1">step_id.txt</code> keeps the
                original step ID.
              </p>
              <ul className="list-disc space-y-1 pl-5">
                {STEP_OUTPUT_FILE_DESCRIPTIONS.map((file) => (
                  <li key={file.name}>
                    <code className="mx-1">{file.name}</code>
                    {file.description}
                  </li>
                ))}
              </ul>
            </div>

            <div className="space-y-1">
              <p className="font-medium text-foreground">After this step finishes</p>
              <ul className="list-disc space-y-1 pl-5">
                <li>
                  Any new UTF-8 text file written under{' '}
                  <code className="mx-1">{newArtifactsPath}</code> is uploaded as a step artifact,
                  using its relative path inside that folder as the artifact name (for example{' '}
                  <code className="mx-1">{newArtifactFilePattern}</code>). Binary or non-text files
                  there are skipped.
                </li>
                <li>
                  This step’s own step-output summary becomes available to later steps as{' '}
                  <code className="mx-1">{stepOutputScope}.*</code>. That summary exposes fields
                  such as <code className="mx-1">summary</code>,{' '}
                  <code className="mx-1">status</code>, <code className="mx-1">success</code>,{' '}
                  <code className="mx-1">error</code>, <code className="mx-1">metrics</code>,{' '}
                  <code className="mx-1">evidence_count</code>,{' '}
                  <code className="mx-1">finished_at</code>, and{' '}
                  <code className="mx-1">output</code>.
                </li>
                <li>
                  For <code className="mx-1">actions.run_container</code>, standard output and
                  standard error are captured both as the{' '}
                  <code className="mx-1">container_output</code> evidence artifact and in the
                  chained step output under <code className="mx-1">{stepOutputScope}.output</code>{' '}
                  plus <code className="mx-1">{stepOutputFolderPattern}output.json</code>. The
                  evidence artifact is the richer artifact record; the chained copy is the
                  step-output snapshot used for downstream references.
                </li>
                <li>
                  Hover any file or folder in the tree to copy its full container path for scripts,
                  commands, or documentation.
                </li>
              </ul>
            </div>
          </div>
        </CollapsibleContent>
      </Collapsible>
    </div>
  );
}

function hasParamKey(params: Record<string, unknown> | undefined, key: string): boolean {
  return !!params && Object.prototype.hasOwnProperty.call(params, key);
}

function normalizeStringArray(value: unknown): string[] {
  if (!Array.isArray(value)) {
    return [];
  }

  const normalized: string[] = [];
  const seen = new Set<string>();
  for (const entry of value) {
    if (typeof entry !== 'string' || !entry.trim()) {
      continue;
    }
    const next = entry.trim();
    if (seen.has(next)) {
      continue;
    }
    seen.add(next);
    normalized.push(next);
  }

  return normalized;
}

function normalizeContainerPath(value: unknown, fallback: string): string {
  if (typeof value !== 'string' || !value.trim()) {
    return fallback;
  }

  const normalized = value.trim().replace(/\/+/g, '/').replace(/\/+$/, '');
  if (!normalized) {
    return '/';
  }
  const absolute = normalized.startsWith('/') ? normalized : `/${normalized}`;
  if (absolute.split('/').some((segment) => segment === '..')) {
    return fallback;
  }
  return absolute;
}

function normalizeRelativeDirectory(value: unknown, fallback: string): string {
  const raw = typeof value === 'string' && value.trim() ? value.trim() : fallback;
  const normalized = raw.replace(/^\/+/, '').replace(/\/+/g, '/').replace(/\/+$/, '');
  return normalized ? `${normalized}/` : '';
}

function joinContainerPath(basePath: string, relativePath: string): string {
  const cleanBase = normalizeContainerPath(basePath, '/');
  const cleanRelative = relativePath.replace(/^\/+/, '').replace(/\/+$/, '');
  if (!cleanRelative) {
    return cleanBase;
  }
  return cleanBase === '/' ? `/${cleanRelative}` : `${cleanBase}/${cleanRelative}`;
}

function sanitizeArtifactFilename(name: string): string {
  const cleaned = (name || '')
    .replace(ARTIFACT_FILENAME_SANITIZER, '_')
    .replace(/^[._-]+|[._-]+$/g, '');
  return (cleaned || 'artifact').slice(0, 200);
}

function sanitizeStepOutputDirectoryName(stepId: string): string {
  return sanitizeArtifactFilename(stepId || 'step');
}

function createArtifactPreview(
  name: string,
  kind?: string,
  usesTargetPlaceholder = false,
): PredictedArtifactPreview {
  return {
    name: sanitizeArtifactFilename(name),
    ...(kind ? { kind } : {}),
    ...(usesTargetPlaceholder ? { usesTargetPlaceholder: true } : {}),
  };
}

function getStringParam(params: Record<string, unknown> | undefined, key: string): string | null {
  const value = params?.[key];
  return typeof value === 'string' && value.trim() ? value.trim() : null;
}

function getStringArrayParam(params: Record<string, unknown> | undefined, key: string): string[] {
  return normalizeStringArray(params?.[key]);
}

function resolveArtifactTargetPreview(selectors: Array<Record<string, unknown>> | undefined): {
  labels: string[];
  countKnown: boolean;
} {
  const labels: string[] = [];
  const seen = new Set<string>();
  let hasDynamicTargets = false;

  for (const selector of selectors ?? []) {
    if (selector.type === 'ip' && Array.isArray(selector.addresses)) {
      for (const address of selector.addresses) {
        if (typeof address !== 'string' || !address.trim()) {
          continue;
        }

        const normalized = address.trim();
        if (seen.has(normalized)) {
          continue;
        }

        seen.add(normalized);
        labels.push(normalized);
      }
      continue;
    }

    if (selector.type === 'role' || selector.type === 'role_member') {
      hasDynamicTargets = true;
    }
  }

  if (hasDynamicTargets || labels.length === 0) {
    if (!seen.has(TARGET_NAME_PREVIEW_PLACEHOLDER)) {
      labels.push(TARGET_NAME_PREVIEW_PLACEHOLDER);
    }
  }

  return {
    labels,
    countKnown: !hasDynamicTargets && labels.length > 0,
  };
}

function isLikelyConfigCommandSet(commands: string[]): boolean {
  if (commands.length === 0) {
    return false;
  }

  const firstCommand = commands[0]?.trim().toLowerCase();
  return (
    firstCommand === 'configure terminal' ||
    firstCommand === 'conf t' ||
    firstCommand === 'config t'
  );
}

function buildPerTargetArtifactPreviews(
  labels: string[],
  buildName: (targetLabel: string) => string,
  kind?: string,
): PredictedArtifactPreview[] {
  return labels.map((label) =>
    createArtifactPreview(buildName(label), kind, label === TARGET_NAME_PREVIEW_PLACEHOLDER),
  );
}

function buildConditionallyTargetScopedArtifactPreviews({
  labels,
  countKnown,
  singleTargetName,
  multiTargetName,
  kind,
}: {
  labels: string[];
  countKnown: boolean;
  singleTargetName: () => string;
  multiTargetName: (targetLabel: string) => string;
  kind?: string;
}): PredictedArtifactPreview[] {
  if (countKnown && labels.length === 1) {
    return [createArtifactPreview(singleTargetName(), kind)];
  }

  return buildPerTargetArtifactPreviews(labels, multiTargetName, kind);
}

function inferArtifactPreviewsForStep(node: ArtifactSourceNodePreview): PredictedArtifactPreview[] {
  const handler = node.handler;
  const params = node.params;
  const targetPreview = resolveArtifactTargetPreview(node.target_selectors);

  switch (handler) {
    case 'container.run':
      return [createArtifactPreview(`container_output_${node.id}`, 'container_output')];
    case 'general.sleep':
      return [createArtifactPreview('sleep_completed', 'step_result')];
    case 'evidence.compare': {
      const precheckStepId = getStringParam(params, 'precheck_step_id');
      if (!precheckStepId) {
        return [];
      }

      const postcheckStepId = getStringParam(params, 'postcheck_step_id') || 'current';
      return [
        createArtifactPreview(
          `compare_evidence_${precheckStepId}_vs_${postcheckStepId}`,
          'comparison_result',
        ),
      ];
    }
    case 'evidence.assert':
      return [createArtifactPreview('assertion', 'assertion_result')];
    case 'flow.notify':
      return [createArtifactPreview('notification_result', 'step_result')];
    case 'netcli.collect_evidence': {
      const commands = getStringArrayParam(params, 'commands');
      return commands.flatMap((command) =>
        buildPerTargetArtifactPreviews(
          targetPreview.labels,
          (targetLabel) => `${targetLabel}:${command}`,
          'cli_output',
        ),
      );
    }
    case 'netcli.execute': {
      const commands = getStringArrayParam(params, 'commands');
      if (commands.length === 0) {
        return [];
      }

      if (isLikelyConfigCommandSet(commands)) {
        return buildConditionallyTargetScopedArtifactPreviews({
          labels: targetPreview.labels,
          countKnown: targetPreview.countKnown,
          singleTargetName: () => 'Configuration',
          multiTargetName: (targetLabel) => `Configuration (${targetLabel})`,
          kind: 'cli_output',
        });
      }

      return commands.flatMap((command) =>
        buildConditionallyTargetScopedArtifactPreviews({
          labels: targetPreview.labels,
          countKnown: targetPreview.countKnown,
          singleTargetName: () => command,
          multiTargetName: (targetLabel) => `${command} (${targetLabel})`,
          kind: 'cli_output',
        }),
      );
    }
    case 'probe.wait_reachable':
      return buildPerTargetArtifactPreviews(
        targetPreview.labels,
        (targetLabel) => `reachability_check_${targetLabel}`,
        'transport_meta',
      );
    case 'probe.connectivity': {
      const checkType = getStringParam(params, 'check_type') || 'tcp_connect';
      return buildPerTargetArtifactPreviews(
        targetPreview.labels,
        (targetLabel) => `connectivity_${checkType}_${targetLabel}`,
        'transport_meta',
      );
    }
    default:
      return [];
  }
}

function filterArtifactPreviewsByKind(
  previews: PredictedArtifactPreview[],
  kindFilter: unknown,
): PredictedArtifactPreview[] {
  if (typeof kindFilter !== 'string' || !kindFilter.trim()) {
    return previews;
  }

  return previews.filter((preview) => preview.kind === kindFilter.trim());
}

function buildArtifactDirectoryPreviews({
  artifactSourceNodes,
  mountedArtifacts,
  artifactsPath,
}: {
  artifactSourceNodes: ArtifactSourceNodePreview[];
  mountedArtifacts: string[] | null;
  artifactsPath: string;
}): ArtifactMountPreview[] {
  const nodesById = new Map(artifactSourceNodes.map((node) => [node.id, node]));
  const selectedStepIds = mountedArtifacts ?? artifactSourceNodes.map((node) => node.id);
  const previews: ArtifactMountPreview[] = [];
  const seen = new Set<string>();

  for (const stepId of selectedStepIds) {
    if (seen.has(stepId)) {
      continue;
    }
    seen.add(stepId);
    const node = nodesById.get(stepId);
    previews.push({
      stepId,
      stepLabel: node?.name || stepId,
      absolutePath: joinContainerPath(artifactsPath, stepId),
      files: node ? inferArtifactPreviewsForStep(node) : [],
    });
  }

  return previews;
}

function parseLegacyArtifactMountPreviews(
  value: unknown,
  stepNodes: ArtifactSourceNodePreview[],
  workingDir: string,
): ArtifactMountPreview[] {
  if (!Array.isArray(value)) {
    return [];
  }

  const stepsById = new Map(stepNodes.map((node) => [node.id, node]));
  const previews: ArtifactMountPreview[] = [];

  for (const entry of value) {
    if (!entry || typeof entry !== 'object') {
      continue;
    }

    const stepId = typeof entry.step === 'string' ? entry.step.trim() : '';
    if (!stepId) {
      continue;
    }

    const relativePath = normalizeRelativeDirectory(entry.as, `artifacts/${stepId}`);
    const sourceNode = stepsById.get(stepId);
    previews.push({
      stepId,
      stepLabel: sourceNode?.name || stepId,
      absolutePath: joinContainerPath(workingDir, relativePath),
      files: filterArtifactPreviewsByKind(
        sourceNode ? inferArtifactPreviewsForStep(sourceNode) : [],
        entry.kind,
      ),
    });
  }

  return previews;
}

function buildStepOutputDirectoryPreviews({
  stepNodes,
  mountedStepOutputs,
  stepOutputsPath,
}: {
  stepNodes: ArtifactSourceNodePreview[];
  mountedStepOutputs: string[] | null;
  stepOutputsPath: string;
}): StepOutputMountPreview[] {
  const nodesById = new Map(stepNodes.map((node) => [node.id, node]));
  const selectedStepIds = mountedStepOutputs ?? stepNodes.map((node) => node.id);
  const previews: StepOutputMountPreview[] = [];
  const seen = new Set<string>();

  for (const stepId of selectedStepIds) {
    if (seen.has(stepId)) {
      continue;
    }
    seen.add(stepId);

    const node = nodesById.get(stepId);
    previews.push({
      stepId,
      stepLabel: node?.name || stepId,
      absolutePath: joinContainerPath(stepOutputsPath, sanitizeStepOutputDirectoryName(stepId)),
      files: STEP_OUTPUT_PREVIEW_FILES.map((name) => createArtifactPreview(name)),
    });
  }

  return previews;
}

function buildContainerFilesystemTree({
  attachmentsPath,
  attachmentTree,
  artifactsPath,
  artifactDirectories,
  newArtifactsPath,
  sharedPath,
  stepOutputsPath,
  stepOutputDirectories,
  usesLegacyArtifactMounts,
  workingDir,
  hasSharedWorkspace,
}: {
  attachmentsPath: string;
  attachmentTree: FileTreeNode[];
  artifactsPath: string;
  artifactDirectories: ArtifactMountPreview[];
  newArtifactsPath: string;
  sharedPath: string;
  stepOutputsPath: string;
  stepOutputDirectories: StepOutputMountPreview[];
  usesLegacyArtifactMounts: boolean;
  workingDir: string;
  hasSharedWorkspace: boolean;
}): FileTreeNode[] {
  const root: FileTreeNode[] = [];

  const attachmentMountNode = ensureAbsoluteFolder(root, attachmentsPath);
  mergeFileTreeNodes(
    attachmentMountNode.children,
    cloneTreeWithAbsoluteBase(attachmentTree, attachmentsPath),
  );

  ensureAbsoluteFolder(root, workingDir);
  if (!usesLegacyArtifactMounts) {
    ensureAbsoluteFolder(root, artifactsPath);
  }
  ensureAbsoluteFolder(root, newArtifactsPath);
  for (const directory of artifactDirectories) {
    const directoryNode = ensureAbsoluteFolder(root, directory.absolutePath);
    appendPredictedArtifactFiles(directoryNode.children, directory.files, directory.absolutePath);
  }

  ensureAbsoluteFolder(root, stepOutputsPath);
  for (const directory of stepOutputDirectories) {
    const directoryNode = ensureAbsoluteFolder(root, directory.absolutePath);
    appendPredictedArtifactFiles(directoryNode.children, directory.files, directory.absolutePath);
  }

  if (hasSharedWorkspace) {
    ensureAbsoluteFolder(root, sharedPath);
  }

  sortFileTreeNodes(root);
  return root;
}

function ensureAbsoluteFolder(nodes: FileTreeNode[], absolutePath: string): FileTreeNode {
  const normalizedPath = normalizeContainerPath(absolutePath, '/');
  if (normalizedPath === '/') {
    let rootNode = nodes.find((node) => node.type === 'folder' && node.path === '/');
    if (!rootNode) {
      rootNode = {
        name: '/',
        path: '/',
        type: 'folder',
        children: [],
      };
      nodes.push(rootNode);
    }
    return rootNode;
  }

  const segments = normalizedPath.split('/').filter(Boolean);
  let current = nodes;
  let currentNode: FileTreeNode | null = null;
  let pathSoFar = '';

  for (let index = 0; index < segments.length; index += 1) {
    const segment = segments[index];
    pathSoFar = `${pathSoFar}/${segment}`;
    const displayName = index === 0 ? `/${segment}` : segment;
    let next = current.find((node) => node.type === 'folder' && node.path === pathSoFar);
    if (!next) {
      next = {
        name: displayName,
        path: pathSoFar,
        type: 'folder',
        children: [],
      };
      current.push(next);
    }
    currentNode = next;
    current = next.children;
  }

  return currentNode ?? ensureAbsoluteFolder(nodes, '/');
}

function cloneTreeWithAbsoluteBase(nodes: FileTreeNode[], basePath: string): FileTreeNode[] {
  return nodes.map((node) => ({
    ...node,
    path: joinContainerPath(basePath, node.path),
    children: cloneTreeWithAbsoluteBase(node.children, basePath),
  }));
}

function mergeFileTreeNodes(target: FileTreeNode[], source: FileTreeNode[]): void {
  for (const sourceNode of source) {
    const existing = target.find(
      (targetNode) =>
        targetNode.path === sourceNode.path &&
        targetNode.type === sourceNode.type &&
        targetNode.name === sourceNode.name,
    );

    if (!existing) {
      target.push(sourceNode);
      continue;
    }

    if (existing.type === 'folder') {
      mergeFileTreeNodes(existing.children, sourceNode.children);
    } else {
      existing.attachmentId = sourceNode.attachmentId;
      existing.sizeBytes = sourceNode.sizeBytes;
    }
  }
}

function appendPredictedArtifactFiles(
  target: FileTreeNode[],
  previews: PredictedArtifactPreview[],
  absoluteDirectoryPath: string,
): void {
  if (previews.length === 0) {
    return;
  }

  const usedNames = new Set(target.map((node) => node.name));
  for (const preview of previews) {
    const uniqueName = makeUniquePredictedFilename(preview.name, usedNames);
    target.push({
      name: uniqueName,
      path: joinContainerPath(absoluteDirectoryPath, uniqueName),
      type: 'file',
      children: [],
    });
  }
}

function makeUniquePredictedFilename(baseName: string, usedNames: Set<string>): string {
  const normalizedBaseName = baseName || 'artifact';
  let candidate = normalizedBaseName;
  let suffix = 1;

  while (usedNames.has(candidate)) {
    candidate = `${normalizedBaseName}_${suffix}`;
    suffix += 1;
  }

  usedNames.add(candidate);
  return candidate;
}

function sortFileTreeNodes(nodes: FileTreeNode[]): void {
  nodes.sort((left, right) => {
    if (left.type !== right.type) {
      return left.type === 'folder' ? -1 : 1;
    }
    return left.name.localeCompare(right.name);
  });

  for (const node of nodes) {
    if (node.children.length > 0) {
      sortFileTreeNodes(node.children);
    }
  }
}
