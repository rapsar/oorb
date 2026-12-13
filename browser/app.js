"use strict";

const byId = id => document.getElementById(id);
const fields = new Map();
const cameras = [1, 2];
const stageNames = ["camera1", "camera2", "reconstruct"];
const stateNames = { running: "Running", complete: "Complete", failed: "Failed", cancelled: "Stopped" };
const form = byId("run-form");
const runButton = byId("run");
const cnnModel = byId("cnn-model");
let defaultModel = "";
let current = null;
let timer;
let busy = false;
let movieDirectory;
let pickerTarget;
let currentDirectory;
let browseSequence = 0;
const picker = byId("file-picker");

async function api(path, body) {
  const options = body === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body)
  };
  const response = await fetch(path, options);
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || `Request failed (${response.status})`);
  return data;
}

function option(value, label) {
  const item = document.createElement("option");
  item.value = value;
  item.textContent = label;
  return item;
}

function movieControls(movies) {
  for (const movie of movies) byId("local-movies").append(option(movie.path, movie.name));
  for (const camera of cameras) {
    byId(`movie${camera}`).addEventListener("input", updateOutputHint);
  }
}

function parentPath(path) {
  const split = Math.max(path.lastIndexOf("/"), path.lastIndexOf("\\"));
  return split > 0 ? path.slice(0, split) : split === 0 ? path[0] : "";
}

function updateOutputHint() {
  byId("output-directory").placeholder = parentPath(byId("movie1").value) || "Same folder as camera 1";
}

async function browse(path) {
  const request = ++browseSequence;
  const entries = byId("picker-entries");
  const error = byId("picker-error");
  error.hidden = true;
  entries.textContent = "Loading…";
  byId("picker-use").disabled = true;
  byId("picker-up").disabled = true;
  try {
    const folder = await api(`/api/browse?directory=${encodeURIComponent(path)}`);
    if (request !== browseSequence || !picker.open) return;
    currentDirectory = folder;
    byId("picker-path").value = folder.directory;
    const files = pickerTarget.id === "output-directory" ? [] : folder.movies;
    const choices = [...folder.folders.map(row => [row, true]), ...files.map(row => [row, false])];
    entries.replaceChildren();
    entries.scrollTop = 0;
    for (const [entry, isFolder] of choices) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "picker-entry";
      button.textContent = isFolder ? `${entry.name}/` : entry.name;
      button.addEventListener("click", () => isFolder ? browse(entry.path) : choosePath(entry.path));
      entries.append(button);
    }
    if (!choices.length) entries.textContent = "No matching items";
    byId("picker-use").disabled = false;
    byId("picker-up").disabled = !folder.parent;
  } catch (problem) {
    if (request !== browseSequence || !picker.open) return;
    error.textContent = problem.message;
    error.hidden = false;
    entries.replaceChildren();
    byId("picker-up").disabled = !currentDirectory;
  }
}

function choosePath(path) {
  pickerTarget.value = path;
  updateOutputHint();
  picker.close();
}

for (const button of document.querySelectorAll("[data-pick]")) {
  button.addEventListener("click", () => {
    pickerTarget = byId(button.dataset.pick);
    const folderOnly = pickerTarget.id === "output-directory";
    byId("picker-heading").textContent = folderOnly ? "Choose an output folder" : "Choose a local movie";
    byId("picker-use").hidden = !folderOnly;
    const current = pickerTarget.value.trim();
    currentDirectory = null;
    picker.showModal();
    browse((folderOnly ? current : parentPath(current)) || parentPath(byId("movie1").value) || movieDirectory || "");
  });
}
byId("picker-go").addEventListener("click", () => browse(byId("picker-path").value.trim()));
byId("picker-path").addEventListener("keydown", event => {
  if (event.key === "Enter") { event.preventDefault(); byId("picker-go").click(); }
});
byId("picker-up").addEventListener("click", () => {
  if (!byId("picker-error").hidden) browse(currentDirectory.directory);
  else if (currentDirectory.parent) browse(currentDirectory.parent);
});
byId("picker-use").addEventListener("click", () => choosePath(currentDirectory.directory));

