# taskbot

Turns Jira tickets into task records for a coding agent, and decides whether
each one is ready to start. Once a plan is ready it has Claude write the code, and
opens a pull request for you to review. Once you merge it, the ticket moves to
"Done".

When a ticket is dragged to **Ready for agent**, the service stores one task
record for it and comments "Task received". It then reads the story: a complete
story gets a technical plan and moves to "In progress", a story with gaps gets
questions and moves to "Needs info", and a feature with no acceptance criteria
gets a drafted story and plan and waits in "Plan review" for approval.

## How it works

1. **Trigger.** Every few minutes the service asks Jira for the tickets in
   "Ready for agent" in the configured projects. A Jira webhook can deliver the
   same signal sooner.
2. **Fetch.** A trigger only names a ticket. The ticket is always fetched again
   through the REST API, so a stale, repeated or forged trigger does no harm.
3. **Convert.** The description arrives as Atlassian Document Format and is
   converted to Markdown (`taskbot/adf.py` converts both ways).
4. **Parse.** The four headings of the story template become the task's story,
   acceptance criteria, out of scope and pointers (`taskbot/story.py`). The
   ticket's summary is put at the top of the story. The work type gives the
   task type and the project gives the repo.
5. **Store.** The task is saved in SQLite with the status `received`
   (`taskbot/store.py`). Each move of a ticket into "Ready for agent" is
   recorded once, so repeat triggers for the same move are ignored. A ticket
   that leaves the column and comes back refreshes its existing task; it never
   gets a second record.
