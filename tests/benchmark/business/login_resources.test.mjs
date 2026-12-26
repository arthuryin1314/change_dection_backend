import assert from 'node:assert/strict'
import test from 'node:test'

import { summarizeLoginResources } from './login_resources.mjs'

test('the two login windows count first-screen requests and export only sanitized resource names', () => {
  const origin = 'http://127.0.0.1:5259'
  const request = (path, resourceType, startedEpochMs) => ({
    url: new URL(path, origin).href, resourceType, startedEpochMs,
  })
  const resource = (path, startedEpochMs, finishedEpochMs, transferSize) => ({
    url: new URL(path, origin).href, startedEpochMs, finishedEpochMs, transferSize,
  })
  const result = summarizeLoginResources([
    request('/login', 'document', 1000),
    request('/assets/login.js', 'script', 1020),
    request('/api/__a1/clock', 'fetch', 1180),
    request('/assets/database.js', 'script', 1210),
    request('/api/images?token=secret-value', 'xhr', 1220),
    request('https://example.test/resource/secret-value', 'image', 1280),
    request('/api/images', 'xhr', 1301),
  ], [
    resource('/login', 1001, 1018, 500),
    resource('/assets/login.js', 1020, 1070, 2000),
    resource('/assets/database.js', 1210, 1230, 2500),
    resource('/api/images?token=secret-value', 1220, 1250, 300),
    resource('https://example.test/resource/secret-value', 1280, 1310, 0),
  ], origin, { openedEpochMs: 1001, loginPageReadyEpochMs: 1150, clickedEpochMs: 1200, readyEpochMs: 1300 })

  assert.deepEqual(result.loginPage, { requestCount: 2, apiRequestCount: 0, codeChunks: ['/assets/login.js'],
    sameOriginTransferBytesByReady: 2500, sameOriginCompletedByReady: 2, externalRequestCount: 0 })
  assert.deepEqual(result.firstScreen, { requestCount: 3, apiRequestCount: 1, codeChunks: ['/assets/database.js'],
    sameOriginTransferBytesByReady: 2800, sameOriginCompletedByReady: 2, externalRequestCount: 1 })
  assert.doesNotMatch(JSON.stringify(result), /secret-value/)
})
