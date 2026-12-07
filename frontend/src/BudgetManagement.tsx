import { Alert, Button, Descriptions, Form, Input, Space, Table, Tag } from 'antd';
import { useCallback, useState } from 'react';
import { AdminDialog } from './AdminDialog';
import { BudgetPrices, ledgerTime } from './BudgetPrices';
import { budgetApi } from './budget-api';
import type { BudgetAccess, BudgetCall, LimitChange } from './budget-api';
import { taskStates } from './diagnosis-lifecycle';
import { useResource } from './resources';
import { LoadFailure, Loading, PageHeading } from './ui';
import './budget.css';

const summaryColumns = { xs: 1, sm: 2, md: 2, lg: 3, xl: 3, xxl: 3 };
const amountRules = [
  { required: true, message: '请输入金额。' },
  { pattern: /^\d{1,16}(?:\.\d{1,12})?$/, message: '请输入非负金额，整数最多 16 位，小数最多 12 位。' },
];
const taskIdPattern = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
const scopes: Record<string, string> = { diagnosis: '诊断', question: '问答', evaluation: '评测' };
const statuses: Record<string, string> = {
  awaiting_receipt: '待回执',
  awaiting_reconciliation: '待对账',
  unknown: '状态不明',
};

function yuan(value: string) {
  const [whole, fraction = ''] = value.split('.');
  return `¥${whole}.${fraction.replace(/0+$/, '').padEnd(2, '0')}`;
}

export function BudgetManagement({ accountId, access }: { accountId: string; access: BudgetAccess }) {
  return <>
    <PageHeading title="预算管理" description="查看并维护获授权的模型费用额度与账务。" />
    {access.manage_budget && <MonthlyBudget accountId={accountId} />}
    {access.raise_task_limit && <TaskBudget accountId={accountId} />}
  </>;
}

function MonthlyBudget({ accountId }: { accountId: string }) {
  const [month, setMonth] = useState<string>();
  const [pages, setPages] = useState([0]);
  const [editMonth, setEditMonth] = useState(false);
  const [reconcile, setReconcile] = useState<BudgetCall>();
  const offset = pages[pages.length - 1];
  const load = useCallback((signal: AbortSignal) => budgetApi.month(month, offset, signal), [month, offset]);
  const { data, error, refresh } = useResource(load);

  function selectMonth(next?: string) {
    setMonth(next);
    setPages([0]);
  }

  function refreshReconciliation() {
    if (offset === 0) refresh();
    else setPages([0]);
  }

  return <>
    <section className="surface budget-panel" aria-labelledby="monthly-budget-heading">
      <div className="budget-heading">
        <h2 id="monthly-budget-heading">月度账务</h2>
        <Space wrap>
          <Input type="month" aria-label="账务月份" max={data?.current_month}
            value={month ?? data?.month ?? ''} onChange={(event) => selectMonth(event.target.value || undefined)} />
          {month && <Button onClick={() => selectMonth()}>回到当月</Button>}
          <Button onClick={refresh}>刷新账务</Button>
          {data && data.month === data.current_month && <Button type="primary" onClick={() => setEditMonth(true)}>调整月度额度</Button>}
        </Space>
      </div>
      <p className="muted">按上海时间自然月记账，调用费用归入派发当月。</p>
      {error ? <LoadFailure error={error} onRetry={refresh} /> : !data ? <Loading label="正在加载月度账务" /> : <>
        {data.alert && <Alert type={data.alert === 95 ? 'error' : 'warning'} showIcon
          title={/^0(?:\.0+)?$/.test(data.limit)
            ? '月度额度为零，本月已有费用或预留'
            : `本月已确认费用与预留合计达到额度的 ${data.alert}%`} />}
        <Descriptions column={summaryColumns} bordered size="small" items={[
          { key: 'limit', label: '月度额度', children: yuan(data.limit) },
          { key: 'actual', label: '已确认费用', children: yuan(data.actual) },
          { key: 'available', label: '可用余额', children: yuan(data.available) },
          { key: 'reserved', label: '已预留', children: yuan(data.reserved) },
          { key: 'pending', label: '其中待对账', children: yuan(data.pending) },
        ]} />
        <h3 className="budget-subheading">待对账调用</h3>
        <Table<BudgetCall> size="small" scroll={{ x: 960 }} pagination={false}
          rowKey={(call) => `${call.call_id}/${call.attempt}`} dataSource={data.reconciliation}
          locale={{ emptyText: '本月暂无待对账调用' }}
          columns={[
            { title: '调用编号', dataIndex: 'call_id', width: 195, render: (id: string) => <code className="break-text">{id}</code> },
            { title: '尝试', dataIndex: 'attempt', width: 62 },
            { title: '业务', dataIndex: 'scope', width: 70, render: (scope: string) => scopes[scope] ?? scope },
            { title: '派发时间', dataIndex: 'dispatched_at', width: 162, render: ledgerTime },
            { title: '状态', dataIndex: 'status', width: 104, render: (status: string) => <Tag>{statuses[status] ?? status}</Tag> },
            { title: '预留', dataIndex: 'reserved', width: 104, render: yuan },
            { title: '服务商回执', render: (_, call) => <>
              <div className="break-text">{call.provider_response_id ?? '未提供编号'}</div>
              {call.usage && <div className="muted">输入 {call.usage.input_tokens} · 命中 {call.usage.cached_tokens} · 输出 {call.usage.output_tokens} Token</div>}
            </> },
            { title: '操作', width: 82, render: (_, call) => <Button size="small" onClick={() => setReconcile(call)}>核销</Button> },
          ]} />
        {(pages.length > 1 || data.next_offset !== null) && <Space wrap>
          <Button disabled={pages.length === 1} onClick={() => setPages(pages.slice(0, -1))}>上一页</Button>
          <span>第 {pages.length} 页</span>
          <Button disabled={data.next_offset === null} onClick={() => {
            if (data.next_offset !== null) setPages([...pages, data.next_offset]);
          }}>下一页</Button>
        </Space>}
      </>}
    </section>
    {data && <BudgetPrices accountId={accountId} prices={data.prices} onSave={refresh} />}
    {editMonth && data && <AdminDialog<LimitChange> title="调整月度额度" confirm="保存额度"
      initialValues={{ limit: data.limit }} onSubmit={(change) => budgetApi.updateMonth(accountId, data.month, data.limit, change)}
      onClose={() => setEditMonth(false)} onSave={refresh}>
      <p className="dialog-description">{data.month} 当前额度为 {yuan(data.limit)}。本次设置将沿用到后续月份，直至再次调整。</p>
      <Form.Item name="limit" label="新月度额度（元）" rules={amountRules}>
        <Input inputMode="decimal" />
      </Form.Item>
    </AdminDialog>}
    {reconcile && <AdminDialog<{ actual: string; reason: string }> title="核销待对账调用" confirm="确认核销" reasonLabel="对账依据"
      onSubmit={({ actual, reason }) => budgetApi.reconcile(accountId, reconcile.call_id, reconcile.attempt, { actual, evidence: reason })}
      onClose={() => setReconcile(undefined)} onSave={refreshReconciliation}>
      <p className="dialog-description">调用 {reconcile.call_id} · 第 {reconcile.attempt} 次尝试 · 预留 {yuan(reconcile.reserved)}。</p>
      <Form.Item name="actual" label="实际费用（元）" extra="请依据可靠用量回执或账单填写。账单确认未计费时填写 0。" rules={amountRules}>
        <Input inputMode="decimal" />
      </Form.Item>
    </AdminDialog>}
  </>;
}

