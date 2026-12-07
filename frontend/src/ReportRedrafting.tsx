import { Alert, Button, Empty, Select, Space, Tag } from 'antd';
import { useCallback, useState } from 'react';
import { errorMessage, request, send } from './api';
import { diagnosisRoot } from './diagnosis-api';
import type { Audience, Intake } from './diagnosis-api';
import type { GovernanceEvaluation } from './governance-api';
import { GovernanceSummary } from './GovernanceSummary';
import { useResource } from './resources';
import { SolutionFitMatrix } from './SolutionFitMatrix';
import type { FitScope, SolutionFit } from './solution-fit';
import { LoadFailure, Loading, PageHeading } from './ui';

type ReportVersion = {
  report_id: string; version_no: number; requirement_version_no: number; created_at: string; goal: string;
};
type SourceResolution = {
  topic: string;
  fact_key: string;
  project_code: string;
  state: 'confirmed' | 'conflict' | 'needs_verification' | 'no_result';
  reason: string;
  verification_target: string | null;
  unverified_claim?: {
    status_label: string;
    statement: string;
    presentation: string;
    document_version: number | null;
    filename: string | null;
    location: { region_id?: string; start?: number; end?: number; excerpt?: string; read_url?: string };
    applicable_scope: { project_code: string; system_code?: string | null; valid_from: string; valid_until?: string | null };
    verification_basis: string;
    verifier: string | null;
    verifier_label: string;
    guardrails: string;
  } | null;
  rule_versions: (string | { id: string; topic: string; version_no: number; reason: string; published_at?: string | null })[];
  adopted: { id: string; source_kind: string; value: string; citation: { filename?: string; version_no?: number; region_id?: string; read_url?: string } }[];
};
type BasisImpactEntry = {
  id: string;
  source_kind: 'governance_rule' | 'clause_mapping';
  rule_code: string | null;
  rule_version: number | null;
  mapping_revision_no: number | null;
  verdict: 'hit' | 'needs_verification' | 'excluded' | 'needs_rediagnosis' | 'needs_check' | 'preserved';
  summary: string;
  created_at: string;
};
type BasisImpacts = {
  needs_rediagnosis: boolean;
  needs_check: boolean;
  original_review_status: string | null;
  original_review_closed_at: string | null;
  current: BasisImpactEntry[];
  history: BasisImpactEntry[];
};
type ReportRows = {
  report_id: string; version_no: number; requirement_version_no: number; summary: string | null;
  rows: { row: Audience; finding: string | null; can_redraft: boolean }[];
  solution_fit?: SolutionFit;
  targeted_lookup?: TargetedLookup;
  lookup_sources?: LookupSources;
  governance?: GovernanceEvaluation;
  source_resolutions?: SourceResolution[];
  basis_impacts?: BasisImpacts;
};
type LookupGap = { label: string; number: string | null; scope: FitScope | null; candidate: string | null;
  expert: 'solutions' | 'compliance' | 'assets' };
type ClauseRef = { kind: 'clause'; version_id: string; region_id: string };
type LookupFinding = { status: 'unknown' | 'partial' | 'conflict' | 'verified' | 'unsupported'; value: string | null; source_count: number;
  evidence: (ClauseRef | { kind: 'asset' | 'quality_check' })[] };
type LookupSources = Record<string, { label: string; url: string }>;
type TargetedLookup = {
  stop_reason: 'sufficient' | 'no_progress' | 'budget' | 'round_limit';
  history: { round: number; target: LookupGap; before: LookupFinding; after: LookupFinding; inspected?: ClauseRef[];
    change: 'fact_verified' | 'conflict_resolved' | 'candidate_excluded' | 'scope_narrowed' | 'independent_source' | null }[];
  unresolved: LookupGap[];
  verified_policies?: { target: LookupGap; finding: LookupFinding }[];
  clarification: string | null;
};
type Plan = {
  status: 'proposed' | 'refreshed' | 'conflict' | 'applied';
  reasons: string[];
  report_version_no: number;
  report_requirement_version: number;
  latest_requirement_version: number;
  draft: Intake;
  removed: Audience | null;
  retained_summary: Audience | null;
};

