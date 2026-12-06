---
name: handoff
description: Record your work and start your successor when the person asks you to hand off.
---

# Hand off to a successor

1. Use the harness and model the person chooses. Ask them directly for any missing choice before you spawn. Use `"$MV2_CLI" catalog` to find configured harnesses. Choose a unique successor name.
2. Write `"$MV2_AGENT_DIR/handoff.md"`. Start with your name and agent ID (from `MV2_AGENT_ID`) and ask the successor to check the workspace before continuing. Summarize your scope, completed and ongoing work, evidence, next steps and open decisions or messages. Name the workspace, branch or worktree. Keep it to at most 16 KiB, point to workspace files for detail and leave out credentials.
3. Finish the document before spawning in your current universe. mv2 uses its contents as the successor's first prompt. Substitute the successor name and the person's harness and model:

   ```sh
   "$MV2_CLI" spawn --name NAME --harness HARNESS --model MODEL --successor \
     --task-file "$MV2_AGENT_DIR/handoff.md"
   ```

4. mv2 records the successor as it starts and retires you once it is ready. On success, tell the person the successor's name and the handoff path. If startup is refused or times out, keep the document and check `"$MV2_CLI" inspect NAME` before retrying.
