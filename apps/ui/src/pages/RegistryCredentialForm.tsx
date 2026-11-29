// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * RegistryCredentialForm - create and edit form for a registry credential.
 *
 * The password is entered as a secret reference, never as a value, so the
 * form never holds one. Serves both create and edit; the route decides which,
 * and a dirty form guards navigation away.
 */

import { useEffect, useMemo, useState } from 'react';
import { useLocation, useNavigate, useParams } from 'react-router-dom';
import { useQuery, useQueryClient } from '@tanstack/react-query';

import {
  createRegistryCredential,
  getRegistryCredential,
  updateRegistryCredential,
} from '@/api/client';
import type { RegistryCredential, RegistryCredentialUpdate } from '@/api/contract';
import { SecretInput } from '@/components/SecretInput';
import { UnsavedChangesDialog } from '@/components/UnsavedChangesDialog';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { useFormDirtyState } from '@/hooks/useFormDirtyState';
import { useUnsavedChangesBypass } from '@/hooks/useUnsavedChangesBypass';
import { PageHeader } from '@/layout/PageHeader';

type Mode = 'create' | 'edit';

const LIST_PATH = '/settings/registry-credentials';

function toFormState(credential?: RegistryCredential | null) {
  if (!credential) {
    return { host: '', username: '', passwordRef: '', description: '' };
  }
  return {
    host: credential.host || '',
    username: credential.username || '',
    passwordRef: credential.password_ref ?? '',
    description: credential.description ?? '',
  };
}

