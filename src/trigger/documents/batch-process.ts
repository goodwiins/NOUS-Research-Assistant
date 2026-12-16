import { logger, task, metadata } from "@trigger.dev/sdk";
import { orchestrateDocumentProcessing } from "./process-document";
import { backendClient } from "../_lib/backend-client";
import {
  BatchProcessPayloadSchema,
  JobStartResponseSchema,
  type BatchProcessPayload,
} from "../_lib/schemas";

export const batchProcessDocuments = task({
  id: "batch-process-documents",
  maxDuration: 3600,
  retry: {
    // Job creation is a non-idempotent backend write. Never replay a partially
    // completed batch after a later child or polling failure.
    maxAttempts: 1,
    minTimeoutInMs: 5000,
    maxTimeoutInMs: 30000,
    factor: 2,
  },
  run: async (payload: BatchProcessPayload) => {
    // Trigger payload types are compile-time only. Validate again before any
    // backend request so a direct or stale producer cannot bypass the cap.
    const { documentIds, priority, capability } =
      BatchProcessPayloadSchema.parse(payload);

    logger.info("Starting batch document processing", {
      count: documentIds.length,
      priority,
    });
    metadata.set("status", "creating_jobs");
    metadata.set("totalDocuments", documentIds.length);

    const jobs: Array<{ jobId: string; documentId: string }> = [];
    const errors: Array<{ documentId: string; error: string }> = [];

    for (const documentId of documentIds) {
      try {
        // Worker-only backend route checks a one-use, document-scoped
        // capability and returns the new job's ID.
        const result = await backendClient.post<{ job_id: string }>(
          `/api/v1/processing/trigger-batch/documents/${encodeURIComponent(documentId)}/process`,
          undefined,
          JobStartResponseSchema,
          { "X-Trigger-Batch-Capability": capability },
          { omitServiceAuth: true },
        );
        jobs.push({ jobId: result.job_id, documentId });
      } catch (err) {
        const message = err instanceof Error ? err.message : String(err);
        errors.push({ documentId, error: message });
        logger.warn("Failed to create processing job", {
          documentId,
          error: message,
        });
      }
    }

    if (jobs.length === 0) {
      metadata.set("status", "failed");
      return { status: "failed", completed: 0, failed: errors.length, errors };
    }

    metadata.set("status", "processing");
    metadata.set("jobsCreated", jobs.length);

    const results = await orchestrateDocumentProcessing.batchTriggerAndWait(
      jobs.map(({ jobId, documentId }) => ({
        payload: { jobId, documentId, capability },
      })),
    );

    let completed = 0;
    let failed = 0;
    for (const run of results.runs) {
      if (run.ok && run.output?.status === "completed") {
        completed++;
      } else {
        failed++;
      }
    }

    metadata.set("status", "completed");
    metadata.set("progress", 1);

    logger.info("Batch processing complete", {
      completed,
      failed,
      errors: errors.length,
    });

    return {
      status: "completed",
      completed,
      failed,
      errors,
      total: documentIds.length,
    };
  },
});
