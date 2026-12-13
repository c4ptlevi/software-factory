---
name: playwright-browser-testing
description: Verify frontend UI, web pages, SPAs, forms, modals, routing, or full-stack user journeys in headless Chromium (Playwright MCP or deterministic scripts)—checking DOM state, console/network errors, responsive layout, keyboard a11y, and reload/error resilience. Use in acceptance, code, or verify.review.
---
# Agent-driven Playwright UI & browser flow testing

Unit tests and static builds miss broken hydration, dead click handlers, swallowed API errors, layout overflow, focus traps, and state lost on reload. Drive the real app in headless Chromium with Playwright instead of guessing from JSX/HTML.

## 1. Choose the right mode

| Mode | When to use | How |
|---|---|---|
| **Agent-driven MCP session** (exploratory & review) | `verify.review`, `sf review`, or reproducing a UI bug interactively when Playwright MCP (`--playwright` / `@playwright/mcp`) is attached | Start the local dev/preview server, then drive flows step-by-step with `browser_navigate`, `browser_snapshot`, `browser_click`, `browser_type`, `browser_press_key`, `browser_resize`, `browser_console_messages`, `browser_network_requests`, and `browser_take_screenshot`. |
| **Deterministic headless spec/script** (repeatable gate) | `acceptance` / `.factory/plan.json` checks, or when Playwright MCP is not attached | Use the repo's `@playwright/test` suite if configured, or a self-contained headless Playwright script under `.factory/scratch/` (Node or Python) that boots the app, runs the flow, and tears the server down in `finally`. |

## 2. Agent-driven browser flow loop (MCP)

1. **Boot the app cleanly:** start the repo's dev/preview server on an explicit local port (e.g., `127.0.0.1:<port>`), wait until its HTTP health/root URL returns `200`, and record its PID so you stop it when done.
2. **Navigate & inspect via accessibility tree:** call `browser_navigate` → `browser_snapshot`. Prefer accessible roles/names (`button "Submit"`, `textbox "Email"`) from the snapshot over brittle CSS/XPath selectors.
3. **Walk the real user journey:** execute the full end-to-end flow (fill forms, submit, open/close modals, switch tabs/routes, trigger edge cases) and verify the visible UI state after every step.
4. **Audit runtime hygiene after every step:** call `browser_console_messages` and `browser_network_requests` — flag any uncaught `pageerror`, `console.error`, failed asset load, or unexpected `4xx`/`5xx` response.
5. **Check responsive + keyboard + reload:** resize to mobile (`390x844`) and desktop (`1280x800`), verify zero horizontal overflow, drive critical controls via keyboard (`Tab`, `Enter`, `Escape`), and reload the page (`F5` / navigate again) to confirm persisted state survives refresh.
6. **Capture evidence in `.factory/scratch/`:** save failure screenshots or traces only under `.factory/scratch/` (never commit scratch artifacts into the PR).

## 3. UI flow & failure matrix (don't test only the happy click)

| Axis | What to verify |
|---|---|
| **Happy path + persistence** | Complete user flow succeeds, DOM updates visibly, and state persists across `page.reload()` and browser Back/Forward |
| **Empty / boundary / invalid** | Empty list/input, long text, special chars, form validation messages appear and block bad submission |
| **Failure & slow network** | Intercept API (`page.route`) to return `500`, `401`, offline, or delayed response — verify loading indicator, user-visible error banner, and clean recovery (no stuck spinner or blank screen) |
| **Double-submit & race** | Rapid double-click on submit/delete button or fast filter typing does not duplicate records or render stale out-of-order results |
| **Console & network hygiene** | Zero uncaught exceptions (`pageerror`), zero `console.error`, zero unexpected failed requests |
| **Layout & a11y** | Desktop (`1280x800`) + mobile (`390x844`): no clipped controls, no horizontal scroll (`scrollWidth <= clientWidth`), modal Escape/focus restore works |

## 4. Minimal deterministic headless script (flake-free pattern)

```javascript
// .factory/scratch/ui_flow.mjs (never use waitForTimeout; always clean up browser & server)
import { chromium } from 'playwright';

const errors = [];
const browser = await chromium.launch({ headless: true });
try {
  const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
  page.on('pageerror', (e) => errors.push(`pageerror: ${e.message}`));
  page.on('console', (m) => { if (m.type() === 'error') errors.push(`console.error: ${m.text()}`); });
  page.on('response', (r) => { if (r.status() >= 500) errors.push(`${r.status()} ${r.url()}`); });

  await page.goto(process.env.APP_URL, { waitUntil: 'domcontentloaded' });
  await page.getByLabel('Title').fill('Smoke item');
  await page.getByRole('button', { name: 'Save' }).click();
  await page.getByText('Smoke item').waitFor({ state: 'visible' });

  await page.reload({ waitUntil: 'domcontentloaded' });
  await page.getByText('Smoke item').waitFor({ state: 'visible' });

  const overflow = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth);
  if (overflow) throw new Error('Horizontal layout overflow detected');
  if (errors.length) throw new Error(errors.join('\n'));
} finally {
  await browser.close();
}
```

## 5. Pitfalls & rationalizations to reject

- **Server leak:** always stop any dev/preview server you launched (`finally` / `Stop-Process -Id <pid>`) so `verify.validate` never hangs waiting on open stdout/stderr handles.
- **Arbitrary sleeps:** never use `waitForTimeout(2000)` — use web-first waits (`waitFor`, `expect(locator).toBeVisible()`, `waitForResponse`, `waitForURL`).
- **Disk cache on constrained drives:** set `PLAYWRIGHT_BROWSERS_PATH` (e.g., via `factory.local.json` `env`) when installing browsers so large Chromium binaries stay off system drives.

| Rationalization | Required action |
|---|---|
| "The component unit test / TypeScript build passed" | Boot the app and exercise the real browser flow end-to-end |
| "It rendered without crashing" | Check `console.error`, `pageerror`, `5xx` network responses, reload persistence, and error states |
| "Just add `sleep(3)` so it stops flaking" | Wait on an explicit DOM/network condition (`getByRole`, `waitForResponse`) |
| "Only desktop matters" | Also check a mobile viewport (`390x844`) for overflow and keyboard focus |
