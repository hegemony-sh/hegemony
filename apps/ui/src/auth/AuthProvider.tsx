// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Authentication Provider for Hegemony.
 *
 * Wraps the app with OIDC context using react-oidc-context.
 * Handles:
 * - OIDC PKCE flow with Keycloak
 * - Token refresh
 * - Auth state management
 * - Graceful recovery from OIDC callback errors (e.g., HMR page reloads)
 * - Coming back to the page a sign-in started on (returnTo.ts): tokens are
 *   per tab, so a link opened in a new tab signs in again on the way
 * - Signing in again for one sensitive action (stepUp.ts), in a pop-up
 *   window so the page and the action are kept
 */

import { UserManager, WebStorageStateStore } from 'oidc-client-ts';
import {
  AuthProvider as OidcProvider,
  useAuth as useOidcAuth,
  hasAuthParams,
} from 'react-oidc-context';
import { useEffect, useState, useCallback, useRef, type ReactNode } from 'react';
import { useQueryClient } from '@tanstack/react-query';

import { AUTH_UNAUTHORIZED_EVENT, getActiveOrg, setAccessToken, setActiveOrg } from '../api/client';

import { AuthContext, type AuthContextValue, type OrgLinkRefusal } from './AuthContext';
import { requestedOrg, resolveOrgLink, withoutOrgLink } from './orgLink';
import { returnAfterSignIn, signInArgs } from './returnTo';
import { setStepUpHandler, type StepUpChallenge } from './stepUp';
import { StepUpDialog } from './StepUpDialog';
import type { AuthConfig, OrgSummary, User } from './types';

const API_BASE = '/api';

/**
 * Where switching organization should land from `pathname`, or `null` to
 * reload in place. Supplied by the app, which owns the route table.
 */
type OrgSwitchLanding = (pathname: string) => string | null;

/**
 * Put the app at `to` without a new history entry. Supplied by the app, which
 * owns the router: a data router does not notice `history.replaceState`.
 */
type ReplaceLocation = (to: string) => Promise<void> | void;

function replaceAddressOnly(to: string): void {
  window.history.replaceState({}, document.title, to);
}

/**
 * Durable, per-user active-org preference. Keyed by `sub` so switching
 * users on a shared machine does not inherit the previous user's org.
 */
const ORG_PREF_PREFIX = 'hegemony.activeOrg.';

function readOrgPreference(sub: string | undefined): string | null {
  if (!sub) return null;
  try {
    return window.localStorage.getItem(ORG_PREF_PREFIX + sub);
  } catch {
    return null;
  }
}

function writeOrgPreference(sub: string | undefined, orgId: string): void {
  if (!sub) return;
  try {
    window.localStorage.setItem(ORG_PREF_PREFIX + sub, orgId);
  } catch {
    // localStorage unavailable — the choice still applies for this session.
  }
}

function clearOrgPreference(sub: string | undefined): void {
  if (!sub) return;
  try {
    window.localStorage.removeItem(ORG_PREF_PREFIX + sub);
  } catch {
    // localStorage unavailable — nothing was stored to clear.
  }
}

function buildAccountManagementUrl(issuer: string): string | null {
  if (!issuer) return null;

  try {
    const url = new URL(issuer);
    url.pathname = `${url.pathname.replace(/\/+$/, '')}/account/`;
    url.search = '';
    url.hash = '';
    return url.toString();
  } catch {
    return null;
  }
}

function buildKeycloakManagementUrl(issuer: string): string | null {
  if (!issuer) return null;

  try {
    const url = new URL(issuer);
    const pathSegments = url.pathname.split('/').filter(Boolean);
    const realmsIndex = pathSegments.lastIndexOf('realms');
    const baseSegments = realmsIndex >= 0 ? pathSegments.slice(0, realmsIndex) : pathSegments;

    url.pathname = `/${[...baseSegments, 'admin'].join('/')}/`;
    url.search = '';
    url.hash = '';
    return url.toString();
  } catch {
    return null;
  }
}

