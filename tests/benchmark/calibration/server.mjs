import { once } from 'node:events'
import { readFileSync } from 'node:fs'
import { createServer } from 'node:http'
import { setTimeout as delay } from 'node:timers/promises'
import { parseArgs } from 'node:util'

import { startResourceSampler } from '../measurement_resources.mjs'
import { calibrationCriteria } from './criteria.mjs'

const page = readFileSync(new URL('./page.html', import.meta.url))
const roundPattern = /^[a-z0-9-]{1,64}$/
const sessionPattern = /^b\d{3}$/

export const epochMs = () => performance.timeOrigin + performance.now()

function json(response, data, status = 200) {
  response.writeHead(status, { 'Content-Type': 'application/json; charset=utf-8' })
  response.end(JSON.stringify(data))
}

export function createControlServer(readResources = () => []) {
  const rounds = new Map()
  return createServer(async (request, response) => {
    const receiveMs = epochMs()
    const received = performance.now()
    response.setHeader('Cache-Control', 'no-store')
    const [, action, run, session] = request.url.split('/')
    if (request.method === 'GET' && request.url === '/clock') {
      return json(response, { control: 'a1-calibration', receiveMs, replyMs: epochMs() })
    }
    if (!roundPattern.test(run ?? '')) return json(response, {}, 404)
    const round = rounds.get(run)
    if (action === 'round' && !session && request.method === 'DELETE') {
      rounds.delete(run)
      return json(response, {})
    }
    if (request.method !== 'GET') return json(response, {}, 405)
    if (action === 'round' && !session) {
      return json(response, { rows: round?.rows ?? [], resources: readResources() })
    }
    if (!sessionPattern.test(session ?? '')) return json(response, {}, 404)
    if (action === 'page') {
      if (!round) rounds.set(run, { sessions: new Set(), rows: [] })
      rounds.get(run).sessions.add(session)
      response.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' })
      return response.end(page)
    }
    if (action !== 'wait' || !round?.sessions.has(session)) return json(response, {}, 404)
    await delay(calibrationCriteria.delayMs)
    const sample = { run, session, receiveMs, replyMs: epochMs(), waitMs: performance.now() - received }
    round.rows.push(sample)
    return json(response, sample)
  })
}

if (import.meta.main) {
  const { values } = parseArgs({ options: {
    bind: { type: 'string', default: '127.0.0.1' },
    port: { type: 'string', default: '0' },
    python: { type: 'string', default: 'python' },
  } })
  const resources = startResourceSampler(values.python, process.pid)
  try {
    await resources.ready
    const server = createControlServer(() => resources.samples)
    server.listen(Number(values.port), values.bind)
    await once(server, 'listening')
    console.log(server.address().port)
    for (const signal of ['SIGINT', 'SIGTERM']) {
      process.on(signal, () => server.close())
    }
    await once(server, 'close')
  } finally {
    await resources.stop()
  }
}
