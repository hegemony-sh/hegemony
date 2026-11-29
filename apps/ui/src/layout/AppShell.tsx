// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import {
  Archive,
  Bell,
  Boxes,
  Check,
  CheckSquare,
  ChevronDown,
  ChevronRight,
  ExternalLink,
  FileText,
  GitBranch,
  HardDrive,
  House,
  Key,
  Laptop,
  Layers,
  LogOut,
  MapPin,
  Menu,
  Moon,
  Network,
  Package,
  PanelLeftClose,
  PanelLeftOpen,
  Play,
  Settings,
  Sun,
  User,
  UserCog,
  Variable,
  Zap,
} from 'lucide-react';
import * as React from 'react';
import { NavLink, useLocation } from 'react-router-dom';

import { useAuth, usePermissions } from '@/auth';
import { HelpDrawer } from '@/components/help/HelpDrawer';
import { OrgSwitcher } from '@/components/OrgSwitcher';
import { VersionMenuSection } from '@/components/VersionMenuSection';
import { ResizableContent } from '@/layout/ResizableContent';
import { Button } from '@/components/ui/button';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu';
import { Separator } from '@/components/ui/separator';
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetTitle,
  SheetTrigger,
} from '@/components/ui/sheet';
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip';
import {
  extensionMenuIcon,
  extensionPageUrl,
  pageRequirement,
  useEnabledExtensions,
} from '@/lib/extensions';
import { cn } from '@/lib/utils';
import { useActiveRunsCount, usePendingApprovalsCount } from '@/lib/queries';
import { LIGHT_THEME_AVAILABLE, useThemePreference } from '@/lib/theme';
import { useLocalStorage } from '@/lib/hooks/useLocalStorage';

type NavGroup =
  | 'home'
  | 'runtime'
  | 'build'
  | 'resources'
  | 'artifacts'
  | 'inventory'
  | 'extensions'
  | 'governance';

/** Sidebar order of the groups; an extension's entries join theirs at its end. */
const navGroupOrder: NavGroup[] = [
  'home',
  'runtime',
  'build',
  'resources',
  'artifacts',
  'inventory',
  'extensions',
  'governance',
];

/** A group whose items sit behind one click-controlled trigger instead of in the flat list. */
interface NavSubmenu {
  group: NavGroup;
  label: string;
  icon: React.ReactNode;
  id: string;
}

const navSubmenus: NavSubmenu[] = [
  {
    // What runs and flows produce: managed Terraform state, the platform
    // registry's images, and the binary artifacts runs upload.
    group: 'artifacts',
    label: 'Artifacts',
    icon: <Archive className="h-5 w-5 shrink-0" />,
    id: 'app-shell-artifacts-submenu',
  },
  {
    group: 'inventory',
    label: 'Inventory',
    icon: <Network className="h-5 w-5 shrink-0" />,
    id: 'app-shell-inventory-submenu',
  },
];

interface NavItem {
  to: string;
  label: string;
  icon: React.ReactNode;
  countKey?: 'runs' | 'approvals'; // Key for dynamic count
  requiresRole?: string; // Role required to see this item
  // Shown only once /auth/capabilities says the caller may call this route.
  requires?: { method: string; path: string };
  platformAdminOnly?: boolean; // Shown to platform admins only (platform-scoped admin routes)
  end?: boolean;
  activePrefixes?: string[];
  group: NavGroup; // Group for separator logic
}

function matchesNavPath(pathname: string, path: string) {
  return pathname === path || pathname.startsWith(`${path}/`);
}

function isNavItemActive(item: NavItem, pathname: string) {
  const matchesTarget = item.end ? pathname === item.to : matchesNavPath(pathname, item.to);
  const matchesActivePrefix = item.activePrefixes?.some((prefix) =>
    matchesNavPath(pathname, prefix),
  );

  return matchesTarget || matchesActivePrefix === true;
}