function hasPkceCryptoSupport(): boolean {
  try {
    return window.isSecureContext && Boolean(window.crypto?.subtle);
  } catch {
    return false;
  }
}

function SecureContextRequired({ issuer }: { issuer: string }) {
  return (
    <div className="flex min-h-screen items-center justify-center bg-background px-4 text-foreground">
      <div className="max-w-2xl rounded-lg border border-border bg-card p-6 text-card-foreground shadow-sm">
        <p className="text-sm font-medium text-destructive">Authentication setup issue</p>
        <h1 className="mt-2 text-2xl font-semibold">Keycloak login requires HTTPS or localhost</h1>
        <p className="mt-3 text-muted-foreground">
          OIDC login uses PKCE, which needs the browser WebCrypto API. Browsers only expose
          <span className="font-mono text-foreground"> crypto.subtle </span>
          on secure origins: HTTPS, localhost, or loopback addresses.
        </p>
        <div className="mt-4 space-y-2 rounded-md border border-border bg-muted p-3 text-sm">
          <p>
            <span className="font-medium">Current UI origin:</span>{' '}
            <span className="font-mono">{window.location.origin}</span>
          </p>
          <p>
            <span className="font-medium">Configured issuer:</span>{' '}
            <span className="font-mono">{issuer}</span>
          </p>
        </div>
        <p className="mt-4 text-sm text-muted-foreground">
          For remote development, forward ports and open the UI as
          <span className="font-mono text-foreground"> http://localhost:5173</span>, with Keycloak
          at
          <span className="font-mono text-foreground"> http://localhost:8081</span>. If you need to
          use a server hostname or IP address, serve both the UI and Keycloak over HTTPS.
        </p>
      </div>
    </div>
  );
}

/**
 * Clear stale OIDC auth params from URL.
 * Called when OIDC callback processing fails (e.g., after HMR page reload).
 */
function clearAuthParams(): void {
  if (hasAuthParams()) {
    console.warn('Clearing stale OIDC auth params from URL');
    window.history.replaceState({}, document.title, window.location.pathname);
  }
}

/**
 * Fetch auth config from API.
 */
async function fetchAuthConfig(signal?: AbortSignal): Promise<AuthConfig> {
  const response = await fetch(`${API_BASE}/auth/config`, { signal });
  if (!response.ok) {
    const text = await response.text().catch(() => 'Unknown error');
    throw new Error(
      `Failed to fetch auth config: ${response.status} ${response.statusText} - ${text}`,
    );
  }
  return response.json();
}

/**
 * Fetch user info from API using access token.
 */
async function fetchUserInfo(accessToken: string, signal?: AbortSignal): Promise<User> {
  const headers: Record<string, string> = {
    Authorization: `Bearer ${accessToken}`,
  };
  const orgId = getActiveOrg();
  if (orgId) {
    headers['X-Org-Id'] = orgId;
  }
  const response = await fetch(`${API_BASE}/auth/me`, {
    headers,
    signal,
  });
  if (!response.ok) {
    const text = await response.text().catch(() => 'Unknown error');
    throw new Error(
      `Failed to fetch user info: ${response.status} ${response.statusText} - ${text}`,
    );
  }
  return response.json();
}

/**
 * Inner auth provider that uses OIDC context.
 */
