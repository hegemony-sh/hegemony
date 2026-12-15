// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * DeviceForm Page - Create/Edit/Duplicate devices
 */
import {
  DeviceAttributeEditor,
  attributeDrafts,
  parseAttributes,
  type AttributeDraft,
} from "@/components/inventory/DeviceAttributeEditor";
import { useEffect, useMemo, useRef, useState } from "react";
import { useParams, useNavigate, useLocation } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  getDevice,
  createDevice,
  updateDevice,
  listSites,
  getInstalledPlugins,
} from "../api/client";
import type { DeviceAccessConfig, DeviceCreate, Site } from "../api/contract";
import { apiDefaults } from "../api/contract";
import { EmptyState } from "@/components/EmptyState";
import { FieldHelpLink } from "@/components/help/FieldHelpLink";
import { UnsavedChangesDialog } from "@/components/UnsavedChangesDialog";
import { PageHeader } from "../layout/PageHeader";
import { useFormDirtyState } from "@/hooks/useFormDirtyState";
import { useUnsavedChangesBypass } from "@/hooks/useUnsavedChangesBypass";
import {
  TagChipInput,
  tagsToChips,
  chipsToTags,
} from "@/components/TagChipInput";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Checkbox } from "@/components/ui/checkbox";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { VariablePicker } from "@/components/flow/VariablePicker";
import { insertAtCursor } from "@/lib/insertAtCursor";
import { isExternalSource } from "@/lib/inventory-source";
import { effectiveTags } from "@/lib/effective-tags";
import { clampDisplayName } from "@/lib/validation";

// Sentinel value for "no selection" in Select components
const NONE_VALUE = "__none__";

// Build full path for a site
function getSitePath(siteId: string, sites: Site[]): string {
  const siteMap = new Map(sites.map((s) => [s.id, s]));
  const path: string[] = [];
  let current = siteMap.get(siteId);
  while (current) {
    path.unshift(current.name);
    current = current.parent_id ? siteMap.get(current.parent_id) : undefined;
  }
  return path.join(" / ");
}

// Get sites sorted by path for display in dropdowns
function getSiteOptions(sites: Site[]): { id: string; path: string }[] {
  return sites
    .map((s) => ({ id: s.id, path: getSitePath(s.id, sites) }))
    .sort((a, b) => a.path.localeCompare(b.path));
}

function scopedRef(
  config: DeviceAccessConfig | undefined,
  scope: string,
  field: string,
): string {
  const scoped = config?.[scope];
  if (!scoped || typeof scoped !== "object" || Array.isArray(scoped)) return "";
  const value = (scoped as Record<string, unknown>)[field];
  return typeof value === "string" ? value : "";
}

function scopedNumber(
  config: DeviceAccessConfig | undefined,
  scope: string,
  field: string,
): string {
  const scoped = config?.[scope];
  if (!scoped || typeof scoped !== "object" || Array.isArray(scoped)) return "";
  const value = (scoped as Record<string, unknown>)[field];
  return typeof value === "number" && Number.isFinite(value)
    ? String(value)
    : "";
}

function scopedFlag(
  config: DeviceAccessConfig | undefined,
  scope: string,
  field: string,
): boolean {
  const scoped = config?.[scope];
  if (!scoped || typeof scoped !== "object" || Array.isArray(scoped))
    return false;
  return (scoped as Record<string, unknown>)[field] === true;
}

function scopedFlagOr(
  config: DeviceAccessConfig | undefined,
  scope: string,
  field: string,
  fallback: boolean,
): boolean {
  const scoped = config?.[scope];
  if (!scoped || typeof scoped !== "object" || Array.isArray(scoped))
    return fallback;
  const value = (scoped as Record<string, unknown>)[field];
  return typeof value === "boolean" ? value : fallback;
}

function hasScope(
  config: DeviceAccessConfig | undefined,
  scope: string,
): boolean {
  const scoped = config?.[scope];
  return !!scoped && typeof scoped === "object" && !Array.isArray(scoped);
}

