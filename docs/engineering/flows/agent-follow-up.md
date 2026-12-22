# Follow-up recall and isolation

`workflow.q-and-a-memory` sends a new label once and checks the answer to a
second message that omits it. `workflow.q-and-a-thread-isolation` verifies
the saved messages in two separate fixture threads. Both use authenticated
streams with retrieval disabled.

```mermaid
flowchart TD
  A[Create owned thread] --> B[Introduce a unique label]
  B --> C[Check acknowledgement and saved reply]
  C --> D[Ask for the label without repeating it]
  D --> E[Match the exact answer and both saved replies]
  A --> F[Send separate markers in two threads]
  F --> G[Verify each history contains only its own marker]
```
