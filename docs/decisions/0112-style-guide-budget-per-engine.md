# 0112. The style guide budget follows the engine: 16,000 for cloud models, 7,000 for local ones

Status: Accepted
Date: 2026-11-29

## Context

Since #843 a style guide reaches every prompt whole up to one install-wide budget,
`style_guide_body_cap` (16,000 characters), and is cut head-first above it. The question was
whether one number suits every engine.

A guide-size test answered it. One document (144 blocks, 277 segments), a 50-term glossary and one
guide extended to 68 checkable house rules were translated EN to ES at 16 guide sizes, from 758 to
15,964 characters, each ending at a whole rule, 2 runs per size, scored per rule by script:

- **Claude Sonnet 5.5:** rules in the guide followed at 99 to 100 % at every size (once two rules
  that are hard at any size are set aside); the first rules did not slip; glossary accuracy rose
  with size. The cost of a longer guide is thinking tokens, not rule-following.
- **Gemma 4 26B-A4B (local):** 99 % up to 6,876 characters, then 96-97 % at 7,795 and about 94 %
  from 9,000 to 16,000. Its first rules slipped from 99.4 % to about 97 %, and from the 8k step on
  every run broke a Markdown table into loose rows. It also leans on the guide more: rules it was
  not told passed at 65 % against about 96 % for Claude.

Rules entered the guide in a fixed order, so the 8k step is also where three particular rules came
in; a second order would separate length from content. The fall continuing past 8k as more rules
came in points at length.

## Decision

- Two settings: `style_guide_body_cap` (default 16,000) for cloud engines and
  `style_guide_body_cap_local` (default 7,000) for local ones, both 2,000 to 100,000 and install-wide.
- A local engine is the built-in `local` provider or an engine profile of kind `local` or
  `openai_compatible` (`style_guides.is_local_engine`, the same kinds as `engines.LOCAL_SLOT_KINDS`).
  An `openai_compatible` profile that points at a big hosted model gets the local budget too; an
  admin who wants more raises `style_guide_body_cap_local`.
- Plain MT uses the run's engine. A workflow renders the guide block once for all its AI steps
  (it is a shared, cached prompt head), so it uses the smallest budget among its llm_agent and lqa
  steps and any QE judge override: one local step puts the run on the local budget.
- The guide summary reports both budgets and warns when only a local engine would get a cut
  guide.

## Consequences

- No change for a Claude, OpenAI or Gemini install: no provider, or a cloud one, reads the
  16,000 budget exactly as before.
- A local install sends guides over 7,000 characters cut, where it sent up to
  16,000 before. That is the point: the extra rules were followed worse and dragged the early ones
  down. It also cuts local input tokens, since nothing is cached for local engines.
- A mixed workflow with a Claude translator and a local reviewer gives Claude the shorter guide.
  Accepted for now; a per-step render is the follow-up if that pattern shows up.
