import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'
import { access, readFile, writeFile } from 'node:fs/promises'
import { Agent } from 'node:http'
import { createRequire } from 'node:module'
import { dirname, join, resolve } from 'node:path'
import { setTimeout as delay } from 'node:timers/promises'
import { pathToFileURL } from 'node:url'
import { parseArgs } from 'node:util'

import { estimateClock, loadPlaywright } from './browser.mjs'
import { chooseChangeInputs, fillLogin } from './business/pages.mjs'
import { armClick } from './calibration/click.mjs'
import { calibrationCriteria as criteria } from './calibration/criteria.mjs'
import { memoryReserveBytes, startResourceSampler, summarizeResources } from './measurement_resources.mjs'
import { summarizeAdmission } from './task_admission_report.mjs'

const now = () => performance.timeOrigin + performance.now()
const button = (page, name) => page.getByRole('button', { name, exact: true })
const taskLink = '.task-admission-notice a[href*="/tasks?task="]'
const workflows = {
  identification: {
    page: '/changeDetection/identification', post: '/api/identification-results', kind: 'identification',
    menu: '地物识别', progress: '.control-panel [role=status]', button: '地物识别',
  },
  classification: {
    page: '/changeDetection/change', post: '/api/change-results', kind: 'classification_change',
    menu: '地物分类对比',
    progress: '[aria-label="变化分析进度"] [role=status], [aria-label="变化分析进度"] .period-progress-list',
    button: '开始检测',
  },
  binary: {
    page: '/changeDetection/binary-change', post: '/api/binary-change-tasks', kind: 'binary_change',
    menu: '二值变化检测', progress: '[aria-label="检测进度"] [role=status]', button: '开始检测',
  },
}

async function clockProbe(ping) {
  const exchanges = []
  for (let index = 0; index < 3; index += 1) {
    const browserSentEpochMs = now()
    const reply = await ping()
    exchanges.push({ browserSentEpochMs, browserReceivedEpochMs: now(), ...reply })
  }
  const clock = estimateClock(exchanges).best
  assert.ok(clock && clock.uncertaintyMs <= criteria.maxClockUncertaintyMs, 'Clock uncertainty exceeds #58 limit')
  return clock
}

