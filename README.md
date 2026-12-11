# SecondBrain

**The chat forgets; files don't.**

SecondBrain gives your AI assistant a lasting memory. Instead of starting from scratch every time you open a conversation, your assistant can build on previous work, remember your preferences, and learn from past experiences.

Your knowledge lives in plain Markdown files that you own and control.

## What can it do?

- Remember projects, decisions, and preferences.
- Pick up previous work in a new conversation.
- Learn from mistakes and retain reusable lessons.
- Follow your established rules and safety boundaries.
- Provide an offline dashboard of your saved knowledge.

## Getting started

You'll need Git (with a configured commit identity: `user.name` and `user.email`), Python 3.11 or newer, and an installed, authenticated AI assistant. Oh My Pi (OMP) is recommended.

```bash
git clone <repository-url> my-brain
cd my-brain
git remote remove origin
omp
```

Start talking to your assistant normally. There is no additional SecondBrain installation or database setup.

## Working with your Brain

Try saying:

- "I'm working on ticket 12345."
- "Remember that I prefer concise responses."
- "Where did we leave off on that migration?"
- "Checkpoint my work."

Checkpointing saves durable knowledge locally so future conversations can build on it.

## Your knowledge, your control

A Git remote is optional. SecondBrain never automatically pushes your knowledge anywhere. Your AI provider's data-handling policies still apply when using an AI assistant.

## Learn more

- [Getting Started](_meta/guides/getting-started.md)
- [Assistant Setup](_meta/guides/assistant-setup.md)
- [Optional Integrations](_meta/guides/optional-integrations.md)
- [Technical Reference](_meta/guides/technical-reference.md)

## Compatibility

Validated on Apple Silicon macOS with Python 3.11 and 3.15. Linux and Windows compatibility have not yet been validated.

## In Flight

*No active projects recorded yet.*

## License

See [LICENSE](LICENSE).
