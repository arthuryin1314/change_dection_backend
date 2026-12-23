import { performance } from 'node:perf_hooks'
import { setTimeout as delay } from 'node:timers/promises'

const traceHeader = 'x-baseline-request'
const now = () => performance.timeOrigin + performance.now()
const changeSubmission = '/api/change-results'
const uuid = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i

export async function observeRequests(page, origin) {
  let observer = null
  const captured = new Map()

  await page.route(url => url.origin === origin && url.pathname.startsWith('/api/'), async route => {
    const request = route.request()
    const path = new URL(request.url()).pathname
    const active = observer
    if (active === null || !active.matches(path)) return route.continue()

    const attempt = active.attempt
    const primary = active.primary(path, request.method())
    const id = [attempt.runId, attempt.account, attempt.business, attempt.round, attempt.requests.length + 1].join('/')
    const record = { id, method: request.method(), path, primary, observedByDriverEpochMs: now(),
      initiatedEpochMs: null, sentEpochMs: null, headersEpochMs: null, finishedEpochMs: null, status: null }
    if (primary && active.expectedIdentity !== undefined) record.expectedIdentity = String(active.expectedIdentity)
    const historyId = /^\/api\/change-results\/history\/([1-9]\d*)$/.exec(path)?.[1]
    if (historyId !== undefined) record.expectedIdentity = historyId
    if (path === changeSubmission && record.method === 'POST') {
      const submitted = request.postDataJSON().request_id
      record.expectedIdentity = uuid.test(submitted) ? submitted : 'invalid_request_id'
    }
    if (path.startsWith(`${changeSubmission}/`) && uuid.test(path.slice(changeSubmission.length + 1))) {
      record.expectedIdentity = path.slice(changeSubmission.length + 1)
    }
    attempt.requests.push(record)
    const completion = Promise.withResolvers()
    captured.set(request, { record, active, completion })
    const headers = { ...request.headers(), [traceHeader]: id }
    if (!primary || !attempt.injection || attempt.injection === 'missing-capture') return route.continue({ headers })

    const upstream = await route.fetch({ headers, maxRedirects: 0 })
    try {
      record.upstreamStatus = upstream.status()
      if (attempt.injection === 'timeout') {
        await delay(attempt.holdMs)
        return await route.fulfill({ response: upstream })
      }
      if (attempt.injection === 'failed-response') {
        return await route.fulfill({ status: 503, json: { detail: 'A1 controlled browser-side failure' } })
      }
      if (attempt.injection === 'wrong-identity') {
        const body = await upstream.json()
        body.data.result_id = active.wrongIdentity
        return await route.fulfill({ response: upstream, json: body })
      }
    } finally {
      await upstream.dispose()
    }
  })

  page.on('response', response => {
    const item = captured.get(response.request())
    if (item !== undefined) {
      item.record.status = response.status()
      item.record.contentType = response.headers()['content-type']?.split(';')[0] ?? null
    }
  })

  const finish = async (request, failure) => {
    const item = captured.get(request)
    if (item === undefined) return
    const { record, active, completion } = item
    try {
      const timing = request.timing()
      if (timing.startTime > 0) {
        record.initiatedEpochMs = timing.startTime
        if (timing.requestStart >= 0) record.sentEpochMs = timing.startTime + timing.requestStart
        if (timing.responseStart >= 0) record.headersEpochMs = timing.startTime + timing.responseStart
      }
      if (!record.primary || active.attempt.injection !== 'missing-capture') {
        const timingComplete = timing.startTime > 0 && timing.responseEnd >= 0
        record.finishedEpochMs = timingComplete ? timing.startTime + timing.responseEnd : now()
        record.completionClock = timingComplete ? 'chromium_network' : 'driver_event'
      }
      if (failure !== undefined) record.failure = failure
      if (record.status >= 200 && record.status < 300 &&
          (record.expectedIdentity !== undefined || record.path.startsWith(`${changeSubmission}/`)) &&
          record.contentType === 'application/json') {
        const response = await request.response()
        const { data } = await response.json()
        if (data !== null && typeof data === 'object') {
          if (record.path === '/api/users/login') record.returnedIdentity = Number.isSafeInteger(data.userInfo?.id) ? String(data.userInfo.id) : null
          if (record.path.startsWith(`${changeSubmission}/history/`)) {
            record.returnedIdentity = Number.isSafeInteger(data.result_id) ? String(data.result_id) : null
          } else if (record.path.startsWith(changeSubmission)) {
            record.returnedIdentity = typeof data.request_id === 'string' && uuid.test(data.request_id) ? data.request_id : null
            if (Number.isSafeInteger(data.result_id)) record.resultId = data.result_id
          }
        }
      }
      if (record.primary) active.primaryDone.resolve(record)
    } catch (error) {
      record.captureError = error.name
      if (record.primary) active.primaryDone.resolve(record)
    } finally {
      completion.resolve()
      captured.delete(request)
    }
  }
  page.on('requestfinished', request => { void finish(request) })
  page.on('requestfailed', request => { void finish(request, request.failure()?.errorText ?? 'network_failure') })

  return {
    start(attempt, options) {
      if (observer !== null) throw new Error('Only one attempt can run per page')
      observer = { attempt, ...options, primaryDone: Promise.withResolvers() }
      return observer.primaryDone.promise
    },
    async stop() {
      const stopped = observer
      observer = null
      await Promise.all([...captured.values()].filter(item => item.active === stopped).map(item => item.completion.promise))
    },
  }
}
