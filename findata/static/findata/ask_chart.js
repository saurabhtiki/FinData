/* Ask AI charts (Phase 24): draws an answer's chart with Chart.js from the JSON the server put
   next to it (findata.ask.chart_for). Used as x-data="askChart('ask-chart-<id>')" on the box
   holding the <canvas x-ref="canvas">. Colours: a fixed, colour-blind-checked order (series 1
   is always blue), one value axis only, a legend only when there are 2+ series or a pie. */
(function () {
  "use strict";
  const LIGHT = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"];
  const DARK = ["#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b", "#0aac23", "#9887ef", "#eb6263"];

  function isDark(element) {
    // Light text on the page means a dark theme. The browser paints the text colour on a
    // 1×1 canvas, so any colour format (rgb, oklch, lab, color()) reads the same way.
    const paint = document.createElement("canvas").getContext("2d", { willReadFrequently: true });
    paint.fillStyle = getComputedStyle(element).color;
    paint.fillRect(0, 0, 1, 1);
    const [red, green, blue] = paint.getImageData(0, 0, 1, 1).data;
    return (0.299 * red + 0.587 * green + 0.114 * blue) / 255 > 0.6;
  }

  function number(value) {
    return value == null ? "" : Number(value).toLocaleString(undefined, { maximumFractionDigits: 2 });
  }

  function config(spec, dark) {
    const colours = dark ? DARK : LIGHT;
    const ink = dark ? "#9c9c9c" : "#5c5c5c";
    const grid = dark ? "rgba(255,255,255,0.08)" : "rgba(0,0,0,0.07)";
    const surface = dark ? "#191919" : "#ffffff";
    const many = spec.series.length > 1;
    const axis = (title) => ({
      ticks: { color: ink },
      grid: { color: grid },
      border: { display: false },
      title: { display: Boolean(title), text: title || "", color: ink },
    });
    const valueAxis = () => {
      const scale = axis(many ? "" : spec.series[0].name);
      scale.ticks.callback = (value) => number(value);
      scale.beginAtZero = true;
      return scale;
    };
    const options = {
      responsive: true,
      maintainAspectRatio: false,
      animation: false,
      plugins: {
        legend: {
          display: many,
          // In the columns' order (a combo draws its lines over the bars, which reorders them)
          labels: { color: ink, boxWidth: 12, boxHeight: 12, sort: (a, b) => a.datasetIndex - b.datasetIndex },
        },
        tooltip: {
          callbacks: {
            label: (item) => {
              const value = item.parsed && typeof item.parsed === "object"
                ? (spec.type === "hbar" ? item.parsed.x : item.parsed.y)
                : item.parsed;
              return ` ${item.dataset.label}: ${number(value)}`;
            },
          },
        },
      },
    };

    if (spec.type === "pie") {
      options.plugins.legend.display = true;
      options.plugins.legend.position = "right";
      return {
        type: "pie",
        data: {
          labels: spec.labels,
          datasets: [{
            label: spec.series[0].name,
            data: spec.series[0].values,
            backgroundColor: spec.labels.map((_, index) => colours[index % colours.length]),
            borderColor: surface,
            borderWidth: 2,
          }],
        },
        options,
      };
    }

    if (spec.type === "scatter") {
      const series = spec.series[0];
      options.scales = { x: axis(spec.x_name), y: valueAxis() };
      options.scales.x.ticks.callback = (value) => number(value);
      options.scales.y.beginAtZero = false;
      options.plugins.tooltip.callbacks.label = (item) =>
        ` ${spec.x_name}: ${number(item.parsed.x)} · ${series.name}: ${number(item.parsed.y)}`;
      return {
        type: "scatter",
        data: {
          datasets: [{
            label: series.name,
            data: spec.x_values.map((x, index) => ({ x, y: series.values[index] })),
            backgroundColor: colours[0],
            borderColor: surface,
            borderWidth: 1,
            pointRadius: 4,
            pointHoverRadius: 6,
          }],
        },
        options,
      };
    }

    const sideways = spec.type === "hbar";
    const dots = spec.labels.length <= 60;
    const datasets = spec.series.map((series, index) => {
      const asLine = spec.type === "line" || (spec.type === "combo" && index > 0);
      const colour = colours[index % colours.length];
      return asLine
        ? {
            type: "line", label: series.name, data: series.values, borderColor: colour,
            backgroundColor: colour, borderWidth: 2, pointRadius: dots ? 4 : 0,
            pointHoverRadius: 5, pointBorderColor: surface, pointBorderWidth: 2, order: 0,
          }
        : {
            type: "bar", label: series.name, data: series.values, backgroundColor: colour,
            borderRadius: 4, borderSkipped: "start", maxBarThickness: 48, order: 1,
          };
    });
    options.scales = sideways
      ? { x: valueAxis(), y: axis(spec.x_name) }
      : { x: axis(spec.x_name), y: valueAxis() };
    if (sideways) options.indexAxis = "y";
    if (spec.type !== "bar" && !sideways) options.interaction = { mode: "index", intersect: false };
    return { type: spec.type === "line" ? "line" : "bar", data: { labels: spec.labels, datasets }, options };
  }

  window.askChart = function (dataId) {
    // Kept out of Alpine's reactive data: Chart.js must not be proxied
    let chart = null;
    let themeWatch = null;
    return {
      init() {
        const data = document.getElementById(dataId);
        if (!data || typeof Chart === "undefined") return;
        const spec = JSON.parse(data.textContent);
        if (spec.type === "hbar") {
          // Room for every bar: about 24px each (up to 100 bars; the page scrolls).
          this.$el.style.height = `${Math.max(288, spec.labels.length * 24 + 60)}px`;
        }
        const draw = () => {
          if (chart) chart.destroy();
          chart = new Chart(this.$refs.canvas, config(spec, isDark(this.$el)));
        };
        draw();
        // The theme switched (light ↔ dark): draw again in its colours
        themeWatch = new MutationObserver(() => requestAnimationFrame(draw));
        themeWatch.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme", "class"] });
      },
      destroy() {
        if (themeWatch) themeWatch.disconnect();
        if (chart) chart.destroy();
        chart = themeWatch = null;
      },
    };
  };
})();