// Runs in each real application page. Observe its XHR and DOM. The only extra request in the measured window
// is a fresh, authenticated task-center detail lookup, dispatched as soon as the first receipt supplies an ID.
function observeSubmission({ workflow, expected, trace, token, taskLink }) {
  const epoch = () => performance.timeOrigin + performance.now()
  const state = { posts: [], states: [] }
  window.ticket104 = state
  const submit = '[data-ticket104-submit]'
  document.querySelector(submit).addEventListener('click', () => {
    state.clickEpochMs = epoch()
    const observer = new MutationObserver(sample)
    observer.observe(document.body, { subtree: true, childList: true, characterData: true,
      attributes: true, attributeFilter: ['hidden', 'style', 'class', 'aria-busy'] })
  }, { capture: true, once: true })

  const originalOpen = XMLHttpRequest.prototype.open
  const originalSend = XMLHttpRequest.prototype.send
  const tracked = new WeakSet()
  XMLHttpRequest.prototype.open = function (method, url, ...rest) {
    if (method.toUpperCase() === 'POST' && new URL(url, location.origin).pathname === workflow.post) tracked.add(this)
    return originalOpen.call(this, method, url, ...rest)
  }
  XMLHttpRequest.prototype.send = function (body) {
    if (!tracked.has(this)) return originalSend.call(this, body)
    tracked.delete(this)
    const payload = JSON.parse(body)
    const post = { requestId: payload.request_id, startedEpochMs: epoch(), payload,
      trace: `${trace}/${state.posts.length + 1}` }
    state.posts.push(post)
    this.setRequestHeader('x-baseline-request', post.trace)
    this.addEventListener('readystatechange', () => {
      if (this.readyState === XMLHttpRequest.HEADERS_RECEIVED) post.headersEpochMs = epoch()
    })
    for (const event of ['abort', 'error', 'timeout']) {
      this.addEventListener(event, () => { post.networkFailure = event }, { once: true })
    }
    this.addEventListener('loadend', () => {
      post.completedEpochMs = epoch()
      post.httpStatus = this.status
      let envelope
      try { envelope = JSON.parse(this.responseText) } catch { return }
      post.message = envelope.message
      const data = envelope.data
      if (!data) return
      post.taskId = workflow.kind === 'binary_change' ? data.personal_task_id : data.task_id
      post.businessId = data.result_id ?? (workflow.kind === 'binary_change' ? data.task_id : data.request_id)
      post.status = data.task_status ?? data.status
      post.phase = data.phase ?? data.execution_stage
      post.disposition = data.disposition ?? data.submission_disposition
      const binary = workflow.kind === 'binary_change'
      const selectedVersion = binary ? payload.selected_version_id : payload.selected_model_version_id
      const sameImages = workflow.kind === 'identification'
        ? payload.image_id === expected.before && payload.image_content_version === expected.beforeVersion
        : payload.before_image_id === expected.before && payload.after_image_id === expected.after
          && (binary ? payload.before_content_version : payload.before_image_content_version) === expected.beforeVersion
          && (binary ? payload.after_content_version : payload.after_image_content_version) === expected.afterVersion
      post.valid = this.status === 202 && Number.isSafeInteger(post.taskId) && post.taskId > 0 && data.request_id === post.requestId
        && sameImages && payload.model_id === expected.model && selectedVersion === expected.versionId
        && !['MERGED', 'REUSED', 'CACHED', 'REPLAYED'].includes(post.disposition)
        && ['QUEUED', 'RUNNING', 'PROCESSING'].includes(post.status)
      if (state.posts[0] === post && post.valid) {
        sample()
        void lookup(post)
      }
    }, { once: true })
    return originalSend.call(this, body)
  }

  async function lookup(post) {
    const read = { startedEpochMs: epoch(), trace: `${trace}/owner` }
    state.lookup = read
    try {
      const response = await fetch(`/api/tasks/${post.taskId}`, { cache: 'no-store', redirect: 'error',
        signal: AbortSignal.timeout(15000), headers: { Authorization: `Bearer ${token}`, 'x-baseline-request': read.trace } })
      read.headersEpochMs = epoch()
      read.httpStatus = response.status
      const { data } = await response.json()
      read.completedEpochMs = epoch()
      if (!data) return
      read.taskId = data.id
      read.status = data.status
      read.phase = data.phase
      read.requestId = data.target?.request_id
      read.businessId = data.target?.id
      const matchesBusinessId = workflow.kind === 'classification_change'
        ? read.businessId === post.requestId && data.target.result_id === String(post.businessId)
        : read.requestId === post.requestId
      read.valid = response.ok && data.id === post.taskId && data.kind === workflow.kind
        && matchesBusinessId && data.current_attempt_no === 1
    } catch (error) {
      read.error = error.name
    }
  }

  let last = ''
  let pendingFrame = false
  const readProgress = () => Array.from(document.querySelectorAll(workflow.progress))
    .filter(item => item.checkVisibility()).map(item => item.innerText.trim()).filter(Boolean).join(' / ')
  function visibleTaskId() {
    const link = document.querySelector(taskLink)
    return link?.checkVisibility() ? Number(new URL(link.href).searchParams.get('task')) : null
  }
  function sample() {
    if (state.clickEpochMs === undefined) return
    const value = readProgress()
    if (value && last !== value) {
      state.states.push({ at: epoch(), text: value })
      last = value
    }
    const post = state.posts[0]
    if (!post?.valid || !value || state.display || pendingFrame) return
    if (!/正在排队|排队第|任务会继续等待|正在准备识别任务|正在准备分类|正在识别|正在检测|正在分类|正在处理|正在计算变化矩阵|正在生成结果文件|变化分析正在后台处理/.test(value)
      || /正在提交|正在确认|无法|暂时查不到|失败|未完成|正在核对原提交|等待确认|正在停止|已取消/.test(value)) return
    const linkId = visibleTaskId()
    if (linkId !== post.taskId) return
    pendingFrame = true
    requestAnimationFrame(() => requestAnimationFrame(() => {
      pendingFrame = false
      if (readProgress() === value && visibleTaskId() === linkId) {
        state.display = { at: epoch(), text: value, taskId: post.taskId, linkId }
      } else {
        sample()
      }
    }))
  }
}

