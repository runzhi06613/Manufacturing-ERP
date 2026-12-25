document.querySelector("[data-print-inventory]").addEventListener("click", () => window.print());
window.addEventListener("load", () => window.print(), { once: true });
