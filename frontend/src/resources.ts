import { useEffect, useReducer, useState } from 'react';
import { errorMessage } from './api';

export type Resource<T> = {
  data?: T;
  error?: string;
  refresh: () => void;
};

export function useResource<T>(load: (signal: AbortSignal) => Promise<T>): Resource<T> {
  const [state, setState] = useState<{ data?: T; error?: string }>({});
  const [version, refresh] = useReducer((version: number) => version + 1, 0);

  useEffect(() => {
    const controller = new AbortController();
    setState({});
    load(controller.signal)
      .then((data) => {
        if (!controller.signal.aborted) setState({ data });
      })
      .catch((error: unknown) => {
        if (!controller.signal.aborted) setState({ error: errorMessage(error) });
      });
    return () => controller.abort();
  }, [load, version]);

  return { ...state, refresh };
}