const navItems: NavItem[] = [
  {
    to: '/home',
    label: 'Home',
    icon: <House className="h-5 w-5 shrink-0" />,
    group: 'home',
  },
  {
    to: '/runs',
    label: 'Runs',
    icon: <Play className="h-5 w-5 shrink-0" />,
    countKey: 'runs',
    group: 'runtime',
  },
  {
    to: '/approvals',
    label: 'Approvals',
    icon: <CheckSquare className="h-5 w-5 shrink-0" />,
    countKey: 'approvals',
    group: 'runtime',
  },
  {
    to: '/flows',
    label: 'Flows',
    icon: <FileText className="h-5 w-5 shrink-0" />,
    group: 'build',
  },
  {
    to: '/triggers',
    label: 'Triggers',
    icon: <Zap className="h-5 w-5 shrink-0" />,
    activePrefixes: ['/schedules', '/webhooks'],
    group: 'build',
  },
  {
    to: '/notifications',
    label: 'Notifications',
    icon: <Bell className="h-5 w-5 shrink-0" />,
    group: 'build',
  },
  {
    to: '/secrets',
    label: 'Secrets',
    icon: <Key className="h-5 w-5 shrink-0" />,
    group: 'resources',
  },
  {
    to: '/variables',
    label: 'Variables',
    icon: <Variable className="h-5 w-5 shrink-0" />,
    group: 'resources',
  },
  {
    to: '/file-repositories',
    label: 'File Repositories',
    icon: <HardDrive className="h-5 w-5 shrink-0" />,
    group: 'resources',
  },
  {
    to: '/git-repositories',
    label: 'Git Repositories',
    icon: <GitBranch className="h-5 w-5 shrink-0" />,
    // Linking flows to repositories is flow building, so the entry follows
    // the right to add one (editor by default) rather than a role name.
    requires: { method: 'POST', path: '/git-repositories' },
    group: 'resources',
  },
  {
    to: '/tf-states',
    label: 'Terraform States',
    icon: <Layers className="h-5 w-5 shrink-0" />,
    group: 'artifacts',
  },
  {
    // Platform-scoped: every run's uploads across organizations, so the
    // route's admin policy means the realm role, not an organization's.
    to: '/binary-artifacts',
    label: 'Binary Artifacts',
    icon: <Package className="h-5 w-5 shrink-0" />,
    platformAdminOnly: true,
    group: 'artifacts',
  },
  {
    to: '/sites',
    label: 'Sites',
    icon: <MapPin className="h-5 w-5 shrink-0" />,
    group: 'inventory',
  },
  {
    to: '/devices',
    label: 'Devices',
    icon: <Laptop className="h-5 w-5 shrink-0" />,
    group: 'inventory',
  },
  {
    to: '/inventory',
    label: 'Objects',
    icon: <Boxes className="h-5 w-5 shrink-0" />,
    group: 'inventory',
  },
  {
    // Open to every role: the hub itself shows only the pages the caller may
    // open in the active organization (capability-driven, not role-driven).
    to: '/settings',
    label: 'Settings',
    icon: <Settings className="h-5 w-5 shrink-0" />,
    group: 'governance',
  },
];

interface AppShellProps {
  children: React.ReactNode;
}

const collapsedMenuIconLightSrc = '/brand/collapsed-menu-icon-light.png';
const collapsedMenuIconLightSrcSet =
  '/brand/collapsed-menu-icon-light.png 1x, /brand/collapsed-menu-icon-light@2x.png 2x, /brand/collapsed-menu-icon-light@3x.png 3x';
const collapsedMenuIconDarkSrc = '/brand/collapsed-menu-icon-dark.png';
const collapsedMenuIconDarkSrcSet =
  '/brand/collapsed-menu-icon-dark.png 1x, /brand/collapsed-menu-icon-dark@2x.png 2x, /brand/collapsed-menu-icon-dark@3x.png 3x';
const backgroundLogoSrc = '/brand/background-logo.png';
const sidebarHideWidthPx = 768;
const sidebarAutoCollapseWidthPx = 1024;
const sidebarUnmeasuredMinHeightPx = 0;
const sidebarHeightBufferPx = 4;
const topBarBrandIconMinWidthPx = 360;

interface SidebarMinHeights {
  expanded: number;
  collapsed: number;
}

function getViewportSize() {
  if (typeof window === 'undefined') {
    return {
      width: sidebarAutoCollapseWidthPx,
      height: sidebarUnmeasuredMinHeightPx,
    };
  }

  return { width: window.innerWidth, height: window.innerHeight };
}

