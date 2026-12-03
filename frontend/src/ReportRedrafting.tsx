import { Alert, Button, Empty, Select, Space, Tag } from 'antd';
import { useCallback, useState } from 'react';
import { errorMessage, request, send } from './api';
import { diagnosisRoot } from './diagnosis-api';
import type { Audience, Intake } from './diagnosis-api';
import { useResource } from './resources';
import { LoadFailure, Loading, PageHeading } from './ui';

type ReportVersion = {
  report_id: string; version_no: number; requirement_version_no: number; created_at: string; goal: string;
};
type ReportRows = {
  report_id: string; version_no: number; requirement_version_no: number; summary: string | null;
  rows: { row: Audience; finding: string | null; can_redraft: boolean }[];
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
  const { version_no, requirement_version_no, summary, rows } = resource.data;
  return <>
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
    {preview && <DraftPreview value={preview.value} busy={busy} onApply={() => void apply()}
      onClose={() => setPreview(undefined)} onDraft={() => onDraft(preview.value.draft.id)} />}
  </>;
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
