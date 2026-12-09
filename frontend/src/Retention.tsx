import { Alert, App, Button, Input, Modal, Select, Space, Table, Tabs } from 'antd';
import { useCallback, useState } from 'react';
import { errorMessage, request, send } from './api';
import { useResource } from './resources';
import { LoadFailure, Loading, PageHeading } from './ui';

const root = '/admin/retention';
const kinds = {
  'requirement-version': '需求版本',
  'report-version': '报告版本',
  'document-version': '资料版本',
  diagnosis: '诊断任务',
} as const;
type Kind = keyof typeof kinds;
type Row = {
  id: string;
  resource_id: string;
  version_no: number | null;
  created_at: string;
  marked_at: string | null;
};
type Reference = { table: string; field: string; count: number; bytes: number };
type Preview = Row & {
  kind: Kind;
  blockers: Reference[];
  removed_with_record: Reference[];
  bytes: number;
  file_bytes: number;
  purge_after: string | null;
  token: string;
};
type Batch = {
  id: string;
  kind: 'development' | 'independent';
  state: 'queued' | 'running' | 'paused' | 'ended';
  ended_at: string | null;
  detail_case_count: number;
  detail_bytes: number;
  detail_purged_at: string | null;
  blockers: string[];
};
type EvalPreview = {
  preview_id: string | null;
  batches: Batch[];
  total_detail_bytes: number;
  affected_batch_ids: string[];
};
type EvaluationCase = {
  case_key: string;
  case_version: string;
  metric_results: Record<string, unknown>;
  payload: Record<string, unknown> | null;
};
type Action = 'mark' | 'undo' | 'purge';

const actions: Record<Action, string> = {
  mark: '标记待清理', undo: '撤销标记', purge: '确认物理删除',
};
const groups: Record<string, string> = {
  requirements: '需求', reports: '报告与证据', reviews: '审核', documents: '资料与知识索引',
  diagnoses: '诊断与历史进度', evaluations: '评测', files: '内容文件', technical_logs: '技术运行日志',
};
const batchState: Record<Batch['state'], string> = {
  queued: '排队中', running: '执行中', paused: '暂停', ended: '已结束',
};
const blockedReasons: Record<string, string> = {
  independent_acceptance: '正式独立验收', not_ended: '批次尚未结束',
  pending_review: '仍有待复核事项', pending_reconciliation: '仍有待对账事项',
  no_detail: '没有可清理正文',
};
const relatedNames: Record<string, string> = {
  requirement_attachment: '留存需求的附件', report_version: '留存报告', report_evidence: '报告证据',
  review_task: '审核任务', review_opinion: '审核意见', evaluation_version_reference: '评测批次',
  version_share: '版本共享', report_pdf_cache: 'PDF 缓存', diagnosis_event: '历史进度',
  diagnosis_call: '工具执行记录', diagnosis_checkpoint: '诊断检查点',
  diagnosis_checkpoint_write: '检查点写入', model_call_ledger: '未结费用', diagnosis_task: '诊断任务',
};

const number = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 1 });
const date = (value: string | null) => value ? new Date(value).toLocaleString('zh-CN') : '—';
function bytes(value: number) {
  if (value < 1024) return `${number.format(value)} B`;
  if (value < 1024 ** 2) return `${number.format(value / 1024)} KiB`;
  return `${number.format(value / 1024 ** 2)} MiB`;
}

const loadStorage = (signal: AbortSignal) =>
  request<Record<string, { count?: number; bytes: number }>>(`${root}/storage`, { signal });
const loadBatches = (signal: AbortSignal) =>
  request<{ items: Batch[] }>(`${root}/evaluations`, { signal });

