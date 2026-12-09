import type { RuleDetail, RuleOptions, RuleRelease, RulesIndex } from './quality-rule-types';
import type { BatchDraft, ConfirmedRequirement, RequirementSummary } from './DataBatchCard';

export type Account = {
  id: string;
  username: string;
  active: boolean;
  pending_enrollment: boolean;
  must_change_password: boolean;
  roles: string[];
};

export type Access = 'read' | 'contribute';
export type Sensitivity = 'public' | 'internal' | 'restricted';
export type Project = { code: string; name: string; access: Access };
export type ProjectField = { id: string; code: string; label: string; sensitivity: Sensitivity };
export type AdminProject = { code: string; name: string; fields: ProjectField[] };
export type AssetVersions = { asset_code: string; label: string; versions: string[] };
export type AssetPreviewRow = { row_ref: string; values: Record<string, string | number | null> };
export type AssetPreview = {
  sampling: 'round_robin' | 'stable_id';
  columns: { code: string; label: string }[];
  rows: AssetPreviewRow[];
};

export type GrantKind = 'role' | 'permission' | 'project' | 'field';
export type Grant = { kind: GrantKind; value: string; access: Access | null };
export type GrantChange = {
  account_id: string;
  kind: GrantKind;
  value: string;
  access?: Access;
  enabled: boolean;
  reason: string;
};

export const sessionEvent = 'cxo:session';

export class ApiError extends Error {
  constructor(readonly status: number, readonly code: string, message: string) {
    super(message);
  }
}

export function errorMessage(error: unknown) {
  return error instanceof ApiError ? error.message : '无法连接 API，请稍后重试。';
}

export async function request<T>(path: string, options: RequestInit = {}): Promise<T> {
  const headers = new Headers(options.headers);
  headers.set('Accept', 'application/json');
  if (typeof options.body === 'string' && !headers.has('Content-Type')) headers.set('Content-Type', 'application/json');
  const response = await fetch(`/api/v1${path}`, {
    ...options,
    credentials: 'same-origin',
    cache: 'no-store',
    headers,
  });
  if (response.status === 204) return undefined as T;

  const body = await response.json().catch((error: unknown) => {
    if (options.signal?.aborted) throw error;
    return null;
  });
  if (!response.ok) {
    const code = typeof body?.code === 'string' ? body.code : '';
    const message = typeof body?.message === 'string' ? body.message : 'API 请求失败，请稍后重试。';
    const identityChanged = ['authentication_required', 'password_change_required', 'session_changed'].includes(code);
    if (path !== '/auth/me' && identityChanged && !options.signal?.aborted) {
      window.dispatchEvent(new CustomEvent<ApiError>(sessionEvent, { detail: new ApiError(response.status, code, message) }));
    }
    throw new ApiError(response.status, code, message);
  }
  if (body === null) throw new ApiError(response.status, '', 'API 返回格式异常，请稍后重试。');
  return body as T;
}

export function send<T>(path: string, body: object, options: { accountId?: string; method?: string } = {}) {
  return request<T>(path, {
    method: options.method ?? 'POST', body: JSON.stringify(body),
    headers: options.accountId ? { 'X-CXO-Account': options.accountId } : undefined,
  });
}

