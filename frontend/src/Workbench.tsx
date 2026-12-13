import { Avatar, Button, Empty, Tag } from 'antd';
import { lazy, Suspense, useState } from 'react';
import { Brand, ServiceStatus } from './Auth';
import { request } from './api';
import type { Account } from './api';
import { api } from './api';
import { budgetApi } from './budget-api';
import { governanceApi } from './governance-api';
import { calendarApi } from './calendar-api';
import { useResource } from './resources';
import { accessNames, LoadFailure, Loading, PageHeading } from './ui';

const AccountsPage = lazy(() => import('./Admin').then((module) => ({ default: module.AccountsPage })));
const ProjectsPage = lazy(() => import('./Admin').then((module) => ({ default: module.ProjectsPage })));
const GrantsPage = lazy(() => import('./Grants').then((module) => ({ default: module.GrantsPage })));
const AssetPreviewPage = lazy(() => import('./AssetPreview').then((module) => ({ default: module.AssetPreviewPage })));
const QualityRulesPage = lazy(() => import('./QualityRules').then((module) => ({ default: module.QualityRulesPage })));
const BatchCards = lazy(() => import('./DataBatchCard').then((module) => ({ default: module.BatchCards })));
const KnowledgePage = lazy(() => import('./Knowledge').then((module) => ({ default: module.KnowledgePage })));
const SourceRulesPage = lazy(() => import('./SourceRules').then((module) => ({ default: module.SourceRulesPage })));
const QuestionAnswering = lazy(() => import('./QuestionAnswering').then((module) => ({ default: module.QuestionAnswering })));
const DiagnosisIntake = lazy(() => import('./DiagnosisIntake').then((module) => ({ default: module.DiagnosisIntake })));
const ReportRedrafting = lazy(() => import('./ReportRedrafting').then((module) => ({ default: module.ReportRedrafting })));
const BudgetManagement = lazy(() => import('./BudgetManagement').then((module) => ({ default: module.BudgetManagement })));
const RiskReviewRulesPage = lazy(() => import('./RiskReviewRules').then((module) => ({ default: module.RiskReviewRulesPage })));
const ReviewsPage = lazy(() => import('./Reviews').then((module) => ({ default: module.ReviewsPage })));
const WorkCalendarPage = lazy(() => import('./WorkCalendar').then((module) => ({ default: module.WorkCalendarPage })));
const Retention = lazy(() => import('./Retention'));
const EvaluationQueue = lazy(() => import('./EvaluationQueue'));
const evaluationAccess = (signal: AbortSignal) => request<{ visible: boolean }>('/evaluation/access', { signal });

const views = { projects: '我的项目', qa: '通用问答', diagnosis: '正式诊断', reports: '诊断报告', reviews: '人工审核', assets: '资产预览', requirements: '需求卡', accounts: '账号管理', catalog: '项目管理', grants: '授权管理', quality: '质量规则', knowledge: '知识资料', sourceRules: '来源规则', governanceRules: '风险与审核规则', workCalendar: '工作日历', budget: '预算管理', retention: '存储与清理' } as const;
type View = keyof typeof views | 'evaluation';
const noBudgetAccess = async () => null;
const noGovernanceAccess = async () => null;
const noCalendarAccess = async () => null;

