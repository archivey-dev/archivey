Do one cold review of an archivey-dev/archivey pull request, and its rechecks.

1. In a clone of archivey-dev/archivey, go to its review checkout as
   `.agents/skills/cold-review/SKILL.md` says under "Before anything" (a worktree at
   `.cold-review/main` set to `origin/main`; never switch the folder the user works in),
   so the script below is the default branch's copy. Run it from there.
2. Run `python3 scripts/review/batch_cold_review.py codex --next` if you are Codex, or
   the same with `antigravity` in place of `codex` if you are Antigravity. It picks the
   oldest pull request labelled `cold-review: codex` (or `cold-review: antigravity`),
   checks it out in a new worktree, and prints your review instructions. If it prints
   "nothing to review", say so and stop.
3. Follow the printed instructions exactly. They end with the `--post` command, which
   posts your review on the pull request. If it prints the review as JSON instead,
   because `gh` is not available here, follow what it prints: the review counts only
   when it is posted from the maintainer's GitHub account (davitf), so post it only if
   your GitHub tool posts as that account, and otherwise hand the JSON back to me.
4. Review no other pull request here, so the next one starts with a clean slate. Do
   watch for your own recheck of this one: follow "Watching for your recheck" in
   `.agents/skills/cold-review/SKILL.md`, which schedules an hourly follow-up (in
   this conversation if the app allows it, otherwise as a standalone scheduled task)
   and rechecks when the `cold-review` label comes back. Run one such
   conversation per model at a time on one checkout.
