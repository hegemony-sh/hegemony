// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * RequireAuth component for protected routes.
 *
 * Redirects to login if not authenticated.
 */

import { useEffect, useRef, useState, type ReactNode } from 'react';
import { ArrowRight, ShieldAlert } from 'lucide-react';

import { Button } from '@/components/ui/button';
import { Card, CardContent, CardDescription, CardHeader } from '@/components/ui/card';

import { useAuth } from './useAuth';

const stackedLogoSrc = '/brand/logo-stacked.png';
const stackedLogoSrcSet =
  '/brand/logo-stacked.png 1x, /brand/logo-stacked@2x.png 2x, /brand/logo-stacked@3x.png 3x';
const autoLoginRedirectStorageKey = 'hegemony.auth.auto-login-redirect-attempted';

interface RequireAuthProps {
  children: ReactNode;
  roles?: string[];
}

function claimAutomaticLoginRedirect(): boolean {
  if (typeof window === 'undefined') return true;

  try {
    if (window.sessionStorage.getItem(autoLoginRedirectStorageKey) === 'true') {
      return false;
    }
    window.sessionStorage.setItem(autoLoginRedirectStorageKey, 'true');
    return true;
  } catch {
    // Storage unavailable (private browsing, etc.); skip auto-redirect to avoid loops.
    return false;
  }
}

function clearAutomaticLoginRedirect(): void {
  if (typeof window === 'undefined') return;

  try {
    window.sessionStorage.removeItem(autoLoginRedirectStorageKey);
  } catch {
    // Ignore storage access failures; manual login remains available.
  }
}

function FullScreenAuthLayout({ children }: { children: ReactNode }) {
  return (
    <main className="min-h-screen bg-background text-foreground">
      <div className="flex min-h-screen items-center justify-center px-4 py-10">
        <div className="w-full max-w-xl">{children}</div>
      </div>
    </main>
  );
}

function AuthLoadingState() {
  return (
    <FullScreenAuthLayout>
      <div className="flex items-center justify-center">
        <div className="h-10 w-10 animate-spin rounded-full border-2 border-muted border-t-primary" />
        <span className="sr-only">Loading authentication state</span>
      </div>
    </FullScreenAuthLayout>
  );
}

function AuthenticationRequiredPanel({ onLogin }: { onLogin: () => void }) {
  const hasTriggeredLoginRef = useRef(false);
  const [showFallbackMessage, setShowFallbackMessage] = useState(false);

  useEffect(() => {
    if (hasTriggeredLoginRef.current) return;
    hasTriggeredLoginRef.current = true;

    if (!claimAutomaticLoginRedirect()) {
      setShowFallbackMessage(true);
      return;
    }

    Promise.resolve(onLogin()).catch((error: unknown) => {
      console.error('Failed to start Keycloak login redirect:', error);
      clearAutomaticLoginRedirect();
      setShowFallbackMessage(true);
    });
  }, [onLogin]);

  const handleManualLogin = () => {
    clearAutomaticLoginRedirect();
    setShowFallbackMessage(false);
    Promise.resolve(onLogin()).catch((error: unknown) => {
      console.error('Failed to start Keycloak login redirect:', error);
      setShowFallbackMessage(true);
    });
  };

  return (
    <section
      aria-labelledby="auth-required-title"
      className="flex flex-col items-center gap-8 text-center"
    >
      <img
        src={stackedLogoSrc}
        srcSet={stackedLogoSrcSet}
        width="320"
        height="251"
        alt="Hegemony.sh"
        decoding="async"
        className="h-auto w-full max-w-sm drop-shadow-2xl"
      />

      <div className="flex flex-col items-center gap-5">
        <div className="space-y-2">
          <h1 id="auth-required-title" className="text-2xl font-semibold tracking-tight">
            Redirecting to Keycloak
          </h1>
          <p className="text-sm text-muted-foreground">
            {showFallbackMessage
              ? 'Automatic redirect paused to avoid a sign-in loop. Use the button below to continue.'
              : 'Taking you to the Hegemony sign-in page. If nothing happens, use the button below.'}
          </p>
        </div>

        <Button type="button" size="lg" onClick={handleManualLogin} className="min-w-56">
          Continue to Keycloak
          <ArrowRight className="h-4 w-4" aria-hidden="true" />
        </Button>
      </div>
    </section>
  );
}

function AccessDeniedCard({ roles, userRoles }: { roles: string[]; userRoles?: string[] }) {
  return (
    <FullScreenAuthLayout>
      <Card className="border-border/80 bg-card/95 shadow-2xl backdrop-blur">
        <CardHeader className="items-center px-6 pt-8 text-center sm:px-10">
          <div className="mb-2 flex h-12 w-12 items-center justify-center rounded-full border border-border bg-muted text-destructive shadow-sm">
            <ShieldAlert className="h-5 w-5" aria-hidden="true" />
          </div>
          <h1 className="text-2xl font-semibold tracking-tight">Access Denied</h1>
          <CardDescription className="max-w-md text-base">
            You don&apos;t have permission to access this page.
          </CardDescription>
        </CardHeader>
        <CardContent className="px-6 pb-8 sm:px-10">
          <div className="space-y-2 rounded-lg border border-border bg-muted/40 p-4 text-sm text-muted-foreground">
            <p>
              <span className="font-medium text-foreground">Required role:</span>{' '}
              {roles.join(' or ')}
            </p>
            <p>
              <span className="font-medium text-foreground">Your roles:</span>{' '}
              {userRoles?.join(', ') ?? 'None'}
            </p>
          </div>
        </CardContent>
      </Card>
    </FullScreenAuthLayout>
  );
}

/**
 * Wrapper component that requires authentication.
 *
 * If user is not authenticated, shows login button.
 * If roles are specified, also checks that user has at least one of the roles.
 */
export function RequireAuth({ children, roles }: RequireAuthProps) {
  const { isLoading, isAuthenticated, user, login, hasAnyRole } = useAuth();

  useEffect(() => {
    if (isAuthenticated) {
      clearAutomaticLoginRedirect();
    }
  }, [isAuthenticated]);

  // Loading state
  if (isLoading) {
    return <AuthLoadingState />;
  }

  // Not authenticated
  if (!isAuthenticated) {
    return (
      <FullScreenAuthLayout>
        <AuthenticationRequiredPanel onLogin={login} />
      </FullScreenAuthLayout>
    );
  }

  // Role check
  if (roles && roles.length > 0 && !hasAnyRole(roles)) {
    return <AccessDeniedCard roles={roles} userRoles={user?.all_roles} />;
  }

  return <>{children}</>;
}
