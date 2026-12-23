import { spawn } from 'node:child_process'
import { once } from 'node:events'
import { createInterface } from 'node:readline'
import { fileURLToPath } from 'node:url'

import { calibrationCriteria as criteria } from './calibration/criteria.mjs'

export const memoryReserveBytes = total => Math.max(
  criteria.minimumFreeMemoryBytes, criteria.minimumFreeMemoryRatio * total,
)

export function startResourceSampler(python, pid, exclude, onSample) {
  const args = [
    fileURLToPath(new URL('./measurement_resources.py', import.meta.url)), String(pid),
    '--hot-cpu-percent', String(criteria.sustainedCpuPercent),
  ]
  if (exclude) args.push('--exclude', String(exclude))
  const child = spawn(python, args, { stdio: ['ignore', 'pipe', 'inherit'], windowsHide: true })
  const lines = createInterface({ input: child.stdout })
  const samples = []
  const ready = new Promise((resolve, reject) => {
    child.once('error', reject)
    child.once('exit', () => reject(new Error('ResourceSamplerUnavailable')))
    lines.once('line', resolve)
  })
  lines.on('line', line => {
    const sample = JSON.parse(line)
    samples.push(sample)
    onSample?.(sample)
  })
  return {
    samples,
    ready,
    async stop() {
      if (child.pid && child.exitCode === null && child.signalCode === null) {
        const closed = once(child, 'close')
        child.kill()
        await closed
      }
    },
  }
}

export function summarizeResources(samples) {
  const flags = new Set()
  let startedHot = new Map()
  for (const sample of samples) {
    if (sample.hostAvailableBytes < memoryReserveBytes(sample.hostTotalBytes)) flags.add('host_memory_reserve')
    const hot = Object.keys(sample.hotProcesses)
    if (sample.hostCpuPercent >= criteria.sustainedCpuPercent) hot.push('host')
    const continuing = new Map()
    for (const name of hot) {
      const started = startedHot.get(name) ?? sample.sampleMs - sample.intervalMs
      continuing.set(name, started)
      if (sample.sampleMs - started >= criteria.sustainedCpuMs) {
        flags.add(name === 'host' ? 'host_cpu' : 'process_cpu')
      }
    }
    startedHot = continuing
  }
  return { complete: samples.length >= 2, saturated: flags.size > 0, flags: [...flags], samples }
}