function AuthProviderInner({
  children,
  userManager,
  accountManagementUrl,
  keycloakManagementUrl,
  orgSwitchLanding,
  replaceLocation,
}: {
  children: ReactNode;
  /** The manager behind the OIDC context, for a sign-in the context must not see start. */
  userManager: UserManager;
  accountManagementUrl: string | null;
  keycloakManagementUrl: string | null;
  orgSwitchLanding?: OrgSwitchLanding;
  replaceLocation: ReplaceLocation;
}) {
  const oidc = useOidcAuth();
  const queryClient = useQueryClient();
  const [user, setUser] = useState<User | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [isLoadingUser, setIsLoadingUser] = useState(false);
  const [orgLinkRefused, setOrgLinkRefused] = useState<OrgLinkRefusal | null>(null);
  const dismissOrgLinkRefused = useCallback(() => setOrgLinkRefused(null), []);

  // Handle OIDC callback errors gracefully (e.g., after HMR page reload)
  // When the OIDC library encounters an error processing auth params,
  // clear the stale params so the user sees the login button instead of infinite loading
  useEffect(() => {
    if (oidc.error) {
      console.error('OIDC error:', oidc.error.message);
      clearAuthParams();
    }
  }, [oidc.error]);

  // Sync access token to API client when it changes
  useEffect(() => {
    const token = oidc.user?.access_token ?? null;
    setAccessToken(token);
    // Log token expiration time for debugging
    if (oidc.user?.expires_at) {
      const expiresAt = new Date(oidc.user.expires_at * 1000);
      console.debug(`Token expires at: ${expiresAt.toISOString()}`);
    }
  }, [oidc.user?.access_token, oidc.user?.expires_at]);

  // Handle silent renew errors - log warning but don't immediately redirect
  // User can still use the app until token actually expires
  useEffect(() => {
    const handleSilentRenewError = (error: Error) => {
      console.warn(
        'Silent renew failed (user will need to re-login when token expires):',
        error.message,
      );
      // Don't redirect immediately - let the token expire naturally
      // The API 401 handler will trigger login when needed
    };

    // Listen for silent renew errors via the OIDC events
    oidc.events.addSilentRenewError(handleSilentRenewError);
    return () => {
      oidc.events.removeSilentRenewError(handleSilentRenewError);
    };
  }, [oidc, oidc.events]);

  // Fetch user info when authenticated
  // Use ref to track if we're already fetching to avoid race conditions
  const isFetchingUserRef = useRef(false);

  useEffect(() => {
    // Skip if already fetching, already have user, or not authenticated
    if (isFetchingUserRef.current || user || !oidc.isAuthenticated || !oidc.user?.access_token) {
      return;
    }

    const abortController = new AbortController();
    const currentToken = oidc.user.access_token;

    // Reset the active-org header to *this* user's stored preference (or
    // clear it when there is none) before /auth/me. The header is a global
    // per-browser value, so without this reset a previous user on a shared
    // browser would leak their active org to the next login — sending an
    // X-Org-Id the new user isn't a member of and 403-ing every org-scoped
    // call. Clearing it lets the server resolve the caller's own org.
    const sub = oidc.user.profile?.sub;
    const preferredOrg = readOrgPreference(sub);
    setActiveOrg(preferredOrg);

    isFetchingUserRef.current = true;
    setIsLoadingUser(true);

    fetchUserInfo(currentToken, abortController.signal)
      .then(async (answer) => {
        if (abortController.signal.aborted) return;
        let firstUser = answer;
        // The stored preference can name an organization the user no longer
        // belongs to, or one that no longer exists: a removed membership, or a
        // rebuilt instance whose organizations got new ids. Sent as X-Org-Id it
        // would refuse every org-scoped call, so forget it and ask again
        // without it, letting the server resolve the user's own organization.
        // The server resolving it as the active organization is proof enough:
        // the membership list can come back empty when its own lookup fails.
        if (
          preferredOrg !== null &&
          firstUser.active_org?.id !== preferredOrg &&
          !(firstUser.orgs ?? []).some((org) => org.id === preferredOrg)
        ) {
          clearOrgPreference(sub);
          setActiveOrg(null);
          firstUser = await fetchUserInfo(currentToken, abortController.signal);
          if (abortController.signal.aborted) return;
        }
        // A link may name the organization it belongs to (`?org=`, see
        // orgLink.ts). Applied here, before any page renders, so nothing is
        // fetched under the organization the preference named and no reload
        // is needed: /auth/me is asked again with the new X-Org-Id.
        const link = resolveOrgLink(
          requestedOrg(window.location.search),
          firstUser.orgs ?? [],
          firstUser.active_org?.id,
        );
        let fetchedUser = firstUser;
        let refused: OrgLinkRefusal | null =
          link.kind === 'refused' ? { org: link.requested, reason: 'not_member' } : null;
        if (link.kind === 'switch') {
          setActiveOrg(link.org.id);
          try {
            fetchedUser = await fetchUserInfo(currentToken, abortController.signal);
          } catch (err) {
            if (abortController.signal.aborted) return;
            // The first answer still stands: stay in its organization and say
            // the linked one could not be opened, rather than fail sign-in.
            console.error('Failed to fetch user info for the linked organization:', err);
            setActiveOrg(firstUser.active_org?.id ?? null);
            refused = { org: link.org.slug, reason: 'unavailable' };
          }
          if (abortController.signal.aborted) return;
          // The API resolves the org itself; if it would not use this one,
          // say so rather than show another org's page in silence.
          if (refused === null && fetchedUser.active_org?.id !== link.org.id) {
            refused = { org: link.org.slug, reason: 'not_member' };
          }
        }
        if (refused !== null) setOrgLinkRefused(refused);
        if (link.kind !== 'none') await replaceLocation(withoutOrgLink(window.location));
        // Keep the client header and stored preference in sync with the
        // org the server actually resolved.
        if (fetchedUser.active_org) {
          setActiveOrg(fetchedUser.active_org.id);
          writeOrgPreference(sub, fetchedUser.active_org.id);
        }
        setUser(fetchedUser);
      })
      .catch((err) => {
        if (abortController.signal.aborted) return;
        console.error('Failed to fetch user info:', err);
        setError('Failed to load user information');
      })
      .finally(() => {
        isFetchingUserRef.current = false;
        if (!abortController.signal.aborted) {
          setIsLoadingUser(false);
        }
      });

    return () => {
      abortController.abort();
      isFetchingUserRef.current = false;
      setIsLoadingUser(false);
    };
    // replaceLocation is left out: the app passes one stable router callback.
  }, [oidc.isAuthenticated, oidc.user?.access_token, user]);

  // Clear user and token on logout
  useEffect(() => {
    if (!oidc.isAuthenticated) {
      setUser(null);
      setAccessToken(null);
    }
  }, [oidc.isAuthenticated]);

  // Every sign-in carries the page it started on, so the callback can return
  // there (returnTo.ts) instead of to the redirect URI, the app's root.
  const signIn = useCallback(() => oidc.signinRedirect(signInArgs(window.location)), [oidc]);

  // Handle 401 unauthorized events from API client
  const handleUnauthorized = useCallback(() => {
    console.log('Handling unauthorized event, triggering login redirect');
    // Clear local state
    setUser(null);
    setError(null);
    // Clear API client token to prevent stale token usage
    setAccessToken(null);
    // Clear OIDC session before redirect
    oidc.removeUser().finally(() => {
      // Trigger OIDC login redirect
      signIn();
    });
  }, [oidc, signIn]);

  useEffect(() => {
    window.addEventListener(AUTH_UNAUTHORIZED_EVENT, handleUnauthorized);
    return () => {
      window.removeEventListener(AUTH_UNAUTHORIZED_EVENT, handleUnauthorized);
    };
  }, [handleUnauthorized]);

  // Step-up authentication: the API client asks here when a route refuses a
  // sign-in as too old. The dialog opens the sign-in window from a click.
  const [stepUp, setStepUp] = useState<{
    challenge: StepUpChallenge;
    settle: (signedIn: boolean) => void;
  } | null>(null);

  useEffect(() => {
    setStepUpHandler(
      (challenge) =>
        new Promise<boolean>((resolve) => {
          setStepUp({ challenge, settle: resolve });
        }),
    );
    return () => setStepUpHandler(null);
  }, []);

  const signInAgain = useCallback(async () => {
    if (stepUp === null) return;
    const previousSub = oidc.user?.profile?.sub;
    const { maxAge } = stepUp.challenge;
    // The pop-up lands on the redirect URI, where the app's own sign-in
    // callback hands the result back to this window and closes it. Asked of
    // the manager, not of the OIDC context: the context reports any sign-in
    // it starts as "loading", which would unmount the page and lose the
    // action being confirmed. It still learns of the new user, from the
    // manager's events.
    const fresh = await userManager.signinPopup(
      maxAge !== null ? { max_age: maxAge } : { prompt: 'login' },
    );
    if (fresh.profile?.sub !== previousSub) {
      // Somebody else signed in. Nothing on this page belongs to them, so the
      // action is dropped and the app starts over as the new user.
      stepUp.settle(false);
      setStepUp(null);
      window.location.reload();
      return;
    }
    // Before the effect above would: the request is repeated straight away.
    setAccessToken(fresh.access_token);
    stepUp.settle(true);
    setStepUp(null);
  }, [oidc.user?.profile?.sub, stepUp, userManager]);

  const cancelStepUp = useCallback(() => {
    stepUp?.settle(false);
    setStepUp(null);
  }, [stepUp]);

  // Role checks prefer the per-org effective roles the server computed for
  // the active organization; fall back to all realm/client roles when the
  // API did not supply them (older backend) so nothing regresses.
  const hasRole = (role: string): boolean => {
    const effective = user?.effective_roles;
    if (effective && effective.length > 0) {
      return effective.includes(role);
    }
    return user?.all_roles?.includes(role) ?? false;
  };

  const hasAnyRole = (roles: string[]): boolean => {
    return roles.some((role) => hasRole(role));
  };

  const switchOrg = useCallback(
    (orgId: string) => {
      writeOrgPreference(oidc.user?.profile?.sub, orgId);
      setActiveOrg(orgId);
      // The hand-written API client has no central cache; a full reload is
      // the only guaranteed-consistent way to re-fetch under the new org.
      // A page for one resource belongs to the org being left, so it lands
      // on its list instead; replace() keeps Back from returning to it.
      const landing = orgSwitchLanding?.(window.location.pathname);
      if (landing) {
        window.location.replace(landing);
      } else {
        window.location.reload();
      }
    },
    [oidc.user?.profile?.sub, orgSwitchLanding],
  );

  const refreshGenerationRef = useRef(0);
  const refreshUser = useCallback(async () => {
    const token = oidc.user?.access_token;
    if (!token) return;
    // Guard against overlapping refreshes: only the latest call's result is
    // applied, so a slow earlier fetch can't clobber newer user/org state.
    const generation = ++refreshGenerationRef.current;
    const sub = oidc.user?.profile?.sub;
    try {
      const fetchedUser = await fetchUserInfo(token);
      if (generation !== refreshGenerationRef.current) return;
      // Keep the client header + stored preference in sync with the org the
      // server resolved, exactly as the initial auth load does.
      if (fetchedUser.active_org) {
        const previousOrg = getActiveOrg();
        setActiveOrg(fetchedUser.active_org.id);
        writeOrgPreference(sub, fetchedUser.active_org.id);
        // switchOrg() reloads the page, which discards the cache along with
        // the rest of the JS context. This path does not: it re-points
        // X-Org-Id in place, so every cached response was fetched for the
        // previous tenant and would keep being served, under its own key,
        // until it happened to refetch. Dropping the cache here covers every
        // org-scoped query at once rather than one key at a time. Capability
        // data is org-dependent too, so including it is correct.
        if (previousOrg !== null && previousOrg !== fetchedUser.active_org.id) {
          queryClient.clear();
        }
      }
      setUser(fetchedUser);
    } catch (err) {
      if (generation !== refreshGenerationRef.current) return;
      // Best-effort: the switcher just stays stale until the next reload.
      console.error('Failed to refresh user info:', err);
    }
  }, [oidc.user?.access_token, oidc.user?.profile?.sub, queryClient]);

  const value: AuthContextValue = {
    // Signed in but not yet told who the user is (the render before the
    // /auth/me effect starts) still counts as loading. Otherwise pages mount
    // in that gap and send the organization a previous user left behind.
    isLoading:
      oidc.isLoading || isLoadingUser || (oidc.isAuthenticated && user === null && error === null),
    isAuthenticated: oidc.isAuthenticated,
    user,
    accessToken: oidc.user?.access_token ?? null,
    accountManagementUrl,
    keycloakManagementUrl,
    error: error ?? oidc.error?.message ?? null,
    login: signIn,
    logout: () => {
      // The active organization is one value per browser; the next user to
      // sign in here must not start with this one's.
      setActiveOrg(null);
      return oidc.signoutRedirect();
    },
    hasRole,
    hasAnyRole,
    orgs: user?.orgs ?? [],
    activeOrg: user?.active_org ?? null,
    isPlatformAdmin: user?.is_platform_admin ?? false,
    switchOrg,
    refreshUser,
    orgLinkRefused,
    dismissOrgLinkRefused,
  };

  return (
    <AuthContext.Provider value={value}>
      {children}
      <StepUpDialog open={stepUp !== null} onSignIn={signInAgain} onCancel={cancelStepUp} />
    </AuthContext.Provider>
  );
}

