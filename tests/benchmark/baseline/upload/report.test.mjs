import assert from 'node:assert/strict'
import test from 'node:test'
import { summarizeTransfers } from './report.mjs'

test('distinguishes finished TIFF chunks, metadata arrival and the upload receipt', () => {
  const sha256 = 'a'.repeat(64)
  const chunkPath = `/api/images/uploads/${'b'.repeat(32)}/chunks`
  const requests = [
    { id: 'chunk-0', method: 'PUT', path: `${chunkPath}/0`, status: 200, sentEpochMs: 105 },
    { id: 'chunk-1', method: 'PUT', path: `${chunkPath}/1`, status: 200, sentEpochMs: 106 },
    { id: 'create', method: 'POST', path: '/api/images', status: 200, finishedEpochMs: 195 },
  ]
  const events = [
    { requestId: 'chunk-0', event: 'upload_body_received', serverEpochMs: 123 },
    { requestId: 'chunk-1', event: 'upload_body_received', serverEpochMs: 132 },
    { requestId: 'create', event: 'upload_body_received', serverEpochMs: 144 },
    { requestId: 'create', event: 'image_merge_finished', serverEpochMs: 170, bytes: 14, sha256 },
    { requestId: 'direct', event: 'direct_file_received', serverEpochMs: 226, bytes: 14 },
  ]
  const report = summarizeTransfers({ bytes: 14, sha256, chunkCount: 2,
    business: { clickedEpochMs: 100, requests, clockOffsetMs: 2 },
    direct: { clickedEpochMs: 200, requestId: 'direct', clockOffsetMs: 2, storedSha256: sha256 }, events,
  })
  assert.deepEqual(report.business, { chunkCount: 2, finalChunkOffsetMs: 30, firstChunkSentOffsetMs: 5,
    firstChunkToFinalChunkMs: 25, allDataReceivedOffsetMs: 42, receiptOffsetMs: 95, storedIdentityMatches: true })
  assert.equal(report.direct.transferMs, 24)
  assert.equal(report.businessToDirectPercent, 24 / 42 * 100)
})

test('uses the first three dispatched chunks even when a later send timestamp is missing', () => {
  const prefix = `/api/images/uploads/${'a'.repeat(32)}/chunks`
  const requests = [106, 105, 110, null].map((sentEpochMs, index) =>
    ({ id: `chunk-${index}`, method: 'PUT', path: `${prefix}/${index}`, status: 200, sentEpochMs }))
  const events = requests.map((request, index) =>
    ({ requestId: request.id, event: 'upload_body_received', serverEpochMs: 120 + index }))
  const { business } = summarizeTransfers({ bytes: 4, sha256: 'b'.repeat(64), chunkCount: 4,
    business: { clickedEpochMs: 100, clockOffsetMs: 1, requests }, direct: {}, events })
  assert.equal(business.firstChunkSentOffsetMs, 5)
  assert.equal(business.firstChunkToFinalChunkMs, 17)
})
