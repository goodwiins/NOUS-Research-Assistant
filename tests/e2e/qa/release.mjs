/** Non-mutating release probes. Use the same browser and API origins as the campaign. */
export async function capabilityProbe(session) {
  await session.login();
  const checks = [
    ['/api/v1/backend-capabilities', ['draftClaims', 'draftRelease']],
    ['/api/v1/artifacts/capabilities', ['editing_enabled', 'preview_enabled', 'sharing_enabled']],
  ];
  const evidence = [];
  let lowBudget = false;
  for (const [path, fields] of checks) {
    const { data, status, headers } = await session.request(path, { target: 'backend' });
    // Repeated campaigns can exhaust the shared default API bucket (600
    // calls in five minutes). Reserve room for browser reads and cleanup.
    const remaining = headers?.get('x-ratelimit-remaining');
    if (remaining != null && /^\d+$/.test(remaining) && Number(remaining) < 500) lowBudget = true;
    if (status !== 200 || fields.some((field) => typeof data?.[field] !== 'boolean')) {
      throw new Error(`Missing capability flags from ${path}`);
    }
    evidence.push(Object.fromEntries(fields.map((field) => [field, data[field]])));
  }
  return { assertion: 'The app can distinguish available and disabled capabilities', evidence, lowBudget };
}

export async function responsiveNavigation(session) {
  const page = await session.login();
  const original = page.viewportSize();
  const routes = [
    ['dashboard', page.getByText('Knowledge base metrics and status', { exact: true })],
    ['chat', page.getByRole('textbox', { name: 'Message', exact: true })],
    ['projects', page.getByPlaceholder(/Search projects/i)],
    ['documents', page.getByText('Your knowledge base library', { exact: true })],
    ['search', page.getByText('Search your knowledge base', { exact: true })],
    ['settings', page.getByText('Account overview', { exact: true })],
  ];
  const evidence = [];
  const origins = new Set([session.trustedApiOrigin, session.trustedBaseOrigin]);
  const failures = [];
  let step = 'start';
  const onError = () => failures.push(`${step} page error`);
  const onResponse = (response) => {
    if (response.status() >= 400 && origins.has(new URL(response.url()).origin)) {
      failures.push(`${step} HTTP ${response.status()}`);
    }
  };
  page.on('pageerror', onError);
  page.on('response', onResponse);
  try {
    for (const viewport of [{ width: 1440, height: 900 }, { width: 390, height: 844 }]) {
      await page.setViewportSize(viewport);
      for (const [route, anchor] of routes) {
        step = `${route} at ${viewport.width}px`;
        const response = await session.goto('/' + route);
        if (response?.status() !== 200 || new URL(page.url()).pathname !== '/' + route) {
          throw new Error(`${step} did not open the expected route`);
        }
        await anchor.first().waitFor({ state: 'visible', timeout: 12_000 });
        const fits = await page.evaluate(async (width) => {
          await document.fonts.ready;
          const root = document.documentElement;
          return root.clientWidth === width && root.scrollWidth <= width;
        }, viewport.width);
        if (!fits) throw new Error(`${step} has horizontal overflow or incorrect width`);
        if (route === 'chat') {
          // The textbox mounts disabled while the active workspace loads.
          await page.waitForFunction(() => {
            const field = document.querySelector('[aria-label="Message"]');
            return field && !field.disabled && !field.readOnly;
          }, null, { timeout: 12_000 });
          await page.getByRole('button', { name: 'Send', exact: true }).waitFor({ state: 'visible', timeout: 12_000 });
          await page.getByLabel('Attach file', { exact: true }).waitFor({ state: 'visible', timeout: 12_000 });
          if (!(await anchor.isEditable())) throw new Error(`${step} composer is read-only`);
        }
        evidence.push({ route, width: viewport.width, status: response.status() });
      }
    }
    if (failures.length) throw new Error(failures[0]);
    return { assertion: 'Six protected pages rendered at desktop and mobile widths', evidence };
  } finally {
    page.off('pageerror', onError);
    page.off('response', onResponse);
    if (original) await page.setViewportSize(original);
  }
}
