// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
// SPDX-License-Identifier: AGPL-3.0-or-later

import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';

export type AttributeDraft = { key: string; type: string; value: string };

export function attributeDrafts(attributes: Record<string, unknown>): AttributeDraft[] {
  return Object.entries(attributes).map(([key, value]) => ({
    key,
    type: value === null ? 'null' : Array.isArray(value) ? 'array' : typeof value,
    value: typeof value === 'string' ? value : JSON.stringify(value),
  }));
}

export function parseAttributes(rows: AttributeDraft[]): Record<string, unknown> {
  const names = new Set<string>();
  return Object.fromEntries(
    rows.map(({ key, type, value }) => {
      const name = key.trim();
      if (!name || names.has(name)) throw new Error('Attribute names must be nonempty and unique.');
      names.add(name);
      let parsed: unknown = value;
      if (type !== 'string') {
        try {
          parsed = JSON.parse(value);
        } catch {
          throw new Error(`Invalid ${type} value for ${name}.`);
        }
        const actual = parsed === null ? 'null' : Array.isArray(parsed) ? 'array' : typeof parsed;
        if (actual !== type || (type === 'number' && !Number.isFinite(parsed))) {
          throw new Error(`Expected ${type} for ${name}.`);
        }
      }
      return [name, parsed];
    }),
  );
}

const DEVICE_ATTRIBUTES_HELP =
  'Inventory facts for this local device. Lists and objects use JSON. Store credentials in ' +
  'Connection, using secret references.';

export function DeviceAttributeEditor({
  rows,
  onChange,
  description = DEVICE_ATTRIBUTES_HELP,
}: {
  rows: AttributeDraft[];
  onChange: (rows: AttributeDraft[]) => void;
  /** The help line above the rows; devices and stored files say different things. */
  description?: string;
}) {
  const change = (index: number, patch: Partial<AttributeDraft>) =>
    onChange(rows.map((row, i) => (i === index ? { ...row, ...patch } : row)));
  const defaults: Record<string, string> = {
    string: '',
    number: '0',
    boolean: 'false',
    object: '{}',
    array: '[]',
    null: 'null',
  };
  // The text a row keeps when its type changes. What was typed stays put: `42`
  // typed as a string is still 42 as a number, and an object's JSON is a fine
  // string. Text the new type cannot hold stays too, in view, so the mismatch is
  // named on submit rather than silently replaced by a default. Only an empty box
  // takes the type's default, and the two types whose inputs cannot show arbitrary
  // text -- boolean's select and null's disabled input -- coerce to one they can.
  const valueFor = (type: string, current: string): string => {
    if (type === 'null') return 'null';
    if (type === 'boolean') return current === 'true' || current === 'false' ? current : 'false';
    return current === '' ? defaults[type] : current;
  };
  return (
    <div className="space-y-3">
      <p className="text-sm text-muted-foreground">{description}</p>
      {rows.map((row, index) => (
        <div key={index} className="grid gap-2 md:grid-cols-[1fr_8rem_2fr_auto]">
          <Input
            aria-label={`Attribute ${index + 1} name`}
            value={row.key}
            onChange={(e) => change(index, { key: e.target.value })}
            placeholder="e.g. asset_tag"
          />
          <select
            className="rounded-md border border-input bg-background px-2 text-sm"
            aria-label={`Attribute ${index + 1} type`}
            value={row.type}
            onChange={(e) =>
              change(index, { type: e.target.value, value: valueFor(e.target.value, row.value) })
            }
          >
            {Object.keys(defaults).map((type) => (
              <option key={type} value={type}>
                {type}
              </option>
            ))}
          </select>
          {row.type === 'boolean' ? (
            <select
              className="rounded-md border border-input bg-background px-2 text-sm"
              aria-label={`Attribute ${index + 1} value`}
              value={row.value}
              onChange={(e) => change(index, { value: e.target.value })}
            >
              <option value="false">False</option>
              <option value="true">True</option>
            </select>
          ) : (
            <Input
              aria-label={`Attribute ${index + 1} value`}
              value={row.value}
              disabled={row.type === 'null'}
              onChange={(e) => change(index, { value: e.target.value })}
            />
          )}
          <Button
            type="button"
            variant="outline"
            aria-label={`Remove attribute ${index + 1}`}
            onClick={() => onChange(rows.filter((_, i) => i !== index))}
          >
            Remove
          </Button>
        </div>
      ))}
      <Button
        type="button"
        variant="outline"
        onClick={() => onChange([...rows, { key: '', type: 'string', value: '' }])}
      >
        Add attribute
      </Button>
    </div>
  );
}
