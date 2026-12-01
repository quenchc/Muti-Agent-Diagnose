import { Avatar, Button, Empty, Tag } from 'antd';
import { lazy, Suspense, useState } from 'react';
import { Brand, ServiceStatus } from './Auth';
import type { Account } from './api';
import { api } from './api';
import { useResource } from './resources';
import { accessNames, LoadFailure, Loading, PageHeading } from './ui';

const AccountsPage = lazy(() => import('./Admin').then((module) => ({ default: module.AccountsPage })));
const ProjectsPage = lazy(() => import('./Admin').then((module) => ({ default: module.ProjectsPage })));
const GrantsPage = lazy(() => import('./Grants').then((module) => ({ default: module.GrantsPage })));

const views = { projects: '我的项目', accounts: '账号管理', catalog: '项目管理', grants: '授权管理' } as const;
type View = keyof typeof views;

export function Workbench({ account, onLogout, loggingOut }: {
  account: Account;
  onLogout: () => void;
  loggingOut: boolean;
}) {
  const [view, setView] = useState<View>('projects');
  const [selectedAccount, setSelectedAccount] = useState<string>();
  const isAdmin = account.roles.includes('admin');

  function openGrants(id: string) {
    setSelectedAccount(id);
    setView('grants');
  }

  function navItem(page: View) {
    return <button type="button" aria-current={view === page ? 'page' : undefined} onClick={() => setView(page)}>
      {views[page]}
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
        {navItem('projects')}
        {isAdmin && <div className="admin-nav">{navItem('accounts')}{navItem('catalog')}{navItem('grants')}</div>}
      </nav>
      <ServiceStatus />
    </aside>
    <main className="workbench-content">
      <Suspense fallback={<Loading />}>
        {view === 'projects' || !isAdmin ? <ProjectDashboard /> : view === 'accounts' ?
          <AccountsPage account={account} onOpenGrants={openGrants} /> : view === 'catalog' ? <ProjectsPage accountId={account.id} /> :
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
