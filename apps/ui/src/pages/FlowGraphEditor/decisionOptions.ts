// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Decision node options: limits, id derivation, and the edge cascade.
 *
 * Every option is an outcome handle `case:<option id>`, so an option's id is
 * its wiring: renaming one must move the edge on its handle, and removing one
 * must drop that edge. Labels are display-only.
 */
import type { DecisionOption } from './types';
import { caseOutcome } from './types';

export const MIN_DECISION_OPTIONS = 2;
export const MAX_DECISION_OPTIONS = 20;
export const MAX_DECISION_OPTION_LABEL_LENGTH = 100;
const MAX_DECISION_OPTION_ID_LENGTH = 50;

/** Same rule as a branch case id (backend-enforced). */
export const DECISION_OPTION_ID_PATTERN = /^[A-Za-z][A-Za-z0-9_-]{0,49}$/;

/**
 * Slug of a label usable as an option id: lower-case letters, digits, `_` and
 * `-`, starting with a letter. Falls back to `option` when nothing is left.
 */
export function slugifyOptionId(label: string): string {
  let slug = label
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9_-]+/g, '_')
    .replace(/_{2,}/g, '_')
    .replace(/^[^a-z]+/, '')
    .replace(/[_-]+$/, '');
  if (!slug) slug = 'option';
  return slug.slice(0, MAX_DECISION_OPTION_ID_LENGTH);
}

/** `base`, or `base_2`, `base_3`, ... — the first one not in `taken`. */
export function uniqueOptionId(base: string, taken: Iterable<string>): string {
  const takenSet = new Set(taken);
  if (!takenSet.has(base)) return base;
  let n = 2;
  for (;;) {
    const suffix = `_${n}`;
    const candidate = `${base.slice(0, MAX_DECISION_OPTION_ID_LENGTH - suffix.length)}${suffix}`;
    if (!takenSet.has(candidate)) return candidate;
    n += 1;
  }
}

/** The id an option with `label` gets, unique among `otherIds`. */
export function deriveOptionId(label: string, otherIds: Iterable<string>): string {
  return uniqueOptionId(slugifyOptionId(label), otherIds);
}

/**
 * Whether an option's id still follows its label, so editing the label may
 * re-derive it. True for an id derived from the label and for the starter
 * pairs ("Option A" / `a`); false once the id was set by hand.
 */
export function isAutoOptionId(option: DecisionOption, otherIds: Iterable<string>): boolean {
  const starter = /^Option ([A-Z])$/.exec(option.label.trim());
  if (starter && option.id === starter[1].toLowerCase()) return true;
  return option.id === deriveOptionId(option.label, otherIds);
}

/** The option the "Add option" button appends: Option C, Option D, ... */
export function nextDecisionOption(options: readonly DecisionOption[]): DecisionOption {
  const taken = new Set(options.map((o) => o.id));
  const takenLabels = new Set(options.map((o) => o.label.trim().toLowerCase()));
  // Start at the letter for the new position (a third option is C), then wrap.
  for (let step = 0; step < 26; step += 1) {
    const letter = String.fromCharCode(97 + ((options.length + step) % 26));
    const label = `Option ${letter.toUpperCase()}`;
    if (!taken.has(letter) && !takenLabels.has(label.toLowerCase())) {
      return { id: letter, label };
    }
  }
  const label = `Option ${options.length + 1}`;
  return { id: uniqueOptionId(slugifyOptionId(label), taken), label };
}

/** Problems the backend would refuse at commit, as short messages. */
export function decisionOptionProblems(options: readonly DecisionOption[]): string[] {
  const problems: string[] = [];
  if (options.length < MIN_DECISION_OPTIONS) {
    problems.push(`A decision needs at least ${MIN_DECISION_OPTIONS} options`);
  }
  if (options.length > MAX_DECISION_OPTIONS) {
    problems.push(`A decision can have at most ${MAX_DECISION_OPTIONS} options`);
  }
  const seen = new Set<string>();
  for (const option of options) {
    if (!DECISION_OPTION_ID_PATTERN.test(option.id)) {
      problems.push(
        `Option id "${option.id}" must start with a letter and use only letters, digits, _ or - (max ${MAX_DECISION_OPTION_ID_LENGTH})`,
      );
    }
    if (seen.has(option.id)) {
      problems.push(`Duplicate option id "${option.id}"`);
    }
    seen.add(option.id);
    const label = option.label.trim();
    if (!label) {
      problems.push(`Option "${option.id}" has no label`);
    } else if (label.length > MAX_DECISION_OPTION_LABEL_LENGTH) {
      problems.push(
        `Option "${option.id}" label is longer than ${MAX_DECISION_OPTION_LABEL_LENGTH} characters`,
      );
    }
  }
  return problems;
}

/**
 * How the handles of a decision node change when its options go from
 * `previous` to `next`: each old `case:<id>` handle maps to its new handle, or
 * to null when the option is gone.
 *
 * The options editor changes one thing per update: it renames an option in
 * place (same length, an id differs at the same index), or adds/removes one
 * (length differs, surviving ids unchanged). So a same-length update is read
 * position by position as a rename, and any other update by id.
 */
export function decisionHandleChanges(
  previous: readonly DecisionOption[],
  next: readonly DecisionOption[],
): Map<string, string | null> {
  const changes = new Map<string, string | null>();
  if (previous.length === next.length) {
    previous.forEach((option, index) => {
      const nextId = next[index].id;
      if (nextId !== option.id) {
        changes.set(caseOutcome(option.id), caseOutcome(nextId));
      }
    });
    return changes;
  }
  const nextIds = new Set(next.map((o) => o.id));
  for (const option of previous) {
    if (!nextIds.has(option.id)) {
      changes.set(caseOutcome(option.id), null);
    }
  }
  return changes;
}