export default function RegistryCredentialForm() {
  const { credentialId } = useParams<{ credentialId: string }>();
  const location = useLocation();
  const navigate = useNavigate();
  const queryClient = useQueryClient();

  const mode: Mode = location.pathname.includes('/edit') ? 'edit' : 'create';
  const isEditing = mode === 'edit';

  const {
    data: credential,
    isLoading,
    error: loadError,
  } = useQuery({
    queryKey: ['registry-credential', credentialId],
    queryFn: () => getRegistryCredential(credentialId!),
    enabled: isEditing && !!credentialId,
  });

  const [host, setHost] = useState('');
  const [username, setUsername] = useState('');
  const [passwordRef, setPasswordRef] = useState('');
  const [description, setDescription] = useState('');
  const [formInitialized, setFormInitialized] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const initialFormSnapshot = useMemo(() => {
    if (mode === 'create') {
      return JSON.stringify(toFormState());
    }
    if (!credential) {
      return null;
    }
    return JSON.stringify(toFormState(credential));
  }, [mode, credential]);

  const formSnapshot = useMemo(
    () => JSON.stringify({ host, username, passwordRef, description }),
    [description, host, passwordRef, username],
  );

  const isDirty = useFormDirtyState(formSnapshot, {
    isReady:
      mode === 'create'
        ? initialFormSnapshot !== null
        : initialFormSnapshot !== null && formInitialized,
    initialSnapshot: initialFormSnapshot,
    resetKey: `${mode}:${credentialId ?? 'new'}:${location.key}`,
  });

  const detailPath = credentialId ? `${LIST_PATH}/${credentialId}` : LIST_PATH;
  const cancelPath = isEditing ? detailPath : LIST_PATH;
  const { blocker, allowNextNavigation } = useUnsavedChangesBypass(isDirty, {
    resetKey: `${mode}:${credentialId ?? 'new'}:${location.key}`,
  });

  useEffect(() => {
    const initialState = toFormState();
    setHost(initialState.host);
    setUsername(initialState.username);
    setPasswordRef(initialState.passwordRef);
    setDescription(initialState.description);
    setFormInitialized(mode === 'create');
    setError(null);
  }, [location.key, mode, credentialId]);

  useEffect(() => {
    if (!isEditing || !credential || formInitialized) {
      return;
    }
    const initialState = toFormState(credential);
    setHost(initialState.host);
    setUsername(initialState.username);
    setPasswordRef(initialState.passwordRef);
    setDescription(initialState.description);
    setFormInitialized(true);
  }, [formInitialized, isEditing, credential]);

  const canSubmit = !!host.trim() && !!username.trim() && !!passwordRef.trim();

  const handleSubmit = async (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const normalizedHost = host.trim().toLowerCase();
    const normalizedUsername = username.trim();
    const normalizedPasswordRef = passwordRef.trim();
    const normalizedDescription = description.trim();

    if (!normalizedHost || !normalizedUsername || !normalizedPasswordRef) {
      setError('Registry host, username and the password reference are required.');
      return;
    }

    setSaving(true);
    setError(null);

    try {
      let nextPath = detailPath;
      if (isEditing && credentialId) {
        const payload: RegistryCredentialUpdate = {
          host: normalizedHost,
          username: normalizedUsername,
          password_ref: normalizedPasswordRef,
          description: normalizedDescription || null,
        };
        await updateRegistryCredential(credentialId, payload);
        queryClient.invalidateQueries({ queryKey: ['registry-credential', credentialId] });
      } else {
        const created = await createRegistryCredential({
          host: normalizedHost,
          username: normalizedUsername,
          password_ref: normalizedPasswordRef,
          description: normalizedDescription || null,
        });
        nextPath = `${LIST_PATH}/${created.id}`;
      }
      queryClient.invalidateQueries({ queryKey: ['registry-credentials'] });
      allowNextNavigation(() => navigate(nextPath));
    } catch (submitError) {
      setError(
        submitError instanceof Error ? submitError.message : 'Failed to save registry credential',
      );
    } finally {
      setSaving(false);
    }
  };

  if (isEditing && isLoading) {
    return (
      <div className="flex h-64 items-center justify-center">
        <div className="h-8 w-8 animate-spin rounded-full border-b-2 border-primary"></div>
      </div>
    );
  }

  if (isEditing && (loadError || !credential)) {
    return (
      <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
        {loadError instanceof Error ? loadError.message : 'Registry credential not found'}
      </div>
    );
  }

  return (
    <div className="space-y-6">
      <PageHeader
        titleAction={isEditing ? 'Edit' : 'New'}
        titleEntity="Registry Credential"
        itemName={isEditing ? credential?.host : undefined}
        backTo={{ label: 'Registry Credentials', to: LIST_PATH }}
      />

      {error && (
        <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {error}
        </div>
      )}

      <form onSubmit={handleSubmit}>
        <Card>
          <CardHeader>
            <CardTitle>Registry Login</CardTitle>
            <CardDescription>
              One login per registry host. Container steps in this organization use it whenever
              their image lives on that host.
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-6">
            <div className="grid gap-4 md:grid-cols-2">
              <div className="space-y-2">
                <Label htmlFor="credential-host">
                  Registry host <span className="text-destructive">*</span>
                </Label>
                <Input
                  id="credential-host"
                  value={host}
                  onChange={(event) => setHost(event.target.value)}
                  placeholder="ghcr.io, docker.io or registry.example.com:5000"
                  required
                />
                <p className="text-xs text-muted-foreground">
                  The host as written in image references, with an optional port. Use docker.io for
                  Docker Hub.
                </p>
              </div>

              <div className="space-y-2">
                <Label htmlFor="credential-username">
                  Username <span className="text-destructive">*</span>
                </Label>
                <Input
                  id="credential-username"
                  value={username}
                  onChange={(event) => setUsername(event.target.value)}
                  placeholder="robot-account"
                  required
                />
              </div>
            </div>

            <div className="space-y-2">
              <SecretInput
                label="Password reference"
                value={passwordRef}
                onChange={setPasswordRef}
                placeholder="{{ secret('vault://orgs/acme/secrets/ghcr/token') }}"
                pickerContext="config"
                helpText="A secret reference for the password or token. Plaintext values are refused; the value is resolved only when a step pulls."
              />
            </div>

            <div className="space-y-2">
              <Label htmlFor="credential-description">Description</Label>
              <Input
                id="credential-description"
                value={description}
                onChange={(event) => setDescription(event.target.value)}
                placeholder="Optional note, for example which images this login is for"
              />
            </div>

            <div className="flex gap-2 border-t border-border pt-4">
              <Button type="button" variant="secondary" onClick={() => navigate(cancelPath)}>
                Cancel
              </Button>
              <Button type="submit" disabled={saving || !canSubmit || (isEditing && !isDirty)}>
                {saving ? 'Saving…' : isEditing ? 'Save Changes' : 'Create Credential'}
              </Button>
            </div>
          </CardContent>
        </Card>
      </form>

      <UnsavedChangesDialog blocker={blocker} />
    </div>
  );
}
