// Run against ticket105_zip_fixture. Set A1_PLAYWRIGHT when Playwright is installed outside the frontend.
import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'
import { createReadStream, existsSync, readFileSync, renameSync, rmSync, statSync, writeFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { resolve } from 'node:path'
import { pathToFileURL } from 'node:url'
import { loadPlaywright, openSession, probeBrowserClock } from '../benchmark/browser.mjs'
import { measuredClick, paintedEpoch } from '../benchmark/business/page_timing.mjs'
import { fillLogin } from '../benchmark/business/pages.mjs'

const [directory, dist = '../change_detection/dist'] = process.argv.slice(2)
assert.ok(directory, 'Supply the isolated fixture directory')
const run = resolve(directory)
const read = name => JSON.parse(readFileSync(resolve(run, name + '.json'), 'utf8'))
const { apiOrigin, accounts: [owner, ...readers], runId } = read('fixture')
assert.equal(runId, read('state').runId)
assert.match(apiOrigin, /^http:\/\/127\.0\.0\.1:\d+$/)
assert.equal((await (await fetch(apiOrigin + '/api/__a1/clock')).json()).runId, runId)
assert.equal(new Set([owner, ...readers].map(account => account.id)).size, 3)
const frontend = resolve('../change_detection')
const require = createRequire(resolve(frontend, 'package.json'))
const { loadConfigFromFile, preview } = await import(pathToFileURL(require.resolve('vite')).href)
const { chromium } = await loadPlaywright(frontend)
const zipApi = '/api/exports/change-zip'
const historyApi = '/api/identification-results/history'
const historyPath = '/changeDetection/identification-history'
const listing = '.history-list-panel'
const button = (page, name) => page.getByRole('button', { name, exact: typeof name === 'string' })
const readyButton = page => button(page.locator('.change-zip'), '下载 ZIP')
const buildButton = page => button(page.locator('.change-zip'), /打包 ZIP|下载全部 ZIP|重新打包/)
const pause = ms => new Promise(resolve => setTimeout(resolve, ms))
const now = () => performance.timeOrigin + performance.now()
const report = { runId, samples: [], actions: [], downloads: [], queryLoad: [], postCount: 0 }
const save = () => writeFileSync(resolve(run, 'browser.json'), JSON.stringify(report, null, 2) + '\n')
const mark = name => writeFileSync(resolve(run, name), '')
const remove = name => rmSync(resolve(run, name), { force: true })
const elapsed = (start, end = now()) => Math.round((end - start) * 1000) / 1000
const action = (step, data) => {
  report.actions.push({ step, ...data })
  save()
  console.log(step, JSON.stringify(data))
}
const safeError = message => message.split('\n')[0].replace(/\/download\/file\/[\w-]+/g, '/download/file/[redacted]')

async function waitFile(name) {
  const timeout = Date.now() + 10_000
  while (!existsSync(resolve(run, name)) && Date.now() < timeout) await pause(25)
  assert.ok(existsSync(resolve(run, name)), name)
}

async function control(action, id) {
  remove('response.json')
  writeFileSync(resolve(run, 'command.pending'), JSON.stringify({ action, id }))
  renameSync(resolve(run, 'command.pending'), resolve(run, 'command.json'))
  await waitFile('response.json')
  return read('response')
}

// Preview serves the built frontend. Reuse the dev-proxy route order, timeouts and agents
// from Vite, with only its upstream replaced by the verified disposable server.
const configured = await loadConfigFromFile({ command: 'serve', mode: 'production' },
  resolve(frontend, 'vite.config.ts'), frontend, 'error')
const proxy = Object.fromEntries(Object.entries(configured.config.server.proxy).map(([key, config]) =>
  [key, { ...config, target: apiOrigin }]))
const proxyMatch = url => Object.keys(proxy).find(key => key.startsWith('^')
  ? new RegExp(key).test(url) : url.startsWith(key))
const configuredZip = proxyMatch(zipApi + '?result_id=1')
const configuredGrant = proxyMatch(zipApi + '/1/download')
const configuredFile = proxyMatch(zipApi + '/1/download/file/example')
assert.equal(configuredZip, configuredGrant)
assert.equal(configuredGrant, configuredFile)
assert.equal(proxy[configuredFile].proxyTimeout, 1_800_000)
assert.equal(proxy[configuredFile].timeout, 1_800_000)
report.proxy = {
  match: configuredFile, timeoutMs: proxy[configuredFile].timeout,
  proxyTimeoutMs: proxy[configuredFile].proxyTimeout,
  ordinaryProxyTimeoutMs: proxy['/api'].proxyTimeout,
}
let cutConnection = false
let streamStarted
proxy[configuredFile].configure = upstream => {
  upstream.on('proxyRes', (response, request, downstream) => {
    if (!request.url.includes('/download/file/') || response.statusCode !== 200) return
    streamStarted?.()
    if (!cutConnection) return
    cutConnection = false
    response.once('data', bytes => {
      report.cutReceivedBytes = bytes.length
      setTimeout(() => {
        downstream.destroy()
        response.destroy()
      }, 100)
    })
  })
}
const server = await preview({
  root: frontend, configFile: false, build: { outDir: resolve(dist) },
  preview: { host: '127.0.0.1', port: 0, open: false, proxy }, logLevel: 'error',
})
const origin = 'http://127.0.0.1:' + server.httpServer.address().port
const { port } = server.httpServer.address()
assert.ok(port > 1023)
const visit = (page, path) => page.goto(origin + path, { waitUntil: 'domcontentloaded' })
const browser = await chromium.launch({
  channel: 'chrome', headless: true,
  args: ['--disable-background-timer-throttling', '--disable-renderer-backgrounding'],
})

async function login(account) {
  const { context, page } = await openSession(browser)
  page.setDefaultTimeout(10_000)
  await context.route('https://t0.tianditu.gov.cn/**', route => route.abort())
  let authorization
  context.on('request', request => {
    const url = new URL(request.url())
    if (url.origin !== origin) return
    authorization = request.headers().authorization ?? authorization
    if (account === owner && url.pathname === zipApi && request.method() === 'POST') report.postCount++
  })
  await visit(page, '/login')
  await fillLogin(page, account)
  await button(page, '登录').click()
  await page.waitForURL('**/database')
  await button(page, '上传影像').waitFor()
  assert.ok(authorization, 'Browser did not establish an authenticated session')
  const api = (path, data) => data === undefined
    ? page.request.get(origin + path, { headers: { authorization } })
    : page.request.post(origin + path, { headers: { authorization }, data })
  return { context, page, api, account }
}

async function measurePage(reader, phase, next) {
  const { page, account } = reader
  const sample = { group: account.alias, phase, page: next }
  report.samples.push(sample)
  const expected = Array.from({ length: 20 }, (_, i) =>
    account.alias + '-' + String(99 - (next - 1) * 20 - i).padStart(3, '0'))
  try {
    const previous = await page.locator(listing + ' .result-card strong').first().innerText()
    assert.notEqual(previous, expected[0])
    const received = page.waitForResponse(response => {
      const url = new URL(response.url())
      return url.origin === origin && url.pathname === historyApi && url.searchParams.get('page') === String(next)
        && url.searchParams.get('page_size') === '20'
    })
    const selector = page.locator(listing + (next === 2 ? ' .btn-next' : ' .btn-prev'))
    const [response, clicked] = await Promise.all([received, measuredClick(selector, page)])
    sample.clicked = clicked
    sample.httpStatus = response.status()
    assert.equal(sample.httpStatus, 200)
    const body = await response.json()
    assert.equal(body.data.total, 100)
    assert.deepEqual(body.data.items.map(row => row.source.image.name), expected)
    const mixed = account.alias === 'mixed-versions'
    const versions = new Set(body.data.items.map(row => row.model.version)).size
    const available = body.data.items.filter(row => row.model_available).length
    assert.equal(versions, mixed ? 5 : 1)
    assert.equal(available, mixed ? 4 : 20)
    sample.versions = versions
    sample.modelAvailableRows = available
    await page.waitForFunction(({ selector, expected }) => {
      const panel = document.querySelector(selector)
      const cards = Array.from(panel.querySelectorAll('.result-card'))
      return cards.length === expected.length
        && cards.every((card, i) => card.querySelector('strong').textContent === expected[i])
        && cards.some(card => {
          const rectangle = card.getBoundingClientRect()
          return rectangle.height > 0 && rectangle.top < innerHeight && rectangle.bottom > 0
        })
        && panel.querySelector('.deletion-toolbar input:not(:disabled)')
        && !panel.querySelector('.el-loading-mask:not([style*="display: none"])')
    }, { selector: listing, expected })
    sample.ready = await paintedEpoch(page)
    sample.ms = elapsed(sample.clicked, sample.ready)
    sample.first = expected[0]
  } catch (error) {
    sample.failure = safeError(error.message)
    throw error
  }
}

async function sampleHistory(reader, phase, operation) {
  const { page } = reader
  await page.bringToFront()
  await visit(page, historyPath)
  await page.locator(listing + ' .result-card').first().waitFor()
  await page.locator(listing + ' .deletion-toolbar input').waitFor()
  let sampled = false
  const count = phase === 'packing' ? 14 : 24
  const collect = async () => {
    try {
      for (let index = 0; index < count; index++) {
        await measurePage(reader, phase, index % 2 === 0 ? 2 : 1)
      }
    } finally {
      sampled = true
    }
  }
  const [load, samples] = await Promise.allSettled([operation?.(() => sampled), collect()])
  if (samples.status === 'rejected') throw samples.reason
  if (load.status === 'rejected') throw load.reason
  save()
  return load.value
}

async function sampleDownloads(reader, actorPage) {
  const { page } = reader
  await page.bringToFront()
  await visit(page, historyPath)
  await page.locator(listing + ' .deletion-toolbar input').waitFor()
  for (let index = 0; index < 24; index++) {
    const transfer = new Promise(resolve => { streamStarted = resolve })
    const file = download(actorPage, index === 0 ? reader.account.alias + '-current.zip' : null)
    try {
      const result = await Promise.race([transfer.then(() => 'started'), file.then(() => 'ended')])
      assert.equal(result, 'started')
      await measurePage(reader, 'downloading', index % 2 === 0 ? 2 : 1)
    } finally {
      streamStarted = undefined
      await file
    }
  }
  save()
}

async function download(page, name, { timeout = 20_000, fail = false, cancel = false } = {}) {
  const [{ file, started }, clickAt] = await Promise.all([
    page.waitForEvent('download', { timeout }).then(file => ({ file, started: now() })),
    measuredClick(readyButton(page), page),
  ])
  if (cancel) {
    await waitFile('midstream-held')
    await file.cancel()
    mark('release-midstream')
  }
  const error = await file.failure()
  if (fail && !cancel) mark('release-midstream')
  const done = now()
  const item = { file: name, clickToStartMs: elapsed(clickAt, started), startToCompleteMs: elapsed(started, done) }
  if (fail) {
    assert.ok(error, 'Interrupted download unexpectedly succeeded')
    item.failed = error
  } else {
    assert.equal(error, null)
    if (name) {
      const path = resolve(run, name)
      await file.saveAs(path)
      const hash = createHash('sha256')
      for await (const bytes of createReadStream(path)) hash.update(bytes)
      item.bytes = statSync(path).size
      item.sha256 = hash.digest('hex')
    }
  }
  if (!fail) await file.delete()
  if (name || fail) report.downloads.push(item)
  return item
}

async function startZip(page) {
  const [response, clicked] = await Promise.all([
    page.waitForResponse(response => new URL(response.url()).pathname === zipApi && response.request().method() === 'POST'),
    measuredClick(buildButton(page), page),
  ])
  const { data } = await response.json()
  assert.equal(response.status(), 202)
  return { data, clicked, receiptMs: elapsed(clicked) }
}

async function queryZip(actor) {
  const response = await actor.api(zipApi + '?result_id=' + owner.historyResultId)
  assert.equal(response.status(), 200)
  return (await response.json()).data
}

async function actorQueries(actor, sampled) {
  while (!sampled()) {
    const start = now()
    const response = await actor.api('/api/images?page=1&page_size=20')
    const body = await response.json()
    report.queryLoad.push({ start, end: now(), status: response.status() })
    assert.equal(response.status(), 200)
    assert.ok(body.data !== null)
  }
}

function summarize() {
  const events = readFileSync(resolve(run, 'server.jsonl'), 'utf8').trim().split('\n')
    .filter(Boolean).map(line => JSON.parse(line))
  const windows = { packing: [], downloading: [], 'ordinary-query': report.queryLoad }
  const unfinished = new Map()
  for (const event of events) {
    if (event.held || event.serverEpochMs > report.performanceEnded + report.clock.offsetMs) continue
    if (!['prepare_started', 'prepare_finished', 'download_started', 'download_finished'].includes(event.event)) continue
    const kind = event.event.startsWith('prepare_') ? 'packing' : 'downloading'
    const key = kind + event.exportId
    if (event.event.endsWith('_started')) unfinished.set(key, event.serverEpochMs)
    if (event.event.endsWith('_finished') && unfinished.has(key)) {
      windows[kind].push({ exportId: event.exportId, start: unfinished.get(key), end: event.serverEpochMs,
        ...(event.bytes === undefined ? {} : { bytes: event.bytes }) })
      unfinished.delete(key)
    }
  }
  const result = {}
  for (const { alias } of readers) {
    const rows = {}
    for (const phase of ['idle', 'packing', 'downloading', 'ordinary-query']) {
      const tested = report.samples.filter(sample => sample.group === alias && sample.phase === phase)
      for (const sample of tested) {
        const offset = phase === 'ordinary-query' ? 0 : report.clock.offsetMs
        const uncertainty = phase === 'ordinary-query' ? 0 : report.clock.uncertaintyMs
        const clicked = sample.clicked + offset
        const ready = sample.ready + offset
        sample.overlap = phase === 'idle' ? 'idle' : windows[phase].some(({ start, end }) =>
          clicked - uncertainty >= start && ready + uncertainty <= end) ? 'full'
          : windows[phase].some(({ start, end }) => clicked + uncertainty < end && ready - uncertainty > start) ? 'partial' : 'none'
      }
      const times = tested.filter(sample => sample.overlap !== 'none' && !sample.failure).map(sample => sample.ms).sort((a, b) => a - b)
      const allSuccessful = tested.filter(sample => !sample.failure).map(sample => sample.ms)
      const p95 = times.length ? times[Math.ceil(times.length * .95) - 1] : null
      rows[phase] = { attempts: tested.length, overlapping: times.length,
        fullyOverlapping: tested.filter(sample => sample.overlap === 'full').length,
        p95, max: allSuccessful.length ? Math.max(...allSuccessful) : null,
        deltaP95: p95 === null || rows.idle?.p95 == null ? null : elapsed(rows.idle.p95, p95),
        missing: tested.filter(sample => sample.overlap === 'none' || sample.failure).length,
        failures: tested.filter(sample => sample.failure).length }
    }
    result[alias] = rows
  }
  report.activity = windows
  report.summary = result
}

try {
  const actor = await login(owner)
  report.chrome = browser.version()
  report.clock = (await probeBrowserClock(actor.page, runId)).best
  report.sample = read('zip-sample')
  const current = '/changeDetection/change?task=' + owner.classificationTaskId
  const history = '/changeDetection/change-history?mode=classification&resultId=' + owner.historyResultId
  const actorPage = actor.page
  await visit(actorPage, current)
  await buildButton(actorPage).waitFor()
  let last
  for (const account of readers) {
    const reader = await login(account)
    try {
      await sampleHistory(reader, 'idle')
      if (last) {
        await control('expire', last.id)
        await actorPage.reload()
        await buildButton(actorPage).waitFor()
      }
      last = await sampleHistory(reader, 'packing', async () => {
        const packed = await startZip(actorPage)
        await readyButton(actorPage).waitFor({ timeout: 35_000 })
        action('当前结果受理与可下载', { group: reader.account.alias, id: packed.data.id,
          receiptMs: packed.receiptMs, clickToReadyMs: elapsed(packed.clicked) })
        return packed.data
      })
      await sampleDownloads(reader, actorPage)
      await sampleHistory(reader, 'ordinary-query', sampled => actorQueries(actor, sampled))
    } finally {
      await reader.context.close()
    }
  }
  report.performanceEnded = now()
  summarize()
  save()
  mark('performance-finished')
  if (process.env.D06_BROWSER_PERF_ONLY === '1') {
    report.performanceOnly = true
  } else {
    const initial = await queryZip(actor)
    await actorPage.bringToFront()
    await visit(actorPage, history)
    const fromHistory = await download(actorPage, 'history.zip')
    assert.equal(fromHistory.sha256, report.downloads.find(item => item.file === 'mixed-versions-current.zip').sha256)
    assert.deepEqual(await queryZip(actor), initial)
    const generated = await control('inspect', initial.id)
    const retentionMs = Date.parse(generated.expires) - Date.parse(generated.updated)
    assert.ok(Math.abs(retentionMs - 86_400_000) < 5_000)
    const outsider = await login(readers[0])
    const refused = []
    for (const [path, data] of [
      [zipApi + '?result_id=' + owner.historyResultId], [zipApi + '/' + initial.id],
      [zipApi, { result_id: String(owner.historyResultId) }], [zipApi + '/' + initial.id + '/download', {}],
    ]) refused.push((await outsider.api(path, data)).status())
    await outsider.context.close()
    await actorPage.bringToFront()
    assert.deepEqual(refused, [404, 404, 404, 404])
    action('历史取回同包，跨账号拒绝，下载不续期', { retentionMs, refused, id: initial.id })

    await control('expire', initial.id)
    const expiredAuthorization = (await actor.api(zipApi + '/' + initial.id + '/download', {})).status()
    assert.equal(expiredAuthorization, 410)
    action('模拟超过有效期后原包拒绝取件', { id: initial.id, httpStatus: expiredAuthorization })
    await actorPage.reload()
    await buildButton(actorPage).waitFor()
    const postBefore = report.postCount
    const pagePolls = []
    actorPage.on('response', async response => {
      const url = new URL(response.url())
      if (url.pathname !== zipApi || url.searchParams.get('result_id') !== String(owner.historyResultId)
          || response.request().method() !== 'GET') return
      const received = now()
      try {
        const { data } = await response.json()
        pagePolls.push({ received, httpStatus: response.status(), id: data?.id, status: data?.status, progress: data?.progress })
      } catch (error) {
        pagePolls.push({ received, failure: safeError(error.message) })
      }
    })
    mark('hold-prepare')
    const packed = await startZip(actorPage)
    await waitFile('preparation-held')
    await actorPage.locator('.change-zip').getByText(/99%/).waitFor()
    await actorPage.reload()
    await actorPage.locator('.change-zip').getByText(/99%/).waitFor()
    const statuses = []
    for (let i = 0; i < 7; i++) {
      const item = await queryZip(actor)
      assert.equal(item.id, packed.data.id)
      assert.equal(item.status, 'running')
      assert.equal(item.progress, 99)
      statuses.push({ elapsedMs: elapsed(packed.clicked), status: item.status, progress: item.progress })
      if (i < 6) await pause(10_250)
    }
    assert.equal(report.postCount - postBefore, 1)
    assert.equal((await control('inspect', packed.data.id)).count, generated.count + 1)
    await actorPage.locator('.change-zip').getByText(/99%/).waitFor()
    const pollDeadline = now() + 8_000
    while (!pagePolls.some(poll => poll.id === packed.data.id && poll.status === 'running'
        && elapsed(packed.clicked, poll.received) > 60_000) && now() < pollDeadline) await pause(100)
    mark('release-prepare')
    remove('hold-prepare')
    await readyButton(actorPage).waitFor({ timeout: 20_000 })
    const matchingPolls = pagePolls.filter(poll => poll.id === packed.data.id)
    assert.ok(matchingPolls.some(poll => poll.status === 'running' && poll.progress === 99))
    assert.ok(matchingPolls.some(poll => poll.status === 'running' && elapsed(packed.clicked, poll.received) > 60_000))
    assert.ok(matchingPolls.some(poll => poll.status === 'ready'))
    action('历史主动重打并在受控长等待中持续查同一项', {
      id: packed.data.id, receiptMs: packed.receiptMs, clickToReadyMs: elapsed(packed.clicked), statuses, posts: 1,
      pagePolls: matchingPolls.map(({ received, ...poll }) => ({ elapsedMs: elapsed(packed.clicked, received), ...poll })),
    })

    for (const outcome of ['cancel', 'disconnect']) {
      remove('midstream-held')
      remove('release-midstream')
      mark('hold-midstream')
      cutConnection = outcome === 'disconnect'
      const interrupted = await download(actorPage, outcome, { fail: true, cancel: outcome === 'cancel' })
      const firstChunk = readFileSync(resolve(run, 'server.jsonl'), 'utf8').trim().split('\n')
        .map(line => JSON.parse(line)).filter(event => event.event === 'download_first_chunk').at(-1)
      assert.ok(firstChunk.bytes > 0)
      if (outcome === 'disconnect') assert.ok(report.cutReceivedBytes > 0)
      remove('hold-midstream')
      const timeLimit = Date.now() + 5_000
      while ((await control('inspect', packed.data.id)).activeDownload && Date.now() < timeLimit) await pause(50)
      assert.equal((await control('inspect', packed.data.id)).activeDownload, false)
      const retried = await download(actorPage, 'retry-' + outcome + '.zip')
      assert.equal(retried.sha256, fromHistory.sha256)
      assert.equal((await queryZip(actor)).id, packed.data.id)
      assert.equal(report.postCount - postBefore, 1)
      action('传输后' + outcome + '再取同包', { id: packed.data.id, firstChunkBytes: firstChunk.bytes, interrupted })
    }

    mark('hold-download')
    const releaseDownload = async () => {
      await waitFile('download-held')
      await pause(61_000)
      mark('release-download')
    }
    const [delayed] = await Promise.all([
      download(actorPage, 'slow-proxy.zip', { timeout: 90_000 }), releaseDownload(),
    ])
    assert.ok(delayed.clickToStartMs > 60_000)
    assert.equal(delayed.sha256, fromHistory.sha256)
    action('代理前的源端受控静默超过 60 秒后仍可下载', delayed)
    report.completed = true
  }
} catch (error) {
  report.error = safeError(error.message)
  throw error
} finally {
  for (const point of ['prepare', 'download', 'midstream']) mark('release-' + point)
  if (report.clock) {
    report.performanceEnded ??= now()
    summarize()
  }
  save()
  await browser.close()
  await server.close()
}
