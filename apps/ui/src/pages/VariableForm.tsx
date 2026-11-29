// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * VariableForm - create and edit form for a global variable.
 *
 * Names are constrained to identifier shape because a variable is referenced
 * from templates as `vars.NAME`. A dirty form guards navigation away.
 */

import { useEffect, useMemo, useRef, useState } from 'react';
import { useLocation, useNavigate, useParams } from 'react-router-dom';
import { useQuery, useQueryClient } from '@tanstack/react-query';

import { createVariable, getVariable, updateVariable } from '@/api/client';
import type { VariableCreate, VariableUpdate } from '@/api/contract';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Textarea } from '@/components/ui/textarea';
import { PageHeader } from '@/layout/PageHeader';
import { VariablePicker } from '@/components/flow/VariablePicker';
import { UnsavedChangesDialog } from '@/components/UnsavedChangesDialog';
import { useFormDirtyState } from '@/hooks/useFormDirtyState';
import { useUnsavedChangesBypass } from '@/hooks/useUnsavedChangesBypass';
import { insertAtCursor } from '@/lib/insertAtCursor';

type Mode = 'create' | 'edit' | 'duplicate';

function parseEditorValue(input: string): unknown {
  const trimmed = input.trim();
  if (!trimmed) return '';
  try {
    return JSON.parse(trimmed);
  } catch {
    return input;
  }
}

function toEditorValue(value: unknown): string {
  if (typeof value === 'string') return value;
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}

