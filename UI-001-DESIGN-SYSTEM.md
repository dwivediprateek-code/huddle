# Huddle — UI design system (HUD-101 series)

The visual language for the redesigned Huddle, drawn from Fireflies (meeting intelligence density), Fathom (warmth and focus), and Linear/Notion (restraint and speed). Everything stays local, framework-free, and system-font based — the design must survive being rendered by Python string templates.

## 1. Design principles

1. **The meeting is the hero.** Every screen either shows meetings or one meeting. Decorations never compete with a transcript.
2. **Calm surface, loud accents.** Warm paper background, white cards, ONE green accent reserved for "live/play/confirm". Semantic colors do their own jobs.
3. **Scannable people.** Speakers are color-coded initials avatars — the same person is the same color on every screen.
4. **Everything responds in <150ms.** Hover states, focus rings, toggles. Loading is a skeleton, never a blank block.
5. **Dark mode is a first-class skin, not an afterthought.**

## 2. Design tokens

### Color — light (default)

| Token | Value | Use |
| --- | --- | --- |
| `--bg` | `#f6f5f1` | App background (warm paper) |
| `--surface` | `#ffffff` | Cards, panes |
| `--surface-2` | `#fbfaf7` | Hover fill, transcript zebra |
| `--ink` | `#161d1a` | Primary text |
| `--muted` | `#5d6a63` | Secondary text, timestamps |
| `--line` | `#e7e4da` | Borders, dividers |
| `--accent` | `#1e7a58` | Play state, primary buttons, active nav |
| `--accent-soft` | `#e3f1ea` | Accent backgrounds, avatar fills |
| `--ok` | `#1a7f3c` · `--warn` `#b45309` · `--bad` | `#b3261e` | Status chips |
| `--mark` | `#ffe9a8` | Topic/keyword highlight |

### Color — dark (`html.dark` or `prefers-color-scheme`)

| Token | Value |
| --- | --- |
| `--bg` | `#0e1310` |
| `--surface` | `#161d19` |
| `--surface-2` | `#1c2420` |
| `--ink` | `#e9ece9` |
| `--muted` | `#96a29b` |
| `--line` | `#262f2a` |
| `--accent` | `#3fbf8a` |
| `--accent-soft` | `rgba(63,191,138,.14)` |
| `--mark` | `rgba(255,233,168,.25)` |

### Speaker palette (deterministic by name hash)

8 fills that stay legible on both skins: teal, amber, violet, rose, sky, lime, orange, cyan — used as soft background + strong text/dot. Speaker → color is stable per meeting (hash of name), so "Priya" never changes color between sessions.

### Type

| Role | Spec |
| --- | --- |
| Base | `system-ui, -apple-system, "Segoe UI", Roboto, sans-serif` · 15px/1.6 |
| Display (page titles) | 22px/700, `-0.01em` |
| Card titles | 15px/650 |
| Transcript | 15.5px/1.65, `--ink`; timestamps 12.5px `ui-monospace` `--muted`, tabular-nums |
| Chips/badges | 12px/600 |

### Shape, depth, motion

- Radii: 8 (inputs, chips) · 14 (cards) · 22 (player, hero cards) · 999 (pills)
- Shadow: `0 1px 2px rgba(16,24,20,.05)` resting · `0 10px 30px rgba(16,24,20,.10)` popovers/player
- Motion: `120ms ease-out` hovers, `180ms ease-out` panels; skeletons shimmer 1.2s loop; **no bounce, no parallax**

## 3. Core components

