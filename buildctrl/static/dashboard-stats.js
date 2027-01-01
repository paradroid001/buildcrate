(() => {
  const resourceCurrent = document.querySelector("#resource-current");
  const resourceError = document.querySelector("#resource-error");
  const samples = [];
  let previous = null;

  const svgElement = (tag, attributes = {}) => {
    const element = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [name, value] of Object.entries(attributes)) {
      element.setAttribute(name, value);
    }
    return element;
  };

  const renderTimeline = (selector, points, emptyLabel) => {
    const svg = document.querySelector(selector);
    svg.replaceChildren();
    const width = 520;
    const height = 190;
    const padding = {left: 46, right: 16, top: 18, bottom: 34};
    if (!points.length) {
      const label = svgElement("text", {
        x: width / 2, y: height / 2, "text-anchor": "middle", class: "timeline-label"
      });
      label.textContent = emptyLabel;
      svg.append(label);
      return;
    }
    const times = points.map((point) => Date.parse(point.at));
    const values = points.map((point) => Math.max(point.value, 0));
    const minTime = Math.min(...times);
    const maxTime = Math.max(...times);
    const maxValue = Math.max(...values, 1);
    const chartWidth = width - padding.left - padding.right;
    const chartHeight = height - padding.top - padding.bottom;
    const xFor = (time) => padding.left + (
      maxTime === minTime ? chartWidth / 2 : (time - minTime) / (maxTime - minTime) * chartWidth
    );
    const yFor = (value) => padding.top + chartHeight * (1 - value / maxValue);

    for (let index = 0; index <= 3; index += 1) {
      const y = padding.top + chartHeight * index / 3;
      svg.append(svgElement("line", {
        x1: padding.left, x2: width - padding.right, y1: y, y2: y, class: "timeline-grid"
      }));
      const label = svgElement("text", {
        x: padding.left - 7, y: y + 4, "text-anchor": "end", class: "timeline-label"
      });
      label.textContent = `${(maxValue * (3 - index) / 3).toFixed(maxValue < 10 ? 1 : 0)}s`;
      svg.append(label);
    }

    svg.append(svgElement("polyline", {
      points: points.map((point, index) => `${xFor(times[index])},${yFor(values[index])}`).join(" "),
      class: "timeline-line"
    }));
    points.forEach((point, index) => {
      const circle = svgElement("circle", {
        cx: xFor(times[index]), cy: yFor(values[index]), r: 5,
        class: "timeline-point", tabindex: "0",
        fill: point.status === "failed" || point.status === "interrupted"
          ? "var(--danger)" : point.status === "succeeded" ? "var(--success)" : "var(--accent)"
      });
      const title = svgElement("title");
      title.textContent = point.title;
      circle.append(title);
      circle.setAttribute("aria-label", point.title);
      svg.append(circle);
    });

    [0, points.length - 1].forEach((index) => {
      if (index >= points.length) return;
      const label = svgElement("text", {
        x: xFor(times[index]), y: height - 9,
        "text-anchor": index === 0 ? "start" : "end", class: "timeline-label"
      });
      label.textContent = new Date(points[index].at).toLocaleString([], {
        month: "short", day: "numeric", hour: "2-digit", minute: "2-digit"
      });
      svg.append(label);
    });
  };

  const tableRow = (values, status) => {
    const row = document.createElement("tr");
    for (const value of values) {
      const cell = document.createElement("td");
      if (value instanceof Node) cell.append(value);
      else cell.textContent = value;
      row.append(cell);
    }
    if (status) row.lastElementChild.classList.add(`status-${status}`);
    return row;
  };

  const projectLink = (name) => {
    const link = document.createElement("a");
    link.href = `/dashboard/projects/${encodeURIComponent(name)}`;
    link.textContent = name;
    return link;
  };

  const gitLabel = (entry) => entry.git_branch || entry.git_commit
    ? `${entry.git_branch || "detached"}${entry.git_commit ? ` @ ${entry.git_commit}` : ""}`
    : "—";

  const drawTrend = (selector, key) => {
    const points = samples.flatMap((sample, index) => {
      if (sample[key] === null) return [];
      return [`${index * 300 / 59},${100 - sample[key]}`];
    });
    document.querySelector(selector).setAttribute("points", points.join(" "));
  };

  const loadResources = async () => {
    try {
      const response = await fetch("/api/system/resources", {cache: "no-store"});
      if (!response.ok) throw new Error(`Request failed (${response.status})`);
      const current = await response.json();
      const total = previous ? current.cpu_total - previous.cpu_total : 0;
      const idle = previous ? current.cpu_idle - previous.cpu_idle : 0;
      const cpu = total > 0 && idle >= 0 && idle <= total
        ? (total - idle) / total * 100 : null;
      const memory = (current.memory_total_bytes - current.memory_available_bytes)
        / current.memory_total_bytes * 100;
      previous = current;
      samples.push({cpu, memory});
      if (samples.length > 60) samples.shift();
      drawTrend("#cpu-trend", "cpu");
      drawTrend("#memory-trend", "memory");
      resourceCurrent.textContent = `CPU: ${cpu === null ? "collecting..." : `${cpu.toFixed(1)}%`} · Memory: ${memory.toFixed(1)}%`;
      resourceError.textContent = "";
    } catch (error) {
      previous = null;
      resourceError.textContent = `Could not load host resource usage: ${error.message}`;
    }
  };

  const loadResults = async () => {
    const summary = document.querySelector("#results-summary");
    const errorElement = document.querySelector("#results-error");
    const list = document.querySelector("#recent-results");
    try {
      const response = await fetch("/api/projects", {cache: "no-store"});
      if (!response.ok) throw new Error(`Projects request failed (${response.status})`);
      const {projects} = await response.json();
      const histories = await Promise.all(projects.map(async (project) => {
        const history = await fetch(`/api/projects/${encodeURIComponent(project.name)}/history`, {cache: "no-store"});
        if (!history.ok) throw new Error(`${project.name}: history request failed (${history.status})`);
        return {project: project.name, builds: (await history.json()).builds};
      }));
      const results = histories.flatMap(({project, builds}) =>
        builds.map((build) => ({...build, project}))
      ).sort((a, b) => Date.parse(b.finished_at) - Date.parse(a.finished_at)).slice(0, 10);
      list.replaceChildren();
      summary.textContent = results.length
        ? `${results.filter((result) => result.status === "succeeded").length} of the ${results.length} most recent completed builds and pipeline runs succeeded.`
        : "No completed builds or pipeline runs yet.";
      for (const result of results) {
        const name = result.kind === "pipeline" ? `Pipeline: ${result.pipeline}` : `Build: ${result.variant} / ${result.target}`;
        const built = result.files_built == null
          ? "—"
          : `${result.files_built} files (${result.objects_built || 0} objects)`;
        list.append(tableRow([
          new Date(result.finished_at).toLocaleString(), projectLink(result.project),
          name, gitLabel(result), built, `${result.duration_seconds.toFixed(1)}s`, result.status
        ], result.status));
      }
      renderTimeline("#results-timeline", results.slice().reverse().map((result) => ({
        at: result.finished_at,
        value: result.duration_seconds,
        status: result.status,
        title: `${result.project} — ${new Date(result.finished_at).toLocaleString()} — ` +
          `${result.duration_seconds.toFixed(1)}s — ${gitLabel(result)} — ` +
          `${result.files_built == null ? "no file count" : `${result.files_built} files built`}`
      })), "No completed builds or pipeline runs yet");
      errorElement.textContent = "";
    } catch (error) {
      list.replaceChildren();
      summary.textContent = "Build results unavailable.";
      errorElement.textContent = `Could not load build history: ${error.message}`;
    }
  };

  const loadQueue = async () => {
    const activeList = document.querySelector("#queue-active");
    const historyList = document.querySelector("#queue-history");
    const summary = document.querySelector("#queue-summary");
    const historySummary = document.querySelector("#queue-history-summary");
    const errorElement = document.querySelector("#queue-error");
    try {
      const response = await fetch("/api/queue", {cache: "no-store"});
      if (!response.ok) throw new Error(`Request failed (${response.status})`);
      const entries = await response.json();
      activeList.replaceChildren();
      historyList.replaceChildren();
      const active = entries.filter((entry) => entry.status === "queued" || entry.status === "running");
      const history = entries.filter((entry) => entry.status !== "queued" && entry.status !== "running");
      summary.textContent = active.length
        ? `${active.filter((entry) => entry.status === "running").length} running, ${active.filter((entry) => entry.status === "queued").length} queued.`
        : "No running or queued submissions.";
      historySummary.textContent = history.length ? "" : "No queue history yet.";
      for (const entry of entries) {
        const submitted = Date.parse(entry.submitted_at);
        const end = Date.parse(entry.finished_at || new Date().toISOString());
        const elapsed = Math.max((end - submitted) / 1000, 0);
        const values = [
          new Date(entry.submitted_at).toLocaleString(), projectLink(entry.project),
          `${entry.kind}: ${entry.description}`, gitLabel(entry), `${elapsed.toFixed(1)}s`, entry.status
        ];
        const row = tableRow(values, entry.status);
        if (entry.error) {
          row.title = entry.error;
        }
        (entry.status === "queued" || entry.status === "running" ? activeList : historyList).append(row);
      }
      const timelinePoints = (items) => items.slice().reverse().map((entry) => {
        const end = Date.parse(entry.finished_at || new Date().toISOString());
        return {
          at: entry.submitted_at,
          value: Math.max((end - Date.parse(entry.submitted_at)) / 1000, 0),
          status: entry.status,
          title: `${entry.project} — ${entry.description} — ${entry.status} — ` +
            `${gitLabel(entry)} — submitted ${new Date(entry.submitted_at).toLocaleString()}` +
            (entry.error ? ` — ${entry.error}` : "")
        };
      });
      renderTimeline("#queue-active-timeline", timelinePoints(active), "No active submissions");
      renderTimeline("#queue-history-timeline", timelinePoints(history), "No queue history yet");
      errorElement.textContent = "";
    } catch (error) {
      activeList.replaceChildren();
      historyList.replaceChildren();
      summary.textContent = "Queue unavailable.";
      historySummary.textContent = "Queue history unavailable.";
      errorElement.textContent = `Could not load queue: ${error.message}`;
    }
  };

  const repeat = async (load, interval) => {
    await load();
    setTimeout(() => repeat(load, interval), interval);
  };
  repeat(loadResources, 10000);
  repeat(loadResults, 30000);
  repeat(loadQueue, 3000);
})();
