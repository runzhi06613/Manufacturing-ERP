(window.factoryRegister || ((_, mount) => mount()))('edit-guard', () => {
  const form = document.querySelector("[data-guarded-edit]");
  const dialog = document.querySelector("[data-edit-leave-dialog]");
  if (!form || !dialog) return;

  const lifetime = {signal: window.factoryPageSignal};
  const returnTo = form.elements.namedItem("return_to");
  const guardInputs = "[data-generator-values], [data-listing-values]";
  function formState() {
    const fields = Array.from(new FormData(form), ([name, value]) => [
      name, typeof value === "string" ? value : (value.name ? [value.name, value.size, value.lastModified] : null),
    ]).filter(([name]) => name !== "return_to" && name !== "count_version" && name !== "token");
    const variantDraft = Array.from(form.querySelectorAll(guardInputs), field => field.value ?? field.textContent);
    return JSON.stringify([fields, variantDraft]);
  }

  const original = formState();
  let destination = null;
  let leaving = false;
  let submitting = false;
  const edited = () => form.hasAttribute("data-edit-pending") || formState() !== original;

  document.addEventListener("submit", event => {
    if (event.target === form && !event.defaultPrevented) submitting = true;
  }, lifetime);
  window.addEventListener("pageshow", () => {
    leaving = false;
    submitting = false;
    returnTo.value = "";
  }, lifetime);
  window.addEventListener("beforeunload", event => {
    if (submitting || leaving || !edited()) return;
    event.preventDefault();
    event.returnValue = true;
  }, lifetime);
  document.addEventListener('factory:stay', () => { leaving = false; }, lifetime);
  document.addEventListener('factory:write-end', () => {
    leaving = submitting = false;
    returnTo.value = '';
  }, lifetime);
  document.addEventListener('factory:check-edit', event => {
    if (!leaving && !submitting && edited()) event.preventDefault();
  }, lifetime);

  document.addEventListener("click", event => {
    if (event.defaultPrevented || event.button !== 0 || event.altKey || event.ctrlKey
        || event.metaKey || event.shiftKey || submitting || leaving) return;
    const link = event.target.closest("a[href]");
    if (!link || link.hasAttribute("download") || (link.target && link.target !== "_self")) return;
    const url = new URL(link.href);
    if (url.origin !== window.location.origin) return;
    if (url.pathname === window.location.pathname && url.search === window.location.search && url.hash) return;
    if (!edited()) return;
    event.preventDefault();
    destination = url;
    dialog.showModal();
  }, lifetime);

  dialog.addEventListener("click", event => {
    const choice = event.target.closest("[data-edit-leave-choice]")?.dataset.editLeaveChoice;
    if (!choice || !destination) return;
    const next = destination;
    dialog.close();
    if (choice === "discard") {
      leaving = true;
      if (!window.factoryVisit?.(next)) window.location.assign(next.href);
    } else if (choice === "save") {
      returnTo.value = next.pathname + next.search + next.hash;
      form.requestSubmit();
      if (!submitting) returnTo.value = "";
    }
  });
  dialog.addEventListener("close", () => { destination = null; });
});
