// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * NotificationForm Page - Create/Edit/Duplicate notification destinations
 */
import { useEffect, useMemo, useRef, useState } from 'react';
import { Link, useParams, useNavigate, useLocation } from 'react-router-dom';
import { Send, CheckCircle, XCircle, Loader2 } from 'lucide-react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import {
  getNotificationDestination,
  createNotificationDestination,
  updateNotificationDestination,
  testNotificationDestinationConfig,
  listNotificationDestinationTypes,
} from '../api/client';
import {
  apiDefaults,
  type NotificationDestination,
  type NotificationDestinationType,
  type NotificationDestinationTypeInfo,
  type NotificationDestinationCreate,
} from '../api/contract';
import { PageHeader } from '../layout/PageHeader';
import { EmptyState } from '@/components/EmptyState';
import { Button } from '@/components/ui/button';
import { UnsavedChangesDialog } from '@/components/UnsavedChangesDialog';
import { useFormDirtyState } from '@/hooks/useFormDirtyState';
import { useUnsavedChangesBypass } from '@/hooks/useUnsavedChangesBypass';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Textarea } from '@/components/ui/textarea';
import { BooleanSegmentedControl } from '@/components/ui/boolean-segmented-control';
import { SecretInput } from '../components/SecretInput';
import { SchemaForm, type JsonSchema } from '@/components/SchemaForm';
import { StringInputWithPicker } from '@/components/flow/StringInputWithPicker';
import { VariablePicker } from '@/components/flow/VariablePicker';
import { insertAtCursor } from '@/lib/insertAtCursor';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { clampDisplayName, withDuplicateSuffix } from '@/lib/validation';

type DestinationTypeOption = Pick<
  NotificationDestinationTypeInfo,
  'destination_type' | 'display_name' | 'description'
>;

// The three transports with bespoke, hand-built forms; every other (plugin-supplied) type
// renders a generic form from its config_schema.
const CORE_FORM_TYPES = new Set(['email', 'shoutrrr', 'outgoing_webhook']);
const CORE_TYPE_OPTIONS: DestinationTypeOption[] = [
  {
    destination_type: 'email',
    display_name: 'Email',
    description: 'Send notifications via SMTP email.',
  },
  {
    destination_type: 'shoutrrr',
    display_name: 'Shoutrrr (Custom URL)',
    description: 'Send notifications through a Shoutrrr-compatible URL.',
  },
  {
    destination_type: 'outgoing_webhook',
    display_name: 'Outgoing Webhook',
    description: 'Send notifications to arbitrary HTTP endpoints.',
  },
];

type Mode = 'create' | 'edit' | 'duplicate';

/** Split on commas that are NOT inside {{ ... }} delimiters. */
function splitOutsideJinja(input: string): string[] {
  const parts: string[] = [];
  let current = '';
  let depth = 0;
  for (let i = 0; i < input.length; i++) {
    if (input[i] === '{' && input[i + 1] === '{') {
      depth++;
      current += '{{';
      i++;
    } else if (input[i] === '}' && input[i + 1] === '}') {
      depth = Math.max(0, depth - 1);
      current += '}}';
      i++;
    } else if (input[i] === ',' && depth === 0) {
      const trimmed = current.trim();
      if (trimmed) parts.push(trimmed);
      current = '';
    } else {
      current += input[i];
    }
  }
  const trimmed = current.trim();
  if (trimmed) parts.push(trimmed);
  return parts;
}

// A destination's title/body fields default to passing the upstream-rendered
// title/body straight through; they're prefilled with these so the default is
// visible and can be wrapped (e.g. "[ALERT] {{ title }}").
const TITLE_PASSTHROUGH_DEFAULT = '{{ title }}';
const BODY_PASSTHROUGH_DEFAULT = '{{ body }}';
// Matches the JSON the webhook provider emits when no payload_template is set.
// Shown prefilled; left unchanged it is stored as empty so the provider's safe,
// properly-escaped json.dumps path is used (raw substitution can't escape).
const WEBHOOK_PAYLOAD_DEFAULT = '{"title": "{{ title }}", "body": "{{ body }}"}';

const HEADER_NAME_TOKEN_PATTERN = /^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$/;

function validateHeaderName(headerName: string): boolean {
  const normalized = headerName.trim();
  return !!normalized && HEADER_NAME_TOKEN_PATTERN.test(normalized);
}

/** Validate webhook headers JSON: must be a plain object with all string values. */
function validateWebhookHeadersJson(
  raw: string,
): { valid: true; parsed: Record<string, string> } | { valid: false; error: string } {
  if (!raw.trim()) return { valid: true, parsed: {} };
  try {
    const obj = JSON.parse(raw);
    if (obj === null || typeof obj !== 'object' || Array.isArray(obj)) {
      return { valid: false, error: 'Must be a JSON object' };
    }
    const normalized: Record<string, string> = {};
    for (const [k, v] of Object.entries(obj)) {
      const normalizedKey = k.trim();
      if (!validateHeaderName(normalizedKey)) {
        return { valid: false, error: 'All header names and values must be valid strings' };
      }
      if (typeof v !== 'string') {
        return { valid: false, error: 'All header names and values must be valid strings' };
      }
      normalized[normalizedKey] = v;
    }
    return { valid: true, parsed: normalized };
  } catch {
    return { valid: false, error: 'Invalid JSON' };
  }
}

/** Validate PEM certificate bundle: each block must have BEGIN+END markers and non-empty base64 payload. */
function isValidPemBundle(pem: string): boolean {
  const blockPattern = /-----BEGIN CERTIFICATE-----\s*([\s\S]*?)\s*-----END CERTIFICATE-----/g;
  const strictBase64Pattern = /^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/;
  let match: RegExpExecArray | null;
  let foundAny = false;
  while ((match = blockPattern.exec(pem)) !== null) {
    foundAny = true;
    const payload = match[1].replace(/\s/g, '');
    if (!payload) return false;
    if (!strictBase64Pattern.test(payload)) return false;
    try {
      const decoded = atob(payload);
      const reencoded = btoa(decoded);
      if (reencoded !== payload) return false;
    } catch {
      return false;
    }
  }
  return foundAny;
}

const WEBHOOK_TIMEOUT_MIN = 1;
const WEBHOOK_TIMEOUT_MAX = 300;
const WEBHOOK_TIMEOUT_DEFAULT = 30;
const WEBHOOK_RETRY_COUNT_MIN = 0;
const WEBHOOK_RETRY_COUNT_MAX = 10;
const WEBHOOK_RETRY_COUNT_DEFAULT = 3;
const WEBHOOK_RETRY_BACKOFF_MIN = 0;
const WEBHOOK_RETRY_BACKOFF_MAX = 60;
const WEBHOOK_RETRY_BACKOFF_DEFAULT = 2;

type SigningPreset = 'none' | 'generic_hmac' | 'hegemony_compatible' | 'github' | 'custom';

interface SigningConfig {
  algorithm: string;
  signature_header: string;
  timestamp_header?: string;
  signed_content: string;
  prefix: string;
}

const SIGNING_PRESETS: Record<Exclude<SigningPreset, 'none' | 'custom'>, SigningConfig> = {
  generic_hmac: {
    algorithm: 'hmac-sha256',
    signature_header: 'X-Webhook-Signature',
    signed_content: 'body',
    prefix: 'sha256=',
  },
  hegemony_compatible: {
    algorithm: 'hmac-sha256',
    signature_header: 'X-Hegemony-Signature',
    timestamp_header: 'X-Hegemony-Timestamp',
    signed_content: 'timestamp_dot_body',
    prefix: '',
  },
  github: {
    algorithm: 'hmac-sha256',
    signature_header: 'X-Hub-Signature-256',
    signed_content: 'body',
    prefix: 'sha256=',
  },
};

