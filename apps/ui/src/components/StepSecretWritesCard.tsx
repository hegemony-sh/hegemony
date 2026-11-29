// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Secret writes by steps: whether steps of the active organization may write
 * secrets (secret.write), and under which path prefixes. Everyone who sees the
 * Secrets page sees the setting; organization admins change it here.
 */
import { useEffect, useState } from 'react';
import { getStepSecretWritePolicy, updateStepSecretWritePolicy } from '../api/client';
import type { StepSecretWritePolicyRead } from '../api/contract';
import { usePermissions } from '@/auth';
import { Badge } from '@/components/ui/badge';
import { BooleanSegmentedControl } from '@/components/ui/boolean-segmented-control';
import { Button } from '@/components/ui/button';
import { Card, CardContent } from '@/components/ui/card';
import { ChipInput } from '@/components/ui/chip-input';
import { Label } from '@/components/ui/label';

const SEGMENT = /^[A-Za-z0-9_-][A-Za-z0-9_.-]*$/;

/** Surrounding slashes and spaces dropped, as the API stores a prefix. */
function normalizePrefix(value: string): string {
  return value.trim().replace(/^\/+|\/+$/g, '');
}

/** Why a prefix is refused, or null (the API checks again). */
function prefixProblem(value: string, existing: string[]): string | null {
  if (!value) return 'Enter a path such as tls/certs';
  if (existing.includes(value)) return 'Already listed';
  if (value.includes('://')) return 'A path relative to the organization, not a reference';
  const segments = value.split('/');
  if (segments.length > 3) return 'At most three segments';
  if (segments.some((segment) => !SEGMENT.test(segment)))
    return "Letters, digits, '_', '.' and '-' only, no segment starting with '.'";
  return null;
}

export function StepSecretWritesCard() {
  const { can } = usePermissions();
  const canView = can('GET', '/secrets/step-writes');
  const canEdit = can('PUT', '/secrets/step-writes');
  const [policy, setPolicy] = useState<StepSecretWritePolicyRead | null>(null);
  const [enabled, setEnabled] = useState(false);
  const [prefixes, setPrefixes] = useState<string[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    if (!canView) return;
    let cancelled = false;
    getStepSecretWritePolicy()
      .then((loaded) => {
        if (cancelled) return;
        setPolicy(loaded);
        setEnabled(loaded.enabled);
        setPrefixes(loaded.prefixes);
      })
      .catch((err) => {
        if (!cancelled) setError(err instanceof Error ? err.message : 'Failed to load the setting');
      });
    return () => {
      cancelled = true;
    };
  }, [canView]);

  if (!canView || (!policy && !error)) return null;

  const changed =
    policy !== null &&
    (enabled !== policy.enabled ||
      prefixes.length !== policy.prefixes.length ||
      prefixes.some((prefix, index) => prefix !== policy.prefixes[index]));
  const editable = canEdit && policy !== null && !policy.shared_organization;

  // A changed setting or a new attempt makes an earlier save failure obsolete.
  const changeEnabled = (value: boolean) => {
    setEnabled(value);
    setError(null);
  };
  const changePrefixes = (values: string[]) => {
    setPrefixes(values);
    setError(null);
  };

  const save = async () => {
    setSaving(true);
    setError(null);
    try {
      const saved = await updateStepSecretWritePolicy({ enabled, prefixes });
      setPolicy(saved);
      setEnabled(saved.enabled);
      setPrefixes(saved.prefixes);
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to save the setting');
    } finally {
      setSaving(false);
    }
  };

  const example = policy?.prefixes[0] ?? prefixes[0] ?? 'tls/certs';

  return (
    <Card className="mt-6">
      <CardContent className="pt-6 space-y-3">
        <div>
          <h2 className="text-sm font-medium" id="step-secret-writes-label">
            Secret writes by steps
          </h2>
          <p className="text-xs text-muted-foreground">
            Lets steps that store secrets (secret.write) read, write and delete secrets of this
            organization at the prefixes below and everything under them. Such a step can replace or
            destroy any secret there, so keep the prefixes to folders only flows manage. Every call
            is audited with the run and step as the actor.
          </p>
        </div>
        {error && <p className="text-sm text-destructive">{error}</p>}
        {policy?.shared_organization ? (
          <p className="text-sm text-muted-foreground">
            This is the shared organization: every organization reads its secrets, so its steps
            never write any.
          </p>
        ) : policy && editable ? (
          <div className="space-y-3">
            <BooleanSegmentedControl
              value={enabled}
              onValueChange={changeEnabled}
              trueLabel="Allowed"
              falseLabel="Off"
              ariaLabelledBy="step-secret-writes-label"
            />
            <div className="space-y-2">
              <Label htmlFor="step-secret-write-prefixes">Prefixes steps may use</Label>
              <ChipInput
                id="step-secret-write-prefixes"
                values={prefixes}
                onChange={changePrefixes}
                normalize={normalizePrefix}
                validate={prefixProblem}
                placeholder="e.g., tls/certs, tls/acme"
                disabled={!enabled}
              />
            </div>
            <div>
              <Button size="sm" onClick={save} disabled={!changed || saving}>
                {saving ? 'Saving…' : 'Save'}
              </Button>
            </div>
          </div>
        ) : policy ? (
          <p className="flex flex-wrap items-center gap-2 text-sm">
            {policy.enabled && policy.prefixes.length > 0 ? (
              <>
                Allowed under
                {policy.prefixes.map((prefix) => (
                  <Badge key={prefix} variant="outline" className="font-mono">
                    {prefix}
                  </Badge>
                ))}
              </>
            ) : (
              <span className="text-muted-foreground">
                Off: steps cannot write secrets of this organization.
              </span>
            )}
          </p>
        ) : null}
        {policy && !policy.shared_organization && (
          <p className="text-xs text-muted-foreground">
            A step writing <code>{`${example}/web`}</code> stores it at{' '}
            <code>{`${policy.root}${example}/web`}</code> on the default backend
            {policy.reference_root ? (
              <>
                ; a later step reads a key as{' '}
                <code>{`{{ secret('${policy.reference_root}${example}/web/<key>') }}`}</code>.
              </>
            ) : (
              ', which is not configured yet.'
            )}
          </p>
        )}
      </CardContent>
    </Card>
  );
}
