// Static replacement for api.py, used on GitHub Pages. build_site.py copies what the page needs
// from the STAC catalogue into data/catalogue.json, so one request replaces thirteen.
// The COGs are read straight from the browser.
(() => {
  const UTM = '+proj=utm +zone=30 +datum=WGS84 +units=m +no_defs'; // EPSG:32630
  const toUtm = (lon, lat) => proj4('WGS84', UTM, [lon, lat]);
  const images = new Map();
  const bands = new Map();
  const MAX_VERTICES = 2000;
  let loading;

  const fail = (text) => { throw new Error(text); };
  async function loadCatalogue() {
    const response = await fetch('data/catalogue.json');
    if (!response.ok) fail('Could not load the list of layers.');
    const body = await response.json();
    return { ...body, years: new Map(body.years.map((y) => [y.year, y])) };
  }
  const catalogue = () => (loading ??= loadCatalogue());

  async function describe(tiff) {
    const image = await (await tiff).getImage();
    const [x0, y0] = image.getOrigin();
    const [rx, ry] = image.getResolution();
    return { image, x0, y0, rx, ry: Math.abs(ry), width: image.getWidth(), height: image.getHeight() };
  }

  // For single points and small areas: only the header and the blocks needed are requested.
  function open(href) {
    if (!images.has(href)) images.set(href, describe(GeoTIFF.fromUrl(href, { blockSize: 16384 })));
    return images.get(href);
  }

  // Window as [col0, row0, col1, row1]; only the COG blocks it touches are requested.
  async function readWindow(raster, window) {
    return (await raster.image.readRasters({ window, samples: [0] }))[0];
  }

  // Half-size copy stretched back to the full grid, for the first moments only.
  async function enlarge(half, raster) {
    const small = await readWindow({ image: half }, [0, 0, half.getWidth(), half.getHeight()]);
    const data = new Float32Array(raster.width * raster.height);
    for (let row = 0, k = 0; row < raster.height; row++) {
      const from = Math.min(row >> 1, half.getHeight() - 1) * half.getWidth();
      for (let col = 0; col < raster.width; col++) data[k++] = small[from + Math.min(col >> 1, half.getWidth() - 1)];
    }
    return { raster, data };
  }

  // For the map: the rasters are small, so the whole file comes in one request and is kept.
  // A COG stores its half-size copy before the full one, so that copy can be drawn while the rest arrives.
  async function loadBand(href, showRough) {
    const response = await fetch(href);
    if (!response.ok) fail('Could not load this layer.');
    const size = response.headers.has('Content-Encoding') ? 0 : +response.headers.get('Content-Length');
    let buffer;
    if (size && response.body) {
      buffer = new ArrayBuffer(size);
      const bytes = new Uint8Array(buffer);
      const reader = response.body.getReader();
      let at = 0, needed = 16384, half = null, sent = false;
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        bytes.set(value, at);
        at += value.length;
        if (sent || at < needed || at === size) continue;
        try {
          if (!half) {
            half = await (await GeoTIFF.fromArrayBuffer(buffer)).getImage(1);
            const { TileOffsets: start, TileByteCounts: length } = half.fileDirectory;
            needed = Math.max(...Array.from(start, (s, n) => s + length[n]));
          }
          if (at < needed) continue;
          sent = true;
          showRough(await enlarge(half, await describe(GeoTIFF.fromArrayBuffer(buffer))));
        } catch {
          sent = true; // no early picture; the full one follows
        }
      }
    } else {
      buffer = await response.arrayBuffer();
    }
    const raster = await describe(GeoTIFF.fromArrayBuffer(buffer));
    images.set(href, raster);
    return { raster, data: await readWindow(raster, [0, 0, raster.width, raster.height]) };
  }
  function load(href) {
    if (!bands.has(href)) {
      let showRough;
      const early = new Promise((resolve) => { showRough = resolve; });
      const full = loadBand(href, showRough);
      full.catch(() => bands.delete(href)); // let a later attempt try again
      bands.set(href, { full, first: Promise.race([early, full]) });
    }
    return bands.get(href);
  }
  const band = (href) => load(href).full;

  const halfRange = (variable) => (variable.display_range[1] - variable.display_range[0]) / 2;

  async function point(params) {
    const cat = await catalogue();
    const variable = params.get('variable') || 'lst';
    const lon = +params.get('lon'), lat = +params.get('lat');
    const [x, y] = toUtm(lon, lat);
    const results = await Promise.all([...cat.years.values()].map(async ({ year, assets, medians }) => {
      const [raster, source] = await Promise.all([open(assets[variable]), open(assets.source)]);
      const col = Math.floor((x - raster.x0) / raster.rx);
      const row = Math.floor((raster.y0 - y) / raster.ry);
      if (!(col >= 0 && col < raster.width && row >= 0 && row < raster.height)) fail('Point is outside the raster extent.');
      const window = [col, row, col + 1, row + 1];
      const [[value], [code]] = await Promise.all([readWindow(raster, window), readWindow(source, window)]);
      return {
        year,
        value: Number.isFinite(value) ? value : null,
        source: [null, 'observed', 'gap-filled'][code],
        scene_median: medians[variable]
      };
    }));
    if (results.every((r) => r.value === null)) fail('No data at this point (outside the study area).');
    return { variable, unit: cat.variables[variable].unit, results };
  }

  function selfIntersects(ring) {
    const side = (a, b, c) => Math.sign((b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0]));
    const n = ring.length - 1;
    for (let i = 0; i < n; i++) {
      for (let j = i + 2; j < n; j++) {
        if (i === 0 && j === n - 1) continue;
        const [a, b, c, d] = [ring[i], ring[i + 1], ring[j], ring[j + 1]];
        if (side(a, b, c) * side(a, b, d) < 0 && side(c, d, a) * side(c, d, b) < 0) return true;
      }
    }
    return false;
  }

  function inside(ring, x, y) {
    let hit = false;
    for (let i = 0, j = ring.length - 1; i < ring.length; j = i++) {
      const [xi, yi] = ring[i], [xj, yj] = ring[j];
      if ((yi > y) !== (yj > y) && x < ((xj - xi) * (y - yi)) / (yj - yi) + xi) hit = !hit;
    }
    return hit;
  }

  const area = (ring) => Math.abs(ring.slice(1).reduce((sum, p, i) => sum + ring[i][0] * p[1] - p[0] * ring[i][1], 0)) / 2;

  // Linear interpolation, as numpy.percentile does by default.
  function percentile(sorted, p) {
    const at = (sorted.length - 1) * p, low = Math.floor(at);
    return sorted[low] + (sorted[Math.min(low + 1, sorted.length - 1)] - sorted[low]) * (at - low);
  }

  async function summary(variable, year, params) {
    const cat = await catalogue();
    const { assets, medians } = cat.years.get(year);
    const [{ raster, data }, { data: codes }] = await Promise.all([band(assets[variable]), band(assets.source)]);
    const median = medians[variable];
    const offset = params.get('relative') === 'true' ? median : 0; // limits are in the units on screen
    const limit = (name, other) => (params.has(name) ? +params.get(name) + offset : other);
    const low = limit('min', -Infinity), high = limit('max', Infinity);
    const observed = params.get('observed') === 'true';
    let total = 0;
    const values = data.filter((v, i) => Number.isFinite(v) && ++total && (!observed || codes[i] === 1)).sort();
    const pixels = values.reduce((n, v) => n + (v >= low && v <= high), 0);
    return {
      pixels,
      percent: (100 * pixels) / total,
      km2: (pixels * raster.rx * raster.ry) / 1e6,
      p10: percentile(values, 0.1) - offset,
      p90: percentile(values, 0.9) - offset,
      scene_median: median
    };
  }

  async function stats({ geometry, variable, observed_only }) {
    const cat = await catalogue();
    // A MultiPolygon is a list of polygons; each polygon is an outer ring followed by holes.
    const polygons = geometry.type === 'MultiPolygon' ? geometry.coordinates : [geometry.coordinates];
    const lonLatRings = polygons.flat();
    if (lonLatRings.reduce((n, r) => n + r.length, 0) > MAX_VERTICES) fail(`geometry has more than ${MAX_VERTICES} vertices.`);
    if (lonLatRings.some(selfIntersects)) fail('geometry is empty or invalid (for example self-intersecting).');
    const rings = lonLatRings.map((r) => r.map(([lon, lat]) => toUtm(lon, lat)));
    const corners = rings.flat();
    const polygonArea = polygons.reduce((total, [outer, ...holes]) =>
      total + [outer, ...holes].reduce((sum, r, i) => sum + (i ? -1 : 1) * area(r.map(([lon, lat]) => toUtm(lon, lat))), 0), 0);
    const all = await Promise.all([...cat.years.values()].map(async ({ year, assets, medians }) => {
      const [raster, source] = await Promise.all([open(assets[variable]), open(assets.source)]);
      const cols = corners.map((p) => (p[0] - raster.x0) / raster.rx);
      const rows = corners.map((p) => (raster.y0 - p[1]) / raster.ry);
      const window = [
        Math.max(0, Math.floor(Math.min(...cols))), Math.max(0, Math.floor(Math.min(...rows))),
        Math.min(raster.width, Math.ceil(Math.max(...cols))), Math.min(raster.height, Math.ceil(Math.max(...rows)))
      ];
      if (window[0] >= window[2] || window[1] >= window[3]) fail('Polygon is outside the raster extent.');
      const [data, codes] = await Promise.all([readWindow(raster, window), readWindow(source, window)]);
      const width = window[2] - window[0];

      let picked = [];
      for (let k = 0; k < data.length; k++) {
        const x = raster.x0 + (window[0] + (k % width) + 0.5) * raster.rx;
        const y = raster.y0 - (window[1] + Math.floor(k / width) + 0.5) * raster.ry;
        // Even-odd over all rings, so holes are left out.
        if (rings.filter((r) => inside(r, x, y)).length % 2) picked.push(k);
      }
      // No pixel centre inside: use the pixels under the corners.
      const small = picked.length === 0;
      if (small) {
        picked = [...new Set(corners.map((_, i) => {
          const col = Math.floor(cols[i]) - window[0], row = Math.floor(rows[i]) - window[1];
          return col >= 0 && col < width && row >= 0 && row < window[3] - window[1] ? row * width + col : -1;
        }))].filter((k) => k >= 0);
      }
      let keep = picked.filter((k) => Number.isFinite(data[k]));
      if (!keep.length) fail('No data inside this polygon (outside the study area).');
      if (observed_only) {
        keep = keep.filter((k) => codes[k] === 1);
        if (!keep.length) return null;
      }

      const values = keep.map((k) => data[k]).sort((a, b) => a - b);
      const mean = values.reduce((s, v) => s + v, 0) / values.length;
      return {
        year,
        scene_median: medians[variable],
        pixels: values.length,
        mean,
        std: Math.sqrt(values.reduce((s, v) => s + (v - mean) ** 2, 0) / values.length),
        min: values[0],
        p10: percentile(values, 0.1),
        median: percentile(values, 0.5),
        p90: percentile(values, 0.9),
        max: values[values.length - 1],
        gap_filled_percent: (100 * keep.filter((k) => codes[k] === 2).length) / keep.length,
        data_coverage: small ? null : Math.min(1, (keep.length * raster.rx * raster.ry) / polygonArea),
        smaller_than_pixel: small
      };
    }));
    const results = all.filter(Boolean);
    if (!results.length) fail('No observed pixels inside this polygon.');
    return { variable, unit: cat.variables[variable].unit, results };
  }

  async function api(path, options) {
    const url = new URL(path, 'http://local/');
    const [, route, key, year] = url.pathname.split('/');
    const cat = await catalogue();
    if (route === 'layers') {
      return {
        variables: cat.variables,
        bbox: cat.bbox,
        caveats: cat.caveats,
        years: [...cat.years.values()]
      };
    }
    if (route === 'legend') {
      const relative = url.searchParams.get('relative') === 'true';
      const colours = cat.colormaps[relative ? 'relative' : key];
      const half = halfRange(cat.variables[key]);
      return {
        range: relative ? [-half, half] : cat.variables[key].display_range,
        unit: cat.variables[key].unit,
        colours: [0, 51, 102, 153, 204, 255].map((i) => `rgb(${colours[i]})`)
      };
    }
    if (route === 'summary') return summary(key, +year, url.searchParams);
    if (route === 'point') return point(url.searchParams);
    if (route === 'stats') return stats(JSON.parse(options.body));
    return fail('Unknown request.');
  }

  const CanvasLayer = L.GridLayer.extend({
    createTile(coords, done) {
      const size = this.getTileSize();
      const canvas = document.createElement('canvas');
      canvas.width = size.x;
      canvas.height = size.y;
      this.paint(canvas, coords).then(() => done(null, canvas), (error) => done(error, canvas));
      return canvas;
    },
    // Draw what is there first, then draw again if the full layer was still on its way.
    async paint(canvas, coords) {
      const cat = await catalogue();
      const { first, full } = load(cat.years.get(this.options.year).assets[this.options.variable]);
      const ready = await first;
      await this.draw(canvas, coords, ready);
      full.then((final) => (final === ready ? null : this.draw(canvas, coords, final))).catch(() => {});
    },
    async draw(canvas, coords, { raster, data }) {
      const { variable, year, relative, minimum, maximum, observed } = this.options;
      const cat = await catalogue();
      const { assets, medians } = cat.years.get(year);
      const colours = cat.colormaps[relative ? 'relative' : variable];
      let [low, high] = cat.variables[variable].display_range;
      if (relative) { // centre the colours on that date's median
        const median = medians[variable];
        const half = halfRange(cat.variables[variable]);
        [low, high] = [median - half, median + half];
      }
      const { width, height } = canvas;
      const codes = observed ? (await band(assets.source)).data : null;
      const offset = relative ? medians[variable] : 0;
      const shownMin = minimum === null ? -Infinity : minimum + offset;
      const shownMax = maximum === null ? Infinity : maximum + offset;
      // Project a coarse lattice and interpolate between its nodes.
      if (!this._map) return; // removed while its data was loading
      const step = 32;
      const lattice = [];
      for (let j = 0; j <= height / step; j++) {
        lattice[j] = [];
        for (let i = 0; i <= width / step; i++) {
          const p = L.point(coords.x * width + i * step, coords.y * height + j * step);
          const ll = this._map.unproject(p, coords.z);
          lattice[j][i] = toUtm(ll.lng, ll.lat);
        }
      }
      if (!this._map) return; // removed while its data was loading
      const context = canvas.getContext('2d');
      const pixels = context.createImageData(width, height);
      for (let py = 0; py < height; py++) {
        const j = Math.floor(py / step), v = (py + 0.5) / step - j;
        for (let px = 0; px < width; px++) {
          const i = Math.floor(px / step), u = (px + 0.5) / step - i;
          const mix = (axis) =>
            (lattice[j][i][axis] * (1 - u) + lattice[j][i + 1][axis] * u) * (1 - v) +
            (lattice[j + 1][i][axis] * (1 - u) + lattice[j + 1][i + 1][axis] * u) * v;
          const col = Math.floor((mix(0) - raster.x0) / raster.rx);
          const row = Math.floor((raster.y0 - mix(1)) / raster.ry);
          if (col < 0 || col >= raster.width || row < 0 || row >= raster.height) continue;
          const value = data[row * raster.width + col];
          if (!Number.isFinite(value) || value < shownMin || value > shownMax) continue;
          if (codes && codes[row * raster.width + col] !== 1) continue;
          const scaled = Math.max(0, Math.min(255, Math.round((255 * (value - low)) / (high - low))));
          pixels.data.set([...colours[scaled], 255], (py * width + px) * 4);
        }
      }
      context.putImageData(pixels, 0, 0);
    }
  });

  window.backend = {
    api,
    layer: (variable, year, options) => new CanvasLayer({ ...options, variable, year: +year })
  };
})();