function useViewportSize() {
  const [viewportSize, setViewportSize] = React.useState(getViewportSize);

  React.useEffect(() => {
    const updateViewportSize = () => {
      setViewportSize(getViewportSize());
    };

    updateViewportSize();
    window.addEventListener('resize', updateViewportSize);

    return () => {
      window.removeEventListener('resize', updateViewportSize);
    };
  }, []);

  return viewportSize;
}

interface BrandIconProps {
  src: string;
  srcSet: string;
  size: number;
  className: string;
}

function BrandIcon({ src, srcSet, size, className }: BrandIconProps) {
  return (
    <img
      src={src}
      srcSet={srcSet}
      width={size}
      height={size}
      alt=""
      aria-hidden="true"
      decoding="async"
      className={className}
    />
  );
}

interface BrandWordmarkProps {
  compact?: boolean;
}

function BrandWordmark({ compact = false }: BrandWordmarkProps) {
  return (
    <span
      className={cn(
        'inline-flex max-w-full items-baseline whitespace-nowrap font-black leading-none',
        compact ? 'text-lg tracking-[0.045em]' : 'text-[1.35rem] tracking-[0.05em]',
      )}
    >
      <span className="brand-wordmark-main">HEGEMONY</span>
      <span
        className={cn(
          'brand-wordmark-suffix ml-1 font-black tracking-normal',
          compact ? 'text-sm' : 'text-[0.95rem]',
        )}
      >
        .sh
      </span>
    </span>
  );
}

