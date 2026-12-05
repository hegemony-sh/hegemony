// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * EgressPolicyEditor - the one egress policy editing surface.
 *
 * Used by the flow settings panel (flow-level `network_policy.egress`) and by
 * the container.run step editor (`egress_mode`/`egress_allow`/`egress_deny`
 * params), so mode selection, rule editing, and validation hints look and
 * behave identically at both levels. Hosts render their own heading and
 * context description; this component renders only the controls.
 */
import { useEffect, useId, useState } from 'react';
import { Label } from '@/components/ui/label';
import { Textarea } from '@/components/ui/textarea';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';

/** Light client-side mirror of the egress rule grammar (IPv4
 *  ``CIDR[:port[-port]][/tcp|udp]``, IPv6 ``[CIDR][:port[-port]][/tcp|udp]``,
 *  or ``service:port``) — advisory only, the backend re-validates with the
 *  authoritative parser. */
const EGRESS_RULE_RE =
  /^(?:\d{1,3}(?:\.\d{1,3}){3}(?:\/\d{1,2})?(?::\d{1,5}(?:-\d{1,5})?)?(?:\/(?:tcp|udp))?|\[[0-9A-Fa-f:.]+(?:\/\d{1,3})?\](?::\d{1,5}(?:-\d{1,5})?)?(?:\/(?:tcp|udp))?|[A-Za-z][A-Za-z0-9._-]{0,253}:\d{1,5})$/;

/** One rule per non-empty line, trimmed. */
export function parseEgressRules(text: string): string[] {
  return text
    .split('\n')
    .map((line) => line.trim())
    .filter((line) => line.length > 0);
}

export function egressRuleWarnings(rules: string[]): string[] {
  return rules.filter((rule) => !EGRESS_RULE_RE.test(rule));
}

/** '' mode = inherit the flow policy (step level only). */
export interface EgressPolicyValue {
  mode: string;
  allow: string[];
  deny: string[];
}

/** Radix Select rejects empty-string item values, so inherit rides a sentinel. */
const INHERIT = 'inherit';

interface EgressPolicyEditorProps {
  value: EgressPolicyValue;
  /** One call per interaction; a mode switch also clears rules the new mode
   *  cannot take, in the same patch. */
  onChange: (patch: Partial<EgressPolicyValue>) => void;
  disabled?: boolean;
  /** Prefix for control ids (label htmlFor), e.g. "flow-egress". */
  idPrefix: string;
  /** Step level: offer "Inherit flow policy" ('' mode). Rules only apply once
   *  a mode is chosen — the backend ignores step rules when mode is unset. */
  allowInherit?: boolean;
}

export function EgressPolicyEditor({
  value,
  onChange,
  disabled = false,
  idPrefix,
  allowInherit = false,
}: EgressPolicyEditorProps) {
  // Rule lists are edited as one-rule-per-line text drafts so blank lines
  // don't vanish mid-typing; drafts resync when the policy changes identity
  // externally (e.g. a version restore) without clobbering in-progress typing
  // whose parsed rules still match the incoming value.
  const [allowText, setAllowText] = useState(value.allow.join('\n'));
  const [denyText, setDenyText] = useState(value.deny.join('\n'));
  useEffect(() => {
    setAllowText((prev) =>
      JSON.stringify(parseEgressRules(prev)) === JSON.stringify(value.allow)
        ? prev
        : value.allow.join('\n'),
    );
  }, [value.allow]);
  useEffect(() => {
    setDenyText((prev) =>
      JSON.stringify(parseEgressRules(prev)) === JSON.stringify(value.deny)
        ? prev
        : value.deny.join('\n'),
    );
  }, [value.deny]);

  // The select trigger is a styled button, not a native <select>, so the
  // Label needs an explicit htmlFor/id pair or the control has no accessible
  // name at all.
  const modeSelectId = useId();
  const mode = value.mode || (allowInherit ? '' : 'open');
  const allowWarnings = egressRuleWarnings(value.allow);
  const denyWarnings = egressRuleWarnings(value.deny);
  const rulesEditable = allowInherit ? mode !== '' : true;

  return (
    <div className="space-y-2">
      <div className="space-y-1">
        <Label htmlFor={modeSelectId} className="text-xs font-normal">
          Mode
        </Label>
        <Select
          value={mode === '' ? INHERIT : mode}
          onValueChange={(selected) => {
            const next = selected === INHERIT ? '' : selected;
            onChange({
              mode: next,
              // Rules the new mode doesn't take would fail schema validation
              // (or be ignored for inherit), so drop them on switch.
              ...(next === 'open' ? { allow: [] } : {}),
              ...(next === 'deny-all' || next === '' ? { allow: [], deny: [] } : {}),
            });
          }}
          disabled={disabled}
        >
          <SelectTrigger id={modeSelectId} className="h-8 text-sm">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            {allowInherit && <SelectItem value={INHERIT}>Inherit flow policy</SelectItem>}
            <SelectItem value="open">Open (allow all except deny rules)</SelectItem>
            <SelectItem value="allow-listed">
              Allow-listed (block all except allow rules)
            </SelectItem>
            <SelectItem value="deny-all">Deny all network access</SelectItem>
          </SelectContent>
        </Select>
      </div>

      {mode === 'allow-listed' && (
        <div className="space-y-1">
          <Label htmlFor={`${idPrefix}-allow`} className="text-xs font-normal">
            Allow rules (one per line)
          </Label>
          <Textarea
            id={`${idPrefix}-allow`}
            value={allowText}
            onChange={(e) => {
              setAllowText(e.target.value);
              onChange({ allow: parseEgressRules(e.target.value) });
            }}
            placeholder={'172.20.30.0/24\n10.0.0.1:443/tcp\nservice-name:3000'}
            disabled={disabled}
            rows={3}
            className="text-sm font-mono"
          />
          {value.allow.length === 0 && (
            <p className="text-xs text-warning">
              Allow-listed mode needs at least one rule — saving fails without one (use "Deny all"
              to block everything).
            </p>
          )}
          {allowWarnings.length > 0 && (
            <p className="text-xs text-destructive">Invalid rules: {allowWarnings.join(', ')}</p>
          )}
        </div>
      )}

      {rulesEditable && mode !== 'deny-all' && (
        <div className="space-y-1">
          <Label htmlFor={`${idPrefix}-deny`} className="text-xs font-normal">
            Deny rules (one per line)
          </Label>
          <Textarea
            id={`${idPrefix}-deny`}
            value={denyText}
            onChange={(e) => {
              setDenyText(e.target.value);
              onChange({ deny: parseEgressRules(e.target.value) });
            }}
            placeholder={'169.254.169.254/32\n10.0.0.0/8:445'}
            disabled={disabled}
            rows={2}
            className="text-sm font-mono"
          />
          {denyWarnings.length > 0 && (
            <p className="text-xs text-destructive">Invalid rules: {denyWarnings.join(', ')}</p>
          )}
        </div>
      )}

      <p className="text-xs text-muted-foreground">
        Rule format: CIDR[:port[-port]][/tcp|udp] (e.g. 10.0.0.0/8:443/tcp), IPv6 bracketed
        [CIDR][:port[-port]][/tcp|udp] (e.g. [2001:db8::/32]:443/tcp), or service:port for stack
        services (e.g. service-name:3000). Deny rules always win over allow rules.
      </p>
    </div>
  );
}
