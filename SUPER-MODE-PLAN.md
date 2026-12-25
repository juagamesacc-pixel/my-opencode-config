# SUPER-MODE Overhaul Plan — `my-opencode-config`

> Built from 2025–2026 prompting literature + **68 live OpenCode benchmark runs** across all 5 free models (`mimo`, `muse`, `deepseek`, `big-pickle`, `flint`).

## 1. Diagnosis of Old Config
- **Total prompt bloat:** `128 KB` (~32,000 tokens) across 12 agent markdown files (`alice.md` 19 KB, `orchestrator.md` 18 KB, `deep_auditor.md` 18 KB, `researcher.md` 11 KB, etc.).
- **Legacy anti-patterns:** Forced written Chain-of-Thought (`Thought → Action → Observation`), mandatory self-critique drafts, repeated 120-word `SpannerCG` boilerplate, and duplicated MCP docs already registered in tool schemas.
- **Bad default architecture:** `default_agent` was `orchestrator` (adding multi-hop delegation latency and ~14.8k input tokens per hop on cloud), and `big-pickle` was assigned to `agent-creator`/`skill-smith` where our benchmark caught 10–11 turn thrashing loops.
- **UX mismatch:** Direct user-facing agents had rigid robotic report formats instead of warm, plain-spoken, concise human communication.

## 2. New SUPER-MODE Architecture

### Priority Order
1. **Smart Intelligence** — pattern-first, root-cause thinking, grounded evidence, zero fake CoT narration
2. **Token & Turns-Efficient** — ~85–90% smaller prompts, batched parallel calls, verify-once/stop, anti-thrashing
3. **Super Autonomous** — direct agents clarify exact specs up front using `question`, then finish end-to-end autonomously

### Direct Agents (User-Facing, No Delegation, Warm Plain-Spoken Persona)
- **`build`** *(new `default_agent`)* — `opencode/muse-ember-1.1-free` (5/5 PASS, fastest at 3.6s avg). Full tools + MCPs; handles any complexity directly.
- **`alice`** — `opencode/mimo-v2.6-flash-free` (5/5 PASS, lowest tokens: 237 avg gen tok). Everyday web/downloads/life admin/notes.
- **`plan`** — `opencode/deepseek-v4.1-flash-free` (6/6 PASS, disciplined). Read-only spec clarification & planning.
- *Persona:* warm, concise, human vibe; plain everyday words; never patronizes or signals the user is non-technical.

### Indirect Agents & Subagents (Excluded from User Persona — Terse, Technical, Evidence-Only)
- **`orchestrator`** — `opencode/deepseek-v4.1-flash-free` (opt-in multi-agent coordinator, drastically de-bloated)
- **`coder`** — `opencode/mimo-v2.6-flash-free` (only 17 reasoning tokens on JS porting!)
- **`ui-coder`** — `opencode/mimo-v2.6-flash-free`
- **`fixer`** — `opencode/deepseek-v4.1-flash-free` (100% pass rate on root-cause & multi-file debugging)
- **`researcher`** — `opencode/mimo-v2.6-flash-free`
- **`auditor`** — `opencode/flint-v1.1-free` (paired with lean prompt; avoids `verbose_cot` penalty)
- **`deep_auditor`** — `opencode/big-pickle` (paired with mandatory anti-thrashing `decision_first` rules)
- **`agent-creator`** — `opencode/deepseek-v4.1-flash-free` (replaced thrashing `big-pickle`)
- **`skill-smith`** — `opencode/deepseek-v4.1-flash-free` (replaced thrashing `big-pickle`)

## 3. MCP & Compatibility
- Preserved all 3 working Python MCP servers in `opencode.json` (`memory`, `web`, `driveTrash`) — zero broken placeholder MCPs added.
- Preserved every existing agent filename and permission boundary so nothing referencing them breaks.
