# Design

The rules the web UI follows, so a change can be made without reverse-engineering the style
from the CSS. `web/src/index.css` is the source of truth for values; this file says what they
are for and what not to do. **When you change the look, change this file in the same commit.**

## The idea

A ledger, not a landing page. This app produces figures someone copies onto a tax return, so it
should look like a well-set financial document: paper-white surfaces, near-black ink, hairline
rules where other apps put shadows, and colour only where it means something.

What it must not drift back to: the generic "AI-built SaaS" look. That means no gradient blobs,
glows, dot grids or floating mock-ups. It also means no pastel icon tiles, pill-shaped
everything, uppercase letter-spaced labels, or one accent colour doing five jobs.

1. **Readable first.** 15px body in full-contrast ink. Nothing under 13px, no all-caps.
2. **One loud thing per page.** On the Report it is the bill; elsewhere it is the step's
   primary button. Everything around it stays quiet.
3. **Colour is a signal.** Each signal colour has one meaning (below). A fact about something,
   such as a form name, a year or a count, is never coloured.
4. **Same thing, same look.** Every aside is a *note*, every grid of figures is a *figure row*,
   every tabular list is an `.sa-table`. Don't style a one-off.

## Colour

Light and dark, following the system (`prefers-color-scheme`). Every colour is a custom
property; never write a hex value outside `:root`.

| Token | Light | Dark | Use |
|---|---|---|---|
| `--bg` | `#f6f6f4` | `#121315` | The floor |
| `--surface` | `#ffffff` | `#1a1b1e` | Panels, tables, the rail |
| `--sunken` | `#f0efec` | `#222327` | Hover, opened rows, insets |
| `--ink` | `#17181b` | `#ecebe7` | Text, the active-step underline |
| `--ink-2` | `#5b5f67` | `#a2a5ac` | Secondary text, labels, captions |
| `--ink-3` | `#8b8e95` | `#6f727a` | Placeholders and inactive marks only |
| `--rule` / `--rule-strong` | `#e4e3df` / `#cbc9c4` | `#2b2d31` / `#3e4146` | Hairlines / control edges, table header rule |
| `--primary` | ink | ink | The main button: ink on paper, chalk on dark |

Signals, one meaning each:

| Token | Means |
|---|---|
| `--green` | Settled, done, a gain |
| `--amber` | Needs you, provisional, a caution |
| `--red` | Wrong, overdue, a loss, a destructive action |
| `--blue` | For information; the focus ring |

Tints (`--green-tint` etc.) are the signal mixed at ~8% into the surface, for a note's
background or a badge. Links and minor actions are **ink, underlined**, never coloured.

## Type

Self-hosted from `@fontsource` (imported in `main.tsx`): the app makes no request to a font CDN.

- **IBM Plex Sans** 400/500/600: every word. Tabular figures on by default (`body`).
- **Source Serif 4** (variable, optical sizes) 600: page titles, section titles, the wordmark
  and headline figures (`.stat-value`), the way a financial paper sets its numbers.
- **IBM Plex Mono** 400: raw data only (CSV samples, error output, tip workings).

| Size | Face | Use |
|---|---|---|
| 13 | Sans | Captions, labels over a value, table headers, badges |
| 15 | Sans | Body, buttons, notes, rail titles |
| 16–17 | Sans 600 | Card and dialog titles |
| 20 | Serif | Section titles (`.section-title`) |
| 26 | Serif | Page titles (`.page-head h2`) |
| 30 / 44 | Serif | Figures in a row / the bill |

Sentence case everywhere. A value is always bigger than its label.

## Space and shape

- 4-point grid: 4, 8, 12, 16, 20, 24, 32, 40, 48, 64.
- Corners: 4 (badges, marks), 6 (buttons, inputs, notes), 8 (panels, tables, the rail).
  Only status dots and step marks are round.
- No shadows on things that sit on the page. `--shadow-float` is only for what floats above it:
  tooltips, dialogs, the sticky save bar.

## Components

| Need | Use |
|---|---|
| The page's main action | `.btn.primary`, one per view |
| Another action | `.btn`; in running text, `button.link`; a row's quiet action, `button.link.quiet` |
| An aside (do this next, caution, info, settled) | A note: `.step-callout`, `.banner.warn` / `.info`, `.notice-*`. A panel with a 3px left edge in the colour that says what kind it is |
| A status in a word | `.badge.ok` / `.warn` / `.bad` |
| Headline figures | `.cards-row` of `.stat-card`: a top rule in ink, label above, serif figure below. No boxes |
| The bill | `.total-card`: figure, the equation it's built from, the investment slice inset on `--sunken`, notes under hairlines |
| A list of records | `.sa-table` inside `.table-scroll`; `.num` right-aligned; `.ref` for form and box references |
| A collapsible section | `Section` (serif title, hairline under the header) |
| Step navigation | `StepRail`: one ruled strip, ink underline on the active step; marks are an outlined number (to do), amber outline (attention), green fill with a tick (done) |
| Deadline | `.deadline-pill`: a dot and a sentence, coloured only when soon or overdue |

## The mark

A bold Source Serif £ drawn as an outline path (no font lookup, so it renders the same
everywhere), filling an ink tile with 14/64 corners. It inverts with the colour scheme, ink
tile on light and chalk tile on dark, through a media query inside `web/public/favicon.svg`.
`favicon.ico` (16 and 32px) is the fallback for browsers that don't take SVG.
`apple-touch-icon.png` (180px) is full-bleed with no transparency, because iOS rounds the
corners itself. Regenerate both PNG-based files from the SVG whenever it changes.

## The landing page

What it is, the sign-in, and one honest specimen of the output: a real SA108 page typeset as
an HTML table, with one figure opened to show its workings. The output is the picture; there
are no illustrations. Its figures are taken from a real run of the engine, so they are
internally consistent. Keep them that way if you edit them.

## What it looks like

Screenshots from a run on sample data, in `docs/design/screenshots/`. Retake them when the look
changes. The `before-*` set is the look this system replaced, kept as a record of what not to
drift back to.

| | |
|---|---|
| ![Landing page](design/screenshots/after-landing.webp) | ![Landing page, dark](design/screenshots/after-landing-dark.webp) |
| ![Report](design/screenshots/after-report.webp) | ![Report, dark](design/screenshots/after-report-dark.webp) |
| ![Documents](design/screenshots/after-documents.webp) | ![Plan](design/screenshots/after-plan.webp) |

## Log

- 2026-12: The mark became an outlined serif £ filling its tile, with ICO and touch-icon
  fallbacks. The first version set the glyph in a system font and was unreadable at 16px.
- 2026-12: Replaced the coral, cream and pastel look (pill buttons, gradient hero, floating SVG
  mock-up, uppercase labels) with this ledger system. Added dark mode, self-hosted fonts and
  the specimen landing page.
