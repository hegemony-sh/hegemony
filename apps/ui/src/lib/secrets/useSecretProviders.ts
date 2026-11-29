// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * React hook for fetching and caching secret providers.
 */

import { useEffect, useMemo, useState } from 'react';
import { listSecretProviders } from '@/api/client';
import { ProviderSchema } from './types';
import { createDefaultValidator, createValidator } from './validation';

/** Cache for loaded providers */
let cachedProviders: ProviderSchema[] | null = null;
let fetchPromise: Promise<ProviderSchema[]> | null = null;

/**
 * Fetch providers from API.
 * Results are cached to avoid repeated API calls.
 * Also updates the singleton default validator when providers are loaded.
 */
async function fetchProviders(): Promise<ProviderSchema[]> {
  // Return cached if available
  if (cachedProviders) {
    return cachedProviders;
  }

  // If already fetching, wait for it
  if (fetchPromise) {
    return fetchPromise;
  }

  fetchPromise = (async () => {
    try {
      const data = await listSecretProviders();
      cachedProviders = data;
      return data;
    } catch (error) {
      console.warn('Error fetching secret providers:', error);
      return [];
    } finally {
      fetchPromise = null;
    }
  })();

  return fetchPromise;
}

/**
 * Hook to use secret providers with validation.
 *
 * Returns a validator created from API-fetched provider schemas.
 * Falls back to default patterns while loading or on error.
 *
 * @example
 * ```tsx
 * const { validator, providers, loading } = useSecretProviders();
 * const result = validator.validate(value, ['env', 'file']);
 * ```
 */
export function useSecretProviders() {
  const [providers, setProviders] = useState<ProviderSchema[]>(cachedProviders || []);
  const [loading, setLoading] = useState(!cachedProviders);

  useEffect(() => {
    if (cachedProviders) {
      setProviders(cachedProviders);
      setLoading(false);
      return;
    }

    fetchProviders().then((data) => {
      setProviders(data);
      setLoading(false);
    });
  }, []);

  const validator = useMemo(() => {
    if (providers.length === 0) {
      return createDefaultValidator();
    }
    return createValidator(providers);
  }, [providers]);

  return {
    providers,
    validator,
    loading,
  };
}

/**
 * Invalidate the provider cache.
 * Call this after creating/deleting backend configurations.
 */
export function invalidateProviderCache() {
  cachedProviders = null;
  fetchPromise = null;
}