/**
 * Mock auth provider for development without Keycloak.
 */
function MockAuthProvider({
  children,
  keycloakManagementUrl,
  replaceLocation,
}: {
  children: ReactNode;
  keycloakManagementUrl: string | null;
  replaceLocation: ReplaceLocation;
}) {
  const mockOrg: OrgSummary = {
    id: '00000000-0000-0000-0000-000000000001',
    slug: 'default',
    name: 'Default',
    role: 'admin',
  };

  const mockUser: User = {
    sub: 'dev-user',
    username: 'dev',
    email: 'dev@localhost',
    realm_roles: ['admin', 'editor', 'operator', 'auditor'],
    client_roles: ['admin'],
    groups: [],
    all_roles: ['admin', 'editor', 'operator', 'auditor'],
    is_service_account: false,
    service_account_client_id: null,
    orgs: [mockOrg],
    active_org: mockOrg,
    effective_roles: ['admin', 'editor', 'operator', 'approver', 'auditor', 'viewer'],
    is_platform_admin: true,
  };

  // Set mock token for API client
  useEffect(() => {
    setAccessToken('mock-token');
    return () => setAccessToken(null);
  }, []);

  // The one mock organization is all a `?org=` link can name here; anything
  // else is refused as it would be for a real user who is not a member.
  const [orgLinkRefused, setOrgLinkRefused] = useState<OrgLinkRefusal | null>(null);
  const dismissOrgLinkRefused = useCallback(() => setOrgLinkRefused(null), []);
  useEffect(() => {
    const link = resolveOrgLink(requestedOrg(window.location.search), [mockOrg], mockOrg.id);
    if (link.kind === 'refused') setOrgLinkRefused({ org: link.requested, reason: 'not_member' });
    if (link.kind !== 'none') {
      // After this effect, not inside it: the router commits the new
      // address synchronously, which React refuses mid-commit.
      void Promise.resolve().then(() => replaceLocation(withoutOrgLink(window.location)));
    }
    // Once, for the address the page loaded with.
  }, []);

  const value: AuthContextValue = {
    isLoading: false,
    isAuthenticated: true,
    user: mockUser,
    accessToken: 'mock-token',
    accountManagementUrl: null,
    keycloakManagementUrl,
    error: null,
    login: () => console.log('Mock login'),
    logout: () => console.log('Mock logout'),
    hasRole: (role) => mockUser.all_roles.includes(role),
    hasAnyRole: (roles) => roles.some((r) => mockUser.all_roles.includes(r)),
    orgs: mockUser.orgs ?? [],
    activeOrg: mockOrg,
    isPlatformAdmin: true,
    switchOrg: (orgId) => console.log('Mock switchOrg', orgId),
    refreshUser: async () => console.log('Mock refreshUser'),
    orgLinkRefused,
    dismissOrgLinkRefused,
  };

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

/**
 * Main auth provider that handles OIDC configuration.
 */
export function AuthProvider({
  children,
  orgSwitchLanding,
  replaceLocation = replaceAddressOnly,
}: {
  children: ReactNode;
  orgSwitchLanding?: OrgSwitchLanding;
  replaceLocation?: ReplaceLocation;
}) {
  const [config, setConfig] = useState<AuthConfig | null>(null);
  const [isLoadingConfig, setIsLoadingConfig] = useState(true);
  const [configError, setConfigError] = useState<string | null>(null);

  // Fetch auth config on mount with proper cleanup
  useEffect(() => {
    let isMounted = true;
    const controller = new AbortController();

    fetchAuthConfig(controller.signal)
      .then((cfg) => {
        if (isMounted) setConfig(cfg);
      })
      .catch((err) => {
        // Ignore abort errors (expected on unmount)
        if (err.name === 'AbortError') return;
        console.error('Failed to fetch auth config:', err);
        // Use generic message to avoid exposing raw server errors to users
        if (isMounted) setConfigError('Failed to load authentication configuration');
      })
      .finally(() => {
        if (isMounted) setIsLoadingConfig(false);
      });

    return () => {
      isMounted = false;
      controller.abort();
    };
  }, []);

  // Loading state
  if (isLoadingConfig) {
    return (
      <div className="flex items-center justify-center min-h-screen">
        <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-primary"></div>
      </div>
    );
  }

  // Error state
  if (configError) {
    return (
      <div className="flex items-center justify-center min-h-screen">
        <div className="text-destructive">{configError}</div>
      </div>
    );
  }

  // Auth disabled - use mock provider
  if (!config?.auth_enabled) {
    console.log('Authentication disabled, using mock provider');
    return (
      <MockAuthProvider
        keycloakManagementUrl={buildKeycloakManagementUrl(config?.issuer ?? '')}
        replaceLocation={replaceLocation}
      >
        {children}
      </MockAuthProvider>
    );
  }

  if (!hasPkceCryptoSupport()) {
    return <SecureContextRequired issuer={config.issuer} />;
  }

  return (
    <OidcAuthProvider
      config={config}
      orgSwitchLanding={orgSwitchLanding}
      replaceLocation={replaceLocation}
    >
      {children}
    </OidcAuthProvider>
  );
}

/**
 * The OIDC provider and everything that needs it, once the auth config says
 * authentication is on.
 */
function OidcAuthProvider({
  children,
  config,
  orgSwitchLanding,
  replaceLocation,
}: {
  children: ReactNode;
  config: AuthConfig;
  orgSwitchLanding?: OrgSwitchLanding;
  replaceLocation: ReplaceLocation;
}) {
  // One manager for the app's lifetime, handed to the OIDC provider and to
  // AuthProviderInner (see signInAgain there).
  // Using sessionStorage instead of localStorage for better security:
  // - Tokens are cleared when browser/tab closes
  // - Reduces XSS token exfiltration risk
  const [userManager] = useState(
    () =>
      new UserManager({
        authority: config.issuer,
        client_id: config.client_id,
        redirect_uri: window.location.origin + '/',
        post_logout_redirect_uri: window.location.origin + '/',
        scope: 'openid profile email',
        automaticSilentRenew: true,
        // The step-up sign-in window: narrow and tall like the sign-in page,
        // not the library's wide 800x640 default that hides the password box
        // under the logo. The browser shrinks it on a small screen.
        popupWindowFeatures: { width: 520, height: 760 },
        userStore: new WebStorageStateStore({ store: window.sessionStorage }),
      }),
  );

  const accountManagementUrl = buildAccountManagementUrl(config.issuer);
  const keycloakManagementUrl = buildKeycloakManagementUrl(config.issuer);

  return (
    <OidcProvider
      userManager={userManager}
      // Leave the callback URL (and its OIDC params) for the page the sign-in
      // started on. Awaited by react-oidc-context before it reports the user
      // as signed in, so the app first renders at the right address. The
      // sign-in window of a step-up comes through here too, with no user:
      // it has handed its result to the window that opened it and is closing.
      onSigninCallback={(signedIn: { state?: unknown } | undefined) =>
        returnAfterSignIn(signedIn?.state, replaceLocation, window.location.origin)
      }
    >
      <AuthProviderInner
        userManager={userManager}
        accountManagementUrl={accountManagementUrl}
        keycloakManagementUrl={keycloakManagementUrl}
        orgSwitchLanding={orgSwitchLanding}
        replaceLocation={replaceLocation}
      >
        {children}
      </AuthProviderInner>
    </OidcProvider>
  );
}
