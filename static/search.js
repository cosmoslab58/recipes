// Filters the recipe list as you type; every word must appear in the recipe's name, tags or ingredients.
const q = document.getElementById("q"), items = [...document.querySelectorAll("#list li")], none = document.getElementById("none");
q.addEventListener("input", () => {
  const words = q.value.toLowerCase().split(/\s+/).filter(Boolean);
  let shown = 0;
  for (const li of items) {
    const ok = words.every(w => li.dataset.search.includes(w));
    li.hidden = !ok; if (ok) shown++;
  }
  none.hidden = shown > 0;
});
