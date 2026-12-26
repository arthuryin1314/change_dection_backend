import { performance } from 'node:perf_hooks'
import { summarizeResources } from '../../measurement_resources.mjs'

const milliseconds = value => Math.round(value * 1000) / 1000

export function describeFingerprintCpu({ mode, clickedEpochMs, startEpochMs, initializedEpochMs, expectedMd5, submittedMd5,
  roles, snapshots, samples }) {
  const processes = new Map([[roles.driver, 'node_driver'], [roles.preview, 'vite_proxy'], [roles.server, 'fastapi_server']])
  for (const { processes: chrome } of snapshots) {
    for (const { id, type } of chrome) processes.set(id, `chrome_${type.toLowerCase().replaceAll(' ', '_')}`)
  }
  const hasFingerprint = mode === 'business'
  const hasInitialize = hasFingerprint && Number.isFinite(initializedEpochMs)
  const validWindow = hasInitialize && Number.isFinite(startEpochMs) && initializedEpochMs >= startEpochMs
  const before = snapshots.find(row => row.stage === 'before_click')
  const boundary = snapshots.find(row => row.stage === (hasFingerprint ? 'upload_initialize' : 'direct_receipt'))
  const pageCounterMs = key => {
    const start = before?.[key]
    const end = boundary?.[key]
    return Number.isFinite(start) && Number.isFinite(end) && end >= start ? milliseconds((end - start) * 1000) : null
  }
  const nodeCpuMicros = boundary?.nodeCpuMicros - before?.nodeCpuMicros
  const beforeCpu = new Map(before?.processes.map(process => [process.id, process.cpuTime]))
  const processCpu = (boundary?.processes ?? []).flatMap(process => {
    const seconds = process.cpuTime - beforeCpu.get(process.id)
    return Number.isFinite(seconds) && seconds >= 0 ? [{ pid: process.id, role: processes.get(process.id),
      cpuMs: milliseconds(seconds * 1000) }] : []
  })
  const byPid = (rows) => {
    const counts = new Map()
    for (const sample of rows) {
      for (const [pid, percent] of Object.entries(sample.hotProcesses)) {
        const number = Number(pid)
        const aggregate = counts.get(number) ?? { pid: number, role: processes.get(number) ?? 'unknown',
          sampledHotMs: 0, peakPercent: 0 }
        aggregate.sampledHotMs += sample.intervalMs
        aggregate.peakPercent = Math.max(aggregate.peakPercent, percent)
        counts.set(number, aggregate)
      }
    }
    return [...counts.values()].sort((a, b) => a.pid - b.pid)
  }
  const inside = validWindow ? samples.filter(sample =>
    sample.sampleMs - sample.intervalMs >= startEpochMs && sample.sampleMs <= initializedEpochMs) : []
  const after = hasInitialize ? samples.filter(sample => sample.sampleMs - sample.intervalMs >= initializedEpochMs) : []
  const insideResources = summarizeResources(inside)
  const afterResources = summarizeResources(after)
  const md5Matches = hasFingerprint && typeof expectedMd5 === 'string' && typeof submittedMd5 === 'string'
    ? submittedMd5 === expectedMd5 : null
  let fingerprintStage = 'not_applicable'
  if (hasFingerprint) {
    if (!insideResources.complete || processCpu.length === 0 || md5Matches === null) fingerprintStage = 'missing'
    else fingerprintStage = md5Matches ? 'measured' : 'unverified'
  }
  return {
    fingerprintStage,
    clickToInitializeMs: hasInitialize && Number.isFinite(clickedEpochMs) && initializedEpochMs >= clickedEpochMs
      ? milliseconds(initializedEpochMs - clickedEpochMs) : null,
    durationMs: validWindow ? milliseconds(initializedEpochMs - startEpochMs) : null,
    md5Matches,
    pageScriptDurationMs: pageCounterMs('scriptDurationSeconds'),
    pageTaskDurationMs: pageCounterMs('taskDurationSeconds'),
    nodeDriverCpuMs: Number.isFinite(nodeCpuMicros) && nodeCpuMicros >= 0 ? milliseconds(nodeCpuMicros / 1000) : null,
    processCpu: processCpu.length > 0 ? processCpu : null,
    insideStage: insideResources.complete ? byPid(inside) : null,
    insideStageFlags: insideResources.complete ? insideResources.flags : null,
    afterStageFlags: afterResources.complete ? afterResources.flags : null,
    fullRun: summarizeResources(samples).complete ? byPid(samples) : null,
  }
}

export async function watchBrowserCpu(browserCdp, page, sample) {
  const tabCdp = await page.context().newCDPSession(page)
  await tabCdp.send('Performance.enable')
  return async stage => {
    const startEpochMs = performance.timeOrigin + performance.now()
    const nodeCpu = process.cpuUsage()
    try {
      const [browser, tab] = await Promise.all([browserCdp.send('SystemInfo.getProcessInfo'), tabCdp.send('Performance.getMetrics')])
      const metrics = new Map(tab.metrics.map(({ name, value }) => [name, value]))
      sample.cpuSnapshots.push({ stage, startEpochMs, capturedEpochMs: performance.timeOrigin + performance.now(),
        processes: browser.processInfo, nodeCpuMicros: nodeCpu.user + nodeCpu.system,
        scriptDurationSeconds: metrics.get('ScriptDuration') ?? null,
        taskDurationSeconds: metrics.get('TaskDuration') ?? null })
    } catch (error) {
      sample.cpuCaptureErrors.push({ stage, failure: error.name })
    }
  }
}

export async function watchUploadProgress(confirm, failures) {
  try {
    await confirm.evaluate(button => {
      const dialog = button.closest('[role=dialog]')
      const phases = new Map([
        ['hashingVisibleEpochMs', /计算文件指纹中|正在检查影像文件/],
        ['uploadingVisibleEpochMs', /分片上传中|正在上传影像/],
        ['mergingVisibleEpochMs', /合并文件中|正在保存影像/],
      ])
      const checkpoints = {}
      const observer = new MutationObserver(() => {
        const status = [...dialog.querySelectorAll('[role=status]')].map(item => item.textContent).join(' ')
        const progress = status || dialog.querySelector('.el-progress')?.closest('.el-form-item')?.textContent || ''
        for (const [field, text] of phases) {
          if (text.test(progress) && checkpoints[field] === undefined) {
            checkpoints[field] = performance.timeOrigin + performance.now()
          }
        }
      })
      observer.observe(dialog, { subtree: true, childList: true, characterData: true })
      window.a2UploadProgress = { checkpoints, observer }
    })
  } catch (error) {
    failures.push({ stage: 'upload_progress_install', failure: error.name })
    return null
  }
  return () => confirm.page().evaluate(() => {
    const { observer, checkpoints } = window.a2UploadProgress
    observer.disconnect()
    return checkpoints
  })
}
