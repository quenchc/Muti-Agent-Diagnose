import { request, send } from './api';

export type BudgetAccess = { manage_budget: boolean; raise_task_limit: boolean };

export type BudgetCall = {
  call_id: string;
  attempt: number;
  scope: string;
  dispatched_at: string;
  status: string;
  reserved: string;
  provider_response_id: string | null;
  usage: { input_tokens: number; cached_tokens: number; output_tokens: number } | null;
};

export type BudgetPriceInput = {
  source_url: string;
  effective_from: string;
  effective_until: string | null;
  peak_cached: string;
  peak_uncached: string;
  peak_output: string;
  off_peak_cached: string;
  off_peak_uncached: string;
  off_peak_output: string;
  reason: string;
};

export type BudgetPrice = Omit<BudgetPriceInput, 'reason'> & { id: number; model: string };

type BudgetMonth = {
  month: string;
  current_month: string;
  limit: string;
  actual: string;
  reserved: string;
  pending: string;
  available: string;
  alert: 80 | 95 | null;
  reconciliation: BudgetCall[];
  next_offset: number | null;
  prices: BudgetPrice[];
};

type DiagnosisBudget = { id: string; state: string; limit: string; actual: string; reserved: string; attempts: number };
export type LimitChange = { limit: string; reason: string };

const base = '/admin/budget';
const diagnosisPath = (id: string) => `${base}/diagnoses/${encodeURIComponent(id)}`;

export const budgetApi = {
  access: (signal: AbortSignal) => request<BudgetAccess>(`${base}/access`, { signal }),
  month: (month: string | undefined, offset: number, signal: AbortSignal) => {
    const query = new URLSearchParams(month ? { month } : {});
    if (offset) query.set('offset', String(offset));
    return request<BudgetMonth>(query.size ? `${base}?${query}` : base, { signal });
  },
  updateMonth: (accountId: string, month: string, expected_limit: string, change: LimitChange) =>
    send(base, { ...change, month, expected_limit }, { accountId, method: 'PATCH' }),
  reconcile: (accountId: string, callId: string, attempt: number, body: { actual: string; evidence: string }) =>
    send(`${base}/reconcile/${encodeURIComponent(callId)}/${attempt}`, body, { accountId }),
  savePrice: (accountId: string, body: BudgetPriceInput) => send(`${base}/prices`, body, { accountId }),
  diagnosis: (id: string, signal: AbortSignal) => request<DiagnosisBudget>(diagnosisPath(id), { signal }),
  raiseDiagnosis: (accountId: string, id: string, expected_limit: string, change: LimitChange) =>
    send(diagnosisPath(id), { ...change, expected_limit }, { accountId, method: 'PATCH' }),
};