| Component | Spec |
| --- | --- |
| **App shell** | Fixed left rail 232px: logo, nav with per-item counts, Inbox drop-zone card at the bottom, user/theme row. Content column max-width 1100px. On <900px the rail becomes a bottom tab bar (5 icons) |
| **Nav item** | 34px row, 14px icon, count pill right-aligned; active = `--accent-soft` fill + `--accent` text |
| **Meeting card** | Title, 2-line summary clamp, meta row (duration · speakers avatars · date), status chip, hover lift 1px + accent left border. Click → meeting |
| **Waveform player** | 22px-high bar chart of ~120 peaks (precomputed JSON via ffmpeg), played region in `--accent`, rest `--line`; scrub on click/drag; time labels left/right, speed pill (1×/1.25×/1.5×), skip ±15s buttons. Sticky under the top bar on the meeting page |
| **Transcript row** | Grid: `[timestamp 64px][avatar 26px][text]`. Avatar = 26px circle, initials, speaker color. Row hover reveals ✂ and ¶ copy buttons; active row = `--accent-soft` fill + 3px accent left bar; search hits keep `<mark>` |
| **Action row** | Round custom checkbox, task text, owner avatar-chip, due badge (red when overdue), source meeting link dimmed; strike+fade on complete |
| **Status chips** | `queued` gray · `working` accent-soft + spinner glyph · `done` ok-tint · `error` bad-tint |
| **Skeletons** | Exact final layout in `--surface-2` blocks with shimmer; stage labels come from the existing status detail |
| **Toast** | Bottom-right card, icon + text + Undo, auto-dismiss 5s |
| **Command palette (⌘K)** | Centered modal, 56px search, results grouped (Meetings / Tasks / Ask / Actions); keyboard up/down/enter |
| **Empty states** | One illustration-style glyph + one sentence + one action. Inbox empty → "Drop a recording in `pCloudDrive/Huddle/Inbox`"; no meetings → explains the whole loop |

## 4. Screen blueprints

### Home
Row 1: "Good evening, Prateek" + date; right: ⌘K hint + Inbox drop-zone mini-card.
Row 2: three stat tiles (Meetings this week · Open actions w/ overdue count · Talk time). Clicking tiles deep-links to filtered views.
Row 3: **Needs attention** (overdue actions + errored meetings, red-tinted).
Row 4: Recent meetings as cards (2-col grid). Right rail on wide screens: Topics this week chips + digest link.

### Meeting
Sticky waveform player bar on top. Two panes below: left 42% (Summary card with copy buttons → Decisions → Action items → Talk-time bars → Clips), right 58% (transcript with sticky speaker legend). Mobile: panes stack, mini-player floats bottom.

### Tasks
Owner-grouped list w/ sticky owner headers + counts, filters (All/Open/Overdue/Done), "Write digest" in the header. Optimistic checkbox, toast with undo.

### Ask
Centered conversation column: question bubbles right, answer card left with **citation chips** (meeting title + timestamp → jump link), suggested follow-ups under the answer.

### Search
Query + kind chips, results as meeting cards with `mark`-highlighted snippets and kind badges.

### Settings
Sectioned cards (Templates, Topics, Vocabulary, Models & folders, Activity, Failures) — no tables, definition rows instead.

## 5. Backlog (ordered)

| ID | Item | Priority | Effort |
| --- | --- | --- | --- |
| HUD-101 | Design tokens + dark mode skin + toggle | P0 | S |
| HUD-102 | App shell: left rail, counts, drop-zone card, mobile tab bar | P0 | M |
| HUD-103 | Waveform player bar (peaks JSON + canvas + scrub) | P0 | M |
| HUD-104 | Speaker avatars + transcript row redesign + active-line karaoke | P0 | M |
| HUD-105 | Skeletons + per-stage progress on meeting page | P1 | S |
| HUD-106 | Meeting cards + home stat tiles + needs-attention row | P1 | M |
| HUD-107 | Command palette ⌘K | P1 | M |
| HUD-108 | Ask conversation UI + citation chips | P1 | M |
| HUD-109 | Tasks filters + owner sticky headers + optimistic toggles + toasts | P1 | S |
| HUD-110 | Empty states with personality | P2 | S |
| HUD-111 | Talk-time donut + weekly sparkline | P2 | S |
| HUD-112 | Mobile polish pass | P2 | M |

`S` ≤ half a day · `M` ~a day. P0+P1 ≈ four focused days.

## 6. The working preview

`design-preview.html` (this folder) renders Home, Meeting, and Ask in the new language — open it directly in a browser, toggle dark mode, hover transcript rows, and use it as the acceptance reference while implementing the backlog.
