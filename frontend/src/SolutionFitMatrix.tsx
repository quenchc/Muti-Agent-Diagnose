import { useRef, useState } from 'react';
import { errorMessage } from './api';
import { fitDimensions } from './solution-fit';
import type { FitMetric, FitScope, FitStatus, SolutionFit } from './solution-fit';

const statusLabels: Record<FitStatus, string> = {
  supported: '支持', partial: '部分支持', unsupported: '不支持', unknown: '支持情况待确认',
};
const scopeLabels = { included: '已纳入范围', excluded: '不适用', unknown: '范围待确认' };
const routeLabels = { combine: '组合复用', adapt: '局部改造', build: '新建' };
const anchor = (number: string) => `fit-${number.toLowerCase()}`;
const scopeLabel = ({ project_code, customer_code }: FitScope) =>
  customer_code ? `${project_code} · 客户 ${customer_code}` : project_code;
const metricLabel = ({ amount, unit }: FitMetric) => {
  if (unit === 'months') return `${amount} 个月`;
  return amount % 60 === 0 ? `${amount / 60} 分钟` : `${amount} 秒`;
};

function Citations({ fit, ids, onReadClause }: { fit: SolutionFit; ids: string[]; onReadClause?: (url: string) => void }) {
  if (!ids.length) return null;
  return <ul className="fit-citations" aria-label="版本依据">{[...new Set(ids)].map((id) => {
    const ref = fit.evidence[id];
    if (!ref) return null;
    const path = `/api/v1/documents/${encodeURIComponent(ref.document_id)}/versions/${ref.version_no}`;
    const query = new URLSearchParams({ start: `${ref.start}`, end: `${ref.end}` });
    const url = `${path}/clauses/${encodeURIComponent(ref.region_id)}/read?${query}`;
    const label = `${ref.filename} · V${ref.version_no} · ${ref.region_id}`;
    return <li key={id}>{onReadClause ? <button type="button" className="link-button" onClick={() => onReadClause(url)}>{label}</button> : <a href={url} target="_blank" rel="noreferrer">{label}</a>}</li>;
  })}</ul>;
}

function RowLinks({ numbers, fit }: { numbers: string[]; fit: SolutionFit }) {
  return <span className="fit-row-links">{numbers.map((number) => {
    const row = fit.rows.find((entry) => entry.number === number);
    return <a key={number} href={`#${anchor(number)}`}>{row?.dimension} · {number}</a>;
  })}</span>;
}

