// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * useTailFollow — decides whether a live view should stay pinned to its newest
 * row, and when the reader has taken over.
 *
 * Getting this wrong is what made the terminal stop following mid-stream, so
 * the rule lives in one place rather than once per scrolling live view. It
 * owns only the *decision*; how to reach the end differs by view (a
 * virtualizer scrolls to an index, a plain list to its scroll height), so
 * that stays with the caller.
 *
 * "Somewhere other than the bottom" is not enough on its own to mean the
 * reader scrolled away. Pinning to the end can land slightly short — a row
 * whose height is still an estimate, a list that grew between the scroll and
 * the paint — and treating that as intent switches following off exactly when
 * output is arriving fastest. Only an *upward* move is the reader stepping
 * back, because following the tail never pulls upward.
 */
import { useCallback, useRef, useState } from 'react';
import type { RefObject } from 'react';

/** How close to the end still counts as "at the bottom", in pixels. */
const BOTTOM_SLACK = 40;

export interface UseTailFollowResult {
  /** Whether the view should keep pinning itself to the newest row. */
  following: boolean;
  /**
   * The same answer, readable synchronously. The state above is a render
   * behind the scroll that changed it, and one stale render is enough to yank
   * a reader who has just scrolled up back down to the bottom.
   */
  followingRef: RefObject<boolean>;
  /** Attach to the scroll container's onScroll. */
  handleScroll: () => void;
  /** Re-arm following — for an explicit "jump to bottom". */
  resume: () => void;
}

export function useTailFollow(scrollRef: RefObject<HTMLElement | null>): UseTailFollowResult {
  const [following, setFollowing] = useState(true);
  const followingRef = useRef(true);
  const lastScrollTopRef = useRef(0);

  const handleScroll = useCallback(() => {
    const el = scrollRef.current;
    if (!el) return;
    const previousTop = lastScrollTopRef.current;
    lastScrollTopRef.current = el.scrollTop;

    // Checked first: dropping rows off the top of a bounded buffer shortens
    // the content and the browser clamps the scroll position downward, which
    // is an upward move nobody asked for — but it lands at the bottom.
    if (el.scrollHeight - el.scrollTop - el.clientHeight < BOTTOM_SLACK) {
      followingRef.current = true;
      setFollowing(true);
      return;
    }
    if (el.scrollTop < previousTop) {
      followingRef.current = false;
      setFollowing(false);
    }
  }, [scrollRef]);

  const resume = useCallback(() => {
    followingRef.current = true;
    setFollowing(true);
  }, []);

  return { following, followingRef, handleScroll, resume };
}