function buildAccessConfig(
  values: {
    sshUsernameRef: string;
    sshPasswordRef: string;
    enablePasswordRef: string;
    sshPrivateKeyRef: string;
    sshTransport: string;
    sshAllowLegacy: boolean;
    jumpAllowLegacy: boolean;
    jumpHost: string;
    jumpPort: string;
    jumpUsernameRef: string;
    jumpPasswordRef: string;
    jumpPrivateKeyRef: string;
    winrmEnabled: boolean;
    winrmUsernameRef: string;
    winrmPasswordRef: string;
    winrmPort: string;
    winrmHttps: boolean;
    winrmVerifyTls: boolean;
    winrmCaCertRef: string;
  },
  existing?: DeviceAccessConfig,
): DeviceAccessConfig {
  // Start from the device's existing config so keys this form doesn't manage
  // (transport-specific extras, a winrm auth method) survive a save.
  const accessConfig: DeviceAccessConfig = existing
    ? (JSON.parse(JSON.stringify(existing)) as DeviceAccessConfig)
    : {};

  const scope = (name: string): Record<string, unknown> => {
    const current = accessConfig[name];
    if (current && typeof current === "object" && !Array.isArray(current)) {
      return current as Record<string, unknown>;
    }
    const fresh: Record<string, unknown> = {};
    accessConfig[name] = fresh;
    return fresh;
  };
  const setOrDelete = (
    scoped: Record<string, unknown>,
    key: string,
    value: string,
  ) => {
    if (value.trim()) scoped[key] = value.trim();
    else delete scoped[key];
  };

  const ssh = scope("ssh");
  setOrDelete(ssh, "username_ref", values.sshUsernameRef);
  setOrDelete(ssh, "password_ref", values.sshPasswordRef);
  setOrDelete(ssh, "private_key_ref", values.sshPrivateKeyRef);
  setOrDelete(
    ssh,
    "transport",
    values.sshTransport === NONE_VALUE ? "" : values.sshTransport,
  );
  // Legacy SSH opt-in: stored only when on, so an untouched device stays as it was.
  if (values.sshAllowLegacy) ssh.allow_legacy_ssh = true;
  else delete ssh.allow_legacy_ssh;
  setOrDelete(scope("enable"), "password_ref", values.enablePasswordRef);

  // Bastion hop: without a host the block is meaningless (the worker rejects
  // it), so clearing the host drops the whole scope on save.
  if (values.jumpHost.trim()) {
    const jump = scope("jump_host");
    setOrDelete(jump, "host", values.jumpHost);
    setOrDelete(jump, "username_ref", values.jumpUsernameRef);
    setOrDelete(jump, "password_ref", values.jumpPasswordRef);
    setOrDelete(jump, "private_key_ref", values.jumpPrivateKeyRef);
    if (values.jumpAllowLegacy) jump.allow_legacy_ssh = true;
    else delete jump.allow_legacy_ssh;
    // Number(), not parseInt(): parseInt stops at the first non-digit, so a
    // number input's exponent form ("5e1", a valid way to type 50) would
    // silently persist port 5. Number() parses the whole value or yields NaN.
    const jumpPort = Number(values.jumpPort.trim());
    if (Number.isInteger(jumpPort) && jumpPort >= 1 && jumpPort <= 65535) {
      jump.port = jumpPort;
    } else {
      delete jump.port;
    }
  } else {
    accessConfig.jump_host = {};
  }

  // WinRM: a device with this scope is reached over WinRM instead of SSH, so
  // switching it off drops the whole scope on save.
  if (values.winrmEnabled) {
    const winrm = scope("winrm");
    setOrDelete(winrm, "username_ref", values.winrmUsernameRef);
    setOrDelete(winrm, "password_ref", values.winrmPasswordRef);
    setOrDelete(winrm, "ca_cert_ref", values.winrmCaCertRef);
    // Stored only when they differ from the defaults (HTTPS, certificate checked).
    if (values.winrmHttps) delete winrm.https;
    else winrm.https = false;
    if (values.winrmVerifyTls) delete winrm.verify_tls;
    else winrm.verify_tls = false;
    const winrmPort = Number(values.winrmPort.trim());
    if (Number.isInteger(winrmPort) && winrmPort >= 1 && winrmPort <= 65535) {
      winrm.port = winrmPort;
    } else {
      delete winrm.port;
    }
  } else {
    accessConfig.winrm = {};
  }

  for (const name of Object.keys(accessConfig)) {
    const scoped = accessConfig[name];
    if (
      scoped &&
      typeof scoped === "object" &&
      !Array.isArray(scoped) &&
      Object.keys(scoped).length === 0
    ) {
      delete accessConfig[name];
    }
  }
  return accessConfig;
}

type Mode = "create" | "edit" | "duplicate";

