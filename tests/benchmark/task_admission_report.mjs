import { calibrationCriteria as criteria } from './calibration/criteria.mjs'

export function summarizeAdmission({ rows, targetEpochMs, resources, preparationResources, error }) {
  const actors = new Set(rows.map(row => row.actor))
  const taskIds = rows.flatMap(row => row.posts.filter(post => post.valid).map(post => post.taskId))
  const duplicateTasks = taskIds.length !== new Set(taskIds).size
  const clicks = rows.map(row => row.clickEpochMs).filter(Number.isFinite)
  const clickSpreadMs = clicks.length ? Math.max(...clicks) - Math.min(...clicks) : null
  const driverValid = !error && resources.complete === true && resources.saturated === false
    && preparationResources?.complete === true && preparationResources.saturated === false
    && clicks.length > 0 && clicks.length === rows.length
    && clickSpreadMs <= criteria.maxClickSpreadMs
    && clicks.every(click => click - targetEpochMs >= criteria.earliestClickMs
      && click - targetEpochMs <= criteria.latestClickMs)
    && rows.every(row => !row.crashed && !row.error && !row.dispatch?.error && row.armedBeforeTarget === true)
  const outcomes = rows.map(row => {
    const [receipt] = row.posts
    const first = row.posts.length === 1 && receipt.httpStatus === 202 && receipt.valid
    const displayed = Number.isSafeInteger(receipt?.taskId) && row.display?.taskId === receipt.taskId
      && row.display.linkId === receipt.taskId && Number.isFinite(row.display.at)
    const lookup = row.lookup?.valid && row.lookup.httpStatus === 200 && row.lookup.taskId === receipt?.taskId
    const foreignDenied = row.foreignLookup === 403 || row.foreignLookup === 404
    const click = row.clickedAt ?? row.clickEpochMs
    const receiptMs = Number.isFinite(receipt?.completedEpochMs) ? receipt.completedEpochMs - click : null
    const displayedMs = displayed ? row.display.at - click : null
    const lookupMs = lookup ? row.lookup.completedEpochMs - click : null
    const elapsedMs = first && [receiptMs, displayedMs, lookupMs].every(value => Number.isFinite(value) && value >= 0)
      ? Math.max(receiptMs, displayedMs, lookupMs) : null
    const withinOneSecond = elapsedMs !== null && elapsedMs <= 1000
    const failures = []
    if (!Number.isFinite(click)) failures.push('no_click')
    if (!first) failures.push(row.posts.length > 1 ? 'repeated_post' : 'missing_first_receipt')
    if (!displayed) failures.push('missing_visible_status')
    if (!lookup) failures.push('missing_owner_lookup')
    if (elapsedMs > 1000) failures.push('over_one_second')
    if (!foreignDenied) failures.push('missing_foreign_denial')
    return { actor: row.actor, kind: row.kind, first: Boolean(first), elapsedMs, receiptMs, displayedMs, lookupMs,
      withinOneSecond, foreignDenied, failures }
  })
  const withinOneSecond = outcomes.filter(row => row.withinOneSecond).length
  const ownerIsolation = outcomes.filter(row => row.foreignDenied).length
  return {
    sessions: rows.length, driverValid, clickSpreadMs, duplicateTasks, outcomes,
    browserPassed: driverValid && !duplicateTasks && actors.size === rows.length
      && withinOneSecond === rows.length && ownerIsolation === rows.length,
    distinctActors: actors.size, firstAdmission: outcomes.filter(row => row.first).length,
    withinOneSecond, ownerIsolation,
  }
}