const loadReports = (signal: AbortSignal) => request<ReportVersion[]>(`${diagnosisRoot}/report-versions`, { signal });
const grains: Record<string, string> = { summary: '汇总', project_detail: '项目明细', record_detail: '记录明细' };
const keyFor = ({ report_id, version_no }: ReportVersion) => `${report_id}/versions/${version_no}`;

export function ReportRedrafting({ accountId, onDraft }: { accountId: string; onDraft: (id: string) => void }) {
  const reports = useResource(loadReports, 10_000, true);
  const [selected, setSelected] = useState<string>();
  const visible = reports.data?.find((report) => keyFor(report) === selected) ?? reports.data?.[0];
  return <>
    <PageHeading title="诊断报告" description="按原版本查看报告，或从有授权依据缺口的明细行起草新版。" />
    {reports.error ? <LoadFailure error={reports.error} onRetry={reports.refresh} /> : !reports.data ? <Loading /> :
      !visible ? <div className="surface"><Empty description="暂无可查看的诊断报告" /></div> :
      <>
        <section className="surface batch-card" aria-label="选择报告版本">
          <Select aria-label="诊断报告版本" value={keyFor(visible)} onChange={setSelected}
            options={reports.data.map((report) => ({
              value: keyFor(report),
              label: `${report.goal || '诊断报告'} · 报告 V${report.version_no} · 需求 V${report.requirement_version_no}`,
            }))} />
        </section>
        <ReportVersionPanel key={keyFor(visible)} path={`/reports/${keyFor(visible)}`}
          accountId={accountId} onDraft={onDraft} />
      </>}
  </>;
}

