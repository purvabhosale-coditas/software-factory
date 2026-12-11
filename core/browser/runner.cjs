'use strict';
// Browser verification runner. Usage: node runner.cjs <config.json>
// Measures; never judges. All severities are assigned by core/browser_check.py (evaluate()).
// Needs Playwright resolvable from the target repository (or globally). Uses axe-core if the repository has it.
// Output: <outDir>/results.json plus PNG screenshots. Always writes results.json (with "unavailable" set when it cannot run).

const fs = require('fs');
const path = require('path');

const cfg = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const out = cfg.outDir;
fs.mkdirSync(out, { recursive: true });

function writeResults(results) {
  fs.writeFileSync(path.join(out, 'results.json'), JSON.stringify(results, null, 2));
}

function resolveFrom(name) {
  const bases = (cfg.resolveFrom || []).concat([process.cwd()]);
  for (const base of bases) {
    try { return require.resolve(name, { paths: [base] }); } catch (e) { /* try the next location */ }
  }
  try { return require.resolve(name); } catch (e) { return null; }
}

function loadModule(name) {
  const p = resolveFrom(name);
  if (!p) return null;
  try { return require(p); } catch (e) { return null; }
}

// ------------------------------------------------------------------ code that runs inside the page
const HELPERS = `
function describe(el) {
  let s = el.tagName.toLowerCase();
  if (el.id) s += '#' + el.id;
  const cls = (typeof el.className === 'string' ? el.className : '').trim().split(/\\s+/).filter(Boolean).slice(0, 2);
  if (cls.length) s += '.' + cls.join('.');
  const label = (el.getAttribute('aria-label') || el.innerText || el.value || '').trim().replace(/\\s+/g, ' ').slice(0, 30);
  return label ? s + ' "' + label + '"' : s;
}
function visible(el) {
  const r = el.getBoundingClientRect();
  const cs = getComputedStyle(el);
  return r.width > 0 && r.height > 0 && cs.visibility !== 'hidden' && cs.display !== 'none' && cs.opacity !== '0';
}
const INTERACTIVE = 'a[href], button, input:not([type=hidden]), select, textarea, summary, [tabindex]:not([tabindex="-1"]), ' +
  '[role=button], [role=link], [role=tab], [role=menuitem], [role=checkbox], [role=switch], [contenteditable=true]';
`;

function inPage(page, fn, arg) {
  const argJson = JSON.stringify(arg === undefined ? null : arg);
  return page.evaluate(`(() => { ${HELPERS}\nreturn (${fn.toString()})(${argJson}); })()`);
}

function overflowProbe() {
  const de = document.documentElement;
  // clientWidth is the real layout viewport. window.innerWidth is wrong here: in mobile emulation Chromium grows it to fit
  // wide content (measured: 809 in a 390px viewport), which would hide exactly the overflow we are looking for.
  const vw = de.clientWidth;
  const sw = Math.max(de.scrollWidth, document.body ? document.body.scrollWidth : 0);
  const offenders = [];
  if (sw > vw + 1) {
    for (const el of document.querySelectorAll('body *')) {
      const r = el.getBoundingClientRect();
      if (r.width <= 0 || r.right <= vw + 1) continue;
      const cs = getComputedStyle(el);
      if (cs.position === 'fixed' || cs.visibility === 'hidden' || cs.display === 'none') continue;
      offenders.push({ selector: describe(el), right: Math.round(r.right) });
      if (offenders.length >= 5) break;
    }
  }
  return { scrollWidth: sw, viewportWidth: vw, horizontal: sw > vw + 1, offenders: offenders,
    viewportMeta: !!document.querySelector('meta[name=viewport]') };
}