async function prepare(browser, origin, account, row, runId) {
  const context = await browser.newContext({ viewport: { width: 1100, height: 760 },
    deviceScaleFactor: 0.5, serviceWorkers: 'block' })
  const page = await context.newPage()
  page.once('crash', () => { row.crashed = true })
  page.setDefaultTimeout(15000)
  const problems = []
  function recordProblem(request, error) {
    const url = new URL(request.url())
    if (url.origin === origin && url.pathname.startsWith('/api/') && problems.length < 12) {
      problems.push({ path: url.pathname, error })
    }
  }
  const failed = request => recordProblem(request, request.failure()?.errorText)
  const rejected = response => {
    if (response.status() >= 400) recordProblem(response.request(), response.status())
  }
  page.on('requestfailed', failed)
  page.on('response', rejected)
  try {
    row.stage = 'login'
    await page.goto(`${origin}/login`, { waitUntil: 'domcontentloaded' })
    await fillLogin(page, account)
    const [response] = await Promise.all([
      page.waitForResponse(item => item.url() === `${origin}/api/users/login`), button(page, '登录').click(),
    ])
    const { data } = await response.json()
    assert.ok(response.ok() && data?.userInfo.id === account.id, 'Wrong login identity')
    await page.waitForURL(`${origin}/database`)
    await page.getByRole('cell', { name: account.ownerImageName, exact: true }).waitFor()

    row.stage = 'selection'
    const workflow = workflows[account.kind]
    const catalog = page.waitForResponse(response => new URL(response.url()).pathname === '/api/models/list'
      && response.request().method() === 'GET')
    void catalog.catch(() => null)
    const sidebar = page.locator('.layout-menu')
    await sidebar.getByText('遥感影像分析模块', { exact: true }).click()
    if (account.kind !== 'identification') {
      await sidebar.getByText('变化检测', { exact: true }).click()
    }
    await sidebar.getByRole('menuitem', { name: workflow.menu, exact: true }).click()
    await page.waitForURL(origin + workflow.page)
    assert.ok((await catalog).ok(), 'Production model catalog could not load')
    const modelOption = () => page.getByRole('option').filter({ hasText: account.modelLabel })
    if (account.kind === 'classification') {
      await chooseChangeInputs(page, account)
    } else if (account.kind === 'identification') {
      const images = page.locator('.control-panel .select-list .el-select').nth(0)
      await images.locator('input:not(:disabled)').waitFor({ state: 'attached' })
      await images.click()
      await page.getByRole('option', { name: account.beforeImageName, exact: true }).click()
      await page.locator('.control-panel .select-list .el-select').nth(1).click()
      await modelOption().click()
    } else {
      await page.locator('.task-controls .model-control .el-select').click()
      await modelOption().click()
      for (const [period, name] of [['前期影像', account.beforeImageName], ['后期影像', account.afterImageName]]) {
        const panel = page.locator('.image-panel').filter({ has: page.getByText(period, { exact: true }) })
        await panel.getByRole('cell', { name, exact: true }).click()
      }
    }
    const submit = button(page, workflow.button)
    await submit.click({ trial: true })
    await submit.evaluate(node => node.setAttribute('data-ticket104-submit', ''))
    const memory = await context.newCDPSession(page)
    try {
      await memory.send('HeapProfiler.collectGarbage')
    } finally {
      await memory.detach()
    }
    row.clock = await clockProbe(() => page.evaluate(() => ({
      serverReceivedEpochMs: performance.timeOrigin + performance.now(),
      serverSentEpochMs: performance.timeOrigin + performance.now(),
    })))
    await page.evaluate(observeSubmission, { workflow, token: data.token, taskLink,
      expected: { before: account.beforeImageId, after: account.afterImageId, model: account.modelId,
        beforeVersion: account.beforeVersion, afterVersion: account.afterVersion, versionId: account.versionId },
      trace: `${runId}/${account.alias}/${account.kind}/first` })
    row.stage = 'ready'
    return { context, page, token: data.token, row }
  } catch (error) {
    row.preparationFailures ??= []
    const detail = error.message.split('\n').filter(line => line.trim()).slice(0, 5).join('\n')
    row.preparationFailures.push({ stage: row.stage, detail, problems })
    console.log(`${row.actor}: ${row.stage} could not prepare\n${detail}`)
    await context.close()
    return null
  } finally {
    page.off('requestfailed', failed)
    page.off('response', rejected)
  }
}

