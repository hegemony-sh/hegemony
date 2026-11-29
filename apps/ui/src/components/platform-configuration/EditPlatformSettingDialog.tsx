// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * EditPlatformSettingDialog — change one editable platform setting, or reset
 * it to the environment, from Settings → Platform Configuration.
 *
 * The API validates the value together with every other setting and refuses
 * it with a reason per setting; the reason is shown here. A setting that moves
 * a security boundary asks for an explicit confirmation first. Saving asks for
 * a fresh sign-in (step-up), which the API client handles.
 */
import { useEffect, useState } from 'react';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { AlertTriangle, LoaderCircle, RotateCcw } from 'lucide-react';
import { resetPlatformSetting, updatePlatformSetting } from '@/api/client';
import type { PlatformSettingRead } from '@/api/contract';
import { BooleanSegmentedControl } from '@/components/ui/boolean-segmented-control';
import { Button } from '@/components/ui/button';
import { Checkbox } from '@/components/ui/checkbox';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';

type Value = PlatformSettingRead['value'];
type Kind = 'bool' | 'int' | 'float' | 'text';

/** The input a setting gets, from its type as the API reports it (`int (≥ 1)`). */
export function settingKind(type: string): Kind {
  const base = type.split(' ')[0];
  if (base === 'bool') return 'bool';
  if (base === 'int') return 'int';
  if (base === 'float') return 'float';
  return 'text';
}

function nullable(type: string): boolean {
  return /\|\s*None/.test(type);
}

export function formatValue(value: Value | undefined): string {
  if (value === null || value === undefined) return '(unset)';
  if (typeof value === 'boolean') return value ? 'true' : 'false';
  if (value === '') return '(empty)';
  return String(value);
}

/**
 * What a restart brings for a setting that waits for one: the stored value,
 * or after a reset (no stored value left) the environment's.
 */
export function afterRestartValue(setting: PlatformSettingRead): Value | undefined {
  const stored = setting.updated_at !== null && setting.updated_at !== undefined;
  return stored ? setting.stored_value : setting.environment_value;
}

function initialDraft(setting: PlatformSettingRead): string | boolean {
  // While a restart is pending, start from what the restart brings.
  const value = setting.pending_restart ? afterRestartValue(setting) : setting.value;
  if (settingKind(setting.type) === 'bool') return value === true;
  return value === null || value === undefined ? '' : String(value);
}

function draftValue(setting: PlatformSettingRead, draft: string | boolean): Value {
  const kind = settingKind(setting.type);
  if (kind === 'bool') return draft === true;
  const text = String(draft);
  if (text.trim() === '' && nullable(setting.type)) return null;
  // Numbers go as typed; the API coerces and validates them like an
  // environment variable, and says why when it refuses one.
  if (kind === 'int' || kind === 'float') {
    const parsed = Number(text);
    return text.trim() !== '' && Number.isFinite(parsed) ? parsed : text;
  }
  return text;
}

interface EditPlatformSettingDialogProps {
  setting: PlatformSettingRead | null;
  onClose: () => void;
}

