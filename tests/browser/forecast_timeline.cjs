// Run from the repository root with local Playwright, Chrome and Leaflet assets.
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');

const [playwright, chrome, leaflet] = process.argv.slice(2);
const {chromium} = require(playwright);
const html = readFileSync(process.env.AQ_TEST_HTML || 'src/air_quality_monitor/web/index.html', 'utf8');

const latest = 1796972700;
const end = latest + 600;
const past = latest - 3600;
const historicalTarget = past + 1800;
const station = {id: 'TC1033', hardware_id: '1', lat: 24.178, lon: 120.665, pm25: 18, flag: ''};
const history = slot => ({
  available: slot <= latest, slot, message: 'Not archived yet', center: station, radius: 10,
  origin: {mode: 'device'}, rows: [station], total: 1, count: 1, source_valid: 1,
  map_points: [[station.id, station.lat, station.lon, station.pm25, '', '', slot, '', station.hardware_id]],
});

async function main() {
  const browser = await chromium.launch({executablePath: chrome, headless: true});
  try {
    const page = await browser.newPage();
    const errors = [], searches = [];
    let blocked, release;
    const started = new Promise(resolve => { blocked = resolve; });
    const gate = new Promise(resolve => { release = resolve; });
    page.on('pageerror', error => errors.push(String(error)));
    await page.route('**/*', async route => {
      const url = new URL(route.request().url());
      if (url.hostname === 'unpkg.com' && /\/leaflet\.(css|js)$/.test(url.pathname)) {
        const file = url.pathname.split('/').at(-1);
        return route.fulfill({path: join(leaflet, file), headers: {'Access-Control-Allow-Origin': '*'},
          contentType: file.endsWith('.js') ? 'text/javascript' : 'text/css'});
      }
      if (url.hostname !== 'air.test') return route.abort();
      const slot = Number(url.searchParams.get('slot'));
      switch (url.pathname) {
        case '/': return route.fulfill({body: html, contentType: 'text/html'});
        case '/api/history/status':
          return route.fulfill({json: {start: end-72*3600, end, latest, archive_floor: end-72*3600,
            available_slots: 13, range_slots: 865, catalog_generation: 1, hour_versions: {}}});
        case '/api/history/city-landmarks': return route.fulfill({json: {rows: []}});
        case '/api/history/search':
          searches.push(slot);
          if (slot === historicalTarget) { blocked(); await gate; }
          return route.fulfill({json: history(slot)}).catch(() => {});
        case '/api/forecast':
          return route.fulfill({json: {slot, target_slot: slot+1800, wind_slot: slot-300,
            target_count: 1, predicted_count: 1, skipped: {},
            points: [{...station, pm25: 21, observed: 18, support_count: 4, transport_m: 100}]}});
        default: return route.abort();
      }
    });
    await page.goto('http://air.test/');
    const hasRing = slot => forecastResult?.slot === slot && sensorMap?.hasLayer(forecastLayer) &&
      [...forecastMarkers.values()].some(entry => entry.dash === '3 3' && sensorMap.hasLayer(entry.marker));
    const drag = slot => page.evaluate(time => {
      const slider = document.getElementById('timeline');
      slider.value = String((time-(windowEnd-range*3600))/300);
      slider.dispatchEvent(new Event('input'));
    }, slot);
    await page.waitForFunction(hasRing, latest, {timeout: 4000});
    const colors = await page.evaluate(() => ({
      sensor: [...sensorMarkers.values()][0]?.marker.options.fillColor,
      ring: [...forecastMarkers.values()][0]?.marker.options.color,
      expected: [pmColor(18), pmColor(21)],
      ticks: [...document.querySelectorAll('#mapLegend .pm-gradient-ticks span')].map(t => t.textContent),
    }));
    assert.deepEqual([colors.sensor, colors.ring], colors.expected);
    assert.notEqual(colors.sensor, colors.ring, 'two concentrations in the same old band must have distinct colors');
    assert.deepEqual(colors.ticks, ['0', '12.5', '30.5', '50.5', '125.5', '225.5', '325.5']);
    await drag(past);
    await Promise.race([started, page.waitForTimeout(4000).then(() => {throw Error('No historical request');})]);
    assert.equal(await page.evaluate(() => Boolean(forecastResult)), false);
    await drag(latest);
    await page.waitForFunction(hasRing, latest, {timeout: 2500});
    release();
    await drag(past);
    await page.waitForFunction(() => forecastResult?.mode === 'historical_actual', null, {timeout: 2500});
    await drag(end);
    await page.waitForFunction(hasRing, latest, {timeout: 2500});
    assert.deepEqual(await page.evaluate(() => [selected, follow]), [latest, true]);
    assert.ok(!searches.includes(end), 'live edge must not query an observation still awaiting collection');
    await drag(past);
    await page.waitForFunction(() => forecastResult?.mode === 'historical_actual', null, {timeout: 2500});
    const historicalRequests = searches.filter(slot => slot === historicalTarget).length;
    await page.evaluate(target => {
      const hour = fastHour(target);
      lastStatus.hour_versions[String(hour)] = [123, 4095];
      fastSync();
      fastBusy = {id: 123, hour, context: fastContext};
      clearForecast();
      fastReceive({data: {id: 123, data: {
        hour, version: fastVersion(hour), catalog_generation: lastStatus.catalog_generation, bytes: 100,
        points: [['TC1033', 24.178, 120.665, '', '', '1']], flags: [''],
        frames: {[target]: {ix: [0], pm: [25], flags: [0], meta: {slot: target, available: true}}},
      }}});
      if (forecastResult?.target_slot !== target || forecastResult.points[0]?.pm25 !== 25 ||
          !sensorMap.hasLayer(forecastLayer)) throw Error('Expected the cached historical ring in the worker callback');
    }, historicalTarget);
    assert.equal(searches.filter(slot => slot === historicalTarget).length, historicalRequests);
    assert.deepEqual(errors, []);
    console.log('PASS: restores latest dashed ring, resumes at the live edge, and draws a historical ring synchronously when its worker frame arrives.');
  } finally {
    await browser.close();
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