async function getPageEvidence(session) {
  const { row, page } = session
  try {
    const result = await page.evaluate(() => ({ ...window.ticket104, dispatch: window.a1Click,
      clickedAt: window.ticket104?.clickEpochMs, messages: Array.from(document.querySelectorAll('[role=alert]'))
        .filter(item => item.checkVisibility()).map(item => item.innerText.trim()) }))
    Object.assign(row, result)
    if (result.clickedAt !== undefined) row.clickEpochMs = result.clickedAt - row.clock.offsetMs
    row.stage = 'collected'
  } catch (error) {
    row.error = `${error.name}: page evidence unavailable`
  }
}

async function recoverReceipt({ row, page }, origin) {
  const route = origin + workflows[row.kind].post
  const evidence = { posts: [] }
  row.recovery = evidence
  await page.route(route, async intercepted => {
    if (intercepted.request().method() !== 'POST') return intercepted.continue()
    const response = await intercepted.fetch({ maxRedirects: 0, maxRetries: 0 })
    const { data } = await response.json()
    evidence.posts.push({ status: response.status(), requestId: data?.request_id,
      taskId: row.kind === 'binary' ? data?.personal_task_id : data?.task_id })
    return intercepted.abort('failed')
  })
  await button(page, workflows[row.kind].button).click()
  const link = page.locator(taskLink)
  await link.waitFor()
  const [first] = evidence.posts
  assert.ok(evidence.posts.length === 1 && first.status === 202 && Number.isSafeInteger(first.taskId),
    'Lost response must have committed only one first submission')
  const href = await link.getAttribute('href')
  assert.equal(new URL(href, origin).searchParams.get('task'), String(first.taskId))
  const [detail] = await Promise.all([
    page.waitForResponse(response => response.url() === `${origin}/api/tasks/${first.taskId}`), link.click(),
  ])
  const { data } = await detail.json()
  assert.ok(detail.ok() && data.id === first.taskId && data.current_attempt_no === 1
    && data.kind === workflows[row.kind].kind, 'Recovered link did not open the original owner task')
  evidence.taskCenter = { status: detail.status(), taskId: data.id, requestId: data.target?.request_id ?? data.target?.id }
  assert.equal(evidence.taskCenter.requestId, first.requestId)
  evidence.valid = true
}

