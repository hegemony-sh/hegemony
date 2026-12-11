// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * ApprovalDialog - Shared dialog for reviewing and deciding on approval requests
 *
 * A request of kind "decision" (from a decision node) offers one button per
 * named option instead of Approve/Reject.
 *
 * An external approval (source "external": a Jira issue, for example) is
 * decided in that system, so the dialog shows its ticket and last check
 * instead of the decision buttons. Only a caller allowed to override (admins
 * by default) gets the override controls; the override is recorded as one.
 *
 * Used by:
 * - RunDetail page (when viewing a run with pending approval)
 * - Approvals page (when reviewing any pending approval)
 */
import { useState, useEffect } from "react";
import {
  AlertTriangle,
  CheckCircle,
  Clock,
  ExternalLink,
  Info,
  ShieldAlert,
  Signpost,
  XCircle,
} from "lucide-react";
import { Link } from "react-router-dom";
import { apiErrorDetail, apiErrorStatus } from "@/api/client";
import { useApprovalProviders } from "@/lib/queries";
import type {
  ApprovalKind,
  ApprovalSource,
  ApprovalStatus,
  DecisionOption,
} from "@/api/contract";
import { useAuth, usePermissions } from "@/auth";
import {
  chosenOptionLabel,
  type ApprovalDecisionAction,
} from "@/lib/approvalDecision";
import { badgeToneClass } from "@/lib/badge-tones";
import { serverNow } from "@/lib/serverClock";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";

export interface ApprovalData {
  id: string;
  title: string;
  message?: string | null;
  run_id: string;
  run_name?: string | null;
  flow_name?: string | null;
  timeout_seconds?: number | null;
  requested_at: string;
  status?: ApprovalStatus;
  decided_at?: string | null;
  decided_by?: string | null;
  decision_comment?: string | null;
  /** "decision" requests are answered by picking one of `options`. */
  kind?: ApprovalKind;
  options?: DecisionOption[];
  chosen_option?: string | null;
  /** "external" when an approval provider (Jira, ...) decides it, not a person. */
  source?: ApprovalSource;
  external_provider?: string | null;
  external_ref?: string | null;
  external_url?: string | null;
  external_checked_at?: string | null;
  external_error?: string | null;
}

/** The external-approval fields of an API approval, for ApprovalData. */
export function externalApprovalFields(
  approval: Pick<
    ApprovalData,
    | "source"
    | "external_provider"
    | "external_ref"
    | "external_url"
    | "external_checked_at"
    | "external_error"
  >,
): Partial<ApprovalData> {
  return {
    source: approval.source,
    external_provider: approval.external_provider,
    external_ref: approval.external_ref,
    external_url: approval.external_url,
    external_checked_at: approval.external_checked_at,
    external_error: approval.external_error,
  };
}

/** The route an override calls, as the capability check names it. */
export const OVERRIDE_ROUTE = {
  method: "POST",
  path: "/approvals/{approval_id}/override",
};

export interface ApprovalDialogProps {
  approval: ApprovalData | null;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** `option` is the chosen option id, set when `decision` is "choose". */
  onDecision?: (
    decision: ApprovalDecisionAction,
    comment?: string,
    option?: string,
  ) => Promise<void>;
  /**
   * Decide an external approval in Hegemony instead (admins). Shown only to a
   * caller allowed to override, and only while the approval is pending.
   */
  onOverride?: (
    decision: ApprovalDecisionAction,
    comment: string,
    option?: string,
  ) => Promise<void>;
  /** Hide the run link when already viewing that run */
  hideRunLink?: boolean;
  /** Show approval metadata without approve/reject controls */
  readOnly?: boolean;
}

// Calculate remaining timeout
function getRemainingTimeout(approval: ApprovalData): string | null {
  if (!approval.timeout_seconds) return null;

  const requestedAt = new Date(approval.requested_at).getTime();
  const expiresAt = requestedAt + approval.timeout_seconds * 1000;
  const now = serverNow();
  const remaining = Math.floor((expiresAt - now) / 1000);

  if (remaining <= 0) return "Expired";
  if (remaining < 60) return `${remaining}s`;
  if (remaining < 3600) return `${Math.floor(remaining / 60)}m`;
  if (remaining < 86400)
    return `${Math.floor(remaining / 3600)}h ${Math.floor((remaining % 3600) / 60)}m`;
  return `${Math.floor(remaining / 86400)}d`;
}

function formatDateTime(value?: string | null): string {
  if (!value) return "-";
  return new Date(value).toLocaleString();
}