export function ReportVersionPanel({ path, accountId, onDraft }: { path: string; accountId: string; onDraft: (id: string) => void }) {
  const load = useCallback((signal: AbortSignal) => request<ReportRows>(`${path}/audiences`, { signal }), [path]);
  const resource = useResource(load, 10_000, true);
  const [preview, setPreview] = useState<{ path: string; value: Plan }>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  async function start(row: Audience) {
    setBusy(true);
    setError('');
    setPreview(undefined);
    const previewPath = `${path}/audiences/${row.id}/draft-preview`;
    try {
      setPreview({ path: previewPath, value: await send<Plan>(previewPath, {}, { accountId }) });
    } catch (failure) {
      setError(errorMessage(failure));
    } finally {
      setBusy(false);
    }
  }

  async function apply() {
    if (!preview) return;
    setBusy(true);
    setError('');
    const { draft } = preview.value;
    try {
      const value = await send<Plan>(`${preview.path}/apply`, { intake_id: draft.id, revision: draft.revision }, { accountId });
      setPreview({ path: preview.path, value });
    } catch (failure) {
      setError(errorMessage(failure));
    } finally {
      setBusy(false);
    }
  }

  if (resource.error) return <LoadFailure error={resource.error} onRetry={resource.refresh} />;
  if (!resource.data) return <Loading />;
  const {
    version_no, requirement_version_no, summary, rows, targeted_lookup, lookup_sources,
    solution_fit, governance, source_resolutions, basis_impacts,
  } = resource.data;
  const reviewStatusMap: Record<string, string> = {
    approved: '当时审核通过',
    rejected: '当时审核驳回',
    in_review: '审核中',
    paused: '审核已暂停',
    withdrawn: '审核已撤回',
    closed: '审核已关闭',
    returned: '已退回补充',
    pending_assignment: '待分配审核人',
  };
  return <>
    {basis_impacts && (basis_impacts.needs_rediagnosis || basis_impacts.needs_check) && (
      <Alert
        type={basis_impacts.needs_rediagnosis ? 'error' : 'warning'}
        showIcon
        title={
          <Space wrap>
            {basis_impacts.original_review_status && (
              <Tag color={basis_impacts.original_review_status === 'approved' ? 'success' : 'default'}>
                原审核状态：{reviewStatusMap[basis_impacts.original_review_status] ?? basis_impacts.original_review_status}
              </Tag>
            )}
            <Tag color={basis_impacts.needs_rediagnosis ? 'error' : 'warning'}>
              {basis_impacts.needs_rediagnosis ? '现需重新诊断' : '依据变化待核查'}
            </Tag>
          </Space>
        }
        description={
          <ul>
            {basis_impacts.current
              .filter((item) => item.verdict !== 'excluded' && item.verdict !== 'preserved')
              .map((item) => (
                <li key={item.id}>
                  {item.source_kind === 'governance_rule' && item.rule_code
                    ? `规则 ${item.rule_code} v${item.rule_version}`
                    : item.mapping_revision_no
                      ? `条款对照修订 v${item.mapping_revision_no}`
                      : '依据变化'}
                  ：{item.summary}
                </li>
              ))}
          </ul>
        }
      />
    )}
    <section className="surface batch-card redraft-report" aria-label="报告查看人群">
      <div className="intake-actions">
        <h2>报告 V{version_no}</h2><Tag>原需求 V{requirement_version_no}</Tag>
        <a href={`/api/v1${path}`} target="_blank" rel="noreferrer">查看原报告记录</a>
      </div>
      {summary && <p>{summary}</p>}
      {rows.length === 0 ? <Empty description="此报告暂无按行核对的查看人群" /> : rows.map(({ row, finding, can_redraft }) =>
        <div key={row.id} className="redraft-row">
          <AudienceLine row={row} />
          {finding && <Tag>{finding}</Tag>}
          {can_redraft && <Button disabled={busy} onClick={() => void start(row)}>按汇总范围起草新版</Button>}
        </div>)}
      {error && <Alert type="error" showIcon title={error} />}
    </section>
    {governance && <GovernanceSummary governance={governance} />}
    {source_resolutions && source_resolutions.length > 0 && <SourceResolutionsPanel resolutions={source_resolutions} />}
    {targeted_lookup && <LookupHistory lookup={targeted_lookup} sources={lookup_sources ?? {}} />}
    {solution_fit && <SolutionFitMatrix fit={solution_fit} version={version_no} recheck={async () => {
      await request<ReportRows>(`${path}/audiences`);
    }} />}
    {preview && <DraftPreview value={preview.value} busy={busy} onApply={() => void apply()}
      onClose={() => setPreview(undefined)} onDraft={() => onDraft(preview.value.draft.id)} />}
  </>;
}

const stopLabels = {
  sufficient: '已取得所需依据', no_progress: '本轮未改变判断，已停止补查',
  budget: '本次调用额度已用尽', round_limit: '已达到四轮补查上限',
};
const changeLabels = {
  fact_verified: '核实了原有缺口', conflict_resolved: '已解决依据冲突', candidate_excluded: '已排除候选',
  scope_narrowed: '缩小了待核实范围', independent_source: '取得第二份独立来源',
};
const findingLabels = { unknown: '待核实', partial: '部分核实', conflict: '依据冲突', verified: '已有核实依据', unsupported: '确认不支持' };
const expertLabels = { solutions: '方案专家', compliance: '安全合规专家', assets: '数据资产专家' };
const gapLabel = ({ number, label, scope, candidate }: LookupGap) => [
  number, label, scope?.project_code, scope?.customer_code && `客户 ${scope.customer_code}`, candidate,
].filter(Boolean).join(' · ');

