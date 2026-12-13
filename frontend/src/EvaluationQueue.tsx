import { Alert, Button, Empty, Select, Space, Table, Tag } from 'antd';
import { useCallback, useState } from 'react';
import { errorMessage, request, send } from './api';
import { useResource } from './resources';
import { LoadFailure, Loading, PageHeading } from './ui';

import { EvaluationReview } from './EvaluationReview';
import { ResultView, Sharing, type Batch, type Results } from './EvaluationResults';

type Plan = { items: { key: string; group: string }[]; id: string; release: string; split: string; system_version: string; count: number; limit: string; groups: string[] };
type Index = { allowed: boolean; plans: Plan[]; batches: Batch[] };
type Range = { low: string | null; high: string | null };
type Sample = Range & { selected: number; cases: number; runs: number; missing: number };
type Estimate = Range & {
  gate_id?:string;
  groups: Partial<Record<'qa' | 'diagnosis', Sample>>;
  limit: string;
  monthly_available?: string;
  price: null | { model: string; effective_from: string; peak_cached: string; peak_uncached: string; peak_output: string };
};
type Preview = { preview_id: string; estimate: Estimate };
type Review = Preview & { request_id: string; previous?: Estimate };
type Detail = Results & { estimate: Estimate | null; charges?: { actual: string; reserved: string; pending: string } };
const path = '/evaluation/batches';
const states = { running: '执行中', queued: '排队中', paused: '已暂停', ended: '已结束' };
const reasons: Record<string,string> = {
  thresholds_unconfirmed:'未绑定已确认门槛，请重新建批', permission_revoked: '启动评测权限已撤销', source_access: '资料访问权已变化',
  monthly_budget_exceeded: '月度额度不足', task_budget_exceeded: '任务额度不足',
  missing_active_price: '缺少有效单价', input_unavailable: '评测输入不可用',
  configuration_changed: '评分配置已变化', attempt_already_registered: '等待原请求对账',
};
const loadQueue = (signal: AbortSignal) => request<Index>(path, { signal });

function amount(range: Range) {
  if (range.high === null) return '暂无法估算';
  return (range.low === range.high ? range.low : range.low + '～' + range.high) + ' 元';
}

function EstimateView({ value, title }: { value: Estimate; title: string }) {
  const price = value.price;
  return <Space orientation="vertical" size="small">
    <Space wrap>
      <strong>{title} · {amount(value)}</strong>
      {value.gate_id && <span>门槛版本 {value.gate_id}</span>}
      <span>批次限额 {value.limit} 元</span>
      {value.monthly_available !== undefined && <span>月度可用 {value.monthly_available} 元</span>}
    </Space>
    {(['qa', 'diagnosis'] as const).map(group => {
      const row = value.groups[group];
      if (!row) return null;
      const unit = group === 'qa' ? '条' : '份';
      return <div key={group}>
        {group === 'qa' ? '问答' : '诊断'} {row.selected} {unit} · {row.cases} 个不同案例 · {row.runs} 次完整运行
        {row.missing > 0 ? <Tag color="orange">样本 {row.cases}/5，尚缺 {row.missing} {unit}</Tag> :
          price && <> · 历史样本范围 {amount(row)}／{unit}</>}
      </div>;
    })}
    {price ? <span className="muted">
      {price.model} · {new Date(price.effective_from).toLocaleString('zh-CN')} 生效 · 峰时单价（元／百万 Token）
      缓存输入 {price.peak_cached}、普通输入 {price.peak_uncached}、输出 {price.peak_output}
    </span> : <Alert type="warning" showIcon title="缺少有效模型单价，暂无法估算" />}
  </Space>;
}

function Cases({ batch, batches, accountId }: { batch: Batch; batches: Batch[]; accountId: string }) {
  const id = batch.id;
  const load = useCallback((signal: AbortSignal) => request<Detail>(path + '/' + id, { signal }), [id]);
  const { data, error, refresh } = useResource(load, 10000, true);
  if (error) return <LoadFailure error={error} onRetry={refresh} />;
  if (!data) return <Loading />;
  return <Space orientation="vertical" style={{ width: '100%' }}>
    {data.shares && <Sharing batch={batch} shares={data.shares} accountId={accountId} refresh={refresh} />}
    {data.charges && <Space wrap size="large" align="start">
      {data.estimate ? <EstimateView value={data.estimate} title="提交时预估" /> : <span>该批次未记录预估</span>}
      <Space orientation="vertical" size="small">
        <strong>实际已核销 {data.charges.actual} 元</strong>
        <span>未核销预留 {data.charges.reserved} 元，其中待对账 {data.charges.pending} 元</span>
      </Space>
    </Space>}
    <ResultView accountId={accountId} refresh={refresh} batch={batch} batches={batches} data={data} />
  </Space>;
}