export default function VariableForm() {
  const { variableId } = useParams<{ variableId: string }>();
  const location = useLocation();
  const navigate = useNavigate();
  const queryClient = useQueryClient();

  const mode: Mode = location.pathname.includes('/edit')
    ? 'edit'
    : location.pathname.includes('/duplicate')
      ? 'duplicate'
      : 'create';
  const isEditing = mode === 'edit';

  const {
    data: variable,
    isLoading,
    error: loadError,
  } = useQuery({
    queryKey: ['variable', variableId],
    queryFn: () => getVariable(variableId!),
    enabled: mode !== 'create' && !!variableId,
  });

  const [name, setName] = useState('');
  const [description, setDescription] = useState('');
  const [valueText, setValueText] = useState('');
  const [formInitialized, setFormInitialized] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const valueRef = useRef<HTMLTextAreaElement>(null);

  const formSnapshot = useMemo(
    () => JSON.stringify({ name, description, valueText }),
    [description, name, valueText],
  );
  const initialFormSnapshot = useMemo(() => {
    if (mode === 'create') {
      return JSON.stringify({ name: '', description: '', valueText: '' });
    }

    if (!variable) {
      return null;
    }

    return JSON.stringify({
      name: mode === 'duplicate' ? `${variable.name}_copy` : variable.name,
      description: variable.description ?? '',
      valueText: toEditorValue(variable.value),
    });
  }, [mode, variable]);
  const isDirty = useFormDirtyState(formSnapshot, {
    isReady:
      mode === 'create'
        ? initialFormSnapshot !== null
        : initialFormSnapshot !== null && formInitialized,
    initialSnapshot: initialFormSnapshot,
    resetKey: `${mode}:${variableId ?? 'new'}:${location.key}`,
  });
  const detailPath = variableId ? `/variables/${variableId}` : '/variables';
  const cancelPath = mode === 'create' ? '/variables' : detailPath;
  const { blocker, allowNextNavigation } = useUnsavedChangesBypass(isDirty, {
    resetKey: `${mode}:${variableId ?? 'new'}:${location.key}`,
  });

  // Reset edit-session initialization for each navigation attempt to this form
  useEffect(() => {
    setFormInitialized(false);
    setError(null);
  }, [location.key, variableId]);

  useEffect(() => {
    if (mode === 'create') return;
    if (!variable || formInitialized) return;

    setName(mode === 'duplicate' ? `${variable.name}_copy` : variable.name);
    setDescription(variable.description ?? '');
    setValueText(toEditorValue(variable.value));
    setFormInitialized(true);
  }, [formInitialized, mode, variable]);

  const parsedPreview = useMemo(
    () => JSON.stringify(parseEditorValue(valueText), null, 2),
    [valueText],
  );

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setSaving(true);
    setError(null);

    try {
      if (!name.trim()) {
        setError('Name is required');
        return;
      }

      if (!valueText.trim()) {
        setError('Value is required');
        return;
      }

      const parsedValue = parseEditorValue(valueText);

      let nextPath = detailPath;

      if (isEditing && variableId) {
        const payload: VariableUpdate = {
          value: parsedValue,
          description: description || null,
        };
        await updateVariable(variableId, payload);
        await queryClient.invalidateQueries({ queryKey: ['variable', variableId] });
      } else {
        const payload: VariableCreate = {
          name: name.trim(),
          value: parsedValue,
          description: description || null,
        };
        const created = await createVariable(payload);
        nextPath = `/variables/${created.id}`;
      }

      await queryClient.invalidateQueries({ queryKey: ['variables'] });
      allowNextNavigation(() => navigate(nextPath));
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to save variable');
    } finally {
      setSaving(false);
    }
  };

  if (mode !== 'create' && isLoading) {
    return (
      <div className="flex h-64 items-center justify-center">
        <div className="h-8 w-8 animate-spin rounded-full border-b-2 border-primary"></div>
      </div>
    );
  }

  if (mode !== 'create' && (loadError || !variable)) {
    return (
      <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
        {loadError instanceof Error ? loadError.message : 'Variable not found'}
      </div>
    );
  }

  // Opened by address: a shared-org variable cannot be edited from here, and
  // saving would only answer "not found" (it is not this organization's).
  if (isEditing && variable?.shared) {
    return (
      <div className="rounded-md border border-border bg-muted/40 px-4 py-3 text-sm">
        This variable belongs to the shared organization and is read-only here. Duplicate it to give
        this organization its own value, which then wins.
      </div>
    );
  }

  return (
    <div className="space-y-3">
      <PageHeader
        titleAction={isEditing ? 'Edit' : mode === 'duplicate' ? 'Duplicate' : 'New'}
        titleEntity="Variable"
        itemName={isEditing ? variable?.name : undefined}
        backTo={{ label: 'Variables', to: '/variables' }}
      />

      {error && (
        <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {error}
        </div>
      )}

      <form onSubmit={handleSubmit}>
        <Card>
          <CardHeader>
            <CardTitle>Variable Details</CardTitle>
          </CardHeader>
          <CardContent className="space-y-3">
            <div className="rounded-md border border-border bg-muted p-4 text-sm text-muted-foreground">
              Variables are stored in DB in cleartext by design. Do not store sensitive secrets
              here.
            </div>

            <div className="grid gap-4">
              <div className="space-y-1.5">
                <Label htmlFor="name">
                  Name <span className="text-destructive">*</span>
                </Label>
                <Input
                  id="name"
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                  placeholder="VARIABLE_NAME"
                  disabled={isEditing}
                  required
                />
                <p className="text-xs text-muted-foreground">
                  {isEditing
                    ? 'Name cannot be changed after creation.'
                    : 'Letters, digits, underscore; cannot start with digit.'}
                </p>
              </div>

              <div className="space-y-1.5">
                <Label htmlFor="description">Description</Label>
                <Input
                  id="description"
                  value={description}
                  onChange={(e) => setDescription(e.target.value)}
                  placeholder="Optional description"
                />
              </div>

              <div className="space-y-1.5">
                <div className="flex items-center justify-between">
                  <Label htmlFor="value">
                    Value <span className="text-destructive">*</span>
                  </Label>
                  <VariablePicker
                    context="config"
                    onInsert={(text) => {
                      const { value, cursorPos } = insertAtCursor(
                        valueRef.current,
                        valueText,
                        text,
                      );
                      setValueText(value);
                      requestAnimationFrame(() => {
                        valueRef.current?.setSelectionRange(cursorPos, cursorPos);
                        valueRef.current?.focus();
                      });
                    }}
                  />
                </div>
                <Textarea
                  ref={valueRef}
                  id="value"
                  value={valueText}
                  onChange={(e) => setValueText(e.target.value)}
                  placeholder='Example: true, 42, [1,2,3], {"region":"eu"}, or plain text'
                  className="min-h-[140px] font-mono"
                  required
                />
                <p className="text-xs text-muted-foreground">
                  If input is valid JSON, it is stored as typed value. Otherwise it is stored as
                  plain string.
                </p>
              </div>

              <div className="space-y-1.5">
                <Label className="text-xs text-muted-foreground">Preview (stored value)</Label>
                <pre className="overflow-auto rounded border bg-muted px-3 py-2 font-mono text-xs whitespace-pre-wrap">
                  {parsedPreview}
                </pre>
              </div>
            </div>
          </CardContent>
        </Card>

        <div className="flex justify-end gap-3 pt-4">
          <Button type="button" variant="outline" onClick={() => navigate(cancelPath)}>
            Cancel
          </Button>
          <Button
            type="submit"
            disabled={saving || !name.trim() || !valueText.trim() || (isEditing && !isDirty)}
          >
            {saving
              ? 'Saving...'
              : isEditing
                ? 'Update Variable'
                : mode === 'duplicate'
                  ? 'Create Copy'
                  : 'Create Variable'}
          </Button>
        </div>
      </form>

      <UnsavedChangesDialog blocker={blocker} />
    </div>
  );
}