function LookupCitations({ refs, sources }: { refs: LookupFinding['evidence']; sources: LookupSources }) {
  const keys = new Set(refs.filter((ref) => ref.kind === 'clause').map((ref) => `${ref.version_id}:${ref.region_id}`));
  const citations = [...keys].map((key) => sources[key]).filter(Boolean);
  return citations.length > 0 && <ul className="fit-citations" aria-label="补查条款">{citations.map(({ label, url }) =>
    <li key={url}><a href={url} target="_blank" rel="noreferrer">{label}</a></li>)}</ul>;
}

function LookupHistory({ lookup, sources }: { lookup: TargetedLookup; sources: LookupSources }) {
  const shown = new Set(lookup.history.filter(({ after }) => after.status === 'verified' && after.value)
    .map(({ target }) => gapLabel(target)));
  const otherPolicies = (lookup.verified_policies ?? []).filter(({ target }) => !shown.has(gapLabel(target)));
  return <section className="surface batch-card" aria-label="定向补查记录">
    <h2>定向补查记录</h2>
    <p>{stopLabels[lookup.stop_reason]}</p>
    {lookup.history.length > 0 && <ol>{lookup.history.map(({ round, target, before, after, change, inspected }) =>
      <li key={round}>
        <strong>{gapLabel(target)}</strong> · {expertLabels[target.expert]}
        <p>{before.status !== after.status && `${findingLabels[before.status]} → `}{findingLabels[after.status]} · {change ? changeLabels[change] : '没有有效进展'}
          {change === 'independent_source' && `（${before.source_count} → ${after.source_count} 份）`}</p>
        {after.value && after.status === 'verified' && <p>{after.value}</p>}
        <LookupCitations refs={[...before.evidence, ...after.evidence, ...(inspected ?? [])]} sources={sources} />
      </li>)}</ol>}
    {otherPolicies.length > 0 && <dl>{otherPolicies.map(({ target, finding }) =>
      <div key={gapLabel(target)}><dt>{gapLabel(target)}</dt><dd>{finding.value}
        <LookupCitations refs={finding.evidence} sources={sources} /></dd></div>)}</dl>}
    {lookup.unresolved.length > 0 && <>
      <h3>待核实缺口</h3>
      <ul>{lookup.unresolved.map((gap, index) => <li key={`${gapLabel(gap)}-${index}`}>{gapLabel(gap)}</li>)}</ul>
    </>}
    {lookup.clarification && <p>{lookup.clarification}</p>}
  </section>;
}

function AudienceLine({ row }: { row: Audience }) {
  return <div className="redraft-line">
    <strong>{row.audience} · {row.scope || grains[row.grain ?? ''] || '待确认范围'}</strong>
    <span>{[
      row.project_codes.join('、'), row.customer_codes.length ? `客户 ${row.customer_codes.join('、')}` : '',
      grains[row.grain ?? ''], row.priority === 'required' ? '必须满足' : row.priority === 'negotiable' ? '可协商' : '',
    ].filter(Boolean).join(' · ')}</span>
  </div>;
}

