export function expectedHistoryId(account, mode) {
  return mode === 'binary' ? `binary:${account.binaryTaskId}` : String(account.historyResultId)
}

export function historyDetailUrl(origin, account, mode) {
  const url = new URL('/changeDetection/change-history', origin)
  url.search = new URLSearchParams({ mode, resultId: expectedHistoryId(account, mode) })
  return url.toString()
}
