import { performance } from 'node:perf_hooks'

export function summarizeLoginResources(requests, resources, origin, times) {
  const summarize = (start, ready, includeNavigation = false) => {
    if (!Number.isFinite(start) || !Number.isFinite(ready)) return null
    const api = path => path.startsWith('/api/')
    const window = requests.flatMap(({ url, resourceType, startedEpochMs }) => {
      const target = new URL(url)
      if (target.origin === origin && target.pathname === '/api/__a1/clock') return []
      const loginNavigation = includeNavigation && resourceType === 'document' &&
        target.origin === origin && target.pathname === '/login'
      if ((!loginNavigation && startedEpochMs < start) || startedEpochMs > ready) return []
      return [{ sameOrigin: target.origin === origin, path: target.pathname, resourceType }]
    })
    const sameOrigin = window.filter(request => request.sameOrigin)
    const completed = resources.filter(({ url, startedEpochMs, finishedEpochMs }) => {
      const target = new URL(url)
      return target.origin === origin && target.pathname !== '/api/__a1/clock' &&
        startedEpochMs >= start && finishedEpochMs <= ready
    })
    return {
      requestCount: window.length,
      apiRequestCount: sameOrigin.filter(request => api(request.path)).length,
      codeChunks: [...new Set(sameOrigin.filter(({ path, resourceType }) =>
        !api(path) && (resourceType === 'script' || /\.m?js$/.test(path))).map(request => request.path))].sort(),
      sameOriginTransferBytesByReady: completed.reduce((bytes, resource) => bytes + resource.transferSize, 0),
      sameOriginCompletedByReady: completed.length,
      externalRequestCount: window.length - sameOrigin.length,
    }
  }
  return {
    loginPage: summarize(times.openedEpochMs, times.loginPageReadyEpochMs, true),
    firstScreen: summarize(times.clickedEpochMs, times.readyEpochMs),
  }
}

export async function observeLoginResources(page, origin) {
  const requests = []
  page.on('request', request => requests.push({ request, seenEpochMs: performance.timeOrigin + performance.now() }))
  await page.addInitScript(() => performance.setResourceTimingBufferSize(1000))
  return async sample => {
    const resources = await page.evaluate(() => [
      ...performance.getEntriesByType('navigation'), ...performance.getEntriesByType('resource'),
    ].filter(entry => entry.responseEnd > 0).map(entry => ({
      url: entry.name,
      startedEpochMs: performance.timeOrigin + entry.startTime,
      finishedEpochMs: performance.timeOrigin + entry.responseEnd,
      transferSize: entry.transferSize,
    })))
    return summarizeLoginResources(requests.map(({ request, seenEpochMs }) => {
      const { startTime } = request.timing()
      return { url: request.url(), resourceType: request.resourceType(), startedEpochMs: startTime > 0 ? startTime : seenEpochMs }
    }), resources, origin, {
      openedEpochMs: sample.loginPage.openedEpochMs, loginPageReadyEpochMs: sample.loginPage.readyEpochMs,
      clickedEpochMs: sample.clickedEpochMs, readyEpochMs: sample.readyEpochMs,
    })
  }
}