export default function EvaluationQueue({ accountId }: { accountId: string }) {
  const { data, error, refresh } = useResource(loadQueue, 10000, true);
  const [review, setReview] = useState<Batch>();
  const [selected, setSelected] = useState<string>();
  const [category, setCategory] = useState('all');
  const [keys, setKeys] = useState<string[]>([]);
  const case_keys = keys.length ? keys : undefined;
  const group = category === 'all' ? undefined : category;
  const plan = data?.plans.find(item => item.id === selected);
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState('');
  const [preview, setPreview] = useState<Review>();
  async function act(batch?: Batch) {
    if (busy) return;
    setBusy(true);
    setFailure('');
    try {
      if (batch) await send(path + '/' + batch.id + '/resume', { ticket: batch.ticket }, { accountId });
      else if (!preview) {
        const request_id = crypto.randomUUID();
        const result = await send<Preview>(path + '/preview', { plan_id: selected, request_id, group, case_keys }, { accountId });
        setPreview({ ...result, request_id });
        return;
      } else {
        const result = await send<Batch | (Preview & { review_required: true })>(path,
          { plan_id: selected, request_id: preview.request_id, preview_id: preview.preview_id, group, case_keys }, { accountId });
        if ('review_required' in result) {
          setPreview({ ...result, previous: preview.estimate, request_id: preview.request_id });
          return;
        }
        setPreview(undefined);
      }
      refresh();
    } catch (err) { setFailure(errorMessage(err)); }
    finally { setBusy(false); }
  }
  if (error) return <LoadFailure error={error} onRetry={refresh} />;
  if (!data) return <Loading />;
  if (review) return <EvaluationReview batch={review} accountId={accountId} close={() => { setReview(undefined); refresh(); }} />;
  return <>
    <PageHeading title="评测任务" description="全机同时执行一批，最多三批等待。每批按顺序逐例评分。" action={<Button onClick={refresh}>刷新</Button>} />
    <div className="surface">
      <Space orientation="vertical" style={{ width: '100%' }} size="middle">
        {failure && <Alert type="error" showIcon title={failure} />}
        {data.allowed && <Space wrap>
          <Select aria-label="评测集和系统版本" placeholder="选择评测集和系统版本" style={{ width: 360 }}
            value={selected} disabled={busy} onChange={id => { setSelected(id); setCategory('all'); setKeys([]); setPreview(undefined); setFailure(''); }}
            options={data.plans.map(plan => ({ value: plan.id, label: [plan.split === 'development' ? '开发集' : '独立验收', plan.release.slice(0, 8), plan.system_version, plan.count + ' 例', '限额 ' + plan.limit + ' 元'].join(' · ') }))} />
          {plan?.split === 'development' && plan.groups.length > 1 &&
            <Select aria-label="评测类别" value={category} disabled={busy} style={{ width: 140 }}
              options={[{ value: 'all', label: '全部类别' }, { value: 'qa', label: '仅问答' }, { value: 'diagnosis', label: '仅诊断' }]}
              onChange={value => { setCategory(value); setKeys([]); setPreview(undefined); setFailure(''); }} />}
          {plan?.split === 'development' && <Select mode="multiple" allowClear maxTagCount={3} style={{ minWidth: 270 }}
            aria-label="勾选临时案例" placeholder="临时选样，留空运行当前全部案例" disabled={busy}
            options={plan.items.filter(i => !group || group === i.group).map(i => ({ value: i.key, label: i.key }))}
            value={keys} onChange={v => { setKeys(v); setPreview(undefined); setFailure(''); }} />}
          <Button type="primary" disabled={!plan} loading={busy} onClick={() => void act()}>
            {!preview ? '预览费用' : preview.previous ? '确认并再次提交' : '启动评测'}
          </Button>
        </Space>}
        {preview && plan && <>
          {preview.previous && <Alert type="warning" showIcon title="费用依据或门槛版本已变化，本次尚未入队。请核对后再次提交。" />}
          <Space wrap size="large" align="start">
            {preview.previous && <EstimateView value={preview.previous} title="上次预估" />}
            <EstimateView value={preview.estimate} title="本批预估" />
          </Space>
          <span className="muted">预览不占用额度。实际费用按每次调用核销，可能超出历史样本范围。</span>
        </>}
        <Table<Batch> rowKey="id" dataSource={data.batches} locale={{ emptyText: <Empty description="暂无评测任务" /> }}
          expandable={{ expandedRowRender: batch => <Cases key={batch.id + batch.level} batch={batch} batches={data.batches} accountId={accountId} /> }}
          columns={[
            { title: '批次', render: (_, batch) => batch.id.slice(0, 8) },
            { title: '系统版本', dataIndex: 'system_version' },
            { title: '状态', render: (_, batch) => !batch.state ? (batch.level === "summary" ? "只读摘要" : "只读明细") : states[batch.state] + (batch.reason ? '：' + (reasons[batch.reason] ?? '请检查评测配置') : '') },
            { title: '操作', render: (_, batch) => batch.state === 'ended' && batch.level === 'owner' ? <Button onClick={() => setReview(batch)}>{batch.kind === 'development' ? '校准' : '复核'}</Button> : batch.state === 'paused' && data.plans.some(p => p.id === batch.plan_id) &&
              <Button disabled={busy} onClick={() => void act(batch)}>继续评测</Button> },
          ]} />
      </Space>
    </div>
  </>;
}
