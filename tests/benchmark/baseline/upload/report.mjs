export const directPath = '/api/__a2/direct'
export const businessChunkConcurrency = 3
const chunkPattern = /^\/api\/images\/uploads\/([a-f0-9]{32})\/chunks\/(\d+)$/

function elapsed(start, end) {
  return Number.isFinite(start) && Number.isFinite(end) && end >= start ? end - start : null
}

function fromServer(event, run) {
  return Number.isFinite(event?.serverEpochMs) && Number.isFinite(run.clockOffsetMs)
    ? event.serverEpochMs - run.clockOffsetMs : null
}

export function summarizeTransfers({ bytes, sha256, chunkCount, business, direct, events }) {
  const receiptEvents = new Map(events.filter(row => row.event === 'upload_body_received').map(row => [row.requestId, row]))
  const chunks = business.requests.flatMap(row => {
    const identifier = row.method === 'PUT' && chunkPattern.exec(row.path)
    return identifier ? [{ ...row, uploadId: identifier[1], index: Number(identifier[2]) }] : []
  })
  const received = chunks.filter(row => row.status === 200 && receiptEvents.has(row.id))
  const fullyReceived = Number.isSafeInteger(chunkCount) && chunkCount > 0 &&
    new Set(received.map(row => row.uploadId)).size === 1 &&
    new Set(received.map(row => row.index)).size === chunkCount &&
    received.every(row => row.index >= 0 && row.index < chunkCount)
  const chunkTimes = received.map(row => fromServer(receiptEvents.get(row.id), business))
  const finalChunk = fullyReceived && chunkTimes.every(Number.isFinite) ? Math.max(...chunkTimes) : null
  const initial = chunks.slice(0, Math.min(businessChunkConcurrency, chunkCount))
  const sentTimes = initial.map(row => row.sentEpochMs)
  const firstChunk = initial.length === Math.min(businessChunkConcurrency, chunkCount) &&
    sentTimes.length > 0 && sentTimes.every(Number.isFinite) ? Math.min(...sentTimes) : null
  const create = business.requests.find(row => row.method === 'POST' && row.path === '/api/images')
  const metadata = fromServer(receiptEvents.get(create?.id), business)
  const allDataReceived = Number.isFinite(finalChunk) && Number.isFinite(metadata) && metadata >= finalChunk ? metadata : null
  const merged = events.find(row => row.requestId === create?.id && row.event === 'image_merge_finished')
  const directFile = events.find(row => row.requestId === direct.requestId && row.event === 'direct_file_received')
  const directIdentityMatches = directFile?.bytes === bytes && direct.storedSha256 === sha256
  const storedIdentityMatches = merged?.bytes === bytes && merged?.sha256 === sha256
  const businessTransferMs = elapsed(business.clickedEpochMs, allDataReceived)
  const directTransferMs = elapsed(direct.clickedEpochMs, fromServer(directFile, direct))
  return {
    business: {
      chunkCount: new Set(received.map(row => row.index)).size,
      finalChunkOffsetMs: elapsed(business.clickedEpochMs, finalChunk),
      firstChunkSentOffsetMs: elapsed(business.clickedEpochMs, firstChunk),
      firstChunkToFinalChunkMs: elapsed(firstChunk, finalChunk),
      allDataReceivedOffsetMs: businessTransferMs,
      receiptOffsetMs: elapsed(business.clickedEpochMs, create?.finishedEpochMs),
      storedIdentityMatches,
    },
    direct: { bytes: directFile?.bytes ?? null, transferMs: directTransferMs, storedIdentityMatches: directIdentityMatches },
    businessToDirectPercent: storedIdentityMatches && directIdentityMatches && businessTransferMs > 0 && directTransferMs > 0
      ? directTransferMs / businessTransferMs * 100 : null,
  }
}
