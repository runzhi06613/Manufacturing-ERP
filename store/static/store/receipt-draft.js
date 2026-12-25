(window.factoryRegister || ((_, mount) => mount()))('receipt-draft', () => {
const receiptForm = document.querySelector("[data-receipt-rows]");

if (receiptForm) {
  const add = receiptForm.querySelector("[data-receipt-add]");
  const total = receiptForm.elements["rows-TOTAL_FORMS"];
  const list = receiptForm.querySelector("[data-receipt-line-list]");
  const template = receiptForm.querySelector("[data-receipt-empty-line]");
  const limit = Number(receiptForm.dataset.maxRows);
  add.hidden = false;
  add.disabled = Number(total.value) >= limit;

  add.addEventListener("click", () => {
    const index = Number(total.value);
    if (index >= limit) return;
    list.insertAdjacentHTML("beforeend", template.innerHTML.replaceAll("__prefix__", index));
    total.value = index + 1;
    add.disabled = index + 1 >= limit;
    list.lastElementChild.querySelector('input[type="text"]').focus();
  });
}

for (const photoForm of document.querySelectorAll("[data-receipt-photo-form]")) {
  const fileInput = photoForm.elements.photo;
  const figure = photoForm.querySelector("[data-receipt-photo-preview]");
  const preview = figure.querySelector("img");
  let url;
  window.factoryPageSignal?.addEventListener('abort', () => { if (url) URL.revokeObjectURL(url); }, {once:true});
  function previewPhoto() {
    if (url) URL.revokeObjectURL(url);
    const file = fileInput.files[0];
    figure.hidden = true;
    url = file ? URL.createObjectURL(file) : undefined;
    if (url) preview.src = url;
    else preview.removeAttribute("src");
  }
  preview.addEventListener("load", () => { figure.hidden = false; });
  fileInput.addEventListener("change", previewPhoto);
  previewPhoto();
}

});
