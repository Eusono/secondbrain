# Optional Integrations

[Back to README](../../README.md)

SecondBrain requires no external services, plugins, secret managers, or MCP servers. Use the guidance below only when you deliberately choose to connect an optional external tool.

---

## 1. Connecting External Skills or MCP Servers

Before enabling any third-party skill, CLI wrapper, or MCP server (`HC-01`, `HC-03`, `HC-08`, `HC-09`):

1. **Verify provenance and license:** Confirm who maintains the tool and whether its license permits your intended use.
2. **Inspect source and permissions manually:** Read the skill instructions, scripts, network destinations, and startup commands. Automated regex scans are evidence only, never a safety verdict.
3. **Verify data destinations:** Confirm that any external API or model provider is approved for the sensitivity level of the notes in your workspace (`HC-06`).
4. **Keep configuration harness-local and modular:** Configure MCP servers in your harness's local or ignored configuration (for example `.omp/mcp.json` or user profile settings, never committing raw secrets).
5. **Start read-only and least-privilege:** Verify one benign read query first; document how to disable or revoke the integration and record operational gotchas in `memory/system_<name>.md`.

---

## 2. Managing Credentials Safely (Non-Secret References Only)

Never commit plaintext passwords, tokens, API keys, or private keys into SecondBrain (`HC-01`).

- Store secrets outside the repository in your OS keychain, password manager CLI, or an external encrypted store such as `~/.config/agents/secrets.enc.yaml` encrypted with SOPS + `age` (keeping `~/.config/sops/age/keys.txt` at `chmod 600` outside Git).
- Track only **non-secret metadata references** inside `state/config.json` (`credential_references`) or `memory/system_<name>.md` (for example service name, vault path, key name, and owner—never values).
- Test secret-wrapper denial using non-existent key names (such as `__nonexistent_probe__`) rather than probing real credentials.
- Prefer non-interactive CLIs and headless tooling over driving personal browser profiles or desktop GUIs (`HC-09`).

---

## 3. Adding Custom Workflows

When you outgrow the baseline `checkpoint` and `health` rituals (for example, adding a structured technical research or release-checklist workflow):

1. Write the plain-Markdown procedure in `skills/rituals/<name>.md` defining trigger, inputs, steps, safe stop conditions, and required evidence.
2. Optionally add a thin adapter in `.agents/skills/<name>/SKILL.md` pointing back to `skills/rituals/<name>.md`.
3. Test it on a disposable example and verify workspace integrity with `python3 _meta/brain-health.py --quick`.
