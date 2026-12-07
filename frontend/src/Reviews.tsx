import { Alert, Button, Empty, Input, Select, Space, Tag } from 'antd';
import { useState } from 'react';
import { api, errorMessage } from './api';
import type { Account } from './api';
import { reviewsApi } from './reviews-api';
import type {
  ReviewItemRecord,
  ReviewItemStatus,
  ReviewTaskRecord,
  ReviewTaskStatus,
} from './reviews-api';
import { useResource } from './resources';
import { LoadFailure, Loading, PageHeading } from './ui';

const taskStatusLabels: Record<ReviewTaskStatus, string> = {
  pending_assignment: '待分配审核人',
  in_review: '审核中',
  returned: '已退回补充',
  approved: '审核通过',
  rejected: '已驳回',
  withdrawn: '已撤回',
  closed: '已关闭（新版替代）',
  paused: '已暂停',
};
const taskStatusColors: Record<ReviewTaskStatus, string> = {
  pending_assignment: 'warning',
  in_review: 'processing',
  returned: 'orange',
  approved: 'success',
  rejected: 'error',
  withdrawn: 'default',
  closed: 'default',
  paused: 'warning',
};
const itemStatusLabels: Record<ReviewItemStatus, string> = {
  unassigned: '待分配',
  open: '待处理',
  approved: '已通过',
  returned: '已退回补充',
  rejected: '已驳回',
  closed: '已关闭',
  paused: '已暂停',
};
const actionLabels = {
  approve: '通过',
  return_for_info: '退回补充',
  reject: '驳回',
} as const;

const noAccounts = async () => [] as Account[];

export function ReviewsPage({ account }: { account: Account }) {
  const reviews = useResource(reviewsApi.list, 10_000, true);
  const isAdmin = account.roles.includes('admin');
  const accounts = useResource(isAdmin ? api.accounts : noAccounts, undefined, true);
  const [selectedId, setSelectedId] = useState<string>();
  const selected = reviews.data?.find((item) => item.id === selectedId) ?? reviews.data?.[0];

  return <>
    <PageHeading
      title="人工审核"
      description="处理并行审核待办与合并数据负责人待办，保存不可变审核意见；全部必需项通过后报告才整体通过。"
    />
    {reviews.error ? (
      <LoadFailure error={reviews.error} onRetry={reviews.refresh} />
    ) : !reviews.data ? (
      <Loading />
    ) : !selected ? (
      <div className="surface"><Empty description="当前暂无与您相关的人工审核任务" /></div>
    ) : (
      <>
        <section className="surface batch-card" aria-label="选择审核任务">
          <Select
            aria-label="审核任务"
            value={selected.id}
            onChange={setSelectedId}
            options={reviews.data.map((task) => ({
              value: task.id,
              label: `${task.goal || '诊断报告'} · 报告 V${task.report_version_no} · 需求 V${task.requirement_version_no} · ${taskStatusLabels[task.status]}`,
            }))}
          />
        </section>
        <ReviewTaskPanel
          key={selected.id}
          task={selected}
          accountId={account.id}
          accounts={accounts.data ?? []}
          onUpdated={reviews.refresh}
        />
      </>
    )}
  </>;
}

