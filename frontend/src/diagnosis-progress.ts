import { useEffect, useRef, useState } from 'react';
import { sessionEvent, ApiError } from './api';
import type { Task } from './diagnosis-api';

export type Evidence = { key: string; title: string; read_url: string };
export type ReportPointer = { report_id: string; version_no: number };
export type ProgressEvent = {
  kind: 'submitted' | 'status' | 'expert' | 'tool' | 'lookup' | 'retry' | 'clarification' | 'report';
  created_at?: string;
  state?: string;
  expert?: string;
  tool?: string;
  status?: string;
  count?: number;
  round?: number;
  attempt?: number;
  reason?: string;
  evidence?: Evidence[];
  report?: ReportPointer;
};
export type Snapshot = Task & {
  sequence: number;
  evidence_through: number;
  visible_evidence_keys: string[];
  progress: {
    timeline?: string[];
    experts?: Record<string, string>;
    tool?: ProgressEvent;
    lookup?: ProgressEvent;
    retry?: ProgressEvent;
    reason?: string | null;
    report?: { report: ReportPointer };
  };
};
type Gap = { from: number; to: number };
type StreamState = {
  connection: 'connecting' | 'live' | 'reconnecting' | 'denied' | 'removed';
  snapshot?: Snapshot;
  taskUpdate?: Task;
  events: { sequence: number; value: ProgressEvent }[];
  gaps: Gap[];
  resumedAfter: number;
};
type Frame = { name: string; id?: number; data: string };
const initial: StreamState = { connection: 'connecting', events: [], gaps: [], resumedAfter: 0 };

async function consume(response: Response, dispatch: (frame: Frame) => boolean) {
  if (!response.body) throw new Error('Missing progress stream');
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let pending = '';
  let name = '';
  let id: number | undefined;
  let data: string[] = [];
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) return;
      pending += value;
      let end = pending.indexOf('\n');
      while (end >= 0) {
        const line = pending.slice(0, end).replace(/\r$/, '');
        pending = pending.slice(end + 1);
        if (line === '') {
          if (data.length && !dispatch({ name, id, data: data.join('\n') })) return;
          name = '';
          id = undefined;
          data = [];
        } else if (line.startsWith('event:')) name = line.slice(6).trim();
        else if (line.startsWith('id:')) id = Number(line.slice(3).trim());
        else if (line.startsWith('data:')) data.push(line.slice(5).replace(/^ /, ''));
        end = pending.indexOf('\n');
      }
      if (pending.length > 1_000_000) throw new Error('Progress frame exceeds display limit');
    }
  } finally {
    await reader.cancel().catch(() => undefined);
  }
}

function remembered(key: string) {
  try {
    const value = Number(sessionStorage.getItem(key) ?? 0);
    return Number.isSafeInteger(value) && value >= 0 ? value : 0;
  } catch {
    return 0;
  }
}

function remember(key: string, value: number) {
  try {
    if (value) sessionStorage.setItem(key, String(value));
    else sessionStorage.removeItem(key);
  } catch {
    // Cursor recovery still works for the lifetime of the current connection.
  }
}

