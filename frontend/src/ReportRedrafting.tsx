import { Alert, Button, Empty, Select, Space, Tag } from 'antd';
import { useCallback, useState } from 'react';
import { errorMessage, request, send } from './api';
import { diagnosisRoot, startIntake } from './diagnosis-api';
import type { Audience, Intake } from './diagnosis-api';
import { loadWebReport } from './report-api';
import { ReportView } from './ReportView';
import { useResource } from './resources';
import { LoadFailure, Loading, PageHeading } from './ui';

type ReportVersionItem = {
  report_id: string;
  version_no: number;
  latest_version_no?: number;
  is_latest_version?: boolean;
  requirement_version_no: number;
  diagnosis_status?: string;
  review_status?: string;
  shared?: boolean;
  created_at: string;
  goal: string;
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

const loadReports = (signal: AbortSignal) =>
  request<ReportVersionItem[]>(`${diagnosisRoot}/report-versions`, { signal });
const grains: Record<string, string> = {
  summary: '汇总',
  project_detail: '项目明细',
  record_detail: '记录明细',
};
const keyFor = ({ report_id, version_no }: ReportVersionItem) =>
  `${report_id}/versions/${version_no}`;

export function ReportRedrafting({
  accountId,
  onDraft,
}: {
  accountId: string;
  onDraft: (id: string) => void;
}) {
  const reports = useResource(loadReports, 10_000, true);
  const [selected, setSelected] = useState<string>();
  const visible =
    reports.data?.find((report) => keyFor(report) === selected) ?? reports.data?.[0];

  return (
    <>
      <PageHeading
        title="诊断报告"
        description="按 FR-10 八章结构查看网页报告、打开已发布条款阅读视图、导出 PDF 快照，或基于授权缺口行起草新版。"
      />
      {reports.error ? (
        <LoadFailure error={reports.error} onRetry={reports.refresh} />
      ) : !reports.data ? (
        <Loading />
      ) : !visible ? (
        <div className="surface">
          <Empty description="暂无可查看的诊断报告" />
        </div>
      ) : (
        <>
          <section className="surface batch-card" aria-label="选择报告版本">
            <Select
              aria-label="诊断报告版本"
              value={keyFor(visible)}
              onChange={setSelected}
              options={reports.data.map((report) => ({
                value: keyFor(report),
                label:
                  `${report.goal || '诊断报告'} · 报告 V${report.version_no} · 需求 V${report.requirement_version_no}` +
                  (report.is_latest_version === false ? ' · 历史版本' : '') +
                  (report.shared ? ' · 共享只读' : ''),
              }))}
            />
          </section>
          <ReportVersionPanel
            key={keyFor(visible)}
            path={`/reports/${keyFor(visible)}`}
            accountId={accountId}
            onDraft={onDraft}
          />
        </>
      )}
    </>
  );
}

export function ReportVersionPanel({
  path,
  accountId,
  onDraft,
}: {
  path: string;
  accountId: string;
  onDraft: (id: string) => void;
}) {
  const load = useCallback((signal: AbortSignal) => loadWebReport(path, signal), [path]);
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
      setPreview({
        path: previewPath,
        value: await send<Plan>(previewPath, {}, { accountId }),
      });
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
      const value = await send<Plan>(
        `${preview.path}/apply`,
        { intake_id: draft.id, revision: draft.revision },
        { accountId },
      );
      setPreview({ path: preview.path, value });
    } catch (failure) {
      setError(errorMessage(failure));
    } finally {
      setBusy(false);
    }
  }

  const [startingNew, setStartingNew] = useState(false);

  async function startNewDiagnosis(intakeId?: string | null) {
    setStartingNew(true);
    setError('');
    try {
      if (intakeId) {
        const draft = await send<Intake>(`${diagnosisRoot}/intakes/${intakeId}/follow-up`, {}, { accountId });
        onDraft(draft.id);
      } else {
        const draft = await startIntake(accountId, resource.data?.summary ?? '按当前权限发起新诊断');
        onDraft(draft.id);
      }
    } catch (failure) {
      setError(errorMessage(failure));
    } finally {
      setStartingNew(false);
    }
  }

  if (resource.error) return <LoadFailure error={resource.error} onRetry={resource.refresh} />;
  if (!resource.data) return <Loading />;

  const { rows } = resource.data;
  const audienceSection = (
    <div className="redraft-report" aria-label="报告查看人群">
      {rows.length > 0 && (
        <>
          <h4>查看人群逐行核对与新版起草</h4>
          {rows.map(({ row, finding, can_redraft }) => (
            <div key={row.id} className="redraft-row">
              <AudienceLine row={row} />
              {finding && <Tag>{finding}</Tag>}
              {can_redraft && (
                <Button disabled={busy} onClick={() => void start(row)}>
                  按汇总范围起草新版
                </Button>
              )}
            </div>
          ))}
        </>
      )}
      {error && <Alert type="error" showIcon title={error} />}
    </div>
  );

  return (
    <>
      <ReportView
        report={resource.data}
        audienceSection={audienceSection}
        startingNewDiagnosis={startingNew}
        onStartNewDiagnosis={(intakeId) => void startNewDiagnosis(intakeId)}
        onRecheck={async () => {
          const latest = await loadWebReport(path);
          if (latest.export_eligibility?.allowed === false || !latest.solution_fit) {
            resource.refresh();
            throw new Error(
              latest.export_eligibility?.message ?? '已用证据权限已变化，无法打印当前方案适配矩阵。',
            );
          }
        }}
      />
      {preview && (
        <DraftPreview
          value={preview.value}
          busy={busy}
          onApply={() => void apply()}
          onClose={() => setPreview(undefined)}
          onDraft={() => onDraft(preview.value.draft.id)}
        />
      )}
    </>
  );
}

