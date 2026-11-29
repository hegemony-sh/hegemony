// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Organization Members page — manage who belongs to an org and their role.
 *
 * Manual members can be added, have their role changed, and be removed here.
 * IdP-derived members (source = "idp") are managed through IdP Mappings and
 * are shown read-only, so a manual edit is not silently reverted on next sync.
 */
import { useState, useEffect, useCallback } from 'react';
import { useParams } from 'react-router-dom';
import { LoaderCircle, Trash2, Check, ChevronsUpDown } from 'lucide-react';
import {
  getOrganization,
  listOrgMembers,
  listAddableOrgUsers,
  addOrgMember,
  updateOrgMember,
  removeOrgMember,
  apiErrorStatus,
} from '../api/client';
import type {
  OrganizationItem,
  OrgMemberItem,
  OrgMemberAddRequest,
  OrgAddableUserItem,
} from '../api/contract';
import { ConfirmDialog, DataTable, Column, EmptyState } from '../components';
import { RowActions, type RowAction } from '../components/RowActions';
import { PageHeader } from '../layout/PageHeader';
import { NameCell } from '../lib/table-cells';
import { formatDateTime } from '../lib/formatters';
import {
  ORG_ROLES,
  type OrgRole,
  roleBadgeClass,
  RoleBadge,
  MemberSourceBadge,
} from '../lib/org-roles';
import { Button } from '@/components/ui/button';
import { Card, CardContent } from '@/components/ui/card';
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogFooter,
  DialogDescription,
} from '@/components/ui/dialog';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
} from '@/components/ui/command';
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { PermissionDenied } from '@/components/ui/permission-denied';
import { cn } from '@/lib/utils';
import { toast } from 'sonner';

type IdentifierKind = 'username' | 'email' | 'sub';

const IDENTIFIER_LABELS: Record<IdentifierKind, string> = {
  username: 'Username',
  email: 'Email',
  sub: 'Keycloak subject (sub)',
};

/** Searchable dropdown of existing users not yet in the org. */
function AddableUserCombobox({
  users,
  selected,
  onSelect,
  loading,
}: {
  users: OrgAddableUserItem[];
  selected: OrgAddableUserItem | null;
  onSelect: (user: OrgAddableUserItem | null) => void;
  loading: boolean;
}) {
  const [open, setOpen] = useState(false);
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button
          id="member-user"
          type="button"
          variant="outline"
          role="combobox"
          aria-expanded={open}
          className={cn('w-full justify-between font-normal', !selected && 'text-muted-foreground')}
        >
          <span className="flex-1 truncate text-left">
            {selected
              ? `${selected.username}${selected.email ? ` (${selected.email})` : ''}`
              : loading
                ? 'Loading users…'
                : 'Select a user…'}
          </span>
          <ChevronsUpDown className="ml-2 h-4 w-4 shrink-0 opacity-50" />
        </Button>
      </PopoverTrigger>
      <PopoverContent className="w-(--radix-popover-trigger-width) p-0" align="start">
        <Command>
          <CommandInput placeholder="Search by username or email…" />
          <CommandList>
            <CommandEmpty>
              {loading ? 'Loading…' : 'No matching users. Invite by identifier below.'}
            </CommandEmpty>
            {users.length > 0 && (
              <CommandGroup heading="Existing users">
                {users.map((user) => (
                  <CommandItem
                    key={user.user_id}
                    value={`${user.username} ${user.email ?? ''} ${user.sub}`}
                    onSelect={() => {
                      onSelect(user);
                      setOpen(false);
                    }}
                  >
                    <Check
                      className={cn(
                        'mr-2 h-4 w-4',
                        selected?.user_id === user.user_id ? 'opacity-100' : 'opacity-0',
                      )}
                    />
                    <span className="flex-1 truncate">
                      {user.username}
                      {user.email && (
                        <span className="ml-1 text-xs text-muted-foreground">{user.email}</span>
                      )}
                    </span>
                  </CommandItem>
                ))}
              </CommandGroup>
            )}
          </CommandList>
        </Command>
      </PopoverContent>
    </Popover>
  );
}

interface AddMemberDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onSaved: () => void;
  orgRef: string;
}

