'use client';

import { toCsv } from '@/utils/csv';
import { extractionCellText } from '@/utils/extractionCellText';
import { useCallback, useEffect, useRef, useState } from 'react';
import { Download, Pencil, Play, Trash2, X } from 'lucide-react';
import type {
  ExtractionColumn,
  ExtractionMatrix as ExtractionMatrixType,
  ExtractionTaskStatus,
} from '@/types/scispace';
import {
  createMatrix,
  deleteMatrix,
  getExtractionTaskStatus,
  getMatrix,
  listMatrices,
  triggerExtraction,
  updateMatrix,
} from '@/services/scispaceService';
import { APIErrorClass } from '@/types/api';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { ColumnEditor } from './ColumnEditor';
import { Badge } from '@/components/ui/badge';
import { CellCitation } from './CellCitation';
import { CellObservations, MISSINGNESS_LABELS } from './CellObservations';

const CELL_BADGE = 'px-1.5 py-0 text-[10px]';

const POLL_INTERVAL_MS = 3000;
// Consecutive poll failures tolerated before giving up (~30 s). Covers a task
// that is not registered yet (404) and transient 5xx/network errors.
const MAX_CONSECUTIVE_POLL_FAILURES = 10;
const POLL_FAILED_MESSAGE =
  'Could not check extraction progress. Refresh the page to see the latest results.';

/**
 * A client error that will not change on retry: any 4xx except 404 (the task
 * may not be registered yet), 408 (client timeout) and 429 (rate limit).
 */
function isPermanentPollError(err: unknown): boolean {
  if (!(err instanceof APIErrorClass)) return false;
  const code = err.error.status_code;
  return (
    code >= 400 && code < 500 && code !== 404 && code !== 408 && code !== 429
  );
}

interface ExtractionMatrixProps {
  projectId: string;
  matrixId?: string;
  documents?: Array<{ id: string; title: string }>;
}

