---
name: handoff-plan
description: Use when a task spans more than ~2 files and will be implemented by another agent or model. Writes a self-contained plan file to .plans/TASK.md in the repo instead of implementing, in the format the route-task pipeline needs. Trigger also on "write a plan", "handoff", "plan it".
---

# Write a handoff plan (do not implement)

1. Explore (the repo's code graph or search, batched) until you know the exact files, helpers and patterns.
2. Write `<repo>/.plans/<task-slug>.md`. Ensure `.plans/` is in `<repo>/.git/info/exclude` (append if missing). Never commit plan files.
3. Plan format (concrete, no vague steps; the implementer has no access to this conversation):
   - **Goal**: one sentence.
   - **Base**: branch/commit the work starts from, and the branch name to create.
   - **Files**: each file to create/modify, with what changes (method names, signatures, fields). For an existing file, give the spot as `path:line Symbol` (e.g. `src/TokenService.cs:84 RefreshAsync`) so the implementer goes there instead of searching.
   - **Reuse**: existing helpers/patterns to use, as `path:line Symbol`. Say what NOT to create.
     When a step says to keep or copy existing behavior ("same as the old method"), first search the files being changed for other code that already does the same lookup or mapping (e.g. a dedupe helper, a "name or Unknown" fallback, a shared loader). List those helpers here and tell the implementer to use them instead of copying the old lines, since old code can carry bugs that newer code in the same file already handles.
   - **Steps**: ordered, small, each one buildable. Step 1 is always `python "<L>" recall "<repo>" --tags <2-4 task tags>`; the last step before committing is `python "<L>" add ... --why "<reason>" --files <changed file> <changed file>` (or `skip`) for this task. `<L>` is the absolute path of this plugin's `scripts/learn.py` (`${CLAUDE_PLUGIN_ROOT}/scripts/learn.py`, resolved), because the implementer runs outside the plugin.
   - Do not add a plugin version bump to the plan; `route.py land` bumps it.
   - **Edge cases**: inputs and expected behavior.
   - **Out of scope**: what must not be touched.
   - **Decisions**: decisions already taken with the user that the implementer must follow (from memory and this conversation), one line each,
     starting with the memory name in backticks when it comes from memory, e.g. `- \`st-msg01-via-forwarder-state\`: feed MSG-01 from forwarder state; round-merge risk accepted.`
     Include only ones that apply to this task; write `- none` if none do. The pipeline appends other matching memories only if they are not cited here.
   - **Effort**: `## Effort` block with `- Size: S|M|L|XL`, `- Risk: low|medium|high`, `- Files: N`, `- Work: boilerplate|feature|refactor|bugfix`, `- Tags: <1-3 tech/domain tags>`, `- Build: <exact build command, e.g. dotnet build X.sln>`, `- Needs: mcp` only when a step needs an MCP tool (e.g. a Couchbase query, an Azure DevOps work item) or a skill, since the pipeline's Claude implementer otherwise loads neither, `- Test: <full test command, optional>`, `- Reason: <one line>` (rubric in the `route-task` skill of this plugin).
   - **Done checklist**: numbered, verifiable items (behavior + build command that must pass, e.g. `dotnet build` / `npx tsc --noEmit`).
4. Stop. Tell the user the plan path, the task name (file name without .md) and the Effort size, and that approving it starts the pipeline.
5. When the user approves the plan ("approved", "yes", "go", "looks good", "run it"), start the pipeline at once with `route-task` (pipeline mode, in the background); do not ask again.
   If they ask for changes instead, update the plan and stop again. If they say "route it" / "I will run it", use `route-task` manual mode and print the command
   (any other agent can implement it with: `Implement .plans/<task-slug>.md exactly. Build before every commit.`).
