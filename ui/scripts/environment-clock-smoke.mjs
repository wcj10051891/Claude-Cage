import assert from "node:assert/strict";
import { createWorkbench } from "./workbench-fixture.mjs";

// At this instant Taipei is already in the next year, Los Angeles is not.
const instant = new Date("2027-01-01T02:07:00Z");
for (const [timezone, language, clock12Hour, expected] of [
  ["America/Los_Angeles", "zh-CN", true, /2026\D+12\D+31.*周四.*下午\s*06:07/],
  ["Asia/Taipei", "zh-CN", false, /2027\D+01\D+01.*周五.*10:07/],
  ["America/Los_Angeles", "fr", false, /jeu.*31\D+12\D+2026.*18:07/],
  ["Invalid/Zone", "zh-CN", false, /^--:--$/],
]) {
  const { browser, page, errors } = await createWorkbench({
    waitForReady: false,
    beforeNavigate: async (page, state) => {
      await page.clock.setFixedTime(instant);
      await page.route("**/api/client/language", route =>
        route.fulfill({ json: { language, active: language } }));
      Object.assign(state.settings, { timezone, clock_12_hour: clock12Hour });
      Object.assign(state.status, {
        vm_running: true, ready: true,
        location: { ip: "192.0.2.42", country: "US", city: "Los Angeles" },
      });
    },
  });
  try {
    const bar = page.locator("footer.status-bar");
    const clock = bar.locator("time.status-clock");
    const text = await clock.innerText();
    assert.match(text, expected);
    assert.equal(await clock.getAttribute("datetime"), instant.toISOString());
    for (const width of [1051, 820]) {
      await page.setViewportSize({ width, height: 620 });
      const fits = await bar.evaluate(el => el.scrollWidth <= el.clientWidth);
      assert.ok(fits, `${language} status bar overflows at ${width}px`);
    }
    assert.deepEqual(errors, []);
    console.log(timezone, language, text);
  } finally {
    await browser.close();
  }
}

// Showing the date must not hide other status information any earlier than
// before: between the original 46rem speed threshold and 60rem, the location,
// speed, latency, microphone indicator, clock and stop control stay visible
// (labels may ellipsize) and the bar must not overflow. Below 46rem only the
// speed readout hides, as it did before the date was added.
for (const [language, clock12Hour] of [
  ["zh-CN", true],
  ["zh-CN", false],
  ["fr", false],
]) {
  const caseLabel = `${language} ${clock12Hour ? "12h" : "24h"}`;
  let transferSample = 0;
  const { browser, page, errors } = await createWorkbench({
    waitForReady: false,
    beforeNavigate: async (page, state) => {
      await page.route("**/api/client/language", route =>
        route.fulfill({ json: { language, active: language } }));
      await page.route("**/api/proxy", route =>
        route.fulfill({ json: { active: true, running: true, selected: "node-1", revision: 1 } }));
      await page.route("**/api/proxy/delay*", route =>
        route.fulfill({ json: { delay: 42 } }));
      await page.route("**/api/proxy/connections", route => {
        transferSample += 1;
        route.fulfill({
          json: {
            uploadTotal: transferSample * 1024 * 128,
            downloadTotal: transferSample * 1024 * 1024 * 2,
          },
        });
      });
      // The guest asks for the microphone, so its indicator is rendered.
      await page.route("**/api/audio/input", route =>
        route.fulfill({ json: { format: "s16le", sample_rate: 48000, channels: 1 } }));
      await page.context().routeWebSocket("**/api/audio/input*", socket => {
        socket.send(JSON.stringify({
          format: "s16le", sample_rate: 48000, channels: 1, demand: true,
        }));
      });
      Object.assign(state.settings, { timezone: "Asia/Taipei", clock_12_hour: clock12Hour });
      Object.assign(state.status, {
        vm_running: true, ready: true,
        location: { ip: "192.0.2.42", country: "US", city: "Los Angeles" },
      });
    },
  });
  try {
    const bar = page.locator("footer.status-bar");
    await bar.locator(".mic-indicator").waitFor();
    await bar.locator(".status-latency", { hasText: "42 ms" }).waitFor();
    const measure = () => bar.evaluate(el => {
      const rem = parseFloat(getComputedStyle(document.documentElement).fontSize);
      const barStyle = getComputedStyle(el);
      // Container queries measure the content box, excluding inline padding.
      const contentWidth = el.clientWidth - parseFloat(barStyle.paddingLeft) - parseFloat(barStyle.paddingRight);
      const barRect = el.getBoundingClientRect();
      const visible = selector => {
        const node = el.querySelector(selector);
        if (!node) return false;
        const style = getComputedStyle(node);
        if (style.display === "none" || style.visibility === "hidden") return false;
        const rect = node.getBoundingClientRect();
        return rect.width > 0 && rect.height > 0 && rect.left >= barRect.left && rect.right <= barRect.right;
      };
      const fitsText = selector => {
        const node = el.querySelector(selector);
        return Boolean(node && node.scrollWidth <= node.clientWidth);
      };
      return {
        barRem: contentWidth / rem,
        fits: el.scrollWidth <= el.clientWidth,
        location: visible(".status-detail"),
        speed: visible(".status-network-speed"),
        latency: visible(".status-latency"),
        microphone: visible(".mic-indicator"),
        clock: visible("time.status-clock"),
        stop: visible(":scope > button:last-child"),
        clockFits: fitsText("time.status-clock"),
        speedFits: fitsText(".status-network-speed"),
      };
    });
    for (const width of [1051, 980, 920]) {
      await page.setViewportSize({ width, height: 620 });
      const state = await measure();
      assert.ok(state.barRem > 46 && state.barRem < 60,
        `${caseLabel} ${width}px viewport is not intermediate: ${state.barRem}rem`);
      for (const item of ["location", "speed", "latency", "microphone", "clock", "stop"])
        assert.ok(state[item], `${caseLabel} ${item} not visible at ${width}px (${state.barRem}rem)`);
      assert.ok(state.fits, `${caseLabel} status bar overflows at ${width}px`);
      assert.ok(state.clockFits, `${caseLabel} clock truncated at ${width}px`);
      assert.ok(state.speedFits, `${caseLabel} speed truncated at ${width}px`);
      console.log(caseLabel, width, `${state.barRem.toFixed(1)}rem`, "all visible");
    }
    await page.setViewportSize({ width: 820, height: 620 });
    const narrow = await measure();
    assert.ok(narrow.barRem < 46, `${caseLabel} 820px viewport is not narrow: ${narrow.barRem}rem`);
    assert.equal(narrow.speed, false, `${caseLabel} speed should hide below 46rem`);
    assert.ok(narrow.location && narrow.latency && narrow.microphone && narrow.clock && narrow.stop,
      `${caseLabel} location/latency/microphone/clock/stop should stay visible below 46rem`);
    assert.ok(narrow.fits, `${caseLabel} status bar overflows at 820px`);
    assert.ok(narrow.clockFits, `${caseLabel} clock truncated at 820px`);
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
}
