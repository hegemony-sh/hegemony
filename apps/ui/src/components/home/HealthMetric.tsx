// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * HealthMetric - one number with its label, in the health cards' shared style.
 *
 * Used by both the organization and platform health cards so a "needs
 * attention" number looks the same wherever it appears: a count that should
 * normally be zero turns colour only when it is not, and an ordinary count
 * never does.
 */

export function HealthMetric({
  value,
  label,
  tone,
}: {
  value: number;
  label: string;
  tone?: 'warn' | 'bad';
}) {
  const toneClass =
    tone === 'bad' && value > 0
      ? 'text-red-400'
      : tone === 'warn' && value > 0
        ? 'text-yellow-400'
        : 'text-foreground';
  return (
    <div>
      <p className={`text-2xl font-semibold ${toneClass}`}>{value.toLocaleString()}</p>
      <p className="text-xs text-muted-foreground">{label}</p>
    </div>
  );
}
