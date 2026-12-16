import { render, screen, fireEvent, waitFor, act } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import SourcesPanel from './SourcesPanel';
import DocumentsPanel from './DocumentsPanel';
import * as client from '../../../api/client';
import type { ConnectorInfo } from '../../../types';

vi.mock('../../../api/client', () => ({
  listConnectors: vi.fn(),
  syncConnector: vi.fn(),
}));

const job = (status: string, counts = {}) => ({
  id: 'j1', connector_id: 1, kind: 'sync', trigger: 'manual', retry_failed: true, status,
  counts, error: null, queued_at: '2026-12-16T10:00:00Z', started_at: null, finished_at: null,
});

const connector = (overrides: Partial<ConnectorInfo> = {}): ConnectorInfo => ({
  id: 1, name: 'minio-docs', kind: 's3', config: { bucket: 'rag-docs' }, schedule_minutes: 15,
  enabled: true, created_at: '2026-12-16T09:00:00Z', last_synced_at: '2026-12-16T10:00:00Z',
  last_job: job('succeeded', { added: 2, updated: 1, unchanged: 5, deleted: 0, failed: 1, skipped: 0 }) as never,
  ...overrides,
});

describe('SourcesPanel', () => {
  beforeEach(() => {
    vi.mocked(client.listConnectors).mockReset();
    vi.mocked(client.syncConnector).mockReset();
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it('renders connectors with schedule, status and counts', async () => {
    vi.mocked(client.listConnectors).mockResolvedValue([
      connector(),
      connector({ id: 2, name: 'demo-folder', kind: 'folder', schedule_minutes: null, last_job: null }),
    ]);
    render(<SourcesPanel isActive={true} />);
    expect(await screen.findByText('minio-docs')).toBeInTheDocument();
    expect(screen.getByText('mỗi 15 phút')).toBeInTheDocument();
    expect(screen.getByText('thủ công')).toBeInTheDocument();
    expect(screen.getByText('+2 ~1 −0 ✕1')).toBeInTheDocument();
    expect(screen.getByText('chưa sync')).toBeInTheDocument();
  });

  it('sync button queues a job and shows running state', async () => {
    vi.mocked(client.listConnectors)
      .mockResolvedValueOnce([connector()])
      .mockResolvedValue([connector({ last_job: job('queued') as never })]);
    vi.mocked(client.syncConnector).mockResolvedValue(job('queued') as never);
    render(<SourcesPanel isActive={true} />);
    fireEvent.click(await screen.findByRole('button', { name: /sync minio-docs/i }));
    await waitFor(() => expect(client.syncConnector).toHaveBeenCalledWith(1));
    const button = await screen.findByRole('button', { name: /sync minio-docs/i });
    await waitFor(() => expect(button).toBeDisabled());
    expect(screen.getByText('đang chờ')).toBeInTheDocument();
  });

  it('shows the server error on 409', async () => {
    vi.mocked(client.listConnectors).mockResolvedValue([connector()]);
    vi.mocked(client.syncConnector).mockRejectedValue(new Error('A job for this connector is already queued or running.'));
    render(<SourcesPanel isActive={true} />);
    fireEvent.click(await screen.findByRole('button', { name: /sync minio-docs/i }));
    expect(await screen.findByRole('alert')).toHaveTextContent('already queued');
  });

  it('polls only while a job is active', async () => {
    vi.useFakeTimers();
    vi.mocked(client.listConnectors)
      .mockResolvedValueOnce([connector({ last_job: job('running') as never })])
      .mockResolvedValue([connector()]);
    render(<SourcesPanel isActive={true} />);
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(client.listConnectors).toHaveBeenCalledTimes(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(3100); });
    expect(client.listConnectors).toHaveBeenCalledTimes(2);
    await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
    expect(client.listConnectors).toHaveBeenCalledTimes(2);
  });

  it('disables sync for a disabled connector', async () => {
    vi.mocked(client.listConnectors).mockResolvedValue([connector({ enabled: false })]);
    render(<SourcesPanel isActive={true} />);
    expect(await screen.findByRole('button', { name: /sync minio-docs/i })).toBeDisabled();
  });
});

describe('DocumentsPanel connector documents', () => {
  it('shows a connector badge and no delete button for connector documents', () => {
    render(
      <DocumentsPanel
        isActive={true}
        files={[
          { filename: 'minio-docs__a.pdf', size: 10, connector: 'minio-docs' },
          { filename: 'mine.pdf', size: 10 },
        ]}
        onFileUpload={vi.fn()}
        onDeleteFile={vi.fn()}
        onLocalError={vi.fn()}
      />
    );
    expect(screen.getByText('minio-docs', { selector: '[data-testid="connector-badge"]' })).toBeInTheDocument();
    expect(screen.queryByLabelText(/delete minio-docs__a.pdf/i)).toBeNull();
    expect(screen.getByLabelText(/delete mine.pdf/i)).toBeInTheDocument();
  });
});