export function useDiagnosisProgress(accountId: string, taskId: string) {
  const key = `cxo:diagnosis-progress:${accountId}:${taskId}`;
  const [state, setState] = useState<StreamState>(initial);
  const [generation, setGeneration] = useState(0);
  const activeConnection = useRef<AbortController | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    activeConnection.current = controller;
    let wake: (() => void) | undefined;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let cursor = remembered(key);
    let stopped = false;
    let resetSnapshot = false;
    let delay = 750;
    const update = (apply: (previous: StreamState) => StreamState) => {
      if (!controller.signal.aborted) setState(apply);
    };
    update((old) => ({
      ...old, connection: 'connecting', resumedAfter: old.snapshot ? old.resumedAfter : cursor,
    }));

    function deny() {
      remember(key, 0);
      stopped = true;
      update(() => ({ ...initial, connection: 'denied' }));
    }

    function frame(value: Frame) {
      if (controller.signal.aborted) return false;
      if (value.name === 'access_revoked') {
        deny();
        return false;
      }
      if (value.name === 'retention_removed') {
        remember(key, 0);
        stopped = true;
        const { last_sequence: lastSequence } = JSON.parse(value.data) as { last_sequence: number };
        update(() => ({
          ...initial, connection: 'removed',
          gaps: lastSequence > 0 ? [{ from: 1, to: lastSequence }] : [],
        }));
        return false;
      }
      if (value.name === 'reset') {
        cursor = 0;
        remember(key, 0);
        resetSnapshot = true;
        update((old) => ({
          ...old, connection: 'connecting', events: [], gaps: [], resumedAfter: 0,
        }));
      } else if (value.name === 'snapshot') {
        const snapshot = JSON.parse(value.data) as Snapshot;
        const reset = resetSnapshot;
        resetSnapshot = false;
        delay = 750;
        update((old) => ({
          ...old, connection: 'live',
          snapshot: reset || !old.snapshot || snapshot.sequence >= old.snapshot.sequence ? snapshot : old.snapshot,
          taskUpdate: undefined,
        }));
      } else if (value.id !== undefined && Number.isSafeInteger(value.id) && value.id > cursor) {
        const sequence = value.id;
        const data: unknown = value.name === 'progress' || value.name === 'gap' ? JSON.parse(value.data) : null;
        // The snapshot owns the revision timeline so a revoked report leaves no history copy.
        if (value.name === 'progress' && data && typeof data === 'object' && 'kind' in data &&
          ['submitted', 'status', 'expert', 'tool', 'lookup', 'retry', 'clarification', 'report'].includes(String(data.kind))) {
          update((old) => ({
            ...old, events: [...old.events, { sequence, value: data as ProgressEvent }],
          }));
        } else if (value.name === 'gap') {
          update((old) => ({ ...old, gaps: [...old.gaps, data as Gap] }));
        }
        cursor = sequence;
        remember(key, cursor);
      }
      return true;
    }

    async function connect() {
      while (!controller.signal.aborted && !stopped) {
        try {
          const response = await fetch(`/api/v1/diagnoses/${taskId}/events`, {
            credentials: 'same-origin', cache: 'no-store', signal: controller.signal,
            headers: { Accept: 'text/event-stream', 'Last-Event-ID': String(cursor) },
          });
          if ([401, 403, 404].includes(response.status)) {
            if (response.status === 401) {
              window.dispatchEvent(new CustomEvent(sessionEvent, {
                detail: new ApiError(401, 'authentication_required', '请登录后继续'),
              }));
            }
            deny();
            return;
          }
          if (!response.ok) throw new Error('Progress unavailable');
          await consume(response, frame);
        } catch {
          if (controller.signal.aborted) return;
        }
        if (stopped || controller.signal.aborted) return;
        update((old) => ({ ...old, connection: 'reconnecting' }));
        await new Promise<void>((resolve) => {
          wake = resolve;
          timer = setTimeout(resolve, delay);
        });
        delay = Math.min(delay * 2, 10_000);
      }
    }
    void connect();
    return () => {
      controller.abort();
      activeConnection.current = null;
      clearTimeout(timer);
      wake?.();
    };
  }, [key, taskId, generation]);

  function reconnect(taskUpdate?: Task) {
    activeConnection.current?.abort();
    setState((old) => ({ ...old, connection: 'connecting', taskUpdate: taskUpdate ?? old.taskUpdate }));
    setGeneration((value) => value + 1);
  }

  return {
    ...state,
    reconnect: () => reconnect(),
    applyTaskUpdate: (task: Task) => reconnect(task),
    replayAll: () => {
      reconnect();
      remember(key, 0);
      setState((old) => ({ ...old, events: [], gaps: [], resumedAfter: 0 }));
    },
  };
}
