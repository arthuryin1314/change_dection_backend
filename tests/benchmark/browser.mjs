import { createRequire } from 'node:module'
import { isAbsolute, resolve } from 'node:path'
import { pathToFileURL } from 'node:url'

export async function loadPlaywright(frontendRoot) {
  const installed = process.env.A1_PLAYWRIGHT
  if (installed !== undefined && !isAbsolute(installed)) {
    throw new Error('A1_PLAYWRIGHT must be the absolute path to the installed Playwright entry file')
  }
  const require = createRequire(resolve(frontendRoot, 'package.json'))
  return import(pathToFileURL(installed ?? require.resolve('playwright')).href)
}

export async function openSession(browser) {
  const context = await browser.newContext({ viewport: { width: 1440, height: 1080 }, serviceWorkers: 'block' })
  return { context, page: await context.newPage() }
}

export async function probeBrowserClock(page, runId) {
  const exchanges = await page.evaluate(async expected => {
    const now = () => performance.timeOrigin + performance.now()
    const samples = []
    for (let round = 0; round < 5; round++) {
      const browserSentEpochMs = now()
      const response = await fetch('/api/__a1/clock', { cache: 'no-store', redirect: 'error' })
      const browserReceivedEpochMs = now()
      const data = await response.json()
      if (!response.ok || data.runId !== expected) throw new Error('Wrong isolated backend')
      samples.push({ browserSentEpochMs, browserReceivedEpochMs, ...data })
    }
    return samples
  }, runId)
  return estimateClock(exchanges)
}

export function estimateClock(exchanges) {
  const elapsed = (start, end) => Math.round((end - start) * 1000) / 1000
  const samples = exchanges.map(sample => {
    if (![sample.browserReceivedEpochMs, sample.browserSentEpochMs, sample.serverReceivedEpochMs,
      sample.serverSentEpochMs].every(Number.isFinite) || sample.browserReceivedEpochMs < sample.browserSentEpochMs ||
      sample.serverSentEpochMs < sample.serverReceivedEpochMs) return { ...sample, invalid: true }
    const lowerOffsetMs = elapsed(sample.browserReceivedEpochMs, sample.serverSentEpochMs)
    const upperOffsetMs = elapsed(sample.browserSentEpochMs, sample.serverReceivedEpochMs)
    return { ...sample, lowerOffsetMs, upperOffsetMs,
      offsetMs: (upperOffsetMs + lowerOffsetMs) / 2,
      uncertaintyMs: (upperOffsetMs - lowerOffsetMs) / 2 }
  })
  const best = samples.filter(sample => Number.isFinite(sample.uncertaintyMs) && sample.uncertaintyMs >= 0)
    .reduce((previous, sample) => previous === null || sample.uncertaintyMs < previous.uncertaintyMs ? sample : previous, null)
  return { samples, best }
}
