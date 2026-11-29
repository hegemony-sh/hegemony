// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Pin an SSH host key: an admin pastes a key they checked on the host itself,
 * and steps then accept it for that host and port.
 *
 * Opened from the SSH Host Keys settings page (any host) and from a device's
 * host-key card (the device's or its jump host's endpoint, fixed).
 */
import { useEffect, useState } from 'react';
import { toast } from 'sonner';

import { usePinSshHostKey } from '@/api/hooks/sshHostKeys';
import { Button } from '@/components/ui/button';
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
import { Textarea } from '@/components/ui/textarea';

interface PinHostKeyDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** Prefilled endpoint; with `fixedTarget` it cannot be changed. */
  host?: string;
  port?: number;
  fixedTarget?: boolean;
}

export function PinHostKeyDialog({
  open,
  onOpenChange,
  host: initialHost = '',
  port: initialPort = 22,
  fixedTarget = false,
}: PinHostKeyDialogProps) {
  const pin = usePinSshHostKey();
  const [host, setHost] = useState(initialHost);
  const [port, setPort] = useState(String(initialPort));
  const [publicKey, setPublicKey] = useState('');
  const [comment, setComment] = useState('');
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!open) return;
    setHost(initialHost);
    setPort(String(initialPort));
    setPublicKey('');
    setComment('');
    setError(null);
  }, [open, initialHost, initialPort]);

  const portNumber = Number(port);
  const portValid = Number.isInteger(portNumber) && portNumber >= 1 && portNumber <= 65535;
  const canSubmit = host.trim() !== '' && publicKey.trim() !== '' && portValid && !pin.isPending;

  const handleSubmit = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!canSubmit) return;
    setError(null);
    try {
      const pinned = await pin.mutateAsync({
        host: host.trim(),
        port: portNumber,
        public_key: publicKey.trim(),
        comment: comment.trim() || null,
      });
      toast.success(`Pinned ${pinned.fingerprint} for ${pinned.host}:${pinned.port}`);
      onOpenChange(false);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to pin the key');
    }
  };

  return (
    <Dialog open={open} onOpenChange={(next) => !pin.isPending && onOpenChange(next)}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>Pin SSH Host Key</DialogTitle>
          <DialogDescription>
            Paste a key you checked on the host itself, through a channel you trust (a console, or
            someone who can log in there). Steps then accept it for this host and port.
          </DialogDescription>
        </DialogHeader>

        {error && (
          <div
            role="alert"
            className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-2 text-sm text-destructive"
          >
            {error}
          </div>
        )}

        <form onSubmit={handleSubmit} className="mt-2 space-y-4">
          <div className="grid gap-4 sm:grid-cols-[1fr_7rem]">
            <div>
              <Label htmlFor="pin-host">
                Host <span className="text-destructive">*</span>
              </Label>
              <Input
                id="pin-host"
                value={host}
                onChange={(e) => setHost(e.target.value)}
                placeholder="r1.example.net"
                disabled={fixedTarget}
                required
              />
            </div>
            <div>
              <Label htmlFor="pin-port">Port</Label>
              <Input
                id="pin-port"
                type="number"
                min={1}
                max={65535}
                value={port}
                onChange={(e) => setPort(e.target.value)}
                disabled={fixedTarget}
              />
            </div>
          </div>
          <p className="-mt-2 text-xs text-muted-foreground">
            As the device or jump host names it. Keys are stored per host and port.
          </p>

          <div>
            <Label htmlFor="pin-public-key">
              Public key <span className="text-destructive">*</span>
            </Label>
            <Textarea
              id="pin-public-key"
              value={publicKey}
              onChange={(e) => setPublicKey(e.target.value)}
              placeholder="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAA…"
              className="font-mono text-xs"
              rows={4}
              required
            />
            <p className="mt-1 text-xs text-muted-foreground">
              The line of the host’s <span className="font-mono">/etc/ssh/ssh_host_*_key.pub</span>{' '}
              file, or the last two fields of an <span className="font-mono">ssh-keyscan</span>{' '}
              line. Check its fingerprint on the host with{' '}
              <span className="font-mono">ssh-keygen -lf</span>.
            </p>
          </div>

          <div>
            <Label htmlFor="pin-comment">Comment</Label>
            <Input
              id="pin-comment"
              value={comment}
              onChange={(e) => setComment(e.target.value)}
              placeholder="Checked on the console"
              maxLength={500}
            />
          </div>

          <DialogFooter>
            <Button type="button" variant="ghost" onClick={() => onOpenChange(false)}>
              Cancel
            </Button>
            <Button type="submit" disabled={!canSubmit}>
              {pin.isPending ? 'Pinning…' : 'Pin Key'}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
