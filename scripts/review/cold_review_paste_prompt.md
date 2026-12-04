Do one cold review of an archivey-dev/archivey pull request, then stop.

1. In a checkout of archivey-dev/archivey, run `git fetch origin main` and
   `git checkout --detach origin/main`, so the script below is the default branch's copy.
2. Run `python3 scripts/review/batch_cold_review.py codex --next` if you are Codex, or
   the same with `antigravity` in place of `codex` if you are Antigravity. It picks the
   next deep pull request that waits for a second model, checks it out in a new
   worktree, and prints your review instructions. If it prints "nothing to review",
   say so and stop.
3. Follow the printed instructions exactly. They end with the `--post` command, which
   posts your review on the pull request. If it prints the review as JSON instead,
   because `gh` is not available here, submit that JSON as the review with your own
   GitHub tool, exactly as given.
4. Stop after this one pull request, so the next one starts with a clean slate.