function StorageSummary() {
  const { data, error, refresh } = useResource(loadStorage);
  if (error) return <LoadFailure error={error} onRetry={refresh} />;
  if (!data) return <Loading />;
  return <Table size="small" pagination={false} rowKey="group"
    dataSource={Object.entries(data).map(([group, row]) => ({ group, ...row }))}
    columns={[
      { title: '数据', dataIndex: 'group', render: (value: string) => groups[value] ?? value },
      { title: '记录数', dataIndex: 'count', render: (value: number | undefined) => value === undefined ? '—' : number.format(value) },
      { title: '占用', dataIndex: 'bytes', render: bytes },
    ]} />;
}

function RefList({ title, values }: { title: string; values: Reference[] }) {
  return <div>
    <h4>{title}</h4>
    {values.length ? <ul>{values.map((ref) =>
      <li key={`${ref.table}:${ref.field}`}>{relatedNames[ref.table] ?? ref.table} · {ref.count} 条</li>,
    )}</ul> : <p className="muted">无</p>}
  </div>;
}

function Business({ accountId, refreshed }: { accountId: string; refreshed: () => void }) {
  const { message } = App.useApp();
  const [kind, setKind] = useState<Kind>('requirement-version');
  const [page, setPage] = useState(0);
  const [preview, setPreview] = useState<Preview>();
  const [busy, setBusy] = useState(false);
  const [reason, setReason] = useState('');
  const [problem, setProblem] = useState('');
  const load = useCallback((signal: AbortSignal) => request<{ items: Row[]; has_more: boolean }>(
    `${root}/business/${kind}?offset=${page * 20}`, { signal },
  ), [kind, page]);
  const { data, error, refresh } = useResource(load);

  async function inspect(row: Row) {
    setBusy(true);
    setProblem('');
    setReason('');
    try {
      setPreview(await request<Preview>(`${root}/business/${kind}/${row.id}`));
    } catch (error) {
      void message.error(errorMessage(error));
    } finally {
      setBusy(false);
    }
  }

  async function apply(action: Action) {
    if (!preview || !reason.trim()) return;
    setBusy(true);
    setProblem('');
    try {
      await send(`${root}/business/${preview.kind}/${preview.id}/${action}`,
        { reason: reason.trim(), token: preview.token }, { accountId });
      setPreview(undefined);
      refresh();
      refreshed();
      void message.success(`已${actions[action]}`);
    } catch (error) {
      setProblem(errorMessage(error));
      try {
        setPreview(await request<Preview>(`${root}/business/${preview.kind}/${preview.id}`));
      } catch (error) {
        void message.error(errorMessage(error));
      }
    } finally {
      setBusy(false);
    }
  }

  const ready = preview?.purge_after && new Date(preview.purge_after).getTime() <= Date.now();
  return <Space orientation="vertical" style={{ width: '100%' }}>
    <Select<Kind> aria-label="业务记录类型" value={kind} disabled={busy}
      onChange={(next) => { setKind(next); setPage(0); }}
      options={Object.entries(kinds).map(([value, label]) => ({ value: value as Kind, label }))} />
    {error ? <LoadFailure error={error} onRetry={refresh} /> : !data ? <Loading /> : <>
      <Table<Row> rowKey="id" dataSource={data.items} pagination={false} size="small" columns={[
        { title: '记录 ID', dataIndex: 'id' },
        { title: '版本', dataIndex: 'version_no', render: (value: number | null) => value ?? '—' },
        { title: '创建时间', dataIndex: 'created_at', render: date },
        { title: '状态', dataIndex: 'marked_at', render: (value: string | null) => value ? '待清理' : '保留' },
        { title: '操作', key: 'inspect', render: (_, row) => <Button type="link" disabled={busy} onClick={() => void inspect(row)}>预览影响</Button> },
      ]} />
      <Space>
        <Button disabled={busy || page === 0} onClick={() => setPage(page - 1)}>上一页</Button>
        <Button disabled={busy || !data.has_more} onClick={() => setPage(page + 1)}>下一页</Button>
      </Space>
    </>}
    <Modal open={Boolean(preview)} title="业务清理预览" width={660}
      onCancel={() => { if (!busy) setPreview(undefined); }}
      footer={preview && <Space>
        <Button disabled={busy} onClick={() => setPreview(undefined)}>关闭</Button>
        <Button type="primary" danger={Boolean(ready)} loading={busy}
          disabled={!reason.trim() || (Boolean(preview.blockers.length) && (!preview.marked_at || Boolean(ready)))}
          onClick={() => void apply(ready ? 'purge' : preview.marked_at ? 'undo' : 'mark')}>
          {actions[ready ? 'purge' : preview.marked_at ? 'undo' : 'mark']}
        </Button>
      </Space>}>
      {preview && <>
        <p>{kinds[preview.kind]} · {preview.id}</p>
        <p>记录占用 {bytes(preview.bytes)}，关联文件 {bytes(preview.file_bytes)}</p>
        <p>{preview.purge_after ? `可物理删除时间 ${date(preview.purge_after)}` : '标记后对业务用户隐藏，七天内可撤销。'}</p>
        <RefList title="阻止清理的关联" values={preview.blockers} />
        <RefList title="确认时随记录清理的关联" values={preview.removed_with_record} />
        {problem && <Alert type="error" title={problem} showIcon />}
        <Input value={reason} maxLength={1000} aria-label="操作原因" placeholder="操作原因" onChange={(event) => setReason(event.target.value)} />
      </>}
    </Modal>
  </Space>;
}

