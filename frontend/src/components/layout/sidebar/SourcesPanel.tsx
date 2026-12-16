import React, { useCallback, useEffect, useState } from 'react';
import { RefreshCw, Folder, Cloud, Globe, AlertCircle } from 'lucide-react';
import { listConnectors, syncConnector } from '../../../api/client';
import type { ConnectorInfo, SyncJobInfo } from '../../../types';

export interface SourcesPanelProps {
  isActive: boolean;
}

const POLL_MS = 3000;

const STATUS_LABEL: Record<SyncJobInfo['status'], string> = {
  queued: 'đang chờ',
  running: 'đang sync',
  succeeded: 'thành công',
  partial: 'một phần',
  failed: 'thất bại',
};

const STATUS_STYLE: Record<SyncJobInfo['status'], string> = {
  queued: 'text-amber-300',
  running: 'text-sky-300',
  succeeded: 'text-emerald-300',
  partial: 'text-amber-300',
  failed: 'text-rose-300',
};

const KIND_ICON = { folder: Folder, s3: Cloud, web: Globe } as const;

const isActiveJob = (job: SyncJobInfo | null) =>
  job !== null && (job.status === 'queued' || job.status === 'running');

const formatCounts = (counts: SyncJobInfo['counts']) =>
  `+${counts.added ?? 0} ~${counts.updated ?? 0} −${counts.deleted ?? 0} ✕${counts.failed ?? 0}`;

const SourcesPanel: React.FC<SourcesPanelProps> = ({ isActive }) => {
  const [connectors, setConnectors] = useState<ConnectorInfo[]>([]);
  const [loaded, setLoaded] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const refresh = useCallback(async () => {
    try {
      setConnectors(await listConnectors());
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setLoaded(true);
    }
  }, []);

  useEffect(() => {
    if (isActive) void refresh();
  }, [isActive, refresh]);

  const anyActive = connectors.some((c) => isActiveJob(c.last_job));
  useEffect(() => {
    if (!isActive || !anyActive) return;
    const timer = setInterval(() => void refresh(), POLL_MS);
    return () => clearInterval(timer);
  }, [isActive, anyActive, refresh]);

  const handleSync = async (connector: ConnectorInfo) => {
    setError(null);
    try {
      await syncConnector(connector.id);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
    await refresh();
  };

  return (
    <div
      id="panel-sources"
      role="tabpanel"
      aria-labelledby="tab-sources"
      className={isActive ? 'flex-1 min-h-0 overflow-y-auto p-3 space-y-2' : 'hidden'}
    >
      {error && (
        <div
          role="alert"
          className="flex items-start gap-2 p-2.5 rounded-lg bg-rose-500/10 border border-rose-500/20 text-rose-300 text-xs"
        >
          <AlertCircle className="w-3.5 h-3.5 mt-px shrink-0" />
          <span>{error}</span>
        </div>
      )}

      {loaded && connectors.length === 0 && !error && (
        <p className="text-xs text-zinc-500 text-center py-6">
          Chưa có nguồn dữ liệu nào. Tạo bằng API <code>POST /connectors</code>.
        </p>
      )}

      {connectors.map((c) => {
        const Icon = KIND_ICON[c.kind] ?? Folder;
        const job = c.last_job;
        const busy = isActiveJob(job);
        return (
          <div
            key={c.id}
            className="p-2.5 rounded-xl bg-white/[0.03] border border-white/[0.06] space-y-1.5"
          >
            <div className="flex items-center gap-2">
              <Icon className="w-3.5 h-3.5 text-violet-300 shrink-0" />
              <span className="text-sm text-zinc-200 truncate flex-1" title={c.name}>
                {c.name}
              </span>
              <button
                type="button"
                aria-label={`Sync ${c.name}`}
                title={c.enabled ? 'Sync ngay' : 'Nguồn đang tắt'}
                disabled={busy || !c.enabled}
                onClick={() => void handleSync(c)}
                className="p-1 rounded-md text-zinc-400 hover:text-white hover:bg-white/[0.08] disabled:opacity-40 disabled:hover:bg-transparent disabled:cursor-not-allowed transition-colors"
              >
                <RefreshCw className={`w-3.5 h-3.5 ${busy ? 'animate-spin' : ''}`} />
              </button>
            </div>
            <div className="flex items-center gap-2 text-[10px] font-mono text-zinc-500">
              <span className="uppercase">{c.kind}</span>
              <span>·</span>
              <span>{c.schedule_minutes ? `mỗi ${c.schedule_minutes} phút` : 'thủ công'}</span>
              {!c.enabled && (
                <>
                  <span>·</span>
                  <span className="text-zinc-400">tắt</span>
                </>
              )}
            </div>
            <div className="flex items-center gap-2 text-[10px] font-mono">
              {job ? (
                <>
                  <span className={STATUS_STYLE[job.status]}>{STATUS_LABEL[job.status]}</span>
                  {!busy && job.kind === 'sync' && (
                    <span className="text-zinc-400">{formatCounts(job.counts)}</span>
                  )}
                </>
              ) : (
                <span className="text-zinc-500">chưa sync</span>
              )}
            </div>
            {job?.error && (
              <p className="text-[10px] text-rose-300/80 truncate" title={job.error}>
                {job.error}
              </p>
            )}
          </div>
        );
      })}
    </div>
  );
};

export default SourcesPanel;
