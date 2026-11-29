// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Shared types for RunDetail components
 */
import type {
  NestedRunSummary as ContractNestedRunSummary,
  RunArtifact,
  RunDetail,
  RunEvent,
  StepRun,
} from '../../api/contract';

export type NestedRunSummary = ContractNestedRunSummary;

export interface RunDetailData {
  run: RunDetail['run'];
  step_runs: StepRun[];
  child_runs?: NestedRunSummary[];
  events: RunEvent[];
  artifacts: RunArtifact[];
}

export interface RunHeaderProps {
  run: RunDetail['run'];
  nestedRuns?: NestedRunSummary[];
  isEditingName: boolean;
  editedName: string;
  nameSaving: boolean;
  actionLoading: 'cancel' | 'pause' | 'resume' | null;
  onStartEdit: () => void;
  onCancelEdit: () => void;
  onSaveName: () => void;
  onEditedNameChange: (name: string) => void;
  onRerun: () => void;
  onCancel: () => void;
  onPause: () => void;
  onResume: () => void;
  getDeviceName: (deviceId: string | null) => string;
}

export interface EventsTabProps {
  /**
   * Everything the tab renders, already merged from the run payload's window
   * and the paged history and reduced to the visible set. Assembled by the
   * page so the tab bar's count cannot disagree with the list.
   */
  events: RunEvent[];
  /** The first history pass for this run is still in flight. */
  backfilling?: boolean;
  stepRuns?: StepRun[];
}

export interface ArtifactsTabProps {
  artifacts: RunArtifact[];
  stepRuns: StepRun[];
  expandedArtifact: string | null;
  onToggleArtifact: (artifactId: string | null) => void;
  runId?: string;
}
