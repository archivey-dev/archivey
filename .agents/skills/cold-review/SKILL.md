---
name: cold-review
description: |
  Cold second-model review of archivey pull requests for Codex or Antigravity.
  Use when asked to run a cold review, review the next pull request in the cold
  review queue, list that queue, or review given pull request numbers.
---

# Cold review

You are the second model (Codex or Antigravity) in archivey's review rule: after Opus
approves a deep pull request, one second model reads it cold
(`dev-docs/review-loop.md`, "Second-model reviews"). The script
`scripts/review/batch_cold_review.py` picks the pull request, checks it out, gives you
the review instructions and posts your result. Use `codex` below if you are Codex and
`antigravity` if you are Antigravity.

Your queue is the open pull requests labelled `cold-review: codex` (or
`cold-review: antigravity`): the PR dashboard puts `cold-review: codex` on when a head
is ready for its first read (the implementer puts `cold-review: antigravity` on instead
when the risk is mostly hostile input), puts it back for your recheck once Opus has
approved the fixes of your findings, and posting your review takes it off. After three
rounds of yours on one pull request, the maintainer decides; the script skips it.

The conversation that reviewed a pull request also does its rechecks: after posting, it
schedules an hourly check for the label and rechecks when it comes back ("Watching for
your recheck"), in itself if it can and otherwise in a standalone scheduled task.

## Before anything

Work in the clone's review checkout, never in the folder the user works in: switching
that folder to `main` would take the user off their branch. The review checkout is a
worktree at `.cold-review/main` in the clone's main folder, shared by every cold-review
run of this clone (in-chat, scheduled, or started by hand), so the script's job file
keeps them from overlapping. Run, from anywhere in the clone:

    R="$(git worktree list --porcelain | sed -n '1s/^worktree //p')"
    git -C "$R" fetch origin main
    [ -d "$R/.cold-review/main" ] || git -C "$R" worktree add --detach "$R/.cold-review/main" origin/main
    git -C "$R/.cold-review/main" checkout -q --detach origin/main
    cd "$R/.cold-review/main"

Then the script and this skill are the default branch's copies, never a pull request's.
Run every `batch_cold_review.py` command below from there.

## Pick the mode from what the user asked

- **List** ("list", "what's waiting", "let me choose"): run
  `python3 scripts/review/batch_cold_review.py codex --auto --dry-run`. Show the user
  the lines marked `to review`, numbered, with their titles, and ask which to review.
  Then review the ones they choose, as below. Do not start a review before they answer.
- **Given numbers** ("review 1917", "do 1906 and 1920"): review those, in that order.
- **Next, the default** (no numbers, "the next one", "automatically"): review the next
  one the script picks.
- **All** ("all", "the whole queue"): review the next one, then the next, until the
  script prints `nothing to review`; then watch all of them in one follow-up. If
  `--post` prints a review instead of posting it (step 3), stop after that pull request
  and tell the user the rest of the queue needs `gh` or a GitHub tool that posts as the
  maintainer: nothing marks a pull request done until its review is posted, so the next
  `--next` would pick it again.

## Reviewing one pull request

1. Run `python3 scripts/review/batch_cold_review.py codex --next`, adding the pull
   request number when the user gave one (`--next 1917`). It checks the pull request
   out into a new worktree and prints your review instructions. If it prints
   `nothing to review`, or says the pull request is skipped, tell the user and go on to
   the next one, if any.
2. Follow the printed instructions exactly. Review only the diff they name, cold: do not
   read the pull request's comments or reviews. On a recheck the instructions already
   hold your own earlier findings and name the changes since your last review.
3. Back in the review checkout, run
   `python3 scripts/review/batch_cold_review.py codex --post`. It posts the review on
   the pull request. If it prints the review as JSON instead, because `gh` is not
   available here, follow what it prints: the review counts only when it is posted from
   the maintainer's GitHub account, so post it only if your GitHub tool posts as that
   account, and otherwise give the JSON to the user.
   `--next` puts a `working: <model>` label on the pull request and `--post` takes it
   off, so the PR dashboard shows the review as in progress. Without `gh` neither can,
   and the review goes on without it.
4. Tell the user in one line what you posted: the pull request, the verdict and how many
   findings.
5. Watch for your recheck, below.

## Watching for your recheck

After you post, the implementer fixes your findings, Opus approves the fixes, and only
then your label comes back: the PR dashboard puts it on by itself on its next run (it
takes off a recheck label put on before Opus approved the fixes, and `--status` does not
call it ready). After a conditional approval the label waits until the conditional's fixes
are pushed. `next: <model>` without the label means the dashboard has not run since
that approval: wait for the label, do not review without it. You do
that recheck in this same conversation where the app allows it (step 2), so it already
has your first read. Otherwise, or if this conversation is gone, a new one does it by
number (`$cold-review 1917`): the script hands it your earlier findings and the commit
you last read.

1. Run `python3 scripts/review/batch_cold_review.py codex --status 1917` (your model,
   the pull request you posted on; name several if you posted on several). Each line
   ends `ready`, `wait` or `stop`, with the reason.
   - `stop`: nothing more for you here (merged, closed, approved, a sweep reads it
     instead, no longer deep, or your three rounds are spent: then the maintainer
     decides). Do not watch it.
   - `wait` or `ready`: watch it, as in step 2.
2. Schedule an hourly follow-up that stops after three days (72 runs). Try these in
   order and use the first that works. Telling the user to recheck by hand is the last
   resort, not the answer to "I cannot schedule in this chat".
   - **In this conversation (best: it keeps your first read).**
     - Codex: ask the app to schedule a task inside this chat (a thread automation),
       every hour. Only the Codex app and ChatGPT on the web have this, and even there
       some sessions do not get the tool that attaches a task to the current chat
       (openai/codex issue 28650). Then check where the saved task points: its mode
       (`existing_chat`) is not enough, because on PR 1916 a task in that mode opened in
       another chat. If the app shows the task's chat or thread id, it must be this
       chat's. If it differs, or you cannot see it, delete the task and use the
       standalone fallback below.
     - Antigravity: use your built-in `schedule` tool (what `/schedule` does) with
       `0 * * * *`, capped at 72 runs. It lasts only as long as this conversation.
   - **Codex only, if the task cannot attach to this chat: a standalone scheduled
     task.** Create a scheduled task that starts a new chat on each run, every hour, in
     this repository's local project (a worktree only if the local project is not
     offered: each run must be able to write to the clone's main folder, "Before
     anything"). Use the same prompt as below. A new
     chat loses your first read, but the script hands it your earlier findings and the
     commit you last read, which is what a recheck needs. Then check the saved task as
     for the in-chat one: it must show that it starts a new chat, and that it runs in
     this repository's folder on this machine (the clone you are in now). If your
     scheduling tool has no setting for either, or the saved task shows `existing_chat`,
     no mode, another folder or no folder, delete it and go to the next bullet; do not
     announce a watch you could not confirm. Otherwise tell the user in one line that
     the watch runs as a standalone task they can see under Scheduled.
   - **Only if neither works** (Codex CLI, IDE extension, no scheduling tool at all):
     tell the user in one line that the recheck needs `$cold-review 1917` (or "the cold
     review of 1917") once its label is back, and stop.
   Write the follow-up's prompt so it stands on its own, works the same in this chat or
   a new one, and carries its own end date: "In archivey-dev/archivey, run step 3 of
   the cold-review skill's 'Watching for your recheck'
   (`.agents/skills/cold-review/SKILL.md`) for pull request 1917, as codex. After
   <date and time three days from now, UTC>, do nothing except end this scheduled task
   (or ask the user to delete it from Scheduled if you cannot)." Put every pull request
   you posted on in one follow-up, not one follow-up each.
3. On each follow-up: go to the review checkout as in "Before anything" (it fetches and
   moves only that worktree, never the user's folder), then run the same `--status`
   command. If that fails, or the fetch or the GitHub read fails (no network or no
   sign-in in an unattended run), end the follow-up and tell the user in one line that
   the recheck of 1917 needs `$cold-review 1917` by hand once its label is back.
   - `wait`: do nothing and say nothing.
   - `ready`: recheck it, steps 1 to 4 of "Reviewing one pull request", running
     `python3 scripts/review/batch_cold_review.py codex --next --only-ready 1917` in
     step 1. If `--next` refuses because another job is open, do nothing this run and
     try again next hour; never remove the other job's file. If its message calls the
     reservation stale, tell the user that line, since only they can clear it, and keep
     watching. `--only-ready` checks again and skips it if it is no longer ready. The
     script gives you your earlier findings and the commits since your last read: check
     each finding against the new head, then read the fix diff for regressions. If the
     fixes changed the design or most of the pull request, review the whole diff again
     instead. If two are `ready`, do them one after the other.
   - `stop`: if you can edit the follow-up's saved prompt, take the pull request out
     of it and tell the user in one line why. If you cannot (a standalone task's run
     usually cannot), say nothing about it: the next run's `--status` says `stop`
     again, and a run that says nothing about a `stop` sends no repeated notice.
   End the follow-up (delete the scheduled task, or cancel the schedule) when every
   pull request in it is at `stop`, or at the end date in its prompt; then tell the user
   in one line which pull requests you stopped watching. If you cannot end it, ask the
   user in that line to delete it from Scheduled.

When you review more than one pull request in this conversation, start each one fresh.
Do not carry findings, assumptions or code you read from one pull request into the next;
judge each diff only by what you read for it. A recheck of a pull request you reviewed
earlier in this conversation is the one exception: it builds on your first read of that
same pull request. If the user wants a fully clean slate per pull request, tell them to
start a new conversation for each one instead.

Run one cold-review conversation per model at a time on one checkout: `--next` refuses
while a job it started is still open, and names it.
