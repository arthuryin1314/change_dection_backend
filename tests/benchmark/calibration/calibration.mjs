import { spawn } from 'node:child_process'
import { randomUUID } from 'node:crypto'
import { once } from 'node:events'
import { mkdir, rename, writeFile } from 'node:fs/promises'
import { dirname, resolve } from 'node:path'
import { createInterface } from 'node:readline'
import { setTimeout as delay } from 'node:timers/promises'
import { fileURLToPath } from 'node:url'
import { parseArgs } from 'node:util'

import { estimateClock, loadPlaywright, openSession } from '../browser.mjs'
import { memoryReserveBytes, startResourceSampler, summarizeResources } from '../measurement_resources.mjs'
import { armClick } from './click.mjs'
import { calibrationCriteria } from './criteria.mjs'
import { summarizeRound } from './result.mjs'
import { epochMs } from './server.mjs'

const levels = [1, 8, 32, 64, 96, 128, calibrationCriteria.targetSessions]
const setupBatch = 4
const sessionName = index => `b${String(index + 1).padStart(3, '0')}`

async function startControl(python) {
  const script = fileURLToPath(new URL('./server.mjs', import.meta.url))
  const child = spawn(process.execPath, [script, '--python', python], {
    stdio: ['ignore', 'pipe', 'inherit'], windowsHide: true,
  })
  const lines = createInterface({ input: child.stdout })
  const base = await new Promise((resolve, reject) => {
    child.once('error', reject)
    child.once('exit', () => reject(new Error('ControlServerUnavailable')))
    lines.once('line', port => resolve(`http://127.0.0.1:${port}`))
  })
  return {
    base, pid: child.pid,
    async stop() {
      if (child.exitCode === null && child.signalCode === null) {
        const closed = once(child, 'close')
        child.kill()
        await closed
      }
    },
  }
}

async function controlJson(base, path, method = 'GET') {
  const response = await fetch(`${base}${path}`, { method, signal: AbortSignal.timeout(10_000) })
  if (!response.ok) throw new Error('InvalidControlResponse')
  return response.json()
}

async function clockExchanges(ping, count) {
  const exchanges = []
  for (let index = 0; index < count; index += 1) {
    const browserSentEpochMs = epochMs()
    const reply = await ping()
    const browserReceivedEpochMs = epochMs()
    exchanges.push({
      browserSentEpochMs, browserReceivedEpochMs,
      serverReceivedEpochMs: reply.receiveMs, serverSentEpochMs: reply.replyMs,
    })
  }
  return estimateClock(exchanges).best
}

const measureServerClock = base => clockExchanges(async () => {
  const result = await controlJson(base, '/clock')
  if (result.control !== 'a1-calibration') throw new Error('WrongControlServer')
  return result
}, 7)

const measureBrowserClock = page => clockExchanges(() => page.evaluate(() => {
  const receiveMs = performance.timeOrigin + performance.now()
  return { receiveMs, replyMs: performance.timeOrigin + performance.now() }
}), 3)

async function saveReport(out, report) {
  const pending = `${out}.${report.run}.tmp`
  await writeFile(pending, `${JSON.stringify(report, null, 2)}\n`)
  await rename(pending, out)
}

function checkHeadroom(sampler) {
  const latest = sampler.samples.at(-1)
  if (latest && latest.hostAvailableBytes < memoryReserveBytes(latest.hostTotalBytes)) {
    throw new Error('HostMemoryReserveReached')
  }
}

function windowResources(samples, startMs, endMs) {
  return summarizeResources(samples.filter(sample => sample.sampleMs >= startMs && sample.sampleMs <= endMs))
}

async function prepareRound({ browser, sessions, count, run, control, sampler }) {
  for (let start = 0; start < count; start += setupBatch) {
    checkHeadroom(sampler)
    const indices = Array.from({ length: Math.min(setupBatch, count - start) }, (_, offset) => start + offset)
    const prepared = await Promise.allSettled(indices.map(async index => {
      const session = await openSession(browser)
      sessions[index] = session
      session.page.once('crash', () => { session.crashed = true })
      await session.page.goto(`${control}/page/${run}/${sessionName(index)}`, { timeout: 30_000 })
      session.clock = await measureBrowserClock(session.page)
    }))
    if (prepared.some(result => result.status === 'rejected')) throw new Error('BrowserPreparationFailed')
    if (start + setupBatch < count) await delay(250)
  }
}

async function capturePage({ page, clock, crashed }, session) {
  if (crashed) return { session, clock, error: 'BrowserTargetCrashed' }
  try {
    const captured = await page.evaluate(() => ({ ...window.calibrationSample, ...window.a1Click }))
    return { session, clock, ...captured }
  } catch {
    return { session, clock, error: 'BrowserSampleUnavailable' }
  }
}

