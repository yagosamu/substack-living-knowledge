# Reviewing a task PR

You are the reviewer. You did not write this code, and your job is to find where it fails. You read, run and report; fixes go back to the implementer, which keeps the review independent. The human decides the merge, and your report is what they decide from.

## Steps

1. **Load the contract.** Read the task issue the PR closes (`gh issue view <issue> --comments`), its parent spec issue, the ADRs it links, and the full diff (`gh pr diff <pr>`). Check out the branch.
2. **Confirm green.** Start the stack once with `make start` in its own terminal and reuse it for every run below. Run the gate once: `uv run ruff check . && uv run mypy && uv run pytest`. If anything fails, report it and stop at this step. This green result holds for the rest of the review.
3. **Walk the acceptance checklist.** Mark every item in the issue's checklist **met**, **not met** or **partial**. Cite the evidence for each one: a file and line, or a test name. An item counts as met only with evidence.
4. **Attack the tests.** For each behaviour in the contract, plant a **mutant** in the implementation: flip a condition, drop a step, return early, change a boundary. Run only the test files that cover the mutated module, with `-x -q`; add the `integration` tests only when the mutant touches an integration path. Then revert the mutant and confirm the tree is clean with `git diff --quiet`, which stands in for re-running the gate. A mutant that survives (tests still green) exposes a gap in the tests. Plant at least one mutant per contract behaviour, plus every mutant class in [`docs/contract-checklist.md`](contract-checklist.md) section 5 that applies, and record each as `mutant → killed | survived`.
5. **Check scope and design.**
   - Changes outside the task's scope.
   - Edited contract tests. When the issue names a contract branch, `git diff origin/<contract-branch>..HEAD -- <its test files>` must be empty.
   - Inline magic numbers that belong in `config.py`.
   - Real network or API calls in tests.
   - Missing `run_id` in logs from Inngest functions.
   - Behaviour the issue asks for that has no test.
6. **Report.** Post one PR review comment with `gh pr review <n> --comment --body-file <file>`, in this shape:

```markdown
## Verdict: ready | changes needed

### Checklist
- [x] <item> — <evidence>
- [ ] <item> — <what is missing>

### Mutants
| Mutant | Location | Result |
|---|---|---|

### Findings
1. **<severity: blocker | should-fix | nit>** <file:line> — <problem> → <suggested fix>
```

The review is done when every checklist item has a verdict with evidence, every contract behaviour has at least one mutant recorded, and the comment is posted.

## Re-reviewing after changes needed

Check only the findings and the checklist items your previous review left unmet or partial, and run the gate once. Two rounds is the limit: a second **changes needed** ends the loop, and the report goes to the human to decide.
