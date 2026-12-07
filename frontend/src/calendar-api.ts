import { request, send } from './api';

export type CalendarAccess = { manage_work_calendar: boolean };
export type CalendarException = {
  day: string;
  kind: 'holiday' | 'workday';
  note: string;
  updated_at: string;
};
export type CalendarData = {
  review_sla_days: number;
  exceptions: CalendarException[];
};

const base = '/admin/calendar';

export const calendarApi = {
  access: (signal: AbortSignal) => request<CalendarAccess>(`${base}/access`, { signal }),
  get: (signal: AbortSignal) => request<CalendarData>(base, { signal }),
  updateSettings: (accountId: string, review_sla_days: number, reason: string) =>
    send<CalendarData>(`${base}/settings`, { review_sla_days, reason }, { accountId, method: 'PATCH' }),
  upsertException: (accountId: string, day: string, kind: 'holiday' | 'workday', note: string, reason: string) =>
    send<CalendarData>(`${base}/exceptions/${encodeURIComponent(day)}`, { kind, note, reason }, { accountId, method: 'PUT' }),
  deleteException: (accountId: string, day: string, reason: string) =>
    send<CalendarData>(`${base}/exceptions/${encodeURIComponent(day)}`, { reason }, { accountId, method: 'DELETE' }),
};