/** Human-readable message for a failed approval decision. */
export function describeDecisionError(
  err: unknown,
  decision: ApprovalDecisionAction,
): string {
  const verb = decision === "choose" ? "decide" : decision;
  const noun = decision === "choose" ? "decision" : "approval";
  const status = apiErrorStatus(err);
  if (status === 403) {
    // The API says why (a missing role, or an approval an external system
    // decides); a fixed guess at the reason would be wrong for the second.
    return (
      apiErrorDetail(err) ??
      `You don't have permission to ${verb} this ${noun} in this run's organization.`
    );
  }
  if (status === 409) {
    return `This ${noun} has already been decided or is no longer pending. Refresh to see its current state.`;
  }
  if (err instanceof Error && err.message) {
    return err.message;
  }
  return `Failed to ${verb} the ${noun}. Please try again.`;
}

function formatDuration(seconds: number): string {
  if (seconds < 60) return `${seconds}s`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m`;
  if (seconds < 86400)
    return `${Math.floor(seconds / 3600)}h ${Math.floor((seconds % 3600) / 60)}m`;
  return `${Math.floor(seconds / 86400)}d`;
}

function getStatusDetails(status?: ApprovalStatus) {
  switch (status) {
    case "PENDING":
      return {
        label: "Pending",
        icon: <Clock className="h-5 w-5 text-warning" />,
        badgeClassName: badgeToneClass("amber"),
      };
    case "APPROVED":
      return {
        label: "Approved",
        icon: <CheckCircle className="h-5 w-5 text-success" />,
        badgeClassName: badgeToneClass("green"),
      };
    case "REJECTED":
      return {
        label: "Rejected",
        icon: <XCircle className="h-5 w-5 text-destructive" />,
        badgeClassName: badgeToneClass("red"),
      };
    case "DECIDED":
      return {
        label: "Decided",
        icon: <Signpost className="h-5 w-5 text-info" />,
        badgeClassName: badgeToneClass("sky"),
      };
    case "EXPIRED":
      return {
        label: "Expired",
        icon: <AlertTriangle className="h-5 w-5 text-muted-foreground" />,
        badgeClassName: "border-border bg-muted text-muted-foreground",
      };
    case "CANCELLED":
      return {
        label: "Cancelled",
        icon: <XCircle className="h-5 w-5 text-muted-foreground" />,
        badgeClassName: "border-border bg-muted text-muted-foreground",
      };
    default:
      return {
        label: "Pending",
        icon: <Clock className="h-5 w-5 text-warning" />,
        badgeClassName: badgeToneClass("amber"),
      };
  }
}

export function ApprovalDialog({
  approval,
  open,
  onOpenChange,
  onDecision,
  onOverride,
  hideRunLink = false,
  readOnly = false,
}: ApprovalDialogProps) {
  const { isAuthenticated, user } = useAuth();
  const { can } = usePermissions();
  const [comment, setComment] = useState("");
  // 'approve' | 'reject', or the id of the option being chosen
  const [submitting, setSubmitting] = useState<string | null>(null);
  const [decisionError, setDecisionError] = useState<string | null>(null);

  // Clear a prior error whenever the dialog is (re)opened or the approval changes,
  // so a stale failure from a previous review can't linger on a fresh one.
  useEffect(() => {
    if (open) setDecisionError(null);
  }, [open, approval?.id]);

  const statusDetails = getStatusDetails(approval?.status);
  const isExternal = approval?.source === "external";
  const isPending = !approval?.status || approval.status === "PENDING";
  // An external approval is decided in its system: a person only overrides it.
  const decisionControlsVisible = !readOnly && !!onDecision && !isExternal;
  const overrideControlsVisible =
    !readOnly &&
    !!onOverride &&
    isExternal &&
    isPending &&
    can(OVERRIDE_ROUTE.method, OVERRIDE_ROUTE.path);
  const { data: providers } = useApprovalProviders(open && isExternal);
  const providerTitle = externalProviderTitle(
    approval?.external_provider,
    providers,
  );
  const isDecision = approval?.kind === "decision";
  const decisionOptions = approval?.options ?? [];
  const chosenLabel = approval ? chosenOptionLabel(approval) : null;

  const handleOverride = async (
    decision: ApprovalDecisionAction,
    option?: string,
  ) => {
    if (!onOverride || !comment.trim()) return;

    setSubmitting(option ?? decision);
    setDecisionError(null);
    try {
      await onOverride(decision, comment.trim(), option);
      setComment("");
      onOpenChange(false);
    } catch (err) {
      setDecisionError(describeDecisionError(err, decision));
    } finally {
      setSubmitting(null);
    }
  };

  const handleDecision = async (
    decision: ApprovalDecisionAction,
    option?: string,
  ) => {
    if (!onDecision) return;

    setSubmitting(option ?? decision);
    setDecisionError(null);
    try {
      await onDecision(decision, comment || undefined, option);
      setComment("");
      onOpenChange(false);
    } catch (err) {
      // Surface the failure in the dialog instead of swallowing it — the
      // decision can fail for reasons the operator can act on (no approver
      // role, already decided), and the dialog must stay open to show why.
      setDecisionError(describeDecisionError(err, decision));
    } finally {
      setSubmitting(null);
    }
  };

  const handleClose = () => {
    if (!submitting) {
      setComment("");
      setDecisionError(null);
      onOpenChange(false);
    }
  };

  return (
    <Dialog open={open} onOpenChange={handleClose}>
      <DialogContent className="max-h-[calc(100dvh-2rem)] overflow-y-auto sm:max-w-lg">
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            {readOnly ? (
              statusDetails.icon
            ) : (
              <Clock className="h-5 w-5 text-warning" />
            )}
            {isDecision
              ? readOnly
                ? "Decision Details"
                : "Make a Decision"
              : readOnly
                ? "Approval Details"
                : "Review Approval Request"}
          </DialogTitle>
          <DialogDescription>
            {isDecision
              ? readOnly
                ? "View this workflow decision request and the option chosen."
                : "Pick one of the options; the run continues down the path wired to it."
              : readOnly
                ? "View this workflow approval request and its decision history."
                : "Review and decide on this workflow approval request."}
          </DialogDescription>
        </DialogHeader>

        {approval && (
          <div className="space-y-4">
            {/* Approval Details */}
            <div className="rounded-md border border-border bg-muted/30 p-4 space-y-3">
              <div>
                <Label className="text-xs text-muted-foreground">Title</Label>
                <p className="font-medium">{approval.title}</p>
              </div>

              {approval.message && (
                <div>
                  <Label className="text-xs text-muted-foreground">
                    Message
                  </Label>
                  <p className="text-sm whitespace-pre-wrap">
                    {approval.message}
                  </p>
                </div>
              )}

              <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
                {approval.status && (
                  <div>
                    <Label className="text-xs text-muted-foreground">
                      Status
                    </Label>
                    <div className="mt-1">
                      <Badge
                        variant="outline"
                        className={statusDetails.badgeClassName}
                      >
                        {statusDetails.label}
                      </Badge>
                    </div>
                  </div>
                )}
                <div>
                  <Label className="text-xs text-muted-foreground">
                    Requested
                  </Label>
                  <p className="text-sm">
                    {formatDateTime(approval.requested_at)}
                  </p>
                </div>
              </div>

              <div className="grid grid-cols-2 gap-4">
                {!hideRunLink && (
                  <div>
                    <Label className="text-xs text-muted-foreground">Run</Label>
                    <Link
                      to={`/runs/${approval.run_id}`}
                      className="flex items-center gap-1 text-sm text-primary hover:underline"
                      onClick={() => onOpenChange(false)}
                    >
                      {approval.run_name || approval.run_id.slice(0, 8)}
                      <ExternalLink className="h-3 w-3" />
                    </Link>
                  </div>
                )}
                <div>
                  <Label className="text-xs text-muted-foreground">Flow</Label>
                  <p className="text-sm">{approval.flow_name || "-"}</p>
                </div>
              </div>

              {approval.timeout_seconds && (
                <div>
                  <Label className="text-xs text-muted-foreground">
                    {approval.status && approval.status !== "PENDING"
                      ? "Timeout"
                      : "Time Remaining"}
                  </Label>
                  <p className="text-sm font-medium">
                    {approval.status && approval.status !== "PENDING"
                      ? formatDuration(approval.timeout_seconds)
                      : getRemainingTimeout(approval) || "No timeout"}
                  </p>
                </div>
              )}

              {(approval.decided_at || approval.decided_by) && (
                <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
                  <div>
                    <Label className="text-xs text-muted-foreground">
                      Decided
                    </Label>
                    <p className="text-sm">
                      {formatDateTime(approval.decided_at)}
                    </p>
                  </div>
                  {approval.decided_by && (
                    <div>
                      <Label className="text-xs text-muted-foreground">
                        Decided By
                      </Label>
                      <p className="text-sm">{approval.decided_by}</p>
                    </div>
                  )}
                </div>
              )}

              {isDecision && chosenLabel && (
                <div>
                  <Label className="text-xs text-muted-foreground">
                    Chosen Option
                  </Label>
                  <p className="text-sm font-medium">{chosenLabel}</p>
                </div>
              )}

              {isDecision &&
                !chosenLabel &&
                readOnly &&
                decisionOptions.length > 0 && (
                  <div>
                    <Label className="text-xs text-muted-foreground">
                      Options
                    </Label>
                    <p className="text-sm">
                      {decisionOptions.map((o) => o.label).join(" · ")}
                    </p>
                  </div>
                )}

              {approval.decision_comment && (
                <div>
                  <Label className="text-xs text-muted-foreground">
                    Decision Comment
                  </Label>
                  <p className="text-sm whitespace-pre-wrap">
                    {approval.decision_comment}
                  </p>
                </div>
              )}
            </div>

            {isExternal && (
              <ExternalDecider
                approval={approval}
                providerTitle={providerTitle}
                noun={isDecision ? "decision" : "approval"}
                pending={isPending}
                canOverride={overrideControlsVisible}
              />
            )}

            {/* Override Form */}
            {overrideControlsVisible && (
              <div className="space-y-3">
                <div>
                  <Label htmlFor="override-reason">
                    Reason for the override (required)
                  </Label>
                  <Textarea
                    id="override-reason"
                    value={comment}
                    onChange={(e) => setComment(e.target.value)}
                    placeholder={`Why this is decided here instead of in ${providerTitle}...`}
                    className="mt-1"
                  />
                </div>
                {decisionError && (
                  <DecisionErrorAlert message={decisionError} />
                )}
              </div>
            )}

            {/* Decision Form */}
            {decisionControlsVisible && (
              <div className="space-y-3">
                {isAuthenticated && (
                  <div>
                    <Label className="text-xs text-muted-foreground">
                      Deciding as
                    </Label>
                    <p className="mt-1 text-sm font-medium">
                      {user?.username ?? "Unknown"}
                    </p>
                  </div>
                )}
                <div>
                  <Label htmlFor="comment">Comment (optional)</Label>
                  <Textarea
                    id="comment"
                    value={comment}
                    onChange={(e) => setComment(e.target.value)}
                    placeholder="Add a comment for this decision..."
                    className="mt-1"
                  />
                </div>
                {decisionError && (
                  <DecisionErrorAlert message={decisionError} />
                )}
              </div>
            )}
          </div>
        )}

        {overrideControlsVisible ? (
          <DialogFooter className="flex-col gap-2 sm:flex-col sm:gap-2">
            <div
              className="flex flex-wrap justify-end gap-2"
              role="group"
              aria-label="Override decision"
            >
              {(isDecision
                ? decisionOptions.map((o) => ({
                    key: o.id,
                    label: o.label,
                    option: o.id,
                  }))
                : [
                    { key: "reject", label: "Reject", option: undefined },
                    { key: "approve", label: "Approve", option: undefined },
                  ]
              ).map(({ key, label, option }) => (
                <Button
                  key={key}
                  variant={key === "reject" ? "destructive" : "default"}
                  onClick={() =>
                    handleOverride(
                      isDecision ? "choose" : (key as ApprovalDecisionAction),
                      option,
                    )
                  }
                  disabled={submitting !== null || !comment.trim()}
                >
                  <ShieldAlert className="h-4 w-4 mr-2" />
                  {submitting === key ? "Overriding..." : `Override: ${label}`}
                </Button>
              ))}
            </div>
            <div className="flex justify-end">
              <Button
                variant="outline"
                onClick={handleClose}
                disabled={submitting !== null}
              >
                Cancel
              </Button>
            </div>
          </DialogFooter>
        ) : decisionControlsVisible && isDecision ? (
          <DialogFooter className="flex-col gap-2 sm:flex-col sm:gap-2">
            <div
              className="flex flex-wrap justify-end gap-2"
              role="group"
              aria-label="Options"
            >
              {decisionOptions.map((option) => (
                <Button
                  key={option.id}
                  className="bg-info text-info-foreground hover:bg-info hover:brightness-110"
                  onClick={() => handleDecision("choose", option.id)}
                  disabled={submitting !== null}
                >
                  {submitting === option.id ? "Submitting..." : option.label}
                </Button>
              ))}
            </div>
            <div className="flex justify-end">
              <Button
                variant="outline"
                onClick={handleClose}
                disabled={submitting !== null}
              >
                Cancel
              </Button>
            </div>
          </DialogFooter>
        ) : decisionControlsVisible ? (
          <DialogFooter className="gap-2 sm:gap-0">
            <Button
              variant="outline"
              onClick={handleClose}
              disabled={submitting !== null}
            >
              Cancel
            </Button>
            <Button
              variant="destructive"
              onClick={() => handleDecision("reject")}
              disabled={submitting !== null}
            >
              <XCircle className="h-4 w-4 mr-2" />
              {submitting === "reject" ? "Rejecting..." : "Reject"}
            </Button>
            <Button
              className="bg-success text-success-foreground hover:bg-success hover:brightness-110"
              onClick={() => handleDecision("approve")}
              disabled={submitting !== null}
            >
              <CheckCircle className="h-4 w-4 mr-2" />
              {submitting === "approve" ? "Approving..." : "Approve"}
            </Button>
          </DialogFooter>
        ) : (
          <DialogFooter>
            <Button variant="outline" onClick={handleClose}>
              <Info className="h-4 w-4 mr-2" />
              Close
            </Button>
          </DialogFooter>
        )}
      </DialogContent>
    </Dialog>
  );
}

function DecisionErrorAlert({ message }: { message: string }) {
  return (
    <div
      role="alert"
      className="flex items-start gap-2 rounded-md border border-destructive/30 bg-destructive/10 px-3 py-2 text-sm text-destructive"
    >
      <AlertTriangle className="h-4 w-4 shrink-0 mt-0.5" />
      <span>{message}</span>
    </div>
  );
}

/** An absolute http(s) URL, or null: keeps a javascript: or data: URL out of an href. */
export function safeHttpUrl(raw: string | null | undefined): string | null {
  if (!raw) return null;
  try {
    const parsed = new URL(raw);
    return parsed.protocol === "https:" || parsed.protocol === "http:"
      ? parsed.toString()
      : null;
  } catch {
    return null;
  }
}

/** The provider's title ("Jira"), or its id while the list is not loaded. */
export function externalProviderTitle(
  providerId: string | null | undefined,
  providers?: { id: string; title: string }[],
): string {
  if (!providerId) return "an external system";
  return providers?.find((p) => p.id === providerId)?.title ?? providerId;
}

/** Who decides an external approval: its system, its ticket and its last check. */
function ExternalDecider({
  approval,
  providerTitle,
  noun,
  pending,
  canOverride,
}: {
  approval: ApprovalData;
  providerTitle: string;
  /** "approval" or "decision": what the provider decides. */
  noun: "approval" | "decision";
  pending: boolean;
  canOverride: boolean;
}) {
  // The provider reports the URL, so only an http(s) one becomes a link.
  const ticketUrl = safeHttpUrl(approval.external_url);
  const ticket = approval.external_ref || ticketUrl || approval.external_url;
  return (
    <div
      className="rounded-md border border-border p-4 space-y-3"
      aria-label="External decision"
    >
      <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
        <div>
          <Label className="text-xs text-muted-foreground">Decided in</Label>
          <p className="text-sm font-medium">{providerTitle}</p>
        </div>
        <div>
          <Label className="text-xs text-muted-foreground">Ticket</Label>
          {ticketUrl ? (
            <a
              href={ticketUrl}
              target="_blank"
              rel="noopener noreferrer"
              className="flex items-center gap-1 text-sm text-primary hover:underline"
            >
              {ticket}
              <ExternalLink className="h-3 w-3" />
            </a>
          ) : (
            <p className="text-sm">{ticket || "Not created yet"}</p>
          )}
        </div>
      </div>
      <div>
        <Label className="text-xs text-muted-foreground">Last checked</Label>
        <p className="text-sm">
          {approval.external_checked_at
            ? formatDateTime(approval.external_checked_at)
            : "Not checked yet"}
        </p>
      </div>
      {approval.external_error && (
        <div
          role="status"
          className="flex items-start gap-2 rounded-md border border-warning/30 bg-warning/10 px-3 py-2 text-sm text-warning"
        >
          <AlertTriangle className="h-4 w-4 shrink-0 mt-0.5" />
          <span>
            The last check failed: {approval.external_error}. Hegemony keeps
            checking.
          </span>
        </div>
      )}
      {pending && (
        <p className="text-sm text-muted-foreground">
          {canOverride
            ? `${providerTitle} decides this ${noun}; the run continues when the ticket is decided there. As an admin you can override it here; the override is recorded in the audit log.`
            : `${providerTitle} decides this ${noun}; the run continues when the ticket is decided there. Only an admin can override it in Hegemony.`}
        </p>
      )}
    </div>
  );
}
