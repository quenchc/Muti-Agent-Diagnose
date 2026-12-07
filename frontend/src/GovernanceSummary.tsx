import { Alert, Collapse, Tag } from 'antd';
import type { GovernanceEvaluation, RiskEvaluationItem, RiskLevel } from './governance-api';

const levelLabels: Record<RiskLevel, string> = { high: '高风险', medium: '中风险', low: '低风险' };
const levelColors: Record<RiskLevel, string> = { high: 'error', medium: 'warning', low: 'blue' };
const reviewStatusLabels = {
  not_triggered: '无需人工审核',
  pending_assignment: '待分配审核人',
  pending_review: '待人工审核',
} as const;
const reviewStatusColors = {
  not_triggered: 'default',
  pending_assignment: 'warning',
  pending_review: 'processing',
} as const;
const impactLabels = {
  affects_required: '影响必须满足需求项（必审）',
  impact_unknown: '影响无法确定（必审）',
  does_not_affect_required: '不影响必须满足需求项（记录留存）',
} as const;
const itemStatusLabels: Record<RiskEvaluationItem['status'], string> = {
  hit: '命中风险',
  no_risk: '未发现风险',
  pending: '待判定',
  incomplete: '检查未完成',
};

export function GovernanceSummary({ governance }: { governance: GovernanceEvaluation }) {
  const { risk, review } = governance;

  return <section className="surface batch-card" aria-label="风险定级与人工审核触发">
    <div className="intake-actions">
      <h3>风险定级与审核触发</h3>
      <span aria-label="风险状态">
        {risk.overall_status === 'no_risk_found' ? (
          <Tag color="success">{risk.zero_hit_summary}</Tag>
        ) : risk.overall_level ? (
          <>
            <Tag color={levelColors[risk.overall_level]}>{levelLabels[risk.overall_level]}</Tag>
            {!risk.assessment_complete && <Tag color="warning">评估未完成</Tag>}
          </>
        ) : (
          <Tag color="warning">
            {risk.overall_status === 'no_applicable_rules' ? '无适用风险规则（待人工确认）' : '待判定'}
          </Tag>
        )}
      </span>
      <Tag color={reviewStatusColors[review.review_status]}>
        审核状态：{reviewStatusLabels[review.review_status]}
      </Tag>
    </div>

    {risk.overall_status === 'no_risk_found' && risk.zero_hit_summary && (
      <Alert type="success" showIcon title={risk.zero_hit_summary} />
    )}

    {risk.items.length > 0 && (
      <Collapse
        size="small"
        items={[
          {
            key: 'risk-items',
            label: `逐条风险检查明细（共 ${risk.items.length} 项，已检查适用规则 ${risk.checked_rule_count}/${risk.applicable_rule_count}）`,
            children: (
              <ul className="fit-citations">
                {risk.items.map((item, idx) => (
                  <li key={`${item.rule_code ?? 'uncovered'}-${idx}`}>
                    <strong>{item.rule_name}</strong>
                    {item.rule_code && item.rule_version && (
                      <Tag>{`${item.rule_code} v${item.rule_version}`}</Tag>
                    )}
                    <Tag color={item.level ? levelColors[item.level] : item.status === 'no_risk' ? 'success' : 'warning'}>
                      {item.level ? levelLabels[item.level] : itemStatusLabels[item.status]}
                    </Tag>
                    <div>{item.trigger_condition}</div>
                    {item.authorized_scope && (
                      <div className="muted">
                        已获授权范围：{item.authorized_scope}；拟议暴露：{item.proposed_exposure}
                      </div>
                    )}
                    {item.exposure_disclaimer && <div className="muted">{item.exposure_disclaimer}</div>}
                    {item.explanation && <div>{item.explanation}</div>}
                    {item.missing_evidence.length > 0 && (
                      <div className="muted">缺失依据：{item.missing_evidence.join('；')}</div>
                    )}
                    {item.authority_ref && (
                      <div className="muted">
                        引用规范：{item.authority_ref.document_name}（{item.authority_ref.version}）
                        {item.authority_ref.clause_ref ? ` · ${item.authority_ref.clause_ref}` : ''}
                      </div>
                    )}
                  </li>
                ))}
              </ul>
            ),
          },
        ]}
      />
    )}

    <div className="muted">{review.permissions_unchanged_note}</div>

    {review.triggered_roles.length > 0 && (
      <div>
        <h4>必需审核角色与动态分派建议</h4>
        <ul className="fit-citations">
          {review.triggered_roles.map((item, idx) => (
            <li key={`${item.role}-${item.asset_code ?? idx}`}>
              <strong>{item.role_label}</strong>
              {item.asset_code && <Tag>资产：{item.asset_code}</Tag>}
              {item.assignment_status === 'suggested' && item.suggested_assignee ? (
                <Tag color="blue">
                  建议分派：{item.suggested_assignee.username}（当前未完成待办 {item.suggested_assignee.open_todo_count}）
                </Tag>
              ) : (
                <Tag color="warning">待分配：{item.unassigned_reason ?? '无合格独立人选'}</Tag>
              )}
              <div>触发原因：{item.reasons.join('；')}</div>
              {item.gaps.length > 0 && <div className="muted">待核实缺口：{item.gaps.join('；')}</div>}
            </li>
          ))}
        </ul>
      </div>
    )}

    {review.dq_impacts.length > 0 && (
      <div>
        <h4>数据质量异常影响映射（不直接产生风险等级）</h4>
        <ul className="fit-citations">
          {review.dq_impacts.map((item, idx) => (
            <li key={`${item.asset}-${item.rule_id}-${idx}`}>
              <strong>{`${item.asset} · ${item.rule_id}`}</strong>
              <Tag color={item.triggers_data_owner ? 'warning' : 'default'}>
                {impactLabels[item.impact]}
              </Tag>
              <div>{item.explanation}</div>
            </li>
          ))}
        </ul>
      </div>
    )}
  </section>;
}