function AddMemberDialog({ open, onOpenChange, onSaved, orgRef }: AddMemberDialogProps) {
  const [role, setRole] = useState<OrgRole>('viewer');
  const [users, setUsers] = useState<OrgAddableUserItem[]>([]);
  const [usersLoading, setUsersLoading] = useState(false);
  const [selectedUser, setSelectedUser] = useState<OrgAddableUserItem | null>(null);
  // Fallback for users who have never logged in (not in the picker).
  const [inviteMode, setInviteMode] = useState(false);
  const [kind, setKind] = useState<IdentifierKind>('username');
  const [value, setValue] = useState('');
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!open) return;
    setError(null);
    setRole('viewer');
    setSelectedUser(null);
    setInviteMode(false);
    setKind('username');
    setValue('');
    setUsersLoading(true);
    let active = true;
    listAddableOrgUsers(orgRef)
      .then((result) => {
        if (active) setUsers(result);
      })
      .catch(() => {
        // Non-fatal: the invite-by-identifier fallback still works.
        if (active) setUsers([]);
      })
      .finally(() => {
        if (active) setUsersLoading(false);
      });
    return () => {
      active = false;
    };
  }, [open, orgRef]);

  const handleSubmit = async (e?: React.FormEvent) => {
    e?.preventDefault();
    let payload: OrgMemberAddRequest;
    if (inviteMode) {
      const trimmed = value.trim();
      if (!trimmed) {
        setError('An identifier value is required');
        return;
      }
      payload = { role, [kind]: trimmed };
    } else if (selectedUser) {
      payload = { role, user_id: selectedUser.user_id };
    } else {
      setError('Select a user, or invite by identifier');
      return;
    }
    setSaving(true);
    setError(null);
    try {
      await addOrgMember(orgRef, payload);
      toast.success('Member added');
      onSaved();
      onOpenChange(false);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to add member');
    } finally {
      setSaving(false);
    }
  };

  const canSubmit = inviteMode ? value.trim().length > 0 : selectedUser !== null;

  return (
    <Dialog open={open} onOpenChange={(next) => !saving && onOpenChange(next)}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>Add Member</DialogTitle>
          <DialogDescription>
            Pick an existing user, or invite someone who hasn't logged in yet by their Keycloak
            subject.
          </DialogDescription>
        </DialogHeader>

        {error && (
          <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-2 text-sm text-destructive">
            {error}
          </div>
        )}

        <form onSubmit={handleSubmit} className="space-y-4 mt-2">
          {!inviteMode ? (
            <div>
              <Label htmlFor="member-user">User</Label>
              <AddableUserCombobox
                users={users}
                selected={selectedUser}
                onSelect={setSelectedUser}
                loading={usersLoading}
              />
              <button
                type="button"
                className="mt-1 text-xs text-primary underline-offset-4 hover:underline"
                onClick={() => {
                  setInviteMode(true);
                  setSelectedUser(null);
                }}
              >
                Can't find them? Invite by identifier
              </button>
            </div>
          ) : (
            <div className="space-y-4">
              <div>
                <Label htmlFor="member-kind">Identify by</Label>
                <Select value={kind} onValueChange={(v) => setKind(v as IdentifierKind)}>
                  <SelectTrigger id="member-kind">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {(Object.keys(IDENTIFIER_LABELS) as IdentifierKind[]).map((k) => (
                      <SelectItem key={k} value={k}>
                        {IDENTIFIER_LABELS[k]}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
              <div>
                <Label htmlFor="member-value">
                  {IDENTIFIER_LABELS[kind]} <span className="text-destructive">*</span>
                </Label>
                <Input
                  id="member-value"
                  value={value}
                  onChange={(e) => setValue(e.target.value)}
                  placeholder={kind === 'email' ? 'user@example.com' : IDENTIFIER_LABELS[kind]}
                />
              </div>
              <button
                type="button"
                className="text-xs text-primary underline-offset-4 hover:underline"
                onClick={() => {
                  setInviteMode(false);
                  setValue('');
                }}
              >
                ← Back to picking an existing user
              </button>
            </div>
          )}

          <div>
            <Label htmlFor="member-role">Role</Label>
            <Select value={role} onValueChange={(v) => setRole(v as OrgRole)}>
              <SelectTrigger id="member-role" className="capitalize">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {ORG_ROLES.map((r) => (
                  <SelectItem key={r} value={r} className="capitalize">
                    {r}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>

          <DialogFooter>
            <Button type="button" variant="ghost" onClick={() => onOpenChange(false)}>
              Cancel
            </Button>
            <Button type="submit" disabled={saving || !canSubmit}>
              {saving ? 'Adding...' : 'Add Member'}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

export default function SettingsOrgMembers() {
  const { orgRef = '' } = useParams();
  const [org, setOrg] = useState<OrganizationItem | null>(null);
  const [members, setMembers] = useState<OrgMemberItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [denied, setDenied] = useState(false);
  const [addOpen, setAddOpen] = useState(false);
  const [removeTarget, setRemoveTarget] = useState<OrgMemberItem | null>(null);
  const [removing, setRemoving] = useState(false);
  const [roleUpdating, setRoleUpdating] = useState<string | null>(null);

  const loadData = useCallback(async () => {
    try {
      const [orgData, memberData] = await Promise.all([
        getOrganization(orgRef),
        listOrgMembers(orgRef),
      ]);
      setOrg(orgData);
      setMembers(memberData);
      setError(null);
      setDenied(false);
    } catch (err) {
      // Authorization is per TARGET org, decided server-side: a 403 means
      // the caller does not administer this particular org.
      setDenied(apiErrorStatus(err) === 403);
      setError(err instanceof Error ? err.message : 'Failed to load members');
    } finally {
      setLoading(false);
    }
  }, [orgRef]);

  useEffect(() => {
    loadData();
  }, [loadData]);

  const handleRoleChange = async (member: OrgMemberItem, newRole: OrgRole) => {
    if (newRole === member.role) return;
    setRoleUpdating(member.user_id);
    try {
      await updateOrgMember(orgRef, member.user_id, { role: newRole });
      toast.success(`Role updated to ${newRole}`);
      await loadData();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to update role');
    } finally {
      setRoleUpdating(null);
    }
  };

  const handleRemove = async () => {
    if (!removeTarget) return;
    setRemoving(true);
    try {
      await removeOrgMember(orgRef, removeTarget.user_id);
      toast.success('Member removed');
      setRemoveTarget(null);
      await loadData();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to remove member');
    } finally {
      setRemoving(false);
    }
  };

  if (denied) {
    return (
      <PermissionDenied message="You do not have permission to administer this organization." />
    );
  }

  const columns: Column<OrgMemberItem>[] = [
    {
      header: 'User',
      accessor: (m) => (
        <div className="flex flex-col">
          <NameCell>{m.username}</NameCell>
          {m.email && <span className="text-xs text-muted-foreground">{m.email}</span>}
        </div>
      ),
      sortValue: (m) => m.username,
      filterValue: (m) => `${m.username} ${m.email ?? ''} ${m.sub}`,
    },
    {
      header: 'Role',
      accessor: (m) =>
        m.source === 'idp' ? (
          <RoleBadge role={m.role} />
        ) : (
          <Select
            value={m.role}
            disabled={roleUpdating === m.user_id}
            onValueChange={(v) => handleRoleChange(m, v as OrgRole)}
          >
            <SelectTrigger
              className={cn(
                'h-8 w-[150px] border font-medium text-xs capitalize',
                roleBadgeClass(m.role),
              )}
            >
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {ORG_ROLES.map((r) => (
                <SelectItem key={r} value={r} className="capitalize">
                  {r}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        ),
      sortValue: (m) => m.role,
      filterValue: (m) => m.role,
      className: 'w-[180px]',
    },
    {
      header: 'Source',
      accessor: (m) => <MemberSourceBadge source={m.source} />,
      sortValue: (m) => m.source,
      filterValue: (m) => m.source,
      className: 'w-[100px]',
    },
    {
      header: 'Added',
      accessor: (m) => formatDateTime(m.created_at),
      sortValue: (m) => m.created_at,
      className: 'w-[180px]',
    },
    {
      header: 'Actions',
      accessor: (m) => {
        const actions: RowAction[] =
          m.source === 'idp'
            ? []
            : [
                {
                  label: 'Remove',
                  icon: <Trash2 className="h-4 w-4" />,
                  onClick: () => setRemoveTarget(m),
                  variant: 'destructive',
                },
              ];
        return <RowActions actions={actions} />;
      },
      className: 'w-[80px]',
      sortable: false,
      filterable: false,
    },
  ];

  const title = org ? `${org.name} — Members` : 'Members';

  return (
    <div>
      <PageHeader
        title={title}
        backTo={{
          label: org?.name ?? 'Organization',
          to: `/settings/organizations/${orgRef}`,
        }}
      >
        <Button size="sm" onClick={() => setAddOpen(true)}>
          + Add Member
        </Button>
      </PageHeader>

      <p className="mb-4 text-sm text-muted-foreground">
        Members with source <span className="font-medium">IdP</span> are derived from identity
        provider group claims and are managed through{' '}
        <span className="font-medium">IdP Mappings</span> — edit or remove them there.
      </p>

      {error && (
        <div className="mb-4 rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {error}
        </div>
      )}

      <Card>
        <CardContent className="pt-6">
          {loading ? (
            <div className="flex items-center justify-center py-8 text-muted-foreground">
              <LoaderCircle className="mr-2 h-5 w-5 animate-spin" />
              Loading members...
            </div>
          ) : members.length === 0 ? (
            <EmptyState
              title="No members"
              description="Click 'Add Member' to grant a user access to this organization."
            />
          ) : (
            <DataTable columns={columns} data={members} keyAccessor="user_id" />
          )}
        </CardContent>
      </Card>

      <AddMemberDialog
        open={addOpen}
        onOpenChange={setAddOpen}
        onSaved={loadData}
        orgRef={orgRef}
      />

      <ConfirmDialog
        open={removeTarget !== null}
        onOpenChange={(open) => !open && setRemoveTarget(null)}
        title="Remove Member"
        description={`Remove ${removeTarget?.username ?? 'this member'} from ${org?.name ?? 'the organization'}? They lose all access granted by this membership.`}
        confirmLabel="Remove Member"
        variant="destructive"
        loading={removing}
        onConfirm={handleRemove}
      />
    </div>
  );
}
