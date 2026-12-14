# SecondBrain

**The chat forgets; files don't.**

AI chat threads are temporary. Close a window, hit a context limit, or come back to a project next week, and everything you figured out is gone. You end up re-explaining the same background, preferences, and fixes over and over.

SecondBrain solves that by putting your working memory in plain Markdown files inside a normal Git repo. Your assistant loads the same core files every time you open a session, updates notes as work moves forward, and commits changes locally when you checkpoint. There is no hosted service behind it and no database server to run. It is just files and Git.

## What it actually does

- Keeps active projects, decisions, and working preferences in plain Markdown.
- Lets you open a fresh chat and pick right back up where you left off without digging through old threads.
- Records mistakes and fixes as reusable lessons instead of letting them vanish in chat history.
- Holds your assistant to hard rules you write yourself, with a separate log for any rule changes.
- Ships with local Python tools (stdlib only) for ranked search, repo health checks, safe local checkpoints, and a static offline HTML dashboard.

## How it's laid out

| Folder / File | What lives there |
| :--- | :--- |
| `AGENTS.md` & `constraints.md` | Core operating rules and hard boundaries loaded at the start of every session. |
| `personal/`, `work/`, `lab/` | Your topic areas, active projects, and dated session logs. |
| `memory/` & `skills/` | Cross-cutting facts (`memory/MEMORY.md`), lessons learned, and reusable workflows. |
| `state/` & `dashboard/` | Repo config, session review receipts, and a static offline HTML snapshot (`dashboard/index.html`). |
| `_meta/` | Local Python stdlib tools (`brain-search.py`, `brain-health.py`, `brain-checkpoint.py`, `brain-dashboard.py`, `brain-upgrade.py`) and guides. |

## Getting started

You'll need Git (with `user.name` and `user.email` configured), Python 3.11 or newer, and an installed, authenticated AI assistant. Oh My Pi (`omp`) is recommended because it reads the startup imports and local skills automatically, though any assistant that can read and edit local files works.

Click **Use this template** on GitHub to spin up your own private repo, or clone it directly and strip the template remote:

```bash
git clone https://github.com/Eusono/secondbrain.git my-brain
cd my-brain
git remote remove origin
omp
```

From there, just start talking normally. There are no packages to install and nothing to configure before your first session.

## Day-to-day workflow

You don't need to manage folders by hand. Talk to your assistant like you normally would:

- "I'm working on ticket 12345."
- "Remember that I prefer concise responses."
- "Where did we leave off on that migration?"
- "Checkpoint my work."

When you ask for a checkpoint, your assistant reviews what happened, writes anything worth keeping to Markdown, runs a quick health check, and makes a clean local Git commit. Quick lookups and quiet sessions don't need to be saved.

## Your files, your control

Everything stays local on your machine. A Git remote is optional, and SecondBrain never pushes your repository anywhere on its own. If you want to sync across computers later, point it at a private remote you control and push manually when you're ready.

Your AI provider's data-handling policies still apply to anything you send through your assistant.

## Guides

- [Getting Started](_meta/guides/getting-started.md)
- [Assistant Setup](_meta/guides/assistant-setup.md)
- [Upgrading](_meta/guides/upgrading.md)
- [Optional Integrations](_meta/guides/optional-integrations.md)
- [Technical Reference](_meta/guides/technical-reference.md)

## Compatibility

Validated on Apple Silicon macOS and Linux with Python 3.11+. Native Windows is currently unsupported without WSL.

## In Flight

*No active projects recorded yet.*

## License

See [LICENSE](LICENSE).