/** Detect which preset matches a stored signing config (for edit mode). */
function detectSigningPreset(signing: Record<string, unknown> | undefined): SigningPreset {
  if (!signing) return 'none';
  for (const [key, preset] of Object.entries(SIGNING_PRESETS)) {
    if (
      signing.signature_header === preset.signature_header &&
      signing.signed_content === preset.signed_content &&
      (signing.prefix ?? '') === preset.prefix &&
      (signing.timestamp_header ?? undefined) === (preset.timestamp_header ?? undefined)
    ) {
      return key as SigningPreset;
    }
  }
  return 'custom';
}

function clampNumber(value: number, min: number, max: number): number {
  return Math.min(max, Math.max(min, value));
}

type NotificationFormSnapshot = {
  name: string;
  type: NotificationDestinationType;
  enabled: boolean;
  messageTitle: string;
  messageBody: string;
  emailTo: string;
  emailCc: string;
  emailFrom: string;
  smtpHostRef: string;
  smtpPortRef: string;
  smtpUsernameRef: string;
  smtpPasswordRef: string;
  smtpUseTlsRef: string;
  smtpUseStarttlsRef: string;
  shoutrrrUrlSecret: string;
  webhookUrl: string;
  webhookMethod: 'POST' | 'PUT';
  webhookHeaders: string;
  webhookPayloadTemplate: string;
  webhookTimeoutSeconds: string;
  webhookAuthType: 'none' | 'bearer' | 'basic' | 'custom_header';
  webhookAuthTokenRef: string;
  webhookAuthUsername: string;
  webhookAuthPasswordRef: string;
  webhookAuthHeaderName: string;
  webhookAuthHeaderValueRef: string;
  webhookHmacSecretRef: string;
  signingPreset: SigningPreset;
  signingSignatureHeader: string;
  signingTimestampHeader: string;
  signingSignedContent: 'body' | 'timestamp_dot_body';
  signingPrefix: string;
  webhookVerifyTls: boolean;
  webhookCustomCaEnabled: boolean;
  webhookCustomCaBundle: string;
  webhookRetryCount: string;
  webhookRetryBackoff: string;
  // Raw config for plugin-supplied destination types (rendered from config_schema).
  pluginConfig: Record<string, unknown>;
};

function toNotificationFormSnapshot(
  notification: NotificationDestination | undefined,
  mode: Mode,
): NotificationFormSnapshot {
  const base: NotificationFormSnapshot = {
    name: '',
    type: 'email',
    enabled: apiDefaults.NotificationDestinationCreate.enabled,
    messageTitle: '',
    messageBody: '',
    emailTo: '',
    emailCc: '',
    emailFrom: '',
    smtpHostRef: '',
    smtpPortRef: '',
    smtpUsernameRef: '',
    smtpPasswordRef: '',
    smtpUseTlsRef: '',
    smtpUseStarttlsRef: '',
    shoutrrrUrlSecret: '',
    webhookUrl: '',
    webhookMethod: 'POST',
    webhookHeaders: '',
    webhookPayloadTemplate: '',
    webhookTimeoutSeconds: '30',
    webhookAuthType: 'none',
    webhookAuthTokenRef: '',
    webhookAuthUsername: '',
    webhookAuthPasswordRef: '',
    webhookAuthHeaderName: '',
    webhookAuthHeaderValueRef: '',
    webhookHmacSecretRef: '',
    signingPreset: 'none',
    signingSignatureHeader: 'X-Webhook-Signature',
    signingTimestampHeader: '',
    signingSignedContent: 'body',
    signingPrefix: '',
    webhookVerifyTls: true,
    webhookCustomCaEnabled: false,
    webhookCustomCaBundle: '',
    webhookRetryCount: '3',
    webhookRetryBackoff: '2',
    pluginConfig: {},
  };

  if (!notification) {
    return base;
  }

  const config = notification.config_json || {};
  const nextState: NotificationFormSnapshot = {
    ...base,
    name: mode === 'duplicate' ? withDuplicateSuffix(notification.name) : notification.name,
    type: notification.type,
    enabled: notification.enabled,
    // Per-destination title/body overrides are common to every destination type.
    messageTitle: (config.title as string) || '',
    messageBody: (config.body as string) || '',
  };

  if (notification.type === 'email') {
    nextState.emailTo = Array.isArray(config.to) ? (config.to as string[]).join(', ') : '';
    nextState.emailCc = Array.isArray(config.cc) ? (config.cc as string[]).join(', ') : '';
    nextState.emailFrom = (config.from as string) || '';
    nextState.smtpHostRef = (config.smtp_host_ref as string) || '';
    nextState.smtpPortRef = (config.smtp_port_ref as string) || '';
    nextState.smtpUsernameRef = (config.smtp_username_ref as string) || '';
    nextState.smtpPasswordRef = (config.smtp_password_ref as string) || '';
    nextState.smtpUseTlsRef = (config.smtp_use_tls_ref as string) || '';
    nextState.smtpUseStarttlsRef = (config.smtp_use_starttls_ref as string) || '';
    return nextState;
  }

  if (notification.type === 'shoutrrr') {
    nextState.shoutrrrUrlSecret = (config.url_secret as string) || '';
    return nextState;
  }

  // Plugin-supplied types keep their raw config (minus the shared title/body overrides,
  // which the common Message section edits); the generic schema form edits the rest.
  if (!CORE_FORM_TYPES.has(notification.type)) {
    const { title: _title, body: _body, ...rest } = config;
    nextState.pluginConfig = rest;
    return nextState;
  }

  const storedSigning = config.signing as Record<string, unknown> | undefined;
  const detectedPreset = detectSigningPreset(storedSigning);
  const hasCa = typeof config.custom_ca_bundle === 'string' && config.custom_ca_bundle !== '';

  nextState.webhookUrl = (config.url as string) || '';
  const rawMethod = String(config.method || 'POST').toUpperCase();
  nextState.webhookMethod = rawMethod === 'POST' || rawMethod === 'PUT' ? rawMethod : 'POST';
  nextState.webhookHeaders =
    config.headers && typeof config.headers === 'object'
      ? JSON.stringify(config.headers, null, 2)
      : '';
  nextState.webhookPayloadTemplate = (config.payload_template as string) || '';
  nextState.webhookTimeoutSeconds = String(config.timeout_seconds ?? 30);
  nextState.webhookAuthType = ((config.auth_type as string) ||
    'none') as NotificationFormSnapshot['webhookAuthType'];
  nextState.webhookAuthTokenRef = (config.auth_token_ref as string) || '';
  nextState.webhookAuthUsername = (config.auth_username as string) || '';
  nextState.webhookAuthPasswordRef = (config.auth_password_ref as string) || '';
  nextState.webhookAuthHeaderName = (config.auth_header_name as string) || '';
  nextState.webhookAuthHeaderValueRef = (config.auth_header_value_ref as string) || '';
  nextState.signingPreset = detectedPreset;
  if (storedSigning) {
    nextState.webhookHmacSecretRef = (storedSigning.secret_ref as string) || '';
    nextState.signingSignatureHeader =
      (storedSigning.signature_header as string) || 'X-Webhook-Signature';
    nextState.signingTimestampHeader = (storedSigning.timestamp_header as string) || '';
    nextState.signingSignedContent =
      (storedSigning.signed_content as 'body' | 'timestamp_dot_body') || 'body';
    nextState.signingPrefix = (storedSigning.prefix as string) ?? '';
  }
  nextState.webhookVerifyTls = config.verify_tls !== false;
  nextState.webhookCustomCaEnabled = hasCa;
  nextState.webhookCustomCaBundle = hasCa ? (config.custom_ca_bundle as string) : '';
  nextState.webhookRetryCount = String(config.retry_count ?? 3);
  nextState.webhookRetryBackoff = String(config.retry_backoff_seconds ?? 2);

  return nextState;
}

