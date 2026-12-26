// The dashboard's two toggles and the chart they drive: which series uPlot
// draws, and which breakdown table is visible. The page itself is
// server-rendered.

(function () {
  const payload = JSON.parse(document.getElementById("chart-data").textContent);
  const box = document.getElementById("chart");
  if (!box) return;
  if (!payload.days.length) {
    // An unexplained gap under the Daily heading reads as broken; say why it is empty.
    box.classList.add("dim");
    box.textContent = "Nothing in this range.";
    return;
  }

  const styles = getComputedStyle(document.documentElement);
  const COLORS = window.CCREPORT_COLORS;
  const INK = styles.getPropertyValue("--dim").trim();
  const GRID = styles.getPropertyValue("--line").trim();

  const xs = payload.days.map((day) => Date.parse(day + "T00:00:00") / 1000);
  const selected = document.querySelector(".toggle.metric.on");
  let metric = selected ? selected.dataset.metric : "cost";
  let chart = null;
  const HEIGHT = 300;
  // uPlot's own steps from a day up; it reads 30 as a month and 365 as a year.
  const DAY_STEPS = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 15, 30, 60, 90, 120, 180, 365, 730, 1825];

  // Short ticks keep the y axis inside its gutter: "$1.9k" fits where
  // "$1,900.00" clips against the plot.
  function compact(value) {
    if (value >= 1e9) return (value / 1e9).toFixed(value >= 1e10 ? 0 : 1) + "B";
    if (value >= 1e6) return (value / 1e6).toFixed(value >= 1e7 ? 0 : 1) + "M";
    if (value >= 1e3) return (value / 1e3).toFixed(value >= 1e4 ? 0 : 1) + "k";
    return Number.isInteger(value) ? String(value) : value.toFixed(2);
  }

  // Both toggles are real links, so the page works with scripting off. With it
  // on, the click stays local and only rewrites the address bar — which is what
  // a reload reads to open on the tab and series last clicked. The URL is built
  // from the current one rather than the link's href: the other toggle's hrefs
  // still have what the page was rendered with, and would undo this one.
  function remember(key, value) {
    const url = new URL(window.location.href);
    url.searchParams.set(key, value);
    history.replaceState(null, "", url.pathname + "?" + url.searchParams.toString());
    // The sibling links (ranges, Refresh, the other toggle group) were also
    // rendered with the old value; rewrite their hrefs so a later click
    // keeps this choice instead of reverting it.
    const kept = document.querySelector(`form.days input[name="${key}"]`);
    if (kept) kept.value = value;
    const owner = key === "metric" ? "metric" : "dimension";
    document.querySelectorAll("a.toggle").forEach((link) => {
      if (link.classList.contains(owner)) return;
      const target = new URL(link.href);
      target.searchParams.set(key, value);
      link.href = target.pathname + "?" + target.searchParams.toString();
    });
  }

  function mark(tabs, active) {
    tabs.forEach((tab) => {
      tab.classList.toggle("on", tab === active);
      if (tab === active) {
        tab.setAttribute("aria-current", "true");
      } else {
        tab.removeAttribute("aria-current");
      }
    });
  }

  // Dragging across the chart loads the page for those days: the server folds
  // the total, the tiles and every table again. The new page opens at the same
  // scroll position, so the drag does not move the chart away from the reader.
  const SCROLL_KEY = "ccreport-span-scroll";

  function open(url) {
    sessionStorage.setItem(SCROLL_KEY, String(window.scrollY));
    window.location.assign(url);
  }

  const scrolled = sessionStorage.getItem(SCROLL_KEY);
  sessionStorage.removeItem(SCROLL_KEY);
  if (scrolled !== null) window.scrollTo(0, Number(scrolled));

  function selectDays(u) {
    const from = u.posToVal(u.select.left, "x");
    const to = u.posToVal(u.select.left + u.select.width, "x");
    let days = payload.days.filter((day, i) => xs[i] >= from && xs[i] <= to);
    // A drag between two points contains neither; take the nearest day.
    if (!days.length) days = [payload.days[u.valToIdx((from + to) / 2)]];
    const url = new URL(window.location.href);
    url.searchParams.set("from", days[0]);
    url.searchParams.set("to", days[days.length - 1]);
    open(url);
  }

  // uPlot listens to the mouse alone. A finger that moves sideways selects as
  // the mouse does; the CSS gives an up or down swipe to the page, which then
  // cancels the pointer here. A tap still reaches uPlot as a mouse event.
  function selectByTouch(u) {
    let start = null;
    const at = (e) => {
      const box = u.over.getBoundingClientRect();
      return Math.min(Math.max(e.clientX - box.left, 0), box.width);
    };
    const mark = (left, width) =>
      u.setSelect({ left, width, top: 0, height: u.over.clientHeight }, false);
    u.over.addEventListener("pointerdown", (e) => {
      if (e.pointerType === "mouse" || !e.isPrimary) return;
      start = at(e);
      u.over.setPointerCapture(e.pointerId);
    });
    u.over.addEventListener("pointermove", (e) => {
      if (start === null || !e.isPrimary) return;
      const x = at(e);
      mark(Math.min(start, x), Math.abs(x - start));
      u.setCursor({ left: x, top: u.over.clientHeight / 2 });
    });
    u.over.addEventListener("pointercancel", () => {
      start = null;
      mark(0, 0);
    });
    u.over.addEventListener("pointerup", (e) => {
      if (start === null || !e.isPrimary) return;
      const moved = Math.abs(at(e) - start);
      start = null;
      if (moved >= 8) selectDays(u);
      else mark(0, 0);
    });
  }

  function clearDays() {
    const clear = document.querySelector("a.toggle.clear");
    if (clear) open(clear.href);
  }

  function draw() {
    // Stacked: a bar is drawn from zero to its account's share plus the ones
    // under it, so the first series is the day's total and the later ones cover
    // its lower part. The legend reads the accounts' own values back.
    const own = payload.series.map((s) => s[metric]);
    const total = xs.map((_, i) => own.reduce((sum, values) => sum + values[i], 0));
    const stacked = own.map((_, k) =>
      xs.map((_x, i) => own.slice(k).reduce((sum, values) => sum + values[i], 0)));
    const data = [xs, ...stacked, total];
    // CCREPORT_NUMBERS comes from format.js; the legend follows the same rules
    // as every other number on the page.
    const usd = new Intl.NumberFormat(CCREPORT_NUMBERS, { style: "currency", currency: "USD" });
    const money = (u, v) => (v == null ? "--" : usd.format(v));
    const count = (u, v) => (v == null ? "--" : new Intl.NumberFormat(CCREPORT_NUMBERS).format(v));
    const show = metric === "cost" ? money : count;
    // Daily points have no clock time; uPlot's default would read "12:00am".
    const day = new Intl.DateTimeFormat(CCREPORT_LOCALE, { dateStyle: "medium" });
    const opts = {
      width: box.clientWidth || 640,
      height: HEIGHT,
      // Live, so the crosshair and hover points read the day's values out in
      // the legend -- without it they point at nothing.
      legend: { live: true },
      cursor: {
        // The selection is a page load, so uPlot's own zoom stays off. Under
        // 5px a drag is a click that moved.
        drag: { x: true, y: false, setScale: false, dist: 5 },
        bind: { dblclick: () => clearDays },
      },
      hooks: { setSelect: [(u) => { if (u.select.width > 0) selectDays(u); }] },
      series: [
        { value: (u, ts) => (ts == null ? "--" : day.format(new Date(ts * 1000))) },
        ...payload.series.map((s, k) => ({
          label: s.account,
          stroke: COLORS[s.slot % COLORS.length],
          fill: COLORS[s.slot % COLORS.length],
          width: 0,
          points: { show: false },
          paths: uPlot.paths.bars({ size: [0.8, 40] }),
          value: (u, v, si, i) => show(u, i == null ? null : own[k][i]),
        })),
        // In the legend alone: its bar is the first account's.
        { label: "Total", stroke: "transparent", points: { show: false }, paths: () => null, value: show },
      ],
      scales: {
        // uPlot widens an axis of one point by years; half a day on each side
        // puts the point in the middle.
        // With more points the same half day keeps the edge bars whole.
        x: {
          range: (u, min, max) => (xs.length === 1
            ? [xs[0] - 43200, xs[0] + 43200] : [min - 43200, max + 43200]),
        },
        y: { range: (u, min, max) => [0, max * 1.08 || 1] },
      },
      axes: [
        // Whole days at the least: a short selection would get ticks at 6am.
        { stroke: INK, grid: { stroke: GRID }, incrs: DAY_STEPS.map((n) => n * 86400) },
        {
          stroke: INK,
          grid: { stroke: GRID },
          size: 60,
          values: (u, ticks) => ticks.map((v) => (metric === "cost" ? "$" : "") + compact(v)),
        },
      ],
    };
    if (chart) chart.destroy();
    chart = new uPlot(opts, data, box);
    selectByTouch(chart);
  }

  const metricTabs = [...document.querySelectorAll(".toggle.metric")];
  metricTabs.forEach((tab) => {
    tab.addEventListener("click", (e) => {
      e.preventDefault();
      metric = tab.dataset.metric;
      mark(metricTabs, tab);
      remember("metric", metric);
      draw();
    });
  });

  const dimensionTabs = [...document.querySelectorAll(".toggle.dimension")];
  dimensionTabs.forEach((tab) => {
    tab.addEventListener("click", (e) => {
      e.preventDefault();
      const wanted = tab.dataset.dimension;
      mark(dimensionTabs, tab);
      document.querySelectorAll(".breakdown-clip").forEach((wrap) => {
        wrap.hidden = wrap.dataset.dimension !== wanted;
      });
      remember("by", wanted);
    });
  });

  // A resize only needs a new width, not a rebuild, and one per frame is
  // plenty while a window edge is being dragged.
  let raf = 0;
  window.addEventListener("resize", () => {
    cancelAnimationFrame(raf);
    raf = requestAnimationFrame(() => {
      if (chart) chart.setSize({ width: box.clientWidth || 640, height: HEIGHT });
    });
  });
  draw();
})();
