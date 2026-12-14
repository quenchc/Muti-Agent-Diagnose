import { Avatar, Button, Drawer, Empty, Input, Segmented, Tag } from 'antd';
import { lazy, Suspense, useState } from 'react';
import { Brand, ServiceStatus } from './Auth';
import {
  ApartmentOutlined, AuditOutlined, CalendarOutlined, CheckSquareOutlined, CommentOutlined,
  DatabaseOutlined, ExperimentOutlined, FileDoneOutlined, FileSearchOutlined, FolderOpenOutlined,
  FundProjectionScreenOutlined, IdcardOutlined, MenuOutlined, NodeIndexOutlined, ReadOutlined,
  ReloadOutlined, SafetyCertificateOutlined, SearchOutlined, SettingOutlined, TeamOutlined,
  WalletOutlined, ArrowRightOutlined, LogoutOutlined,
} from '@ant-design/icons';
import type { Account } from './api';
import { api, request } from './api';
import { budgetApi } from './budget-api';
import { governanceApi } from './governance-api';
import { calendarApi } from './calendar-api';
import { useResource } from './resources';
import { accessNames, LoadFailure, Loading } from './ui';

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

const views = { evaluation: '评测任务', projects: '我的项目', qa: '通用问答', diagnosis: '正式诊断', reports: '诊断报告', reviews: '人工审核', assets: '资产预览', requirements: '需求卡', accounts: '账号管理', catalog: '项目管理', grants: '授权管理', quality: '质量规则', knowledge: '知识资料', sourceRules: '来源规则', governanceRules: '风险与审核规则', workCalendar: '工作日历', budget: '预算管理', retention: '存储与清理' } as const;
type View = keyof typeof views;
const icons = {
  projects: FolderOpenOutlined, qa: CommentOutlined, diagnosis: FileSearchOutlined,
  reports: FundProjectionScreenOutlined, reviews: AuditOutlined, assets: DatabaseOutlined,
  requirements: FileDoneOutlined, evaluation: ExperimentOutlined, accounts: TeamOutlined,
  catalog: ApartmentOutlined, grants: IdcardOutlined, quality: CheckSquareOutlined,
  knowledge: ReadOutlined, sourceRules: NodeIndexOutlined, governanceRules: SafetyCertificateOutlined,
  workCalendar: CalendarOutlined, budget: WalletOutlined, retention: SettingOutlined,
} satisfies Record<View, typeof FolderOpenOutlined>;
const noBudgetAccess = async () => null;
const noGovernanceAccess = async () => null;
const noCalendarAccess = async () => null;

export function Workbench({ account, onLogout, loggingOut }: {
  account: Account;
  onLogout: () => void;
  loggingOut: boolean;
}) {
  const [view, setView] = useState<View>('projects');
  const [menuOpen, setMenuOpen] = useState(false);
  const [qaProject, setQaProject] = useState<string>();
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

  function navigate(page: View) {
    setMenuOpen(false);
    if (page !== view) {
      setView(page);
      window.scrollTo(0, 0);
    }
  }

  function navItem(page: View) {
    const Icon = icons[page];
    return <button type="button" aria-current={current === page ? 'page' : undefined}
      onClick={() => navigate(page)}><Icon />{views[page]}</button>;
  }

  const unavailable = (view === 'evaluation' && !queue?.visible)
    || (view === 'budget' && !canAccessBudget)
    || (view === 'governanceRules' && !canAccessGovernance)
    || (view === 'workCalendar' && !canAccessCalendar);
  const current = unavailable ? 'projects' : view;
  const navigation = <nav className="workbench-nav" aria-label="工作台导航">
    <div className="nav-label">工作空间</div>
    {navItem('projects')}{navItem('qa')}{navItem('diagnosis')}{navItem('reports')}
    {navItem('reviews')}{navItem('assets')}{navItem('requirements')}
    {queue?.visible && navItem('evaluation')}
    {isAdmin && <div className="admin-nav">
      <div className="nav-label">系统管理</div>
      {navItem('accounts')}{navItem('catalog')}{navItem('grants')}{navItem('quality')}
      {navItem('knowledge')}{navItem('sourceRules')}
      {canAccessGovernance && navItem('governanceRules')}
      {canAccessCalendar && navItem('workCalendar')}
      {canAccessBudget && navItem('budget')}{navItem('retention')}
    </div>}
  </nav>;

  function dashboard() {
    return <ProjectDashboard onAsk={(project) => {
      setQaProject(project);
      setQaSession(undefined);
      navigate('qa');
    }} onDiagnose={() => navigate('diagnosis')} />;
  }

  function content() {
    const accountId = account.id;
    switch (current) {
      case 'projects': return dashboard();
      case 'evaluation': return <EvaluationQueue accountId={accountId} />;
      case 'qa': return <QuestionAnswering accountId={accountId} initialSessionId={qaSession}
        initialProject={qaProject} onDiagnose={(id, sessionId) => {
          setSelectedIntake(id);
          setQaSession(sessionId);
          navigate('diagnosis');
        }} />;
      case 'diagnosis': return <DiagnosisIntake accountId={accountId} selected={selectedIntake}
        onSelect={setSelectedIntake} onQuestion={(id) => {
          setQaProject(undefined);
          setQaSession(id);
          navigate('qa');
        }} />;
      case 'reports': return <ReportRedrafting accountId={accountId} onDraft={(id) => {
        setSelectedIntake(id);
        navigate('diagnosis');
      }} />;
      case 'reviews': return <ReviewsPage account={account} />;
      case 'assets': return <AssetPreviewPage showRowReferences={isAdmin} />;
      case 'requirements': return <BatchCards accountId={accountId} />;
    }
    if (!isAdmin) return dashboard();
    switch (current) {
      case 'budget': return budgetAccess && <BudgetManagement accountId={accountId} access={budgetAccess} />;
      case 'governanceRules': return governanceAccess && <RiskReviewRulesPage accountId={accountId} access={governanceAccess} />;
      case 'workCalendar': return <WorkCalendarPage accountId={accountId} />;
      case 'retention': return <Retention accountId={accountId} />;
      case 'accounts': return <AccountsPage account={account} onOpenGrants={openGrants} />;
      case 'catalog': return <ProjectsPage accountId={accountId} />;
      case 'quality': return <QualityRulesPage accountId={accountId} />;
      case 'knowledge': return <KnowledgePage accountId={accountId} />;
      case 'sourceRules': return <SourceRulesPage accountId={accountId} />;
      case 'grants': return <GrantsPage account={account} selectedAccount={selectedAccount} onSelectAccount={setSelectedAccount} />;
    }
  }

  return <div className="workbench">
    <header className="workbench-header">
      <Button className="mobile-menu" type="text" icon={<MenuOutlined />} aria-label="打开导航" onClick={() => setMenuOpen(true)} />
      <Brand />
      <div className="account-bar">
        <ServiceStatus />
        <Avatar size={32} aria-hidden="true">{account.username.slice(0, 1).toUpperCase()}</Avatar>
        <span className="account-name">{account.username}</span>
        <Button type="text" aria-label="退出登录" title="退出登录" icon={<LogoutOutlined />} onClick={onLogout} loading={loggingOut} />
      </div>
    </header>
    <aside className="workbench-sidebar">{navigation}</aside>
    <Drawer placement="left" title="工作台导航" open={menuOpen} onClose={() => setMenuOpen(false)}
      size={262} destroyOnHidden>{navigation}</Drawer>
    <main className="workbench-content">
      <Suspense fallback={<Loading />}>{content()}</Suspense>
    </main>
  </div>;
}

