// Render the infographic before and after an edit, and report layout faults that the edit added.
// node render_infographic.js <playwright module> <before.html> <after.html> <picture folder>
// Exit 0: no new fault. 1: a new fault, listed. 2: it could not be checked.
const path = require('path');
const [playwright, before, after, out] = process.argv.slice(2);

function measure() {
  const W = 3600, H = 3000, boxes = [], off = [], clipped = [];
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  for (let node, id = 0; (node = walker.nextNode()); id++) {
    const text = node.textContent.replace(/\s+/g, ' ').trim();
    const el = node.parentElement, own = getComputedStyle(el);
    if (!text || ['SCRIPT', 'STYLE', 'TITLE', 'DESC'].includes(el.tagName.toUpperCase())) continue;
    if (own.visibility === 'hidden' || own.display === 'none' || +own.opacity === 0) continue;
    const range = document.createRange();
    range.selectNodeContents(node);
    for (const r of range.getClientRects()) {
      if (!r.width || !r.height) continue;
      boxes.push({ id, text, l: r.left, t: r.top, r: r.right, b: r.bottom });
      if (r.left < -1 || r.top < -1 || r.right > W + 1 || r.bottom > H + 1) off.push(text);
      for (let a = el; a && a !== document.documentElement; a = a.parentElement) {
        const s = getComputedStyle(a), c = a.getBoundingClientRect();
        if (s.overflowX === 'visible' && s.overflowY === 'visible') continue;
        if (r.left < c.left - 1 || r.right > c.right + 1 || r.top < c.top - 1 || r.bottom > c.bottom + 1) clipped.push(text);
      }
    }
  }
  const overlapping = [];
  boxes.forEach((x, i) => boxes.slice(i + 1).forEach(y => {
    const w = Math.min(x.r, y.r) - Math.max(x.l, y.l), h = Math.min(x.b, y.b) - Math.max(x.t, y.t);
    if (x.id !== y.id && w > 2 && h > 2) overlapping.push([x.text, y.text].sort().join(' || '));
  }));
  const d = document.documentElement;
  return { size: `${d.scrollWidth}x${d.scrollHeight}`, off, clipped, overlapping };
}

(async () => {
  const browser = await require(path.resolve(playwright)).chromium.launch();
  const page = await browser.newPage({ viewport: { width: 3600, height: 3000 } });
  const seen = {};
  for (const [name, file] of [['before', before], ['after', after]]) {
    await page.goto(`file://${path.resolve(file)}`, { waitUntil: 'networkidle' });
    await page.evaluate(() => document.fonts.ready);
    const loaded = await page.evaluate(() => ['Sora', 'Manrope', 'JetBrains Mono'].filter(
      f => [...document.fonts].some(x => x.family.replace(/["']/g, '') === f && x.status === 'loaded')));
    if (loaded.length !== 3) throw new Error(`fonts loaded: ${loaded.join(', ') || 'none'}`);
    seen[name] = await page.evaluate(measure);
    await page.screenshot({ path: path.join(out, `${name}.png`), fullPage: true });
  }
  await browser.close();
  let bad = seen.after.size !== '3600x3000';
  console.log(`size ${seen.after.size}`);
  for (const fault of ['off', 'clipped', 'overlapping']) {
    const added = [...new Set(seen.after[fault])].filter(x => !seen.before[fault].includes(x));
    console.log(`${fault}: ${seen.after[fault].length} now, ${added.length} new`);
    added.forEach(x => console.log(`  ${x.slice(0, 300)}`));
    bad = bad || added.length > 0;
  }
  process.exit(bad ? 1 : 0);
})().catch(error => { console.log(`not checked: ${error.message}`); process.exit(2); });
