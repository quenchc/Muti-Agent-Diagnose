import { Alert, App as AntApp, ConfigProvider } from 'antd';
import zhCN from 'antd/locale/zh_CN';
import { lazy, Suspense, StrictMode, useCallback, useEffect, useRef, useState } from 'react';
import { createRoot } from 'react-dom/client';
import { AuthScreen } from './Auth';
import { Loading } from './ui';
import { ApiError, api, errorMessage, sessionEvent } from './api';
import type { Account } from './api';
import './styles.css';

const Workbench = lazy(() => import('./Workbench').then(({ Workbench }) => ({ default: Workbench })));

const authStorageKey = 'cxo:auth-changed';
const featureNames: Record<string, string> = {
  embedding: '向量索引与检索',
  rerank: '证据重排',
  context_budget: '证据计数',
  visual_parse: 'PDF 与图片解析',
};

function notifyOtherTabs() {
  try {
    localStorage.setItem(authStorageKey, `${Date.now()}-${Math.random()}`);
  } catch {
    // Some browsers restrict storage. Server-side principal checks still apply.
  }
}

function App() {
  const { message } = AntApp.useApp();
  const [checking, setChecking] = useState(true);
  const [account, setAccount] = useState<Account | null>(null);
  const [sessionError, setSessionError] = useState('');
  const [loggingOut, setLoggingOut] = useState(false);
  const [revision, setRevision] = useState(0);
  const [maintenance, setMaintenance] = useState<'draining' | 'backup' | 'retired' | null>(null);
  const [recovery, setRecovery] = useState<Awaited<ReturnType<typeof api.maintenanceStatus>>['recovery']>();
  const activeRevision = useRef(0);

  useEffect(() => {
    const controller = new AbortController();
    let timer: number;
    async function checkMaintenance() {
      try {
        const { state, recovery } = await api.maintenanceStatus(controller.signal);
        if (!controller.signal.aborted) {
          setMaintenance(state === 'draining' || state === 'backup' || state === 'retired' ? state : null);
          setRecovery(recovery);
        }
      } catch {
        // Keep the last known maintenance state during a brief connection failure.
      } finally {
        if (!controller.signal.aborted) timer = window.setTimeout(checkMaintenance, 3000);
      }
    }
    void checkMaintenance();
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, []);

  const reloadSession = useCallback((error = '') => {
    activeRevision.current += 1;
    setChecking(true);
    setLoggingOut(false);
    setAccount(null);
    setSessionError(error);
    setRevision(activeRevision.current);
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    const current = () => !controller.signal.aborted && revision === activeRevision.current;
    api.me(controller.signal)
      .then((account) => {
        if (current()) setAccount(account);
      })
      .catch((error: unknown) => {
        if (current() && !(error instanceof ApiError && error.status === 401)) {
          setSessionError(errorMessage(error));
        }
      })
      .finally(() => {
        if (current()) setChecking(false);
      });
    return () => controller.abort();
  }, [revision]);

  useEffect(() => {
    function updateSession(event: Event) {
      const error = (event as CustomEvent<ApiError>).detail;
      reloadSession(error.code === 'authentication_required' ? error.message : '');
      if (error.code === 'session_changed') void message.info('登录状态已变化，正在重新检查会话。');
    }

    function synchronizeSession(event: StorageEvent) {
      if (event.key !== authStorageKey || !event.newValue) return;
      reloadSession();
      void message.info('其他标签页更新了登录状态。');
    }

    window.addEventListener(sessionEvent, updateSession);
    window.addEventListener('storage', synchronizeSession);
    return () => {
      window.removeEventListener(sessionEvent, updateSession);
      window.removeEventListener('storage', synchronizeSession);
    };
  }, [message, reloadSession]);

  function updateAccount(updatedAccount: Account) {
    notifyOtherTabs();
    if (revision !== activeRevision.current) {
      reloadSession();
      return;
    }
    setSessionError('');
    setAccount(updatedAccount);
  }

  async function logout() {
    if (!account) return;
    setLoggingOut(true);
    try {
      await api.logout(account.id);
      notifyOtherTabs();
      if (revision !== activeRevision.current) {
        reloadSession();
        return;
      }
      setSessionError('');
      setAccount(null);
    } catch (error) {
      if (revision !== activeRevision.current) return;
      if (error instanceof ApiError && error.status === 401) {
        setSessionError('');
        setAccount(null);
      } else {
        void message.error(errorMessage(error));
      }
    } finally {
      if (revision === activeRevision.current) setLoggingOut(false);
    }
  }

  const recoveryMessage = recovery && [
    recovery.access === 'pending' && '恢复后的账号与访问范围待复核。',
    recovery.billing === 'pending' && '费用对账未完成，新的计费调用暂停。',
    recovery.reconfigure_external_credentials && '外部 API 密钥须由维护者从独立保管处重新配置。',
    recovery.unavailable_features.length > 0 &&
      `待校验的本地功能为 ${recovery.unavailable_features.map((key) => featureNames[key] ?? key).join('、')}。`,
  ].filter(Boolean).join(' ');

  return <>
    {maintenance && <Alert type={maintenance === 'retired' ? 'error' : 'warning'} banner showIcon
      message={maintenance === 'retired'
        ? '此部署已退役，业务入口已关闭。请切换到新的恢复环境或由维护者处理。'
        : maintenance === 'draining'
          ? '系统正在等待运行中的任务安全暂停。提交、上传、修改和 PDF 导出暂不可用。'
          : '系统正在生成加密备份。提交、上传、修改和 PDF 导出暂不可用。'} />}
    {recoveryMessage && <Alert type="info" banner message={recoveryMessage} />}
    {checking || !account || account.must_change_password
      ? <AuthScreen account={account} checking={checking} sessionError={sessionError} loggingOut={loggingOut}
          onAccount={updateAccount} onLogout={logout} />
      : <Suspense fallback={<Loading />}><Workbench key={`${account.id}:${revision}`} account={account} loggingOut={loggingOut} onLogout={logout} /></Suspense>}
  </>;
}

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <ConfigProvider locale={zhCN} theme={{ token: { colorPrimary: '#17685f', colorLink: '#15675f', colorText: '#172f37',
      colorBorder: '#cbd9db', colorBgLayout: '#f4f7f7', borderRadius: 9,
      controlHeight: 36, fontFamily: 'inherit' } }}>
      <AntApp><App /></AntApp>
    </ConfigProvider>
  </StrictMode>,
);
