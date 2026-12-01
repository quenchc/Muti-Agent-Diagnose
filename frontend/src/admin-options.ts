export const roleNames: Record<string, string> = {
  admin: '管理员',
  requester: '需求提出人',
  architecture_reviewer: 'IT 架构审核人',
  data_owner: '数据负责人',
  security_reviewer: '安全合规审核人',
};

export const permissionNames: Record<string, string> = {
  manage_budget: '预算管理',
  raise_task_limit: '单任务调限',
  publish_risk_rules: '发布风险规则',
  publish_review_rules: '发布审核规则',
  publish_source_rules: '发布来源规则',
  publish_quality_rules: '发布质量规则',
  publish_knowledge: '发布知识',
  start_evaluation: '启动评测',
  manage_work_calendar: '维护工作日历',
};

export const sensitivities = { public: '公开', internal: '内部', restricted: '受限' } as const;

export function toOptions(labels: Record<string, string>) {
  return Object.entries(labels).map(([value, label]) => ({ value, label }));
}
