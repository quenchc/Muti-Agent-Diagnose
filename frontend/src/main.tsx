import { App as AntApp, ConfigProvider } from 'antd';
import zhCN from 'antd/locale/zh_CN';
import { StrictMode, useCallback, useEffect, useRef, useState } from 'react';
import { createRoot } from 'react-dom/client';
import { AuthScreen } from './Auth';
import { Workbench } from './Workbench';
import { ApiError, api, errorMessage, sessionEvent } from './api';
import type { Account } from './api';
import './styles.css';

const authStorageKey = 'cxo:auth-changed';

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
  const activeRevision = useRef(0);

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

  return checking || !account || account.must_change_password
    ? <AuthScreen account={account} checking={checking} sessionError={sessionError} loggingOut={loggingOut}
        onAccount={updateAccount} onLogout={logout} />
    : <Workbench key={`${account.id}:${revision}`} account={account} loggingOut={loggingOut} onLogout={logout} />;
}

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <ConfigProvider locale={zhCN} theme={{ token: { colorPrimary: '#2059ac', borderRadius: 8, fontFamily: 'inherit' } }}>
      <AntApp><App /></AntApp>
    </ConfigProvider>
  </StrictMode>,
);
