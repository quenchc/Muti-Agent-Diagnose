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

async function request<T>(path: string, options: RequestInit = {}): Promise<T> {
  const headers = new Headers(options.headers);
  headers.set('Accept', 'application/json');
  if (options.body) headers.set('Content-Type', 'application/json');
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

function send<T>(path: string, body: object, options: { accountId?: string; method?: string } = {}) {
  return request<T>(path, {
    method: options.method ?? 'POST', body: JSON.stringify(body),
    headers: options.accountId ? { 'X-CXO-Account': options.accountId } : undefined,
  });
}

export const api = {
  me: (signal: AbortSignal) => request<Account>('/auth/me', { signal }),
  login: (username: string, password: string) => send<Account>('/auth/login', { username, password }),
  changePassword: (accountId: string, current_password: string, new_password: string) =>
    send<Account>('/auth/password', { current_password, new_password }, { accountId }),
  logout: (accountId: string) => request<void>('/auth/logout', { method: 'POST', headers: { 'X-CXO-Account': accountId } }),
  projects: (signal: AbortSignal) => request<Project[]>('/projects', { signal }),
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
};