6. **Triage.** The story is classified as complete, partial or none, and the
   ticket is answered accordingly. See [Triage](#triage).

The task format is described in [`schemas/task.schema.json`](schemas/task.schema.json).

## Install

Needs Python 3.11 or newer.

```sh
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
cp config.example.toml config.toml
```

Edit `config.toml`: set your Jira site and map each Jira project key to a
GitHub repo. Then set the credentials in the environment:

```sh
export JIRA_EMAIL=bot@your-company.com
export JIRA_API_TOKEN=...
export ANTHROPIC_API_KEY=...
```

Or put them in a `.env` file next to `config.toml`, one `NAME=value` per line.
Start from the example, which git ignores once it is copied:

```sh
cp .env.example .env
```

A variable that is already set in the environment wins over the file.

Comments are posted as this account, so give the bot an account of its own. It
needs permission to browse, comment on and transition tickets in the mapped
projects. Create the token at
<https://id.atlassian.com/manage-profile/security/api-tokens>.

### Custom endpoint

To send Claude calls through your own proxy or gateway instead of the Claude
API, set two variables in the environment or in `.env`:

- `ANTHROPIC_BASE_URL` is the proxy's address, written without `/v1` at the
  end.
- `ANTHROPIC_AUTH_TOKEN` is the token the proxy expects.

Leave `ANTHROPIC_API_KEY` empty when you use them. If it is set too, it is
used instead of the token.

```sh
ANTHROPIC_API_KEY=
ANTHROPIC_BASE_URL=https://your-proxy.example.com
ANTHROPIC_AUTH_TOKEN=your-token-here
```

If the proxy serves a model under another name, set it as `model` under
`[agent]` in `config.toml`, as shown under [Triage](#triage).

## Set up Jira

These steps are done by hand in Jira.

### Board columns

Add these columns to each project's board. A column must have a status of the
same name. In a team-managed project, adding the column creates it. In a
company-managed project, add the statuses to the workflow, allow every status
to move to every other, and map each status to its column.

| Column | Who moves a ticket here | What it means |
| --- | --- | --- |
| Backlog | You | Not ready for the agent |
| Ready for agent | You | Hands the ticket to the agent, or approves a plan |
| Needs info | Agent | The agent needs something from you. Its last comment says what |
| Plan review | Agent | The agent drafted a story and plan and is waiting for approval |
| In progress | Agent | Work has started |
| In review | Agent | A pull request is open |
| Done | Agent, after you merge | The pull request is merged |

### Story template

Make [`templates/story.md`](templates/story.md) the default description, so new
tickets start with the four headings.

- **Team-managed project:** project settings, then Work types. For each work
  type, select the Description field and enter the four headings as its default
  text.
- **Company-managed project:** Jira has no default for the built-in
  Description field. Use an automation rule that fills the description when a
  ticket is created with an empty one.

### Check

```sh
.venv/bin/taskbot check
```

This signs in and reports any column that is missing from a mapped project.

## Run

```sh
.venv/bin/taskbot run          # keep watching
.venv/bin/taskbot run --once   # poll once, do the coding that is due, and exit
```

### Switching to the webhook

Once the service has a public URL:

1. Uncomment the `[webhook]` section in `config.toml` and restart.
2. In Jira, go to Settings, System, WebHooks and create a webhook:
   - URL: `https://<public host>/webhooks/jira`
   - Event: work item updated (`jira:issue_updated`)
   - JQL filter: `status = "Ready for agent"`
3. If you set a secret on the webhook, put the same value in
   `JIRA_WEBHOOK_SECRET`, in the environment or in `.env`. Deliveries without
   a valid signature are then rejected.

Polling keeps running as a safety net for missed deliveries. Raise
`poll_interval_seconds` if you want it to run less often.

## Triage

After a ticket is recorded, `taskbot/triage.py` decides what happens to it.
It needs a Claude API key in `ANTHROPIC_API_KEY`.

1. **Readiness check** (`taskbot/readiness.py`). One model call marks the
   story, the out-of-scope list and the pointers as `present`, `missing` or
   `unclear`, and says for each acceptance criterion whether a test could be
   written from it. "Returns 404 for unknown IDs" passes; "Handles errors
   well" fails. Every gap comes with a question for the ticket's author.
2. **Classification.** The story is `complete` when the story and the
   acceptance criteria are present, every criterion is testable and neither
   optional field is unclear. It is `none` when a feature has no acceptance
   criteria at all, however clear its story is. Anything in between is
   `partial`. Bugs and chores have [their own rule](#bugs-and-chores).
3. **Path.**

| Story | What the service does |
| --- | --- |
| Complete | Writes a technical plan (`taskbot/plan.py`), posts it as a comment, moves the ticket to "In progress" and starts work. |
| Partial | Posts one question per gap and nothing else, and moves the ticket to "Needs info". |
| None | Drafts a story, acceptance criteria, an out-of-scope list and its assumptions (`taskbot/draft.py`), writes a plan for that draft, posts both in one comment and moves the ticket to "Plan review". Nothing starts until the draft is approved. |

Moving a ticket back to "Ready for agent" is a new hand-off, so the check
runs again. Write the story and the acceptance criteria in the ticket's
description, under the headings in `templates/story.md`. Acceptance criteria
are only read from there. Replies in the comments are passed to the model as
background, so criteria listed in a comment do not count as given, and for a
feature the service drafts its own.

### Bugs and chores

Bugs and chores need no user story and no acceptance criteria, and never get a
draft.

| Type | What the description must say | Without acceptance criteria, it is done when |
| --- | --- | --- |
| Bug | What goes wrong, and steps to reproduce it | The steps no longer show the problem and a test covers it |
| Chore | What should change, and why | The change is made and nothing else behaves differently |

With that, the ticket gets a plan and moves straight to "In progress", with no
approval step. Without it, the service asks only for what is missing and moves
the ticket to "Needs info". Acceptance criteria that are given are still
checked. Jira's "Task" and "Sub-task" count as chores unless
`[jira.issue_types]` says otherwise.

### Approving a draft

A ticket in "Plan review" is waiting for you. What happens next depends on
what you did before moving it back to "Ready for agent":

| You | What the service does |
| --- | --- |
| Changed nothing | Takes that as approval. The draft becomes the task's story, acceptance criteria and out-of-scope list, the ticket moves to "In progress" and work starts. The model is not asked anything. |
| Replied in a comment | Runs the check again with your reply, writes a new draft and returns the ticket to "Plan review". |
| Edited the description | Runs the check on what you wrote, like any hand-off. The draft is dropped. |

Any comment written after the draft counts as a reply, including one that
only says the draft looks good. To approve, move the ticket without
commenting.

A feature with no acceptance criteria that does not say what is wanted either,
such as one whose only text is the title "Do the thing", leaves nothing to
draft from. It is asked what should change and moves to "Needs info". The
draft is written once that is answered.

If the model gives no usable answer, the service says so on the ticket, moves
it to "Needs info" and does not retry on its own. A failed call to Jira or to
the Claude API is retried on the next poll, without asking the model again or
posting a comment twice. After three failures the ticket gets one comment with the
reason, and the retries go on.

"Starts work" means the task is marked `in_progress` and queued for
[coding](#automatic-coding).

The model is `claude-opus-5-5` unless `config.toml` says otherwise:

```toml
[agent]
model = "claude-haiku-5-5"
```

## Automatic coding

`taskbot run` codes a ticket as soon as its plan is ready, or its draft is
approved, and then opens the pull request (`taskbot/worker.py`). You read the
change on GitHub. Nothing is merged for you.

It does what [`taskbot work`](#writing-the-code) and then
[`taskbot submit`](#opening-the-pull-request) do, so it needs what they need:
macOS, the Claude Agent SDK, `GITHUB_TOKEN` and a `[repos]` section for the repo.
`taskbot check` says whether it can start. Without them, tickets are still
planned, a comment on the ticket says what is missing, and you can run the two
commands yourself. There is no comment if you turned automatic coding off, or if the
ticket has one of the `skip_labels`.

| How it ends | What happens to the ticket |
| --- | --- |
| The tests pass and the reviewer has no blocking problems | The pull request is opened and the ticket moves to "In review". |
| The tests pass, but blocking problems are left or the review failed | No pull request. The ticket gets the summary and the review and stays in "In progress". Run `taskbot submit` to open it anyway. |
| The tests pass, but the pull request could not be opened | The ticket gets the reason and stays in "In progress". Run `taskbot submit` once the cause is fixed. Nothing is written again. |
| The code could not be finished | The ticket gets the reason and moves to "Needs info". |

- **Only new plans.** A ticket is queued when its plan is made. Tickets that
  were already in "In progress" are left alone.
- **One at a time.** Coding runs beside the polling, so new tickets are still
  planned meanwhile.
- **Stopping it.** Move the ticket out of "In progress". A run that is under way
  still finishes, but nothing is published.
- **Trying again.** Moving a ticket back to "Ready for agent" makes a new plan and
  codes it again. A feature without acceptance criteria in its description gets a
  new draft to approve first.
- **Temporary failures**, such as a lost connection, are retried up to three
  times in all. Coding that was cut off because taskbot stopped
  [goes on](#going-on-after-an-interruption) when it is next run, which counts as one
  of the three.
- **Earlier work** in the ticket's folder is moved to `PAY-123.previous`, which
  replaces what was there.

```toml
[work]
automatic = false              # only code when `taskbot work` is run
skip_labels = ["by-hand"]      # never code tickets with one of these labels automatically
```

The title, the description and the change go to GitHub before anyone has read
them. Claude is told to keep private ticket details out, but if the repo is
public, turn this off or use the label for tickets that hold any.

## Writing the code

`taskbot work` implements one ticket that is `in_progress` with a plan, and
shows you the change. It works on this computer only: it pushes nothing and
does not touch the ticket. It needs macOS, for the sandbox.

Install the Claude Agent SDK, and tell taskbot how to test the repo in
`config.toml`:

```sh
.venv/bin/pip install -e '.[work]'
```

```toml
[repos."your-org/payments"]
setup = "python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'"
test = ".venv/bin/python -m pytest"
```

```sh
.venv/bin/taskbot work PAY-123           # goes on if it was interrupted
.venv/bin/taskbot work PAY-123 --fresh   # delete the earlier try and start again
```

1. **Clone** (`taskbot/work.py`). The repo is cloned to `~/.taskbot/work/PAY-123`
   with your own git sign-in, on a new branch `taskbot/PAY-123`.
2. **Baseline.** `setup` and then `test` are run. If the tests already fail,
   it stops there, before the model is asked anything.
3. **Code** (`taskbot/coder.py`). Claude gets the task and the plan and edits
   the clone.
4. **Test.** taskbot runs `test` itself. If it fails, Claude sees the output and
   gets two more tries.
5. **Review** (`taskbot/review.py`). A second Claude, which has not seen the
   first one's conversation, reads the change and the code around it. It can run
   commands but cannot edit the clone. Blocking problems go back to the first
   one, and the tests and the review run again, for up to two rounds of fixes.
   Set `review_rounds` under `[work]` to change that, or to 0 for no review.
6. **Commit.** The change is committed to the branch and printed. If anything
   went wrong, the unfinished change is left in the folder. If only a review or
   its fixes went wrong, the last version that passed the tests is committed.

What the reviewer still sees, and its smaller points, are printed and later go on
the ticket. They do not stop you from submitting.

One ticket may take 30 minutes and $5 of Claude's time, the review included, unless `[work]` says
otherwise. The cost is Claude Code's own estimate at list prices, so the limit
can be passed by a little.

### Going on after an interruption

What has been done is saved after every step (`taskbot/progress.py`). If taskbot, or
the computer, stops in the middle, the work goes on when taskbot runs again:

| Stopped during | It goes on by |
| --- | --- |
| Cloning or `setup` | Starting again. Nothing was spent on coding yet. |
| Coding | Opening the same Claude conversation again, with the files as they were. |
| The tests | Running them again on the same change. |
| The review | Reviewing again. Nothing is coded again. |
| Opening the pull request | Doing what is left. |

The same happens when Claude can't be reached while it is coding. Time and money that were
already used count toward the limits, and the time in between does not. The work
starts again if what was saved is damaged, if you hand the ticket over again, or
with `--fresh`.

If taskbot was killed, Claude may have been left running. That is stopped before the
work goes on.

**What is kept of a run.** Every run is recorded in the database with its steps,
tokens, cost and outcome. Its full trace, which is every message, command and
result, goes to `~/.taskbot/traces/PAY-123/run-1` (`traces` under `[work]` changes
the folder). Traces can quote the ticket, so they stay on this computer. Nothing
deletes them. [`taskbot runs`](#what-was-done-and-what-it-cost) lists the runs.

**What is kept out of reach.** Claude's file tools only work inside the clone.
Every command, the tests included, runs in the macOS sandbox
(`taskbot/sandbox.py`): it can write only to the ticket's folder, cannot read
your home folder, has no internet access and sees none of the service's
secrets. `setup` is the exception that has internet access, and it runs before
Claude has changed anything. If the repo's tests need servers on this computer,
set `localhost = true` for the repo. Its commands can then reach every local
server, so use it only when needed. Once you run the changed code
yourself, none of this applies, so read the diff first.

## Opening the pull request

Once you have read the change that `taskbot work` made, hand it over:

```sh
.venv/bin/taskbot submit PAY-123
```

This pushes the branch, opens a pull request against the default branch, posts
the link and Claude's summary on the ticket and moves the ticket to "In review"
(`taskbot/submit.py`). It never merges. If a step fails, run it again: what
already happened is not repeated.

It needs `GITHUB_TOKEN`, in the environment or in `.env`. Either kind of token
works:

- **Fine-grained:** read and write access to Contents and Pull requests, for
  the mapped repos.
- **Classic:** the `public_repo` scope for public repos, or `repo` for private
  ones. Changing files in `.github/workflows` also takes `workflow`.

`taskbot check` says whether the token can push to each mapped repo. The token
is never given to Claude or to the repo's commands. It could push to the
default branch too, so protect that branch on GitHub.

The pull request names the ticket's key and carries only text that Claude was
told to write for the public. The ticket's own text is not copied into it. If
the repo is public, still read the title and description that `taskbot work`
prints before you submit.

If you hand the same ticket over again after more work, its pull request is
updated. A branch that has commits from someone else is left alone.

### After the review

`taskbot run` asks GitHub on every poll about the pull requests of the tickets in
"In review" (`taskbot/merged.py`), including those that `taskbot submit` opened:

| Pull request | What happens to the ticket |
| --- | --- |
| Merged | It gets a comment with the link and moves to "Done". |
| Closed without merging | It gets a comment and moves to "Needs info". |
| Open | Nothing. |

What happened while taskbot was not running is seen on its next poll. A ticket that
you moved to another column stays there. A pull request that is opened again after it
was closed is not followed, so move that ticket yourself.

## What was done and what it cost

```sh
.venv/bin/taskbot runs            # every run, the latest first
.venv/bin/taskbot runs PAY-123    # one ticket, step by step, with its tokens and traces
```

```text
RUN  TICKET   STARTED              TIME   COST  OUTCOME
  3  PAY-124  2027-01-02 09:14   6m 02s  $0.88  failed: the tests still fail after 3 tries
  2  PAY-123  2027-01-02 09:02   2m 31s  $0.35  pull request 9

Total: 2 runs, $1.23
```

A run's cost includes the planning that led to it. Costs are estimates at list
prices (`taskbot/cost.py`), so a proxy may charge something else. `~` marks a cost
that was worked out from a session that was cut off, which is a little low. `?`
means that a model's price or its tokens are not known.

## For later phases

```python
from taskbot.config import Column
from taskbot.task import TaskStatus

jira.post_comment("PAY-123", "Markdown **text**")
jira.move_ticket("PAY-123", Column.NEEDS_INFO)
store.set_status("jira", "PAY-123", TaskStatus.NEEDS_INFO)
```

`jira` is a `taskbot.jira.JiraClient` and `store` a `taskbot.store.Store`.
`handle_ticket` in `taskbot/intake.py` returns `created`, `reentered`,
`approved`, `duplicate` or `skipped`.

Each hand-off records how it was answered: the `handoffs` table holds the
story's `classification` and the `reply_kind` (`plan`, `questions`, `draft`,
`approved` or `failed`), which is the path the ticket took.

## Tests

```sh
.venv/bin/python -m pytest
```

The tests run against an in-memory Jira (`tests/helpers.py`); none of them
needs a Jira site.
