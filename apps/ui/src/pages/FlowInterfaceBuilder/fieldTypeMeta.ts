// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * How each field type is shown in the form builder: its icon, short label and
 * colour. The canvas node and the side panel's header share it.
 */
import type React from 'react';
import {
  CalendarClock,
  ChevronDown,
  File,
  Hash,
  List,
  Server,
  ToggleLeft,
  Type,
} from 'lucide-react';

export const FIELD_TYPE_META: Record<
  string,
  { icon: React.ComponentType<{ className?: string }>; label: string; color: string }
> = {
  'core.text': { icon: Type, label: 'Text', color: 'text-muted-foreground' },
  'core.number': { icon: Hash, label: 'Number', color: 'text-muted-foreground' },
  'core.bool': { icon: ToggleLeft, label: 'Toggle', color: 'text-success' },
  'core.enum': { icon: ChevronDown, label: 'Select', color: 'text-primary' },
  'core.multi_enum': { icon: List, label: 'Multi', color: 'text-primary' },
  'inventory.device': { icon: Server, label: 'Device target', color: 'text-info' },
  'core.time_window': { icon: CalendarClock, label: 'Window', color: 'text-warning' },
  'files.repository_file': { icon: File, label: 'File', color: 'text-info' },
};
