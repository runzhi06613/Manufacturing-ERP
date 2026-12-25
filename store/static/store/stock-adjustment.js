(window.factoryRegister || ((_, mount) => mount()))('stock-adjustment', () => {
const stockAdjustment = document.querySelector("[data-stock-adjustment]");
if (stockAdjustment) {
    const selectAll = stockAdjustment.querySelector("[data-stock-select-all]");
    const variants = [...stockAdjustment.querySelectorAll("input[name=product_ids]")];

    if (variants.length) {
        const refreshSelection = () => {
            const checked = variants.filter((variant) => variant.checked).length;
            selectAll.checked = checked === variants.length;
            selectAll.indeterminate = checked > 0 && checked < variants.length;
        };

        stockAdjustment.querySelector("[data-stock-select-control]").hidden = false;
        stockAdjustment.querySelector("[data-stock-select-label]").hidden = true;
        selectAll.addEventListener("change", () => {
            variants.forEach((variant) => { variant.checked = selectAll.checked; });
            refreshSelection();
        });
        variants.forEach((variant) => variant.addEventListener("change", refreshSelection));
        refreshSelection();
    }
}

});
