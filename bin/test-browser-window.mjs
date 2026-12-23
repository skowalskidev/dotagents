#!/usr/bin/env node
// The existing Playwright SDK owns CDP framing, page lifetime, labels and viewport state.
// Native Target.createTarget supplies the background/new-window options absent from context.newPage().
import {createRequire} from 'node:module';
const o = JSON.parse(process.argv[2]);
const {chromium} = createRequire(import.meta.url)(o.playwright);
const MAX_HOURS = 12;
const say = row => process.stdout.write(JSON.stringify(row) + '\n');
let context;
let closing = false;
const finish = async code => {
  if (closing) return;
  closing = true;
  // Only this exact context is ours. The shared browser and its other windows remain open.
  const stop = setTimeout(() => process.exit(code), 5000);
  await context?.close().catch(() => {});
  clearTimeout(stop);
  process.exit(code);
};
const startup = setTimeout(() => { say({error: 'window startup exceeded 40 seconds'}); finish(1); }, 40000);
const bounded = (work, what) => Promise.race([work, new Promise((_, no) => {
  const timer = setTimeout(() => no(new Error(`${what} timed out`)), 10000);
  timer.unref();
})]);
try {
  const browser = await chromium.connectOverCDP(`http://127.0.0.1:${o.port}`, {timeout: 10000});
  browser.on('disconnected', () => process.exit(0));
  const native = await browser.newBrowserCDPSession();
  const before = new Set((await bounded(native.send('Target.getBrowserContexts'), 'context inventory')).browserContextIds);
  context = await browser.newContext(o.width ?
    {viewport: {width: o.width, height: o.height}, isMobile: true, hasTouch: true} : {viewport: null});
  const ids = (await bounded(native.send('Target.getBrowserContexts'), 'context inventory')).browserContextIds.filter(id => !before.has(id));
  // A concurrent context creation leaves identity ambiguous. Keep every foreign context and fail cleanly.
  if (ids.length !== 1) throw new Error('concurrent context creation; could not prove the owned context id');
  await context.addInitScript(o.js);
  const appeared = context.waitForEvent('page', {timeout: 20000});
  appeared.catch(() => {});
  const {targetId} = await bounded(native.send('Target.createTarget',
    {url: 'about:blank', browserContextId: ids[0], newWindow: true, background: !o.front}), 'window creation');
  const page = await appeared;
  page.on('close', () => finish(0));
  await page.evaluate(o.js);
  await page.goto(o.url, {waitUntil: 'load', timeout: 20000});
  clearTimeout(startup);
  say({id: targetId});
  setTimeout(() => finish(0), MAX_HOURS * 3600000);
  for (const signal of ['SIGINT', 'SIGTERM']) process.on(signal, () => finish(0));
} catch (error) {
  clearTimeout(startup);
  say({error: String(error.message).slice(0, 1000)});
  await finish(1);
}