async function run() {
  // --require-link remains accepted by existing commands. Matching links are now always required.
  const { values } = parseArgs({ options: { fixture: { type: 'string' }, frontend: { type: 'string' },
    dist: { type: 'string' }, port: { type: 'string' }, python: { type: 'string' },
    'require-link': { type: 'boolean' }, 'release-file': { type: 'string' },
    smoke: { type: 'boolean' }, recovery: { type: 'boolean' } } })
  assert.ok(values.fixture && values.frontend && values.dist && values.python, 'Provide --fixture --frontend --dist --python')
  assert.ok(!values.recovery || values.smoke, 'Use a fresh three-account smoke fixture for a response-loss run')
  const fixture = JSON.parse(await readFile(values.fixture, 'utf8'))
  assert.match(fixture.runId, /^[\da-f]{32}$/)
  assert.match(fixture.apiOrigin, /^http:\/\/127\.0\.0\.1:[1-9]\d{0,4}$/)
  const counts = values.smoke ? [1, 1, 1] : [64, 47, 47]
  assert.equal(fixture.accounts.length, counts.reduce((total, count) => total + count, 0))
  Object.keys(workflows).forEach((kind, index) => assert.equal(fixture.accounts.filter(account => account.kind === kind).length, counts[index]))
  for (const key of ['id', 'phone', 'alias']) assert.equal(new Set(fixture.accounts.map(account => account[key])).size, fixture.accounts.length)
  async function backendClock(origin) {
    return clockProbe(async () => {
      const response = await fetch(`${origin}/api/__a1/clock`, { cache: 'no-store', signal: AbortSignal.timeout(5000), redirect: 'error' })
      const data = await response.json()
      assert.ok(response.ok && data.runId === fixture.runId, 'Wrong isolated backend')
      return data
    })
  }
  await backendClock(fixture.apiOrigin)
  const frontend = resolve(values.frontend)
  const require = createRequire(join(frontend, 'package.json'))
  const { preview } = await import(pathToFileURL(require.resolve('vite')).href)
  const { chromium } = await loadPlaywright(frontend)
  const agent = new Agent({ keepAlive: true, timeout: 4000, maxSockets: 256, maxFreeSockets: 64 })
  const server = await preview({ configFile: false, root: frontend, logLevel: 'error',
    build: { outDir: resolve(values.dist) }, preview: { host: '127.0.0.1', port: Number(values.port ?? 54104),
      strictPort: true, proxy: { '/api': { target: fixture.apiOrigin, agent },
        ...(fixture.geoServer ? { '/geoserver': fixture.geoServer } : {}) } } })
  const origin = server.resolvedUrls.local[0].replace(/\/$/, '')
  const rows = fixture.accounts.map(({ alias: actor, id: ownerId, kind }) => ({ actor, ownerId, kind, posts: [] }))
  const report = { runId: fixture.runId, rows, requiresTaskLink: true, databaseVerification: 'separate_audit_required',
    shape: values.recovery ? 'recovery' : (values.smoke ? 'smoke' : '158'),
    frontendIndexSha256: createHash('sha256').update(await readFile(join(values.dist, 'index.html'))).digest('hex') }
  const sampler = startResourceSampler(values.python, process.pid)
  let browser
  try {
    report.serverClockBefore = await backendClock(origin)
    await sampler.ready
    browser = await chromium.launch({ channel: 'chrome', headless: true, args: ['--disable-background-networking',
      '--disable-background-timer-throttling', '--disable-renderer-backgrounding', '--disable-backgrounding-occluded-windows',
      '--disable-gpu', '--disable-back-forward-cache', '--renderer-process-limit=64',
      '--host-resolver-rules=MAP *.tianditu.gov.cn ~NOTFOUND'] })
    report.chromeVersion = browser.version()
    report.preparationStartedEpochMs = now()
    const sessions = []
    for (let index = 0; index < rows.length; index += 4) {
      const latest = sampler.samples.at(-1)
      assert.ok(latest.hostAvailableBytes >= memoryReserveBytes(latest.hostTotalBytes), 'Browser driver reached host memory reserve')
      const batch = fixture.accounts.slice(index, index + 4).map(async (account, offset) => {
        const row = rows[index + offset]
        const session = await prepare(browser, origin, account, row, fixture.runId)
        return session ?? await prepare(browser, origin, account, row, fixture.runId)
      })
      sessions.push(...await Promise.all(batch))
      assert.ok(sessions.every(Boolean), 'At least one account could not prepare; no submission was fired')
      if (index + 4 < rows.length) await delay(250)
      if (index % 16 === 0) console.log(`Prepared ${sessions.filter(Boolean).length}/${rows.length}`)
    }
    if (values.recovery) {
      const results = await Promise.allSettled(sessions.map(session => recoverReceipt(session, origin)))
      results.forEach((result, index) => {
        if (result.status === 'rejected') rows[index].recovery.error = result.reason.message
      })
      report.recovered = rows.filter(row => row.recovery.valid).length
      console.log(`Original task recovered after response loss: ${report.recovered}/${rows.length}`)
      assert.equal(report.recovered, rows.length, 'Response-loss recovery did not succeed for each task kind')
      return
    }
    if (values['release-file']) {
      console.log(`All ${sessions.length} sessions ready; waiting for release file`)
      const deadline = now() + 120000
      while (!await access(values['release-file']).then(() => true, () => false)) {
        assert.ok(now() < deadline, 'Release file was not created; no submission was fired')
        await delay(250)
      }
    }
    const target = now() + 3500
    report.targetEpochMs = target
    await Promise.all(sessions.map(async ({ page, row }) => {
      try {
        const armAt = await page.evaluate(armClick, { targetMs: target + row.clock.offsetMs,
          selector: '[data-ticket104-submit]', requireHitTarget: true })
        row.armedBeforeTarget = armAt - row.clock.offsetMs < target
      } catch (error) {
        row.error = `${error.name}: unable to arm click`
      }
    }))
    for (const elapsed of [1750, 28000, 55000]) {
      await delay(Math.max(0, target + elapsed - now()))
      await Promise.all(sessions.map(getPageEvidence))
      const incomplete = rows.some(row => !Number.isFinite(row.clickedAt) || row.posts.length === 0
        || row.posts.some(post => !post.completedEpochMs)
        || row.lookup && !row.lookup.completedEpochMs && !row.lookup.error
        || row.posts[0]?.valid && !row.display)
      if (!incomplete) break
    }
    const windowEnd = Math.max(target + 1200, ...rows.map(row => Math.max(row.lookup?.completedEpochMs ?? target,
      row.display?.at ?? target, row.posts[0]?.completedEpochMs ?? target) - (row.clock?.offsetMs ?? 0)))
    report.resources = summarizeResources(sampler.samples.filter(sample => sample.sampleMs >= target - 400 && sample.sampleMs <= windowEnd + 200))
    report.preparationResources = summarizeResources(sampler.samples.filter(sample =>
      sample.sampleMs >= report.preparationStartedEpochMs && sample.sampleMs < target - 400))
    report.serverClockAfter = await backendClock(origin)
    for (let index = 0; index < sessions.length; index += 8) {
      await Promise.all(sessions.slice(index, index + 8).map(async ({ row }, offset) => {
        const post = row.posts[0]
        if (!post?.valid) return
        const other = sessions[(index + offset + 1) % sessions.length]
        try {
          const response = await fetch(`${origin}/api/tasks/${post.taskId}`, { headers: { Authorization: `Bearer ${other.token}` },
            cache: 'no-store', signal: AbortSignal.timeout(10000), redirect: 'error' })
          await response.arrayBuffer()
          row.foreignLookup = response.status
        } catch (error) {
          row.foreignLookupError = error.name
        }
      }))
    }
    if (Math.abs(report.serverClockAfter.offsetMs - report.serverClockBefore.offsetMs) > criteria.maxServerClockDriftMs) {
      report.resources.complete = false
    }
    report.summary = summarizeAdmission(report)
    if (!report.summary.browserPassed) process.exitCode = 1
    console.log(JSON.stringify({ ...report.summary, outcomes: undefined }))
  } catch (error) {
    report.error = `${error.name}: ${error.message}`
    if (!values.recovery) {
      report.resources ??= { complete: false, saturated: false, flags: ['measurement_incomplete'] }
      report.summary = summarizeAdmission(report)
    }
    process.exitCode = 1
  } finally {
    report.resourceSamples = sampler.samples
    try {
      await writeFile(join(dirname(values.fixture), 'browser.json'), `${JSON.stringify(report, null, 2)}\n`)
    } finally {
      try {
        await browser?.close()
      } finally {
        await sampler.stop()
        agent.destroy()
        await server.close()
      }
    }
  }
}

await run()
