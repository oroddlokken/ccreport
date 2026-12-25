// One entity's charts. Each spec from the server carries its own axis, its
// traces and the unit they are in -- four plots rather than one with a toggle,
// because dollars, tokens and calls do not share a scale.

(function () {
  const specs = JSON.parse(document.getElementById("chart-data").textContent);
  const styles = getComputedStyle(document.documentElement);
  const colors = window.CCREPORT_COLORS;
  const INK = styles.getPropertyValue("--dim").trim();
  const GRID = styles.getPropertyValue("--line").trim();

  function stamp(value) {
    // A date alone is midnight local; an hour stamp already says which hour.
    return Date.parse(value.length > 10 ? value : value + "T00:00:00") / 1000;
  }

  // Short ticks keep the y axis inside its gutter: "$1.9k" fits where
  // "$1,900.00" clips against the plot.
  function compact(value) {
    if (value >= 1e9) return (value / 1e9).toFixed(value >= 1e10 ? 0 : 1) + "B";
    if (value >= 1e6) return (value / 1e6).toFixed(value >= 1e7 ? 0 : 1) + "M";
    if (value >= 1e3) return (value / 1e3).toFixed(value >= 1e4 ? 0 : 1) + "k";
    return Number.isInteger(value) ? String(value) : value.toFixed(2);
  }

  // Daily points carry no clock; an hourly axis gets date and 24h time in the
  // reader's locale instead of uPlot's "12:00am" default.
  const dayFmt = new Intl.DateTimeFormat(CCREPORT_LOCALE, { dateStyle: "medium" });
  const hourFmt = new Intl.DateTimeFormat(CCREPORT_LOCALE, { dateStyle: "short", timeStyle: "short" });

  function tick(unit) {
    if (unit === "usd") return (u, values) => values.map((v) => "$" + compact(v));
    if (unit === "tokens") return (u, values) => values.map((v) => compact(v));
    if (unit === "percent") return (u, values) => values.map((v) => v + "%");
    return (u, values) => values.map((v) => v);
  }

  // An account's colour is its own, "Other" is grey, and anything else takes the
  // palette in the order the traces come.
  function hue(trace, i) {
    if (trace.folded) return INK;
    return colors[(trace.slot ?? i) % colors.length];
  }

  // The legend's numbers: uPlot's default follows the browser's locale, and
  // every other amount on the page is in English.
  const amount = new Intl.NumberFormat(CCREPORT_NUMBERS, { maximumFractionDigits: 2 });
  const dollars = new Intl.NumberFormat(CCREPORT_NUMBERS, { style: "currency", currency: "USD" });
  function value(unit) {
    return (u, v) => {
      if (v == null) return "--";
      if (unit === "usd") return dollars.format(v);
      return amount.format(v) + (unit === "percent" ? "%" : "");
    };
  }

  // Tokens are drawn on a log scale: cache reads are about fifty times the rest,
  // which a scale from zero draws as a flat line. Whole powers of ten at both
  // ends, and those are the ticks.
  function decades(traces) {
    const values = traces.flatMap((t) => t.values).filter((v) => v > 0);
    if (!values.length) return null;
    const low = Math.floor(Math.log10(Math.min(...values)));
    const high = Math.ceil(Math.log10(Math.max(...values)));
    return Array.from({ length: Math.max(high - low, 1) + 1 }, (_, i) => 10 ** (low + i));
  }

  // The points a line cannot show: the ones with a gap on both sides.
  function alone(u, si) {
    const values = u.data[si];
    return values.map((_, i) => i).filter((i) =>
      values[i] != null && values[i - 1] == null && values[i + 1] == null);
  }

  function yScale(spec, steps) {
    if (steps) return { distr: 3, range: () => [steps[0], steps[steps.length - 1]] };
    // A quota is read against all of it, and it can pass 100%.
    if (spec.unit === "percent") return { range: (u, min, max) => [0, Math.max(100, max * 1.02)] };
    // From zero, as on the dashboard: a bar's height is its value.
    return { range: (u, min, max) => [0, max * 1.08 || 1] };
  }

  function draw(spec, box) {
    const xs = spec.axis.map(stamp);
    // A lone series is drawn as bars, except a fill curve: a quota rising over
    // hours is a line, and one machine reporting it is the ordinary case.
    const bars = spec.traces.length === 1 && spec.unit !== "percent";
    // Half a bucket at each end, or the plot's edges cut the first and last bar
    // in half. On every chart, so a day is at the same place in all of them.
    const steps = spec.unit === "tokens" ? decades(spec.traces) : null;
    const last = xs[xs.length - 1];
    const until = spec.until ? Math.max(stamp(spec.until), last) : last;
    const pad = xs.length > 1 ? (xs[1] - xs[0]) / 2 : 43200;
    const when = spec.axis.some((v) => v.length > 10) ? hourFmt : dayFmt;
    const opts = {
      width: box.clientWidth || 480,
      height: 200,
      // Live, so moving across the plot reads the values out under the title
      // instead of asking the eye to measure against the axis.
      legend: { live: true },
      // One sync key for the page: the charts share a time axis, so hovering
      // a day in one reads the same day out in all of them.
      cursor: { x: true, y: false, sync: { key: "ccreport-detail" } },
      series: [
        { value: (u, ts) => (ts == null ? "--" : when.format(new Date(ts * 1000))) },
        ...spec.traces.map((trace, i) => ({
          label: trace.label,
          stroke: hue(trace, i),
          // The trace's own value: a zero the log scale leaves out is still a zero.
          value: (u, v, si, at) => value(spec.unit)(u, at == null ? null : trace.values[at]),
          // No fill on a log scale: its area has no zero to start from.
          fill: steps ? undefined : hue(trace, i) + (bars ? "cc" : "22"),
          width: 2,
          paths: bars
            ? uPlot.paths.bars({ size: [0.7, 40], radius: 0.05 })
            : uPlot.paths.spline(),
          points: bars ? { show: false } : { show: true, filter: alone },
        })),
      ],
      scales: {
        // uPlot widens an axis of one point by years, so that one is fixed.
        // Zoomed in, the end is the reader's; otherwise it is the window's reset.
        x: {
          range: (u, min, max) => (xs.length > 1
            ? [min - pad, (max === last ? until : max) + pad] : [xs[0] - pad, Math.max(until, xs[0]) + pad]),
        },
        y: yScale(spec, steps),
      },
      axes: [
        { stroke: INK, grid: { stroke: GRID } },
        { stroke: INK, grid: { stroke: GRID }, size: 60, values: tick(spec.unit),
          ...(steps ? { splits: () => steps, filter: (u, splits) => splits } : {}) },
      ],
    };
    // Zero has no place on a log scale, so it is a gap there.
    const drawn = spec.traces.map((t) => (steps ? t.values.map((v) => v || null) : t.values));
    return new uPlot(opts, [xs, ...drawn], box);
  }

  const drawn = [];
  specs.forEach((spec) => {
    const box = document.querySelector(`[data-chart="${spec.key}"] .plot`);
    if (!box) return;
    if (!spec.axis.length) {
      // An empty bordered panel under a title reads as broken; say why.
      box.classList.add("dim");
      box.textContent = "Nothing in this range.";
      return;
    }
    drawn.push([spec, box, draw(spec, box)]);
  });

  // One resize per frame, reads before writes, so four charts do not
  // interleave layout reads and writes while a window edge is dragged.
  let raf = 0;
  window.addEventListener("resize", () => {
    cancelAnimationFrame(raf);
    raf = requestAnimationFrame(() => {
      const widths = drawn.map((entry) => entry[1].clientWidth || 480);
      drawn.forEach((entry, i) => entry[2].setSize({ width: widths[i], height: 200 }));
    });
  });
})();
