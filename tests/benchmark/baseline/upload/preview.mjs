import { createRequire } from 'node:module'
import { resolve } from 'node:path'
import { pathToFileURL } from 'node:url'

const [frontend, port, apiOrigin, geoOrigin, runId, account] = process.argv.slice(2)
const require = createRequire(resolve(frontend, 'package.json'))
const { preview } = await import(pathToFileURL(require.resolve('vite')).href)

const traceHeader = 'x-baseline-request'
const uploadIds = new WeakMap()
let sequence = 0
const server = await preview({ configFile: false, root: frontend, logLevel: 'error', preview: {
  host: '127.0.0.1', port: Number(port), strictPort: true,
  proxy: {
    '/geoserver': geoOrigin,
    '/api': { target: apiOrigin, configure(proxy) {
      proxy.on('proxyReq', (upstream, request) => {
        const path = new URL(request.url, apiOrigin).pathname
        const isUpload = (request.method === 'POST' && ['/api/images', '/api/images/uploads'].includes(path)) ||
          (request.method === 'PUT' && path.startsWith('/api/images/uploads/'))
        if (!isUpload) return
        const id = `${runId}/${account}/upload/1/${++sequence}`
        uploadIds.set(request, id)
        upstream.setHeader(traceHeader, id)
      })
      proxy.on('proxyRes', (upstream, request) => {
        const id = uploadIds.get(request)
        if (id) upstream.headers[traceHeader] = id
      })
    } },
  },
} })

process.once('disconnect', () => { void server.close() })
process.send('ready')
