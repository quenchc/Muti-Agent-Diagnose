import { Alert, Button, Empty, Form, Input, Select, Table, Tag } from 'antd';
import { useState } from 'react';
import { AdminDialog } from './AdminDialog';
import { roleNames, sensitivities, toOptions } from './admin-options';
import type { Account, AdminProject, Sensitivity } from './api';
import { api } from './api';
import { useResource } from './resources';
import { LoadFailure, Loading, PageHeading } from './ui';

type CreateAccount = { username: string; reason: string };
type CreateProject = { code: string; name: string; reason: string };
type CreateField = { code: string; label: string; sensitivity: Sensitivity; reason: string };

const slugRule = {
  pattern: /^[a-z0-9][a-z0-9_-]{1,47}$/i,
  transform: (value?: string) => value?.trim(),
  message: '使用 2 至 48 位字母、数字、下划线或连字符，以字母或数字开头。',
};

export function AccountsPage({ account, onOpenGrants }: { account: Account; onOpenGrants: (id: string) => void }) {
  const { data, error, refresh } = useResource(api.accounts);
  const [creating, setCreating] = useState(false);
  const [changing, setChanging] = useState<Account>();

  return <>
    <PageHeading title="账号管理" description="创建账号、查看角色及口令状态，或启停其他账号。"
      action={<Button type="primary" onClick={() => setCreating(true)}>创建账号</Button>} />
    {error ? <LoadFailure error={error} onRetry={refresh} /> : !data ? <Loading /> : <>
      {data.some((row) => row.pending_enrollment) && <Alert type="info" showIcon className="enrollment-notice"
        title="待初始化账号的初始口令由本机维护者发放。" />}
      <Table<Account> rowKey="id" dataSource={data} scroll={{ x: 690 }} pagination={data.length > 10 ? { pageSize: 10 } : false}
        columns={[
          { title: '用户名', dataIndex: 'username', render: (username: string, row) =>
            <span className="break-text"><strong>{username}</strong>{row.id === account.id && <Tag className="current-tag">当前账号</Tag>}</span> },
          { title: '角色', dataIndex: 'roles', render: (roles: string[]) => roles.length ?
            <div className="tag-list">{roles.map((role) => <Tag key={role}>{roleNames[role] ?? role}</Tag>)}</div> : '—' },
          { title: '账号状态', dataIndex: 'active', render: (active: boolean, row) => row.pending_enrollment ?
            <Tag color="warning">待初始化</Tag> : <Tag color={active ? 'success' : 'default'}>{active ? '启用' : '停用'}</Tag> },
          { title: '口令状态', dataIndex: 'must_change_password', render: (needsChange: boolean, row) =>
            row.pending_enrollment ? '—' : needsChange ? <Tag color="warning">待修改</Tag> : '已更新' },
          { title: '操作', key: 'actions', render: (_, row) => <div className="table-actions">
            <Button type="link" onClick={() => onOpenGrants(row.id)}>查看授权</Button>
            {row.id !== account.id && !row.pending_enrollment && <Button type="link" danger={row.active} onClick={() => setChanging(row)}>
              {row.active ? '停用' : '启用'}
            </Button>}
          </div> },
        ]} />
    </>}

    {creating && <AdminDialog<CreateAccount> title="创建账号" confirm="创建账号" onClose={() => setCreating(false)} onSave={refresh}
      onSubmit={(values) => api.createAccount(account.id, { ...values, username: values.username.trim() })}>
      <Form.Item name="username" label="用户名" rules={[{ required: true, whitespace: true, message: '请输入用户名。' }, slugRule]}>
        <Input autoCapitalize="none" spellCheck={false} autoComplete="off" />
      </Form.Item>
      <p className="dialog-description">创建后，请联系本机维护者发放初始口令。</p>
    </AdminDialog>}

    {changing && <AdminDialog title={`${changing.active ? '停用' : '启用'}账号`} confirm={changing.active ? '确认停用' : '确认启用'}
      danger={changing.active} onClose={() => setChanging(undefined)} onSave={refresh}
      onSubmit={({ reason }) => api.changeAccount(account.id, changing.id, !changing.active, reason)}>
      <p className="dialog-description">账号 <strong>{changing.username}</strong>{changing.active ? '停用后将无法访问工作台。' : '启用后可重新登录工作台。'}</p>
    </AdminDialog>}
  </>;
}

export function ProjectsPage({ accountId }: { accountId: string }) {
  const { data, error, refresh } = useResource(api.adminProjects);
  const [creating, setCreating] = useState(false);
  const [addingField, setAddingField] = useState<AdminProject>();

  return <>
    <PageHeading title="项目管理" description="创建项目，登记字段并设置敏感级别。"
      action={<Button type="primary" onClick={() => setCreating(true)}>创建项目</Button>} />
    {error ? <LoadFailure error={error} onRetry={refresh} /> : !data ? <Loading /> : data.length === 0 ?
      <div className="surface"><Empty description="暂无项目" /></div> :
      <div className="catalog-list">
        {data.map((project) => <section className="surface catalog-project" key={project.code} aria-labelledby={`project-${project.code}`}>
          <div className="catalog-heading">
            <div><h2 id={`project-${project.code}`}>{project.name}</h2><span className="muted project-code">{project.code}</span></div>
            <Button onClick={() => setAddingField(project)}>登记字段</Button>
          </div>
          {project.fields.length ? <ul className="field-list" aria-label={`${project.name}的字段`}>
            {project.fields.map((field) => <li key={field.id}>
              <span className="field-label">{field.label}</span>
              <span className="muted project-code">{field.code}</span>
              <Tag color={field.sensitivity === 'restricted' ? 'warning' : 'default'}>{sensitivities[field.sensitivity]}</Tag>
            </li>)}
          </ul> : <p className="catalog-empty muted">暂无字段</p>}
        </section>)}
      </div>}

    {creating && <AdminDialog<CreateProject> title="创建项目" confirm="创建项目" onClose={() => setCreating(false)} onSave={refresh}
      onSubmit={(values) => api.createProject(accountId, { ...values, code: values.code.trim(), name: values.name.trim() })}>
      <Form.Item name="code" label="项目编码" rules={[{ required: true, whitespace: true, message: '请输入项目编码。' }, slugRule]}>
        <Input autoCapitalize="none" spellCheck={false} />
      </Form.Item>
      <Form.Item name="name" label="项目名称" rules={[{ required: true, whitespace: true, message: '请输入项目名称。' }]}>
        <Input />
      </Form.Item>
    </AdminDialog>}

    {addingField && <AdminDialog<CreateField> title={`登记字段 · ${addingField.name}`} confirm="登记字段"
      onClose={() => setAddingField(undefined)} onSave={refresh}
      onSubmit={(values) => api.createField(accountId, addingField.code, { ...values, code: values.code.trim(), label: values.label.trim() })}>
      <Form.Item name="code" label="字段编码" rules={[{ required: true, whitespace: true, message: '请输入字段编码。' }, slugRule]}>
        <Input autoCapitalize="none" spellCheck={false} />
      </Form.Item>
      <Form.Item name="label" label="字段名称" rules={[{ required: true, whitespace: true, message: '请输入字段名称。' }]}>
        <Input />
      </Form.Item>
      <Form.Item name="sensitivity" label="敏感级别" rules={[{ required: true, message: '请选择敏感级别。' }]}
        extra="读取受限字段同时需要项目授权和字段授权。">
        <Select options={toOptions(sensitivities)} />
      </Form.Item>
    </AdminDialog>}
  </>;
}
