const { chromium } = require('playwright');
const { default: AxeBuilder } = require('@axe-core/playwright');
const assert = require('node:assert/strict');
(async () => {
    const browser = await chromium.launch({ headless: true });
    try {
        const context = await browser.newContext({ viewport: { width: 1366, height: 768 } });
        const page = await context.newPage();
        const errors = [];
        page.on('pageerror', error => errors.push(error.message));
        await page.goto('http://127.0.0.1:18765/login?next=/connections');
        await page.locator('#username').fill('reader');
        await page.locator('#password').fill('synthetic-password');
        await page.getByRole('button', {name:'Entrar →'}).click();
        await page.waitForURL('**/connections');
        await page.getByRole('button', {name:'IMEEL sintético', exact:true}).click();
        await page.getByRole('button', {name:'Abrir SSH', exact:true}).first().click();
        const dialog = page.getByRole('dialog', {name:/Abrir SSH/});
        await dialog.waitFor();
        assert.equal(await dialog.locator('option').count(), 1);
        assert.equal(await dialog.locator('option').textContent(), 'Windows analyst A');
        for (const width of [1366, 768, 390]) {
            await page.setViewportSize({width, height:768});
            assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
            const result = await new AxeBuilder({page}).include('#launcher-dialog').analyze();
            assert.deepEqual(result.violations.map(v => v.id), []);
        }
        const response = page.waitForResponse(r => r.url().endsWith('/api/launcher/tickets') && r.request().method() === 'POST');
        await dialog.getByRole('button', {name:'Abrir no Launcher'}).click();
        const data = await (await response).json();
        assert.match(data.uri, /^dbatools:\/\/launch\/[A-Za-z0-9_-]{43}$/);
        assert.equal(JSON.stringify(data).includes('synthetic-secret'), false);
        await dialog.waitFor({state:'detached'});
        await page.reload();
        assert.deepEqual(errors, []);
        console.log('PASS: authenticated catalog SSH action, device selection, ticket without credentials, responsive/accessibility dialog, reload');
    } finally { await browser.close(); }
})().catch(error => { console.error(error.message); process.exitCode = 1; });