function builtinA11y() {
  const violations = [];
  const add = (id, impact, help, els) => {
    if (els.length) violations.push({ id: id, impact: impact, help: help, nodes: els.length, targets: els.slice(0, 3).map(describe) });
  };
  const all = Array.from(document.querySelectorAll('body *')).filter(visible);
  const nameOf = (el) => {
    const byId = (el.getAttribute('aria-labelledby') || '').split(/\s+/).map((i) => { const t = document.getElementById(i); return t ? t.textContent : ''; }).join(' ');
    const img = el.querySelector('img[alt]');
    return (el.getAttribute('aria-label') || byId || el.innerText || el.getAttribute('title') || el.value || (img && img.getAttribute('alt')) || '').trim();
  };
  if (!document.documentElement.getAttribute('lang')) add('html-has-lang', 'serious', '<html> element must have a lang attribute', [document.documentElement]);
  add('image-alt', 'critical', 'Images must have alternate text', all.filter((e) => e.tagName === 'IMG' && !e.hasAttribute('alt') && e.getAttribute('role') !== 'presentation'));
  add('button-name', 'critical', 'Buttons must have discernible text', all.filter((e) => (e.tagName === 'BUTTON' || e.getAttribute('role') === 'button') && !nameOf(e)));
  add('link-name', 'serious', 'Links must have discernible text', all.filter((e) => e.tagName === 'A' && e.hasAttribute('href') && !nameOf(e)));
  add('label', 'critical', 'Form elements must have labels', all.filter((e) => {
    if (!['INPUT', 'SELECT', 'TEXTAREA'].includes(e.tagName)) return false;
    if (['hidden', 'submit', 'button', 'reset', 'image'].includes((e.getAttribute('type') || '').toLowerCase())) return false;
    if (e.getAttribute('aria-label') || e.getAttribute('aria-labelledby') || e.getAttribute('title')) return false;
    if (e.id && document.querySelector('label[for="' + e.id.replace(/"/g, '\\"') + '"]')) return false;
    return !e.closest('label');
  }));
  // colour contrast from computed styles (skips elements over background images or colours it cannot parse)
  const parse = (c) => {
    const m = /rgba?\(\s*([\d.]+)[ ,]+([\d.]+)[ ,]+([\d.]+)(?:\s*[,/]\s*([\d.]+%?))?\s*\)/.exec(c || '');
    if (!m) return null;
    let a = m[4] === undefined ? 1 : (m[4].endsWith('%') ? parseFloat(m[4]) / 100 : parseFloat(m[4]));
    return [parseFloat(m[1]), parseFloat(m[2]), parseFloat(m[3]), a];
  };
  const lum = (c) => {
    const f = (v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); };
    return 0.2126 * f(c[0]) + 0.7152 * f(c[1]) + 0.0722 * f(c[2]);
  };
  const effectiveBg = (el) => {
    const layers = [];
    for (let n = el; n; n = n.parentElement) {
      const cs = getComputedStyle(n);
      if (cs.backgroundImage && cs.backgroundImage !== 'none') return null;
      const bg = parse(cs.backgroundColor);
      if (!bg) return null;
      if (bg[3] > 0) layers.push(bg);
      if (bg[3] >= 1) break;
    }
    let base = [255, 255, 255];
    for (let i = layers.length - 1; i >= 0; i--) {
      const l = layers[i];
      base = [0, 1, 2].map((k) => l[k] * l[3] + base[k] * (1 - l[3]));
    }
    return base;
  };
  const low = [];
  for (const el of all) {
    const hasText = Array.from(el.childNodes).some((n) => n.nodeType === 3 && n.textContent.trim());
    if (!hasText || el.disabled || el.closest('[aria-hidden=true], [disabled]')) continue;
    const cs = getComputedStyle(el);
    const fg = parse(cs.color);
    const bg = effectiveBg(el);
    if (!fg || !bg) continue;
    const fgc = [0, 1, 2].map((k) => fg[k] * fg[3] + bg[k] * (1 - fg[3]));
    const l1 = lum(fgc), l2 = lum(bg);
    const ratio = (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
    const px = parseFloat(cs.fontSize);
    const large = px >= 24 || (px >= 18.66 && parseInt(cs.fontWeight, 10) >= 700);
    if (ratio < (large ? 3 : 4.5)) low.push(el);
  }
  add('color-contrast', 'serious', 'Text must have sufficient colour contrast (WCAG AA)', low);
  return violations;
}

function fingerprintProbe() {
  const pick = (el, props) => {
    if (!el) return null;
    const cs = getComputedStyle(el);
    const o = {};
    props.forEach((p) => { o[p] = cs.getPropertyValue(p); });
    return o;
  };
  const first = (sel) => Array.from(document.querySelectorAll(sel)).find(visible);
  return {
    body: pick(document.body, ['font-family', 'font-size', 'color', 'background-color']),
    heading: pick(first('h1'), ['font-family', 'font-size', 'font-weight', 'color']),
    button: pick(first('button, [role=button]'), ['font-family', 'font-size', 'font-weight', 'border-radius', 'background-color', 'color']),
    link: pick(first('a[href]'), ['color', 'text-decoration-line']),
    input: pick(first('input:not([type=hidden]), select, textarea'), ['font-family', 'font-size', 'border-radius', 'border-top-color', 'border-top-width'])
  };
}

function markInteractive() {
  const els = Array.from(document.querySelectorAll(INTERACTIVE)).filter((e) => visible(e) && !e.disabled);
  els.forEach((e, i) => e.setAttribute('data-fx-kb', String(i)));
  return els.map(describe);
}

function activeProbe() {
  const a = document.activeElement;
  if (!a || a === document.body || a === document.documentElement) return { body: true };
  const cs = getComputedStyle(a);
  const outline = cs.outlineStyle !== 'none' && parseFloat(cs.outlineWidth) > 0;
  const shadow = cs.boxShadow && cs.boxShadow !== 'none';
  return { fx: a.getAttribute('data-fx-kb'), desc: describe(a), indicator: !!(outline || shadow) };
}

// ------------------------------------------------------------------ checks driven from Node
async function a11yScan(page, axeSource) {
  if (axeSource) {
    try {
      await page.addScriptTag({ content: axeSource });
      const violations = await page.evaluate(async () => {
        const r = await window.axe.run(document, { resultTypes: ['violations'] });
        return r.violations.map((v) => ({ id: v.id, impact: v.impact, help: v.help, nodes: v.nodes.length,
          targets: v.nodes.slice(0, 3).map((n) => n.target.join(' ')) }));
      });
      return { engine: 'axe-core', violations: violations };
    } catch (e) { /* fall back to the built-in checks */ }
  }
  return { engine: 'built-in', violations: await inPage(page, builtinA11y) };
}

async function keyboardWalk(page) {
  const interactive = await inPage(page, markInteractive);
  await page.evaluate(() => { if (document.activeElement && document.activeElement.blur) document.activeElement.blur(); window.scrollTo(0, 0); });
  const reached = new Set();
  const noIndicator = [];
  let last = null, same = 0, trap = false, trapOn = null, steps = 0;
  const limit = Math.min(250, interactive.length * 2 + 10);
  for (let i = 0; i < limit; i++) {
    await page.keyboard.press('Tab');
    steps++;
    const a = await inPage(page, activeProbe);
    if (a.body) { if (reached.size > 0) break; continue; }
    if (a.fx === null) continue;
    if (a.fx === last) { same++; } else { same = 0; }
    if (same >= 2 && interactive.length > 1) { trap = true; trapOn = a.desc; break; }
    if (reached.has(a.fx) && a.fx === '0') break; // wrapped around to the first stop
    last = a.fx;
    reached.add(a.fx);
    if (!a.indicator && !noIndicator.includes(a.desc)) noIndicator.push(a.desc);
  }
  const unreachable = interactive.filter((d, i) => !reached.has(String(i)));
  return { focusable: interactive.length, reached: reached.size, tab_presses: steps, unreachable: unreachable.slice(0, 10),
    trap: trap, trap_on: trapOn, no_focus_indicator: noIndicator.slice(0, 10) };
}

function watch(page) {
  const rec = { console: [], page_errors: [], failed_requests: [] };
  page.on('console', (m) => { if (m.type() === 'error') rec.console.push({ type: 'error', text: m.text().slice(0, 300), location: (m.location() || {}).url || '' }); });
  page.on('pageerror', (e) => rec.page_errors.push(String((e && e.message) || e).slice(0, 300)));
  page.on('requestfailed', (r) => rec.failed_requests.push({ url: r.url(), method: r.method(), status: null,
    failure: (r.failure() && r.failure().errorText) || 'failed', type: r.resourceType() }));
  page.on('response', (r) => { if (r.status() >= 400) rec.failed_requests.push({ url: r.url(), method: r.request().method(),
    status: r.status(), failure: null, type: r.request().resourceType() }); });
  return rec;
}

function targetOf(page, s) {
  let loc;
  if (s.role) loc = page.getByRole(s.role, s.name ? { name: s.name } : {});
  else if (s.label) loc = page.getByLabel(s.label);
  else if (s.placeholder) loc = page.getByPlaceholder(s.placeholder);
  else if (s.testid) loc = page.getByTestId(s.testid);
  else if (s.text) loc = page.getByText(s.text);
  else if (s.css) loc = page.locator(s.css);
  else throw new Error('step has no target (role/label/placeholder/testid/text/css)');
  return typeof s.nth === 'number' ? loc.nth(s.nth) : loc;
}

async function doStep(page, s, shotPrefix) {
  switch (s.do) {
    case 'goto': await page.goto(cfg.baseUrl + s.path, { waitUntil: 'load', timeout: cfg.navTimeoutMs }); break;
    case 'click': await targetOf(page, s).click(); break;
    case 'hover': await targetOf(page, s).hover(); break;
    case 'fill': await targetOf(page, s).fill(String(s.value)); break;
    case 'select': await targetOf(page, s).selectOption(String(s.value)); break;
    case 'check': await targetOf(page, s).check(); break;
    case 'uncheck': await targetOf(page, s).uncheck(); break;
    case 'press':
      if (['role', 'label', 'placeholder', 'testid', 'text', 'css'].some((k) => s[k])) await targetOf(page, s).press(s.key);
      else await page.keyboard.press(s.key);
      break;
    case 'expect_visible': await targetOf(page, s).waitFor({ state: 'visible' }); break;
    case 'expect_hidden': await targetOf(page, s).waitFor({ state: 'hidden' }); break;
    case 'expect_text': await page.getByText(s.text).first().waitFor({ state: 'visible' }); break;
    case 'expect_value': {
      const loc = targetOf(page, s);
      await loc.waitFor({ state: 'visible' });
      const v = await loc.inputValue();
      if (v !== String(s.value)) throw new Error('expected value ' + JSON.stringify(String(s.value)) + ' but found ' + JSON.stringify(v));
      break;
    }
    case 'expect_enabled': { const l = targetOf(page, s); await l.waitFor({ state: 'visible' }); if (!(await l.isEnabled())) throw new Error('element is disabled'); break; }
    case 'expect_disabled': { const l = targetOf(page, s); await l.waitFor({ state: 'visible' }); if (await l.isEnabled()) throw new Error('element is enabled'); break; }
    case 'expect_count': {
      const n = await targetOf(page, s).count();
      if (n !== Number(s.value)) throw new Error('expected ' + s.value + ' matching elements but found ' + n);
      break;
    }
    case 'expect_url': await page.waitForURL((u) => u.toString().includes(s.contains), { timeout: cfg.stepTimeoutMs }); break;
    case 'screenshot': await page.screenshot({ path: path.join(out, shotPrefix + '-' + String(s.name).replace(/[^A-Za-z0-9_-]/g, '_') + '.png'), fullPage: true }); break;
    default: throw new Error('unknown step action ' + s.do);
  }
}

async function runSteps(page, steps, shotPrefix) {
  const done = [];
  let ok = true;
  for (let i = 0; i < steps.length; i++) {
    const s = steps[i];
    const t0 = Date.now();
    try {
      await doStep(page, s, shotPrefix);
      done.push({ i: i + 1, do: s.do, ok: true, ms: Date.now() - t0, error: null });
    } catch (e) {
      done.push({ i: i + 1, do: s.do, ok: false, ms: Date.now() - t0, error: String((e && e.message) || e).split('\n')[0].slice(0, 300) });
      ok = false;
      break;
    }
  }
  return { ok: ok, steps: done };
}

(async () => {
  const results = { runner: {}, unavailable: null, viewports: cfg.viewports, screens: [], journeys: [] };
  const pw = loadModule('playwright') || loadModule('@playwright/test') || loadModule('playwright-core');
  if (!pw || !pw.chromium) {
    results.unavailable = 'Playwright is not installed for this repository (add it to the project, then run: npx playwright install chromium)';
    writeResults(results);
    return;
  }
  let browser;
  try {
    browser = await pw.chromium.launch({ headless: true });
  } catch (e) {
    results.unavailable = 'Chromium could not be launched: ' + String((e && e.message) || e).split('\n')[0] + ' (try: npx playwright install chromium)';
    writeResults(results);
    return;
  }
  try {
    const axePath = resolveFrom('axe-core/axe.min.js');
    const axeSource = axePath ? fs.readFileSync(axePath, 'utf8') : null;
    results.runner = { browser: 'chromium ' + browser.version(), a11y: axeSource ? 'axe-core' : 'built-in checks (axe-core is not installed in the repository)' };

    const newContext = (vp) => browser.newContext({ viewport: { width: vp.width, height: vp.height }, isMobile: vp.mobile, hasTouch: vp.mobile,
      deviceScaleFactor: vp.mobile ? 2 : 1, ignoreHTTPSErrors: true, bypassCSP: true });

    for (const vp of cfg.viewports) {
      for (const screen of cfg.screens) {
        const ctx = await newContext(vp);
        ctx.setDefaultTimeout(cfg.stepTimeoutMs);
        const page = await ctx.newPage();
        const rec = watch(page);
        const entry = { viewport: vp.name, id: screen.id, path: screen.path, changed: screen.changed !== false, status: null, load_error: null };
        const shot = vp.name + '-' + screen.id + '.png';
        try {
          const resp = await page.goto(cfg.baseUrl + screen.path, { waitUntil: 'load', timeout: cfg.navTimeoutMs });
          entry.status = resp ? resp.status() : null;
          await page.waitForLoadState('networkidle', { timeout: 5000 }).catch(() => {});
          if (screen.wait_for) await page.locator(screen.wait_for).first().waitFor({ state: 'visible' });
          if (screen.steps && screen.steps.length) {
            const r = await runSteps(page, screen.steps, vp.name + '-' + screen.id);
            if (!r.ok) throw new Error('setup step ' + r.steps[r.steps.length - 1].i + ' failed: ' + r.steps[r.steps.length - 1].error);
          }
          entry.url = page.url();
          await page.screenshot({ path: path.join(out, shot), fullPage: true });
          entry.screenshot = shot;
          entry.overflow = await inPage(page, overflowProbe);
          entry.a11y = await a11yScan(page, axeSource);
          if (vp.name === 'desktop') {
            entry.fingerprint = await inPage(page, fingerprintProbe);
            entry.keyboard = await keyboardWalk(page);
          }
        } catch (e) {
          entry.load_error = String((e && e.message) || e).split('\n')[0].slice(0, 300);
          if (!entry.screenshot) {
            try { await page.screenshot({ path: path.join(out, shot) }); entry.screenshot = shot; } catch (e2) { /* no page to capture */ }
          }
        }
        Object.assign(entry, rec);
        results.screens.push(entry);
        await ctx.close();
      }
      for (const journey of cfg.journeys) {
        const ctx = await newContext(vp);
        ctx.setDefaultTimeout(cfg.stepTimeoutMs);
        const page = await ctx.newPage();
        const rec = watch(page);
        const prefix = 'journey-' + vp.name + '-' + journey.id;
        const r = await runSteps(page, journey.steps, prefix);
        const entry = { viewport: vp.name, id: journey.id, name: journey.name || '', ok: r.ok, steps: r.steps };
        try {
          const file = prefix + (r.ok ? '' : '-failed') + '.png';
          await page.screenshot({ path: path.join(out, file), fullPage: true });
          entry.screenshot = file;
        } catch (e) { /* page may be gone */ }
        Object.assign(entry, rec);
        results.journeys.push(entry);
        await ctx.close();
      }
    }
  } catch (e) {
    results.unavailable = 'the browser runner crashed: ' + String((e && e.message) || e).split('\n')[0];
  } finally {
    try { await browser.close(); } catch (e) { /* already closed */ }
    writeResults(results);
  }
})().catch((e) => {
  writeResults({ runner: {}, unavailable: 'the browser runner crashed: ' + String((e && e.message) || e).split('\n')[0], screens: [], journeys: [] });
});
