import { calibrationCriteria as criteria } from './calibration/criteria.mjs'

export function summarizeAdmission({ rows, targetEpochMs, resources, preparationResources }) {
  const actors = new Set(rows.map(row => row.actor))
  const taskIds = rows.flatMap(row => row.posts.filter(post => post.valid).map(post => post.taskId))
  const duplicateTasks = taskIds.length !== new Set(taskIds).size
  const clicks = rows.map(row => row.clickEpochMs).filter(Number.isFinite)
  const clickSpreadMs = clicks.length ? Math.max(...clicks) - Math.min(...clicks) : null
  const driverValid = resources.complete && !resources.saturated && !preparationResources?.saturated && clicks.length === rows.length
    && clickSpreadMs <= criteria.maxClickSpreadMs
    && clicks.every(click => click - targetEpochMs >= criteria.earliestClickMs
      && click - targetEpochMs <= criteria.latestClickMs)
    && rows.every(row => !row.crashed && row.armedBeforeTarget !== false)
  const outcomes = rows.map(row => {
    const [receipt] = row.posts
    const first = row.posts.length === 1 && receipt.httpStatus === 202 && receipt.valid
    const displayed = row.display?.taskId === receipt?.taskId && Number.isFinite(row.display?.at)
    const lookup = row.lookup?.valid && row.lookup.httpStatus === 200 && row.lookup.taskId === receipt?.taskId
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
    return { actor: row.actor, kind: row.kind, first: Boolean(first), elapsedMs, receiptMs, displayedMs, lookupMs,
      withinOneSecond, failures }
  })
  return {
    sessions: rows.length, driverValid, clickSpreadMs, duplicateTasks, outcomes,
    distinctActors: actors.size, firstAdmission: outcomes.filter(row => row.first).length,
    withinOneSecond: outcomes.filter(row => row.withinOneSecond).length,
    ownerIsolation: rows.filter(row => [403, 404].includes(row.foreignLookup)).length,
  }
}
