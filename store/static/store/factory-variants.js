(window.factoryRegister || ((_, mount) => mount()))('factory-variants', () => {
const signal = window.factoryPageSignal;
if (signal?.aborted) return;

function restoreInventoryLinks(editor) {
  const links = document.querySelectorAll('[data-inventory-return]');
  const from = links[0]?.dataset.inventoryReturn;
  if (!from) return;
  let back;
  try { back = new URL(from, location.href); } catch { return; }
  if (back.origin !== location.origin || back.pathname !== links[0].pathname) return;
  const list = back.pathname + back.search + back.hash;
  for (const link of links) link.href = list;
  // A normal save stays in the editor. "Save and leave" has its own destination.
  if (editor.dataset.inventoryEdit) {
    editor.addEventListener('formdata', event => {
      if (!event.formData.get('return_to')) {
        event.formData.set('return_to', editor.dataset.inventoryEdit + '?return_to=' + encodeURIComponent(list));
      }
    }, {signal});
  }
}

function initFactoryVariantEditor(editor) {
  if (editor.variantEditorReady || signal?.aborted) return;
  editor.variantEditorReady = true;
  if (editor.hasAttribute('data-variant-mode')) restoreInventoryLinks(editor);
  const axes = Array.from(editor.querySelectorAll("[data-spec-axis]"));
  const rows = editor.querySelector("[data-variant-rows]");
  const template = editor.querySelector("[data-variant-template]");
  const total = editor.querySelector('[name="variants-TOTAL_FORMS"]');
  const message = editor.querySelector("[data-generator-message]");
  const addButton = editor.querySelector("[data-add-variant]");
  const maxRows = Number(editor.dataset.maxVariants);
  const existingCombinations = JSON.parse(editor.dataset.existingCombinations || "[]");
  const listingEditor = editor.hasAttribute("data-variant-mode");
  const themeFields = axes.map(axis => axis.querySelector("[data-option-name]"));
  const valueFields = axes.map(axis => axis.querySelector("[data-generator-values]"));
  const single = () => editor.dataset.variantMode === "single";
  const dimensionNames = () => themeFields.map(field => single() || (listingEditor && field.disabled) ? "" : field.value.trim());
  const optionInputs = row => Array.from(row?.querySelectorAll("[data-option-value]") || []);
  const identity = value => value.normalize("NFKC").toLocaleLowerCase();
  const keyFor = values => JSON.stringify(values.map(identity));
  const showMessage = value => { message.textContent = value; };
  const themeValues = axes.map(() => new Map());
  const savedThemes = axes.map(axis => axis.hasAttribute("data-saved-theme"));
  const rowCount = editor.querySelector("[data-listing-row-count]");
  const rowsLead = editor.querySelector("[data-listing-rows-lead]");
  const categorySelect = editor.querySelector("[data-listing-category] select");
  const meatCategoryData = document.getElementById("factory-meat-category-ids");
  const meatCategoryIds = new Set((JSON.parse(meatCategoryData?.textContent || "[]") || []).map(String));
  const isSaved = row => row.hasAttribute("data-existing-variant");
  const offerFields = row => row.querySelectorAll(".listing-offer-fields input, .listing-offer-fields select, .listing-variant-extra input");
  const offerKey = field => field.name.split("-").at(-1);
  const offerValue = field => field.type === "checkbox" ? field.checked : field.value.trim();
  const defaultOffers = new Map(Array.from(offerFields(template.content), field => [offerKey(field), offerValue(field)]));
  const hasDraftDetails = row => Boolean(row.querySelector(".errorlist")) ||
    Array.from(offerFields(row)).some(field => offerValue(field) !== defaultOffers.get(offerKey(field)));
  let manualFirstRow = false;

  function syncWeightFields(row) {
    const weights = row.querySelector("[data-variant-weight]");
    if (!weights) return;

    const isMeat = meatCategoryIds.has(categorySelect?.value) ||
      categorySelect?.selectedOptions[0]?.hasAttribute("data-meat-category");
    const weighed = Boolean(isMeat || row.hasAttribute("data-legacy-weighed"));
    const showWeights = weighed || Boolean(weights.querySelector(".errorlist"));
    if (showWeights && weights.hidden) weights.open = true;
    weights.hidden = !showWeights;
    weights.querySelector("input").disabled = !showWeights;
    for (const label of row.querySelectorAll("[data-standard-label]")) label.hidden = weighed;
    for (const label of row.querySelectorAll("[data-weighed-label]")) label.hidden = !weighed;
  }

  function groupCombinations(names) {
    const combinations = new Map();
    for (const row of rows.children) {
      const values = optionInputs(row).filter((_, index) => names[index]).map(input => input.value.trim());
      if (values.some(value => !value)) continue;
      const key = keyFor(values);
      if (!combinations.has(key)) combinations.set(key, []);
      combinations.get(key).push(row);
    }
    return combinations;
  }

  function markDuplicateCombinations(names) {
    const duplicates = new Set(Array.from(groupCombinations(names).values()).filter(group => group.length > 1).flat());
    for (const row of rows.children) row.toggleAttribute("data-duplicate-combination", duplicates.has(row));
  }

  function ensureListingRow() {
    if (!rows.children.length) {
      manualFirstRow = false;
      addRow();
    }
  }

  function updateRowTitle(row, index, names) {
    const title = row.querySelector("[data-variant-row-title]");
    if (single()) {
      title.textContent = editor.dataset.singleTitle;
      return;
    }
    const values = optionInputs(row).filter((_, choice) => names[choice]).map(input => input.value.trim());
    const combination = values.length && values.every(Boolean) ? values.join(" / ") : "";
    title.textContent = listingEditor && combination ? combination : `${editor.dataset.variantTitle} ${index + 1}`;
  }

  function refresh() {
    const names = dimensionNames();
    axes.forEach((axis, index) => {
      const field = axis.querySelector("[data-generator-field]");
      field.hidden = !names[index];
    });
    const allRows = Array.from(rows.children);
    if (listingEditor) {
      const first = allRows[0];
      const hasDraft = first && (manualFirstRow || allRows.length > 1 || first.hasAttribute("data-existing-variant") ||
        first.querySelector(".errorlist") || optionInputs(first).some(input => input.value) ||
        Array.from(first.querySelectorAll('[name$="-sku"], [name$="-price"], [name$="-image"], [name$="-max_order_quantity"]'))
          .some(input => input.value));
      rows.hidden = !single() && !hasDraft;
      rowsLead.hidden = single() || rows.hidden;
    }
    allRows.forEach((row, index) => {
      updateRowTitle(row, index, names);
      syncWeightFields(row);
      const optionGroup = row.querySelector("[data-listing-row-options]");
      if (optionGroup) {
        optionGroup.hidden = single();
        for (const offer of row.querySelectorAll('[name$="-sku"], [name$="-price"]')) {
          offer.required = !rows.hidden && !offer.disabled;
        }
      }
      for (const field of row.querySelectorAll("[name], [id], [for], [aria-describedby]")) {
        for (const attr of ["name", "id", "for", "aria-describedby"]) {
          if (field.hasAttribute(attr)) {
            field.setAttribute(attr, field.getAttribute(attr).replace(/variants-(?:__prefix__|\d+)-/g, `variants-${index}-`));
          }
        }
      }
      row.querySelectorAll("[data-variant-option]").forEach((field, choice) => {
        const input = field.querySelector("input");
        const label = field.querySelector("label");
        field.hidden = !names[choice] && !field.querySelector(".errorlist");
        input.disabled = !names[choice];
        input.required = Boolean(names[choice]);
        if (names[choice]) label.textContent = names[choice];
      });
      const remove = row.querySelector("[data-remove-variant]");
      if (remove) remove.hidden = listingEditor ? single() : allRows.length === 1;
    });
    total.value = allRows.length;
    addButton.disabled = allRows.length >= maxRows;
    if (rowCount) rowCount.textContent = allRows.length;
    if (listingEditor) markDuplicateCombinations(names);
  }

  function addRow(values = []) {
    if (rows.children.length >= maxRows) return null;
    const node = template.content.cloneNode(true);
    const row = node.querySelector("[data-variant-row]");
    optionInputs(row).forEach((input, index) => { input.value = values[index] || ""; });
    const listing = row.querySelector('input[name$="-is_listed"]');
    if (!listingEditor && listing && rows.querySelector('input[name$="-is_listed"]:checked')) listing.checked = true;
    rows.append(node);
    return row;
  }

  function generate() {
    const names = dimensionNames();
    if (!names.some(Boolean)) {
      showMessage(editor.dataset.noSpecs);
      return;
    }
    if (listingEditor && new Set(names.filter(Boolean).map(identity)).size !== names.filter(Boolean).length) {
      showMessage(editor.dataset.duplicateThemes);
      return;
    }
    if (listingEditor && !valueFields.every((_, index) => !names[index] || commitPendingValues(index))) return;
    const options = axes.map((_, index) => {
      if (!names[index]) return [""];
      if (listingEditor) return [...themeValues[index].values()];
      const values = valueFields[index].value.split(/[,，\n]/).map(value => value.trim()).filter(Boolean);
      return Array.from(new Map(values.map(value => [identity(value), value])).values());
    });
    if (options.some(values => !values.length)) {
      showMessage(editor.dataset.missingValues);
      return;
    }
    if (options.reduce((count, values) => count * values.length, 1) > maxRows + existingCombinations.length) {
      showMessage(editor.dataset.limit);
      return;
    }
    const combinations = options.reduce(
      (sets, values) => sets.flatMap(set => values.map(value => [...set, value])), [[]],
    );
    const used = new Set(existingCombinations.map(values => keyFor(names.map((name, index) => name ? (values[index] || "") : ""))));
    const incomplete = [];
    for (const row of rows.children) {
      const values = optionInputs(row).map(input => input.value.trim());
      if (names.some((name, index) => name && !values[index])) incomplete.push(row);
      else used.add(keyFor(values.map((value, index) => names[index] ? value : "")));
    }

    const missing = combinations.filter(values => !used.has(keyFor(values)));
    if (listingEditor && !missing.length) {
      showMessage(editor.dataset.noNewVariants);
      return;
    }
    const planned = [];
    const unassigned = [...missing];
    for (const row of incomplete) {
      const inputs = optionInputs(row);
      const index = unassigned.findIndex(values => inputs.every(
        (input, choice) => !names[choice] || !input.value.trim() || identity(input.value.trim()) === identity(values[choice]),
      ));
      if (index >= 0) planned.push([row, unassigned.splice(index, 1)[0]]);
    }
    if (rows.children.length + unassigned.length > maxRows) {
      showMessage(editor.dataset.limit);
      return;
    }
    planned.forEach(([row, values]) => optionInputs(row).forEach((input, index) => { input.value = values[index]; }));
    unassigned.forEach(values => addRow(values));
    refresh();
    showMessage(editor.dataset.generated);
  }

  function splitListingValues(text) {
    const tokens = text.matchAll(/"([^"]*)"(?=$|[\s,，、;；])|“([^”]*)”(?=$|[\s,，、;；])|[^\s,，、;；]+/g);
    const values = [];
    for (const [token, englishQuote, chineseQuote] of tokens) {
      if (englishQuote === undefined && chineseQuote === undefined && /^["“]/.test(token)) return null;
      const value = (englishQuote ?? chineseQuote ?? token).trim();
      if (value) values.push(value);
    }
    return values;
  }

  function commitPendingValues(index) {
    const values = splitListingValues(valueFields[index].value);
    if (!values) {
      showMessage(editor.dataset.incompleteValueQuote);
      valueFields[index].focus();
      return false;
    }
    return commitValues(index, values);
  }

  function removeListingValue(index, key) {
    const affected = Array.from(rows.children).filter(row => identity(optionInputs(row)[index].value.trim()) === key);
    if (savedThemes[index] && affected.some(isSaved)) {
      showMessage(editor.dataset.savedValue);
      return;
    }
    if (affected.some(row => !isSaved(row) && hasDraftDetails(row)) && !window.confirm(editor.dataset.removeFilledValue)) return;
    for (const row of affected) {
      if (isSaved(row)) optionInputs(row)[index].value = "";
      else row.remove();
    }
    themeValues[index].delete(key);
    ensureListingRow();
    renderValues(index);
    refresh();
    showMessage(rows.querySelector("[data-duplicate-combination]") ? editor.dataset.duplicateDrafts : "");
    valueFields[index].focus();
  }

  function renderValues(index) {
    const list = axes[index].querySelector("[data-listing-values]");
    list.replaceChildren(...Array.from(themeValues[index], ([key, value]) => {
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "listing-value";
      remove.textContent = `${value} ×`;
      remove.setAttribute("aria-label", `${editor.dataset.removeValueLabel} ${value}`);
      remove.addEventListener("click", () => removeListingValue(index, key));
      return remove;
    }));
  }

  function commitValues(index, values) {
    if (!values.length) return true;
    const limit = optionInputs(rows.firstElementChild)[index]?.maxLength;
    if (limit > 0 && values.some(value => value.length > limit)) {
      showMessage(editor.dataset.optionTooLong);
      valueFields[index].focus();
      return false;
    }
    values.forEach(value => {
      const key = identity(value);
      if (!themeValues[index].has(key)) themeValues[index].set(key, value);
    });
    valueFields[index].value = "";
    renderValues(index);
    showMessage("");
    return true;
  }

  function configureListingEditor() {
    const setup = editor.querySelector("[data-listing-theme-setup]");
    const rowActions = editor.querySelector("[data-listing-row-actions]");
    const addTheme = editor.querySelector("[data-add-listing-theme]");
    const modeOptions = Array.from(editor.querySelectorAll('[name="listing_mode"]'));
    const singleMode = modeOptions.find(choice => choice.value === "single");
    const multipleMode = modeOptions.find(choice => choice.value === "multiple");
    let visibleThemes = axes.reduce((last, axis, index) => axis.hidden ? last : index + 1, 1);

    function applyMode() {
      setup.hidden = rowActions.hidden = single();
      themeFields.forEach((field, index) => {
        axes[index].hidden = index >= visibleThemes;
        field.disabled = single() || axes[index].hidden;
        axes[index].toggleAttribute("data-saved-theme", savedThemes[index]);
      });
      addTheme.hidden = visibleThemes >= axes.length;
      refresh();
    }

    function removeTheme(index) {
      if (savedThemes[index] && rows.querySelector('[data-existing-variant] input[name$="-sku"]:disabled')) {
        showMessage(editor.dataset.orderedTheme);
        return;
      }
      const remainingNames = dimensionNames();
      const removingNamedTheme = Boolean(remainingNames[index]);
      remainingNames[index] = "";
      const groups = removingNamedTheme ? Array.from(groupCombinations(remainingNames).values()) : [];
      if (groups.some(group => group.filter(isSaved).length > 1)) {
        showMessage(editor.dataset.savedThemeConflict);
        return;
      }

      let duplicates = false;
      for (const group of groups) {
        const filled = group.filter(row => isSaved(row) || hasDraftDetails(row));
        const keep = new Set(filled.length ? filled : group.slice(0, 1));
        for (const row of group) {
          if (!keep.has(row)) row.remove();
        }
        if (keep.size > 1) duplicates = true;
      }

      for (const row of rows.children) {
        const inputs = optionInputs(row);
        const values = inputs.map(input => input.value);
        values.splice(index, 1);
        inputs.forEach((input, position) => { input.value = values[position] || ""; });
      }
      themeValues.splice(index, 1);
      themeValues.push(new Map());
      savedThemes.splice(index, 1);
      savedThemes.push(false);
      for (let position = index; position < axes.length; position += 1) {
        themeFields[position].value = themeFields[position + 1]?.value || "";
        valueFields[position].value = valueFields[position + 1]?.value || "";
        renderValues(position);
      }
      visibleThemes -= 1;
      if (!visibleThemes && rows.children.length === 1 && !singleMode.disabled) {
        singleMode.checked = true;
        editor.dataset.variantMode = "single";
      }
      applyMode();
      showMessage(duplicates ? editor.dataset.duplicateDrafts : "");
      if (single()) singleMode.focus();
      else if (visibleThemes) themeFields[Math.min(index, visibleThemes - 1)].focus();
      else addTheme.focus();
    }

    modeOptions.forEach(option => option.addEventListener("change", () => {
      if (option.value === "single" && rows.children.length > 1) {
        multipleMode.checked = true;
        showMessage(editor.dataset.singleBlocked);
        return;
      }
      editor.dataset.variantMode = option.value;
      if (!single()) visibleThemes = Math.max(visibleThemes, 1);
      showMessage("");
      applyMode();
    }));

    addTheme.addEventListener("click", () => {
      visibleThemes += 1;
      applyMode();
      themeFields[visibleThemes - 1].focus();
    });

    themeFields.forEach((field, index) => {
      field.setAttribute("list", "listing-theme-suggestions");
      axes[index].querySelector("[data-remove-listing-theme]").addEventListener("click", () => removeTheme(index));
    });
    valueFields.forEach((field, index) => {
      const existing = Array.from(rows.children, row => optionInputs(row)[index].value.trim()).filter(Boolean);
      commitValues(index, existing);
      field.addEventListener("keydown", event => {
        if (event.key === "Enter" && !event.isComposing) {
          event.preventDefault();
          commitPendingValues(index);
        }
      });
      field.addEventListener("paste", event => {
        const pasted = splitListingValues(event.clipboardData.getData("text"));
        const pending = splitListingValues(field.value);
        if (pasted?.length > 1 && pending) {
          event.preventDefault();
          commitValues(index, [...pending, ...pasted]);
        }
      });
    });

    editor.addEventListener("submit", event => {
      if (!single() && !dimensionNames().some(Boolean)) {
        event.preventDefault();
        showMessage(editor.dataset.modeRequired);
        themeFields[0].focus();
      } else if (!single() && rows.hidden) {
        event.preventDefault();
        showMessage(editor.dataset.combinationRequired);
        editor.querySelector("[data-generate-variants]").focus();
      }
    });
    editor.addEventListener("invalid", event => {
      const detail = event.target.closest("details");
      if (detail) detail.open = true;
    }, true);
    applyMode();
  }

  editor.addEventListener("input", event => {
    if (event.target.matches("[data-option-name]")) refresh();
    if (listingEditor && event.target.matches("[data-option-value]")) {
      const row = event.target.closest("[data-variant-row]");
      const names = dimensionNames();
      updateRowTitle(row, Array.from(rows.children).indexOf(row), names);
      markDuplicateCombinations(names);
    }
  });
  categorySelect?.addEventListener("change", () => {
    for (const row of rows.children) syncWeightFields(row);
  });
  editor.addEventListener("click", event => {
    const button = event.target.closest("button");
    if (!button) return;
    if (button.matches("[data-add-variant]")) {
      if (!dimensionNames().some(Boolean)) {
        const builder = editor.querySelector("details.factory-spec-builder");
        if (builder) builder.open = true;
        themeFields[0].focus();
        showMessage(editor.dataset.noSpecs);
        return;
      }
      const revealFirst = listingEditor && rows.hidden && rows.firstElementChild;
      if (revealFirst) manualFirstRow = true;
      const row = revealFirst ? rows.firstElementChild : addRow();
      refresh();
      if (row) row.querySelector("[data-option-value]:not(:disabled)").focus();
    } else if (button.matches("[data-remove-variant]") && (listingEditor || rows.children.length > 1)) {
      const row = button.closest("[data-variant-row]");
      if (isSaved(row)) return;
      if (listingEditor && hasDraftDetails(row) && !window.confirm(editor.dataset.removeFilledRow)) return;
      row.remove();
      if (listingEditor) ensureListingRow();
      refresh();
      if (listingEditor && !rows.querySelector("[data-duplicate-combination]")) showMessage("");
      addButton.focus();
    } else if (button.matches("[data-generate-variants]")) {
      generate();
    }
  });
  if (listingEditor) {
    ensureListingRow();
    configureListingEditor();
  } else refresh();
}

document.querySelectorAll("[data-variant-editor]").forEach(initFactoryVariantEditor);
document.addEventListener("factory:variants-loaded", event => {
  event.target.querySelectorAll("[data-variant-editor]").forEach(initFactoryVariantEditor);
}, {signal});
});
