import { Alert, Button, Empty, Space, Table, Tag } from 'antd';
import type { ReactNode } from 'react';
import { useState } from 'react';
import { ClauseReader } from './ClauseReader';
import { GovernanceSummary } from './GovernanceSummary';
import { SolutionFitMatrix } from './SolutionFitMatrix';
import type {
  BlockOrigin,
  ChapterStatus,
  EvidenceEntry,
  LookupFinding,
  LookupGap,
  LookupSources,
  ReportBlock,
  ReportChapter,
  SourceResolution,
  TargetedLookup,
  WebReport,
} from './report-api';
import { downloadReportPdf } from './report-api';

const reviewStatusMap: Record<string, string> = {
  not_triggered: '未触发人工审核',
  approved: '当时审核通过',
  rejected: '当时审核驳回',
  in_review: '审核中',
  paused: '审核已暂停',
  withdrawn: '审核已撤回',
  closed: '审核已关闭',
  returned: '已退回补充',
  pending_assignment: '待分派审核人',
};

const originColors: Record<BlockOrigin, string> = {
  ai_analysis: 'blue',
  gap: 'orange',
  human_review: 'purple',
  system_record: 'default',
};

const chapterStatusColors: Record<ChapterStatus, string> = {
  populated: 'green',
  no_result: 'default',
  not_applicable: 'default',
  incomplete: 'orange',
};

const stopLabels = {
  sufficient: '已取得所需依据',
  no_progress: '本轮未改变判断，已停止补查',
  budget: '本次调用额度已用尽',
  round_limit: '已达到四轮补查上限',
};
const changeLabels = {
  fact_verified: '核实了原有缺口',
  conflict_resolved: '已解决依据冲突',
  candidate_excluded: '已排除候选',
  scope_narrowed: '缩小了待核实范围',
  independent_source: '取得第二份独立来源',
};
const findingLabels = {
  unknown: '待核实',
  partial: '部分核实',
  conflict: '依据冲突',
  verified: '已有核实依据',
  unsupported: '确认不支持',
};
const expertLabels = {
  solutions: '方案专家',
  compliance: '安全合规专家',
  assets: '数据资产专家',
};
const sourceStates = {
  confirmed: '已按来源规则采用',
  conflict: '来源冲突待核实',
  needs_verification: '待核实',
  no_result: '无可用来源',
} as const;

const gapLabel = ({ number, label, scope, candidate }: LookupGap) =>
  [number, label, scope?.project_code, scope?.customer_code && `客户 ${scope.customer_code}`, candidate]
    .filter(Boolean)
    .join(' · ');

