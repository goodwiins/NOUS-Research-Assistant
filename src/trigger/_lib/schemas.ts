import { z } from "zod";

export const HealthCheckResponseSchema = z.object({
  status: z.string(),
  version: z.string().optional(),
  timestamp: z.string().optional(),
});

export const JobStartResponseSchema = z.object({
  job_id: z.string(),
});

export const ToolExecutionSchema = z.object({
  id: z.string(),
  tool_name: z.string(),
  tool_display_name: z.string(),
  args: z.record(z.string(), z.unknown()),
  status: z.string(),
  result: z.unknown().nullable().optional(),
  error: z.string().nullable().optional(),
  duration_ms: z.number().nullable().optional(),
});

export const JobStatusResponseSchema = z.object({
  status: z.enum(["running", "completed", "awaiting_confirmation", "failed"]),
  result: z.record(z.string(), z.unknown()).nullable().optional(),
  tool_executions: z
    .array(z.record(z.string(), z.unknown()))
    .nullable()
    .optional(),
  error: z.string().nullable().optional(),
  confirmation: z.record(z.string(), z.unknown()).nullable().optional(),
  thread_id: z.string().nullable().optional(),
});

export const ProcessingJobResponseSchema = z.object({
  id: z.string(),
  status: z.string(),
  progress_percentage: z.number().optional(),
  current_step: z.string().nullable().optional(),
  total_steps: z.number().nullable().optional(),
  error_message: z.string().nullable().optional(),
  duration_seconds: z.number().nullable().optional(),
});

export const AgentExecutePayloadSchema = z.object({
  // client_message_id on the newest user turn is the run the backendToken is
  // bound to; /api/v1/agent/execute rejects the ticket for any other key.
  messages: z.array(
    z.object({
      role: z.string(),
      content: z.string(),
      client_message_id: z.string().optional(),
    }),
  ),
  pageContext: z.object({
    type: z.string(),
    project_id: z.string().optional(),
    metadata: z.record(z.string(), z.unknown()).optional(),
  }),
  model: z.string().optional(),
  useRag: z.boolean().optional(),
  maxContextDocs: z.number().optional(),
  threadId: z.string().optional(),
  userId: z.string(),
  backendToken: z.string(),
});

export const ArxivBulkIngestPayloadSchema = z.object({
  query: z.string(),
  maxResults: z.number().min(1).max(1000).default(100),
  categories: z.array(z.string()).optional(),
  dateFrom: z.string().optional(),
  dateTo: z.string().optional(),
  batchSize: z.number().min(1).max(50).default(10),
  userId: z.string(),
});

export const ArxivIngestPaperPayloadSchema = z.object({
  paperId: z.string(),
  downloadPdf: z.boolean().default(true),
  userId: z.string(),
});

/**
 * POST /api/v1/arxiv/search returns a bare JSON array
 * (`response_model=List[ArXivPaperResponse]`), not an object with `papers`.
 * Contract: tests/trigger/arxiv-search-contract.test.mjs.
 */
export const ArxivSearchResponseSchema = z.array(
  z.object({
    id: z.string(),
    title: z.string(),
    authors: z.array(z.string()).optional(),
    categories: z.array(z.string()).optional(),
    published: z.string().optional(),
  }),
);

export const BatchProcessPayloadSchema = z.object({
  documentIds: z
    .array(z.uuid())
    .min(1)
    .max(25)
    .refine((ids) => new Set(ids).size === ids.length),
  priority: z.enum(["low", "normal", "high"]).default("normal"),
  capability: z.string().regex(/^[A-Za-z0-9_-]{43}$/),
});

export const CacheWarmPayloadSchema = z.object({
  documentId: z.string(),
  documentTitle: z.string().optional(),
});

export type HealthCheckResponse = z.infer<typeof HealthCheckResponseSchema>;
export type JobStartResponse = z.infer<typeof JobStartResponseSchema>;
export type JobStatusResponse = z.infer<typeof JobStatusResponseSchema>;
export type ProcessingJobResponse = z.infer<typeof ProcessingJobResponseSchema>;
export type ToolExecution = z.infer<typeof ToolExecutionSchema>;
export type AgentExecutePayload = z.infer<typeof AgentExecutePayloadSchema>;
export type ArxivBulkIngestPayload = z.infer<
  typeof ArxivBulkIngestPayloadSchema
>;
export type ArxivIngestPaperPayload = z.infer<
  typeof ArxivIngestPaperPayloadSchema
>;
export type BatchProcessPayload = z.infer<typeof BatchProcessPayloadSchema>;
export type CacheWarmPayload = z.infer<typeof CacheWarmPayloadSchema>;

/** GET /api/v1/workers/status (`WorkerStatsResponse` in backend/openapi.json). */
export const WorkerStatsResponseSchema = z.object({
  active_workers: z.number(),
  total_workers: z.number(),
  active_tasks: z.number(),
  pending_tasks: z.number(),
  registered_tasks: z.number(),
});
export type WorkerStatsResponse = z.infer<typeof WorkerStatsResponseSchema>;

/**
 * GET /api/v1/workers/health (`WorkerHealthResponse` in backend/openapi.json).
 * Contract: tests/trigger/worker-response-contract.test.mjs.
 */
export const WorkerHealthResponseSchema = z.object({
  healthy: z.boolean(),
  workers_online: z.number(),
  issues: z.array(z.string()),
});