export function Workbench({ account, onLogout, loggingOut }: {
  account: Account;
  onLogout: () => void;
  loggingOut: boolean;
}) {
  const [view, setView] = useState<View>('projects');
  const [selectedAccount, setSelectedAccount] = useState<string>();
  const [selectedIntake, setSelectedIntake] = useState<string>();
  const [qaSession, setQaSession] = useState<string>();
  const isAdmin = account.roles.includes('admin');
  const { data: queue } = useResource(evaluationAccess, 30_000, true);
  const { data: budgetAccess } = useResource(isAdmin ? budgetApi.access : noBudgetAccess, isAdmin ? 30_000 : undefined, true);
  const canAccessBudget = isAdmin && Boolean(budgetAccess?.manage_budget || budgetAccess?.raise_task_limit);
  const { data: governanceAccess } = useResource(isAdmin ? governanceApi.access : noGovernanceAccess, isAdmin ? 30_000 : undefined, true);
  const canAccessGovernance = isAdmin && Boolean(governanceAccess?.publish_risk_rules || governanceAccess?.publish_review_rules);
  const { data: calendarAccess } = useResource(isAdmin ? calendarApi.access : noCalendarAccess, isAdmin ? 30_000 : undefined, true);
  const canAccessCalendar = isAdmin && Boolean(calendarAccess?.manage_work_calendar);

  function openGrants(id: string) {
    setSelectedAccount(id);
    setView('grants');
  }

  function navItem(page: View) {
    return <button type="button" aria-current={view === page ? 'page' : undefined} onClick={() => setView(page)}>
      {page === 'evaluation' ? '评测任务' : views[page]}
    </button>;
  }

  return <div className="workbench">
    <header className="workbench-header">
      <Brand />
      <div className="account-bar">
        <Avatar size="small" aria-hidden="true">{account.username.slice(0, 1).toUpperCase()}</Avatar>
        <span className="account-name">{account.username}</span>
        <Button type="text" onClick={onLogout} loading={loggingOut}>退出登录</Button>
      </div>
    </header>
    <aside className="workbench-sidebar">
      <nav className="workbench-nav" aria-label="工作台导航">
        {navItem('projects')}{navItem('qa')}{navItem('diagnosis')}{navItem('reports')}{navItem('reviews')}{navItem('assets')}{navItem('requirements')}
        {queue?.visible && navItem('evaluation')}
        {isAdmin && <div className="admin-nav">{navItem('accounts')}{navItem('catalog')}{navItem('grants')}{navItem('quality')}{navItem('knowledge')}{navItem('sourceRules')}{canAccessGovernance && navItem('governanceRules')}{canAccessCalendar && navItem('workCalendar')}{canAccessBudget && navItem('budget')}{navItem('retention')}</div>}
      </nav>
      <ServiceStatus />
    </aside>
    <main className="workbench-content">
      <Suspense fallback={<Loading />}>
        {view === 'evaluation' ? <EvaluationQueue accountId={account.id} /> : view === 'qa' ? <QuestionAnswering accountId={account.id} initialSessionId={qaSession} onDiagnose={(id, sessionId) => {
          setSelectedIntake(id);
          setQaSession(sessionId);
          setView('diagnosis');
        }} /> : view === 'diagnosis' ? <DiagnosisIntake accountId={account.id} selected={selectedIntake} onSelect={setSelectedIntake} onQuestion={(id) => {
          setQaSession(id);
          setView('qa');
        }} /> : view === 'reports' ? <ReportRedrafting accountId={account.id} onDraft={(id) => {
          setSelectedIntake(id);
          setView('diagnosis');
        }} /> : view === 'reviews' ? <ReviewsPage account={account} /> : view === 'assets' ? <AssetPreviewPage showRowReferences={isAdmin} /> : view === 'requirements' ? <BatchCards accountId={account.id} /> : view === 'projects' || !isAdmin ? <ProjectDashboard /> : view === 'budget' ?
          canAccessBudget && budgetAccess ? <BudgetManagement accountId={account.id} access={budgetAccess} /> : <ProjectDashboard /> : view === 'governanceRules' ?
          canAccessGovernance && governanceAccess ? <RiskReviewRulesPage accountId={account.id} access={governanceAccess} /> : <ProjectDashboard /> : view === 'workCalendar' ?
          (canAccessCalendar ? <WorkCalendarPage accountId={account.id} /> : <ProjectDashboard />) : view === 'retention' ?
          <Retention accountId={account.id} /> : view === 'accounts' ?
          <AccountsPage account={account} onOpenGrants={openGrants} /> : view === 'catalog' ? <ProjectsPage accountId={account.id} /> : view === 'quality' ? <QualityRulesPage accountId={account.id} /> : view === 'knowledge' ? <KnowledgePage accountId={account.id} /> : view === 'sourceRules' ? <SourceRulesPage accountId={account.id} /> :
          <GrantsPage account={account} selectedAccount={selectedAccount} onSelectAccount={setSelectedAccount} />}
      </Suspense>
    </main>
  </div>;
}

function ProjectDashboard() {
  const { data, error, refresh } = useResource(api.projects);

  return <>
    <PageHeading title="我的项目" description="查看当前账号已获授权的项目及访问范围。" />
    {error ? <LoadFailure error={error} onRetry={refresh} /> : !data ? <Loading /> : data.length === 0 ?
      <div className="surface"><Empty description="当前账号暂无项目授权" /></div> :
      <ul className="project-grid" aria-label="已授权项目">
        {data.map((project) => <li className="surface project-tile" key={project.code}>
          <div><h2>{project.name}</h2><span className="muted project-code">{project.code}</span></div>
          <Tag color={project.access === 'contribute' ? 'blue' : 'default'}>{accessNames[project.access]}</Tag>
        </li>)}
      </ul>}
  </>;
}