export function ReportView({
  report,
  onRecheck,
  onStartNewDiagnosis,
  startingNewDiagnosis,
  audienceSection,
}: {
  report: WebReport;
  onRecheck: () => Promise<void>;
  onStartNewDiagnosis?: (intakeId?: string | null) => void;
  startingNewDiagnosis?: boolean;
  audienceSection?: ReactNode;
}) {
  const [readingUrl, setReadingUrl] = useState<string>();
  const [exporting, setExporting] = useState(false);
  const [exportError, setExportError] = useState('');
  const [exportNote, setExportNote] = useState('');

  const evidenceByCode = new Map(report.evidence.map((entry) => [entry.code, entry]));
  const exportBlocked = report.export_eligibility?.allowed === false;

  async function handleExportPdf() {
    setExporting(true);
    setExportError('');
    setExportNote('');
    try {
      const meta = await downloadReportPdf(report.pdf_url, `${report.report_code}.pdf`);
      const cacheLabel = meta.cacheState === 'hit' ? '（命中状态与权限指纹缓存）' : '（已生成新快照）';
      setExportNote(
        `已导出报告 V${report.version_no} 的静态 PDF 快照${cacheLabel}` +
          (meta.exportedAt ? `，导出时间：${meta.exportedAt}` : '') +
          '；离线 PDF 不自动反映后续状态变化。',
      );
    } catch (failure) {
      setExportError(failure instanceof Error ? failure.message : 'PDF 导出失败');
    } finally {
      setExporting(false);
    }
  }

  return (
    <div className="web-report" aria-label="八章诊断报告">
      <section className="surface batch-card report-header-card" aria-label="报告头与状态">
        <div className="intake-actions">
          <h2>
            {report.report_code} · 报告 V{report.version_no}
          </h2>
          <Tag>需求 V{report.requirement_version_no}</Tag>
          <Tag color={report.diagnosis_status === 'complete' ? 'blue' : 'orange'}>
            AI 诊断：{report.diagnosis_status_label}
          </Tag>
          <Tag
            color={
              report.review_status === 'approved'
                ? 'green'
                : report.review_status === 'rejected'
                  ? 'red'
                  : 'purple'
            }
          >
            人工审核：{report.review_status_label}
          </Tag>
          {report.is_latest_version ? (
            <Tag color="cyan">当前最新报告版本</Tag>
          ) : (
            <Tag color="volcano">历史版本（最新为 V{report.latest_version_no}）</Tag>
          )}
          <Button
            type="primary"
            loading={exporting}
            disabled={exportBlocked}
            onClick={() => void handleExportPdf()}
          >
            导出 PDF
          </Button>
        </div>

        <p className="muted report-meta-line">
          项目范围：{report.project_codes.join('、') || '—'} · 报告生成：
          {new Date(report.created_at).toLocaleString('zh-CN')} · 一致性指纹：
          <code>{report.content_fingerprint.slice(0, 16)}</code>
        </p>

        {exportBlocked && report.export_eligibility && (
          <Alert
            type="warning"
            showIcon
            title="已用证据权限变化，已阻止整份 PDF 导出"
            description={report.export_eligibility.message}
            action={
              report.export_eligibility.can_start_new_diagnosis && onStartNewDiagnosis ? (
                <Button
                  type="primary"
                  size="small"
                  loading={startingNewDiagnosis}
                  onClick={() => onStartNewDiagnosis(report.export_eligibility?.follow_up_intake_id)}
                >
                  按当前权限发起新诊断
                </Button>
              ) : undefined
            }
          />
        )}

        <Alert
          type={report.ai_completed_not_approved ? 'info' : 'success'}
          showIcon
          title={report.status_separation_notice}
        />

        {exportNote && <Alert type="success" showIcon title={exportNote} />}
        {exportError && <Alert type="error" showIcon title={exportError} />}

        {report.basis_impacts &&
          (report.basis_impacts.needs_rediagnosis || report.basis_impacts.needs_check) && (
            <Alert
              type={report.basis_impacts.needs_rediagnosis ? 'error' : 'warning'}
              showIcon
              title={
                <Space wrap>
                  {report.basis_impacts.original_review_status && (
                    <Tag
                      color={
                        report.basis_impacts.original_review_status === 'approved'
                          ? 'success'
                          : 'default'
                      }
                    >
                      原审核状态：
                      {reviewStatusMap[report.basis_impacts.original_review_status] ??
                        report.basis_impacts.original_review_status}
                    </Tag>
                  )}
                  <Tag color={report.basis_impacts.needs_rediagnosis ? 'error' : 'warning'}>
                    {report.basis_impacts.needs_rediagnosis ? '现需重新诊断' : '依据变化待核查'}
                  </Tag>
                </Space>
              }
              description={
                <ul>
                  {report.basis_impacts.current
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
      </section>

      <nav className="surface batch-card report-toc" aria-label="八章目录">
        <strong>八章目录</strong>
        <ol className="report-toc-list">
          {report.chapters.map((chapter) => (
            <li key={chapter.key}>
              <a href={`#report-chapter-${chapter.key}`}>
                {chapter.order}. {chapter.title}
              </a>
              <Tag color={chapterStatusColors[chapter.status]}>{chapter.status_label}</Tag>
            </li>
          ))}
        </ol>
      </nav>

      {report.chapters.map((chapter) => (
        <ChapterSection
          key={chapter.key}
          chapter={chapter}
          report={report}
          evidenceByCode={evidenceByCode}
          onReadClause={setReadingUrl}
          onRecheck={onRecheck}
          audienceSection={chapter.key === 'confirmed_requirement' ? audienceSection : undefined}
        />
      ))}

      {readingUrl && (
        <ClauseReader
          url={readingUrl}
          onClose={() => setReadingUrl(undefined)}
          onRead={setReadingUrl}
        />
      )}
    </div>
  );
}

function ChapterSection({
  chapter,
  report,
  evidenceByCode,
  onReadClause,
  onRecheck,
  audienceSection,
}: {
  chapter: ReportChapter;
  report: WebReport;
  evidenceByCode: Map<string, EvidenceEntry>;
  onReadClause: (url: string) => void;
  onRecheck: () => Promise<void>;
  audienceSection?: ReactNode;
}) {
  const plans = chapter.blocks.filter(block => block.metadata?.plan_version);
  return (
    <section
      id={`report-chapter-${chapter.key}`}
      className="surface batch-card report-chapter"
      aria-label={`${chapter.order}. ${chapter.title}`}
    >
      <header className="report-chapter-header">
        <h3>
          {chapter.order}. {chapter.title}
        </h3>
        <Tag color={chapterStatusColors[chapter.status]}>{chapter.status_label}</Tag>
      </header>

      {plans.length > 0 && (
        <section aria-label="候选方案对比">
          <p>候选方案版本与报告版本分别编号。当前候选按本版规则确定必审角色，审核通过不会授予数据权限。</p>
          <div className="revision-plans">
            {plans.map(block => <BlockCard key={block.title} block={block}
              evidenceByCode={evidenceByCode} onReadClause={onReadClause} />)}
          </div>
        </section>
      )}
      {chapter.blocks.filter(block => !block.metadata?.plan_version).map((block, index) => (
        <BlockCard
          key={`${chapter.key}-${index}-${block.title}`}
          block={block}
          evidenceByCode={evidenceByCode}
          onReadClause={onReadClause}
        />
      ))}

      {chapter.empty_reason && (
        <div className="report-empty-reason" role="note">
          {chapter.empty_reason}
        </div>
      )}

      {chapter.supplements.map((sup) => (
        <section
          key={sup.key}
          className="report-supplement"
          aria-label={`按需补充：${sup.title}`}
        >
          <div className="intake-actions">
            <h4>{sup.title}</h4>
            <Tag color="green">按需补充</Tag>
          </div>
          <p className="muted">触发条件：{sup.trigger_reason}</p>
          {sup.blocks.map((block, index) => (
            <BlockCard
              key={`${sup.key}-${index}-${block.title}`}
              block={block}
              evidenceByCode={evidenceByCode}
              onReadClause={onReadClause}
            />
          ))}
        </section>
      ))}

      {chapter.key === 'confirmed_requirement' && audienceSection}

      {chapter.key === 'solution_reuse' && report.solution_fit && (
        <SolutionFitMatrix
          fit={report.solution_fit}
          revised={plans.length === 2}
          version={report.version_no}
          recheck={onRecheck}
          onReadClause={onReadClause}
        />
      )}

      {chapter.key === 'risks_and_actions' && (
        <>
          {report.governance && <GovernanceSummary governance={report.governance} />}
          {report.source_resolutions && report.source_resolutions.length > 0 && (
            <SourceResolutionsBlock
              resolutions={report.source_resolutions}
              onReadClause={onReadClause}
            />
          )}
        </>
      )}

      {chapter.key === 'open_items_and_limitations' && report.targeted_lookup && (
        <LookupHistoryBlock
          lookup={report.targeted_lookup}
          sources={report.lookup_sources ?? {}}
          onReadClause={onReadClause}
        />
      )}

      {chapter.key === 'evidence_and_versions' && (
        <EvidenceTable evidence={report.evidence} onReadClause={onReadClause} />
      )}
    </section>
  );
}

function BlockCard({
  block,
  evidenceByCode,
  onReadClause,
}: {
  block: ReportBlock;
  evidenceByCode: Map<string, EvidenceEntry>;
  onReadClause: (url: string) => void;
}) {
  return (
    <article className={`report-block report-block-${block.origin}`}>
      <div className="intake-actions">
        <strong>{block.title}</strong>
        <Tag color={originColors[block.origin]}>{block.origin_label}</Tag>
      </div>
      {block.summary && <p>{block.summary}</p>}
      {block.details.length > 0 && (
        <ul>
          {block.details.map((line, index) => (
            <li key={`${line}-${index}`}>{line}</li>
          ))}
        </ul>
      )}
      {block.evidence_codes.length > 0 && (
        <Space wrap className="report-evidence-chips">
          {block.evidence_codes.map((code) => {
            const ev = evidenceByCode.get(code);
            if (!ev) return <Tag key={code}>{code}</Tag>;
            if (ev.read_url) {
              return (
                <Button
                  key={code}
                  size="small"
                  type="link"
                  onClick={() => onReadClause(ev.read_url!)}
                >
                  [{code}] {ev.title} {ev.version_label}
                </Button>
              );
            }
            return (
              <Tag key={code}>
                [{code}] {ev.title} {ev.version_label}
              </Tag>
            );
          })}
        </Space>
      )}
    </article>
  );
}

function EvidenceTable({
  evidence,
  onReadClause,
}: {
  evidence: EvidenceEntry[];
  onReadClause: (url: string) => void;
}) {
  if (!evidence.length) {
    return <Empty description="暂无可展示的外部证据条目" />;
  }
  return (
    <Table<EvidenceEntry>
      rowKey="code"
      size="small"
      pagination={false}
      dataSource={evidence}
      columns={[
        {
          title: '编号',
          dataIndex: 'code',
          width: 112,
          render: (code: string, record: EvidenceEntry) => (
            <Space direction="vertical" size={2}>
              <strong>{code}</strong>
              {record.relation && (
                <Tag color="cyan">
                  {record.relation}
                  {record.parent_evidence_code ? ` · ${record.parent_evidence_code}` : ''}
                </Tag>
              )}
            </Space>
          ),
        },
        { title: '文档 / 来源', dataIndex: 'title' },
        { title: '版本', dataIndex: 'version_label', width: 90 },
        {
          title: '定位',
          render: (_, record) =>
            [record.headings.join(' / '), record.location_label].filter(Boolean).join(' · ') || '—',
        },
        {
          title: '状态',
          dataIndex: 'status',
          width: 96,
          render: (value: EvidenceEntry['status']) => (
            <Tag color={value === 'verified' ? 'green' : 'orange'}>
              {value === 'verified' ? '已核实' : '待核实'}
            </Tag>
          ),
        },
        {
          title: '已发布原文摘录',
          dataIndex: 'excerpt',
          render: (text: string) => text || '—',
        },
        {
          title: '阅读视图',
          width: 150,
          render: (_, record) =>
            record.read_url ? (
              <Space direction="vertical" size={0}>
                <Button
                  type="link"
                  size="small"
                  onClick={() => onReadClause(record.read_url!)}
                >
                  打开条款阅读
                </Button>
                {record.references.map((ref) => (
                  <Button
                    key={ref.region_id}
                    type="link"
                    size="small"
                    onClick={() => onReadClause(ref.read_url)}
                  >
                    附表：{ref.label}
                  </Button>
                ))}
              </Space>
            ) : (
              <span className="muted">非条款记录</span>
            ),
        },
      ]}
    />
  );
}

function LookupCitations({
  refs,
  sources,
  onReadClause,
}: {
  refs: LookupFinding['evidence'];
  sources: LookupSources;
  onReadClause: (url: string) => void;
}) {
  const keys = new Set(
    refs
      .filter((ref): ref is { kind: 'clause'; version_id: string; region_id: string } => ref.kind === 'clause')
      .map((ref) => `${ref.version_id}:${ref.region_id}`),
  );
  const citations = [...keys].map((key) => sources[key]).filter(Boolean);
  if (!citations.length) return null;
  return (
    <ul className="fit-citations" aria-label="补查条款">
      {citations.map(({ label, url }) => (
        <li key={url}>
          <Button type="link" size="small" onClick={() => onReadClause(url)}>
            {label}
          </Button>
        </li>
      ))}
    </ul>
  );
}

function LookupHistoryBlock({
  lookup,
  sources,
  onReadClause,
}: {
  lookup: TargetedLookup;
  sources: LookupSources;
  onReadClause: (url: string) => void;
}) {
  const shown = new Set(
    lookup.history
      .filter(({ after }) => after.status === 'verified' && after.value)
      .map(({ target }) => gapLabel(target)),
  );
  const otherPolicies = (lookup.verified_policies ?? []).filter(
    ({ target }) => !shown.has(gapLabel(target)),
  );
  return (
    <section className="report-subpanel" aria-label="定向补查记录">
      <h4>定向补查记录</h4>
      <p>{stopLabels[lookup.stop_reason]}</p>
      {lookup.history.length > 0 && (
        <ol>
          {lookup.history.map(({ round, target, before, after, change, inspected }) => (
            <li key={round}>
              <strong>{gapLabel(target)}</strong> · {expertLabels[target.expert]}
              <p>
                {before.status !== after.status && `${findingLabels[before.status]} → `}
                {findingLabels[after.status]} · {change ? changeLabels[change] : '没有有效进展'}
                {change === 'independent_source' &&
                  `（${before.source_count} → ${after.source_count} 份）`}
              </p>
              {after.value && after.status === 'verified' && <p>{after.value}</p>}
              <LookupCitations
                refs={[...before.evidence, ...after.evidence, ...(inspected ?? [])]}
                sources={sources}
                onReadClause={onReadClause}
              />
            </li>
          ))}
        </ol>
      )}
      {otherPolicies.length > 0 && (
        <dl>
          {otherPolicies.map(({ target, finding }) => (
            <div key={gapLabel(target)}>
              <dt>{gapLabel(target)}</dt>
              <dd>
                {finding.value}
                <LookupCitations
                  refs={finding.evidence}
                  sources={sources}
                  onReadClause={onReadClause}
                />
              </dd>
            </div>
          ))}
        </dl>
      )}
      {lookup.unresolved.length > 0 && (
        <>
          <h5>待核实缺口</h5>
          <ul>
            {lookup.unresolved.map((gap, index) => (
              <li key={`${gapLabel(gap)}-${index}`}>{gapLabel(gap)}</li>
            ))}
          </ul>
        </>
      )}
      {lookup.clarification && <p>{lookup.clarification}</p>}
    </section>
  );
}

function SourceResolutionsBlock({
  resolutions,
  onReadClause,
}: {
  resolutions: SourceResolution[];
  onReadClause: (url: string) => void;
}) {
  return (
    <section className="report-subpanel" aria-label="来源依据与待核实事项">
      <h4>来源规则采用与待核实依据</h4>
      <ul className="fit-citations">
        {resolutions.map((item, idx) => (
          <li key={`${item.project_code}-${item.topic}-${item.fact_key}-${idx}`}>
            <strong>{`${item.project_code} · ${item.topic} / ${item.fact_key}`}</strong>
            <Tag color={item.state === 'confirmed' ? 'success' : 'warning'}>
              {sourceStates[item.state]}
            </Tag>
            {item.unverified_claim ? (
              <div>
                <Tag color="warning">{item.unverified_claim.status_label}</Tag>
                <span>{item.unverified_claim.presentation}</span>
                <div className="muted">
                  来源版本：{item.unverified_claim.filename ?? '已发布资料'} v
                  {item.unverified_claim.document_version ?? 1}
                  {item.unverified_claim.location.region_id &&
                    ` · ${item.unverified_claim.location.region_id}`}
                  {item.unverified_claim.location.read_url && (
                    <>
                      {' · '}
                      <Button
                        type="link"
                        size="small"
                        onClick={() => onReadClause(item.unverified_claim!.location.read_url!)}
                      >
                        查看条款原文
                      </Button>
                    </>
                  )}
                </div>
                <div className="muted">
                  适用范围：{item.unverified_claim.applicable_scope.project_code}（
                  {item.unverified_claim.applicable_scope.valid_from} 至{' '}
                  {item.unverified_claim.applicable_scope.valid_until ?? '长期'}）
                </div>
                <div className="muted">
                  核实要求：{item.unverified_claim.verification_basis} · 核实人：
                  {item.unverified_claim.verifier_label}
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
                      <>
                        {' · '}
                        <Button
                          type="link"
                          size="small"
                          onClick={() => onReadClause(entry.citation.read_url!)}
                        >
                          {entry.citation.filename ?? '查看条款原文'} v
                          {entry.citation.version_no ?? 1}
                        </Button>
                      </>
                    )}
                  </div>
                ))}
                {item.rule_versions.length > 0 && (
                  <div className="muted">
                    绑定规则版本：
                    {item.rule_versions
                      .map((rv) => (typeof rv === 'string' ? rv : `${rv.topic} v${rv.version_no}`))
                      .join('、')}
                  </div>
                )}
              </div>
            )}
          </li>
        ))}
      </ul>
    </section>
  );
}