function BatchCases({ batchId, close }: { batchId: string; close: () => void }) {
  const [page, setPage] = useState(0);
  const load = useCallback((signal: AbortSignal) => request<{
    items: EvaluationCase[]; has_more: boolean; detail_purged_at: string | null;
  }>(`${root}/evaluations/${batchId}/cases?offset=${page * 10}`, { signal }), [batchId, page]);
  const { data, error, refresh } = useResource(load);
  return <Modal open title="逐例评测明细" width={760} onCancel={close}
    footer={<Button onClick={close}>关闭</Button>}>
    {error ? <LoadFailure error={error} onRetry={refresh} /> : !data ? <Loading /> : <>
      {data.detail_purged_at && <Alert type="info" showIcon title="正文已清理，以下为保留的评分记录" />}
      {data.items.length === 0 && <p className="muted">暂无案例</p>}
      {data.items.map((item) => <details key={JSON.stringify([item.case_key, item.case_version])}>
        <summary>{item.case_key} · {item.case_version}</summary>
        <h4>指标结果</h4>
        <pre style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{JSON.stringify(item.metric_results, null, 2)}</pre>
        {item.payload ? <>
          <h4>明细正文</h4>
          <pre style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{JSON.stringify(item.payload, null, 2)}</pre>
        </> : <p className="muted">{data.detail_purged_at ? '正文已清理' : '无正文'}</p>}
      </details>)}
      <Space>
        <Button disabled={page === 0} onClick={() => setPage(page - 1)}>上一页</Button>
        <Button disabled={!data.has_more} onClick={() => setPage(page + 1)}>下一页</Button>
      </Space>
    </>}
  </Modal>;
}