function TaskBudget({ accountId }: { accountId: string }) {
  const [taskId, setTaskId] = useState('');
  const [search, repeatSearch] = useState(0);

  return <section className="surface budget-panel" aria-labelledby="task-budget-heading">
    <h2 id="task-budget-heading">单任务调限</h2>
    <Form<{ id: string }> layout="vertical" className="budget-task-search"
      onFinish={({ id }) => { setTaskId(id.trim().toLowerCase()); repeatSearch((previous) => previous + 1); }}>
      <Form.Item name="id" label="诊断任务编号" rules={[
        { required: true, message: '请输入诊断任务编号。' },
        { pattern: taskIdPattern, transform: (value?: string) => value?.trim(), message: '请输入诊断任务的 UUID。' },
      ]}>
        <Input placeholder="可从诊断任务进度中复制" spellCheck={false} />
      </Form.Item>
      <Button type="primary" htmlType="submit">查询任务</Button>
    </Form>
    {taskId && <TaskBudgetDetail key={search} accountId={accountId} taskId={taskId} />}
  </section>;
}

function TaskBudgetDetail({ accountId, taskId }: { accountId: string; taskId: string }) {
  const load = useCallback((signal: AbortSignal) => budgetApi.diagnosis(taskId, signal), [taskId]);
  const { data, error, refresh } = useResource(load);
  const [editing, setEditing] = useState(false);

  if (error) return <LoadFailure error={error} onRetry={refresh} />;
  if (!data) return <Loading label="正在查询诊断任务额度" />;
  return <>
    <Descriptions column={summaryColumns} bordered size="small" items={[
      { key: 'id', label: '任务编号', span: 'filled', children: <code className="break-text">{data.id}</code> },
      { key: 'state', label: '任务状态', children: taskStates[data.state] ?? data.state },
      { key: 'limit', label: '任务额度', children: yuan(data.limit) },
      { key: 'actual', label: '已确认费用', children: yuan(data.actual) },
      { key: 'reserved', label: '已预留', children: yuan(data.reserved) },
      { key: 'attempts', label: '模型调用次数', children: data.attempts },
    ]} />
    <Space wrap>
      <Button onClick={() => setEditing(true)}>调高任务额度</Button>
      <span className="muted">额度及权限满足后，由原申请人手动继续诊断。</span>
    </Space>
    {editing && <AdminDialog<LimitChange> title="调高单任务额度" confirm="确认调高"
      onSubmit={(change) => budgetApi.raiseDiagnosis(accountId, data.id, data.limit, change)}
      onClose={() => setEditing(false)} onSave={refresh}>
      <p className="dialog-description">当前任务额度为 {yuan(data.limit)}。请填写更高的额度。</p>
      <Form.Item name="limit" label="新任务额度（元）" rules={amountRules}>
        <Input inputMode="decimal" />
      </Form.Item>
    </AdminDialog>}
  </>;
}