function settingControls(schema) {
  for (const [name, spec] of Object.entries(schema)) {
    const group = document.createElement("div");
    const label = document.createElement("label");
    const input = document.createElement(spec.choices ? "select" : "input");
    const id = `setting-${name}`;
    label.htmlFor = id;
    label.textContent = spec.label;
    input.id = id;
    if (spec.choices) {
      for (const [value, text] of Object.entries(spec.choices)) input.append(option(value, text));
    } else {
      input.type = "number";
      input.step = spec.step;
      input.min = spec.min;
      input.max = spec.max;
      input.required = spec.default !== null || name === "baseline_m";
      if (name === "baseline_m") input.placeholder = "Required";
    }
    input.value = spec.default ?? "";
    fields.set(name, { input, spec });
    group.append(label, input);
    const target = spec.movies ? "movie-settings" : spec.advanced ? "advanced-fields" :
      spec.reconstruction ? "depth-fields" : "detection-fields";
    byId(target).append(group);
  }
  fields.get("filter").input.addEventListener("change", syncFilter);
  syncFilter();
}

function syncFilter() {
  const raw = fields.get("filter").input.value === "raw";
  fields.get("sigma").input.disabled = raw;
  fields.get("reference_sigma").input.disabled = raw;
}

function settings() {
  return Object.fromEntries(Array.from(fields, ([name, { input, spec }]) => [name,
    input.disabled ? spec.default : spec.choices ? input.value : input.value === "" ? null : Number(input.value)]));
}

const count = value => value.toLocaleString();
function showRun(job) {
  current = job;
  busy = job?.state === "running";
  runButton.disabled = busy || !cnnModel.value;
  const name = byId("run-name");
  name.hidden = !job;
  name.textContent = job ? job.movies.join(" / ") : "";
  byId("run-model").hidden = !job?.cnn_model;
  byId("run-model").textContent = job?.cnn_model ? `CNN · ${job.cnn_model}` : "";
  byId("run-directory").hidden = !job?.output_dir;
  byId("run-directory").textContent = job?.output_dir || "";
  const state = byId("state");
  state.textContent = job ? stateNames[job.state] : "Ready";
  state.dataset.state = job?.state || "";

  const step = stageNames.indexOf(job?.stage);
  document.querySelectorAll(".stages li").forEach((item, index) => {
    const detail = item.querySelector("small");
    const done = job?.state === "complete" || index < step;
    item.dataset.status = done ? "done" : index === step && busy ? "active" : "";
    let stats = "";
    if (job && index < 2 && job.totals[index]) {
      stats = job.accepted[index] === null
        ? `${count(job.frames[index])} / ${count(job.totals[index])} frames`
        : `${count(job.accepted[index])} accepted flashes`;
    } else if (job?.state === "complete" && index === 2) {
      stats = `${count(job.points)} points · ${job.offset_frames >= 0 ? "+" : ""}${job.offset_frames} frames`;
    }
    detail.textContent = stats;
  });
  const progress = byId("progress");
  progress.hidden = !busy;
  if (busy) {
    const [n1, n2] = job.totals;
    if (n1 + n2) progress.value = Math.min(1, (job.frames[0] + job.frames[1]) / (n1 + n2));
    else progress.removeAttribute("value");
  }
  const message = byId("message");
  message.classList.toggle("error", job?.state === "failed");
  const description = job?.message || "Select two movies and run the pipeline.";
  if (message.textContent !== description) message.textContent = description;
  byId("stop").hidden = !busy;
  byId("stop").disabled = false;
  byId("log").hidden = !job || job.stage === "prepare";
  byId("run-results").hidden = job?.state !== "complete";
  if (job) {
    const result = `/runs/${job.id}`;
    for (const [id, filename] of Object.entries({ viewer: "viewer", reconstruction: "reconstruction.csv",
      calibration: "calibration.json", camera1: "camera1.csv", camera2: "camera2.csv",
      "offline-viewer": "viewer.html", log: "pipeline.log" })) byId(id).href = `${result}/${filename}`;
  }
}

