import { Alert, Button, Form, Input, Spin } from 'antd';
import { useState } from 'react';
import { useResource } from './resources';
import type { Account } from './api';
import { api, errorMessage } from './api';

export function Brand() {
  return <div className="brand"><svg width="35" height="35" viewBox="0 0 36 36" aria-hidden="true">
    <rect width="36" height="36" rx="11" fill="#14685e" />
    <path d="M7 13 18 7l11 6-11 6z" fill="#dbfff2" />
    <path d="m7 18 11 6 11-6M7 23l11 6 11-6" stroke="#80e6c6" strokeWidth="2.3" fill="none" strokeLinejoin="round" />
  </svg><span>CXO <span className="brand-label">企业 AI 诊断智能体</span></span></div>;
}

async function checkReady(signal: AbortSignal) {
  const response = await fetch('/health/ready', { signal, cache: 'no-store' });
  return response.ok && (await response.json()).status === 'ok';
}

export function ServiceStatus() {
  const { data, error } = useResource(checkReady, 30_000, true);
  const status = error || data === false ? 'unavailable' : data ? 'ready' : 'checking';

  return <span className={`service-status ${status}`} role="status">
    <span className="status-dot" aria-hidden="true" />
    {{ checking: '正在检查 API 状态', ready: 'API 已就绪', unavailable: 'API 暂不可用' }[status]}
  </span>;
}

export function AuthScreen({
  account, checking, sessionError, loggingOut, onAccount, onLogout,
}: {
  account: Account | null;
  checking: boolean;
  sessionError: string;
  loggingOut: boolean;
  onAccount: (account: Account) => void;
  onLogout: () => void;
}) {
  return <div className="auth-shell">
    <header className="auth-header"><Brand /></header>
    <main className="auth-main">
      <div className="auth-frame">
      <div className="auth-art">
        <div className="art-kicker">CXO / DIAGNOSTICS</div>
        <h2>从项目资料到诊断报告</h2>
        <p>检索依据，核对需求，追踪每一条结论。</p>
      </div>
      <section className="auth-panel" aria-busy={checking} aria-labelledby={checking ? undefined : "auth-title"}>
        {checking ? <div className="session-check" role="status"><Spin size="small" /> 正在检查会话</div> : account ?
          <PasswordForm account={account} onAccount={onAccount} onLogout={onLogout} loggingOut={loggingOut} /> :
          <LoginForm onAccount={onAccount} sessionError={sessionError} />}
      </section>
      </div>
    </main>
    <footer className="auth-footer"><ServiceStatus /></footer>
  </div>;
}

function LoginForm({ onAccount, sessionError }: { onAccount: (account: Account) => void; sessionError: string }) {
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState('');

  async function submit({ username, password }: { username: string; password: string }) {
    setSubmitting(true);
    setError('');
    try {
      onAccount(await api.login(username.trim(), password));
    } catch (error) {
      setError(errorMessage(error));
    } finally {
      setSubmitting(false);
    }
  }

  return <>
    <h1 id="auth-title">登录工作台</h1>
    <p className="section-intro">使用管理员分配的账号登录诊断工作台。</p>
    {(error || sessionError) && <Alert type="error" title={error || sessionError} showIcon className="form-alert" />}
    <Form layout="vertical" requiredMark={false} onFinish={submit} name="login" disabled={submitting}>
      <Form.Item name="username" label="用户名" rules={[{ required: true, whitespace: true, message: '请输入用户名。' }]}>
        <Input autoComplete="username" autoCapitalize="none" spellCheck={false} size="large" />
      </Form.Item>
      <Form.Item name="password" label="口令" rules={[{ required: true, message: '请输入口令。' }]}>
        <Input.Password autoComplete="current-password" size="large" />
      </Form.Item>
      <Button type="primary" htmlType="submit" size="large" block loading={submitting}>登录</Button>
    </Form>
  </>;
}

function PasswordForm({ account, onAccount, onLogout, loggingOut }: {
  account: Account;
  onAccount: (account: Account) => void;
  onLogout: () => void;
  loggingOut: boolean;
}) {
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState('');

  async function submit({ current, password }: { current: string; password: string }) {
    setSubmitting(true);
    setError('');
    try {
      onAccount(await api.changePassword(account.id, current, password));
    } catch (error) {
      setError(errorMessage(error));
    } finally {
      setSubmitting(false);
    }
  }

  return <>
    <h1 id="auth-title">修改初始口令</h1>
    <p className="section-intro">账号 <strong>{account.username}</strong> 需更新口令后才能进入工作台。</p>
    {error && <Alert type="error" title={error} showIcon className="form-alert" />}
    <Form layout="vertical" requiredMark={false} onFinish={submit} name="password" disabled={submitting || loggingOut}>
      <Form.Item name="current" label="当前口令" rules={[{ required: true, message: '请输入当前口令。' }]}>
        <Input.Password autoComplete="current-password" size="large" />
      </Form.Item>
      <Form.Item name="password" label="新口令" rules={passwordRules}>
        <Input.Password autoComplete="new-password" size="large" />
      </Form.Item>
      <Form.Item name="confirm" label="确认新口令" dependencies={['password']} rules={[
        { required: true, message: '请再次输入新口令。' },
        ({ getFieldValue }) => ({ validator: (_, value) => !value || value === getFieldValue('password')
          ? Promise.resolve() : Promise.reject(new Error('两次输入的新口令须一致。')) }),
      ]}>
        <Input.Password autoComplete="new-password" size="large" />
      </Form.Item>
      <Button type="primary" htmlType="submit" size="large" block loading={submitting}>更新口令</Button>
      <Button type="link" block className="secondary-auth-action" onClick={onLogout} loading={loggingOut}>退出登录</Button>
    </Form>
  </>;
}

const passwordRules = [
  { required: true, message: '请输入口令。' },
  { min: 12, max: 256, message: '口令长度须为 12 至 256 个字符。' },
];