export function AppShell({ children }: AppShellProps) {
  const { user, logout, hasRole, accountManagementUrl, orgs, isPlatformAdmin } = useAuth();
  const showOrgSwitcher = orgs.length > 1;
  const location = useLocation();
  const { theme, setTheme } = useThemePreference(user);

  const [isCollapsed, setIsCollapsed] = useLocalStorage('nav-collapsed', false);
  const [isMobileOpen, setIsMobileOpen] = React.useState(false);
  const [openSubmenus, setOpenSubmenus] = React.useState<Partial<Record<NavGroup, boolean>>>({});
  const userMenuTriggerRef = React.useRef<HTMLButtonElement>(null);
  const userMenuPointerCloseRef = React.useRef(false);
  const sidebarNavRef = React.useRef<HTMLElement>(null);
  const sidebarNavContentRef = React.useRef<HTMLDivElement>(null);
  const [sidebarMinHeights, setSidebarMinHeights] = React.useState<SidebarMinHeights>({
    expanded: sidebarUnmeasuredMinHeightPx,
    collapsed: sidebarUnmeasuredMinHeightPx,
  });
  const viewportSize = useViewportSize();
  const isDarkTheme = theme === 'dark';
  const collapsedMenuIconSrc = isDarkTheme ? collapsedMenuIconDarkSrc : collapsedMenuIconLightSrc;
  const collapsedMenuIconSrcSet = isDarkTheme
    ? collapsedMenuIconDarkSrcSet
    : collapsedMenuIconLightSrcSet;
  const shouldHideSidebarForWidth = viewportSize.width < sidebarHideWidthPx;
  const shouldAutoCollapseForWidth =
    !shouldHideSidebarForWidth && viewportSize.width < sidebarAutoCollapseWidthPx;
  const shouldAutoCollapseForHeight =
    !shouldHideSidebarForWidth &&
    !isCollapsed &&
    !shouldAutoCollapseForWidth &&
    sidebarMinHeights.expanded > sidebarUnmeasuredMinHeightPx &&
    viewportSize.height <= sidebarMinHeights.expanded;
  const isAutoCollapsed = shouldAutoCollapseForWidth || shouldAutoCollapseForHeight;
  const isEffectiveCollapsed = isCollapsed || isAutoCollapsed;
  const shouldHideSidebarForHeight =
    !shouldHideSidebarForWidth &&
    isEffectiveCollapsed &&
    sidebarMinHeights.collapsed > sidebarUnmeasuredMinHeightPx &&
    viewportSize.height <= sidebarMinHeights.collapsed;
  const isSidebarHidden = shouldHideSidebarForWidth || shouldHideSidebarForHeight;
  const showTopBarBrandIcon = viewportSize.width >= topBarBrandIconMinWidthPx;

  // Close mobile drawer on route change
  React.useEffect(() => {
    setIsMobileOpen(false);
  }, [location.pathname]);

  const activeRunsCount = useActiveRunsCount();
  const { data: pendingApprovalsCount } = usePendingApprovalsCount();

  const counts = {
    runs: activeRunsCount,
    approvals: pendingApprovalsCount ?? 0,
  };

  const { data: enabledExtensions } = useEnabledExtensions();
  const permissions = usePermissions();
  // An enabled extension's menu entries, minus those whose page the caller may
  // not load. They wait for the capabilities, so an entry does not show and
  // then vanish, and stay out when the capabilities fail to load: can() fails
  // open, which would list entries the caller is normally refused.
  const extensionNavItems: NavItem[] =
    permissions.isLoading || permissions.isError
      ? []
      : (enabledExtensions ?? []).flatMap((extension) =>
          extension.menu.flatMap((entry): NavItem[] => {
            const page = extension.pages.find((candidate) => candidate.id === entry.page);
            const requirement = page ? pageRequirement(page) : null;
            if (!requirement || !permissions.can(requirement.method, requirement.path)) {
              return [];
            }
            return [
              {
                to: extensionPageUrl(extension.id, entry.page),
                label: entry.label,
                icon: extensionMenuIcon(entry.icon),
                group: entry.group,
                // With one entry, every page of the extension (a row's detail
                // page, a form) keeps it highlighted.
                activePrefixes: extension.menu.length === 1 ? [`/x/${extension.id}`] : undefined,
              },
            ];
          }),
        );
  // Array.sort is stable: the platform's entries keep their order, and an
  // extension's entries land at the end of their group.
  const visibleNavItems = [...navItems, ...extensionNavItems]
    .filter(
      (item) =>
        (!item.requiresRole || hasRole(item.requiresRole)) &&
        // Like the extension entries: wait for the capabilities, and stay out
        // when they fail to load (can() fails open).
        (!item.requires ||
          (!permissions.isLoading &&
            !permissions.isError &&
            permissions.can(item.requires.method, item.requires.path))) &&
        (!item.platformAdminOnly || isPlatformAdmin),
    )
    .sort((a, b) => navGroupOrder.indexOf(a.group) - navGroupOrder.indexOf(b.group));
  // Three fixed entries: Sites, Devices, Objects. The menu deliberately does NOT grow an
  // entry per object type -- a plugin registers every type it *can* serve (the NetBox one
  // declares every family NetBox models), so that shape turned the menu into a list of
  // mostly empty pages that changed length as syncs ran. Which type you are looking at is
  // chosen on the Objects page itself, and every /inventory/<type> URL still works.
  const submenuItems = (group: NavGroup): NavItem[] =>
    visibleNavItems.filter((item) => item.group === group);
  const isSubmenuActive = (group: NavGroup) =>
    submenuItems(group).some((item) => isNavItemActive(item, location.pathname));
  // A submenu opens on its own when one of its pages is the current one, and
  // stays as the user left it otherwise. One is open at a time, and nested
  // rows are compact, so the sidebar's height stays bounded: when the nav
  // does not fit the viewport the shell collapses and then hides it, and a
  // deep link into a submenu's page must not cost the sidebar on a 720px
  // display.
  const activeSubmenuKey = navSubmenus
    .map((menu) => menu.group)
    .filter((group) => isSubmenuActive(group))
    .join(',');

  React.useEffect(() => {
    if (!activeSubmenuKey) {
      return;
    }
    const [group] = activeSubmenuKey.split(',') as NavGroup[];
    setOpenSubmenus({ [group]: true });
  }, [activeSubmenuKey]);
  const openSubmenuKey = navSubmenus
    .filter((menu) => openSubmenus[menu.group])
    .map((menu) => `${menu.group}:${submenuItems(menu.group).length}`)
    .join(',');

  React.useLayoutEffect(() => {
    if (shouldHideSidebarForWidth) {
      return;
    }

    const sidebarNav = sidebarNavRef.current;
    const sidebarNavContent = sidebarNavContentRef.current;
    if (!sidebarNav || !sidebarNavContent || sidebarNav.clientHeight === 0) {
      return;
    }

    const navStyle = window.getComputedStyle(sidebarNav);
    const navPaddingY =
      Number.parseFloat(navStyle.paddingTop) + Number.parseFloat(navStyle.paddingBottom);
    const navContentChildren = Array.from(sidebarNavContent.children);
    const childRects = navContentChildren.map((child) => child.getBoundingClientRect());
    const childContentHeight =
      childRects.length > 0
        ? Math.max(...childRects.map((rect) => rect.bottom)) -
          Math.min(...childRects.map((rect) => rect.top))
        : 0;
    const navContentHeight = Math.max(sidebarNavContent.scrollHeight, childContentHeight);

    const measuredMinHeight = Math.ceil(
      viewportSize.height -
        sidebarNav.clientHeight +
        navContentHeight +
        navPaddingY +
        sidebarHeightBufferPx,
    );

    const measuredMode = isEffectiveCollapsed ? 'collapsed' : 'expanded';
    setSidebarMinHeights((currentMinHeights) =>
      Math.abs(currentMinHeights[measuredMode] - measuredMinHeight) > 1
        ? { ...currentMinHeights, [measuredMode]: measuredMinHeight }
        : currentMinHeights,
    );
  }, [
    isEffectiveCollapsed,
    shouldHideSidebarForWidth,
    openSubmenuKey,
    viewportSize.height,
    visibleNavItems.length,
  ]);

  const renderNavLink = (item: NavItem, collapsed: boolean, nested = false) => {
    const count = item.countKey ? counts[item.countKey] : 0;
    const isItemActive = isNavItemActive(item, location.pathname);

    const NavLinkContent = (
      <NavLink
        to={item.to}
        end={item.end}
        aria-current={isItemActive ? 'page' : undefined}
        className={cn(
          'flex items-center rounded-md text-sm font-medium transition-colors overflow-hidden whitespace-nowrap',
          collapsed
            ? cn('justify-center px-2', nested ? 'py-0.5' : 'py-1.5')
            : cn('gap-3 pr-4', nested ? 'ml-3 pl-3 py-0.5' : 'pl-4 py-1.5'),
          isItemActive
            ? 'bg-accent text-accent-foreground'
            : 'text-muted-foreground hover:bg-muted hover:text-foreground',
        )}
      >
        {item.icon}
        {!collapsed && <span className="flex-1">{item.label}</span>}
        {!collapsed && item.countKey && count > 0 && (
          <span className="nav-count-badge rounded bg-primary/20 px-1.5 py-0.5 text-xs font-medium text-primary">
            {count}
          </span>
        )}
        {collapsed && item.countKey && count > 0 && (
          <span className="absolute right-1 top-1 flex h-3 w-3 items-center justify-center rounded-full bg-primary text-[8px] text-primary-foreground">
            {count}
          </span>
        )}
      </NavLink>
    );

    return collapsed ? (
      <Tooltip delayDuration={0}>
        <TooltipTrigger asChild>
          <div className="relative">{NavLinkContent}</div>
        </TooltipTrigger>
        <TooltipContent side="right" className="flex items-center gap-4">
          {item.label}
          {item.countKey && count > 0 && (
            <span className="ml-auto text-muted-foreground">({count})</span>
          )}
        </TooltipContent>
      </Tooltip>
    ) : (
      NavLinkContent
    );
  };

  const renderSubmenu = (menu: NavSubmenu, collapsed: boolean, showSeparator: boolean) => {
    const isOpen = openSubmenus[menu.group] === true;
    const isActive = isSubmenuActive(menu.group);
    const Trigger = (
      <button
        type="button"
        aria-label={menu.label}
        aria-expanded={isOpen}
        aria-controls={menu.id}
        onClick={() =>
          setOpenSubmenus((current) => (current[menu.group] ? {} : { [menu.group]: true }))
        }
        className={cn(
          'flex w-full items-center rounded-md text-sm font-medium transition-colors overflow-hidden whitespace-nowrap',
          collapsed ? 'justify-center px-2 py-1.5' : 'gap-3 px-4 py-1.5',
          isActive
            ? 'bg-accent text-accent-foreground'
            : 'text-muted-foreground hover:bg-muted hover:text-foreground',
        )}
      >
        {menu.icon}
        {!collapsed && <span className="flex-1 text-left">{menu.label}</span>}
        {!collapsed &&
          (isOpen ? (
            <ChevronDown className="h-4 w-4 shrink-0" />
          ) : (
            <ChevronRight className="h-4 w-4 shrink-0" />
          ))}
      </button>
    );

    return (
      <React.Fragment key={`${menu.group}-menu`}>
        {showSeparator && <Separator className="my-0.5" />}
        <div>
          {collapsed ? (
            <Tooltip delayDuration={0}>
              <TooltipTrigger asChild>
                <div className="relative">{Trigger}</div>
              </TooltipTrigger>
              <TooltipContent side="right">{menu.label}</TooltipContent>
            </Tooltip>
          ) : (
            Trigger
          )}
          {isOpen && (
            <div id={menu.id} role="group" aria-label={menu.label} className="mt-0.5 space-y-0.5">
              {submenuItems(menu.group).map((item) => (
                <React.Fragment key={item.to}>
                  {renderNavLink(item, collapsed, true)}
                </React.Fragment>
              ))}
            </div>
          )}
        </div>
      </React.Fragment>
    );
  };

  const renderNavItems = (collapsed: boolean) => {
    return visibleNavItems.map((item, index) => {
      const submenu = navSubmenus.find((menu) => menu.group === item.group);
      if (submenu) {
        const firstIndex = visibleNavItems.findIndex((candidate) => candidate.group === item.group);

        if (index !== firstIndex) {
          return null;
        }

        const prevItem = index > 0 ? visibleNavItems[index - 1] : null;
        const showSeparator = prevItem && prevItem.group !== item.group;
        return renderSubmenu(submenu, collapsed, showSeparator === true);
      }

      const prevItem = index > 0 ? visibleNavItems[index - 1] : null;
      const showSeparator = prevItem && prevItem.group !== item.group;

      return (
        <React.Fragment key={item.to}>
          {showSeparator && <Separator className="my-0.5" />}
          {renderNavLink(item, collapsed)}
        </React.Fragment>
      );
    });
  };

  const renderUserInfo = (
    collapsed: boolean,
    showCollapseControl = true,
    collapseControlDisabled = false,
  ) => (
    // Same vertical padding in both modes — keeps the footer height stable
    // during the sidebar collapse/expand animation (matches the org switcher).
    <div className={cn('py-2', collapsed ? 'px-1' : 'px-2')}>
      <div className={cn('flex items-center', collapsed ? 'justify-center gap-0' : 'gap-2')}>
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button
              ref={userMenuTriggerRef}
              variant="ghost"
              size={collapsed ? 'icon' : 'sm'}
              onPointerDown={() => {
                userMenuPointerCloseRef.current = true;
              }}
              onKeyDown={() => {
                userMenuPointerCloseRef.current = false;
              }}
              className={cn(
                'text-muted-foreground hover:text-foreground',
                collapsed ? 'h-8 w-7 px-0' : 'min-w-0 flex-1 justify-start gap-3 px-4',
              )}
            >
              <User className="h-5 w-5 shrink-0" />
              {!collapsed && (
                <span className="truncate flex-1 text-left">{user?.username ?? 'Unknown'}</span>
              )}
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent
            side={collapsed ? 'right' : 'top'}
            align={collapsed ? 'center' : 'start'}
            sideOffset={8}
            className="w-56"
            onPointerDownCapture={() => {
              userMenuPointerCloseRef.current = true;
            }}
            onInteractOutside={() => {
              userMenuPointerCloseRef.current = true;
            }}
            onCloseAutoFocus={(event) => {
              if (!userMenuPointerCloseRef.current) {
                return;
              }
              event.preventDefault();
              userMenuTriggerRef.current?.blur();
              userMenuPointerCloseRef.current = false;
            }}
          >
            {accountManagementUrl && (
              <>
                <DropdownMenuItem asChild className="cursor-pointer whitespace-nowrap">
                  <a href={accountManagementUrl} target="_blank" rel="noreferrer">
                    <UserCog className="mr-2 h-4 w-4" />
                    <span className="flex-1">Manage account</span>
                    <ExternalLink className="ml-2 h-3.5 w-3.5 text-muted-foreground" />
                  </a>
                </DropdownMenuItem>
                <DropdownMenuSeparator />
              </>
            )}
            {LIGHT_THEME_AVAILABLE && (
              <>
                <DropdownMenuItem
                  onClick={() => setTheme('light')}
                  className={cn(
                    'cursor-pointer',
                    theme === 'light' && 'bg-accent text-accent-foreground',
                  )}
                >
                  <Sun className="mr-2 h-4 w-4" />
                  <span className="flex-1">Light Theme</span>
                  {theme === 'light' && <Check className="ml-2 h-4 w-4" />}
                </DropdownMenuItem>
                <DropdownMenuItem
                  onClick={() => setTheme('dark')}
                  className={cn(
                    'cursor-pointer',
                    theme === 'dark' && 'bg-accent text-accent-foreground',
                  )}
                >
                  <Moon className="mr-2 h-4 w-4" />
                  <span className="flex-1">Dark Theme</span>
                  {theme === 'dark' && <Check className="ml-2 h-4 w-4" />}
                </DropdownMenuItem>
                <DropdownMenuSeparator />
              </>
            )}
            <DropdownMenuItem onClick={logout} className="cursor-pointer text-destructive">
              <LogOut className="mr-2 h-4 w-4" />
              Sign out
            </DropdownMenuItem>
            <DropdownMenuSeparator />
            <VersionMenuSection />
          </DropdownMenuContent>
        </DropdownMenu>
        {showCollapseControl && (
          <Button
            variant="ghost"
            size="icon"
            className={cn(
              'h-8 shrink-0 text-muted-foreground hover:text-foreground',
              collapsed ? 'w-7' : 'w-8',
            )}
            aria-label={
              collapseControlDisabled
                ? 'Sidebar collapsed automatically'
                : collapsed
                  ? 'Expand sidebar'
                  : 'Collapse sidebar'
            }
            disabled={collapseControlDisabled}
            onClick={() => {
              if (!collapseControlDisabled) {
                setIsCollapsed((current) => !current);
              }
            }}
          >
            {collapsed ? (
              <PanelLeftOpen className="h-5 w-5 shrink-0" />
            ) : (
              <PanelLeftClose className="h-5 w-5 shrink-0" />
            )}
          </Button>
        )}
      </div>
    </div>
  );

  return (
    <div className="flex min-h-screen bg-grid">
      {/* Desktop Sidebar */}
      <aside
        className={cn(
          'sticky top-0 h-screen flex-col border-r border-border bg-card/95 backdrop-blur-sm transition-[width] duration-300',
          isSidebarHidden ? 'hidden' : 'flex',
          isEffectiveCollapsed ? 'w-16' : 'w-56',
        )}
      >
        <>
          <div
            className={cn(
              'flex items-center justify-center',
              isEffectiveCollapsed ? 'h-16 px-1' : 'h-16 px-4',
            )}
          >
            <NavLink
              to="/home"
              aria-label="Hegemony home"
              className={cn(
                'flex min-w-0 items-center text-foreground hover:opacity-90',
                !isEffectiveCollapsed && 'gap-2',
              )}
            >
              {isEffectiveCollapsed ? (
                <BrandIcon
                  src={collapsedMenuIconSrc}
                  srcSet={collapsedMenuIconSrcSet}
                  size={40}
                  className="h-10 w-10 shrink-0 object-contain"
                />
              ) : (
                <>
                  <BrandIcon
                    src={collapsedMenuIconSrc}
                    srcSet={collapsedMenuIconSrcSet}
                    size={40}
                    className="h-10 w-10 shrink-0 object-contain"
                  />
                  <BrandWordmark compact />
                </>
              )}
            </NavLink>
          </div>

          <Separator />
        </>

        {showOrgSwitcher && (
          <>
            {/* Vertical padding must match between modes: a height difference here
                shifts everything below mid collapse/expand animation. */}
            <div className={cn('py-2', isEffectiveCollapsed ? 'flex justify-center px-1' : 'px-2')}>
              {/* Open beside the sidebar, not down over its nav links. The
                  offset clears the space between the trigger and the sidebar
                  edge (px-2 expanded; ~12px either side of the centred 40px
                  trigger collapsed) plus an 8px gap. */}
              <OrgSwitcher
                collapsed={isEffectiveCollapsed}
                menuSide="right"
                menuSideOffset={isEffectiveCollapsed ? 20 : 16}
              />
            </div>
            <Separator />
          </>
        )}

        <nav ref={sidebarNavRef} className="flex-1 overflow-y-auto p-2">
          <div ref={sidebarNavContentRef}>{renderNavItems(isEffectiveCollapsed)}</div>
        </nav>

        <Separator />
        {/* Same vertical padding as the org switcher row for animation stability. */}
        <div className={cn('py-2', isEffectiveCollapsed ? 'flex justify-center px-1' : 'px-2')}>
          <HelpDrawer collapsed={isEffectiveCollapsed} />
        </div>
        <Separator />
        {renderUserInfo(isEffectiveCollapsed, true, isAutoCollapsed)}
      </aside>

      {/* Main Content Area */}
      <div className="flex flex-1 flex-col overflow-hidden">
        {/* Responsive Header */}
        <header
          className={cn(
            'sticky top-0 z-30 h-14 items-center gap-4 border-b border-border bg-card/95 px-4 backdrop-blur-sm',
            isSidebarHidden ? 'flex' : 'hidden',
          )}
        >
          <Sheet open={isMobileOpen} onOpenChange={setIsMobileOpen}>
            <SheetTrigger asChild>
              <Button variant="ghost" size="icon" className="shrink-0 -ml-2">
                <Menu className="h-5 w-5 shrink-0" />
                <span className="sr-only">Toggle navigation menu</span>
              </Button>
            </SheetTrigger>
            <SheetContent side="left" className="w-64 p-0">
              <SheetTitle className="sr-only">Navigation Menu</SheetTitle>
              <SheetDescription className="sr-only">Access site sections</SheetDescription>
              <div className="flex h-full flex-col">
                <div className="flex h-16 items-center gap-2 px-4">
                  <BrandIcon
                    src={collapsedMenuIconSrc}
                    srcSet={collapsedMenuIconSrcSet}
                    size={40}
                    className="h-10 w-10 shrink-0 object-contain"
                  />
                  <BrandWordmark compact />
                </div>
                <Separator />
                {showOrgSwitcher && (
                  <>
                    <div className="p-2">
                      <OrgSwitcher />
                    </div>
                    <Separator />
                  </>
                )}
                <nav className="flex-1 overflow-y-auto p-2">{renderNavItems(false)}</nav>
                <Separator />
                {renderUserInfo(false, false)}
              </div>
            </SheetContent>
          </Sheet>
          <div className="flex min-w-0 flex-1 items-center gap-2">
            {showTopBarBrandIcon && (
              <BrandIcon
                src={collapsedMenuIconSrc}
                srcSet={collapsedMenuIconSrcSet}
                size={40}
                className="h-10 w-10 shrink-0 object-contain"
              />
            )}
            <BrandWordmark compact />
          </div>
          <HelpDrawer collapsed />
        </header>

        {/* Main Content */}
        <main className="relative isolate flex-1 overflow-hidden">
          <img
            src={backgroundLogoSrc}
            width={1254}
            height={1254}
            alt=""
            aria-hidden="true"
            decoding="async"
            className={cn(
              'pointer-events-none absolute bottom-[-7rem] left-1/2 z-0 hidden w-[min(34rem,58vw)] -translate-x-1/2 select-none opacity-20 blur-[1px] saturate-150',
              'dark:opacity-25 md:block',
            )}
          />
          <div className="main-content relative z-10 h-full overflow-auto">
            <ResizableContent>{children}</ResizableContent>
          </div>
        </main>
      </div>
    </div>
  );
}