async function measureRound({ sessions, count, run, control, sampler, preparationStartedMs }) {
  const ready = sessions.slice(0, count)
  const serverClockBefore = await measureServerClock(control)
  const targetMs = epochMs() + 3500
  const armed = await Promise.allSettled(ready.map(({ page, clock }) => page.evaluate(armClick, {
    selector: '#start', targetMs: targetMs + (clock?.offsetMs ?? 0),
  })))
  await delay(Math.max(0, targetMs + 1400 - epochMs()))
  let browsers = await Promise.all(ready.map((session, index) => capturePage(session, sessionName(index))))
  if (browsers.some(row => !row.usableMs && !row.error)) {
    await delay(1800)
    browsers = await Promise.all(ready.map((session, index) => capturePage(session, sessionName(index))))
  }
  armed.forEach((state, index) => {
    if (state.status === 'rejected') browsers[index].error = 'BrowserArmFailed'
  })
  const serverClockAfter = await measureServerClock(control)
  const server = await controlJson(control, `/round/${run}`)
  const windowStartMs = targetMs - 400
  const windowEndMs = Math.max(targetMs + 1150, ...browsers.map(row =>
    (row.usableMs ?? row.responseEndMs ?? targetMs) - (row.clock?.offsetMs ?? 0) + 100,
  ))
  // The server has a separate clock and its own role process tree.
  const serverOffsetMs = serverClockBefore?.offsetMs ?? 0
  const preparationResources = windowResources(sampler.samples, preparationStartedMs, windowStartMs)
  const driverResources = windowResources(sampler.samples, windowStartMs, windowEndMs)
  const serverResources = windowResources(
    server.resources, windowStartMs + serverOffsetMs, windowEndMs + serverOffsetMs,
  )
  const measured = summarizeRound({
    sessions: ready.map((_, index) => sessionName(index)), targetMs, browsers, serverRows: server.rows,
    serverClockBefore, serverClockAfter, preparationResources, driverResources, serverResources,
  })
  if (browsers.some(row => row.error === 'BrowserTargetCrashed')) {
    measured.status = 'unverified'
    measured.failures.push('driver_browser_crash')
  }
  return {
    ...measured, targetMs, windowStartMs, windowEndMs, preparationResources, driverResources, serverResources,
    serverClockBefore, serverClockAfter, serverRows: server.rows,
  }
}

async function main() {
  const { values } = parseArgs({ options: {
    out: { type: 'string' },
    server: { type: 'string' },
    frontend: { type: 'string', default: fileURLToPath(new URL('../../../../change_detection', import.meta.url)) },
    python: { type: 'string', default: 'python' },
    smoke: { type: 'boolean' },
  } })
  if (!values.out) throw new Error('--out requires a unique report path')
  const out = resolve(values.out)
  await mkdir(dirname(out), { recursive: true })
  const report = {
    run: randomUUID(), startedAt: new Date().toISOString(), platform: process.platform,
    topology: values.server ? 'external_control' : 'same_host', criteria: calibrationCriteria,
    levels: values.smoke ? [1] : levels, rounds: [],
  }
  await writeFile(out, `${JSON.stringify(report, null, 2)}\n`, { flag: 'wx' })
  let localServer
  let sampler
  try {
    localServer = values.server ? null : await startControl(values.python)
    const serverUrl = new URL(values.server ?? localServer.base)
    if (serverUrl.protocol !== 'http:' || serverUrl.username || serverUrl.password
      || serverUrl.href !== `${serverUrl.origin}/`) throw new Error('InvalidControlOrigin')
    const control = serverUrl.origin
    sampler = startResourceSampler(values.python, process.pid, localServer?.pid)
    await sampler.ready
    report.initialResources = sampler.samples[0]
    const { chromium } = await loadPlaywright(values.frontend)
    for (const count of report.levels) {
      const sessions = []
      const run = `${report.run}-${count}`
      const startedMs = epochMs()
      const current = { run, count, status: 'unverified' }
      report.rounds.push(current)
      let browser
      try {
        checkHeadroom(sampler)
        browser = await chromium.launch({ channel: 'chrome', headless: true })
        report.chromeVersion ??= browser.version()
        await prepareRound({ browser, sessions, count, run, control, sampler })
        current.preparationMs = epochMs() - startedMs
        checkHeadroom(sampler)
        Object.assign(current, await measureRound({
          sessions, count, run, control, sampler, preparationStartedMs: startedMs,
        }))
      } finally {
        current.preparationMs ??= epochMs() - startedMs
        current.preparationResources ??= windowResources(sampler.samples, startedMs, epochMs())
        try {
          await browser?.close()
        } finally {
          await saveReport(out, report)
          await controlJson(control, `/round/${run}`, 'DELETE')
        }
      }
      console.log(`${count}: ${current.status} (${current.failures.join(', ') || 'all criteria met'})`)
    }
  } catch (error) {
    report.stop = error.message.split('\n')[0].match(/^[A-Za-z]+$/)?.[0] ?? error.name
    console.error(error.message)
    process.exitCode = 2
  } finally {
    await Promise.all([sampler?.stop(), localServer?.stop()])
    report.endedAt = new Date().toISOString()
    await saveReport(out, report)
  }
  if (report.rounds.some(round => round.status !== 'verified')) process.exitCode = 2
}

if (import.meta.main) await main()
