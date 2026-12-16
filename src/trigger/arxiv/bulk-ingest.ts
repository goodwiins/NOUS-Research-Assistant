import { logger, task, metadata } from "@trigger.dev/sdk";
import { ingestPaper } from "./ingest-paper";
import { backendClient } from "../_lib/backend-client";
import { bulkIngestStatus, emptyTally, tallyIngestRuns } from "./tally";
import {
  ArxivSearchResponseSchema,
  type ArxivBulkIngestPayload,
} from "../_lib/schemas";

export const bulkIngestArxiv = task({
  id: "arxiv-bulk-ingest",
  maxDuration: 3600,
  retry: {
    maxAttempts: 2,
    minTimeoutInMs: 10000,
    maxTimeoutInMs: 60000,
    factor: 2,
  },
  run: async (payload: ArxivBulkIngestPayload) => {
    const {
      query,
      maxResults,
      categories,
      dateFrom,
      dateTo,
      batchSize,
      userId,
    } = payload;

    logger.info("Starting ArXiv bulk ingestion", { query, maxResults });
    metadata.set("status", "searching");

    const searchParams: Record<string, unknown> = {
      query,
      max_results: maxResults,
    };
    if (categories) searchParams.categories = categories;
    if (dateFrom) searchParams.date_from = dateFrom;
    if (dateTo) searchParams.date_to = dateTo;

    // The endpoint returns a bare array. Validating it means a shape change
    // fails the run loudly instead of silently ingesting zero papers.
    // The backend caps this search at 45 seconds. Let that deadline return
    // before the client aborts so a slow search is not retried while running.
    const papers = await backendClient.post(
      "/api/v1/arxiv/search",
      searchParams,
      ArxivSearchResponseSchema,
      undefined,
      { idempotent: true, timeoutMs: 50_000 },
    );
    metadata.set("totalPapers", papers.length);
    metadata.set("status", "ingesting");

    if (papers.length === 0) {
      logger.info("No papers found for query", { query });
      return { status: "completed", ...emptyTally(), total: 0 };
    }

    const batches: Array<Array<{ id: string; title: string }>> = [];
    for (let i = 0; i < papers.length; i += batchSize) {
      batches.push(papers.slice(i, i + batchSize));
    }

    const tally = emptyTally();

    for (let batchIdx = 0; batchIdx < batches.length; batchIdx++) {
      const batch = batches[batchIdx];

      const results = await ingestPaper.batchTriggerAndWait(
        batch.map((paper) => ({
          payload: { paperId: paper.id, downloadPdf: true, userId },
        })),
      );

      // Each child POSTs the paper and returns `accepted` (the backend
      // queues it; the outcome is not observable) or throws once its task
      // retries run out. Count by the reported outcome, not by run.ok alone.
      tallyIngestRuns(results.runs, tally);

      metadata.set("progress", (batchIdx + 1) / batches.length);
      metadata.set("accepted", tally.accepted);
      metadata.set("failed", tally.failed);

      logger.info("Batch complete", {
        batch: batchIdx + 1,
        total: batches.length,
        ...tally,
      });
    }

    // Never report `completed` when a child failed (GOO-764). The run itself
    // still succeeds: re-running the bulk task would re-ingest the papers
    // that were accepted, so a total failure is reported, not thrown.
    const status = bulkIngestStatus(tally);
    metadata.set("status", status);
    if (status !== "completed") {
      logger.warn("Bulk ingest had failed papers", { status, ...tally });
    }
    return { status, ...tally, total: papers.length };
  },
});