function DraftPreview({ value, busy, onApply, onClose, onDraft }: {
  value: Plan; busy: boolean; onApply: () => void; onClose: () => void; onDraft: () => void;
}) {
  const { draft, status } = value;
  const canApply = status === 'proposed' || status === 'refreshed';
  return <section className="surface batch-card redraft-preview" aria-label="新版需求差异">
    <div className="intake-actions">
      <h2>新版需求差异</h2>
      <Tag>报告 V{value.report_version_no} · 原需求 V{value.report_requirement_version}</Tag>
      <Tag color="blue">草稿基于最新版 V{value.latest_requirement_version}</Tag>
      <Tag>修订 {draft.revision}</Tag>
    </div>
    {status === 'applied' && <Alert type="success" title="调整已应用到草稿" showIcon />}
    {value.reasons.length > 0 && <Alert type="warning" showIcon
      title={status === 'conflict' ? '请在最新版草稿中手工调整' : '请复核更新后的草稿'}
      description={<ul>{value.reasons.map((reason) => <li key={reason}>{reason}</li>)}</ul>} />}
    {value.removed && <div className="redraft-row redraft-removal">
      <Tag color="volcano">{status === 'applied' ? '已移除' : '拟移除'}</Tag><AudienceLine row={value.removed} />
    </div>}
    {value.retained_summary && <div className="redraft-row">
      <Tag color="green">保留汇总范围</Tag><AudienceLine row={value.retained_summary} />
    </div>}
    <details open className="intake-source">
      <summary>当前草稿 · {draft.card.goal || '待补充需求'}</summary>
      {draft.card.audiences.map((row) => <AudienceLine key={row.id} row={row} />)}
      {!!draft.card.items.length && <ul aria-label="其他需求项">
        {draft.card.items.map((item) => <li key={item.id}>{item.text}</li>)}
      </ul>}
    </details>
    <Space wrap>
      {canApply && <Button type="primary" loading={busy} onClick={onApply}>应用调整</Button>}
      <Button disabled={busy} onClick={onDraft}>{status === 'conflict' ? '手工编辑最新版草稿' : '打开需求草稿'}</Button>
      <Button disabled={busy} onClick={onClose}>关闭预览</Button>
    </Space>
  </section>;
}

const sourceStates = {
  confirmed: '已按来源规则采用',
  conflict: '来源冲突待核实',
  needs_verification: '待核实',
  no_result: '无可用来源',
} as const;

function SourceResolutionsPanel({ resolutions }: { resolutions: SourceResolution[] }) {
  return <section className="surface batch-card" aria-label="来源依据与待核实事项">
    <h3>来源规则采用与待核实依据</h3>
    <ul className="fit-citations">
      {resolutions.map((item, idx) => (
        <li key={`${item.project_code}-${item.topic}-${item.fact_key}-${idx}`}>
          <strong>{`${item.project_code} · ${item.topic} / ${item.fact_key}`}</strong>
          <Tag color={item.state === 'confirmed' ? 'success' : 'warning'}>{sourceStates[item.state]}</Tag>
          {item.unverified_claim ? (
            <div>
              <Tag color="warning">{item.unverified_claim.status_label}</Tag>
              <span>{item.unverified_claim.presentation}</span>
              <div className="muted">
                来源版本：{item.unverified_claim.filename ?? '已发布资料'} v{item.unverified_claim.document_version ?? 1}
                {item.unverified_claim.location.region_id && ` · ${item.unverified_claim.location.region_id}`}
                {item.unverified_claim.location.read_url && (
                  <> · <a href={item.unverified_claim.location.read_url} target="_blank" rel="noreferrer">查看原文定位</a></>
                )}
              </div>
              <div className="muted">
                适用范围：{item.unverified_claim.applicable_scope.project_code}（{item.unverified_claim.applicable_scope.valid_from} 至 {item.unverified_claim.applicable_scope.valid_until ?? '长期'}）
              </div>
              <div className="muted">
                核实要求：{item.unverified_claim.verification_basis} · 核实人：{item.unverified_claim.verifier_label}
              </div>
              <div className="muted">{item.unverified_claim.guardrails}</div>
            </div>
          ) : (
            <div>
              <div>{item.reason}</div>
              {item.adopted.map((entry) => (
                <div key={entry.id}>
                  采用依据：{entry.value}
                  {entry.citation.read_url && (
                    <> · <a href={entry.citation.read_url} target="_blank" rel="noreferrer">
                      {entry.citation.filename ?? '查看原文'} v{entry.citation.version_no ?? 1}
                    </a></>
                  )}
                </div>
              ))}
              {item.rule_versions.length > 0 && (
                <div className="muted">
                  绑定规则版本：{item.rule_versions.map((rv) => typeof rv === 'string' ? rv : `${rv.topic} v${rv.version_no}`).join('、')}
                </div>
              )}
            </div>
          )}
        </li>
      ))}
    </ul>
  </section>;
}
