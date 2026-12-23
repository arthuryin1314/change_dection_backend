import { paintedEpoch } from '../../business/page_timing.mjs'

// Follow only WMS tiles from the isolated image layer into an actual rendered canvas.
export function observeWmsDraws() {
  const paths = new WeakMap()
  window.a2WmsDraws = paths
  const tiles = image => image instanceof HTMLImageElement ? [image.currentSrc] : [...(paths.get(image)?.keys() ?? [])]
  const bitmap = window.createImageBitmap
  window.createImageBitmap = async function (source, ...args) {
    const result = await bitmap.call(window, source, ...args)
    paths.set(result, new Map(tiles(source).map(url => [url, null])))
    return result
  }
  const drawImage = CanvasRenderingContext2D.prototype.drawImage
  CanvasRenderingContext2D.prototype.drawImage = function (source, ...args) {
    drawImage.call(this, source, ...args)
    const drawn = paths.get(this.canvas) ?? new Map()
    for (const url of tiles(source)) {
      if (url.includes('/geoserver/') && /[?&]LAYERS=/i.test(url)) {
        drawn.set(url, performance.timeOrigin + performance.now())
      }
    }
    if (drawn.size > 0) paths.set(this.canvas, drawn)
  }
}

export async function paintedImage(page, origin, layer, imageBounds) {
  const evidence = await (await page.waitForFunction(({ origin, layer, imageBounds }) => {
    const map = document.querySelector('.preview-map-wrap .ol-viewport')
    if (!map || !window.a2WmsDraws) return null
    for (const canvas of map.querySelectorAll('canvas')) {
      const drawings = window.a2WmsDraws.get(canvas)
      const rect = canvas.getBoundingClientRect()
      if (!drawings || rect.width === 0 || rect.height === 0 || !canvas.width || !canvas.height) continue
      for (const [path, drawnEpochMs] of drawings) {
        const url = new URL(path)
        const params = new Map([...url.searchParams].map(([key, value]) => [key.toUpperCase(), value]))
        if (url.origin !== origin || params.get('LAYERS') !== layer) continue
        if ((params.get('SRS') ?? params.get('CRS')) !== 'EPSG:3857') continue
        const bounds = params.get('BBOX')?.split(',').map(Number)
        if (bounds?.length !== 4 || !bounds.every(Number.isFinite)) continue
        const radius = 6378137
        const degrees = radians => radians * 180 / Math.PI
        const longitude = meters => degrees(meters / radius)
        const latitude = meters => degrees(2 * Math.atan(Math.exp(meters / radius)) - Math.PI / 2)
        const [west, south, east, north] = [longitude(bounds[0]), latitude(bounds[1]), longitude(bounds[2]), latitude(bounds[3])]
        if (east <= imageBounds[0] || north <= imageBounds[1] || west >= imageBounds[2] || south >= imageBounds[3]) continue
        if (east - west > 4 * (imageBounds[2] - imageBounds[0]) || north - south > 4 * (imageBounds[3] - imageBounds[1])) continue
        const context = canvas.getContext('2d')
        for (const x of [0.25, 0.5, 0.75]) {
          for (const y of [0.25, 0.5, 0.75]) {
            const pixel = context.getImageData(Math.floor(canvas.width * x), Math.floor(canvas.height * y), 1, 1).data
            if (pixel[3] > 0) return { url: path, drawnEpochMs, imageBounds, tileBounds: [west, south, east, north] }
          }
        }
      }
    }
    return null
  }, { origin, layer, imageBounds }, { timeout: 90_000 })).jsonValue()
  return { ...evidence, readyEpochMs: await paintedEpoch(page) }
}
