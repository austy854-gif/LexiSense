const fs = require('fs');
const { test, expect } = require('@playwright/test');
const { USERS, CONTRACT_TEXT, resetData, signInAs } = require('../fixtures/helpers');

test.beforeEach(async ({ request }) => {
  await resetData(request);
});

test('a user uploads a contract and reads its analysis', async ({ page }) => {
  await signInAs(page, USERS.user);
  await page.goto('/contracts');
  await expect(page.getByTestId('contracts-empty')).toBeVisible();

  await page.getByTestId('upload-contract-btn').click();
  await page.getByTestId('upload-title').fill('Northwind MSA');
  await page.getByTestId('upload-counterparty').fill('Northwind Traders');
  await page.getByTestId('upload-file').setInputFiles({
    name: 'northwind-msa.txt',
    mimeType: 'text/plain',
    buffer: Buffer.from(CONTRACT_TEXT),
  });
  const uploaded = page.waitForResponse(
    (r) => r.url().endsWith('/api/v1/contracts') && r.request().method() === 'POST',
  );
  await page.getByTestId('upload-submit').click();
  expect((await uploaded).status()).toBe(200);

  // The new contract is listed; open it from the toast action.
  await expect(page.getByRole('cell', { name: /Northwind MSA/ }).first()).toBeVisible();
  await page.getByRole('button', { name: 'View contract' }).click();

  const detail = page.getByTestId('contract-detail-page');
  await expect(detail).toBeVisible();
  await expect(detail.getByRole('heading', { name: 'Northwind MSA' })).toBeVisible();
  // The stubbed analysis is rendered: summary, a key term and the top risk.
  await expect(detail.getByText(/Master services agreement between Acme Legal/)).toBeVisible();
  await expect(detail.getByText('Northwind Traders Ltd.')).toBeVisible();
  await detail.getByRole('tab', { name: 'Key Terms' }).click();
  await expect(detail.getByTestId('key-term').first()).toContainText('Payment terms');
  await detail.getByRole('tab', { name: 'Risks' }).click();
  await expect(detail.getByText('Uncapped liability for data breaches')).toBeVisible();

  // Download fetches the stored original as an attachment (S3 presigned URL,
  // stubbed). The link targets a new tab; Chromium reports the download on
  // the opening page.
  const download = page.waitForEvent('download');
  await detail.getByTestId('download-original').click();
  const file = await download;
  expect(file.suggestedFilename()).toMatch(/\.txt$/);
  const bytes = fs.readFileSync(await file.path(), 'utf8');
  expect(bytes).toBe(CONTRACT_TEXT);
});

test('a high-liability clause is flagged as soon as the contract is uploaded', async ({ page }) => {
  await signInAs(page, USERS.user);
  await page.goto('/contracts');
  await page.getByTestId('upload-contract-btn').click();
  await page.getByTestId('upload-title').fill('Risky MSA');
  await page.getByTestId('upload-file').setInputFiles({
    name: 'risky-msa.txt',
    mimeType: 'text/plain',
    buffer: Buffer.from(`${CONTRACT_TEXT} Supplier's liability under this Agreement shall be unlimited.`),
  });
  await page.getByTestId('upload-submit').click();

  // The stubbed AI says "medium"; the clause scan raises it to critical.
  await expect(page.getByText('Contract uploaded. Critical risk: 1 clause to review.')).toBeVisible();
  await page.getByRole('button', { name: 'View contract' }).click();
  await expect(page.getByTestId('contract-risk')).toContainText('Critical risk');
  const flag = page.getByTestId('clause-flag');
  await expect(flag).toHaveCount(1);
  await expect(flag).toContainText('Uncapped liability');
  await expect(flag).toContainText('shall be unlimited');
});

test('an upload over the size limit is refused with a clear message', async ({ page }) => {
  await signInAs(page, USERS.user);
  await page.goto('/contracts');
  await page.getByTestId('upload-contract-btn').click();
  await page.getByTestId('upload-title').fill('Too big');
  await page.getByTestId('upload-file').setInputFiles({
    name: 'big.txt',
    mimeType: 'text/plain',
    buffer: Buffer.alloc(11 * 1024 * 1024, 'a'),
  });
  const refused = page.waitForResponse(
    (r) => r.url().endsWith('/api/v1/contracts') && r.request().method() === 'POST',
  );
  await page.getByTestId('upload-submit').click();
  expect((await refused).status()).toBe(413);
  await expect(page.getByTestId('upload-failed')).toBeVisible();
  await expect(page.getByTestId('upload-failed-detail')).toContainText('maximum upload size is 10 MB');
});