export default function NotificationForm() {
  const { notificationId } = useParams<{ notificationId: string }>();
  const location = useLocation();
  const navigate = useNavigate();
  const queryClient = useQueryClient();

  // Determine mode from URL
  const mode: Mode = location.pathname.includes('/edit')
    ? 'edit'
    : location.pathname.includes('/duplicate')
      ? 'duplicate'
      : 'create';

  const isEditing = mode === 'edit';

  // Fetch existing notification for edit/duplicate
  const { data: notification, isLoading: notificationLoading } = useQuery({
    queryKey: ['notification', notificationId],
    queryFn: () => getNotificationDestination(notificationId!),
    enabled: mode !== 'create' && !!notificationId,
  });

  // Form state
  const [name, setName] = useState('');
  const [type, setType] = useState<NotificationDestinationType>('email');
  const [enabled, setEnabled] = useState<boolean>(
    apiDefaults.NotificationDestinationCreate.enabled,
  );
  // Raw config for plugin-supplied (non-core) destination types.
  const [pluginConfig, setPluginConfig] = useState<Record<string, unknown>>({});
  const [pluginConfigErrors, setPluginConfigErrors] = useState<Record<string, string>>({});
  // Available destination types (core transports + installed plugins) for the selector.
  const {
    data: availableTypesData,
    isLoading: destinationTypesLoading,
    isError: destinationTypesError,
  } = useQuery<NotificationDestinationTypeInfo[]>({
    queryKey: ['notification-destination-types'],
    queryFn: listNotificationDestinationTypes,
    staleTime: 5 * 60 * 1000,
  });
  const availableTypes = availableTypesData ?? [];
  // Per-destination message overrides (common to all destination types)
  const [messageTitle, setMessageTitle] = useState('');
  const [messageBody, setMessageBody] = useState('');
  // Email config
  const [emailTo, setEmailTo] = useState('');
  const [emailCc, setEmailCc] = useState('');
  const [emailFrom, setEmailFrom] = useState('');
  const [smtpHostRef, setSmtpHostRef] = useState('');
  const [smtpPortRef, setSmtpPortRef] = useState('');
  const [smtpUsernameRef, setSmtpUsernameRef] = useState('');
  const [smtpPasswordRef, setSmtpPasswordRef] = useState('');
  const [smtpUseTlsRef, setSmtpUseTlsRef] = useState('');
  const [smtpUseStarttlsRef, setSmtpUseStarttlsRef] = useState('');
  // Shoutrrr config
  const [shoutrrrUrlSecret, setShoutrrrUrlSecret] = useState('');
  // Outgoing Webhook config
  const [webhookUrl, setWebhookUrl] = useState('');
  const [webhookMethod, setWebhookMethod] = useState<'POST' | 'PUT'>('POST');
  const [webhookHeaders, setWebhookHeaders] = useState('');
  const [webhookPayloadTemplate, setWebhookPayloadTemplate] = useState('');
  const [webhookTimeoutSeconds, setWebhookTimeoutSeconds] = useState('30');
  const [webhookAuthType, setWebhookAuthType] = useState<
    'none' | 'bearer' | 'basic' | 'custom_header'
  >('none');
  const [webhookAuthTokenRef, setWebhookAuthTokenRef] = useState('');
  const [webhookAuthUsername, setWebhookAuthUsername] = useState('');
  const [webhookAuthPasswordRef, setWebhookAuthPasswordRef] = useState('');
  const [webhookAuthHeaderName, setWebhookAuthHeaderName] = useState('');
  const [webhookAuthHeaderValueRef, setWebhookAuthHeaderValueRef] = useState('');
  const [webhookHmacSecretRef, setWebhookHmacSecretRef] = useState('');
  const [signingPreset, setSigningPreset] = useState<SigningPreset>('none');
  const [signingSignatureHeader, setSigningSignatureHeader] = useState('X-Webhook-Signature');
  const [signingTimestampHeader, setSigningTimestampHeader] = useState('');
  const [signingSignedContent, setSigningSignedContent] = useState<'body' | 'timestamp_dot_body'>(
    'body',
  );
  const [signingPrefix, setSigningPrefix] = useState('');
  const [webhookVerifyTls, setWebhookVerifyTls] = useState(true);
  const [webhookCustomCaEnabled, setWebhookCustomCaEnabled] = useState(false);
  const [webhookCustomCaBundle, setWebhookCustomCaBundle] = useState('');
  const [webhookRetryCount, setWebhookRetryCount] = useState('3');
  const [webhookRetryBackoff, setWebhookRetryBackoff] = useState('2');
  const [webhookHeadersError, setWebhookHeadersError] = useState<string | null>(null);
  const [formInitialized, setFormInitialized] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [testingForm, setTestingForm] = useState(false);
  const [testResult, setTestResult] = useState<{ ok: boolean; error?: string } | null>(null);

  const payloadTemplateRef = useRef<HTMLTextAreaElement>(null);
  const initialFormState = useMemo(
    () => toNotificationFormSnapshot(notification, mode),
    [mode, notification],
  );
  const initialFormSnapshot = useMemo(() => JSON.stringify(initialFormState), [initialFormState]);

  const formSnapshot = useMemo(
    () =>
      JSON.stringify({
        name,
        type,
        enabled,
        messageTitle,
        messageBody,
        emailTo,
        emailCc,
        emailFrom,
        smtpHostRef,
        smtpPortRef,
        smtpUsernameRef,
        smtpPasswordRef,
        smtpUseTlsRef,
        smtpUseStarttlsRef,
        shoutrrrUrlSecret,
        webhookUrl,
        webhookMethod,
        webhookHeaders,
        webhookPayloadTemplate,
        webhookTimeoutSeconds,
        webhookAuthType,
        webhookAuthTokenRef,
        webhookAuthUsername,
        webhookAuthPasswordRef,
        webhookAuthHeaderName,
        webhookAuthHeaderValueRef,
        webhookHmacSecretRef,
        signingPreset,
        signingSignatureHeader,
        signingTimestampHeader,
        signingSignedContent,
        signingPrefix,
        webhookVerifyTls,
        webhookCustomCaEnabled,
        webhookCustomCaBundle,
        webhookRetryCount,
        webhookRetryBackoff,
        pluginConfig,
      }),
    [
      emailCc,
      emailFrom,
      emailTo,
      enabled,
      messageBody,
      messageTitle,
      name,
      pluginConfig,
      shoutrrrUrlSecret,
      signingPrefix,
      signingPreset,
      signingSignatureHeader,
      signingSignedContent,
      signingTimestampHeader,
      smtpHostRef,
      smtpPasswordRef,
      smtpPortRef,
      smtpUseStarttlsRef,
      smtpUseTlsRef,
      smtpUsernameRef,
      type,
      webhookAuthHeaderName,
      webhookAuthHeaderValueRef,
      webhookAuthPasswordRef,
      webhookAuthTokenRef,
      webhookAuthType,
      webhookAuthUsername,
      webhookCustomCaBundle,
      webhookCustomCaEnabled,
      webhookHeaders,
      webhookHmacSecretRef,
      webhookMethod,
      webhookPayloadTemplate,
      webhookRetryBackoff,
      webhookRetryCount,
      webhookTimeoutSeconds,
      webhookUrl,
      webhookVerifyTls,
    ],
  );
  const isDirty = useFormDirtyState(formSnapshot, {
    isReady: mode === 'create' || formInitialized,
    initialSnapshot: initialFormSnapshot,
    resetKey: `${mode}:${notificationId ?? 'new'}:${location.key}`,
  });
  const detailPath = notificationId ? `/notifications/${notificationId}` : '/notifications';
  const cancelPath = mode === 'create' ? '/notifications' : detailPath;
  const { blocker, allowNextNavigation } = useUnsavedChangesBypass(isDirty, {
    resetKey: `${mode}:${notificationId ?? 'new'}:${location.key}`,
  });
  const webhookHeadersRef = useRef<HTMLTextAreaElement>(null);
  const isPluginType = !CORE_FORM_TYPES.has(type);
  const selectedTypeInfo = availableTypes.find((t) => t.destination_type === type);
  const selectedCoreType = CORE_TYPE_OPTIONS.find((t) => t.destination_type === type);
  const destinationTypeOptions: DestinationTypeOption[] = useMemo(() => {
    const baseOptions: DestinationTypeOption[] =
      availableTypes.length > 0
        ? availableTypes
        : destinationTypesLoading || destinationTypesError
          ? CORE_TYPE_OPTIONS
          : [];

    if (baseOptions.some((option) => option.destination_type === type)) {
      return baseOptions;
    }

    const fallbackOption =
      selectedCoreType ??
      (type
        ? {
            destination_type: type,
            display_name: type,
            description: 'Installed plugin metadata is currently unavailable.',
          }
        : undefined);

    return fallbackOption ? [...baseOptions, fallbackOption] : baseOptions;
  }, [availableTypes, destinationTypesError, destinationTypesLoading, selectedCoreType, type]);
  const pluginSchemaLoaded = !isPluginType || !!selectedTypeInfo;
  const pluginConfigValid = !isPluginType || Object.keys(pluginConfigErrors).length === 0;
  const destinationTypesEmpty =
    !destinationTypesLoading && !destinationTypesError && availableTypes.length === 0;

  // Reset edit-session initialization for each navigation attempt to this form
  useEffect(() => {
    setFormInitialized(false);
    setError(null);
    setTestResult(null);
  }, [location.key, notificationId]);

  // Initialize form state for create/edit/duplicate modes.
  useEffect(() => {
    if (formInitialized) return;
    if (mode !== 'create' && !notification) return;

    setName(initialFormState.name);
    setType(initialFormState.type);
    setEnabled(initialFormState.enabled);
    setMessageTitle(initialFormState.messageTitle);
    setMessageBody(initialFormState.messageBody);
    setEmailTo(initialFormState.emailTo);
    setEmailCc(initialFormState.emailCc);
    setEmailFrom(initialFormState.emailFrom);
    setSmtpHostRef(initialFormState.smtpHostRef);
    setSmtpPortRef(initialFormState.smtpPortRef);
    setSmtpUsernameRef(initialFormState.smtpUsernameRef);
    setSmtpPasswordRef(initialFormState.smtpPasswordRef);
    setSmtpUseTlsRef(initialFormState.smtpUseTlsRef);
    setSmtpUseStarttlsRef(initialFormState.smtpUseStarttlsRef);
    setShoutrrrUrlSecret(initialFormState.shoutrrrUrlSecret);
    setWebhookUrl(initialFormState.webhookUrl);
    setWebhookMethod(initialFormState.webhookMethod);
    setWebhookHeaders(initialFormState.webhookHeaders);
    setWebhookPayloadTemplate(initialFormState.webhookPayloadTemplate);
    setWebhookTimeoutSeconds(initialFormState.webhookTimeoutSeconds);
    setWebhookAuthType(initialFormState.webhookAuthType);
    setWebhookAuthTokenRef(initialFormState.webhookAuthTokenRef);
    setWebhookAuthUsername(initialFormState.webhookAuthUsername);
    setWebhookAuthPasswordRef(initialFormState.webhookAuthPasswordRef);
    setWebhookAuthHeaderName(initialFormState.webhookAuthHeaderName);
    setWebhookAuthHeaderValueRef(initialFormState.webhookAuthHeaderValueRef);
    setWebhookHmacSecretRef(initialFormState.webhookHmacSecretRef);
    setSigningPreset(initialFormState.signingPreset);
    setSigningSignatureHeader(initialFormState.signingSignatureHeader);
    setSigningTimestampHeader(initialFormState.signingTimestampHeader);
    setSigningSignedContent(initialFormState.signingSignedContent);
    setSigningPrefix(initialFormState.signingPrefix);
    setWebhookVerifyTls(initialFormState.webhookVerifyTls);
    setWebhookCustomCaEnabled(initialFormState.webhookCustomCaEnabled);
    setWebhookCustomCaBundle(initialFormState.webhookCustomCaBundle);
    setWebhookRetryCount(initialFormState.webhookRetryCount);
    setWebhookRetryBackoff(initialFormState.webhookRetryBackoff);
    setPluginConfig(initialFormState.pluginConfig);

    setFormInitialized(true);
  }, [formInitialized, initialFormState, mode, notification]);

  useEffect(() => {
    const result = validateWebhookHeadersJson(webhookHeaders);
    setWebhookHeadersError(result.valid ? null : result.error);
  }, [webhookHeaders]);

  const handleTypeChange = (nextType: NotificationDestinationType) => {
    if (nextType !== type) {
      setPluginConfig({});
      setPluginConfigErrors({});
      setTestResult(null);
    }
    setType(nextType);
  };

  const buildConfigJson = (): Record<string, unknown> => {
    // Optional per-destination title/body overrides, applied to every destination type.
    const message = {
      title: messageTitle || undefined,
      body: messageBody || undefined,
    };
    if (!CORE_FORM_TYPES.has(type)) {
      return { ...pluginConfig, ...message };
    }
    if (type === 'email') {
      return {
        to: splitOutsideJinja(emailTo),
        cc: emailCc ? splitOutsideJinja(emailCc) : undefined,
        from: emailFrom || undefined,
        smtp_host_ref: smtpHostRef || undefined,
        smtp_port_ref: smtpPortRef || undefined,
        smtp_username_ref: smtpUsernameRef || undefined,
        smtp_password_ref: smtpPasswordRef || undefined,
        smtp_use_tls_ref: smtpUseTlsRef || undefined,
        smtp_use_starttls_ref: smtpUseStarttlsRef || undefined,
        ...message,
      };
    }
    if (type === 'shoutrrr') {
      return {
        url_secret: shoutrrrUrlSecret || undefined,
        ...message,
      };
    }
    if (type === 'outgoing_webhook') {
      const headersResult = validateWebhookHeadersJson(webhookHeaders);
      const parsedHeaders =
        headersResult.valid && Object.keys(headersResult.parsed).length > 0
          ? headersResult.parsed
          : undefined;
      const timeoutNum = Number(webhookTimeoutSeconds);
      const retryCountNum = Number(webhookRetryCount);
      const retryBackoffNum = Number(webhookRetryBackoff);
      const timeoutSeconds =
        Number.isFinite(timeoutNum) && timeoutNum >= WEBHOOK_TIMEOUT_MIN
          ? clampNumber(timeoutNum, WEBHOOK_TIMEOUT_MIN, WEBHOOK_TIMEOUT_MAX)
          : WEBHOOK_TIMEOUT_DEFAULT;
      const retryCount =
        Number.isFinite(retryCountNum) && retryCountNum >= WEBHOOK_RETRY_COUNT_MIN
          ? Math.floor(clampNumber(retryCountNum, WEBHOOK_RETRY_COUNT_MIN, WEBHOOK_RETRY_COUNT_MAX))
          : WEBHOOK_RETRY_COUNT_DEFAULT;
      const retryBackoffSeconds =
        Number.isFinite(retryBackoffNum) && retryBackoffNum >= WEBHOOK_RETRY_BACKOFF_MIN
          ? clampNumber(retryBackoffNum, WEBHOOK_RETRY_BACKOFF_MIN, WEBHOOK_RETRY_BACKOFF_MAX)
          : WEBHOOK_RETRY_BACKOFF_DEFAULT;
      return {
        url: webhookUrl.trim(),
        method: webhookMethod,
        headers: parsedHeaders,
        payload_template: webhookPayloadTemplate || undefined,
        timeout_seconds: timeoutSeconds,
        auth_type: webhookAuthType,
        ...(webhookAuthType === 'bearer' && { auth_token_ref: webhookAuthTokenRef || undefined }),
        ...(webhookAuthType === 'basic' && {
          auth_username: webhookAuthUsername || undefined,
          auth_password_ref: webhookAuthPasswordRef || undefined,
        }),
        ...(webhookAuthType === 'custom_header' && {
          auth_header_name: webhookAuthHeaderName?.trim() || undefined,
          auth_header_value_ref: webhookAuthHeaderValueRef?.trim() || undefined,
        }),
        ...(signingPreset !== 'none' && webhookHmacSecretRef?.trim()
          ? {
              signing: {
                algorithm: 'hmac-sha256',
                secret_ref: webhookHmacSecretRef.trim(),
                ...(signingPreset === 'custom'
                  ? {
                      signature_header: signingSignatureHeader || 'X-Webhook-Signature',
                      ...(signingTimestampHeader
                        ? { timestamp_header: signingTimestampHeader }
                        : {}),
                      signed_content: signingSignedContent,
                      prefix: signingPrefix,
                    }
                  : SIGNING_PRESETS[signingPreset]),
              },
            }
          : {}),
        verify_tls: webhookVerifyTls,
        ...(webhookCustomCaEnabled && webhookCustomCaBundle
          ? { custom_ca_bundle: webhookCustomCaBundle }
          : {}),
        retry_count: retryCount,
        retry_backoff_seconds: retryBackoffSeconds,
        ...message,
      };
    }
    return { ...message };
  };

  // To Addresses, From Address and SMTP Host are required.
  const emailRecipientsValid = splitOutsideJinja(emailTo).length > 0;
  const emailRefOverridesValid = emailRecipientsValid && !!emailFrom.trim() && !!smtpHostRef.trim();

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!canSubmit) return;
    setSaving(true);
    setError(null);

    try {
      const destinationData: NotificationDestinationCreate = {
        name,
        type,
        enabled,
        config_json: buildConfigJson(),
      };

      let nextPath = detailPath;

      if (isEditing && notificationId) {
        await updateNotificationDestination(notificationId, destinationData);
        queryClient.invalidateQueries({ queryKey: ['notification', notificationId] });
      } else {
        const created = await createNotificationDestination(destinationData);
        nextPath = `/notifications/${created.id}`;
      }

      queryClient.invalidateQueries({ queryKey: ['notifications'] });
      allowNextNavigation(() => navigate(nextPath));
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to save destination');
    } finally {
      setSaving(false);
    }
  };

  const handleTestFromForm = async () => {
    if (!canSubmit) return;
    setTestingForm(true);
    setTestResult(null);
    try {
      const config = {
        name: name || 'Test',
        type,
        enabled,
        config_json: buildConfigJson(),
      };
      const result = await testNotificationDestinationConfig(config);
      setTestResult({ ok: result.ok, error: result.error ?? undefined });
    } catch (err) {
      setTestResult({ ok: false, error: err instanceof Error ? err.message : 'Test failed' });
    } finally {
      setTestingForm(false);
    }
  };

  if (mode !== 'create' && notificationLoading) {
    return (
      <div className="flex items-center justify-center h-64">
        <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-primary"></div>
      </div>
    );
  }

  const actionWord = mode === 'edit' ? 'Edit' : mode === 'duplicate' ? 'Duplicate' : 'New';
  const webhookHeadersValid = validateWebhookHeadersJson(webhookHeaders).valid;
  const webhookAuthRefValid =
    webhookAuthType === 'none' ||
    (webhookAuthType === 'bearer' && !!webhookAuthTokenRef.trim()) ||
    (webhookAuthType === 'basic' &&
      !!webhookAuthUsername.trim() &&
      !!webhookAuthPasswordRef.trim()) ||
    (webhookAuthType === 'custom_header' &&
      validateHeaderName(webhookAuthHeaderName || '') &&
      !!webhookAuthHeaderValueRef.trim());
  const webhookSigningRefValid = signingPreset === 'none' || !!webhookHmacSecretRef.trim();
  const webhookSigningHeadersValid =
    signingPreset !== 'custom' ||
    (!!signingSignatureHeader &&
      HEADER_NAME_TOKEN_PATTERN.test(signingSignatureHeader) &&
      (signingSignedContent === 'timestamp_dot_body'
        ? !!signingTimestampHeader && HEADER_NAME_TOKEN_PATTERN.test(signingTimestampHeader)
        : !signingTimestampHeader || HEADER_NAME_TOKEN_PATTERN.test(signingTimestampHeader)));
  const webhookCaBundleValid = !webhookCustomCaEnabled || isValidPemBundle(webhookCustomCaBundle);
  const webhookTimeoutNum = Number(webhookTimeoutSeconds);
  const webhookRetryCountNum = Number(webhookRetryCount);
  const webhookRetryBackoffNum = Number(webhookRetryBackoff);
  const webhookTimeoutValid =
    Number.isFinite(webhookTimeoutNum) &&
    webhookTimeoutNum >= WEBHOOK_TIMEOUT_MIN &&
    webhookTimeoutNum <= WEBHOOK_TIMEOUT_MAX;
  const webhookRetryCountValid =
    Number.isInteger(webhookRetryCountNum) &&
    webhookRetryCountNum >= WEBHOOK_RETRY_COUNT_MIN &&
    webhookRetryCountNum <= WEBHOOK_RETRY_COUNT_MAX;
  const webhookRetryBackoffValid =
    Number.isFinite(webhookRetryBackoffNum) &&
    webhookRetryBackoffNum >= WEBHOOK_RETRY_BACKOFF_MIN &&
    webhookRetryBackoffNum <= WEBHOOK_RETRY_BACKOFF_MAX;
  const webhookUrlTrimmed = webhookUrl.trim();

  const canSubmit =
    type === 'shoutrrr'
      ? !!shoutrrrUrlSecret.trim()
      : type === 'email'
        ? emailRefOverridesValid
        : type === 'outgoing_webhook'
          ? !!webhookUrlTrimmed &&
            webhookHeadersValid &&
            webhookAuthRefValid &&
            webhookSigningRefValid &&
            webhookSigningHeadersValid &&
            webhookCaBundleValid &&
            webhookTimeoutValid &&
            webhookRetryCountValid &&
            webhookRetryBackoffValid
          : pluginSchemaLoaded &&
            pluginConfigValid &&
            !destinationTypesLoading &&
            !destinationTypesError;

  return (
    <div className="space-y-3">
      <PageHeader
        titleAction={actionWord}
        titleEntity="Notification Destination"
        itemName={mode === 'edit' && notification ? notification.name : undefined}
        backTo={{ label: 'Notifications', to: '/notifications' }}
      />

      {error && (
        <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {error}
        </div>
      )}

      <form onSubmit={handleSubmit}>
        <Card>
          <CardHeader>
            <CardTitle>Destination Details</CardTitle>
          </CardHeader>
          <CardContent className="space-y-3">
            <div className="rounded-md border border-accent/20 bg-accent/5 p-4">
              <p className="text-sm text-muted-foreground">
                <strong>Notification Destinations:</strong> Configure where notifications are sent.
                Configure SMTP, Shoutrrr, and Webhook values using Jinja template syntax (
                {`{{ secret('backend://path/key') }}`} or {`{{ vars.NAME }}`}).
              </p>
            </div>

            <div className="space-x-2">
              <Label>Status:</Label>
              <BooleanSegmentedControl
                value={enabled}
                onValueChange={setEnabled}
                trueLabel="Enabled"
                falseLabel="Disabled"
                ariaLabel="Status"
              />
            </div>

            <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
              <div className="space-y-1.5" data-testid="notification-name-field">
                <Label>
                  Name <span className="text-destructive">*</span>
                </Label>
                <Input
                  type="text"
                  value={name}
                  onChange={(e) => setName(clampDisplayName(e.target.value))}
                  required
                />
              </div>

              <div className="space-y-1.5">
                <Label>Type</Label>
                <Select
                  value={type}
                  onValueChange={(v) => handleTypeChange(v as NotificationDestinationType)}
                  disabled={isEditing}
                >
                  <SelectTrigger aria-label="Destination type">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {destinationTypeOptions.length > 0 ? (
                      destinationTypeOptions.map((t) => (
                        <SelectItem key={t.destination_type} value={t.destination_type}>
                          {t.display_name}
                        </SelectItem>
                      ))
                    ) : (
                      <SelectItem value={type}>{selectedCoreType?.display_name ?? type}</SelectItem>
                    )}
                  </SelectContent>
                </Select>
                {isEditing && (
                  <p className="text-xs text-muted-foreground">
                    Type cannot be changed after creation
                  </p>
                )}
                {!isEditing && (
                  <p className="text-xs text-muted-foreground">
                    Types come from installed plugins — see{' '}
                    <Link
                      to="/settings/plugins"
                      className="text-primary underline-offset-4 hover:underline"
                    >
                      Installed Plugins
                    </Link>
                    .
                  </p>
                )}
                {destinationTypesLoading ? (
                  <p className="text-xs text-muted-foreground">
                    Loading available destination types…
                  </p>
                ) : destinationTypesError ? (
                  <p className="text-xs text-destructive">
                    Could not load destination type metadata. Core types remain selectable, but
                    plugin-backed destinations cannot be tested or saved until metadata is
                    available.
                  </p>
                ) : destinationTypesEmpty ? (
                  <p className="text-xs text-destructive">
                    No destination types were returned by the registry.
                  </p>
                ) : null}
              </div>
            </div>

            {/* Plugin-supplied destination types: schema-driven config form */}
            {isPluginType && (
              <div className="border-t border-border pt-4 space-y-3">
                {selectedTypeInfo?.description && (
                  <p className="text-sm text-muted-foreground">{selectedTypeInfo.description}</p>
                )}
                {destinationTypesLoading ? (
                  <div className="flex items-center gap-2 rounded-md border border-border bg-muted/30 px-4 py-3 text-sm text-muted-foreground">
                    <Loader2 className="h-4 w-4 animate-spin" />
                    Loading plugin configuration schema…
                  </div>
                ) : destinationTypesError ? (
                  <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
                    Plugin destination metadata is unavailable right now, so this plugin
                    configuration cannot be validated or submitted.
                  </div>
                ) : !selectedTypeInfo ? (
                  <EmptyState
                    title="Plugin type metadata unavailable"
                    description={`The selected destination type '${type}' is not currently registered, so its configuration schema cannot be rendered.`}
                    className="rounded-md border border-border py-8"
                  />
                ) : (
                  <SchemaForm
                    schema={selectedTypeInfo.config_schema as JsonSchema}
                    value={pluginConfig}
                    onChange={setPluginConfig}
                    onValidityChange={setPluginConfigErrors}
                  />
                )}
              </div>
            )}

            {/* Email Configuration */}
            {type === 'email' && (
              <div className="border-t border-border pt-4 space-y-3">
                <h4 className="text-sm font-medium text-foreground">Email Configuration</h4>
                <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                  <div className="space-y-1.5">
                    <Label>
                      To Addresses <span className="text-destructive">*</span> (comma-separated)
                    </Label>
                    <StringInputWithPicker
                      context="notification"
                      value={emailTo}
                      onChange={setEmailTo}
                      required
                    />
                  </div>
                  <div className="space-y-1.5">
                    <Label>CC Addresses (comma-separated)</Label>
                    <StringInputWithPicker
                      context="notification"
                      value={emailCc}
                      onChange={setEmailCc}
                    />
                  </div>
                </div>
                <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                  <SecretInput
                    label="From Address"
                    value={emailFrom}
                    onChange={setEmailFrom}
                    placeholder="notifications@example.com"
                    pickerContext="notification"
                    required
                  />
                </div>
                <div className="space-y-1.5">
                  <Label>SMTP Connection</Label>
                  <p className="text-xs text-muted-foreground">
                    SMTP Host and From Address are required. All fields accept template expressions.
                  </p>
                </div>
                <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                  <SecretInput
                    label="SMTP Host"
                    value={smtpHostRef}
                    onChange={setSmtpHostRef}
                    pickerContext="notification"
                    required
                  />
                  <SecretInput
                    label="SMTP Port"
                    value={smtpPortRef}
                    onChange={setSmtpPortRef}
                    placeholder="587"
                    pickerContext="notification"
                    defaultHint="587"
                  />
                  <SecretInput
                    label="SMTP Username"
                    value={smtpUsernameRef}
                    onChange={setSmtpUsernameRef}
                    pickerContext="notification"
                  />
                  <SecretInput
                    label="SMTP Password"
                    value={smtpPasswordRef}
                    onChange={setSmtpPasswordRef}
                    pickerContext="notification"
                  />
                  <SecretInput
                    label="Use TLS"
                    value={smtpUseTlsRef}
                    onChange={setSmtpUseTlsRef}
                    placeholder="false"
                    pickerContext="notification"
                    defaultHint="false"
                  />
                  <SecretInput
                    label="Use STARTTLS"
                    value={smtpUseStarttlsRef}
                    onChange={setSmtpUseStarttlsRef}
                    placeholder="true"
                    pickerContext="notification"
                    defaultHint="true"
                  />
                </div>
              </div>
            )}

            {/* Shoutrrr Configuration */}
            {type === 'shoutrrr' && (
              <div className="border-t border-border pt-4 space-y-3">
                <h4 className="text-sm font-medium text-foreground">Shoutrrr Configuration</h4>
                <p className="text-xs text-muted-foreground">
                  Shoutrrr supports Discord, Slack, Teams, Telegram, and more. Provide the
                  destination URL using a template expression (
                  {`{{ secret('backend://path/key') }}`}).
                </p>
                <SecretInput
                  label="Shoutrrr URL"
                  value={shoutrrrUrlSecret}
                  onChange={setShoutrrrUrlSecret}
                  pickerContext="notification"
                  required
                />
              </div>
            )}

            {/* Outgoing Webhook Configuration */}
            {type === 'outgoing_webhook' && (
              <div className="border-t border-border pt-4 space-y-3">
                <h4 className="text-sm font-medium text-foreground">
                  Outgoing Webhook Configuration
                </h4>
                <p className="text-xs text-muted-foreground">
                  Send HTTP requests to arbitrary endpoints. Sensitive values accept template
                  expressions ({`{{ secret('backend://path/key') }}`}).
                </p>

                {/* Endpoint */}
                <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                  <div className="space-y-1.5" data-testid="webhook-url-field">
                    <Label>
                      Endpoint URL <span className="text-destructive">*</span>
                    </Label>
                    <StringInputWithPicker
                      context="notification"
                      value={webhookUrl}
                      onChange={setWebhookUrl}
                      required
                    />
                    <p className="text-xs text-muted-foreground">
                      Accepts a direct URL, a template/secret reference, or a combination. The final
                      URL is resolved and validated when you test or send the webhook.
                    </p>
                  </div>
                  <div className="space-y-1.5">
                    <Label>HTTP Method</Label>
                    <Select
                      value={webhookMethod}
                      onValueChange={(v) => setWebhookMethod(v as 'POST' | 'PUT')}
                    >
                      <SelectTrigger>
                        <SelectValue />
                      </SelectTrigger>
                      <SelectContent>
                        <SelectItem value="POST">POST</SelectItem>
                        <SelectItem value="PUT">PUT</SelectItem>
                      </SelectContent>
                    </Select>
                  </div>
                </div>

                {/* Headers & Payload */}
                <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                  <div className="space-y-1.5">
                    <div className="flex items-center justify-between">
                      <Label>Custom Headers (JSON)</Label>
                      <VariablePicker
                        context="notification"
                        onInsert={(text) => {
                          const { value, cursorPos } = insertAtCursor(
                            webhookHeadersRef.current,
                            webhookHeaders,
                            text,
                          );
                          setWebhookHeaders(value);
                          requestAnimationFrame(() => {
                            webhookHeadersRef.current?.setSelectionRange(cursorPos, cursorPos);
                            webhookHeadersRef.current?.focus();
                          });
                        }}
                      />
                    </div>
                    <Textarea
                      ref={webhookHeadersRef}
                      value={webhookHeaders}
                      onChange={(e) => setWebhookHeaders(e.target.value)}
                      rows={3}
                    />
                    {webhookHeadersError ? (
                      <p className="text-xs text-destructive">{webhookHeadersError}</p>
                    ) : (
                      <p className="text-xs text-muted-foreground">
                        JSON object of key-value header pairs
                      </p>
                    )}
                  </div>
                  <div className="space-y-1.5">
                    <div
                      className="flex items-center justify-between"
                      data-testid="payload-template-field"
                    >
                      <Label>Payload Template</Label>
                      <VariablePicker
                        context="destination_message"
                        onInsert={(text) => {
                          const { value, cursorPos } = insertAtCursor(
                            payloadTemplateRef.current,
                            webhookPayloadTemplate || WEBHOOK_PAYLOAD_DEFAULT,
                            text,
                          );
                          setWebhookPayloadTemplate(value === WEBHOOK_PAYLOAD_DEFAULT ? '' : value);
                          requestAnimationFrame(() => {
                            payloadTemplateRef.current?.setSelectionRange(cursorPos, cursorPos);
                            payloadTemplateRef.current?.focus();
                          });
                        }}
                      />
                    </div>
                    <Textarea
                      ref={payloadTemplateRef}
                      value={webhookPayloadTemplate || WEBHOOK_PAYLOAD_DEFAULT}
                      onChange={(e) =>
                        setWebhookPayloadTemplate(
                          e.target.value === WEBHOOK_PAYLOAD_DEFAULT ? '' : e.target.value,
                        )
                      }
                      rows={3}
                    />
                    <p className="text-xs text-muted-foreground">
                      Defaults to a JSON envelope of the rendered {'{{ title }}'} / {'{{ body }}'}.
                      Edit to customize; {'{{ title }}'} / {'{{ body }}'} are substituted into the
                      payload.
                    </p>
                  </div>
                </div>

                {/* Timeout & Retry */}
                <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
                  <div className="space-y-1.5">
                    <Label>Timeout (seconds)</Label>
                    <Input
                      type="number"
                      min={1}
                      max={300}
                      value={webhookTimeoutSeconds}
                      onChange={(e) => setWebhookTimeoutSeconds(e.target.value)}
                    />
                  </div>
                  <div className="space-y-1.5">
                    <Label>Retry Count</Label>
                    <Input
                      type="number"
                      min={0}
                      max={10}
                      value={webhookRetryCount}
                      onChange={(e) => setWebhookRetryCount(e.target.value)}
                    />
                  </div>
                  <div className="space-y-1.5">
                    <Label>Retry Backoff (seconds)</Label>
                    <Input
                      type="number"
                      min={0}
                      max={60}
                      value={webhookRetryBackoff}
                      onChange={(e) => setWebhookRetryBackoff(e.target.value)}
                    />
                  </div>
                </div>

                {/* Authentication */}
                <div className="border-t border-border pt-4 space-y-3">
                  <h4 className="text-sm font-medium text-foreground">Authentication</h4>
                  <div className="space-y-1.5">
                    <Label>Auth Type</Label>
                    <Select
                      value={webhookAuthType}
                      onValueChange={(v) =>
                        setWebhookAuthType(v as 'none' | 'bearer' | 'basic' | 'custom_header')
                      }
                    >
                      <SelectTrigger>
                        <SelectValue />
                      </SelectTrigger>
                      <SelectContent>
                        <SelectItem value="none">None</SelectItem>
                        <SelectItem value="bearer">Bearer Token</SelectItem>
                        <SelectItem value="basic">Basic Auth</SelectItem>
                        <SelectItem value="custom_header">Custom Header</SelectItem>
                      </SelectContent>
                    </Select>
                  </div>

                  {webhookAuthType === 'bearer' && (
                    <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                      <SecretInput
                        label="Bearer Token Secret"
                        value={webhookAuthTokenRef}
                        onChange={setWebhookAuthTokenRef}
                        pickerContext="notification"
                        required
                        helpText={'Provide a {{ secret(...) }} reference.'}
                      />
                    </div>
                  )}

                  {webhookAuthType === 'basic' && (
                    <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                      <div className="space-y-1.5">
                        <Label>
                          Username <span className="text-destructive">*</span>
                        </Label>
                        <StringInputWithPicker
                          context="notification"
                          value={webhookAuthUsername}
                          onChange={setWebhookAuthUsername}
                        />
                      </div>
                      <SecretInput
                        label="Password Secret"
                        value={webhookAuthPasswordRef}
                        onChange={setWebhookAuthPasswordRef}
                        pickerContext="notification"
                        required
                        helpText={'Provide a {{ secret(...) }} reference.'}
                      />
                    </div>
                  )}

                  {webhookAuthType === 'custom_header' && (
                    <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                      <div className="space-y-1.5">
                        <Label>
                          Header Name <span className="text-destructive">*</span>
                        </Label>
                        <Input
                          type="text"
                          value={webhookAuthHeaderName}
                          onChange={(e) => setWebhookAuthHeaderName(e.target.value)}
                          required
                        />
                      </div>
                      <SecretInput
                        label="Header Value Secret"
                        value={webhookAuthHeaderValueRef}
                        onChange={setWebhookAuthHeaderValueRef}
                        pickerContext="notification"
                        required
                        helpText={'Provide a {{ secret(...) }} reference.'}
                      />
                    </div>
                  )}

                  <div className="space-y-3">
                    <Label>Request Signing</Label>
                    <Select
                      value={signingPreset}
                      onValueChange={(v) => {
                        const preset = v as SigningPreset;
                        setSigningPreset(preset);
                        if (preset === 'none') {
                          setWebhookHmacSecretRef('');
                        } else if (preset !== 'custom') {
                          const p = SIGNING_PRESETS[preset];
                          setSigningSignatureHeader(p.signature_header);
                          setSigningTimestampHeader(p.timestamp_header ?? '');
                          setSigningSignedContent(
                            p.signed_content as 'body' | 'timestamp_dot_body',
                          );
                          setSigningPrefix(p.prefix);
                        }
                      }}
                    >
                      <SelectTrigger>
                        <SelectValue />
                      </SelectTrigger>
                      <SelectContent>
                        <SelectItem value="none">None</SelectItem>
                        <SelectItem value="generic_hmac">
                          HMAC — Generic (X-Webhook-Signature)
                        </SelectItem>
                        <SelectItem value="hegemony_compatible">
                          HMAC — Hegemony-compatible (X-Hegemony-Signature + Timestamp)
                        </SelectItem>
                        <SelectItem value="github">HMAC — GitHub (X-Hub-Signature-256)</SelectItem>
                        <SelectItem value="custom">HMAC — Custom</SelectItem>
                      </SelectContent>
                    </Select>
                    <p className="text-xs text-muted-foreground">
                      HMAC-SHA256 request signing. Presets configure the signature header, timestamp
                      header, and signed content format.
                    </p>

                    {signingPreset !== 'none' && (
                      <div className="space-y-3">
                        <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                          <SecretInput
                            label="Signing Secret"
                            value={webhookHmacSecretRef}
                            onChange={setWebhookHmacSecretRef}
                            pickerContext="notification"
                            required
                            helpText={'Provide a {{ secret(...) }} reference.'}
                          />
                        </div>

                        {signingPreset !== 'custom' && (
                          <div className="rounded-md border border-accent/20 bg-accent/5 p-3 text-xs text-muted-foreground space-y-1">
                            <p>
                              <strong>Signature header:</strong> {signingSignatureHeader}
                            </p>
                            {signingTimestampHeader && (
                              <p>
                                <strong>Timestamp header:</strong> {signingTimestampHeader}
                              </p>
                            )}
                            <p>
                              <strong>Signed content:</strong>{' '}
                              {signingSignedContent === 'timestamp_dot_body'
                                ? '"<timestamp>.<body>"'
                                : 'request body'}
                            </p>
                            {signingPrefix && (
                              <p>
                                <strong>Prefix:</strong> <code>{signingPrefix}</code>
                              </p>
                            )}
                          </div>
                        )}

                        {signingPreset === 'custom' && (
                          <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                            <div className="space-y-1.5">
                              <Label>
                                Signature Header <span className="text-destructive">*</span>
                              </Label>
                              <Input
                                type="text"
                                value={signingSignatureHeader}
                                onChange={(e) => setSigningSignatureHeader(e.target.value)}
                                placeholder="X-Webhook-Signature"
                                required
                              />
                            </div>
                            <div className="space-y-1.5">
                              <Label>Timestamp Header</Label>
                              <Input
                                type="text"
                                value={signingTimestampHeader}
                                onChange={(e) => setSigningTimestampHeader(e.target.value)}
                                placeholder="X-Webhook-Timestamp (optional)"
                              />
                            </div>
                            <div className="space-y-1.5">
                              <Label>Signed Content</Label>
                              <Select
                                value={signingSignedContent}
                                onValueChange={(v) =>
                                  setSigningSignedContent(v as 'body' | 'timestamp_dot_body')
                                }
                              >
                                <SelectTrigger>
                                  <SelectValue />
                                </SelectTrigger>
                                <SelectContent>
                                  <SelectItem value="body">Request body</SelectItem>
                                  <SelectItem value="timestamp_dot_body">
                                    Timestamp + body (&quot;ts.body&quot;)
                                  </SelectItem>
                                </SelectContent>
                              </Select>
                            </div>
                            <div className="space-y-1.5">
                              <Label>Signature Prefix</Label>
                              <Input
                                type="text"
                                value={signingPrefix}
                                onChange={(e) => setSigningPrefix(e.target.value)}
                                placeholder="sha256= (optional)"
                              />
                            </div>
                          </div>
                        )}
                      </div>
                    )}
                  </div>
                </div>

                {/* TLS / Certificate Trust */}
                <div className="border-t border-border pt-4 space-y-3">
                  <h4 className="text-sm font-medium text-foreground">TLS / Certificate Trust</h4>
                  <div className="space-x-2">
                    <Label>Verify TLS:</Label>
                    <BooleanSegmentedControl
                      value={webhookVerifyTls}
                      onValueChange={setWebhookVerifyTls}
                      trueLabel="Enabled"
                      falseLabel="Disabled"
                      ariaLabel="TLS Verification"
                    />
                  </div>
                  {!webhookVerifyTls && (
                    <div className="rounded-md border border-yellow-500/30 bg-yellow-500/10 px-4 py-3 text-sm text-yellow-600 dark:text-yellow-400">
                      ⚠️ TLS verification is disabled. This makes the connection vulnerable to
                      man-in-the-middle attacks. Only disable for testing or trusted internal
                      networks.
                    </div>
                  )}

                  <div className="space-x-2">
                    <Label>Custom CA Bundle:</Label>
                    <BooleanSegmentedControl
                      value={webhookCustomCaEnabled}
                      onValueChange={setWebhookCustomCaEnabled}
                      trueLabel="Enabled"
                      falseLabel="Disabled"
                      ariaLabel="Custom CA Bundle"
                    />
                  </div>
                  {webhookCustomCaEnabled && (
                    <div className="space-y-1.5">
                      <Label>
                        CA Bundle (PEM) <span className="text-destructive">*</span>
                      </Label>
                      <Textarea
                        value={webhookCustomCaBundle}
                        onChange={(e) => setWebhookCustomCaBundle(e.target.value)}
                        placeholder="-----BEGIN CERTIFICATE-----&#10;...&#10;-----END CERTIFICATE-----"
                        rows={6}
                        className="font-mono text-xs"
                      />
                      {webhookCustomCaBundle && !isValidPemBundle(webhookCustomCaBundle) && (
                        <p className="text-xs text-destructive">
                          CA bundle must contain valid PEM-encoded certificate(s) with matching
                          BEGIN/END markers
                        </p>
                      )}
                    </div>
                  )}
                </div>
              </div>
            )}

            {/* Message overrides — optional, common to every destination type */}
            <div className="border-t border-border pt-4 space-y-3">
              <div>
                <h3 className="text-sm font-medium">Message (optional)</h3>
                <p className="text-xs text-muted-foreground">
                  Override the message for this destination. Both default to the flow&apos;s
                  notification templates ({'{{ title }}'} / {'{{ body }}'}).
                </p>
              </div>
              <div className="space-y-1.5">
                <Label>Title template</Label>
                <StringInputWithPicker
                  context="destination_message"
                  value={messageTitle || TITLE_PASSTHROUGH_DEFAULT}
                  onChange={(v) => setMessageTitle(v === TITLE_PASSTHROUGH_DEFAULT ? '' : v)}
                />
              </div>
              <div className="space-y-1.5">
                <Label>Body template</Label>
                <Textarea
                  value={messageBody || BODY_PASSTHROUGH_DEFAULT}
                  onChange={(e) =>
                    setMessageBody(
                      e.target.value === BODY_PASSTHROUGH_DEFAULT ? '' : e.target.value,
                    )
                  }
                  rows={4}
                />
              </div>
            </div>

            {/* Actions */}
            <div className="flex gap-2 pt-4 border-t border-border">
              <Button type="button" variant="secondary" onClick={() => navigate(cancelPath)}>
                Cancel
              </Button>
              <Button
                type="button"
                variant="outline"
                onClick={handleTestFromForm}
                disabled={testingForm || !canSubmit}
              >
                {testingForm ? (
                  <>
                    <Loader2 className="h-4 w-4 animate-spin mr-2" />
                    Testing...
                  </>
                ) : (
                  <>
                    <Send className="h-4 w-4 mr-2" />
                    Test
                  </>
                )}
              </Button>
              <Button type="submit" disabled={saving || !canSubmit || (isEditing && !isDirty)}>
                {saving ? 'Saving...' : isEditing ? 'Update' : 'Create'}
              </Button>
            </div>

            {testResult && (
              <div
                className={`text-sm mt-2 ${testResult.ok ? 'text-green-500' : 'text-destructive'}`}
              >
                {testResult.ok ? (
                  <span className="flex items-center gap-1">
                    <CheckCircle className="h-4 w-4" /> Test notification sent successfully
                  </span>
                ) : (
                  <span className="flex items-center gap-1">
                    <XCircle className="h-4 w-4" /> {testResult.error}
                  </span>
                )}
              </div>
            )}
          </CardContent>
        </Card>
      </form>

      <UnsavedChangesDialog blocker={blocker} />
    </div>
  );
}