export const api = {
  maintenanceStatus: (signal: AbortSignal) =>
    request<{
      state: 'normal' | 'draining' | 'backup' | 'retired';
      recovery?: {
        access: 'pending' | 'reviewed';
        billing: 'pending' | 'reviewed';
        reconfigure_external_credentials: boolean;
        unavailable_features: string[];
      };
    }>('/maintenance/status', { signal }),
  me: (signal: AbortSignal) => request<Account>('/auth/me', { signal }),
  login: (username: string, password: string) => send<Account>('/auth/login', { username, password }),
  changePassword: (accountId: string, current_password: string, new_password: string) =>
    send<Account>('/auth/password', { current_password, new_password }, { accountId }),
  logout: (accountId: string) => request<void>('/auth/logout', { method: 'POST', headers: { 'X-CXO-Account': accountId } }),
  projects: (signal: AbortSignal) => request<Project[]>('/projects', { signal }),
  assets: (project_code: string, signal: AbortSignal) =>
    request<AssetVersions[]>(`/assets?${new URLSearchParams({ project_code })}`, { signal }),
  assetPreview: (asset: string, project_code: string, version: string, signal: AbortSignal) =>
    request<AssetPreview>(`/assets/${encodeURIComponent(asset)}/preview?${new URLSearchParams({ project_code, version })}`, { signal }),
  batchCards: (signal: AbortSignal) => request<RequirementSummary[]>('/requirements', { signal }),
  createBatchCard: (accountId: string, project_codes: string[], goal: string) =>
    send<BatchDraft>('/requirements', { project_codes, fields: { goal }, requires_data_batch: true }, { accountId }),
  batchCard: (id: string, anomalies: boolean, signal: AbortSignal) =>
    request<BatchDraft>(`/requirements/${encodeURIComponent(id)}/draft?include_anomalies=${anomalies}`, { signal }),
  selectDataBatch: (accountId: string, id: string, revision: number, batch_id: string) =>
    send<BatchDraft>(`/requirements/${encodeURIComponent(id)}/draft/data-batch`, { revision, batch_id }, { accountId, method: 'PUT' }),
  confirmBatchCard: (accountId: string, id: string, revision: number) =>
    send<ConfirmedRequirement>(`/requirements/${encodeURIComponent(id)}/confirm`, { revision }, { accountId }),
  confirmedBatchCard: (id: string, version: number, signal: AbortSignal) =>
    request<ConfirmedRequirement>(`/requirements/${encodeURIComponent(id)}/versions/${version}`, { signal }),
  accounts: (signal: AbortSignal) => request<Account[]>('/admin/accounts', { signal }),
  createAccount: (accountId: string, body: { username: string; reason: string }) =>
    send<Account>('/admin/accounts', body, { accountId }),
  changeAccount: (accountId: string, id: string, active: boolean, reason: string) =>
    send<Account>(`/admin/accounts/${encodeURIComponent(id)}`, { active, reason }, { accountId, method: 'PATCH' }),
  adminProjects: (signal: AbortSignal) => request<AdminProject[]>('/admin/projects', { signal }),
  createProject: (accountId: string, body: { code: string; name: string; reason: string }) =>
    send<AdminProject>('/admin/projects', body, { accountId }),
  createField: (accountId: string, project: string, body: { code: string; label: string; sensitivity: Sensitivity; reason: string }) =>
    send<ProjectField>(`/admin/projects/${encodeURIComponent(project)}/fields`, body, { accountId }),
  grants: (id: string, signal: AbortSignal) =>
    request<Grant[]>(`/admin/grants?${new URLSearchParams({ account_id: id })}`, { signal }),
  changeGrant: (accountId: string, body: GrantChange) => send<void>('/admin/grants', body, { accountId }),
  qualityRules: (signal: AbortSignal) => request<RulesIndex[]>('/admin/quality-rules', { signal }),
  qualityRule: (asset: string, code: string, signal: AbortSignal) =>
    request<RuleDetail>(`/admin/quality-rules/${encodeURIComponent(asset)}/${encodeURIComponent(code)}`, { signal }),
  qualityRuleOptions: (asset: string, version: string, project_code: string, target: string | undefined, signal: AbortSignal) =>
    request<RuleOptions>(`/admin/quality-rules/options?${new URLSearchParams({ asset, version, project_code, ...(target ? { target_asset: target } : {}) })}`, { signal }),
  qualityRuleRelease: (asset: string, code: string, version: number, signal: AbortSignal) =>
    request<RuleRelease>(`/admin/quality-rules/${encodeURIComponent(asset)}/${encodeURIComponent(code)}/releases/${version}`, { signal }),
  qualityRuleAction: (accountId: string, asset: string, code: string, action: string, payload: object) =>
    send(`/admin/quality-rules/${encodeURIComponent(asset)}/${encodeURIComponent(code)}/${action}`, payload,
      { accountId, method: action === 'draft' ? 'PUT' : 'POST' }),
};
