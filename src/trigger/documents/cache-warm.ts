import { logger, task } from "@trigger.dev/sdk";
import type { CacheWarmPayload } from "../_lib/schemas";

// GOO-479: nothing triggers this task. Its old body called
// POST /api/v1/documents/search with the Trigger service identity, a route the
// backend does not allow for that identity, so every run got a 401 that the
// task swallowed. The service identity stays limited to the calls in
// backend/src/core/security.py (_TRIGGER_SERVICE_ROUTES), so the run is a
// logged no-op. Give it a real producer and an allowlisted backend route
// before making it call the backend again.
export const cacheWarmAfterProcessing = task({
  id: "cache-warm-after-processing",
  maxDuration: 300,
  run: async (payload: CacheWarmPayload) => {
    const { documentId } = payload;

    logger.info(
      "Cache warm skipped: this task is disabled and calls no backend route (GOO-479)",
      { documentId },
    );

    return { status: "skipped", documentId };
  },
});
