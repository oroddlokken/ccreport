// Server-rendered stamps are ISO; this rewrites them in the browser's locale. The
// data attribute has the raw value, and the element's text stays with scripting
// off or on any value Intl refuses.
//
// Amounts are not rewritten. The server prints them in English, as the CLI does,
// and sentences and tiles have amounts no attribute marks: rewriting some of them
// put "55 922,81 USD" beside "$53,542". data-usd, data-nok and data-int are what
// sort.js orders a column by.
//
// undefined = the browser's own locale, for dates. Loaded in head so the chart
// scripts can share the constants; the rewrite waits for the parsed document.
const CCREPORT_LOCALE = undefined;
const CCREPORT_NUMBERS = "en-US";

document.addEventListener("DOMContentLoaded", function () {
  const stamp = new Intl.DateTimeFormat(CCREPORT_LOCALE, { dateStyle: "short", timeStyle: "short" });
  const day = new Intl.DateTimeFormat(CCREPORT_LOCALE, { dateStyle: "medium" });

  const rules = [
    ["data-ts", (v) => stamp.format(new Date(Number(v) * 1000))],
    ["data-day", (v) => day.format(new Date(v + "T00:00:00"))],
  ];
  for (const [attr, format] of rules) {
    for (const el of document.querySelectorAll("[" + attr + "]")) {
      const raw = el.getAttribute(attr);
      if (raw === "") continue;
      try {
        el.textContent = format(raw);
      } catch {
        // The server's text stays.
      }
    }
  }
});
