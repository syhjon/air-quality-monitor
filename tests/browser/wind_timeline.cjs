// Run from the repository root with locally installed Playwright and Leaflet.
const assert = require('node:assert/strict');
const {execFileSync} = require('node:child_process');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');

const [playwright, chrome, leaflet, database] = process.argv.slice(2);
const {chromium} = require(playwright);
const html = readFileSync('src/air_quality_monitor/web/index.html', 'utf8');
const fixture = JSON.parse(execFileSync('python3', ['-c', `
import json
import sqlite3
import sys
from pathlib import Path
from unittest.mock import patch
from src.air_quality_monitor.adapters.sqlite.wind import WindArchive
from src.air_quality_monitor.application.wind import WindObservations

uri = Path(sys.argv[1]).resolve().as_uri() + '?immutable=1'
archive = WindArchive(lambda: sqlite3.connect(uri, uri=True))
wind = WindObservations(archive, None, None)
end = 1796972100  # December 11, 2026 14:55 in Taiwan.
last = end // 3600 * 3600
first = last - 72 * 3600
rows, catalog = archive.versions(first, last)
hours = {}
with patch('src.air_quality_monitor.application.wind.expected_slot', return_value=end):
    for start in range(first, last+1, 12*3600):
        hours.update(wind.wind_timeline(start, min(last, start+11*3600))['hours'])
print(json.dumps(dict(end=end, hours=hours, versions={h:[f,m] for h,f,m in rows},
                      catalog=catalog[0])))
`, database], {encoding: 'utf8', maxBuffer: 16 * 1024 * 1024}));

async function main() {
  const browser = await chromium.launch({executablePath: chrome, headless: true});
  try {
    const page = await browser.newPage({viewport: {width: 1280, height: 900}});
    const errors = [], requests = {wind: 0, warm: 0, pm: 0};
    const {hours, end, versions, catalog} = fixture;
    const start = end - 72 * 3600;
    const status = {start, end, latest: end, archive_floor: start, available_slots: 865,
      range_slots: 865, wind_hour_versions: versions, wind_catalog_version: catalog,
      hour_versions: {}, catalog_generation: 1};
    let unblock;
    const warmGate = new Promise(resolve => { unblock = resolve; });
    page.on('pageerror', error => errors.push(String(error)));
    await page.route('**/*', async route => {
      const url = new URL(route.request().url());
      if (url.hostname === 'unpkg.com' && url.pathname.endsWith('/leaflet.js'))
        return route.fulfill({path: join(leaflet, 'leaflet.js'), contentType: 'text/javascript',
          headers: {'Access-Control-Allow-Origin': '*'}});
      if (url.hostname === 'unpkg.com' && url.pathname.endsWith('/leaflet.css'))
        return route.fulfill({path: join(leaflet, 'leaflet.css'), contentType: 'text/css',
          headers: {'Access-Control-Allow-Origin': '*'}});
      if (url.hostname !== 'air.test') return route.abort();
      if (url.pathname === '/') return route.fulfill({body: html, contentType: 'text/html'});
      if (url.pathname === '/api/history/status') return route.fulfill({json: status});
      if (url.pathname === '/api/history/city-landmarks') return route.fulfill({json: {rows: []}});
      if (url.pathname === '/api/history/search') {
        // Deliberately keep PM2.5 pending while the user drags the slider.
        requests.pm++;
        return;
      }
      if (url.pathname === '/api/wind/snapshot') {
        requests.wind++;
        const slot = Number(url.searchParams.get('slot'));
        const frame = hours[Math.floor(slot / 3600)*3600].frames.find(d => d.wind_slot === slot);
        return route.fulfill({json: frame}).catch(() => {});
      }
      if (url.pathname === '/api/wind/timeline') {
        requests.warm++;
        await warmGate;
        const subset = Object.fromEntries(Object.entries(hours).filter(([hour]) =>
          hour >= Number(url.searchParams.get('start')) && hour <= Number(url.searchParams.get('end'))));
        return route.fulfill({json: {hours: subset}}).catch(() => {});
      }
      return route.abort();
    });
    await page.goto('http://air.test/');
    await page.waitForFunction(() => windData?.available, null, {timeout: 5000});
    await page.evaluate(() => sensorMap.setView([24, 120.8], 8, {animate: false}));

    const cold = end - 1800;
    await page.evaluate(slot => choose(slot), cold);
    await page.waitForFunction(slot => windData?.slot === slot && windMarkers.size > 0 && current === null,
      cold, {timeout: 5000});
    assert.ok(requests.pm > 0);
    assert.equal(requests.wind, 2, 'cold selection must issue one independent snapshot request');
    unblock();
    const targets = [end - 9000, end - 172800, end - 81000, end - 1500, end - 26100, end - 7200];
    await page.waitForFunction(slots => slots.every(slot => cachedWind(slot)?.available), targets,
      {timeout: 12000});
    const before = requests.wind;
    const times = await page.evaluate(slots => slots.map(slot => {
      const t = performance.now(), slider = document.getElementById('timeline');
      slider.value = String((slot - (windowEnd-range*3600))/300);
      slider.dispatchEvent(new Event('input'));
      if (current !== null || windData?.slot !== slot ||
          windData?.wind_slot !== Math.floor(slot/600)*600 ||
          !document.querySelector('.wind-point .wind-arrow'))
        throw Error('Expected selected wind markers within the input event at ' + slot);
      return performance.now() - t;
    }), targets);
    assert.equal(requests.wind, before, 'warm frames must not query snapshots');
    assert.deepEqual(errors, []);
    console.log(JSON.stringify({chrome: browser.version(), warmRequests: requests.warm,
      coldIndependentOfPM: true, cachedSelections: targets.length, elapsedMs: times}));
  } finally {
    await browser.close();
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
