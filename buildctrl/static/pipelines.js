(() => {
  const root = document.querySelector("[data-project]");
  const base = `/api/projects/${encodeURIComponent(root.dataset.project)}`;
  const pipelines = root.querySelector(".pipeline-select");
  const runs = root.querySelector(".pipeline-runs");
  const start = root.querySelector(".pipeline-start");
  const error = root.querySelector(".pipeline-error");
  const status = root.querySelector(".pipeline-status");
  const stages = root.querySelector(".pipeline-stages");
  const output = root.querySelector(".pipeline-console");
  const title = root.querySelector(".pipeline-log-title");
  const editor = root.querySelector(".pipeline-editor");
  const editorTitle = root.querySelector(".pipeline-editor-title");
  const editorName = root.querySelector(".pipeline-name");
  const editorStages = root.querySelector(".pipeline-editor-stages");
  const editorMessage = root.querySelector(".pipeline-editor-message");
  const edit = root.querySelector(".pipeline-edit");
  const clone = root.querySelector(".pipeline-clone");
  const stageTemplate = root.querySelector(".pipeline-stage-template");
  const kit = root.querySelector(".kit");
  const variant = root.querySelector(".variant");
  const buildTarget = root.querySelector(".target");
  const pipelineKit = root.querySelector(".pipeline-kit");
  const pipelineVariant = root.querySelector(".pipeline-variant");
  const suggestionSelect = root.querySelector(".pipeline-suggestion");
  const suggestionAdd = root.querySelector(".pipeline-add-suggestion");
  for (const [buildSelect, pipelineSelect] of [[kit, pipelineKit], [variant, pipelineVariant]]) {
    if (!buildSelect || !pipelineSelect) continue;
    pipelineSelect.value = buildSelect.value;
    buildSelect.addEventListener("change", () => { pipelineSelect.value = buildSelect.value; });
    pipelineSelect.addEventListener("change", () => {
      buildSelect.value = pipelineSelect.value;
      buildSelect.dispatchEvent(new Event("change", {bubbles: true}));
    });
  }
  let editing = false;
  let dirty = false;
  let selectedRun = "";
  let selectedStage = 0;
  let offset = 0;
  let selection = 0;
  let pollingError = false;
  let pollTimer;
  let updating = false;
  let updateRequested = false;
  let stageSuggestions = [];
  let suggestionRevision = 0;

  const request = async (url, options) => {
    const response = await fetch(url, options);
    if (!response.ok) {
      const body = await response.json();
      const detail = Array.isArray(body.detail)
        ? body.detail.map((item) => `${item.loc.slice(1).join(".")}: ${item.msg}`).join("; ")
        : body.detail;
      throw new Error(detail || response.statusText);
    }
    return response.json();
  };
  const refreshStageSuggestions = async () => {
    if (!suggestionSelect || !suggestionAdd || !pipelineKit || !pipelineVariant || !buildTarget) return;
    const revision = ++suggestionRevision;
    suggestionAdd.disabled = true;
    suggestionSelect.replaceChildren(new Option("Loading suggestions...", ""));
    const query = new URLSearchParams({
      kit: pipelineKit.value,
      variant: pipelineVariant.value,
      target: buildTarget.value || "all"
    });
    try {
      const suggestions = await request(`${base}/pipeline-suggestions?${query}`);
      if (revision !== suggestionRevision) return;
      stageSuggestions = suggestions;
      suggestionSelect.replaceChildren(new Option(
        suggestions.length ? "Select a suggested step" : "No suggestions available", ""
      ));
      for (const suggestion of suggestions) {
        suggestionSelect.add(new Option(suggestion.name, suggestion.kind));
      }
      suggestionAdd.disabled = !suggestions.length;
    } catch (err) {
      if (revision !== suggestionRevision) return;
      stageSuggestions = [];
      suggestionSelect.replaceChildren(new Option("Suggestions unavailable", ""));
      editorMessage.textContent = `Could not load build suggestions: ${err.message}`;
    }
  };
  const refreshSuggestionsIfEditing = () => {
    if (!editor.hidden) refreshStageSuggestions();
  };
  for (const control of [kit, variant, pipelineKit, pipelineVariant, buildTarget]) {
    control?.addEventListener("change", refreshSuggestionsIfEditing);
  }
  const selectRun = (id) => {
    selectedRun = id;
    selectedStage = 0;
    offset = 0;
    selection += 1;
    output.textContent = "";
    stages.replaceChildren();
    title.textContent = "Stage output";
    refreshRun();
  };
  const loadPipelines = async (chosen = pipelines.value) => {
    const names = await request(`${base}/pipelines`);
    pipelines.replaceChildren();
    for (const name of names) pipelines.add(new Option(name, name));
    if (names.includes(chosen)) pipelines.value = chosen;
    start.disabled = !names.length;
    edit.disabled = !names.length;
    clone.disabled = !pipelines.value;
    if (!names.length) pipelines.add(new Option("No pipelines configured", ""));
  };
  pipelines.addEventListener("change", () => {
    const disabled = !pipelines.value;
    start.disabled = disabled;
    edit.disabled = disabled;
    clone.disabled = disabled;
  });
  const canDiscard = () => !dirty || window.confirm("Discard unsaved pipeline changes?");
  const addStage = (stage = {name: "", command: []}) => {
    const fieldset = stageTemplate.content.firstElementChild.cloneNode(true);
    fieldset.querySelector(".stage-name").value = stage.name;
    fieldset.querySelector(".stage-command").value = stage.command.length ? JSON.stringify(stage.command) : "";
    const interpreter = fieldset.querySelector(".stage-interpreter");
    const reportLabel = fieldset.querySelector(".stage-report-label");
    interpreter.value = stage.progress || "";
    fieldset.querySelector(".stage-report").value = stage.junit_report || "";
    const showReport = () => { reportLabel.hidden = interpreter.value !== "ctest"; };
    interpreter.addEventListener("change", showReport);
    showReport();
    fieldset.querySelector(".stage-up").addEventListener("click", () => {
      if (fieldset.previousElementSibling) {
        editorStages.insertBefore(fieldset, fieldset.previousElementSibling);
        dirty = true;
      }
    });
    fieldset.querySelector(".stage-down").addEventListener("click", () => {
      if (fieldset.nextElementSibling) {
        editorStages.insertBefore(fieldset.nextElementSibling, fieldset);
        dirty = true;
      }
    });
    fieldset.querySelector(".stage-remove").addEventListener("click", () => {
      fieldset.remove();
      dirty = true;
    });
    editorStages.append(fieldset);
  };
  const openEditor = (name, definition, title = null) => {
    editing = Boolean(name);
    editorTitle.textContent = title || (editing ? `Edit pipeline: ${name}` : "New pipeline");
    editorName.value = name;
    editorName.readOnly = editing;
    editorStages.replaceChildren();
    for (const stage of definition.stages) addStage(stage);
    editorMessage.textContent = "";
    dirty = false;
    editor.hidden = false;
    editorName.focus();
    refreshStageSuggestions();
  };
  const referenceLink = root.querySelector(".pipeline-reference-link");
  const reference = root.querySelector("#pipeline-reference");
  referenceLink.addEventListener("click", () => {
    reference.open = !reference.open;
    if (reference.open) reference.scrollIntoView({block: "nearest"});
  });
  reference.addEventListener("toggle", () => {
    referenceLink.setAttribute("aria-expanded", String(reference.open));
  });
  root.querySelector(".pipeline-new").addEventListener("click", () => {
    if (canDiscard()) openEditor("", {stages: [{name: "", command: []}]});
  });
  edit.addEventListener("click", async () => {
    try {
      const name = pipelines.value;
      const definition = await request(`${base}/pipelines/${encodeURIComponent(name)}`);
      if (!canDiscard()) return;
      openEditor(name, definition);
      error.textContent = "";
    } catch (err) {
      error.textContent = `Could not load pipeline: ${err.message}`;
    }
  });
  clone.addEventListener("click", async () => {
    if (!canDiscard()) return;
    const name = pipelines.value;
    try {
      const definition = await request(`${base}/pipelines/${encodeURIComponent(name)}`);
      const names = [...pipelines.options].map((option) => option.value);
      let copyName = `${name} copy`;
      for (let suffix = 2; names.includes(copyName); suffix += 1) {
        copyName = `${name} copy ${suffix}`;
      }
      openEditor("", definition, `Clone pipeline: ${name}`);
      editorName.value = copyName;
      error.textContent = "";
    } catch (err) {
      error.textContent = `Could not clone pipeline: ${err.message}`;
    }
  });
  editor.addEventListener("input", () => { dirty = true; });
  root.querySelector(".pipeline-add-stage").addEventListener("click", () => {
    addStage();
    dirty = true;
  });
  suggestionAdd?.addEventListener("click", () => {
    const suggestion = stageSuggestions.find((item) => item.kind === suggestionSelect.value);
    if (!suggestion) {
      editorMessage.textContent = "Choose a suggested step first.";
      return;
    }
    addStage(suggestion);
    dirty = true;
    editorMessage.textContent = "Suggestion added. Edit the stage name or command as needed.";
  });
  root.querySelector(".pipeline-cancel").addEventListener("click", () => {
    if (canDiscard()) {
      editor.hidden = true;
      dirty = false;
    }
  });
  editor.addEventListener("submit", async (event) => {
    event.preventDefault();
    const name = editing ? editorName.value : editorName.value.trim();
    const fields = [...editorStages.children];
    if (!name || !fields.length) {
      editorMessage.textContent = "Enter a pipeline name and add at least one stage.";
      return;
    }
    const definition = {stages: []};
    for (const [index, field] of fields.entries()) {
      let command;
      try {
        command = JSON.parse(field.querySelector(".stage-command").value);
      } catch (err) {
        editorMessage.textContent = `Stage ${index + 1}: command must be a JSON array of strings.`;
        return;
      }
      if (!Array.isArray(command) || !command.length || command.some((arg) => typeof arg !== "string")) {
        editorMessage.textContent = `Stage ${index + 1}: command must be a non-empty JSON array of strings.`;
        return;
      }
      const stage = {name: field.querySelector(".stage-name").value, command};
      const interpreter = field.querySelector(".stage-interpreter").value;
      const report = field.querySelector(".stage-report").value;
      if (interpreter) stage.progress = interpreter;
      if (interpreter === "ctest" && report) stage.junit_report = report;
      definition.stages.push(stage);
    }
    const controls = [...editor.querySelectorAll("input, select, textarea, button")];
    controls.forEach((control) => { control.disabled = true; });
    const newButton = root.querySelector(".pipeline-new");
    newButton.disabled = true;
    edit.disabled = true;
    try {
      await request(`${base}/pipelines/${encodeURIComponent(name)}`, {
        method: editing ? "PUT" : "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify(definition)
      });
      editing = true;
      editorName.value = name;
      editorName.readOnly = true;
      editorTitle.textContent = `Edit pipeline: ${name}`;
      dirty = false;
      editorMessage.textContent = "Pipeline saved.";
      try { await loadPipelines(name); }
      catch (err) { editorMessage.textContent = `Pipeline saved, but could not refresh the list: ${err.message}`; }
    } catch (err) {
      editorMessage.textContent = `Could not save pipeline: ${err.message}`;
    } finally {
      controls.forEach((control) => { control.disabled = false; });
      if (suggestionAdd) suggestionAdd.disabled = !stageSuggestions.length;
      newButton.disabled = false;
      edit.disabled = !pipelines.value;
      clone.disabled = !pipelines.value;
    }
  });
  const loadRuns = async (chosen = selectedRun) => {
    const items = await request(`${base}/pipeline-runs`);
    runs.replaceChildren(new Option("Select a run", ""));
    for (const item of items) {
      runs.add(new Option(`${item.pipeline} — ${new Date(item.created_at).toLocaleString()}`, item.id));
    }
    runs.value = items.some((item) => item.id === chosen) ? chosen : "";
    if (!selectedRun && !chosen && items.length) runs.value = items[0].id;
    if (runs.value !== selectedRun) selectRun(runs.value);
  };
  root.querySelector(".pipeline-refresh").addEventListener("click", async () => {
    const currentSelection = selection;
    try {
      await loadPipelines();
      await loadRuns();
      root.dispatchEvent(new Event("pipeline-history-changed"));
      error.textContent = "";
      if (currentSelection === selection) refreshRun();
    }
    catch (err) { error.textContent = `Could not load pipelines and runs: ${err.message}`; }
  });
  runs.addEventListener("change", () => selectRun(runs.value));
  start.addEventListener("click", async () => {
    start.disabled = true;
    try {
      const run = await request(`${base}/pipeline-runs`, {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({
          pipeline: pipelines.value,
          ...(kit && variant && kit.value && variant.value ? {kit: kit.value, variant: variant.value} : {})
        })
      });
      runs.add(new Option(`${run.pipeline} — ${new Date(run.created_at).toLocaleString()}`, run.id));
      runs.value = run.id;
      selectRun(run.id);
      error.textContent = "";
      try { await loadRuns(run.id); }
      catch (err) { error.textContent = `Pipeline started, but could not refresh runs: ${err.message}`; }
    } catch (err) {
      error.textContent = `Could not start pipeline: ${err.message}`;
    } finally {
      start.disabled = !pipelines.value;
    }
  });
  const update = async () => {
    if (!selectedRun) {
      status.textContent = "No pipeline run selected.";
      return false;
    }
    const currentSelection = selection;
    const runUrl = `${base}/pipeline-runs/${encodeURIComponent(selectedRun)}`;
    const run = await request(runUrl);
    if (currentSelection !== selection) return false;
    if (run.status === "succeeded" || run.status === "failed") {
      root.dispatchEvent(new Event("pipeline-history-changed"));
    }
    status.textContent = `${run.pipeline}: ${run.status}` + (run.error ? ` — ${run.error}` : "");
    run.stages.forEach((stage, index) => {
      let button = stages.children[index]?.firstElementChild;
      if (!button) {
        const item = document.createElement("li");
        button = document.createElement("button");
        button.type = "button";
        button.addEventListener("click", () => {
          selectedStage = index;
          offset = 0;
          selection += 1;
          output.textContent = "";
          refreshRun();
        });
        const ring = document.createElement("span");
        ring.className = "pipeline-stage-ring";
        ring.setAttribute("aria-hidden", "true");
        ring.textContent = String(index + 1);
        const name = document.createElement("span");
        name.className = "pipeline-stage-name";
        const progress = document.createElement("span");
        progress.className = "pipeline-stage-progress";
        progress.setAttribute("aria-hidden", "true");
        const stageStatus = document.createElement("span");
        stageStatus.className = "pipeline-stage-status";
        button.append(ring, name, progress, stageStatus);
        item.append(button);
        stages.append(item);
      }
      button.className = stage.status;
      button.setAttribute("aria-pressed", String(index === selectedStage));
      button.querySelector(".pipeline-stage-name").textContent = stage.name;
      const ring = button.querySelector(".pipeline-stage-ring");
      ring.textContent = String(index + 1);
      if (stage.tests) {
        const {passed, failed, skipped, total} = stage.tests;
        const passedEnd = total ? passed / total * 100 : 0;
        const failedEnd = total ? (passed + failed) / total * 100 : 0;
        button.classList.add("has-results");
        button.style.setProperty("--ring-gradient",
          `conic-gradient(var(--success) 0 ${passedEnd}%, var(--danger) ${passedEnd}% ${failedEnd}%, var(--muted) ${failedEnd}% 100%)`);
        ring.textContent = `${passed}/${total}`;
      } else if (stage.progress && stage.status === "running") {
        const percent = stage.progress.completed / stage.progress.total * 100;
        button.classList.add("has-progress");
        button.style.setProperty("--progress", `${percent}%`);
        button.style.setProperty("--ring-gradient", `conic-gradient(var(--accent) ${percent}%, var(--border) 0)`);
        ring.textContent = `${Math.round(percent)}%`;
      }
      button.querySelector(".pipeline-stage-status").textContent = stage.status +
        (stage.return_code === null ? "" : ` (${stage.return_code})`) +
        (stage.progress ? ` — ${stage.progress.completed}/${stage.progress.total} tests completed` : "") +
        (stage.tests ? ` — ${stage.tests.passed} passed, ${stage.tests.failed} failed, ${stage.tests.skipped} skipped` : "") +
        (stage.error ? ` — ${stage.error}` : "") +
        (stage.report_error ? ` — ${stage.report_error}` : "");
    });
    title.textContent = `${run.stages[selectedStage].name} output`;
    const log = await request(`${runUrl}/stages/${selectedStage}/log?offset=${offset}`);
    if (currentSelection !== selection) return false;
    if (log.log) {
      output.textContent += log.log;
      output.scrollTop = output.scrollHeight;
    }
    offset = log.next_offset;
    return run.status === "queued" || run.status === "running";
  };
  const refreshRun = () => {
    clearTimeout(pollTimer);
    updateRequested = true;
    if (!updating) poll();
  };
  const poll = async () => {
    updating = true;
    updateRequested = false;
    const currentSelection = selection;
    let active = false;
    try {
      active = await update();
      if (currentSelection === selection) {
        if (pollingError) error.textContent = "";
        pollingError = false;
      }
    } catch (err) {
      if (currentSelection === selection) {
        error.textContent = `Could not update pipeline: ${err.message}. Use Refresh pipelines and runs to retry.`;
        pollingError = true;
      }
    }
    updating = false;
    if (updateRequested) poll();
    else if (active) pollTimer = setTimeout(poll, 2000);
  };
  (async () => {
    try { await loadPipelines(); await loadRuns(); }
    catch (err) { error.textContent = `Could not load pipelines: ${err.message}`; }
    if (!selectedRun) refreshRun();
  })();
})();
