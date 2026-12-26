// Follow the actual classification PNG through OpenLayers reprojection and onto a visible canvas.
export function observeClassificationDraws() {
  const responseBlobPaths = new WeakMap()
  const objectUrlPaths = new Map()
  const canvases = new WeakMap()
  const bitmapPaths = new WeakMap()
  window.a1ClassificationCanvases = canvases

  const response = Object.getOwnPropertyDescriptor(XMLHttpRequest.prototype, 'response')
  Object.defineProperty(XMLHttpRequest.prototype, 'response', {
    ...response,
    get() {
      const value = response.get.call(this)
      if (value instanceof Blob && this.responseURL) {
        const path = new URL(this.responseURL).pathname
        if (/^\/api\/identification-results\/[a-f0-9]{32}\/render$/.test(path)) responseBlobPaths.set(value, path)
      }
      return value
    },
  })

  const create = URL.createObjectURL
  URL.createObjectURL = function (blob) {
    const url = create.call(this, blob)
    if (responseBlobPaths.has(blob)) objectUrlPaths.set(url, responseBlobPaths.get(blob))
    return url
  }
  const revoke = URL.revokeObjectURL
  URL.revokeObjectURL = function (url) {
    objectUrlPaths.delete(url)
    return revoke.call(this, url)
  }

  const sourcePath = image => image instanceof HTMLImageElement ? objectUrlPaths.get(image.currentSrc)
    : canvases.get(image)?.path ?? bitmapPaths.get(image)
  const createBitmap = window.createImageBitmap
  window.createImageBitmap = async function (image, ...parameters) {
    const path = sourcePath(image)
    const bitmap = await createBitmap.call(this, image, ...parameters)
    if (path !== undefined) bitmapPaths.set(bitmap, path)
    return bitmap
  }

  const draw = CanvasRenderingContext2D.prototype.drawImage
  CanvasRenderingContext2D.prototype.drawImage = function (image, ...parameters) {
    draw.call(this, image, ...parameters)
    const path = sourcePath(image)
    if (path !== undefined) canvases.set(this.canvas, { path, drawnEpochMs: performance.timeOrigin + performance.now() })
  }
}

export async function paintedClassification(page, path, { mapFrame = '.visualization-panel .map-frame', drawnAfter = null } = {}) {
  await page.locator(mapFrame).scrollIntoViewIfNeeded()
  const evidence = await (await page.waitForFunction(({ expectedPath, mapFrame, drawnAfter }) => {
    const frame = document.querySelector(`${mapFrame} .ol-viewport`)
    if (frame === null) return null
    if (window.a1ClassificationCanvases === undefined) throw new Error('A1_DRAW_OBSERVER_UNAVAILABLE')
    const viewport = frame.getBoundingClientRect()
    for (const canvas of frame.querySelectorAll('canvas')) {
      const draw = window.a1ClassificationCanvases.get(canvas)
      const rectangle = canvas.getBoundingClientRect()
      const left = Math.max(viewport.left, rectangle.left, 0)
      const right = Math.min(viewport.right, rectangle.right, innerWidth)
      const top = Math.max(viewport.top, rectangle.top, 0)
      const bottom = Math.min(viewport.bottom, rectangle.bottom, innerHeight)
      if (draw?.path !== expectedPath || (drawnAfter !== null && draw.drawnEpochMs < drawnAfter) ||
          right <= left || bottom <= top ||
          getComputedStyle(canvas).visibility !== 'visible' || canvas.width === 0 || canvas.height === 0) continue
      const context = canvas.getContext('2d')
      for (const fractionX of [0.5, 0.25, 0.75]) {
        for (const fractionY of [0.5, 0.25, 0.75]) {
          const x = Math.floor((left + (right - left) * fractionX - rectangle.left) * canvas.width / rectangle.width)
          const y = Math.floor((top + (bottom - top) * fractionY - rectangle.top) * canvas.height / rectangle.height)
          let pixel
          try {
            pixel = [...context.getImageData(x, y, 1, 1).data]
          } catch (error) {
            if (error.name === 'SecurityError') throw new Error('A1_DRAW_CANVAS_TAINTED')
            throw error
          }
          if (pixel[3] > 0) return { ...draw, canvasPixel: { x, y, rgba: pixel } }
        }
      }
    }
    return null
  }, { expectedPath: path, mapFrame, drawnAfter })).jsonValue()
  return { ...evidence, readyEpochMs: await paintedEpoch(page) }
}

export function paintedEpoch(page) {
  return page.evaluate(() => new Promise(resolve => {
    requestAnimationFrame(() => requestAnimationFrame(() => resolve(performance.timeOrigin + performance.now())))
  }))
}

export function loginResourceMilestones({ origin, loginPath, catalogPath }) {
  const clicked = window.a2Click
  const timeOrigin = performance.timeOrigin
  const afterClick = performance.getEntriesByType('resource').filter(entry =>
    Number.isFinite(clicked) && timeOrigin + entry.startTime >= clicked)
  const firstRequest = path => afterClick.find(entry => {
    const url = new URL(entry.name)
    return url.origin === origin && url.pathname === path
  })
  const login = firstRequest(loginPath)
  const catalog = firstRequest(catalogPath)
  const timestamp = relative => Number.isFinite(relative) && relative > 0 ? timeOrigin + relative : null
  return {
    requestSentEpochMs: timestamp(login?.requestStart),
    sessionReceivedEpochMs: timestamp(login?.responseEnd),
    catalogReceivedEpochMs: timestamp(catalog?.responseEnd),
  }
}

export async function measuredClick(locator, page) {
  await locator.evaluate(element => {
    window.a1ClickEpochMs = null
    element.addEventListener('click', event => {
      if (event.isTrusted) window.a1ClickEpochMs = performance.timeOrigin + event.timeStamp
    }, { capture: true, once: true })
  })
  await locator.click()
  const clicked = await page.evaluate(() => window.a1ClickEpochMs)
  if (clicked === null) throw new Error('Trusted click was not captured')
  return clicked
}