export function EditPlatformSettingDialog({ setting, onClose }: EditPlatformSettingDialogProps) {
  const queryClient = useQueryClient();
  const [draft, setDraft] = useState<string | boolean>('');
  const [confirmed, setConfirmed] = useState(false);

  useEffect(() => {
    if (setting) {
      setDraft(initialDraft(setting));
      setConfirmed(false);
    }
  }, [setting]);

  const done = async () => {
    await queryClient.invalidateQueries({ queryKey: ['settings', 'platform-configuration'] });
    onClose();
  };

  const save = useMutation({
    mutationFn: () => updatePlatformSetting(setting!.key, draftValue(setting!, draft) ?? null),
    onSuccess: done,
  });
  const reset = useMutation({
    mutationFn: () => resetPlatformSetting(setting!.key),
    onSuccess: done,
  });

  if (!setting) return null;

  // Clears a failed attempt, so the next setting opened shows no old error.
  const close = () => {
    save.reset();
    reset.reset();
    onClose();
  };

  const kind = settingKind(setting.type);
  const busy = save.isPending || reset.isPending;
  const error = save.error ?? reset.error;
  const blocked = setting.security_sensitive && !confirmed;
  const stored = setting.source === 'database';

  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open && !busy) close();
      }}
    >
      <DialogContent className="max-w-lg">
        <DialogHeader>
          <DialogTitle className="break-all font-mono text-base">{setting.env_var}</DialogTitle>
          <DialogDescription>{setting.description}</DialogDescription>
        </DialogHeader>

        <div className="space-y-4 text-sm">
          <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-xs">
            <dt className="text-muted-foreground">In force</dt>
            <dd className="break-all font-mono">{formatValue(setting.value)}</dd>
            {setting.pending_restart && (
              <>
                <dt className="text-muted-foreground">After restart</dt>
                <dd className="break-all font-mono">{formatValue(afterRestartValue(setting))}</dd>
              </>
            )}
            {stored && (
              <>
                <dt className="text-muted-foreground">Environment gives</dt>
                <dd className="break-all font-mono">{formatValue(setting.environment_value)}</dd>
              </>
            )}
            <dt className="text-muted-foreground">Default</dt>
            <dd className="break-all font-mono">{formatValue(setting.default)}</dd>
            <dt className="text-muted-foreground">Type</dt>
            <dd className="font-mono">{setting.type}</dd>
          </dl>

          <div className="space-y-1.5">
            <Label htmlFor="platform-setting-value">New value</Label>
            {kind === 'bool' ? (
              <BooleanSegmentedControl
                ariaLabel="New value"
                value={draft === true}
                onValueChange={(value) => setDraft(value)}
              />
            ) : (
              <Input
                id="platform-setting-value"
                type={kind === 'text' ? 'text' : 'number'}
                step={kind === 'int' ? 1 : 'any'}
                value={String(draft)}
                onChange={(event) => setDraft(event.target.value)}
                placeholder={nullable(setting.type) ? 'Empty for unset' : undefined}
                className="font-mono"
              />
            )}
            <p className="text-xs text-muted-foreground">
              Stored in the database, it wins over the environment variable in every process.
              {setting.restart_required
                ? ' This setting is read when a process starts: it applies after a restart.'
                : ' It applies within seconds.'}
            </p>
          </div>

          {setting.security_sensitive && (
            <div className="space-y-2 rounded border border-warning/50 bg-warning/10 p-3">
              <p className="flex items-start gap-2 text-xs">
                <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-warning" aria-hidden />
                This setting moves a security boundary. A wrong value can let in requests, sign-ins
                or connections that are refused today, or lock users out.
              </p>
              <div className="flex items-center gap-2">
                <Checkbox
                  id="platform-setting-confirm"
                  checked={confirmed}
                  onCheckedChange={(checked) => setConfirmed(checked === true)}
                />
                <Label htmlFor="platform-setting-confirm" className="text-xs font-normal">
                  I understand the risk
                </Label>
              </div>
            </div>
          )}

          {error && (
            <p role="alert" className="text-xs text-destructive">
              {error instanceof Error ? error.message : 'The change failed'}
            </p>
          )}
        </div>

        <DialogFooter className="gap-2 sm:justify-between">
          {stored ? (
            <Button
              type="button"
              variant="outline"
              disabled={busy || blocked}
              onClick={() => reset.mutate()}
            >
              {reset.isPending ? (
                <LoaderCircle className="mr-1 h-4 w-4 animate-spin" />
              ) : (
                <RotateCcw className="mr-1 h-4 w-4" />
              )}
              Reset to environment
            </Button>
          ) : (
            <span />
          )}
          <div className="flex gap-2">
            <Button type="button" variant="ghost" disabled={busy} onClick={close}>
              Cancel
            </Button>
            <Button type="button" disabled={busy || blocked} onClick={() => save.mutate()}>
              {save.isPending && <LoaderCircle className="mr-1 h-4 w-4 animate-spin" />}
              Save
            </Button>
          </div>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