function ReviewTaskPanel({
  task,
  accountId,
  accounts,
  onUpdated,
}: {
  task: ReviewTaskRecord;
  accountId: string;
  accounts: Account[];
  onUpdated: () => void;
}) {
  const [withdrawReason, setWithdrawReason] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  async function handleWithdraw() {
    setBusy(true);
    setError('');
    try {
      await reviewsApi.withdraw(accountId, task.id, withdrawReason);
      setWithdrawReason('');
      onUpdated();
    } catch (cause) {
      setError(errorMessage(cause));
    } finally {
      setBusy(false);
    }
  }

  return <section className="surface batch-card" aria-label="审核任务详情">
    <div className="intake-actions">
      <h2>{task.goal || '诊断报告'} · 报告 V{task.report_version_no}</h2>
      <Tag>需求 V{task.requirement_version_no}</Tag>
      <Tag color={taskStatusColors[task.status]}>{taskStatusLabels[task.status]}</Tag>
      <Tag>申请人：{task.applicant_username ?? task.applicant_id}</Tag>
    </div>
    <div className="muted">
      项目范围：{task.project_codes.join('、')} · 诊断状态：{task.diagnosis_status === 'complete' ? '已完成' : '未完成'}
      {task.withdraw_reason && ` · 撤回原因：${task.withdraw_reason}`}
    </div>
    {error && <Alert type="error" showIcon title={error} />}

    {task.pause_reasons && task.pause_reasons.some((p) => p.active) && (
      <Alert
        type="warning"
        showIcon
        title="依据变化已暂停本审核任务（暂停期间已扣除时限）"
        description={
          <ul>
            {task.pause_reasons.filter((p) => p.active).map((p) => (
              <li key={p.id}>
                {p.source_kind === 'clause_mapping' && p.mapping_revision_no
                  ? `条款对照修订 v${p.mapping_revision_no}`
                  : '新发布规则'}
                ：{p.reason}
              </li>
            ))}
          </ul>
        }
      />
    )}
    {task.pause_reasons && !task.pause_reasons.some((p) => p.active) && task.pause_reasons.some((p) => p.resolved_by_mapping_revision_no) && (
      <Alert
        type="info"
        showIcon
        title="已自动恢复原审核待办（已扣除暂停期间，延续剩余工作日）"
        description={
          <ul>
            {task.pause_reasons.filter((p) => p.resolved_by_mapping_revision_no).map((p) => (
              <li key={p.id}>
                由条款对照修订 v{p.resolved_by_mapping_revision_no} 恢复：{p.resolution_note}
              </li>
            ))}
          </ul>
        }
      />
    )}

    {task.return_notices.length > 0 && (
      <Alert
        type="warning"
        showIcon
        title="退回补充清单"
        description={
          <ul>
            {task.return_notices.map((notice) => (
              <li key={notice.opinion_id}>
                <strong>{notice.role_label}{notice.asset_code ? `（资产：${notice.asset_code}）` : ''}</strong>：
                {notice.comments} — 缺失材料：{notice.missing_materials.join('；')}
              </li>
            ))}
          </ul>
        }
      />
    )}

    {task.items.map((item) => (
      <ReviewItemCard
        key={item.id}
        taskId={task.id}
        item={item}
        accountId={accountId}
        accounts={accounts}
        onUpdated={onUpdated}
      />
    ))}

    {task.can_withdraw && (
      <div className="knowledge-panel">
        <h3>申请人撤回</h3>
        <Input
          placeholder="填写撤回原因（必填）"
          value={withdrawReason}
          onChange={(e) => setWithdrawReason(e.target.value)}
        />
        <Button
          danger
          disabled={busy || !withdrawReason.trim()}
          loading={busy}
          onClick={() => void handleWithdraw()}
        >
          撤回本版审核
        </Button>
      </div>
    )}
  </section>;
}