async function refreshRuns(chooseLatest = false) {
  const jobs = await api("/api/runs");
  const history = byId("runs");
  history.replaceChildren();
  const finished = jobs.filter(job => job.state !== "running");
  byId("history").hidden = !finished.length;
  for (const job of finished.slice(0, 8)) {
    const li = document.createElement("li");
    const button = document.createElement("button");
    const detail = document.createElement("small");
    button.type = "button";
    button.textContent = job.movies.join(" / ");
    const date = new Date(job.created).toLocaleString(undefined, { dateStyle: "short", timeStyle: "short" });
    detail.textContent = `${date} · ${stateNames[job.state]}${job.state === "complete" ? ` · ${count(job.points)} points` : ""}`;
    button.append(detail);
    button.addEventListener("click", () => {
      if (!busy) showRun(job);
    });
    li.append(button);
    history.append(li);
  }
  const running = jobs.find(job => job.state === "running");
  if (running) {
    showRun(running);
    schedulePoll();
  } else if (chooseLatest) showRun(jobs[0] || null);
}

function formError(text) {
  byId("form-error").textContent = text;
  byId("form-error").hidden = !text;
}

function schedulePoll() {
  clearTimeout(timer);
  if (!current || !busy) return;
  timer = setTimeout(async () => {
    try {
      const status = await api(`/api/runs/${current.id}`);
      showRun(status);
      if (busy) schedulePoll();
      else await refreshRuns();
    } catch (error) {
      byId("message").textContent = error.message;
      schedulePoll();
    }
  }, 1100);
}

form.addEventListener("submit", async event => {
  event.preventDefault();
  if (busy) return;
  formError("");
  runButton.disabled = true;
  try {
    const movies = cameras.map(camera => byId(`movie${camera}`).value.trim());
    const output_directory = byId("output-directory").value.trim() || null;
    const job = await api("/api/runs", { movies, output_directory, cnn_model: cnnModel.value, settings: settings() });
    showRun(job);
    schedulePoll();
    if (matchMedia("(max-width: 800px)").matches) byId("monitor-heading").scrollIntoView({ block: "start" });
  } catch (error) {
    formError(error.message);
    runButton.disabled = !cnnModel.value;
  }
});

byId("stop").addEventListener("click", async () => {
  byId("stop").disabled = true;
  try {
    showRun(await api(`/api/runs/${current.id}/cancel`, {}));
    byId("stop").disabled = busy;
  } catch (error) {
    formError(error.message);
    byId("stop").disabled = false;
  }
});

byId("defaults").addEventListener("click", () => {
  for (const { input, spec } of fields.values()) input.value = spec.default ?? "";
  cnnModel.value = defaultModel;
  syncFilter();
  formError("");
});

async function init() {
  try {
    const config = await api("/api/config");
    movieDirectory = config.movie_directory;
    movieControls(config.movies);
    settingControls(config.fields);
    defaultModel = config.default_cnn_model ?? "";
    const available = config.cnn_models.length > 0;
    cnnModel.replaceChildren(...config.cnn_models.map(name => option(name, name)));
    cnnModel.value = defaultModel;
    cnnModel.disabled = !available;
    if (!available) {
      cnnModel.append(option("", "No CNNs available"));
      byId("cnn-empty").textContent = `Add a checkpoint to ${config.cnn_directory}, then reload this page.`;
      byId("cnn-empty").hidden = false;
    }
    await refreshRuns(true);
  } catch (error) {
    formError(error.message);
  }
}
init();