export default function DeviceForm() {
  const { deviceId } = useParams<{ deviceId: string }>();
  const location = useLocation();
  const navigate = useNavigate();
  const queryClient = useQueryClient();

  // Determine mode from URL
  const mode: Mode = location.pathname.includes("/edit")
    ? "edit"
    : location.pathname.includes("/duplicate")
      ? "duplicate"
      : "create";

  const isEditing = mode === "edit";

  // Fetch existing device for edit/duplicate
  const { data: device, isLoading: deviceLoading } = useQuery({
    queryKey: ["device", deviceId],
    queryFn: () => getDevice(deviceId!),
    enabled: mode !== "create" && !!deviceId,
  });

  // Fetch sites for dropdowns
  const { data: sites = [] } = useQuery({
    queryKey: ["sites"],
    queryFn: () => listSites(undefined, true),
  });

  // Installed device-transport plugins drive the SSH transport options
  const { data: installedPlugins } = useQuery({
    queryKey: ["installed-plugins"],
    queryFn: getInstalledPlugins,
    staleTime: 5 * 60 * 1000,
    retry: false,
  });

  // Form state
  const [attributes, setAttributes] = useState<AttributeDraft[]>([]);
  const [mgmtIps, setMgmtIps] = useState("");
  const [name, setName] = useState("");
  const [hostname, setHostname] = useState("");
  const [mgmtHost, setMgmtHost] = useState("");
  const [mgmtPort, setMgmtPort] = useState<number>(
    apiDefaults.DeviceCreate.mgmt_port,
  );
  const [siteId, setSiteId] = useState<string>(NONE_VALUE);
  const [platform, setPlatform] = useState<string>(
    apiDefaults.DeviceCreate.platform,
  );
  const [tags, setTags] = useState<string[]>([]);
  const [sshUsernameRef, setSshUsernameRef] = useState("");
  const [sshPasswordRef, setSshPasswordRef] = useState("");
  const [enablePasswordRef, setEnablePasswordRef] = useState("");
  const [sshPrivateKeyRef, setSshPrivateKeyRef] = useState("");
  const [sshTransport, setSshTransport] = useState<string>(NONE_VALUE);
  const [sshAllowLegacy, setSshAllowLegacy] = useState(false);
  const [jumpAllowLegacy, setJumpAllowLegacy] = useState(false);
  const [jumpHost, setJumpHost] = useState("");
  const [jumpPort, setJumpPort] = useState("");
  const [jumpUsernameRef, setJumpUsernameRef] = useState("");
  const [jumpPasswordRef, setJumpPasswordRef] = useState("");
  const [jumpPrivateKeyRef, setJumpPrivateKeyRef] = useState("");
  const [winrmEnabled, setWinrmEnabled] = useState(false);
  const [winrmUsernameRef, setWinrmUsernameRef] = useState("");
  const [winrmPasswordRef, setWinrmPasswordRef] = useState("");
  const [winrmPort, setWinrmPort] = useState("");
  const [winrmHttps, setWinrmHttps] = useState(true);
  const [winrmVerifyTls, setWinrmVerifyTls] = useState(true);
  const [winrmCaCertRef, setWinrmCaCertRef] = useState("");

  const [formInitialized, setFormInitialized] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const hostnameRef = useRef<HTMLInputElement>(null);
  const mgmtHostRef = useRef<HTMLInputElement>(null);
  const sshUsernameRefInput = useRef<HTMLInputElement>(null);
  const sshPasswordRefInput = useRef<HTMLInputElement>(null);
  const enablePasswordRefInput = useRef<HTMLInputElement>(null);
  const sshPrivateKeyRefInput = useRef<HTMLInputElement>(null);
  const resolvedSiteId =
    siteId ||
    (mode !== "create" ? (device?.site_id ?? NONE_VALUE) : NONE_VALUE);

  // Options come from the installed hegemony.device_transports plugins; keep
  // the current value selectable even if its wheel is gone from this install.
  const transportOptions = useMemo(() => {
    const ids = new Set<string>();
    const group = installedPlugins?.groups.find(
      (g) => g.group === "hegemony.device_transports",
    );
    for (const t of group?.types ?? []) if (t.type_name) ids.add(t.type_name);
    if (ids.size === 0) ids.add("netmiko");
    // Radix Select forbids an empty-string item value, so never add ''.
    if (sshTransport && sshTransport !== NONE_VALUE) ids.add(sshTransport);
    return [...ids].sort();
  }, [installedPlugins, sshTransport]);

  const formSnapshot = useMemo(
    () =>
      JSON.stringify({
        attributes,
        mgmtIps,
        name,
        hostname,
        mgmtHost,
        mgmtPort,
        siteId: resolvedSiteId,
        platform,
        tags,
        sshUsernameRef,
        sshPasswordRef,
        enablePasswordRef,
        sshPrivateKeyRef,
        sshTransport,
        sshAllowLegacy,
        jumpAllowLegacy,
        jumpHost,
        jumpPort,
        jumpUsernameRef,
        jumpPasswordRef,
        jumpPrivateKeyRef,
        winrmEnabled,
        winrmUsernameRef,
        winrmPasswordRef,
        winrmPort,
        winrmHttps,
        winrmVerifyTls,
        winrmCaCertRef,
      }),
    [
      attributes,
      mgmtIps,
      enablePasswordRef,
      hostname,
      jumpAllowLegacy,
      jumpHost,
      jumpPasswordRef,
      jumpPort,
      jumpPrivateKeyRef,
      jumpUsernameRef,
      mgmtHost,
      mgmtPort,
      name,
      platform,
      resolvedSiteId,
      sshAllowLegacy,
      sshPasswordRef,
      sshPrivateKeyRef,
      sshTransport,
      sshUsernameRef,
      tags,
      winrmCaCertRef,
      winrmEnabled,
      winrmHttps,
      winrmPasswordRef,
      winrmPort,
      winrmUsernameRef,
      winrmVerifyTls,
    ],
  );

  const initialFormSnapshot = useMemo(() => {
    if (mode === "create") {
      return JSON.stringify({
        attributes: [],
        mgmtIps: "",
        name: "",
        hostname: "",
        mgmtHost: "",
        mgmtPort: apiDefaults.DeviceCreate.mgmt_port,
        siteId: NONE_VALUE,
        platform: apiDefaults.DeviceCreate.platform,
        tags: [],
        sshUsernameRef: "",
        sshPasswordRef: "",
        enablePasswordRef: "",
        sshPrivateKeyRef: "",
        sshTransport: NONE_VALUE,
        sshAllowLegacy: false,
        jumpAllowLegacy: false,
        jumpHost: "",
        jumpPort: "",
        jumpUsernameRef: "",
        jumpPasswordRef: "",
        jumpPrivateKeyRef: "",
        winrmEnabled: false,
        winrmUsernameRef: "",
        winrmPasswordRef: "",
        winrmPort: "",
        winrmHttps: true,
        winrmVerifyTls: true,
        winrmCaCertRef: "",
      });
    }

    if (!device) {
      return null;
    }

    return JSON.stringify({
      attributes: attributeDrafts(device.attributes ?? {}),
      mgmtIps: (device.mgmt_ips ?? []).join(", "),
      name: mode === "duplicate" ? `${device.name} (copy)` : device.name,
      hostname: device.hostname || "",
      mgmtHost: device.mgmt_host,
      mgmtPort: device.mgmt_port,
      siteId: device.site_id || NONE_VALUE,
      platform: device.platform || apiDefaults.DeviceCreate.platform,
      tags: tagsToChips(effectiveTags(device)),
      sshUsernameRef: scopedRef(device.access_config, "ssh", "username_ref"),
      sshPasswordRef: scopedRef(device.access_config, "ssh", "password_ref"),
      enablePasswordRef: scopedRef(
        device.access_config,
        "enable",
        "password_ref",
      ),
      sshPrivateKeyRef: scopedRef(
        device.access_config,
        "ssh",
        "private_key_ref",
      ),
      sshTransport:
        scopedRef(device.access_config, "ssh", "transport") || NONE_VALUE,
      sshAllowLegacy: scopedFlag(
        device.access_config,
        "ssh",
        "allow_legacy_ssh",
      ),
      jumpAllowLegacy: scopedFlag(
        device.access_config,
        "jump_host",
        "allow_legacy_ssh",
      ),
      jumpHost: scopedRef(device.access_config, "jump_host", "host"),
      jumpPort: scopedNumber(device.access_config, "jump_host", "port"),
      jumpUsernameRef:
        scopedRef(device.access_config, "jump_host", "username_ref") ||
        scopedRef(device.access_config, "jump_host", "username"),
      jumpPasswordRef: scopedRef(
        device.access_config,
        "jump_host",
        "password_ref",
      ),
      jumpPrivateKeyRef: scopedRef(
        device.access_config,
        "jump_host",
        "private_key_ref",
      ),
      winrmEnabled: hasScope(device.access_config, "winrm"),
      winrmUsernameRef: scopedRef(
        device.access_config,
        "winrm",
        "username_ref",
      ),
      winrmPasswordRef: scopedRef(
        device.access_config,
        "winrm",
        "password_ref",
      ),
      winrmPort: scopedNumber(device.access_config, "winrm", "port"),
      winrmHttps: scopedFlagOr(device.access_config, "winrm", "https", true),
      winrmVerifyTls: scopedFlagOr(
        device.access_config,
        "winrm",
        "verify_tls",
        true,
      ),
      winrmCaCertRef: scopedRef(device.access_config, "winrm", "ca_cert_ref"),
    });
  }, [device, mode]);

  const isDirty = useFormDirtyState(formSnapshot, {
    isReady:
      mode === "create"
        ? initialFormSnapshot !== null
        : initialFormSnapshot !== null && formInitialized,
    initialSnapshot: initialFormSnapshot,
    resetKey: `${mode}:${deviceId ?? "new"}:${location.key}`,
  });
  const detailPath = deviceId ? `/devices/${deviceId}` : "/devices";
  const cancelPath = mode === "create" ? "/devices" : detailPath;
  const { blocker, allowNextNavigation } = useUnsavedChangesBypass(isDirty, {
    resetKey: `${mode}:${deviceId ?? "new"}:${location.key}`,
  });

  // Reset edit-session initialization for each navigation attempt to this form
  useEffect(() => {
    setFormInitialized(false);
    setError(null);
  }, [location.key, deviceId]);

  // Initialize form from device data (for edit/duplicate)
  useEffect(() => {
    if (mode === "create" || !device || formInitialized) return;

    setAttributes(attributeDrafts(device.attributes ?? {}));
    setMgmtIps((device.mgmt_ips ?? []).join(", "));
    setName(mode === "duplicate" ? `${device.name} (copy)` : device.name);
    setHostname(device.hostname || "");
    setMgmtHost(device.mgmt_host);
    setMgmtPort(device.mgmt_port);
    setSiteId(device.site_id || NONE_VALUE);
    setPlatform(device.platform || apiDefaults.DeviceCreate.platform);
    setSshUsernameRef(scopedRef(device.access_config, "ssh", "username_ref"));
    setSshPasswordRef(scopedRef(device.access_config, "ssh", "password_ref"));
    setEnablePasswordRef(
      scopedRef(device.access_config, "enable", "password_ref"),
    );
    setSshPrivateKeyRef(
      scopedRef(device.access_config, "ssh", "private_key_ref"),
    );
    setSshTransport(
      scopedRef(device.access_config, "ssh", "transport") || NONE_VALUE,
    );
    setSshAllowLegacy(
      scopedFlag(device.access_config, "ssh", "allow_legacy_ssh"),
    );
    setJumpAllowLegacy(
      scopedFlag(device.access_config, "jump_host", "allow_legacy_ssh"),
    );
    setJumpHost(scopedRef(device.access_config, "jump_host", "host"));
    setJumpPort(scopedNumber(device.access_config, "jump_host", "port"));
    setJumpUsernameRef(
      scopedRef(device.access_config, "jump_host", "username_ref") ||
        scopedRef(device.access_config, "jump_host", "username"),
    );
    setJumpPasswordRef(
      scopedRef(device.access_config, "jump_host", "password_ref"),
    );
    setJumpPrivateKeyRef(
      scopedRef(device.access_config, "jump_host", "private_key_ref"),
    );
    setWinrmEnabled(hasScope(device.access_config, "winrm"));
    setWinrmUsernameRef(
      scopedRef(device.access_config, "winrm", "username_ref"),
    );
    setWinrmPasswordRef(
      scopedRef(device.access_config, "winrm", "password_ref"),
    );
    setWinrmPort(scopedNumber(device.access_config, "winrm", "port"));
    setWinrmHttps(scopedFlagOr(device.access_config, "winrm", "https", true));
    setWinrmVerifyTls(
      scopedFlagOr(device.access_config, "winrm", "verify_tls", true),
    );
    setWinrmCaCertRef(scopedRef(device.access_config, "winrm", "ca_cert_ref"));
    setTags(tagsToChips(effectiveTags(device)));

    setFormInitialized(true);
  }, [mode, device, formInitialized]);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    const trimmedPlatform = platform.trim();
    if (!name.trim() || !mgmtHost.trim() || !trimmedPlatform) {
      setError("Name, management host, and platform are required");
      return;
    }
    // A jump host with no way to authenticate is rejected by the API and, if
    // it got past that, fails every connection through the hop at run time
    // with a missing-secret error that names the ref rather than the mistake.
    // Catch it here, where the fields that are wrong are on screen.
    if (jumpHost.trim()) {
      if (!jumpUsernameRef.trim()) {
        setError("A jump host requires a username ref");
        return;
      }
      if (!jumpPasswordRef.trim() && !jumpPrivateKeyRef.trim()) {
        setError("A jump host requires a password ref or a private key ref");
        return;
      }
    }

    if (winrmEnabled) {
      if (!winrmUsernameRef.trim() || !winrmPasswordRef.trim()) {
        setError("WinRM access requires a username ref and a password ref");
        return;
      }
      if (jumpHost.trim()) {
        setError(
          "WinRM cannot go through a jump host yet: clear the jump host or turn WinRM off",
        );
        return;
      }
    }

    setSaving(true);
    setError(null);

    try {
      const deviceData: DeviceCreate = {
        attributes: parseAttributes(attributes),
        mgmt_ips: mgmtIps
          .split(",")
          .map((value) => value.trim())
          .filter(Boolean),
        name: name.trim(),
        hostname: hostname.trim() || undefined,
        mgmt_host: mgmtHost.trim(),
        mgmt_port: mgmtPort,
        site_id: resolvedSiteId === NONE_VALUE ? null : resolvedSiteId,
        access_config: buildAccessConfig(
          {
            sshUsernameRef,
            sshPasswordRef,
            enablePasswordRef,
            sshPrivateKeyRef,
            sshTransport,
            sshAllowLegacy,
            jumpAllowLegacy,
            jumpHost,
            jumpPort,
            jumpUsernameRef,
            jumpPasswordRef,
            jumpPrivateKeyRef,
            winrmEnabled,
            winrmUsernameRef,
            winrmPasswordRef,
            winrmPort,
            winrmHttps,
            winrmVerifyTls,
            winrmCaCertRef,
          },
          mode === "create" ? undefined : device?.access_config,
        ),
        platform: trimmedPlatform,
        tags: chipsToTags(tags),
      };

      let nextPath = detailPath;

      if (isEditing && deviceId) {
        await updateDevice(deviceId, deviceData);
        queryClient.invalidateQueries({ queryKey: ["device", deviceId] });
      } else {
        const created = await createDevice(deviceData);
        nextPath = `/devices/${created.id}`;
      }

      queryClient.invalidateQueries({ queryKey: ["devices"] });
      allowNextNavigation(() => navigate(nextPath));
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to save device");
    } finally {
      setSaving(false);
    }
  };

  if (mode !== "create" && deviceLoading) {
    return (
      <div className="flex items-center justify-center h-64">
        <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-primary"></div>
      </div>
    );
  }

  if (isEditing && isExternalSource(device)) {
    return (
      <div className="space-y-3">
        <PageHeader
          titleAction="Edit"
          titleEntity="Device"
          itemName={device?.name}
          backTo={{ label: "Devices", to: "/devices" }}
        />

        <EmptyState
          title="Provider-sourced device is read-only"
          description="Update the inventory provider source of truth, or duplicate this device to create a local editable copy."
          action={
            <div className="flex flex-wrap justify-center gap-2">
              <Button
                type="button"
                variant="secondary"
                onClick={() => navigate(`/devices/${deviceId}`)}
              >
                Back to Device
              </Button>
              <Button
                type="button"
                onClick={() => navigate(`/devices/${deviceId}/duplicate`)}
              >
                Duplicate as Local
              </Button>
            </div>
          }
        />
      </div>
    );
  }

  const actionWord =
    mode === "edit" ? "Edit" : mode === "duplicate" ? "Duplicate" : "New";
  const canSubmit = !!name.trim() && !!mgmtHost.trim() && !!platform.trim();

  return (
    <div className="space-y-3">
      <PageHeader
        titleAction={actionWord}
        titleEntity="Device"
        itemName={mode === "edit" && device ? device.name : undefined}
        backTo={{ label: "Devices", to: "/devices" }}
      />

      {error && (
        <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {error}
        </div>
      )}

      <form onSubmit={handleSubmit}>
        <Card>
          <CardHeader>
            <CardTitle>Device Details</CardTitle>
          </CardHeader>
          <CardContent className="space-y-3">
            <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
              <div className="space-y-1.5">
                <Label htmlFor="name">
                  Device Name <span className="text-destructive">*</span>
                </Label>
                <Input
                  type="text"
                  id="name"
                  value={name}
                  onChange={(e) => setName(clampDisplayName(e.target.value))}
                  placeholder="e.g., router-1"
                  required
                />
              </div>

              <div className="space-y-1.5">
                <div
                  className="flex items-center justify-between"
                  data-testid="hostname-field"
                >
                  <Label htmlFor="hostname">Hostname</Label>
                  <VariablePicker
                    context="device"
                    onInsert={(text) => {
                      const { value, cursorPos } = insertAtCursor(
                        hostnameRef.current,
                        hostname,
                        text,
                      );
                      setHostname(value);
                      requestAnimationFrame(() => {
                        hostnameRef.current?.focus();
                        hostnameRef.current?.setSelectionRange(
                          cursorPos,
                          cursorPos,
                        );
                      });
                    }}
                  />
                </div>
                <Input
                  ref={hostnameRef}
                  type="text"
                  id="hostname"
                  value={hostname}
                  onChange={(e) => setHostname(e.target.value)}
                  placeholder="e.g., router-1.example.com"
                />
              </div>
            </div>

            <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
              <div className="space-y-1.5">
                <Label htmlFor="siteId">Site</Label>
                <Select
                  value={resolvedSiteId}
                  onValueChange={(value) => {
                    if (!value) return;
                    setSiteId(value);
                  }}
                >
                  <SelectTrigger>
                    <SelectValue placeholder="No Site" />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value={NONE_VALUE}>No Site</SelectItem>
                    {getSiteOptions(sites).map((opt) => (
                      <SelectItem key={opt.id} value={opt.id}>
                        {opt.path}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>

              <div className="space-y-1.5">
                <Label htmlFor="platform">
                  Platform <span className="text-destructive">*</span>
                </Label>
                <Input
                  type="text"
                  id="platform"
                  value={platform}
                  onChange={(e) => setPlatform(e.target.value)}
                  placeholder="e.g., ios-xe, cisco-ios, junos"
                  required
                />
              </div>

              <div className="space-y-1.5">
                <Label htmlFor="tags">Tags</Label>
                <TagChipInput
                  id="tags"
                  values={tags}
                  onChange={setTags}
                  placeholder="e.g., role=core"
                />
              </div>
            </div>

            <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
              <div className="space-y-1.5">
                <div
                  className="flex items-center justify-between"
                  data-testid="mgmt-host-field"
                >
                  <Label htmlFor="mgmtHost">
                    Management Host <span className="text-destructive">*</span>
                  </Label>
                  <VariablePicker
                    context="device"
                    onInsert={(text) => {
                      const { value, cursorPos } = insertAtCursor(
                        mgmtHostRef.current,
                        mgmtHost,
                        text,
                      );
                      setMgmtHost(value);
                      requestAnimationFrame(() => {
                        mgmtHostRef.current?.setSelectionRange(
                          cursorPos,
                          cursorPos,
                        );
                        mgmtHostRef.current?.focus();
                      });
                    }}
                  />
                </div>
                <Input
                  ref={mgmtHostRef}
                  type="text"
                  id="mgmtHost"
                  value={mgmtHost}
                  onChange={(e) => setMgmtHost(e.target.value)}
                  placeholder="e.g., 192.168.1.1"
                  required
                />
              </div>

              <div className="space-y-1.5">
                <Label htmlFor="mgmtPort">Management Port</Label>
                <Input
                  type="number"
                  id="mgmtPort"
                  value={mgmtPort}
                  onChange={(e) => {
                    const parsed = Number.parseInt(e.target.value, 10);
                    if (Number.isNaN(parsed)) {
                      setMgmtPort(apiDefaults.DeviceCreate.mgmt_port);
                      return;
                    }
                    setMgmtPort(Math.min(65535, Math.max(1, parsed)));
                  }}
                  min={1}
                  max={65535}
                />
              </div>
            </div>

            <div className="border-t border-border pt-4 space-y-3">
              <h4 className="text-sm font-medium text-foreground">
                Access configuration
              </h4>
              <p className="text-xs text-muted-foreground">
                Store transport-scoped SSH/enable references on the device.
              </p>

              <div className="grid grid-cols-1 md:grid-cols-2 gap-4 pt-2">
                <div className="space-y-1.5">
                  <div className="flex items-center justify-between">
                    <Label htmlFor="sshUsernameRef">SSH Username Ref</Label>
                    <VariablePicker
                      context="device"
                      onInsert={(text) => {
                        const { value, cursorPos } = insertAtCursor(
                          sshUsernameRefInput.current,
                          sshUsernameRef,
                          text,
                        );
                        setSshUsernameRef(value);
                        requestAnimationFrame(() => {
                          sshUsernameRefInput.current?.focus();
                          sshUsernameRefInput.current?.setSelectionRange(
                            cursorPos,
                            cursorPos,
                          );
                        });
                      }}
                    />
                  </div>
                  <Input
                    ref={sshUsernameRefInput}
                    id="sshUsernameRef"
                    value={sshUsernameRef}
                    onChange={(e) => setSshUsernameRef(e.target.value)}
                    placeholder="{{ secret('vault://devices/ssh/username') }}"
                  />
                </div>

                <div className="space-y-1.5">
                  <div className="flex items-center justify-between">
                    <Label htmlFor="sshPasswordRef">SSH Password Ref</Label>
                    <VariablePicker
                      context="device"
                      onInsert={(text) => {
                        const { value, cursorPos } = insertAtCursor(
                          sshPasswordRefInput.current,
                          sshPasswordRef,
                          text,
                        );
                        setSshPasswordRef(value);
                        requestAnimationFrame(() => {
                          sshPasswordRefInput.current?.focus();
                          sshPasswordRefInput.current?.setSelectionRange(
                            cursorPos,
                            cursorPos,
                          );
                        });
                      }}
                    />
                  </div>
                  <Input
                    ref={sshPasswordRefInput}
                    id="sshPasswordRef"
                    value={sshPasswordRef}
                    onChange={(e) => setSshPasswordRef(e.target.value)}
                    placeholder="{{ secret('vault://devices/ssh/password') }}"
                  />
                </div>

                <div className="space-y-1.5">
                  <div className="flex items-center justify-between">
                    <Label htmlFor="enablePasswordRef">
                      Enable Password Ref
                    </Label>
                    <VariablePicker
                      context="device"
                      onInsert={(text) => {
                        const { value, cursorPos } = insertAtCursor(
                          enablePasswordRefInput.current,
                          enablePasswordRef,
                          text,
                        );
                        setEnablePasswordRef(value);
                        requestAnimationFrame(() => {
                          enablePasswordRefInput.current?.focus();
                          enablePasswordRefInput.current?.setSelectionRange(
                            cursorPos,
                            cursorPos,
                          );
                        });
                      }}
                    />
                  </div>
                  <Input
                    ref={enablePasswordRefInput}
                    id="enablePasswordRef"
                    value={enablePasswordRef}
                    onChange={(e) => setEnablePasswordRef(e.target.value)}
                    placeholder="{{ secret('vault://devices/enable/password') }}"
                  />
                </div>

                <div className="space-y-1.5">
                  <div className="flex items-center justify-between">
                    <Label htmlFor="sshPrivateKeyRef">
                      SSH Private Key Ref
                    </Label>
                    <VariablePicker
                      context="device"
                      onInsert={(text) => {
                        const { value, cursorPos } = insertAtCursor(
                          sshPrivateKeyRefInput.current,
                          sshPrivateKeyRef,
                          text,
                        );
                        setSshPrivateKeyRef(value);
                        requestAnimationFrame(() => {
                          sshPrivateKeyRefInput.current?.focus();
                          sshPrivateKeyRefInput.current?.setSelectionRange(
                            cursorPos,
                            cursorPos,
                          );
                        });
                      }}
                    />
                  </div>
                  <Input
                    ref={sshPrivateKeyRefInput}
                    id="sshPrivateKeyRef"
                    value={sshPrivateKeyRef}
                    onChange={(e) => setSshPrivateKeyRef(e.target.value)}
                    placeholder="{{ secret('vault://devices/ssh/private_key') }}"
                  />
                  <p className="text-xs text-muted-foreground">
                    Used by shell steps (shell.execute). Network-CLI steps
                    authenticate with the password ref.
                  </p>
                </div>

                <div className="space-y-1.5">
                  <Label htmlFor="sshTransport">SSH Transport</Label>
                  <Select
                    value={sshTransport || NONE_VALUE}
                    onValueChange={(value) => {
                      // Radix can emit '' while items mount; ignore it like the Site select.
                      if (!value) return;
                      setSshTransport(value);
                    }}
                  >
                    <SelectTrigger id="sshTransport">
                      <SelectValue placeholder="Platform default (netmiko)" />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value={NONE_VALUE}>
                        Platform default (netmiko)
                      </SelectItem>
                      {transportOptions.map((id) => (
                        <SelectItem key={id} value={id}>
                          {id}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                  <p className="text-xs text-muted-foreground">
                    Device-transport plugin used for CLI steps, e.g. asyncssh
                    for Linux hosts.
                  </p>
                </div>

                <div className="space-y-1.5 md:col-span-2">
                  <label
                    htmlFor="sshAllowLegacy"
                    className="flex items-center gap-2 text-sm font-medium"
                  >
                    <Checkbox
                      id="sshAllowLegacy"
                      checked={sshAllowLegacy}
                      onCheckedChange={(checked) =>
                        setSshAllowLegacy(checked === true)
                      }
                    />
                    Allow legacy SSH algorithms for this device
                  </label>
                  <p className="text-xs text-muted-foreground">
                    Lets every step reach this device with weak SSH algorithms
                    and small keys. Use it only for an older device on a trusted
                    network, while it is being upgraded. The jump host is not
                    affected. A run warns when the device did not need it.
                  </p>
                  <FieldHelpLink topic="legacy-ssh-algorithms" />
                </div>
              </div>

              <div className="border-t border-border pt-4 space-y-3">
                <h4 className="text-sm font-medium text-foreground">
                  Jump host (bastion)
                </h4>
                <p className="text-xs text-muted-foreground">
                  Optional SSH hop the platform tunnels device sessions through
                  (ProxyJump). The bastion authenticates separately and never
                  sees device credentials. Leave the host empty for a direct
                  connection.
                </p>

                <div className="grid grid-cols-1 md:grid-cols-2 gap-4 pt-2">
                  <div className="space-y-1.5">
                    <Label htmlFor="jumpHost">Jump Host</Label>
                    <Input
                      id="jumpHost"
                      value={jumpHost}
                      onChange={(e) => setJumpHost(e.target.value)}
                      placeholder="e.g., dind or bastion.example.net"
                    />
                  </div>

                  <div className="space-y-1.5">
                    <Label htmlFor="jumpPort">Jump Port</Label>
                    <Input
                      id="jumpPort"
                      type="number"
                      min={1}
                      max={65535}
                      value={jumpPort}
                      onChange={(e) => setJumpPort(e.target.value)}
                      placeholder="22"
                    />
                  </div>

                  <div className="space-y-1.5">
                    <Label htmlFor="jumpUsernameRef">Jump Username Ref</Label>
                    <Input
                      id="jumpUsernameRef"
                      value={jumpUsernameRef}
                      onChange={(e) => setJumpUsernameRef(e.target.value)}
                      placeholder="jump or {{ secret('vault://lab/bastion/username') }}"
                    />
                  </div>

                  <div className="space-y-1.5">
                    <Label htmlFor="jumpPasswordRef">Jump Password Ref</Label>
                    <Input
                      id="jumpPasswordRef"
                      value={jumpPasswordRef}
                      onChange={(e) => setJumpPasswordRef(e.target.value)}
                      placeholder="{{ secret('vault://lab/bastion/password') }}"
                    />
                  </div>

                  <div className="space-y-1.5">
                    <Label htmlFor="jumpPrivateKeyRef">
                      Jump Private Key Ref
                    </Label>
                    <Input
                      id="jumpPrivateKeyRef"
                      value={jumpPrivateKeyRef}
                      onChange={(e) => setJumpPrivateKeyRef(e.target.value)}
                      placeholder="{{ secret('vault://lab/bastion/private_key') }}"
                    />
                    <p className="text-xs text-muted-foreground">
                      A password ref or a private key ref is required when a
                      jump host is set.
                    </p>
                  </div>

                  <div className="space-y-1.5 md:col-span-2">
                    <label
                      htmlFor="jumpAllowLegacy"
                      className="flex items-center gap-2 text-sm font-medium"
                    >
                      <Checkbox
                        id="jumpAllowLegacy"
                        checked={jumpAllowLegacy}
                        disabled={!jumpHost.trim()}
                        onCheckedChange={(checked) =>
                          setJumpAllowLegacy(checked === true)
                        }
                      />
                      Allow legacy SSH algorithms for the jump host
                    </label>
                    <p className="text-xs text-muted-foreground">
                      Only for an older jump host. The device above has its own
                      setting.
                    </p>
                  </div>
                </div>
              </div>
              <div className="border-t border-border pt-4 space-y-3">
                <h4 className="text-sm font-medium text-foreground">
                  WinRM (Windows Remote Management)
                </h4>
                <label
                  htmlFor="winrmEnabled"
                  className="flex items-center gap-2 text-sm font-medium"
                >
                  <Checkbox
                    id="winrmEnabled"
                    checked={winrmEnabled}
                    onCheckedChange={(checked) =>
                      setWinrmEnabled(checked === true)
                    }
                  />
                  Reach this host over WinRM
                </label>
                <p className="text-xs text-muted-foreground">
                  For Windows servers. Shell steps then run their commands in
                  cmd.exe over WinRM instead of SSH, logging in with NTLM. The
                  SSH settings above are not used for them.
                </p>

                {winrmEnabled && (
                  <div className="grid grid-cols-1 md:grid-cols-2 gap-4 pt-2">
                    <div className="space-y-1.5">
                      <Label htmlFor="winrmUsernameRef">
                        WinRM Username Ref
                      </Label>
                      <Input
                        id="winrmUsernameRef"
                        value={winrmUsernameRef}
                        onChange={(e) => setWinrmUsernameRef(e.target.value)}
                        placeholder="svc-hegemony@corp.example or {{ secret('vault://win/username') }}"
                      />
                    </div>

                    <div className="space-y-1.5">
                      <Label htmlFor="winrmPasswordRef">
                        WinRM Password Ref
                      </Label>
                      <Input
                        id="winrmPasswordRef"
                        value={winrmPasswordRef}
                        onChange={(e) => setWinrmPasswordRef(e.target.value)}
                        placeholder="{{ secret('vault://win/password') }}"
                      />
                    </div>

                    <div className="space-y-1.5">
                      <Label htmlFor="winrmPort">WinRM Port</Label>
                      <Input
                        id="winrmPort"
                        type="number"
                        min={1}
                        max={65535}
                        value={winrmPort}
                        onChange={(e) => setWinrmPort(e.target.value)}
                        placeholder={winrmHttps ? "5986" : "5985"}
                      />
                    </div>

                    <div className="space-y-1.5">
                      <Label htmlFor="winrmCaCertRef">CA Certificate Ref</Label>
                      <Input
                        id="winrmCaCertRef"
                        value={winrmCaCertRef}
                        disabled={!winrmHttps || !winrmVerifyTls}
                        onChange={(e) => setWinrmCaCertRef(e.target.value)}
                        placeholder="{{ secret('vault://win/ca_pem') }}"
                      />
                      <p className="text-xs text-muted-foreground">
                        Optional. The CA that signed the host&apos;s
                        certificate, when the worker&apos;s own trust store does
                        not have it.
                      </p>
                    </div>

                    <div className="space-y-1.5 md:col-span-2">
                      <label
                        htmlFor="winrmHttps"
                        className="flex items-center gap-2 text-sm font-medium"
                      >
                        <Checkbox
                          id="winrmHttps"
                          checked={winrmHttps}
                          onCheckedChange={(checked) =>
                            setWinrmHttps(checked === true)
                          }
                        />
                        Use HTTPS
                      </label>
                      <label
                        htmlFor="winrmVerifyTls"
                        className="flex items-center gap-2 text-sm font-medium"
                      >
                        <Checkbox
                          id="winrmVerifyTls"
                          checked={winrmVerifyTls}
                          disabled={!winrmHttps}
                          onCheckedChange={(checked) =>
                            setWinrmVerifyTls(checked === true)
                          }
                        />
                        Check the host&apos;s TLS certificate
                      </label>
                      <p className="text-xs text-muted-foreground">
                        Keep both on. Over plain HTTP the messages are still
                        encrypted with the NTLM session key, but the host is not
                        authenticated.
                      </p>
                    </div>
                  </div>
                )}
              </div>
            </div>

            <div className="space-y-3 border-t border-border pt-4">
              <Label htmlFor="mgmtIps">Additional management addresses</Label>
              <Input
                id="mgmtIps"
                value={mgmtIps}
                onChange={(e) => setMgmtIps(e.target.value)}
                placeholder="Comma-separated addresses"
              />
              <h2 className="text-lg font-semibold">Attributes</h2>
              <DeviceAttributeEditor
                rows={attributes}
                onChange={setAttributes}
              />
            </div>

            <div className="flex gap-2 pt-4 border-t border-border">
              <Button
                type="button"
                variant="secondary"
                onClick={() => navigate(cancelPath)}
              >
                Cancel
              </Button>
              <Button
                type="submit"
                disabled={saving || !canSubmit || (isEditing && !isDirty)}
              >
                {saving
                  ? "Saving..."
                  : isEditing
                    ? "Update Device"
                    : "Create Device"}
              </Button>
            </div>
          </CardContent>
        </Card>
      </form>

      <UnsavedChangesDialog blocker={blocker} />
    </div>
  );
}
