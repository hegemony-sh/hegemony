// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Approval and decision requests share one API: an approval is answered with
 * approve/reject, a decision (kind "decision", from a decision node) with
 * "choose" and the id of the picked option. Both decision endpoints (the
 * standalone one and the run-scoped one) take the same body, built here.
 */
import type { ApprovalDecisionRequest, DecisionOption } from '@/api/contract';

/** What the person did: approve/reject an approval, or choose a decision's option. */
export type ApprovalDecisionAction = 'approve' | 'reject' | 'choose';

/** Request body for a decision; `option` is sent only when choosing. */
export function buildApprovalDecisionRequest(
  decision: ApprovalDecisionAction,
  comment?: string,
  option?: string,
): ApprovalDecisionRequest {
  return {
    decision,
    ...(decision === 'choose' && { option: option ?? null }),
    comment: comment || undefined,
  };
}

/** Label of the option a decided decision request chose (falls back to its id). */
export function chosenOptionLabel(approval: {
  options?: DecisionOption[] | null;
  chosen_option?: string | null;
}): string | null {
  if (!approval.chosen_option) return null;
  return (
    approval.options?.find((o) => o.id === approval.chosen_option)?.label ?? approval.chosen_option
  );
}