function ProjectDashboard({ onAsk, onDiagnose }: {
  onAsk: (project?: string) => void;
  onDiagnose: () => void;
}) {
  const { data, error, refresh } = useResource(api.projects, 30_000, true);
  const [query, setQuery] = useState('');
  const [access, setAccess] = useState('all');
  const term = query.trim().toLowerCase();
  const projects = data?.filter(p => (access === 'all' || p.access === access)
    && (p.name.toLowerCase().includes(term) || p.code.toLowerCase().includes(term)));

  return <>
    <section className="project-hero">
      <div className="art-kicker">CXO / WORKSPACE</div>
      <h1>我的项目</h1>
      <p>在授权范围内检索资料，或从需求卡开始诊断。</p>
      <div className="hero-actions">
        <Button icon={<CommentOutlined />} onClick={() => onAsk()}>通用问答</Button>
        <Button icon={<FileSearchOutlined />} onClick={onDiagnose}>正式诊断</Button>
      </div>
    </section>
    <div className="page-heading">
      <div>
        <h2>已授权项目{data && ` · ${data.length}`}</h2>
        <p className="section-intro">选择项目，为新会话预设资料范围。</p>
      </div>
      <Button onClick={refresh} icon={<ReloadOutlined />} loading={!data && !error}>刷新</Button>
    </div>
    {error ? <LoadFailure error={error} onRetry={refresh} /> : !data ? <Loading /> : !data.length ?
      <div className="surface"><Empty description="当前账号暂无项目授权" /></div> : <>
      <div className="project-filters">
        <Segmented value={access} onChange={setAccess} options={[
          { label: '全部', value: 'all' }, { label: '可提交', value: 'contribute' }, { label: '只读', value: 'read' },
        ]} />
        <Input prefix={<SearchOutlined />} allowClear placeholder="搜索项目名称或编码"
          aria-label="搜索项目名称或编码" value={query} onChange={event => setQuery(event.target.value)} />
      </div>
      {projects?.length ? <ul className="project-grid" aria-label="已授权项目">
        {projects.map(project => <li className="surface project-tile" key={project.code}>
          <div className="tile-top"><FolderOpenOutlined />
            <Tag color={project.access === 'contribute' ? 'cyan' : 'default'}>{accessNames[project.access]}</Tag></div>
          <h2>{project.name}</h2>
          <div className="tile-bottom"><span className="project-code">{project.code}</span>
            <Button type="link" aria-label={`使用${project.name}提问`} onClick={() => onAsk(project.code)}>去提问 <ArrowRightOutlined /></Button>
          </div>
        </li>)}
      </ul> : <div className="surface"><Empty description="没有符合筛选条件的项目" /></div>}
    </>}
  </>;
}