function AudienceLine({ row }: { row: Audience }) {
  return (
    <div className="redraft-line">
      <strong>
        {row.audience} · {row.scope || grains[row.grain ?? ''] || '待确认范围'}
      </strong>
      <span>
        {[
          row.project_codes.join('、'),
          row.customer_codes.length ? `客户 ${row.customer_codes.join('、')}` : '',
          grains[row.grain ?? ''],
          row.priority === 'required'
            ? '必须满足'
            : row.priority === 'negotiable'
              ? '可协商'
              : '',
        ]
          .filter(Boolean)
          .join(' · ')}
      </span>
    </div>
  );
}

function DraftPreview({
  value,
  busy,
  onApply,
  onClose,
  onDraft,
}: {
  value: Plan;
  busy: boolean;
  onApply: () => void;
  onClose: () => void;
  onDraft: () => void;
}) {
  const { draft, status } = value;
  const canApply = status === 'proposed' || status === 'refreshed';
  return (
    <section className="surface batch-card redraft-preview" aria-label="新版需求差异">
      <div className="intake-actions">
        <h2>新版需求差异</h2>
        <Tag>
          报告 V{value.report_version_no} · 原需求 V{value.report_requirement_version}
        </Tag>
        <Tag color="blue">草稿基于最新版 V{value.latest_requirement_version}</Tag>
        <Tag>修订 {draft.revision}</Tag>
      </div>
      {status === 'applied' && <Alert type="success" title="调整已应用到草稿" showIcon />}
      {value.reasons.length > 0 && (
        <Alert
          type="warning"
          showIcon
          title={status === 'conflict' ? '请在最新版草稿中手工调整' : '请复核更新后的草稿'}
          description={
            <ul>
              {value.reasons.map((reason) => (
                <li key={reason}>{reason}</li>
              ))}
            </ul>
          }
        />
      )}
      {value.removed && (
        <div className="redraft-row redraft-removal">
          <Tag color="volcano">{status === 'applied' ? '已移除' : '拟移除'}</Tag>
          <AudienceLine row={value.removed} />
        </div>
      )}
      {value.retained_summary && (
        <div className="redraft-row">
          <Tag color="green">保留汇总范围</Tag>
          <AudienceLine row={value.retained_summary} />
        </div>
      )}
      <details open className="intake-source">
        <summary>当前草稿 · {draft.card.goal || '待补充需求'}</summary>
        {draft.card.audiences.map((row) => (
          <AudienceLine key={row.id} row={row} />
        ))}
        {!!draft.card.items.length && (
          <ul aria-label="其他需求项">
            {draft.card.items.map((item) => (
              <li key={item.id}>{item.text}</li>
            ))}
          </ul>
        )}
      </details>
      <Space wrap>
        {canApply && (
          <Button type="primary" loading={busy} onClick={onApply}>
            应用调整
          </Button>
        )}
        <Button disabled={busy} onClick={onDraft}>
          {status === 'conflict' ? '手工编辑最新版草稿' : '打开需求草稿'}
        </Button>
        <Button disabled={busy} onClick={onClose}>
          关闭预览
        </Button>
      </Space>
    </section>
  );
}