export function SolutionFitMatrix({ fit, version, recheck, onReadClause, revised }: {
  fit: SolutionFit; version: number; revised?: boolean; recheck: () => Promise<void>; onReadClause?: (url: string) => void;
}) {
  const article = useRef<HTMLElement>(null);
  const [printing, setPrinting] = useState(false);
  const [error, setError] = useState('');
  const dimensions = [...fitDimensions, ...Object.keys(fit.dimensions).filter(
    (name) => !fitDimensions.some((preset) => preset === name),
  )];
  const rows = new Map(fit.rows.map((row) => [row.number, row]));
  const candidates = [...new Set([...fit.recommendations.map((item) => item.candidate),
    ...Object.keys(fit.candidates).sort()])];

  async function print() {
    setPrinting(true);
    setError('');
    try {
      await recheck();
      if (!article.current?.isConnected) return;
      document.body.classList.add('print-solution-fit');
      try { window.print(); } finally { document.body.classList.remove('print-solution-fit'); }
    } catch (failure) {
      setError(errorMessage(failure));
    } finally {
      setPrinting(false);
    }
  }

  return <section ref={article} className="surface solution-fit" aria-labelledby="solution-fit-heading">
    <header className="fit-header">
      <h2 id="solution-fit-heading">方案适配矩阵 <small>{revised && '聚合候选 V2 · '}报告 V{version}</small></h2>
      <button type="button" className="fit-print" disabled={printing} onClick={() => void print()}>打印适配矩阵</button>
    </header>
    {error && <p className="fit-print" role="alert">{error}</p>}
    <section className="fit-summary" aria-label="推荐摘要">
      <h3>推荐摘要</h3>
      {!fit.recommendations.some(item => !item.technical_only) && <p>当前证据尚未核实可直接复用的方案。</p>}
      {!!fit.pending_checks?.length && <p>落地前仍需核实：{fit.pending_checks.join('、')}</p>}
      {fit.recommendations.map((item) => <div key={item.candidate} className="fit-summary-line">
        <p><strong>{item.technical_only && '技术匹配 · '}{item.candidate}</strong>{' '}{item.reason}。 <RowLinks fit={fit} numbers={item.required} /></p>
        {item.advantages.map(({ number, label, evidence, measures }) => <div key={`${number}/${label}`}>
          {label}{measures.length > 0 && <> · {measures.map(({ scope, metric }) =>
            metric ? `${scopeLabel(scope)} ${metricLabel(metric)}` : '').filter(Boolean).join('、')}</>}
          {' '}<RowLinks fit={fit} numbers={[number]} /><Citations fit={fit} ids={evidence} onReadClause={onReadClause} />
        </div>)}
      </div>)}
      {candidates.filter((code) => !fit.candidates[code].direct_reuse).map((code) => {
        const { strengths } = fit.candidates[code];
        const known = [...new Set(strengths.map(({ label }) => label))];
        const gaps = fit.gaps.length === 1 ? fit.gaps.filter(({ candidates: affected }) =>
          affected.length === 1 && affected.includes(code)) : [];
        return <p key={code}><strong>{code}</strong>{' '}{known.length ? `已核实支持${known.join('、')}` : '当前证据不足以核实适配能力'}
          {gaps.length ? `，${gaps.map(({ label, status }) => `${label}${statusLabels[status]}`).join('、')}` : ''}。</p>;
      })}
      {fit.gaps.length > 0 && <div className="fit-gaps">
        <h4>必需条件缺口</h4>
        <ul>{fit.gaps.map((gap) => <li key={`${gap.key}/${gap.status}/${gap.scopes.map(scopeLabel).join('/')}`}>
          <strong>{gap.candidates.join('、')}</strong> · {gap.label} · {statusLabels[gap.status]}
          {gap.scopes.length > 0 && <> · {gap.scopes.map(scopeLabel).join('、')}</>}
          {' '}<RowLinks fit={fit} numbers={gap.numbers} /><Citations fit={fit} ids={gap.evidence} onReadClause={onReadClause} />
        </li>)}</ul>
      </div>}
      {fit.limitations.map((message) => <p className="fit-note" key={message}>{message}</p>)}
    </section>
    {candidates.length > 0 && <section className="fit-candidate-sources" aria-label="候选来源">
      <h3>候选来源</h3>
      {candidates.map((code) => <div key={code}><strong>{code}</strong><Citations fit={fit} ids={fit.candidates[code].sources} onReadClause={onReadClause} /></div>)}
    </section>}
    {dimensions.map((name) => {
      const dimension = fit.dimensions[name];
      if (!dimension) return null;
      return <section className="fit-dimension" aria-label={name} key={name}>
        <h3>{name} <small>{scopeLabels[dimension.scope]}</small></h3>
        {dimension.question && <p>{dimension.question}</p>}
        {dimension.references.map((ref) => <p key={ref.number}>
          <a href={`#${anchor(ref.number)}`}>参见 {ref.dimension} · {ref.number}</a>{' '}{ref.reason}
        </p>)}
        {dimension.requirements.map((number) => {
          const row = rows.get(number);
          if (!row) return null;
          return <article id={anchor(number)} key={number} tabIndex={-1} className="fit-requirement">
            <h4>{row.number} · {row.text} <small>{row.priority === 'required' ? '必须满足' : '可协商'}</small></h4>
            {candidates.length === 0 && <p>等待可核实的候选方案及适用依据。</p>}
            {candidates.length > 0 && <table className="fit-table">
              <thead>
                <tr className="fit-print-identity"><th colSpan={3}>{name} · {row.number}</th></tr>
                <tr><th scope="col">候选方案</th><th scope="col">判断</th><th scope="col">条件、范围与依据</th></tr>
              </thead>
              <tbody>{candidates.map((code) => {
                const cell = row.cells[code];
                return <tr key={code}><th scope="row">{code}</th><td>{statusLabels[cell.status]}</td>
                  <td>{cell.conditions.map((condition) => <div key={condition.key} className="fit-condition">
                    <strong>{condition.label}</strong>
                    {condition.scopes.length === 0 && <p>{statusLabels[condition.status]}</p>}
                    {condition.scopes.map(({ scope, status, evidence, metric, source_count, fact_status, conflict }) => <div key={scopeLabel(scope)}>
                      {scopeLabel(scope)} · {conflict ? '依据冲突，待核实' : statusLabels[status]}{metric && <> · {metricLabel(metric)}</>}
                      {row.min_sources === 2 && (status === 'supported' || fact_status === 'supported') &&
                        <> · 已核实 {source_count ?? 0}/2 份独立来源</>}
                      <Citations fit={fit} ids={evidence} onReadClause={onReadClause} />
                    </div>)}
                  </div>)}</td></tr>;
              })}</tbody>
            </table>}
          </article>;
        })}
      </section>;
    })}
    {fit.concepts.length > 0 && <section className="fit-concepts" aria-label="建设建议">
      <h3>建设建议，待验证</h3>
      {fit.concepts.map((item) => <article key={item.kind}>
        <h4>{routeLabels[item.kind]}</h4>
        <p>前提 · {item.assumptions.join('。')}</p>
        <p>待验证 · {item.verifications.join('。')} <RowLinks fit={fit} numbers={item.requirements} /></p>
        <p>人工评审 · {item.reviews.join('、')}</p>
      </article>)}
    </section>}
  </section>;
}
