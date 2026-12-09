import { request, send } from './api';
import type { LifecycleAction } from './diagnosis-lifecycle';
import type { FitDimension } from './solution-fit';

export const diagnosisRoot = '/diagnosis';
export type Mode = 'qa' | 'diagnosis' | 'clarify';
export type Material = { id: string; filename: string; version_no: number; project_code: string; download_url: string };
export type ProjectChoice = { code: string; name: string; customer_code: string | null };
export type Options = { projects: ProjectChoice[]; attachments: Material[] };
type Priority = 'required' | 'negotiable';
export type Audience = {
  id: string; audience: string; project_codes: string[]; customer_codes: string[]; scope: string;
  grain: string | null; priority: Priority | null; suggested_priority: Priority;
};
export type Item = { id: string; text: string; assets: string[]; priority: Priority | null; suggested_priority: Priority; fit_dimension?: string; min_sources?: 1 | 2 };
export type Quality = { operations: string[]; authoritative_system: string; unknowns: string; other: string };
export type Period = { kind: 'month' | 'quarter' | 'custom'; value: string; start?: string; end?: string };
export type Card = {
  goal: string; audience_context: string; project_codes: string[]; scope_text: string; across_projects: boolean | null;
  data_categories: string[]; expected_outputs: string[]; audiences: Audience[]; items: Item[]; quality: Quality;
  multiple_customers: boolean; customer_codes: string[]; needs_quality_check: boolean; needs_delivery_rate: boolean;
  period: Period | null; batch_id: string | null;
  fit_exclusions: FitDimension[];
};
export type Source = { kind: 'manual' | 'dialogue' | 'attachment' | 'session' | 'version'; quote?: string };
export type Conflict = { field: keyof Card; quote: string; kind?: 'production_scope' };
export type Resolution = 'keep' | 'replace' | 'audience_only' | 'include_projects';
type Batch = { batch_id: string; title: string; kind: 'ordinary' | 'anomaly'; business_as_of: string };
export type Clarification = { id: string; text: string; reply: string | null };
export type BasisPause = {
  kind: 'rule_hit' | 'applicability_pending';
  title: string;
  rule_id?: string;
  rule_code?: string;
  rule_version?: number;
  matched_fields?: string[];
  missing_fields?: string[];
  question?: string | null;
  summary?: string;
  paused_at?: string;
  last_unresolved_reply?: string;
  in_flight_results?: { step: string; is_summary: boolean; received_at: string; report_blocked?: boolean }[];
};
export type Task = {
  id: string; requirement_id: string; requirement_version_id: string; version_no: number; state: string;
  data_batch_id: string | null; clarification: Clarification | null; clarifications: Clarification[];
  reason?: string | null;
  basis_pause?: BasisPause | null;
};
export type Intake = {
  id: string; revision: number; base_version_no: number | null; qa_session_id: string | null;
  card: Card; provenance: Partial<Record<keyof Card, Source>>;
  conflicts: Conflict[]; attachments: Material[]; attachments_changed: boolean; attachments_outside_scope: boolean;
  messages: string[]; missing: (keyof Card)[];
  batches: { current: Batch | null; selected: Batch | null; options: Batch[]; anomalies: Batch[]; selection_unavailable: boolean } | null;
  task: Task | null; submitted: boolean; removed_progress: { from: number; to: number } | null;
};
export type Summary = { id: string; goal: string; created_at: string; submitted: boolean };

export const loadOptions = (signal: AbortSignal) => request<Options>(`${diagnosisRoot}/options`, { signal });
export const loadIntakes = (signal: AbortSignal) => request<Summary[]>(`${diagnosisRoot}/intakes`, { signal });
export function startIntake(accountId: string, text: string, qaSessionId?: string) {
  return send<Intake>(`${diagnosisRoot}/intakes`, { text, qa_session_id: qaSessionId }, { accountId });
}
export function changeDiagnosisState(accountId: string, taskId: string, action: LifecycleAction) {
  return send<Task>(`/diagnoses/${encodeURIComponent(taskId)}/${action}`, {}, { accountId });
}
export function clarifyRuleApplicability(accountId: string, taskId: string, reply: string) {
  return send<Task>(`/diagnoses/${encodeURIComponent(taskId)}/clarify-rule`, { reply }, { accountId });
}
export function uploadMaterial(accountId: string, project: string, file: File) {
  return request<Material>(`/documents?${new URLSearchParams({ project_code: project, filename: file.name })}`, {
    method: 'POST', body: file, headers: { 'X-CXO-Account': accountId, 'Content-Type': file.type || 'application/octet-stream' },
  });
}
