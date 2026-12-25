// The project list's filter: hides rows as the field is typed in. The server
// applies the same rule to ?q=, which is what a reload and a save come back to.

(function () {
  const form = document.querySelector("form.filter");
  if (!form) return;
  const field = form.querySelector("input[name=q]");
  const status = form.querySelector("[role=status]");
  const rows = [...document.querySelectorAll("tbody tr")].map((row) => {
    const alias = row.querySelector("input[name=alias]");
    // defaultValue: the saved name, not one half typed into the row.
    const text = [row.cells[1].textContent.trim(), alias.defaultValue, row.cells[0].textContent.trim()];
    return { row, text: text.join("\n").toLowerCase(), q: row.querySelector("input[name=q]") };
  });
  // Typing already filters, so the button is for a page without scripting.
  form.querySelector("button").hidden = true;

  function apply() {
    const wanted = field.value.trim().toLowerCase();
    let shown = 0;
    for (const entry of rows) {
      entry.row.hidden = !entry.text.includes(wanted);
      entry.q.value = field.value;
      if (!entry.row.hidden) shown += 1;
    }
    status.textContent = `${shown} of ${rows.length}`;
    const url = new URL(window.location.href);
    if (wanted) url.searchParams.set("q", field.value);
    else url.searchParams.delete("q");
    history.replaceState(null, "", url.pathname + url.search);
  }

  field.addEventListener("input", apply);
  form.addEventListener("submit", (e) => e.preventDefault());
})();
