export const taskStates: Record<string, string> = {
  queued: '已提交 · 等待执行',
  running: '执行中',
  awaiting_clarification: '等待澄清',
  paused: '已暂停',
  incomplete: '不完整草稿',
  rule_paused: '规则暂停',
  manual_confirmation: '待人工确认',
  completed: '已完成',
  failed: '执行失败',
  cancelled: '已取消',
};

export const taskReasons: Record<string, string> = {
  waiting_for_input: '等待补充信息',
  budget: '已达到预算或调用限额',
  monthly_budget: '应用月度额度不足',
  task_budget: '诊断任务额度不足',
  price_unavailable: '当前缺少生效的模型单价',
  call_limit: '已达到任务模型调用次数上限',
  permissions: '访问权限变化',
  temporary_failure: '服务暂时故障',
  execution_error: '执行失败，见诊断草稿',
  incomplete_evidence: '依据仍需补充',
  in_flight: '已发出的调用待回执',
  unknown_receipt: '已发出的调用状态不明，待对账',
  restored_snapshot: '任务来自恢复快照，待复核后继续',
  version_changed: '需求版本已更新',
  rule_changed: '适用规则已变化',
  rule_applicability_pending: '新规则是否适用待核实',
};

const allowedActions = {
  cancel: new Set(['queued', 'running', 'awaiting_clarification', 'paused', 'incomplete', 'manual_confirmation']),
  resume: new Set(['paused', 'incomplete', 'cancelled', 'manual_confirmation']),
};
export type LifecycleAction = keyof typeof allowedActions;

function needsNewDiagnosis(reason?: string | null) {
  return reason === 'rule_changed' || reason === 'version_changed' || reason === 'rule_applicability_pending';
}

export function canChangeDiagnosisState(state: string, action: LifecycleAction, reason?: string | null) {
  return allowedActions[action].has(state) && !needsNewDiagnosis(reason);
}

const stateDetails: Record<string, string> = {
  cancelled: '已保存完成的步骤，可以继续诊断。',
  incomplete: '已保存成功完成的部分，可以继续处理尚未完成的步骤。',
  manual_confirmation: '请核对已完成的步骤和调用回执，再继续诊断。',
};

export function diagnosisStateDetail(state: string, reason?: string | null) {
  if (reason === 'version_changed') return '请使用需求的最新版本提交诊断。';
  if (reason === 'rule_applicability_pending') {
    return '请先回复澄清问题，确认新规则是否适用；明确适用性前不会派发新步骤。';
  }
  if (state === 'rule_paused' || reason === 'rule_changed') {
    return '请基于已确认需求起草新版，再提交诊断。';
  }
  return stateDetails[state];
}
