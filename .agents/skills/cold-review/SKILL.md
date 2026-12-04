---
name: cold-review
description: |
  Cold second-model review of archivey pull requests for Codex or Antigravity. Use when
  asked to run a cold review, review the next pull request in the cold review queue,
  list that queue, or review given pull request numbers.
---

# Cold review

You are the second model (Codex or Antigravity) in archivey's review rule: after Opus
approves a deep pull request, one second model reads it cold
(`dev-docs/review-loop.md`, "Second-model reviews"). The script
`scripts/review/batch_cold_review.py` picks the pull request, checks it out, gives you
the review instructions and posts your result. Use `codex` below if you are Codex and
`antigravity` if you are Antigravity.

Your queue is the open pull requests labelled `cold-review: codex` (or
`cold-review: antigravity`): the implementer puts that label on when a head is ready
for your first read or your recheck, and posting your review takes it off. After three
rounds of yours on one pull request, the maintainer decides; the script skips it.

## Before anything

Run `git fetch origin main` and `git checkout --detach origin/main` in the repository
checkout, so the script and this skill are the default branch's copies, never a pull
request's.

## Pick the mode from what the user asked

- **List** ("list", "what's waiting", "let me choose"): run
  `python3 scripts/review/batch_cold_review.py codex --auto --dry-run`. Show the user
  the lines marked `to review`, numbered, with their titles, and ask which to review.
  Then review the ones they choose, as below. Do not start a review before they answer.
- **Given numbers** ("review 1917", "do 1906 and 1920"): review those, in that order.
- **Next, the default** (no numbers, "the next one", "automatically"): review the next
  one the script picks.
- **All** ("all", "the whole queue"): review the next one, then the next, until the
  script prints `nothing to review`. If `--post` prints a review instead of posting it
  (step 3), stop after that pull request and tell the user the rest of the queue needs
  `gh` or a GitHub tool that posts as the maintainer: nothing marks a pull request done
  until its review is posted, so the next `--next` would pick it again.

## Reviewing one pull request

1. Run `python3 scripts/review/batch_cold_review.py codex --next`, adding the pull
   request number when the user gave one (`--next 1917`). It checks the pull request
   out into a new worktree and prints your review instructions. If it prints
   `nothing to review`, or says the pull request is skipped, tell the user and go on to
   the next one, if any.
2. Follow the printed instructions exactly. Review only the diff they name, cold: do not
   read the pull request's comments or reviews. On a recheck the instructions already
   hold your own earlier findings and name the changes since your last review.
3. Back in the main checkout, run
   `python3 scripts/review/batch_cold_review.py codex --post`. It posts the review on
   the pull request. If it prints the review as JSON instead, because `gh` is not
   available here, follow what it prints: the review counts only when it is posted from
   the maintainer's GitHub account, so post it only if your GitHub tool posts as that
   account, and otherwise give the JSON to the user.
4. Tell the user in one line what you posted: the pull request, the verdict and how many
   findings.

When you review more than one pull request in this conversation, start each one fresh.
Do not carry findings, assumptions or code you read from one pull request into the next;
judge each diff only by what you read for it. If the user wants a fully clean slate per
pull request, tell them to start a new conversation for each one instead.

Run one cold-review conversation per model at a time on one checkout: `--next` refuses
while a job it started is still open, and names it.
