// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { useEffect, useMemo, useState } from 'react';

import type { User } from '@/auth/types';

export type ThemeMode = 'dark' | 'light';

const THEME_STORAGE_KEY = 'hegemony:user-theme';

/**
 * The light theme is offered by the development server (which the browser
 * tests run against, reused or not) and by a build with
 * HEGEMONY_UI_LIGHT_THEME_ENABLED=true. Until its redesign a release build
 * gives everyone dark, and a light choice stored earlier is kept for when it
 * returns, not overwritten.
 */
export const LIGHT_THEME_AVAILABLE =
  import.meta.env.DEV || import.meta.env.HEGEMONY_UI_LIGHT_THEME_ENABLED === 'true';
const THEME_COLOR_BY_MODE: Record<ThemeMode, string> = {
  dark: '#131313',
  light: '#ffffff',
};

const isThemeMode = (value: string | null): value is ThemeMode => {
  return value === 'dark' || value === 'light';
};

const getStorageKeyForUser = (user: User | null): string => {
  if (!user?.sub) {
    return `${THEME_STORAGE_KEY}:anonymous`;
  }
  return `${THEME_STORAGE_KEY}:${user.sub}`;
};

const readThemeFromStorage = (user: User | null): ThemeMode => {
  const key = getStorageKeyForUser(user);
  try {
    const savedTheme = localStorage.getItem(key);
    if (isThemeMode(savedTheme) && (LIGHT_THEME_AVAILABLE || savedTheme === 'dark')) {
      return savedTheme;
    }
  } catch {
    // localStorage may be restricted in sandboxed/privacy contexts
  }
  return 'dark';
};

const applyTheme = (theme: ThemeMode) => {
  const root = document.documentElement;
  root.classList.toggle('dark', theme === 'dark');

  const themeColorTag = document.querySelector('meta[name="theme-color"]');
  if (themeColorTag) {
    themeColorTag.setAttribute('content', THEME_COLOR_BY_MODE[theme]);
  }
};

export const useThemePreference = (user: User | null) => {
  const [theme, setTheme] = useState<ThemeMode>(() => readThemeFromStorage(user));

  const userSub = user?.sub;

  // Re-read and immediately apply the stored theme whenever the authenticated
  // user changes. Depends on userSub (a primitive) rather than the full user
  // object to avoid spurious re-runs on reference-only changes.
  useEffect(() => {
    const nextTheme = readThemeFromStorage(user);
    setTheme(nextTheme);
    applyTheme(nextTheme);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [userSub]);

  // Apply theme to the DOM and persist it whenever theme state changes.
  // User-identity transitions are owned by the effect above, which updates
  // the theme state; the latest user reference is captured via closure here.
  useEffect(() => {
    applyTheme(theme);
    if (!LIGHT_THEME_AVAILABLE) return;
    try {
      localStorage.setItem(getStorageKeyForUser(user), theme);
    } catch {
      // localStorage may be restricted in sandboxed/quota-failed environments
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [theme]);

  return useMemo(
    () => ({
      theme,
      setTheme,
      toggleTheme: () => setTheme((currentTheme) => (currentTheme === 'dark' ? 'light' : 'dark')),
    }),
    [theme, setTheme],
  );
};
