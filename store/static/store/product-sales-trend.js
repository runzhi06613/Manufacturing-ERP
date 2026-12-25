(window.factoryRegister || ((_, mount) => mount()))('product-sales-trend', () => {
  const signal = window.factoryPageSignal;
  const filters = document.querySelector("[data-sales-filters]");
  const productData = document.getElementById("product-sales-trend-data");
  const owner = filters || productData;
  if (signal?.aborted || !owner || owner.hasAttribute("data-trends-ready")) return;
  owner.setAttribute("data-trends-ready", "");

  // One observer per page, including all the ranking charts and the comparison.
  const redraw = new WeakMap();
  const observer = new ResizeObserver(entries => {
    if (!signal?.aborted) entries.forEach(({target}) => redraw.get(target)?.());
  });
  signal?.addEventListener("abort", () => {
    observer.disconnect();
    owner.removeAttribute("data-trends-ready");
  }, {once: true});

  const locale = document.documentElement.lang || undefined;
  const quantities = new Intl.NumberFormat(locale);
  const comparisonColors = ["#0754c6", "#9b2871", "#087353", "#885209", "#6747a9", "#226b86"];

  function drawSalesTrend(plot, series, comparison = [], onSelection = () => {}) {
    const canvas = plot.querySelector("canvas");
    const context = canvas.getContext("2d");
    if (!context || !series.length) return null;

    const picker = plot.querySelector('input[type="range"]');
    const display = plot.querySelector("output");
    const compact = plot.hasAttribute("data-compact");
    const comparable = comparison.length > 0;
    const dates = new Intl.DateTimeFormat(locale, {month: "numeric", day: "numeric", timeZone: "UTC"});
    const dayLabels = series.map(({date}) => dates.format(new Date(`${date}T00:00:00Z`)));
    const axisLabels = new Intl.NumberFormat(locale, {notation: "compact", maximumFractionDigits: 1});
    const lines = (comparable ? comparison : [{points: series}]).map((line, index) => {
      const prefix = [0];
      for (const {units} of line.points) prefix.push(prefix.at(-1) + units);
      return {...line, prefix, color: comparisonColors[index], visible: true};
    });
    const divisions = compact ? 2 : 4;
    const lastIndex = series.length - 1;
    let first = 0;
    let last = lastIndex;
    let cumulative = false;
    let cursor = lastIndex;
    const hasSales = index => lines.some(line => line.points[index].units > 0);
    while (cursor > 0 && !hasSales(cursor)) cursor -= 1;
    if (!hasSales(cursor)) cursor = lastIndex;
    let geometry = null;

    function unitsAt(line, index) {
      return cumulative ? line.prefix[index + 1] - line.prefix[first] : line.points[index].units;
    }

    function rule(fromX, fromY, toX, toY) {
      context.beginPath();
      context.moveTo(fromX, fromY);
      context.lineTo(toX, toY);
      context.stroke();
    }

    function draw() {
      const width = canvas.clientWidth;
      const height = canvas.clientHeight;
      if (!width || !height) return;
      const active = lines.filter(line => line.visible);
      const highest = Math.max(0, ...active.map(line => cumulative
        ? unitsAt(line, last)
        : Math.max(...line.points.slice(first, last + 1).map(point => point.units))));
      const step = Math.max(1, Math.ceil(highest / divisions));
      const upper = step * divisions;
      const scale = window.devicePixelRatio || 1;
      const style = getComputedStyle(plot);
      const text = style.getPropertyValue("--muted").trim();
      const border = style.getPropertyValue("--line").trim();
      const blue = style.getPropertyValue("--brand").trim();
      canvas.width = Math.round(width * scale);
      canvas.height = Math.round(height * scale);
      context.setTransform(scale, 0, 0, scale, 0, 0);
      context.font = compact ? "10px system-ui, sans-serif" : "12px system-ui, sans-serif";

      const left = Math.ceil(context.measureText(axisLabels.format(upper)).width) + (compact ? 9 : 13);
      const top = compact ? 9 : 14;
      const bottom = height - (compact ? 22 : 27);
      const right = width - 12;
      if (right <= left || bottom <= top) return;
      geometry = {left, right};
      const x = index => last > first ? left + (index - first) * (right - left) / (last - first) : (left + right) / 2;
      const y = units => bottom - units * (bottom - top) / upper;

      context.fillStyle = text;
      context.strokeStyle = border;
      context.textAlign = "right";
      context.textBaseline = "middle";
      if (comparable) context.setLineDash([2, 3]);
      for (let tick = 0; tick <= upper; tick += step) {
        const row = y(tick);
        rule(left, row, right, row);
        context.fillText(axisLabels.format(tick), left - 7, row);
      }

      const count = Math.min(last - first + 1, compact && width < 235 ? 2 : width < 450 ? 4 : 7);
      context.textBaseline = "top";
      for (let slot = 0; slot < count; slot += 1) {
        const index = count === 1 ? first : first + Math.round(slot * (last - first) / (count - 1));
        context.textAlign = count === 1 || (slot > 0 && slot < count - 1) ? "center" : slot === 0 ? "left" : "right";
        if (comparable) rule(x(index), top, x(index), bottom);
        context.fillText(dayLabels[index], x(index), bottom + 8);
      }
      context.setLineDash([]);

      if (!active.length) return;
      context.strokeStyle = border;
      context.lineWidth = 1;
      rule(x(cursor), top, x(cursor), bottom);
      for (const line of active) {
        const color = comparable ? line.color : blue;
        context.strokeStyle = color;
        context.lineWidth = comparable ? 2.25 : 2.4;
        context.lineJoin = "round";
        context.beginPath();
        context.moveTo(x(first), y(unitsAt(line, first)));
        for (let index = first + 1; index <= last; index++) {
          if (comparable) {
            // Keep the interpolated curve between the two recorded values.
            const midpoint = (x(index - 1) + x(index)) / 2;
            const endpoint = y(unitsAt(line, index));
            context.bezierCurveTo(midpoint, y(unitsAt(line, index - 1)), midpoint, endpoint, x(index), endpoint);
          } else {
            context.lineTo(x(index), y(unitsAt(line, index)));
          }
        }
        context.stroke();

        const markers = comparable && last - first < 31
          ? Array.from({length: last - first + 1}, (_, offset) => first + offset)
          : [cursor];
        for (const index of markers) {
          context.beginPath();
          context.arc(x(index), y(unitsAt(line, index)), index === cursor ? 4.5 : 2.5, 0, 2 * Math.PI);
          context.fillStyle = comparable ? style.getPropertyValue("--paper").trim() : color;
          context.fill();
          if (comparable) {
            context.lineWidth = index === cursor ? 2.3 : 1.6;
            context.stroke();
          }
        }
      }
    }

    function update(index) {
      cursor = Math.max(first, Math.min(last, index));
      picker.value = cursor;
      const point = series[cursor];
      const values = comparable
        ? lines.filter(line => line.visible).map(line => `${line.sku} ${quantities.format(unitsAt(line, cursor))}`).join(" · ")
        : `${plot.dataset.unitsLabel} ${quantities.format(point.units)}`;
      display.value = comparable ? point.date : `${point.date} · ${values}`;
      picker.setAttribute("aria-valuetext", [point.date, values].filter(Boolean).join(" · "));
      onSelection(point.date, lines.map(line => ({
        units: unitsAt(line, cursor), total: line.prefix[last + 1] - line.prefix[first], visible: line.visible,
      })), cumulative);
      draw();
    }

    function pointFromEvent(event) {
      if (!geometry) return;
      const position = event.clientX - canvas.getBoundingClientRect().left;
      const relative = (position - geometry.left) / (geometry.right - geometry.left);
      const next = first + Math.round(relative * (last - first));
      if (next !== cursor) update(next);
    }

    picker.max = last;
    picker.disabled = last === first;
    picker.addEventListener("input", () => update(Number(picker.value)), {signal});
    canvas.addEventListener("pointermove", event => {
      if (event.pointerType === "mouse") pointFromEvent(event);
    }, {signal});
    canvas.addEventListener("click", pointFromEvent, {signal});
    plot.hidden = false;
    update(cursor);
    redraw.set(plot, draw);
    observer.observe(plot);

    return {
      setWindow(start, end) {
        first = start;
        last = end;
        picker.min = first;
        picker.max = last;
        picker.disabled = first === last;
        update(cursor);
      },
      setMode(mode) {
        cumulative = mode === "cumulative";
        update(cursor);
      },
      setVisible(index, visible) {
        lines[index].visible = visible;
        update(cursor);
      },
    };
  }

  function setupComparison(panel, comparison) {
    const series = comparison[0].points;
    const rows = Array.from(panel.querySelectorAll("[data-comparison-row]"), row => ({
      row,
      toggle: row.querySelector("[data-comparison-toggle]"),
      point: row.querySelector("[data-comparison-point]"),
      total: row.querySelector("[data-comparison-total]"),
    }));
    const date = panel.querySelector("[data-comparison-day]");
    const heading = panel.querySelector("[data-comparison-point-heading]");
    const empty = panel.querySelector("[data-comparison-empty]");
    const chart = drawSalesTrend(panel.querySelector("[data-comparison-plot]"), series, comparison,
      (day, values, cumulative) => {
        date.textContent = day;
        date.dateTime = day;
        date.hidden = false;
        heading.textContent = cumulative ? heading.dataset.cumulative : heading.dataset.daily;
        empty.hidden = values.some(value => value.visible);
        values.forEach(({units, total, visible}, index) => {
          const item = rows[index];
          item.point.textContent = quantities.format(units);
          item.total.textContent = quantities.format(total);
          item.row.classList.toggle("is-hidden-curve", !visible);
        });
      });
    if (!chart) return;

    rows.forEach(({toggle}, index) => {
      toggle.style.setProperty("--comparison-color", comparisonColors[index]);
      toggle.hidden = false;
      toggle.addEventListener("click", () => {
        const visible = toggle.getAttribute("aria-pressed") === "false";
        toggle.setAttribute("aria-pressed", visible);
        chart.setVisible(index, visible);
      }, {signal});
    });
    const modes = [...panel.querySelectorAll("[data-comparison-mode]")];
    modes.forEach(option => option.addEventListener("click", () => {
      modes.forEach(button => button.setAttribute("aria-pressed", button === option));
      chart.setMode(option.dataset.comparisonMode);
    }, {signal}));

    const start = panel.querySelector("[data-comparison-start]");
    const end = panel.querySelector("[data-comparison-end]");
    const error = panel.querySelector("[data-comparison-range-error]");
    const byDate = new Map(series.map((point, index) => [point.date, index]));
    function zoom() {
      const first = byDate.get(start.value);
      const last = byDate.get(end.value);
      const valid = first !== undefined && last !== undefined && first <= last;
      error.hidden = valid;
      if (valid) chart.setWindow(first, last);
    }
    start.addEventListener("change", zoom, {signal});
    end.addEventListener("change", zoom, {signal});
    panel.querySelector("[data-comparison-reset]").addEventListener("click", () => {
      start.value = start.defaultValue;
      end.value = end.defaultValue;
      zoom();
    }, {signal});
    panel.querySelector("[data-comparison-tools]").hidden = false;
  }

  if (productData) {
    drawSalesTrend(document.querySelector("[data-sales-plot]"), JSON.parse(productData.textContent));
  }
  const rowData = document.getElementById("sales-row-trend-data");
  if (rowData) {
    const series = JSON.parse(rowData.textContent);
    document.querySelectorAll("[data-sales-plot][data-compact]").forEach((plot, index) => {
      drawSalesTrend(plot, series[index]);
    });
  }
  const comparisonData = document.getElementById("sales-comparison-data");
  if (comparisonData) {
    setupComparison(document.querySelector("[data-sales-comparison]"), JSON.parse(comparisonData.textContent));
  }

  filters?.addEventListener("formdata", ({formData}) => {
    const search = filters.elements.namedItem("q");
    if (search.value.trim() !== search.defaultValue) formData.delete("identifier");
    if (formData.has("preset_days")) {
      formData.set("days", formData.get("preset_days"));
      ["preset_days", "start_date", "end_date", "end"].forEach(field => formData.delete(field));
    }
  }, {signal});
});
