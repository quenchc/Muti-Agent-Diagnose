import { useEffect, useReducer, useState } from 'react';
import { errorMessage } from './api';

export type Resource<T> = {
  data?: T;
  error?: string;
  refresh: () => void;
};

export function useResource<T>(load: (signal: AbortSignal) => Promise<T>, recheckMs?: number, clearOnRecheckError = false): Resource<T> {
  const [state, setState] = useState<{ data?: T; error?: string }>({});
  const [version, refresh] = useReducer((version: number) => version + 1, 0);

  useEffect(() => {
    const controller = new AbortController();
    let busy = false;
    setState({});
    async function fetchResource(background = false) {
      if (busy) return;
      busy = true;
      try {
        const data = await load(controller.signal);
        if (!controller.signal.aborted) setState({ data });
      } catch (error) {
        if (!controller.signal.aborted && (!background || clearOnRecheckError)) setState({ error: errorMessage(error) });
      } finally {
        busy = false;
      }
    }
    const recheck = () => void fetchResource(true);
    void fetchResource();
    const timer = recheckMs ? window.setInterval(recheck, recheckMs) : undefined;
    if (recheckMs) window.addEventListener('focus', recheck);
    return () => {
      controller.abort();
      if (timer !== undefined) window.clearInterval(timer);
      window.removeEventListener('focus', recheck);
    };
  }, [load, version, recheckMs, clearOnRecheckError]);

  return { ...state, refresh };
}
