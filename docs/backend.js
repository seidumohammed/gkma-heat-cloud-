// Static replacement for api.py, used on GitHub Pages. It reads the COGs listed
// in the STAC catalogue straight from the browser with HTTP range requests.
(() => {
  const UTM = '+proj=utm +zone=30 +datum=WGS84 +units=m +no_defs'; // EPSG:32630
  const toUtm = (lon, lat) => proj4('WGS84', UTM, [lon, lat]);
  const images = new Map();
  const bands = new Map();
  let loading;

  const fail = (text) => { throw new Error(text); };
  const getJson = async (url) => {
    const response = await fetch(url);
    if (!response.ok) fail(`Could not load ${url.pathname}.`);
    return response.json();
  };

  async function loadCatalogue() {
    const catalogUrl = new URL('data/stac/catalog.json', document.baseURI);
    const catalog = await getJson(catalogUrl);
    const collectionUrl = new URL(catalog.links.find((l) => l.rel === 'child').href, catalogUrl);
    const collection = await getJson(collectionUrl);
    const items = await Promise.all(collection.links.filter((l) => l.rel === 'item').map(async (link) => {
      const url = new URL(link.href, collectionUrl);
      return { url, item: await getJson(url) };
    }));
    const years = new Map();
    items.sort((a, b) => a.item.properties['gkma:year'] - b.item.properties['gkma:year']);
    for (const { url, item } of items) {
      const assets = {};
      for (const [key, asset] of Object.entries(item.assets)) assets[key] = new URL(asset.href, url).href;
      years.set(item.properties['gkma:year'], { item, assets });
    }
    const config = await getJson(new URL('data/site.json', document.baseURI));
    return { variables: collection['gkma:variables'], bbox: collection.extent.spatial.bbox[0], years, config };
  }
  const catalogue = () => (loading ??= loadCatalogue());

  function open(href) {
    if (!images.has(href)) {
      images.set(href, GeoTIFF.fromUrl(href).then((tiff) => tiff.getImage()).then((image) => {
        const [x0, y0] = image.getOrigin();
        const [rx, ry] = image.getResolution();
        return { image, x0, y0, rx, ry: Math.abs(ry), width: image.getWidth(), height: image.getHeight() };
      }));
    }
    return images.get(href);
  }

  // Window as [col0, row0, col1, row1]; only the COG blocks it touches are requested.
  async function readWindow(raster, window) {
    return (await raster.image.readRasters({ window, samples: [0] }))[0];
  }

  async function point(params) {
    const cat = await catalogue();
    const variable = params.get('variable') || 'lst';
    const lon = +params.get('lon'), lat = +params.get('lat');
    const [x, y] = toUtm(lon, lat);
    const results = [];
    for (const [year, { assets }] of cat.years) {
      const raster = await open(assets[variable]);
      const col = Math.floor((x - raster.x0) / raster.rx);
      const row = Math.floor((raster.y0 - y) / raster.ry);
      if (!(col >= 0 && col < raster.width && row >= 0 && row < raster.height)) fail('Point is outside the raster extent.');
      const window = [col, row, col + 1, row + 1];
      const value = (await readWindow(raster, window))[0];
      const code = (await readWindow(await open(assets.source), window))[0];
      results.push({ year, value: Number.isFinite(value) ? value : null, source: [null, 'observed', 'gap-filled'][code] });
    }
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

  async function stats({ geometry, variable }) {
    const cat = await catalogue();
    if (selfIntersects(geometry.coordinates[0])) fail('geometry is empty or invalid (for example self-intersecting).');
    const ring = geometry.coordinates[0].map(([lon, lat]) => toUtm(lon, lat));
    const results = [];
    for (const [year, { assets }] of cat.years) {
      const raster = await open(assets[variable]);
      const cols = ring.map((p) => (p[0] - raster.x0) / raster.rx);
      const rows = ring.map((p) => (raster.y0 - p[1]) / raster.ry);
      const window = [
        Math.max(0, Math.floor(Math.min(...cols))), Math.max(0, Math.floor(Math.min(...rows))),
        Math.min(raster.width, Math.ceil(Math.max(...cols))), Math.min(raster.height, Math.ceil(Math.max(...rows)))
      ];
      if (window[0] >= window[2] || window[1] >= window[3]) fail('Polygon is outside the raster extent.');
      const data = await readWindow(raster, window);
      const codes = await readWindow(await open(assets.source), window);
      const width = window[2] - window[0];

      let picked = [];
      for (let k = 0; k < data.length; k++) {
        const x = raster.x0 + (window[0] + (k % width) + 0.5) * raster.rx;
        const y = raster.y0 - (window[1] + Math.floor(k / width) + 0.5) * raster.ry;
        if (inside(ring, x, y)) picked.push(k);
      }
      // No pixel centre inside: use the pixels under the corners.
      const small = picked.length === 0;
      if (small) {
        picked = [...new Set(ring.map((_, i) => {
          const col = Math.floor(cols[i]) - window[0], row = Math.floor(rows[i]) - window[1];
          return col >= 0 && col < width && row >= 0 && row < window[3] - window[1] ? row * width + col : -1;
        }))].filter((k) => k >= 0);
      }
      const keep = picked.filter((k) => Number.isFinite(data[k]));
      if (!keep.length) fail('No data inside this polygon (outside the study area).');

      const values = keep.map((k) => data[k]).sort((a, b) => a - b);
      const mean = values.reduce((s, v) => s + v, 0) / values.length;
      results.push({
        year,
        pixels: values.length,
        mean,
        std: Math.sqrt(values.reduce((s, v) => s + (v - mean) ** 2, 0) / values.length),
        min: values[0],
        p10: percentile(values, 0.1),
        median: percentile(values, 0.5),
        p90: percentile(values, 0.9),
        max: values[values.length - 1],
        gap_filled_percent: (100 * keep.filter((k) => codes[k] === 2).length) / keep.length,
        data_coverage: small ? null : Math.min(1, (keep.length * raster.rx * raster.ry) / area(ring)),
        smaller_than_pixel: small
      });
    }
    return { variable, unit: cat.variables[variable].unit, results };
  }

  async function api(path, options) {
    const url = new URL(path, 'http://local/');
    const [, route, key] = url.pathname.split('/');
    const cat = await catalogue();
    if (route === 'layers') {
      return {
        variables: cat.variables,
        bbox: cat.bbox,
        caveats: cat.config.caveats,
        years: [...cat.years].map(([year, { item }]) => ({
          year,
          date: item.properties.datetime.slice(0, 10),
          scene: item.properties['gkma:scene'],
          gap_filled_percent: item.properties['gkma:gap_filled_percent']
        }))
      };
    }
    if (route === 'legend') {
      const colours = cat.config.colormaps[key];
      return {
        range: cat.variables[key].display_range,
        unit: cat.variables[key].unit,
        colours: [0, 51, 102, 153, 204, 255].map((i) => `rgb(${colours[i]})`)
      };
    }
    if (route === 'point') return point(url.searchParams);
    if (route === 'stats') return stats(JSON.parse(options.body));
    return fail('Unknown request.');
  }

  // The rasters are small, so each displayed layer is read whole once and kept.
  function band(href) {
    if (!bands.has(href)) {
      bands.set(href, open(href).then(async (raster) =>
        ({ raster, data: await readWindow(raster, [0, 0, raster.width, raster.height]) })));
    }
    return bands.get(href);
  }

  const CanvasLayer = L.GridLayer.extend({
    createTile(coords, done) {
      const size = this.getTileSize();
      const canvas = document.createElement('canvas');
      canvas.width = size.x;
      canvas.height = size.y;
      this.draw(canvas, coords).then(() => done(null, canvas), (error) => done(error, canvas));
      return canvas;
    },
    async draw(canvas, coords) {
      const { variable, year } = this.options;
      const cat = await catalogue();
      const { raster, data } = await band(cat.years.get(year).assets[variable]);
      const colours = cat.config.colormaps[variable];
      const [low, high] = cat.variables[variable].display_range;
      const { width, height } = canvas;
      // Project a coarse lattice and interpolate between its nodes.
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
          if (!Number.isFinite(value)) continue;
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