function Evaluations({ accountId, refreshed }: { accountId: string; refreshed: () => void }) {
  const { message } = App.useApp();
  const { data, error, refresh } = useResource(loadBatches);
  const [selection, setSelection] = useState<string[]>([]);
  const [inspectedBatch, setInspectedBatch] = useState<string>();
  const [preview, setPreview] = useState<EvalPreview>();
  const [busy, setBusy] = useState(false);
  const [reason, setReason] = useState('');
  const [problem, setProblem] = useState('');

  async function inspect() {
    setBusy(true);
    setReason('');
    setProblem('');
    try {
      setPreview(await send<EvalPreview>(`${root}/evaluations/preview`, { batch_ids: selection }, { accountId }));
    } catch (error) {
      void message.error(errorMessage(error));
    } finally {
      setBusy(false);
    }
  }

  async function purge() {
    if (!preview?.preview_id || !reason.trim()) return;
    setBusy(true);
    try {
      await send(`${root}/evaluations/purge`, { preview_id: preview.preview_id, reason: reason.trim() }, { accountId });
      setSelection([]);
      setPreview(undefined);
      refresh();
      refreshed();
      void message.success('已清理所选评测正文');
    } catch (error) {
      setProblem(errorMessage(error));
    } finally {
      setBusy(false);
    }
  }

  return <Space orientation="vertical" style={{ width: '100%' }}>
    <Button type="primary" disabled={!selection.length} loading={busy} onClick={() => void inspect()}>预览所选明细</Button>
    {error ? <LoadFailure error={error} onRetry={refresh} /> : !data ? <Loading /> :
      <Table<Batch> rowKey="id" size="small" dataSource={data.items}
        rowSelection={{
          selectedRowKeys: selection,
          onChange: (keys) => setSelection(keys.map(String)),
          getCheckboxProps: (row) => ({ disabled: busy || row.blockers.length > 0 }),
        }}
        columns={[
          { title: '批次 ID', dataIndex: 'id' },
          { title: '类型', dataIndex: 'kind', render: (kind: Batch['kind']) => kind === 'development' ? '开发评测' : '独立验收' },
          { title: '状态', dataIndex: 'state', render: (state: Batch['state']) => batchState[state] },
          { title: '明细占用', dataIndex: 'detail_bytes', render: bytes },
          { title: '清理资格', key: 'blockers', render: (_, batch) => batch.detail_purged_at ? '正文已清理'
            : batch.blockers.map((key) => blockedReasons[key] ?? key).join('、') || '可清理' },
          { title: '操作', key: 'cases', render: (_, batch) => batch.kind === 'development' &&
            <Button type="link" disabled={busy} onClick={() => setInspectedBatch(batch.id)}>逐例明细</Button> },
        ]} />}
    {inspectedBatch && <BatchCases key={inspectedBatch} batchId={inspectedBatch} close={() => setInspectedBatch(undefined)} />}
    <Modal open={Boolean(preview)} title="开发评测明细清理预览" width={660}
      onCancel={() => { if (!busy) setPreview(undefined); }}
      onOk={() => void purge()} okText="确认清理正文" cancelText="取消"
      okButtonProps={{ danger: true, disabled: !preview?.preview_id || !reason.trim() || Boolean(problem) }}
      confirmLoading={busy}>
      {preview && <>
        <p>明细占用 {bytes(preview.total_detail_bytes)}。清理后保留分数及其有效性状态。</p>
        <h4>将无法逐例复核原文的批次</h4>
        <ul>{preview.batches.map((batch) => <li key={batch.id}>
          {batch.id} · {batch.detail_case_count} 例 · {bytes(batch.detail_bytes)}
          {batch.blockers.length > 0 && ` · ${batch.blockers.map((key) => blockedReasons[key] ?? key).join('、')}`}
        </li>)}</ul>
        {problem && <Alert type="error" title={problem} showIcon />}
        <Input value={reason} maxLength={1000} aria-label="清理原因" placeholder="清理原因" onChange={(event) => setReason(event.target.value)} />
      </>}
    </Modal>
  </Space>;
}

export default function Retention({ accountId }: { accountId: string }) {
  const [revision, setRevision] = useState(0);
  function refreshed() {
    setRevision((value) => value + 1);
  }
  return <>
    <PageHeading title="存储与清理" description="查看占用，预览关联后处理指定记录。" />
    <div className="surface">
      <Tabs items={[
        { key: 'storage', label: '存储占用', children: <StorageSummary key={revision} /> },
        { key: 'business', label: '业务记录', children: <Business accountId={accountId} refreshed={refreshed} /> },
        { key: 'evaluation', label: '评测明细', children: <Evaluations accountId={accountId} refreshed={refreshed} /> },
      ]} />
    </div>
  </>;
}