function ReviewItemCard({
  taskId,
  item,
  accountId,
  accounts,
  onUpdated,
}: {
  taskId: string;
  item: ReviewItemRecord;
  accountId: string;
  accounts: Account[];
  onUpdated: () => void;
}) {
  const [action, setAction] = useState<'approve' | 'return_for_info' | 'reject'>('approve');
  const [comments, setComments] = useState('');
  const [assetCode, setAssetCode] = useState<string | undefined>(
    item.entries.find((e) => e.status === 'open')?.asset_code,
  );
  const [missingText, setMissingText] = useState('');
  const [conditionsText, setConditionsText] = useState('');
  const [basisText, setBasisText] = useState('');
  const [assigneeId, setAssigneeId] = useState<string>();
  const [reassignReason, setReassignReason] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  const openEntries = item.entries.filter((e) => e.status === 'open');

  async function submitOpinion() {
    setBusy(true);
    setError('');
    try {
      await reviewsApi.submitOpinion(accountId, taskId, item.id, {
        action,
        comments,
        ...(item.entries.length > 0 && assetCode ? { asset_code: assetCode } : {}),
        ...(action === 'return_for_info'
          ? { missing_materials: missingText.split('\n').map((s) => s.trim()).filter(Boolean) }
          : {}),
        ...(action === 'reject'
          ? {
              required_conditions: conditionsText.split('\n').map((s) => s.trim()).filter(Boolean),
              evidence_basis: basisText.split('\n').map((s) => s.trim()).filter(Boolean),
            }
          : {}),
      });
      setComments('');
      setMissingText('');
      setConditionsText('');
      setBasisText('');
      onUpdated();
    } catch (cause) {
      setError(errorMessage(cause));
    } finally {
      setBusy(false);
    }
  }

  async function reassign() {
    if (!assigneeId) return;
    setBusy(true);
    setError('');
    try {
      await reviewsApi.reassign(accountId, taskId, item.id, {
        assignee_id: assigneeId,
        reason: reassignReason,
      });
      setReassignReason('');
      onUpdated();
    } catch (cause) {
      setError(errorMessage(cause));
    } finally {
      setBusy(false);
    }
  }

  return <div className="knowledge-panel" aria-label={`审核项 ${item.role_label}`}>
    <div className="intake-actions">
      <h3>{item.role_label}</h3>
      <Tag>{itemStatusLabels[item.status]}</Tag>
      {item.assignee_username ? (
        <Tag color="blue">审核人：{item.assignee_username}</Tag>
      ) : (
        <Tag color="warning">待分配：{item.unassigned_reason ?? '无合格独立人选'}</Tag>
      )}
      {item.entries.length > 0 && (
        <Tag>已处理 {item.processed_count} / {item.total_count} 项资产</Tag>
      )}
      {item.overdue && <Tag color="error">已逾期</Tag>}
    </div>
    <div className="muted">
      项目权限范围：{item.project_codes.join('、')} · 时限：{item.sla_business_days} 个工作日
      {item.due_at && ` · 截止时间：${item.due_at}`}
    </div>
    {item.reasons.length > 0 && <div>触发原因：{item.reasons.join('；')}</div>}
    {item.gaps.length > 0 && <div className="muted">待核实缺口：{item.gaps.join('；')}</div>}
    {error && <Alert type="error" showIcon title={error} />}

    {item.entries.length > 0 && (
      <ul className="fit-citations" aria-label="合并数据资产项">
        {item.entries.map((entry) => (
          <li key={entry.id}>
            <strong>资产：{entry.asset_code}</strong> <Tag>{itemStatusLabels[entry.status]}</Tag>
            {entry.reasons.length > 0 && <div>原因：{entry.reasons.join('；')}</div>}
            {entry.opinions.map((op) => (
              <div key={op.id} className="muted">
                {actionLabels[op.action]}（{op.author_username}）：{op.comments}
                {op.missing_materials.length > 0 && ` · 缺失材料：${op.missing_materials.join('；')}`}
              </div>
            ))}
          </li>
        ))}
      </ul>
    )}

    {item.entries.length === 0 && item.opinions.length > 0 && (
      <ul className="fit-citations" aria-label="审核意见记录">
        {item.opinions.map((op) => (
          <li key={op.id}>
            <strong>{actionLabels[op.action]}</strong>（{op.author_username}）：{op.comments}
            {op.missing_materials.length > 0 && <div>缺失材料：{op.missing_materials.join('；')}</div>}
            {op.required_conditions.length > 0 && <div>必需条件：{op.required_conditions.join('；')}</div>}
            {op.evidence_basis.length > 0 && <div>对应依据：{op.evidence_basis.join('；')}</div>}
          </li>
        ))}
      </ul>
    )}

    {item.can_act && (item.entries.length === 0 || openEntries.length > 0) && (
      <div className="source-rule-fields">
        {openEntries.length > 0 && (
          <label>选择资产项
            <Select
              value={assetCode}
              options={openEntries.map((e) => ({ value: e.asset_code, label: e.asset_code }))}
              onChange={setAssetCode}
            />
          </label>
        )}
        <label>审核动作
          <Select
            value={action}
            options={[
              { value: 'approve', label: '通过' },
              { value: 'return_for_info', label: '退回补充' },
              { value: 'reject', label: '驳回' },
            ]}
            onChange={(value) => setAction(value as 'approve' | 'return_for_info' | 'reject')}
          />
        </label>
        <label>审核意见（必填）
          <Input.TextArea rows={2} value={comments} onChange={(e) => setComments(e.target.value)} />
        </label>
        {action === 'return_for_info' && (
          <label>缺失材料与澄清清单（每行一项，必填）
            <Input.TextArea rows={2} value={missingText} onChange={(e) => setMissingText(e.target.value)} />
          </label>
        )}
        {action === 'reject' && <>
          <label>无法满足的必需条件（每行一项，必填）
            <Input.TextArea rows={2} value={conditionsText} onChange={(e) => setConditionsText(e.target.value)} />
          </label>
          <label>对应依据（每行一项，必填）
            <Input.TextArea rows={2} value={basisText} onChange={(e) => setBasisText(e.target.value)} />
          </label>
        </>}
        <Button type="primary" disabled={busy || !comments.trim()} loading={busy} onClick={() => void submitOpinion()}>
          提交审核意见
        </Button>
      </div>
    )}

    {item.can_reassign && accounts.length > 0 && (
      <Space wrap>
        <Select
          style={{ minWidth: 180 }}
          placeholder="改派给合格独立审核人"
          value={assigneeId}
          options={accounts.filter((a) => a.active).map((a) => ({ value: a.id, label: a.username }))}
          onChange={setAssigneeId}
        />
        <Input
          style={{ width: 220 }}
          placeholder="改派原因"
          value={reassignReason}
          onChange={(e) => setReassignReason(e.target.value)}
        />
        <Button
          disabled={busy || !assigneeId || !reassignReason.trim()}
          loading={busy}
          onClick={() => void reassign()}
        >
          分配／改派
        </Button>
      </Space>
    )}
  </div>;
}
