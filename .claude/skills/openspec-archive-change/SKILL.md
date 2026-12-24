---
name: openspec-archive-change
description: Archive a completed change in the experimental workflow. Use when the user wants to finalize and archive a change after implementation is complete.
license: MIT
compatibility: Requires openspec CLI.
metadata:
  author: openspec
  version: "1.0"
  generatedBy: "1.4.1"
---

Archive a completed change in the experimental workflow.

**Input**: Optionally specify a change name. If omitted, check if it can be inferred from conversation context. If vague or ambiguous you MUST prompt for available changes.

**Steps**

1. **If no change name provided, prompt for selection**

   Run `openspec list --json` to get available changes. Use the **AskUserQuestion tool** to let the user select.

   Show only active changes (not already archived).
   Include the schema used for each change if available.

   **IMPORTANT**: Do NOT guess or auto-select a change. Always let the user choose.

2. **Check artifact completion status**

   Run `openspec status --change "<name>" --json` to check artifact completion.

   Parse the JSON to understand:
   - `schemaName`: The workflow being used
   - `planningHome`, `changeRoot`, `artifactPaths`, and `actionContext`: path and scope context
   - `artifacts`: List of artifacts with their status (`done` or other)

   If status reports `actionContext.mode: "workspace-planning"`, explain that workspace archive is not supported in this slice and STOP. Do not move workspace changes into repo-local archives or edit linked repos.

   **If any artifacts are not `done`:**
   - Display warning listing incomplete artifacts
   - Use **AskUserQuestion tool** to confirm user wants to proceed
   - Proceed if user confirms

3. **Check task completion status**

   Read the tasks file (typically `tasks.md`) to check for incomplete tasks.

   Count tasks marked with `- [ ]` (incomplete) vs `- [x]` (complete).

   **If incomplete tasks found:**
   - Display warning showing count of incomplete tasks
   - Use **AskUserQuestion tool** to confirm user wants to proceed
   - Proceed if user confirms

   **If no tasks file exists:** Proceed without task-related warning.

4. **Check that the rules are on their pages**

   Read the proposal's Rules That Change. Each rule must be on its handbook page or in
   the user docs, with a test. For a change with delta specs (`schema: library`), do the
   same for every requirement in `artifactPaths.specs.existingOutputPaths`:
   `openspec/specs/` is being retired, so the deltas are never applied to it. If a rule
   is missing, name it and stop: writing it is part of finishing the change
   (`CONTRIBUTING.md` §"Archiving an OpenSpec change").

   Then look at each MODIFIED, REMOVED or RENAMED requirement of those deltas. If its
   old text is still in `openspec/specs/`, delete it there in the same PR, because its
   rule now lives on the page (`dev-docs/formats/README.md` §"Moving spec requirements
   to a page"). An archive with `--skip-specs` leaves it in place.

5. **Perform the archive**

   ```bash
   openspec archive "<name>" --yes --skip-specs
   ```

   The CLI moves the change into the archive. If it fails, report its output and stop.

6. **Display summary**

   Show archive completion summary including:
   - Change name
   - Schema that was used
   - Archive location
   - Note about any warnings (incomplete artifacts/tasks)

**Output On Success**

```
## Archive Complete

**Change:** <change-name>
**Schema:** <schema-name>
**Archived to:** the archive path derived from `planningHome.changesDir`/YYYY-MM-DD-<name>/
**Rules:** the pages that hold them (or "No rule changed")

All artifacts complete. All tasks complete.
```

**Guardrails**
- Always prompt for change selection if not provided
- Use artifact graph (openspec status --json) for completion checking
- Don't block archive on warnings - just inform and confirm
- Archive only through `openspec archive "<name>" --yes --skip-specs`, never by moving
  the directory
- Show clear summary of what happened