export function ExtractionMatrix({
  projectId,
  matrixId,
  documents = [],
}: ExtractionMatrixProps) {
  const [matrix, setMatrix] = useState<ExtractionMatrixType | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [extracting, setExtracting] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [deleteOpen, setDeleteOpen] = useState(false);

  const [createName, setCreateName] = useState('');
  const [createColumns, setCreateColumns] = useState<ExtractionColumn[]>([
    { name: '', description: '' },
  ]);
  const [creating, setCreating] = useState(false);

  const [editing, setEditing] = useState(false);
  const [editName, setEditName] = useState('');
  const [editColumns, setEditColumns] = useState<ExtractionColumn[]>([]);
  const [saving, setSaving] = useState(false);

  const [autoExtractionTaskId, setAutoExtractionTaskId] = useState<
    string | null
  >(null);
  const [autoExtractionStatus, setAutoExtractionStatus] =
    useState<ExtractionTaskStatus | null>(null);
  // Set when polling gave up on a permanent or repeated error; shown in the
  // same alert as a failed run.
  const [autoExtractionPollError, setAutoExtractionPollError] = useState<
    string | null
  >(null);
  const [pendingExtractionNotice, setPendingExtractionNotice] = useState<
    string | null
  >(null);
  const pollRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const viewedMatrixIdRef = useRef<string | null>(null);

  const fetchMatrix = useCallback(async (id: string) => {
    setLoading(true);
    setError(null);
    try {
      const data = await getMatrix(id);
      if (viewedMatrixIdRef.current !== data.id) {
        viewedMatrixIdRef.current = data.id;
        setPendingExtractionNotice(null);
      }
      setMatrix(data);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to load matrix');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (matrixId) {
      // Pre-existing fetch-on-mount (not TanStack yet); the loading flip is intended.
      // eslint-disable-next-line react-hooks/set-state-in-effect
      fetchMatrix(matrixId);
    } else {
      setLoading(true);
      listMatrices(projectId)
        .then((data) => {
          if (data.matrices.length > 0) {
            fetchMatrix(data.matrices[0].id);
          }
        })
        .catch(() => {})
        .finally(() => setLoading(false));
    }
  }, [matrixId, projectId, fetchMatrix]);

  useEffect(() => {
    if (!autoExtractionTaskId) return;

    // A response is applied only while this effect instance is current and
    // the task is still non-terminal. A poll that outlasts the interval must
    // not write 'running' over the 'failed'/'completed' a later poll already
    // recorded (that would hide both the progress banner and the alert).
    let cancelled = false;
    let settled = false;
    let consecutiveFailures = 0;
    const stale = (): boolean => cancelled || settled;
    const stopPolling = (): void => {
      settled = true;
      if (pollRef.current) {
        clearInterval(pollRef.current);
        pollRef.current = null;
      }
    };

    const poll = async () => {
      try {
        const status = await getExtractionTaskStatus(autoExtractionTaskId);
        if (stale()) return;
        consecutiveFailures = 0;
        setAutoExtractionStatus(status);

        if (status.status === 'completed' || status.status === 'failed') {
          stopPolling();
          // A 'failed' status stays in autoExtractionStatus so the banner
          // below can show its error instead of silently clearing.
          setAutoExtractionTaskId(null);

          if (status.status === 'completed' && matrix) {
            await fetchMatrix(matrix.id);
          }
        }
      } catch (err) {
        if (stale()) return;
        // The task may not be registered yet (404) or the backend may be
        // briefly unavailable, so keep polling for a bounded number of
        // attempts. A permanent client error (403, 422, ...) never recovers;
        // polling it forever left the progress banner up with no error.
        consecutiveFailures += 1;
        if (
          isPermanentPollError(err) ||
          consecutiveFailures >= MAX_CONSECUTIVE_POLL_FAILURES
        ) {
          stopPolling();
          setAutoExtractionTaskId(null);
          setAutoExtractionStatus(null);
          setAutoExtractionPollError(POLL_FAILED_MESSAGE);
        }
      }
    };

    pollRef.current = setInterval(poll, POLL_INTERVAL_MS);
    poll();

    return () => {
      cancelled = true;
      if (pollRef.current) {
        clearInterval(pollRef.current);
        pollRef.current = null;
      }
    };
  }, [autoExtractionTaskId, matrix, fetchMatrix]);

  const handleCreate = async () => {
    const validColumns = createColumns.filter((c) => c.name.trim());
    if (!createName.trim() || validColumns.length === 0) return;

    setCreating(true);
    setError(null);
    setAutoExtractionTaskId(null);
    // A previous matrix's terminal (failed) status must not outlive it: the
    // new matrix may never poll (no extraction_task_id) to replace it.
    setAutoExtractionStatus(null);
    setAutoExtractionPollError(null);
    setPendingExtractionNotice(null);
    try {
      const result = await createMatrix(projectId, {
        name: createName.trim(),
        columns: validColumns.map((c) => ({
          name: c.name.trim(),
          description: c.description?.trim() || undefined,
        })),
      });
      await fetchMatrix(result.id);

      if (result.extraction_task_id) {
        setAutoExtractionTaskId(result.extraction_task_id);
      } else if (result.extraction_skipped_reason === 'paid_work_budget') {
        setAutoExtractionPollError(
          'Matrix created. Automatic extraction is paused because the hourly budget is full. Try again later.'
        );
      } else if (result.extraction_skipped_reason === 'document_unavailable') {
        setAutoExtractionPollError(
          'Matrix created. A document changed before extraction started. Try extracting again.'
        );
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to create matrix');
    } finally {
      setCreating(false);
    }
  };

  const startExtraction = async (targetMatrixId: string): Promise<void> => {
    // A new run replaces whatever the previous run ended with, and its task
    // id becomes the polled task so this run's progress or failure is shown.
    setAutoExtractionStatus(null);
    setAutoExtractionPollError(null);
    setPendingExtractionNotice(null);
    const result = await triggerExtraction(targetMatrixId, {
      document_ids: documents.map((d) => d.id),
    });
    await fetchMatrix(targetMatrixId);
    const pendingCount = result.already_pending_document_ids?.length ?? 0;
    if (pendingCount > 0) {
      const pendingLabel = `${pendingCount} ${pendingCount === 1 ? 'document' : 'documents'}`;
      setPendingExtractionNotice(
        result.document_ids.length > 0
          ? `${pendingLabel} ${pendingCount === 1 ? 'was' : 'were'} already pending in another task when this run started. This progress tracks only the newly accepted documents; refresh later for the others.`
          : `Extraction was already pending for ${pendingLabel}. Showing the existing task's progress.`
      );
    }
    if (result.task_id) {
      setAutoExtractionTaskId(result.task_id);
    }
  };

  const handleExtract = async () => {
    if (!matrix || documents.length === 0) return;

    setExtracting(true);
    setError(null);
    try {
      await startExtraction(matrix.id);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Extraction failed');
    } finally {
      setExtracting(false);
    }
  };

  const handleDelete = async () => {
    if (!matrix) return;

    setDeleting(true);
    setError(null);
    try {
      await deleteMatrix(matrix.id);
      setMatrix(null);
      setDeleteOpen(false);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to delete matrix');
    } finally {
      setDeleting(false);
    }
  };

  const handleStartEdit = () => {
    if (!matrix) return;
    setEditName(matrix.name);
    setEditColumns(matrix.columns.map((c) => ({ ...c })));
    setEditing(true);
  };

  const handleCancelEdit = () => {
    setEditing(false);
    setEditName('');
    setEditColumns([]);
  };

  const handleSaveEdit = async () => {
    if (!matrix) return;

    const validColumns = editColumns.filter((c) => c.name.trim());
    if (!editName.trim() || validColumns.length === 0) return;

    setSaving(true);
    setError(null);
    try {
      const result = await updateMatrix(matrix.id, {
        name: editName.trim(),
        columns: validColumns.map((c) => ({
          name: c.name.trim(),
          description: c.description?.trim() || undefined,
        })),
        clear_stale_cells: true,
      });

      setEditing(false);
      await fetchMatrix(matrix.id);

      if (result.columns_changed && documents.length > 0) {
        try {
          await startExtraction(matrix.id);
        } catch {
          // Non-critical
        }
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to update matrix');
    } finally {
      setSaving(false);
    }
  };

  const handleExportCsv = () => {
    if (!matrix) return;

    const headers = ['Document', ...matrix.columns.map((c) => c.name)];
    const rows = documents.map((doc) => {
      const docCells = matrix.columns.map((col) => {
        const cell = matrix.cells.find(
          (c) => c.document_id === doc.id && c.column_name === col.name
        );
        return extractionCellText(cell?.value);
      });
      return [doc.title, ...docCells];
    });

    // Titles and extracted values are document text: neutralise formulas
    // (GOO-666 FR-15).
    const csv = toCsv([headers, ...rows]);

    const blob = new Blob([csv], { type: 'text/csv;charset=utf-8;' });
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = `${matrix.name.replace(/\s+/g, '_')}_extraction.csv`;
    link.click();
    URL.revokeObjectURL(url);
  };

  const getCellValue = (documentId: string, columnName: string) => {
    return (
      matrix?.cells.find(
        (c) => c.document_id === documentId && c.column_name === columnName
      ) ?? null
    );
  };

  if (loading) {
    return (
      <div className="flex items-center justify-center py-16 gap-2">
        <span className="text-sm text-muted-foreground">Loading matrix…</span>
      </div>
    );
  }

  if (error) {
    return (
      <div className="rounded-lg border border-destructive/30 bg-destructive/5 p-4">
        <p className="text-sm text-destructive">{error}</p>
        {matrixId && (
          <Button
            variant="outline"
            size="sm"
            onClick={() => fetchMatrix(matrixId)}
            className="mt-3"
          >
            Retry
          </Button>
        )}
      </div>
    );
  }

  if (!matrix && !matrixId) {
    return (
      <div className="space-y-6 rounded-lg border border-border bg-card p-6">
        <h3 className="text-base font-semibold text-foreground mb-4">
          Create extraction matrix
        </h3>
        <div className="space-y-4">
          <div>
            <Label className="mb-1.5 block">Matrix name</Label>
            <Input
              value={createName}
              onChange={(e) => setCreateName(e.target.value)}
              placeholder="e.g. Literature Review 2024"
            />
          </div>

          <ColumnEditor columns={createColumns} onChange={setCreateColumns} />

          <Button
            variant="outline"
            disabled={
              creating ||
              !createName.trim() ||
              createColumns.filter((c) => c.name.trim()).length === 0
            }
            isLoading={creating}
            loadingText="Creating…"
            onClick={handleCreate}
          >
            Create matrix
          </Button>
        </div>
      </div>
    );
  }

  if (!matrix) return null;

  return (
    <div className="space-y-4">
      {autoExtractionPollError || autoExtractionStatus?.status === 'failed' ? (
        <div className="flex items-center gap-2 rounded-lg border border-destructive/30 bg-destructive/5 px-4 py-2">
          <p role="alert" className="flex-1 text-xs text-destructive">
            {autoExtractionPollError ??
              autoExtractionStatus?.error ??
              'Extraction failed'}
          </p>
          <Button
            variant="ghost"
            size="icon"
            aria-label="Dismiss extraction error"
            onClick={() => {
              setAutoExtractionStatus(null);
              setAutoExtractionPollError(null);
            }}
          >
            <X className="h-3.5 w-3.5" />
          </Button>
        </div>
      ) : (
        autoExtractionTaskId &&
        autoExtractionStatus && (
          <div className="flex items-center gap-2 rounded-lg border border-border bg-card px-4 py-2">
            <span className="text-xs text-muted-foreground">
              Extracting {autoExtractionStatus.completed ?? 0}/
              {autoExtractionStatus.total}…
            </span>
            {autoExtractionStatus.failed > 0 && (
              <span className="text-xs text-destructive">
                ({autoExtractionStatus.failed} failed)
              </span>
            )}
          </div>
        )
      )}

      {pendingExtractionNotice && (!matrixId || matrixId === matrix?.id) && (
        <p
          role="status"
          className="rounded-lg border border-border bg-card px-4 py-2 text-xs text-muted-foreground"
        >
          {pendingExtractionNotice}
        </p>
      )}

      <div className="flex items-center justify-between rounded-lg border border-border bg-card px-4 py-3">
        {editing ? (
          <div className="flex-1 mr-4">
            <Input
              value={editName}
              onChange={(e) => setEditName(e.target.value)}
            />
          </div>
        ) : (
          <div className="flex items-center gap-2">
            <h3 className="text-sm font-medium text-foreground">
              {matrix.name}
            </h3>
            <Badge
              variant="outline"
              className={CELL_BADGE}
              title={
                matrix.form_version
                  ? `Form hash ${matrix.form_version.content_hash.slice(0, 12)}…` +
                    (matrix.form_version.protocol_version_id
                      ? ` · protocol version ${matrix.form_version.protocol_version_id}`
                      : '')
                  : undefined
              }
            >
              {matrix.form_version &&
              matrix.form_version.provenance !== 'legacy_unversioned'
                ? `Form v${matrix.form_version.version_no}`
                : 'Legacy (unversioned)'}
            </Badge>
          </div>
        )}
        <div className="flex items-center gap-2">
          {editing ? (
            <>
              <Button
                variant="outline"
                size="sm"
                disabled={
                  saving ||
                  !editName.trim() ||
                  editColumns.filter((c) => c.name.trim()).length === 0
                }
                isLoading={saving}
                loadingText="Saving…"
                onClick={handleSaveEdit}
              >
                Save
              </Button>
              <Button
                variant="ghost"
                size="sm"
                onClick={handleCancelEdit}
                disabled={saving}
              >
                <X className="h-3 w-3 mr-1" />
                Cancel
              </Button>
            </>
          ) : (
            <>
              <Button variant="outline" size="sm" onClick={handleStartEdit}>
                <Pencil className="h-3 w-3 mr-1" />
                Edit
              </Button>
              <Button
                variant="outline"
                size="sm"
                disabled={extracting || documents.length === 0}
                isLoading={extracting}
                loadingText="Extracting…"
                onClick={handleExtract}
              >
                <Play className="h-3 w-3 mr-1" />
                Extract
              </Button>
              <Button
                variant="outline"
                size="sm"
                onClick={handleExportCsv}
                disabled={matrix.cells.length === 0}
              >
                <Download className="h-3 w-3 mr-1" />
                Export CSV
              </Button>
              <Button
                variant="outline"
                size="sm"
                onClick={() => setDeleteOpen(true)}
              >
                <Trash2 className="h-3 w-3 mr-1 text-destructive" />
                Delete
              </Button>
            </>
          )}
        </div>
      </div>

      {editing && (
        <div className="rounded-lg border border-border bg-card p-4">
          <ColumnEditor columns={editColumns} onChange={setEditColumns} />
        </div>
      )}

      <div className="rounded-lg border border-border overflow-hidden">
        <div className="overflow-x-auto">
          <Table>
            <TableHeader>
              <TableRow className="border-border hover:bg-transparent">
                <TableHead className="text-xs font-medium text-muted-foreground bg-card min-w-[200px]">
                  Document
                </TableHead>
                {matrix.columns.map((col) => (
                  <TableHead
                    key={col.name}
                    className="text-xs font-medium text-muted-foreground bg-card min-w-[150px]"
                    title={col.description}
                  >
                    {col.name}
                  </TableHead>
                ))}
              </TableRow>
            </TableHeader>
            <TableBody>
              {documents.length === 0 ? (
                <TableRow className="border-border">
                  <TableCell
                    colSpan={matrix.columns.length + 1}
                    className="text-center text-sm text-muted-foreground py-8"
                  >
                    No documents available
                  </TableCell>
                </TableRow>
              ) : (
                documents.map((doc, idx) => (
                  <TableRow
                    key={doc.id}
                    className={`border-border hover:bg-muted transition-colors ${idx % 2 === 1 ? 'bg-muted/20' : ''}`}
                  >
                    <TableCell className="text-sm text-foreground font-medium">
                      {doc.title}
                    </TableCell>
                    {matrix.columns.map((col) => {
                      const cell = getCellValue(doc.id, col.name);
                      return (
                        <TableCell
                          key={col.name}
                          className="text-sm text-muted-foreground"
                        >
                          <div className="flex items-start gap-1.5">
                            {cell?.missingness ? (
                              <span className="flex-1 italic text-muted-foreground">
                                {MISSINGNESS_LABELS[cell.missingness] ??
                                  cell.missingness}
                              </span>
                            ) : (
                              <span className="flex-1">
                                {extractionCellText(cell?.value)}
                              </span>
                            )}
                            {cell?.stale && (
                              <Badge
                                variant="warning"
                                className={CELL_BADGE}
                                aria-label="Stale: the form field or source document changed"
                              >
                                Stale
                              </Badge>
                            )}
                            {cell?.source === 'legacy' && (
                              <Badge variant="info" className={CELL_BADGE}>
                                Legacy
                              </Badge>
                            )}
                            {cell?.validation_state === 'invalid' && (
                              <Badge variant="warning" className={CELL_BADGE}>
                                Unvalidated
                              </Badge>
                            )}
                            {(cell?.observed_values ?? 0) > 1 && (
                              <Badge variant="warning" className={CELL_BADGE}>
                                {cell?.observed_values} values
                              </Badge>
                            )}
                            {cell?.field_id ? (
                              <CellObservations
                                projectId={projectId}
                                matrixId={matrix.id}
                                documentId={doc.id}
                                fieldId={cell.field_id}
                                column={col.name}
                                citation={cell.citation_snippet}
                                anchorStatus={cell.anchor_status}
                                onDecided={() => fetchMatrix(matrix.id)}
                              />
                            ) : (
                              <CellCitation
                                citation_snippet={
                                  cell?.citation_snippet ?? null
                                }
                                anchorStatus={cell?.anchor_status}
                              />
                            )}
                          </div>
                        </TableCell>
                      );
                    })}
                  </TableRow>
                ))
              )}
            </TableBody>
          </Table>
        </div>
      </div>

      <Dialog open={deleteOpen} onOpenChange={setDeleteOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Delete matrix</DialogTitle>
            <DialogDescription>
              This will permanently delete &quot;{matrix.name}&quot; and all
              extracted data. This action cannot be undone.
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button
              variant="outline"
              size="sm"
              onClick={() => setDeleteOpen(false)}
            >
              Cancel
            </Button>
            <Button
              variant="destructive"
              size="sm"
              disabled={deleting}
              isLoading={deleting}
              loadingText="Deleting…"
              onClick={handleDelete}
            >
              Delete
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}

export default ExtractionMatrix;
