# BeRich Trading Dashboard

## Skill routing

When the user's request matches an available skill, ALWAYS invoke it using the Skill
tool as your FIRST action. Do NOT answer directly, do NOT use other tools first.
The skill has specialized workflows that produce better results than ad-hoc answers.

Key routing rules:
- Product ideas, "is this worth building", brainstorming → invoke office-hours
- Bugs, errors, "why is this broken", 500 errors → invoke investigate
- Ship, deploy, push, create PR → invoke ship
- QA, test the site, find bugs → invoke qa
- Code review, check my diff → invoke review
- Update docs after shipping → invoke document-release
- Weekly retro → invoke retro
- Design system, brand → invoke design-consultation
- Visual audit, design polish → invoke design-review
- Architecture review → invoke plan-eng-review
- Save progress, checkpoint, resume → invoke checkpoint
- Code quality, health check → invoke health

## Health Stack

- typecheck: .venv/bin/python -m mypy src
- lint: .venv/bin/python -m ruff check .
- test: .venv/bin/python -m pytest

## Mobile target

The owner uses the dashboard as a PWA on an iPhone 16 Pro with Display Zoom
set to "Larger Text", so the page is **320 CSS px wide** (not 402). Treat
320px as the primary mobile width for every UI change; 402px is secondary.

- Check every changed page at 320px (and 402px) before calling it done.
  A screenshot at one width is not enough: look for text overlapping other
  text, text spilling out of its box, a number broken across two lines, and
  select/input text that is cut off. Horizontal scroll alone does not catch
  these.
- iOS only: `style.css` forces form fields (`input`, `select`, `textarea`)
  to 16px via `@supports (-webkit-touch-callout: none)`. Chromium does not
  apply that rule, so emulate it when testing (inject the same rule without
  the `@supports` wrapper).
- Prefer layouts that wrap between segments over ones that only fit at one
  width. Do not rely on ellipsis.
- A mobile change is not checked until the desktop page (1280px) has been
  looked at too. A shared class name once turned the desktop Trades table
  into a grid (`.trade-row` was already on its `<tr>` rows) and no phone
  check could see it. Grep for a class before reusing its name.
- Phone conventions: every top-level block starts 10px from the screen edge;
  card titles are 16px/600 sentence case on every page.
- UI captions are English. Discord messages and Bot Activity details are
  Korean. Gains are red (`--gain`), losses blue (`--loss`).
