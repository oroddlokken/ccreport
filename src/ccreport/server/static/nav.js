// On a phone the nav is wider than the screen and scrolls sideways, with no
// scrollbar. Start it at the current page's link, which can be past the edge.
document.addEventListener("DOMContentLoaded", function () {
  const nav = document.querySelector("header nav");
  const current = nav && nav.querySelector("[aria-current]");
  if (!current) return;
  const box = nav.getBoundingClientRect();
  const link = current.getBoundingClientRect();
  nav.scrollLeft += link.left + link.width / 2 - (box.left + box.width / 2);
});
