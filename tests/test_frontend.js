/* Pure frontend regressions. No server, browser, RF hardware or DOM emulation. */
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const sourcePath = path.join(
  __dirname,
  "..",
  "signalclassifier",
  "static",
  "app.js",
);
const original = fs.readFileSync(sourcePath, "utf8");
const init = "init().catch(showError);";
assert.equal(
  original.split(init).length,
  2,
  "One startup hook must be replaced to test pure helpers",
);
const source = original.replace(
  init,
  `globalThis.helpers = {
  state, paletteRGB, averagePowerBins, associatedDetectionIndex, classifiedDetections,
  frequencyBox, frameFromSnapshot, addWaterfall, waterfallGeometry, observationCell,
  observationTrack, captureBudgetEstimate, stopReasonText, trainingOnly,
  rankedComparisonEntries, liveModelRecommendations, liveSampleMetrics, recordingSelectionWithAdditions,
  topologyAvailable, validateTopologyIds, selectedTopologyIds, prepareExperimentDraft, cleanupDeletionPlan,
  normalizeOptimizationConfig, optimizationBaseConfig, optimizationBestConfig, selectionObjectiveLabel, partialOptimizationReports,
  normalizeExecutionConfig, telemetrySummary, phaseTimingRows, phaseTime, resourceMetricSummary,
  analysisDecision, analysisStatus, analysisConclusionRows, analysisStageOrder,
  matchedSignalClassifications, analysisExpertSelection, analysisSettingsPayload, analysisCoverageSummary,
  analysisPredictionExplanation, presentChildren, replaceContent, analysisLabel, analysisScoreKind,
  selectedDeletionPlan, normalizeGithubPublication, githubPublicationURL, publicationStateLabel,
  classificationEnabled, currentClassificationEnabled, classificationFormValue, detectionTone, detectionModulationLabel,
  spectrumContext, mergeSpectrumFrame, spectrumStreamMessage, streamBackoff, waterfallPixelRows,
  generatorSchemeKind, generatorFacets, generatorVisibleSchemes, generatorSelectionWithAdditions,
  generatorValueList, generatorConfig, generatorEffectiveGains, generatorCaseSummary, generatorStartPayload,
  generatorBusy, generatorNeedsAttention, generatorStatusLabel, generatorReferenceStatus, recordingMeta,
  campaignConfig, campaignStatusLabel, campaignActive, campaignTerminal, campaignEta, campaignSummary, mergeCampaignSummaries,
  campaignStatusFrame, campaignFreshness, campaignServiceURL, campaignAPIFallbackURL, campaignSnapshotTarget, campaignDetailData, campaignFinalTestValue,
  generatorRejectedModes, generatorPruneRejected, useAllRecordingsFlag, normalizeTrainingPlanSettings, trainingSamplingSummary
};`,
);
const sandbox = {
  Intl,
  console,
  Set,
  Map,
  Date,
  URL,
  window: {},
  document: {},
};
vm.createContext(sandbox);
vm.runInContext(source, sandbox, { filename: sourcePath });
const f = sandbox.helpers;
const mergeFrame = { session_id: "s1", source_epoch: "s1:2", source: "synthetic", sample_rate: 256000, center_frequency_hz: 100e6, timestamp: "2026-11-22T10:00:02Z", frequencies_hz: [1,2], power_dbfs: [-50,-30] };
const modelMetadata = { ...mergeFrame, timestamp: "2026-11-22T10:00:01Z", classification: { label: "AM" }, classification_comparison: [{model_id:"one"}], signal_classifications: [{channel_id:"one"}] };
assert.equal(f.mergeSpectrumFrame(mergeFrame,modelMetadata).classification.label,"AM");
for (const changed of [{ session_id:"other" },{source_epoch:"s1:1"},{center_frequency_hz:99e6},{sample_rate:1e6},{timestamp:"2026-11-22T09:59:58Z"}]) {
 const merged=f.mergeSpectrumFrame(mergeFrame,{...modelMetadata,...changed});
 assert.equal(merged.classification,null);assert.equal(merged.signal_classifications.length,0);
 assert.equal(merged.timestamp,mergeFrame.timestamp,"Metadata never overwrites newer RF data");
}
const disabledMerge=f.mergeSpectrumFrame({...mergeFrame,classification_enabled:false},modelMetadata);
assert.equal(disabledMerge.classification.status,"disabled");assert.equal(disabledMerge.classification_comparison.length,0);
assert.equal(f.spectrumStreamMessage({type:"spectrum",sequence:2,frame:mergeFrame},1).timestamp,mergeFrame.timestamp);
for(const bad of [{type:"spectrum",sequence:1,frame:mergeFrame},{type:"spectrum",sequence:NaN,frame:mergeFrame},{type:"heartbeat",sequence:3},{type:"spectrum",sequence:3,frame:{frequencies_hz:[1,2],power_dbfs:[1]}}]) assert.equal(f.spectrumStreamMessage(bad,1),null);
assert.deepEqual([1,2,3,4,5,20].map(n=>f.streamBackoff(n)),[1000,2000,4000,8000,10000,10000]);

const pixelGeometry={top:20,plotHeight:10,windowMs:10000,latestTime:100000};
const pixelSources=[{id:"a",timeMs:99900,duration:.02,power:[-40,null],detections:[]},{id:"b",timeMs:99800,duration:.02,power:[-20,-60],detections:[]},{id:"c",timeMs:95000,duration:.02,power:[-50,-80],detections:[]}];
const pixelCache=new Map(),pixels=f.waterfallPixelRows(pixelSources,pixelGeometry,pixelCache);
assert.equal(pixels.length,2,"Unobserved timepixel groups stay absent, never interpolated");
assert.equal(pixels[0].power[0],-20,"Timepixel uses peak maximum only for display");
assert.equal(pixels[0].timeMs,99900,"Aggregated row keeps an actual observation timestamp");
assert.equal(f.waterfallPixelRows(pixelSources,pixelGeometry,pixelCache)[0],pixels[0],"Unchanged timepixel raster is reused");
assert.deepEqual(Array.from(pixelSources[0].power),[-40,null],"Grouping never changes raw observations");
const labels = {
  waveform_family: [
    { id: "multicarrier", name: "Mehrträgerartig" },
    { id: "single_carrier", name: "Einträgerartig" },
  ],
};
assert.equal(
  f.analysisLabel("multicarrier", "waveform_family", labels),
  "Mehrträgerartig",
);
assert.equal(
  f.analysisLabel("single_carrier", "waveform_family", labels),
  "Einträgerartig",
);
assert.equal(
  f.analysisLabel("Eigene Klasse", "modulation", labels),
  "Eigene Klasse",
);
assert.equal(
  f.analysisScoreKind("heuristic_support_not_probability"),
  "heuristischer Hinweis, keine Wahrscheinlichkeit",
);
assert.ok(
  f
    .analysisScoreKind("uncalibrated_model_scores_not_averaged")
    .includes("nicht gemittelt"),
);
assert.deepEqual(
  Array.from(f.presentChildren([null, undefined, false, 0, "", "Signal"])),
  [0, "", "Signal"],
);
let replaced;
f.replaceContent(
  {
    replaceChildren(...children) {
      replaced = children;
    },
  },
  null,
  "Status",
  null,
  undefined,
  0,
);
assert.deepEqual(
  Array.from(replaced),
  ["Status", 0],
  "Conditional absent nodes must not become literal null text",
);

// Averaging dB values would erase the stronger signal's actual contribution.
assert.ok(
  Math.abs(f.averagePowerBins([-20, -40], 1)[0] - -22.967086218813387) < 1e-8,
);
assert.equal(f.averagePowerBins([null, undefined, NaN], 1)[0], null);
for (const name of ["viridis", "cividis", "inferno"]) {
  let previous = -1;
  for (let i = 0; i < 256; i++) {
    const rgb = f.paletteRGB(name, i / 255);
    assert.ok(
      rgb.every(
        (value) => Number.isInteger(value) && value >= 0 && value <= 255,
      ),
    );
    const linear = rgb.map((value) => {
      const channel = value / 255;
      return channel <= 0.04045
        ? channel / 12.92
        : ((channel + 0.055) / 1.055) ** 2.4;
    });
    const luminance =
      0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2];
    assert.ok(
      luminance >= previous - 0.002,
      `${name}: power-to-lightness mapping must not reverse`,
    );
    previous = luminance;
  }
}

// A classifier operating on one extracted channel cannot classify its neighbours.
const detections = [
  { frequency_hz: 100e6, bandwidth_hz: 20_000 },
  { frequency_hz: 100.5e6, bandwidth_hz: 40_000 },
  { frequency_hz: 100.8e6, bandwidth_hz: 10_000 },
];
const prediction = {
  label: "FM",
  center_frequency_hz: 100.5e6,
  sample_rate: 50_000,
};
assert.equal(f.associatedDetectionIndex(detections, prediction), 1);
assert.equal(f.classificationFormValue({ elements: {} }), true, "Missing option preserves the enabled default");
assert.equal(f.classificationFormValue({ elements: { classification_enabled: { checked: true } } }), true);
assert.equal(f.classificationFormValue({ elements: { classification_enabled: { checked: false } } }), false, "Receiver and scan payloads preserve an explicit false");
assert.equal(f.classificationEnabled({}), true);
assert.equal(f.classificationEnabled({ classification_enabled: false }), false);
assert.equal(f.classificationEnabled({ receiver: { config: { classification_enabled: false } } }), false);
assert.equal(f.classificationEnabled({ classification: { status: "disabled", label: "FM" } }), false);
assert.equal(f.associatedDetectionIndex(detections, { ...prediction, status: "disabled" }), -1);
assert.equal(f.associatedDetectionIndex(detections, { ...prediction, enabled: false }), -1);
const stoppedClassificationState = f.state.status;
f.state.status = { receiver: { config: { classification_enabled: false }, running: false } };
assert.equal(f.currentClassificationEnabled({ classification_enabled: true }), false, "Retained disabled receiver state also suppresses stale cached results");
assert.equal(f.detectionTone({ detected_modulation: "FM" }), "unknown", "Waterfall history cannot retain class colors while classification is switched off");
assert.equal(f.detectionModulationLabel({ detected_modulation: "FM" }), "Detektion");
f.state.status = stoppedClassificationState;
const classified = f.classifiedDetections(detections, prediction);
assert.deepEqual(
  Array.from(classified, (value) => value.detected_modulation),
  ["unbekannt", "FM", "unbekannt"],
);
assert.equal(
  f.associatedDetectionIndex(detections, { label: "AM" }),
  -1,
  "Untuned predictions have no RF association",
);
assert.equal(
  f.associatedDetectionIndex(detections, { ...prediction, label: "unknown" }),
  -1,
);
assert.equal(
  f.associatedDetectionIndex(detections, {
    ...prediction,
    center_frequency_hz: 300e6,
  }),
  -1,
);
assert.equal(
  f.associatedDetectionIndex(detections, {
    ...prediction,
    confidence_kind: "insufficient_segment",
  }),
  -1,
);

for (const detection of [
  { frequency_min_hz: 90, frequency_max_hz: 110 },
  { frequency_min_hz: 195, frequency_max_hz: 220 },
  { frequency_min_hz: 140, frequency_max_hz: 140.0001 },
]) {
  const box = f.frequencyBox(detection, 100, 200, 65, 500);
  assert.ok(box.x >= 65 && box.width > 0 && box.x + box.width <= 565 + 1e-9);
}
assert.equal(
  f.frequencyBox({ frequency_hz: 20, bandwidth_hz: 2 }, 100, 200, 65, 500),
  null,
);

const epoch = Date.parse("2026-11-20T10:00:00Z");
const snapshot = {
  timestamp: new Date(epoch).toISOString(),
  source: "synthetic",
  sample_rate: 256_000,
  block_sample_count: 4096,
  center_frequency_hz: 100e6,
  frequencies_hz: [99_999_000, 100_000_000, 100_001_000],
  power_dbfs: [-60, -20, -60],
  detections,
  classification: prediction,
};
// FFTs may cover only the first half of a receiver block. The time box must
// describe that analyzed prefix, never its unanalyzed tail or publication time.
const analysisTime = new Date(epoch + 256).toISOString();
const analyzedPrefix = f.frameFromSnapshot({
  ...snapshot,
  timestamp: new Date(epoch + 512).toISOString(),
  analysis_timestamp: analysisTime,
  analysis_sample_count: 65536,
  analysis_duration_seconds: 0.256,
  block_sample_count: 131072,
  block_duration_seconds: 0.512,
  rf_timestamp_verified: false,
});
assert.equal(analyzedPrefix.timeMs, epoch + 256);
assert.equal(analyzedPrefix.id, analysisTime);
assert.equal(analyzedPrefix.duration, 0.256);
assert.equal(analyzedPrefix.timestampVerified, false);
assert.equal(
  f.frameFromSnapshot({
    ...snapshot,
    analysis_sample_count: 65536,
    block_sample_count: 131072,
    block_duration_seconds: 0.512,
  }).duration,
  0.256,
  "Analyzed sample count takes priority over the full receiver block",
);

assert.equal(f.addWaterfall(snapshot), true);
assert.equal(
  f.addWaterfall(snapshot),
  false,
  "Polling an unchanged frame cannot manufacture another row",
);
assert.equal(f.state.waterfall.length, 1);
assert.equal(f.state.waterfall[0].duration, 4096 / 256_000);
assert.equal(
  f.addWaterfall({ ...snapshot, timestamp: null }),
  false,
  "Missing capture time must not use the browser clock",
);
assert.equal(f.state.waterfall.length, 1);
assert.equal(
  f.addWaterfall({
    ...snapshot,
    timestamp: new Date(epoch + 20_000).toISOString(),
  }),
  true,
);
assert.equal(
  f.state.waterfall.length,
  2,
  "A twenty-second observation gap must stay a gap, not twenty fabricated rows",
);
assert.equal(f.state.waterfall[0].timeMs - f.state.waterfall[1].timeMs, 20_000);
assert.equal(
  f.addWaterfall({
    ...snapshot,
    timestamp: new Date(epoch + 21_000).toISOString(),
    sample_rate: 512_000,
  }),
  true,
);
assert.equal(
  f.state.waterfall.length,
  1,
  "Retuning/rate changes reset incompatible waterfall history",
);
f.addWaterfall({ ...snapshot, session_id: "epoch-session", source_epoch: "epoch-session:0" });
f.addWaterfall({ ...snapshot, session_id: "epoch-session", source_epoch: "epoch-session:1", timestamp: new Date(epoch + 1).toISOString() });
assert.equal(f.state.waterfall.length, 1, "A new RF epoch resets the history even after an unobserved A→B→A frequency return");
assert.notEqual(f.frameFromSnapshot({ ...snapshot, source_epoch: "epoch-session:0" }).key, f.frameFromSnapshot({ ...snapshot, source_epoch: "epoch-session:1" }).key);
for (let i = 0; i < 250; i++)
  f.addWaterfall({
    ...snapshot,
    timestamp: new Date(epoch + i * 1000).toISOString(),
  });
assert.equal(
  f.state.waterfall.length,
  250,
  "History retains actual samples beyond the old 240-frame polling cap",
);
const rowTemplate = f.state.waterfall[0];
f.state.waterfall = Array.from({length:12000},(_,i)=>({...rowTemplate,id:`stored-${i}`,timeMs:epoch+600000-i*40}));
f.addWaterfall({...snapshot,timestamp:new Date(epoch+600001).toISOString()});
assert.equal(f.state.waterfall.length,12000,"History is bounded independently of streaming rate");
f.addWaterfall({...snapshot,timestamp:new Date(epoch+1200002).toISOString()});
assert.equal(f.state.waterfall.length,1,"Samples older than600seconds are removed, not stretched across the gap");
const frame = {
  ...f.state.waterfall[0],
  detections: [...detections, ...detections],
};
const geometry = f.waterfallGeometry(frame, [], 300, 410, {
  windowSeconds: 180,
  overlay: true,
});
assert.equal(geometry.badges.length, 4);
for (let i = 0; i < geometry.badges.length; i++) {
  const a = geometry.badges[i];
  assert.ok(
    a.x >= geometry.left && a.x + a.width <= 300 - geometry.right + 1e-8,
  );
  for (let j = i + 1; j < geometry.badges.length; j++) {
    const b = geometry.badges[j];
    assert.ok(
      a.x + a.width <= b.x ||
        b.x + b.width <= a.x ||
        a.y + a.height <= b.y ||
        b.y + b.height <= a.y,
    );
  }
}
assert.equal(
  f.observationCell(
    { timeMs: geometry.latestTime - 181_000, duration: 0.1 },
    geometry,
  ),
  null,
);
const observed = (timeMs) => ({ ...frame, timeMs, duration: 0.02 });
assert.equal(
  f.observationTrack(
    detections[0],
    [
      observed(frame.timeMs),
      observed(frame.timeMs - 1000),
      observed(frame.timeMs - 8000),
    ],
    geometry,
  ).length,
  2,
);

const budget = f.captureBudgetEstimate(5e6, 180, 512 * 1048576);
assert.equal(budget.bytesPerSecond, 40e6);
assert.equal(budget.requestedBytes, 7.2e9);
assert.equal(budget.budgetSeconds, 13.4217728);
assert.ok(f.stopReasonText("storage_limit").includes("Dateibudget"));

// Rankings supplied by validation remain independent of the final-test score.
const entries = [
  {
    topology_id: "fast",
    model_id: "fast-model",
    evaluation_available: true,
    score: { eligible_for_live: true },
    metrics: { accuracy: 0.1 },
    score_rank: 1,
    accuracy_rank: 2,
  },
  {
    topology_id: "accurate",
    model_id: "accurate-model",
    evaluation_available: true,
    score: { eligible_for_live: true },
    metrics: { accuracy: 0.99 },
    score_rank: 2,
    accuracy_rank: 1,
  },
  {
    topology_id: "unvalidated",
    model_id: "unvalidated-model",
    evaluation_available: false,
    score: { eligible_for_live: false },
    score_rank: null,
  },
];
const report = {
  rankings: { score: ["fast", "accurate"], accuracy: ["accurate", "fast"] },
  recommended_topology_ids: ["fast", "unvalidated", "accurate"],
};
assert.deepEqual(
  Array.from(
    f.rankedComparisonEntries(entries, report, "score"),
    (value) => value.entry.topology_id,
  ),
  ["fast", "accurate", "unvalidated"],
);
assert.deepEqual(
  Array.from(
    f.rankedComparisonEntries(entries, report, "accuracy"),
    (value) => value.entry.topology_id,
  ),
  ["accurate", "fast", "unvalidated"],
);
assert.deepEqual(Array.from(f.liveModelRecommendations(report, entries)), [
  "fast-model",
  "accurate-model",
]);
assert.equal(f.trainingOnly({ evaluation_available: false }), true);
assert.equal(
  f.liveSampleMetrics({
    rolling: {
      observations: 0,
      latency_ms_p50: 0,
      latency_ms_p95: 0,
      warmup: true,
    },
  }).p50,
  null,
);

// Oversized library selections are rejected atomically, never silently truncated.
const selection = new Set(
  Array.from({ length: 999 }, (_, i) => `recording-${i}`),
);
const fullSelection = f.recordingSelectionWithAdditions(selection, [
  "one-more",
]);
assert.equal(fullSelection.size, 1000);
assert.equal(
  selection.size,
  999,
  "Preview does not mutate the existing selection",
);
assert.equal(
  f.recordingSelectionWithAdditions(fullSelection, ["label-limit"], 1000),
  null,
);
assert.equal(
  f.recordingSelectionWithAdditions(fullSelection, ["deletion-selection"]).size,
  1001,
);
assert.equal(fullSelection.size, 1000);
assert.equal(
  f.recordingSelectionWithAdditions(
    new Set(),
    Array.from({ length: 10001 }, (_, i) => String(i)),
  ),
  null,
);

// Select-all uses only actually available topologies; disabled ANN cannot leak
// back into an experiment through selected options or an imported draft.
const catalog = [
  { id: "baseline", name: "LDA", family: "feature_lda", status: "available" },
  { id: "ann", name: "CNN", family: "iq_cnn", status: "requires_torch" },
  { id: "custom-ann", name: "Custom CNN", family: "iq_cnn" },
];
assert.equal(f.topologyAvailable(catalog[0], false), true);
assert.equal(f.topologyAvailable(catalog[1], false), false);
assert.equal(f.topologyAvailable(catalog[2], false), false);
assert.deepEqual(
  Array.from(f.validateTopologyIds(["baseline"], catalog, false)),
  ["baseline"],
);
assert.throws(() => f.validateTopologyIds(["ann"], catalog, false), /PyTorch/);
assert.throws(
  () =>
    f.validateTopologyIds(
      Array.from({ length: 51 }, (_, i) => String(i)),
      catalog,
      false,
    ),
  /50/,
);
const options = [
  { value: "baseline", selected: true, disabled: false },
  { value: "ann", selected: true, disabled: true },
];
sandbox.document.querySelector = (selector) =>
  selector === "#experiment-topology" ? { options } : null;
assert.deepEqual(Array.from(f.selectedTopologyIds()), ["baseline"]);
options.forEach((option) => {
  option.selected = false;
});
assert.deepEqual(
  Array.from(f.selectedTopologyIds()),
  [],
  "Clear selection must stay intentionally empty",
);
const draft = {
  source: "recordings",
  topology_ids: ["baseline"],
  recording_ids: ["available-a", "missing-b"],
  segment_lengths: [2048],
  augmentation: { frequency_offset_hz: 50 },
};
const prepared = f.prepareExperimentDraft(
  draft,
  catalog,
  ["available-a"],
  false,
);
for (const consent of [true, false]) {
  assert.equal(f.prepareExperimentDraft({ ...draft, allow_same_session: consent }, catalog, ["available-a"], false).config.allow_same_session, consent,
    "Explicit same-session consent survives draft validation");
}
assert.throws(() => f.prepareExperimentDraft({ ...draft, allow_same_session: "true" }, catalog, ["available-a"], false), /boolescher/);
for (const consent of [true, false]) {
  assert.equal(f.prepareExperimentDraft({ ...draft, allow_same_session: true, respect_generation_splits: consent }, catalog, ["available-a"], false).config.respect_generation_splits, consent);
}
assert.throws(() => f.prepareExperimentDraft({ ...draft, respect_generation_splits: "true" }, catalog, ["available-a"], false), /boolescher/);
assert.throws(() => f.prepareExperimentDraft({ ...draft, allow_same_session: false, respect_generation_splits: true }, catalog, ["available-a"], false), /derselben Sitzung/);
assert.equal(f.recordingMeta({id:"generated",annotation:{verification_kind:"generator_reference",verified:true,label:"AM"}}).generator_reference,true);
assert.equal(f.recordingMeta({id:"generated",metadata:{global:{"sc:generation":{mode_id:"am"}}}}).generator_reference,true);
assert.equal(f.recordingMeta({id:"ordinary",annotation:{verified:true,label:"AM"}}).generator_reference,false);
assert.equal(
  f.useAllRecordingsFlag(undefined, "recordings", "training_only"),
  false,
);
assert.equal(f.useAllRecordingsFlag(true, "recordings", "training_only"), true);
for (const value of ["true", 1, null, {}, []])
  assert.throws(
    () => f.useAllRecordingsFlag(value, "recordings", "training_only"),
    /boolescher/,
  );
assert.throws(
  () => f.useAllRecordingsFlag(true, "synthetic", "training_only"),
  /Nur trainieren/,
);
assert.throws(
  () => f.useAllRecordingsFlag(true, "recordings", "independent"),
  /Nur trainieren/,
);
for (const enabled of [false, true])
  assert.equal(
    f.prepareExperimentDraft(
      {
        ...draft,
        evaluation_mode: "training_only",
        use_all_recordings: enabled,
      },
      catalog,
      ["available-a"],
      false,
    ).config.use_all_recordings,
    enabled,
    "All-file sampling flag roundtrips without coercion",
  );
assert.equal(
  prepared.config.use_all_recordings,
  false,
  "Old drafts restore the disabled default",
);
assert.throws(
  () =>
    f.prepareExperimentDraft(
      { ...draft, use_all_recordings: "true" },
      catalog,
      ["available-a"],
      false,
    ),
  /boolescher/,
);
assert.throws(
  () =>
    f.prepareExperimentDraft(
      { ...draft, evaluation_mode: "independent", use_all_recordings: true },
      catalog,
      ["available-a"],
      false,
    ),
  /Nur trainieren/,
);
const trainingPlanSettings = {
  evaluation_mode: "training_only",
  optimization: { enabled: false },
  respect_generation_splits: false,
  use_all_recordings: true,
  segment_length: 512,
  segment_lengths: [512],
  learning_rate: 0.001,
  learning_rates: [0.001],
  batch_size: 32,
  batch_sizes: [32],
};
assert.deepEqual(
  JSON.parse(
    JSON.stringify(f.normalizeTrainingPlanSettings(trainingPlanSettings)),
  ),
  trainingPlanSettings,
);
for (const mutation of [
  { use_all_recordings: false },
  { use_all_recordings: "true" },
  { respect_generation_splits: true },
  { optimization: { enabled: true } },
  { evaluation_mode: "independent" },
  { segment_length: 128, segment_lengths: [128] },
  { segment_lengths: [512, 1024] },
  { learning_rates: [0.01] },
  { batch_size: 0, batch_sizes: [0] },
  { topology_ids: ["replacement"] },
])
  assert.throws(
    () =>
      f.normalizeTrainingPlanSettings({ ...trainingPlanSettings, ...mutation }),
    /Trainingsplan/,
  );
assert.equal(
  trainingPlanSettings.segment_lengths.length,
  1,
  "Response preparation does not mutate backend values",
);
const samplingText = f.trainingSamplingSummary({
  recordings: 100,
  segments: 500,
  retained_iq_bytes: 4 * 1048576,
  budget_iq_bytes: 128 * 1048576,
  capped: true,
  all_recordings_represented: true,
});
assert.match(samplingText, /100 Dateien/);
assert.match(samplingText, /500.*ausgewählte Segmente/);
assert.match(samplingText, /4 MiB \/ 128 MiB/);
assert.match(samplingText, /Jede gewählte Datei/);
assert.match(samplingText, /begrenzt/);
assert.equal(f.trainingSamplingSummary(null), null);
assert.match(f.trainingSamplingSummary({}), /unbekannt/);

assert.deepEqual(Array.from(prepared.recordingIds), ["available-a"]);
assert.deepEqual(Array.from(prepared.missingRecordingIds), ["missing-b"]);
assert.deepEqual(
  Array.from(
    f.prepareExperimentDraft(
      { ...draft, topology_ids: [] },
      catalog,
      ["available-a"],
      false,
    ).topologyIds,
  ),
  [],
  "Drafts preserve a deliberately cleared topology selection",
);
assert.throws(
  () =>
    f.prepareExperimentDraft(
      { ...draft, topology_ids: ["ann"] },
      catalog,
      ["available-a"],
      false,
    ),
  /PyTorch/,
);
assert.throws(
  () =>
    f.prepareExperimentDraft(
      { ...draft, augmentation: { frequency_offset_hz: NaN } },
      catalog,
      ["available-a"],
      false,
    ),
  /Kanalparameter/,
);
assert.equal(
  draft.augmentation.frequency_offset_hz,
  50,
  "Validation must not partially mutate the draft",
);

// Cleanup sends exactly the reviewed immutable file identities, including labels.
const preview = {
  max_duration_seconds: 0.5,
  recordings: [
    {
      id: "short-a",
      filename: "short-a.sigmf-meta",
      duration_seconds: 0.4999,
      bytes: 100,
      verified: true,
      label: "AM",
      fingerprint: "fp-a",
    },
    {
      id: "short-b",
      filename: "short-b.sigmf-meta",
      duration_seconds: 0.02,
      bytes: 20,
      fingerprint: "fp-b",
    },
  ],
  count: 2,
  total_bytes: 120,
  expected_files: { "short-a": "fp-a", "short-b": "fp-b" },
  skipped: [{ id: "protected", reason: "Experiment" }],
  blocked_reason: null,
};
const plan = f.cleanupDeletionPlan(preview);
assert.deepEqual(Array.from(plan.recording_ids), ["short-a", "short-b"]);
assert.equal(plan.max_duration_seconds, 0.5);
assert.equal(plan.expected_files["short-a"], "fp-a");
assert.ok(
  Object.isFrozen(plan) &&
    Object.isFrozen(plan.recording_ids) &&
    Object.isFrozen(plan.expected_files),
);
preview.recordings.push({
  id: "newly-closed",
  duration_seconds: 0.1,
  fingerprint: "fp-new",
});
assert.equal(
  plan.recording_ids.length,
  2,
  "A library refresh cannot add newly closed files to an existing confirmation",
);
preview.recordings.pop();
for (const invalid of [0.5, 0.5001, -0.1, NaN, undefined, "0.4"]) {
  assert.throws(
    () =>
      f.cleanupDeletionPlan({
        ...preview,
        recordings: [{ ...preview.recordings[0], duration_seconds: invalid }],
        count: 1,
      }),
    /Vorschau/,
  );
}
assert.throws(
  () => f.cleanupDeletionPlan({ ...preview, blocked_reason: "Empfang läuft" }),
  /Empfang/,
);
assert.throws(
  () => f.cleanupDeletionPlan({ ...preview, expected_files: {} }),
  /Dateiabgleich/,
);
assert.throws(
  () =>
    f.cleanupDeletionPlan({
      ...preview,
      expected_files: { "short-a": "changed", "short-b": "fp-b" },
    }),
  /Dateiabgleich/,
);
assert.throws(
  () => f.cleanupDeletionPlan({ ...preview, count: 3 }),
  /unvollständig/,
);
assert.throws(
  () => f.cleanupDeletionPlan({ ...preview, max_duration_seconds: 1 }),
  /ungültig/,
);
assert.equal(
  f.cleanupDeletionPlan({
    ...preview,
    recordings: [],
    count: 0,
    expected_files: {},
  }).recording_ids.length,
  0,
);
const manualPreview = {
  max_duration_seconds: null,
  recordings: [
    {
      id: "long",
      duration_seconds: 30,
      fingerprint: "long-v1",
      label: "AM",
      verified: true,
    },
    { id: "chosen-short", duration_seconds: 0.2, fingerprint: "short-v1" },
  ],
  count: 2,
  expected_files: { long: "long-v1", "chosen-short": "short-v1" },
  blocked_reason: null,
};
const manualPlan = f.selectedDeletionPlan(manualPreview, [
  "long",
  "chosen-short",
  "protected",
]);
assert.equal(
  manualPlan.max_duration_seconds,
  null,
  "Manual selection is not restricted to short clips",
);
assert.deepEqual(
  Array.from(manualPlan.recording_ids),
  ["long", "chosen-short"],
  "Only previewed, selected candidate IDs are approved",
);
assert.equal(manualPlan.expected_files.long, "long-v1");
assert.ok(Object.isFrozen(manualPlan.recording_ids));
assert.throws(
  () => f.selectedDeletionPlan(manualPreview, ["chosen-short"]),
  /Vorschau/,
);
assert.throws(
  () =>
    f.selectedDeletionPlan(
      { ...manualPreview, expected_files: { long: "changed" } },
      ["long", "chosen-short"],
    ),
  /Dateiabgleich/,
);
assert.throws(
  () =>
    f.selectedDeletionPlan(
      { ...manualPreview, blocked_reason: "Empfang läuft" },
      ["long", "chosen-short"],
    ),
  /Empfang/,
);
assert.throws(
  () =>
    f.selectedDeletionPlan({ ...manualPreview, max_duration_seconds: 0.5 }, [
      "long",
      "chosen-short",
    ]),
  /ungültig/,
);
assert.throws(
  () => f.selectedDeletionPlan(manualPreview, ["long", "long"]),
  /Auswahl/,
);
assert.throws(
  () =>
    f.selectedDeletionPlan(
      manualPreview,
      Array.from({ length: 10001 }, (_, i) => String(i)),
    ),
  /Auswahl/,
);

const publicationOff = f.normalizeGithubPublication();
assert.equal(publicationOff.enabled, false);
assert.equal(publicationOff.repository, "schildtaero/SignalClassifier");
assert.equal(publicationOff.branch, "experiment-results");
const publicationOn = f.normalizeGithubPublication({
  enabled: true,
  repository: "research/radio-results",
  branch: "paper/experiment-1",
});
assert.equal(publicationOn.enabled, true);
assert.equal(publicationOn.branch, "paper/experiment-1");
for (const invalid of [
  { enabled: "true" },
  { token: "must-never-export" },
  { repository: "https://github.com/user/repo" },
  { repository: "user/repo/extra" },
  { repository: "owner_name/repo" },
  { branch: "../main" },
  { branch: "main" },
  { branch: "MASTER" },
  { branch: "x".repeat(101) },
  { branch: "main lock" },
  { branch: "branch.lock" },
])
  assert.throws(() => f.normalizeGithubPublication(invalid));
assert.equal(
  f.githubPublicationURL(
    "https://github.com/research/radio-results/tree/paper",
  ),
  "https://github.com/research/radio-results/tree/paper",
);
for (const url of [
  "javascript:alert(1)",
  "https://github.com.evil.invalid/repo",
  "https://user:secret@github.com/repo",
  "http://github.com/repo",
])
  assert.equal(f.githubPublicationURL(url), null);
assert.equal(
  f.publicationStateLabel("failed"),
  "Veröffentlichung fehlgeschlagen",
);
const publicationDraft = f.prepareExperimentDraft(
  { ...draft, github_publication: publicationOn },
  catalog,
  ["available-a"],
  false,
);
assert.equal(publicationDraft.githubPublication.enabled, true);
assert.equal(
  publicationDraft.githubPublication.repository,
  "research/radio-results",
);
assert.equal(
  f.prepareExperimentDraft(draft, catalog, ["available-a"], false)
    .githubPublication.enabled,
  false,
  "Old drafts must not inherit a previous opt-in",
);

// Automatic optimization uses independent validation and a bounded portable search config.
assert.equal(f.normalizeOptimizationConfig({}).enabled, false);
assert.throws(
  () => f.normalizeOptimizationConfig({ enabled: true, max_trial: 1 }),
  /Unbekannte HPO-Konfigurationsfelder/,
);
assert.throws(
  () =>
    f.normalizeOptimizationConfig({
      enabled: true,
      search_space: { lr_min: 0.0001 },
    }),
  /Unbekannte HPO-Suchraumfelder/,
);
assert.equal(
  f.selectionObjectiveLabel({ selection_objective: "score" }),
  "Val-Score",
);
assert.equal(
  f.selectionObjectiveLabel({ selection_objective: "balanced_accuracy" }),
  "Val-bal. Genauigkeit",
);
assert.equal(f.selectionObjectiveLabel({}), "Val-F1");
const partialSearch = {
  enabled: true,
  best_trial: 1,
  best_config: {
    segment_length: 1024,
    learning_rate: 0.001,
    batch_size: 16,
    epochs: 3,
  },
  trials: [{ trial: 1, status: "completed" }],
};
const partial = f.partialOptimizationReports(
  {
    partial_reports: [
      {
        path: "topology-a/report.json",
        kind: "report",
        report: { optimization: partialSearch },
      },
      {
        path: "topology-a/optimization.json",
        kind: "optimization",
        report: { ...partialSearch, stop_reason: "user_cancellation" },
      },
      {
        path: "topology-b/optimization.json",
        kind: "optimization",
        report: { ...partialSearch, topology_id: "b" },
      },
    ],
  },
  {},
);
assert.equal(
  partial.length,
  2,
  "Persisted optimization and model reports for one topology are deduplicated",
);
assert.equal(partial[0].optimization.stop_reason, "user_cancellation");
const hpo = f.normalizeOptimizationConfig({ enabled: true }, 2048);
assert.equal(hpo.method, "random");
assert.equal(hpo.max_trials, 12);
assert.equal(hpo.timeout_seconds, 300);
assert.equal(
  f.normalizeOptimizationConfig({ enabled: true, timeout_seconds: 0.5 })
    .timeout_seconds,
  0.5,
);
const baseFields = f.optimizationBaseConfig(hpo);
assert.deepEqual(Array.from(baseFields.segment_lengths), [1024]);
assert.deepEqual(Array.from(baseFields.learning_rates), [0.00001]);
assert.deepEqual(Array.from(baseFields.batch_sizes), [16]);
assert.equal(baseFields.epochs, 5);
assert.equal(hpo.objective, "score");
assert.deepEqual(
  Array.from(hpo.search_space.segment_lengths),
  [1024, 2048, 4096],
);
assert.deepEqual(
  Array.from(
    f.normalizeOptimizationConfig({ enabled: false }, 65536).search_space
      .segment_lengths,
  ),
  [32768, 65536],
);
assert.equal(
  f.normalizeOptimizationConfig({ enabled: true, timeout_seconds: 0 })
    .timeout_seconds,
  0,
);
assert.throws(
  () => f.normalizeOptimizationConfig({ enabled: "yes" }),
  /boolescher/,
);
assert.throws(
  () => f.normalizeOptimizationConfig({ enabled: true, method: "bayesian" }),
  /Random Search/,
);
assert.throws(
  () => f.normalizeOptimizationConfig({ enabled: true, max_trials: 51 }),
  /1–50/,
);
assert.throws(
  () => f.normalizeOptimizationConfig({ enabled: true, timeout_seconds: -1 }),
  /Zeitbudget/,
);
assert.throws(
  () =>
    f.normalizeOptimizationConfig({
      enabled: true,
      search_space: { learning_rate_min: 0.01, learning_rate_max: 0.001 },
    }),
  /minimale HPO-Lernrate/,
);
assert.throws(
  () =>
    f.normalizeOptimizationConfig({
      enabled: true,
      search_space: {
        segment_lengths: [256, 512, 768, 1024, 1280, 1536, 1792, 2048, 2304],
      },
    }),
  /1–8/,
);
assert.equal(
  f.normalizeOptimizationConfig({
    enabled: true,
    search_space: {
      segment_lengths: [256, 512, 768, 1024, 1280, 1536, 1792, 2048],
    },
  }).search_space.segment_lengths.length,
  8,
);
assert.throws(
  () =>
    f.normalizeOptimizationConfig({
      enabled: true,
      search_space: { epochs: [0] },
    }),
  /epochs/,
);
const hpoDraft = {
  ...draft,
  evaluation_mode: "independent",
  optimization: {
    enabled: true,
    max_trials: 8,
    objective: "macro_f1",
    timeout_seconds: 90,
    search_space: {
      segment_lengths: [512, 1024],
      learning_rate_min: 0.0001,
      learning_rate_max: 0.003,
      batch_sizes: [16, 32],
      epochs: [2, 4],
    },
  },
  experiment_notes: "AM/FM-Versuch · Empfänger und Antenne dokumentiert",
};
const normalizedDraft = f.prepareExperimentDraft(
  hpoDraft,
  catalog,
  ["available-a"],
  false,
);
assert.equal(normalizedDraft.optimization.enabled, true);
assert.equal(normalizedDraft.optimization.objective, "macro_f1");
assert.deepEqual(
  Array.from(normalizedDraft.optimization.search_space.epochs),
  [2, 4],
);
assert.equal(
  normalizedDraft.config.experiment_notes,
  hpoDraft.experiment_notes,
);
assert.throws(
  () =>
    f.prepareExperimentDraft(
      { ...hpoDraft, evaluation_mode: "training_only" },
      catalog,
      ["available-a"],
      false,
    ),
  /unabhängige Bewertung/,
);
assert.throws(
  () =>
    f.prepareExperimentDraft(
      { ...hpoDraft, experiment_notes: "x".repeat(12001) },
      catalog,
      ["available-a"],
      false,
    ),
  /12000/,
);
assert.throws(
  () =>
    f.prepareExperimentDraft(
      {
        ...hpoDraft,
        optimization: {
          enabled: true,
          search_space: { learning_rate_min: NaN },
        },
      },
      catalog,
      ["available-a"],
      false,
    ),
  /Lernraten/,
);
const best = f.optimizationBestConfig({
  best_trial: 3,
  best_config: {
    segment_length: 1024,
    learning_rate: 0.002,
    batch_size: 16,
    epochs: 4,
  },
});
assert.equal(best.segment_length, 1024);
assert.equal(best.learning_rate, 0.002);
assert.equal(best.batch_size, 16);
assert.equal(best.epochs, 4);
assert.throws(
  () => f.optimizationBestConfig({ best_config: null }),
  /beste Konfiguration/,
);
assert.throws(
  () =>
    f.optimizationBestConfig({
      best_config: {
        segment_length: 10,
        learning_rate: 0.002,
        batch_size: 16,
        epochs: 4,
      },
    }),
  /unvollständig/,
);

// Resource limits are portable requests; zero remains Auto and is not resolved in the UI.
const automaticExecution = f.normalizeExecutionConfig();
assert.equal(automaticExecution.mode, "auto");
for (const key of [
  "max_workers",
  "cpu_threads",
  "preprocessing_workers",
  "gpu_workers",
])
  assert.equal(automaticExecution[key], 0);
const execution = {
  mode: "parallel",
  max_workers: 4,
  cpu_threads: 6,
  preprocessing_workers: 2,
  gpu_workers: 1,
};
const executionDraft = f.prepareExperimentDraft(
  { ...hpoDraft, execution },
  catalog,
  ["available-a"],
  false,
);
assert.equal(executionDraft.execution.mode, "parallel");
assert.equal(executionDraft.execution.max_workers, 4);
assert.equal(executionDraft.execution.cpu_threads, 6);
assert.equal(executionDraft.execution.preprocessing_workers, 2);
assert.equal(executionDraft.execution.gpu_workers, 1);
assert.equal(
  f.prepareExperimentDraft(draft, catalog, ["available-a"], false).execution
    .mode,
  "auto",
  "Legacy drafts default to automatic scheduling",
);
assert.equal(
  execution.max_workers,
  4,
  "Validation does not mutate requested resources",
);
assert.equal(f.normalizeExecutionConfig(null).mode, "auto");
for (const invalid of [
  [],
  { mode: "threads" },
  { max_workers: 9 },
  { max_workers: 1.5 },
  { cpu_threads: 33 },
  { preprocessing_workers: 9 },
  { gpu_workers: 5 },
  { gpu_workers: -1 },
  { max_workers: true },
  { max_worker: 2 },
  { max_workers: NaN },
])
  assert.throws(() => f.normalizeExecutionConfig(invalid));
assert.throws(
  () =>
    f.prepareExperimentDraft(
      { ...hpoDraft, execution: { mode: "parallel", max_workers: 9 } },
      catalog,
      ["available-a"],
      false,
    ),
  /execution.max_workers/,
);

// Current resource telemetry distinguishes missing, stale and actual zero values.
const sampledAt = "2026-11-20T12:00:00Z",
  now = Date.parse(sampledAt) + 1000;
const measurement = {
  sampled_at: sampledAt,
  interval_seconds: 2,
  cpu: {
    system_percent: 0,
    process_percent: 0,
    app_system_percent: 0,
    process_count: 1,
    process_percent_scope: "application_process_tree_one_logical_cpu=100%",
    logical_cpus: 8,
  },
  gpu: {
    available: true,
    provider: "nvidia-smi",
    scope: "whole_device",
    devices: [
      {
        index: 0,
        name: "Measured GPU",
        utilization_percent: 0,
        memory_used_bytes: 0,
        memory_total_bytes: 8 * 1024 ** 3,
      },
    ],
  },
};
const measured = f.telemetrySummary(measurement, now);
assert.equal(measured.fresh, true);
assert.equal(measured.cpu.systemPercent, 0);
assert.equal(measured.cpu.processPercent, 0);
assert.equal(measured.cpu.appSystemPercent, 0);
assert.equal(measured.cpu.processCount, 1);
assert.equal(measured.gpu.devices[0].utilizationPercent, 0);
assert.equal(measured.gpu.devices[0].memoryUsedBytes, 0);
const busyTree = f.telemetrySummary(
  {
    ...measurement,
    cpu: {
      ...measurement.cpu,
      process_percent: 250,
      app_system_percent: 31.25,
      process_count: 5,
    },
  },
  now,
);
assert.equal(busyTree.cpu.processPercent, 250);
assert.equal(busyTree.cpu.appSystemPercent, 31.25);
const stale = f.telemetrySummary(measurement, Date.parse(sampledAt) + 11000);
assert.equal(stale.stale, true);
assert.equal(stale.cpu.systemPercent, null);
assert.equal(stale.gpu.devices[0].utilizationPercent, null);
assert.equal(stale.gpu.devices[0].memoryUsedBytes, null);
assert.equal(
  f.telemetrySummary(measurement, Date.parse(sampledAt) - 1000).future,
  true,
);
const backendAgeSample = f.telemetrySummary(
  { ...measurement, age_seconds: 1, stale: false },
  Date.parse(sampledAt) - 1000,
);
assert.equal(backendAgeSample.fresh, true);
assert.equal(backendAgeSample.future, false);
assert.equal(backendAgeSample.ageSeconds, 1);
const backendStale = f.telemetrySummary(
  { ...measurement, age_seconds: 7, stale: true },
  now,
);
assert.equal(backendStale.stale, true);
assert.equal(backendStale.cpu.systemPercent, null);
assert.equal(f.telemetrySummary({}, now).cpu.systemPercent, null);
const unavailable = f.telemetrySummary(
  {
    ...measurement,
    gpu: {
      available: false,
      provider: "nvidia-smi",
      reason: "Not installed",
      devices: measurement.gpu.devices,
    },
  },
  now,
);
assert.equal(unavailable.gpu.devices.length, 0);
assert.equal(unavailable.gpu.reason, "Not installed");
const unsupported = f.telemetrySummary(
  {
    ...measurement,
    gpu: {
      ...measurement.gpu,
      devices: [
        {
          index: 0,
          name: "Known GPU",
          utilization_percent: null,
          memory_used_bytes: null,
          memory_total_bytes: null,
        },
      ],
    },
  },
  now,
);
assert.equal(unsupported.gpu.available, true);
assert.equal(unsupported.gpu.devices[0].utilizationPercent, null);
assert.equal(
  f.telemetrySummary(
    { ...measurement, cpu: { system_percent: NaN, process_percent: -1 } },
    now,
  ).cpu.systemPercent,
  null,
);

// Missing phase measurements are not turned into zero or added into a fake wall time.
const phases = f.phaseTimingRows({
  phase_timings: {
    preprocessing_seconds: 0,
    device_transfer_seconds: 0.0002,
    training_epoch_seconds: 1.5,
    validation_seconds: null,
    cpu_benchmark_seconds: NaN,
    checkpoint_seconds: -1,
  },
});
assert.deepEqual(
  Array.from(phases, (row) => row.key),
  [
    "preprocessing_seconds",
    "device_transfer_seconds",
    "training_epoch_seconds",
  ],
);
assert.equal(f.phaseTime(null), "—");
assert.equal(f.phaseTime(0), "0 ms");
assert.equal(f.phaseTime(0.0002), "0,2 ms");

const noSamples = f.resourceMetricSummary({
  sample_count: 0,
  mean: 0,
  maximum: 0,
});
assert.equal(noSamples.mean, null);
assert.equal(noSamples.maximum, null);
const realZero = f.resourceMetricSummary({
  sample_count: 2,
  mean: 0,
  maximum: 0,
});
assert.equal(realZero.mean, 0);
assert.equal(realZero.maximum, 0);
assert.equal(realZero.count, 2);
assert.equal(
  f.resourceMetricSummary({ sample_count: 2, mean: NaN, maximum: null }).mean,
  null,
);
assert.equal(f.resourceMetricSummary(undefined).count, 0);

const warmProcesses = f.telemetrySummary(
  {
    ...measurement,
    cpu: {
      ...measurement.cpu,
      warming_processes: 2,
      reason: "Neu gestartete Prozesse benötigen zwei Messpunkte.",
    },
  },
  now,
);
assert.equal(warmProcesses.cpu.warmingProcesses, 2);
assert.ok(warmProcesses.cpu.reason.includes("zwei Messpunkte"));
const samplerError = f.telemetrySummary(
  { ...measurement, sampler_error: "Messfehler" },
  now,
);
assert.ok(samplerError.reason.includes("Messfehler"));

// Multi-signal decisions keep levels separate. A modulation candidate cannot
// supply a protocol, service or emitter label, even if a stale label is present.
const hierarchy = f.analysisConclusionRows({
  label: "FM",
  status: "candidate",
  conclusions: {
    modulation: { status: "candidate", label: "FM", reason: "Netzvotum" },
    protocol: { status: "unknown", label: "DVB-T" },
    service: { status: "conflict", label: "Radio" },
    emitter: {
      status: "observed",
      label: "Decoder-Beleg",
      evidence_ids: ["ev1"],
    },
  },
});
assert.equal(hierarchy.length, 5);
assert.equal(hierarchy[1].label, "FM");
assert.equal(hierarchy[1].status, "candidate");
assert.equal(hierarchy[2].label, "Unbekannt");
assert.equal(hierarchy[3].label, "Unbekannt");
assert.equal(hierarchy[4].label, "Decoder-Beleg");
assert.equal(f.analysisStatus("candidate"), "Modellkandidat");
assert.equal(f.analysisConclusionRows({ label: "AM" })[1].label, "Unbekannt");
const ofdmAndQam = f.analysisConclusionRows({
  conclusions: {
    waveform_family: { status: "candidate", label: "OFDM" },
    modulation: { status: "candidate", label: "QAM" },
  },
});
assert.equal(ofdmAndQam[0].label, "OFDM");
assert.equal(ofdmAndQam[1].label, "QAM");
assert.ok(
  ofdmAndQam.slice(0, 2).every((row) => row.status === "candidate"),
  "Waveform and modulation candidates remain distinct statements",
);

const graph = f.analysisStageOrder({
  stages: [
    { id: "fusion", parents: ["models", "hypotheses"] },
    { id: "models", parents: ["routing"] },
    { id: "routing", parents: ["hypotheses"] },
    { id: "hypotheses", parents: ["quality"] },
    { id: "quality", parents: [] },
  ],
});
assert.deepEqual(
  Array.from(graph, (v) => v.id),
  ["quality", "hypotheses", "routing", "models", "fusion"],
);
assert.ok(graph.every((v) => !v.dependency_unresolved));
assert.ok(
  f
    .analysisStageOrder({
      stages: [
        { id: "a", parents: ["b"] },
        { id: "b", parents: ["a"] },
      ],
    })
    .every((v) => v.dependency_unresolved),
);
assert.equal(
  f.analysisStageOrder({ stages: [{ id: "child", parents: ["missing"] }] })[0]
    .dependency_unresolved,
  true,
);

const multiSnapshot = {
  timestamp: new Date(epoch).toISOString(),
  sample_rate: 2e6,
  session_id: "now",
};
const decisions = [
  {
    channel_id: "fm",
    session_id: "now",
    observed_at: new Date(epoch).toISOString(),
    center_frequency_hz: 100.5e6,
    bandwidth_hz: 40000,
    sample_rate: 50000,
    decision: {
      conclusions: { modulation: { status: "candidate", label: "FM" } },
    },
  },
  {
    channel_id: "am",
    session_id: "now",
    observed_at: new Date(epoch - 500).toISOString(),
    center_frequency_hz: 100e6,
    bandwidth_hz: 20000,
    sample_rate: 25000,
    decision: {
      conclusions: { modulation: { status: "candidate", label: "AM" } },
    },
  },
];
const multi = f.classifiedDetections(
  detections,
  prediction,
  decisions,
  multiSnapshot,
);
const disabledSnapshot = { ...multiSnapshot, classification_enabled: false };
assert.equal(f.matchedSignalClassifications(detections, decisions, disabledSnapshot).size, 0);
const disabledDetections = f.classifiedDetections(detections, prediction, decisions, disabledSnapshot);
assert.equal(disabledDetections.length, detections.length, "Detection remains available without classification");
assert.ok(disabledDetections.every((d) => !d.modulation_evaluated && d.classification_disabled && d.detected_modulation === "unbekannt"));
assert.deepEqual(
  Array.from(multi, (v) => v.detected_modulation),
  ["AM", "FM", "Unbekannt"],
);
assert.equal(
  f.matchedSignalClassifications(
    detections,
    decisions.slice(0, 1),
    multiSnapshot,
  ).size,
  1,
  "One channel observation must never be cloned to all detections",
);
assert.ok(
  f
    .classifiedDetections(detections, prediction, [], multiSnapshot)
    .every((v) => !v.modulation_evaluated),
  "Present but empty pipeline data suppresses legacy fallback",
);
for (const mutation of [
  { observed_at: new Date(epoch - 2001).toISOString() },
  { observed_at: null },
  { session_id: "old" },
  { sample_rate: 1000 },
  { sample_rate: 3e6 },
  { center_frequency_hz: 500e6 },
])
  assert.equal(
    f.matchedSignalClassifications(
      detections,
      [{ ...decisions[0], ...mutation }],
      multiSnapshot,
    ).size,
    0,
  );
assert.equal(f.matchedSignalClassifications(detections, decisions, {}).size, 0);
assert.equal(
  f.matchedSignalClassifications(
    [{ ...detections[1], channel_id: "other" }],
    decisions,
    multiSnapshot,
  ).size,
  0,
);

const experts = f.analysisExpertSelection(
  [{ id: "m1" }],
  [
    {
      model_id: "m1",
      enabled: false,
      level: "protocol",
      families: ["chirp", "chirp"],
    },
    { model_id: "imported", enabled: true, level: "modulation", families: [] },
  ],
);
assert.equal(
  experts[0].enabled,
  false,
  "A disabled active model also blocks its automatic fallback",
);
assert.equal(experts[0].families.length, 1);
assert.equal(experts[1].available, false);
const waveformExpert = f.analysisExpertSelection(
  [{ id: "ofdm" }],
  [{ model_id: "ofdm", enabled: true, level: "waveform_family", families: [] }],
)[0];
assert.equal(waveformExpert.level, "waveform_family");
assert.equal(
  f.analysisExpertSelection([{ id: "default" }], [{ model_id: "default" }])[0]
    .level,
  "modulation",
);
assert.equal(
  f.analysisExpertSelection([{ id: "m1" }], []).length,
  0,
  "Catalogue loading never selects models",
);
const analysisConfig = {
  enabled: true,
  use_priors: false,
  use_active_model: true,
  start_frequency_hz: 0,
  stop_frequency_hz: 6e9,
  max_signals_per_cycle: 4,
  interval_seconds: 0.5,
  min_model_score: 0.65,
  min_margin: 0.15,
  budget_ms: 500,
  max_models: 3,
  require_evaluated_models: true,
};
const featureOnly = f.analysisSettingsPayload(
  { ...analysisConfig, budget_ms: 0, max_models: 0 },
  experts,
);
assert.equal(
  f.analysisSettingsPayload(analysisConfig, [waveformExpert]).experts[0].level,
  "waveform_family",
);
assert.throws(() =>
  f.analysisSettingsPayload(analysisConfig, [
    { ...waveformExpert, level: "invalid" },
  ]),
);
assert.equal(featureOnly.policy.budget_ms, 0);
assert.equal(featureOnly.policy.max_models, 0);
assert.equal(
  featureOnly.policy.explain_models,
  false,
  "Model influences stay opt-in",
);
assert.equal(
  f.analysisSettingsPayload({ ...analysisConfig, explain_models: true }, [])
    .policy.explain_models,
  true,
);
assert.equal(featureOnly.experts[0].enabled, false);
assert.equal(Object.hasOwn(featureOnly.experts[0], "available"), false);
const registeredExperts = Array.from({ length: 64 }, (_, index) => ({
  model_id: `model-${index}`,
  enabled: false,
  level: "modulation",
  families: [],
}));
assert.equal(
  f.analysisSettingsPayload(analysisConfig, registeredExperts).experts.length,
  64,
);
assert.throws(() =>
  f.analysisSettingsPayload(analysisConfig, [
    ...registeredExperts,
    { model_id: "overflow", families: [] },
  ]),
);
for (const mutation of [
  { start_frequency_hz: 6e9 },
  { stop_frequency_hz: 7e9 },
  { max_signals_per_cycle: 17 },
  { max_signals_per_cycle: 1.5 },
  { interval_seconds: 0 },
  { min_model_score: 0.49 },
  { max_models: 9 },
  { budget_ms: -1 },
])
  assert.throws(() =>
    f.analysisSettingsPayload({ ...analysisConfig, ...mutation }, []),
  );
const noCoverage = f.analysisCoverageSummary({
  requested_range: { start_frequency_hz: 0, stop_frequency_hz: 6e9 },
  current_window: null,
  simultaneous: false,
  full_range_covered: false,
});
assert.equal(noCoverage.active, false);
assert.equal(noCoverage.fullRangeCovered, false);
assert.equal(noCoverage.current, "Kein beobachtetes Empfangsfenster");
assert.equal(noCoverage.simultaneous, false);
const stoppedCoverage = f.analysisCoverageSummary({
  current_window: {
    start_frequency_hz: 99e6,
    stop_frequency_hz: 101e6,
    active: false,
  },
});
assert.equal(
  stoppedCoverage.active,
  false,
  "A remembered receiver window is not live coverage",
);

const attributionSource = {
  method: "local gradient",
  contributions: Array.from({ length: 20 }, (_, index) => ({
    window: index,
    magnitude: index / 20,
  })),
};
const attributionPreview = f.analysisPredictionExplanation({
  explanation: attributionSource,
});
assert.equal(attributionPreview.total_contributions, 20);
assert.equal(attributionPreview.contributions.length, 12);
assert.equal(
  attributionPreview.contributions[11].window,
  11,
  "Preview preserves order and discloses truncation",
);
assert.equal(
  attributionSource.contributions.length,
  20,
  "Preview must retain complete exported data",
);
assert.equal(f.analysisPredictionExplanation({ explanation: null }), null);
assert.equal(f.analysisPredictionExplanation({}), null);


// Generator planning is read-only: only an unchanged reviewed plan plus both
// explicit setup/TX fields can produce a start payload. No device is opened here.
const generatorSchemes = [
  {
    id: "am",
    name: "AM mit Träger",
    available: true,
    implementation_kind: "native_numeric",
    facets: { modulation: "AM", protocol: null },
    parameters: {
      modulation_index: { type: "number", default: 0.6, min: 0.05, max: 0.95 },
      message_kind: {
        type: "string",
        default: "tone",
        choices: ["tone", "multitone"],
      },
    },
  },
  {
    id: "pocsag",
    name: "POCSAG",
    available: true,
    implementation_kind: "protocol_encoder",
    parameters: {},
  },
  {
    id: "proxy",
    name: "Demo-Modulationsmuster",
    available: true,
    implementation_kind: "modulation_proxy",
    parameters: {},
  },
  {
    id: "external",
    name: "Externer Ausschnitt",
    available: false,
    reason: "CLI fehlt",
    implementation_kind: "external_fixture",
    parameters: {},
  },
];
assert.deepEqual(
  Array.from(
    f.generatorSelectionWithAdditions(new Set(["am"]), generatorSchemes),
  ),
  ["am", "pocsag", "proxy"],
  "All available never silently selects missing hardware/dependencies",
);
assert.deepEqual(
  Array.from(
    f.generatorVisibleSchemes(generatorSchemes, "cli", "unavailable"),
    (x) => x.id,
  ),
  ["external"],
);
assert.deepEqual(
  Array.from(
    f.generatorVisibleSchemes(generatorSchemes, "", "proxy"),
    (x) => x.id,
  ),
  ["proxy"],
);
assert.equal(
  f.generatorSchemeKind(generatorSchemes[0]).label,
  "Signalgenerator",
);
assert.equal(
  f.generatorSchemeKind(generatorSchemes[2]).label,
  "Modulationsproxy",
);
assert.equal(
  f.generatorSchemeKind(generatorSchemes[3]).label,
  "Externer IQ-Payload",
  "Fixed fixtures are not claimed to be complete protocol encoders",
);
assert.equal(f.generatorFacets(generatorSchemes[0]), "Modulation: AM");
assert.deepEqual(
  Array.from(f.generatorValueList("null, 0, 10", "SNR", { nullable: true })),
  [null, 0, 10],
);
assert.deepEqual(
  Array.from(
    f.generatorValueList('["tone", "multitone"]', "Nachricht", {
      type: "string",
      choices: ["tone", "multitone"],
    }),
  ),
  ["tone", "multitone"],
);
for (const raw of [
  "",
  "NaN",
  "Infinity",
  "-1",
  "1.5",
  "[true]",
  "[null]",
  Array(33).fill(1),
])
  assert.throws(() =>
    f.generatorValueList(raw, "Ganzzahlen", { type: "integer", min: 0 }),
  );
assert.deepEqual(
  Array.from(f.generatorEffectiveGains(-50, [0, 3, 6])),
  [-50, -53, -56],
  "Additional attenuation is subtracted, never added to TX power",
);
for (const offsets of [[-3], [40], [0.1], [Infinity]])
  assert.throws(() => f.generatorEffectiveGains(-50, offsets));
assert.throws(() => f.generatorEffectiveGains(-50.1, [0]));
assert.equal(f.generatorReferenceStatus({name:"POCSAG",native_cli_id:null},generatorSchemes).label,"Nur Referenzeintrag","Similar names never substitute for an established native ID");
assert.equal(f.generatorReferenceStatus({kind:"tool"},generatorSchemes).label,"Werkzeug / Hilfsfunktion");
assert.equal(f.generatorReferenceStatus({native_cli_id:"exact"},[{native_cli_id:"exact",available:true}]).label,"Externes Exportprofil");
const generatorValues = {
  transport: "cable",
  tx_uri: "ip:192.168.2.1",
  tx_gain_db: "-50",
  attenuation_offsets_db: "0, 3, 6",
  tx_sample_rate_msps: "",
  tx_bandwidth_mhz: "",
  rx_source: "rsp1a",
  rx_uri: "",
  shared_pluto: false,
  rx_sample_rate_msps: "2",
  rx_gain_db: "30",
  frequencies_mhz: "433.92, 434.1",
  variants_per_mode: "3",
  payload_repetitions: "3",
  duration_seconds: "1",
  seed: "42",
  label_facet: "modulation",
  settle_seconds: ".1",
  rx_preroll_seconds: ".2",
  max_gib: "8",
  impairment_snr_db: "null, 0, 10, 20",
  impairment_frequency_offset_hz: "-1000, 0, 1000",
  impairment_sample_clock_ppm: "-20,0,20",
  impairment_iq_gain_db: "0,1",
  impairment_iq_phase_deg: "0,3",
  impairment_dc_offset: "0,.02",
};
const generatorConfig = f.generatorConfig(
  generatorValues,
  ["am", "am"],
  generatorSchemes,
  { am: { modulation_index: ".3,.8", message_kind: "" } },
);
assert.equal(generatorConfig.transport, "cable");
assert.equal(generatorConfig.receiver.source, "rsp1a");
assert.equal(generatorConfig.receiver.shared_pluto, false);
assert.equal(generatorConfig.receiver.sample_rate, 2e6);
assert.equal(
  generatorConfig.transmitter.sample_rate,
  null,
  "Blank rate keeps backend automatic planning",
);
assert.equal(generatorConfig.transmitter.rf_bandwidth_hz, null);
assert.deepEqual(
  Array.from(generatorConfig.transmitter.attenuation_offsets_db),
  [0, 3, 6],
);
assert.deepEqual(
  Array.from(generatorConfig.frequencies_hz),
  [433920000, 434100000],
);
assert.deepEqual(
  Array.from(generatorConfig.parameter_overrides.am.modulation_index),
  [0.3, 0.8],
);
assert.equal(
  Object.hasOwn(generatorConfig.parameter_overrides.am, "message_kind"),
  false,
  "Blank override preserves authored defaults/automatic variation",
);
assert.equal(
  Object.hasOwn(generatorConfig, "transmit_enabled"),
  false,
  "Configuration and drafts never grant TX permission",
);
assert.equal(
  f.generatorConfig(
    { ...generatorValues, transport: "over_the_air" },
    ["am"],
    generatorSchemes,
  ).transport,
  "over_the_air",
);
assert.equal(
  f.generatorConfig(
    { ...generatorValues, transport: undefined },
    ["am"],
    generatorSchemes,
  ).transport,
  "cable",
  "Old drafts retain cable default",
);
for (const mutation of [
  { transport: "automatic" },
  { attenuation_offsets_db: "-3" },
  { tx_gain_db: "-89", attenuation_offsets_db: "3" },
  { duration_seconds: ".1" },
  { variants_per_mode: "33" },
  { payload_repetitions: "101" },
  { seed: "2147483648" },
  { rx_sample_rate_msps: "20" },
])
  assert.throws(() =>
    f.generatorConfig(
      { ...generatorValues, ...mutation },
      ["am"],
      generatorSchemes,
    ),
  );
for (const ids of [[], ["external"], ["missing"]])
  assert.throws(() =>
    f.generatorConfig(generatorValues, ids, generatorSchemes),
  );
assert.throws(() =>
  f.generatorConfig(generatorValues, ["am"], generatorSchemes, {
    am: { unexpected: "1" },
  }),
);
const readyGeneratorPlan = {
  id: "reviewed-plan",
  sha256: "immutable-digest",
  ready: true,
  inputSignature: JSON.stringify(generatorConfig),
};
assert.deepEqual(
  JSON.parse(
    JSON.stringify(
      f.generatorStartPayload(readyGeneratorPlan, generatorConfig, true, true),
    ),
  ),
  {
    plan_id: "reviewed-plan",
    plan_sha256: "immutable-digest",
    transmit_enabled: true,
    setup_confirmed: true,
  },
);
for (const flags of [
  [false, false],
  [true, false],
  [false, true],
  ["true", true],
])
  assert.throws(() =>
    f.generatorStartPayload(readyGeneratorPlan, generatorConfig, ...flags),
  );
assert.throws(() =>
  f.generatorStartPayload(
    { ...readyGeneratorPlan, ready: false },
    generatorConfig,
    true,
    true,
  ),
);
assert.throws(() =>
  f.generatorStartPayload(
    { ...readyGeneratorPlan, ready: "true" },
    generatorConfig,
    true,
    true,
  ),
);
assert.throws(
  () =>
    f.generatorStartPayload(
      readyGeneratorPlan,
      { ...generatorConfig, seed: 43 },
      true,
      true,
    ),
  "Changing settings invalidates a previous plan",
);
// Only structured profile errors can drive batch removal. A partial valid
// variant must not keep a rejected profile in the selection.
const rejectedSelection = new Set(["onair:atsc", "am", "onair:atsc3"]);
const rejectionConfig = { mode_ids: [...rejectedSelection], seed: 42 };
const rejectionOverrides = {
  "onair:atsc": { snr_db: [10] },
  am: { modulation_index: [0.3] },
  "onair:atsc3": { snr_db: [20] },
};
const rejectionPlan = {
  inputSignature: JSON.stringify(rejectionConfig),
  rejected_mode_ids: [
    "onair:atsc3",
    "onair:atsc",
    "onair:atsc",
    "not-selected",
  ],
  errors: ["Unzureichender Speicher"],
  cases: [{ mode_id: "onair:atsc", variation: 0 }, { mode_id: "am" }],
};
const pruned = f.generatorPruneRejected(
  rejectionPlan,
  rejectionConfig,
  rejectedSelection,
  rejectionOverrides,
);
assert.deepEqual(
  Array.from(pruned.removed),
  ["onair:atsc", "onair:atsc3"],
  "Use selected IDs in their original order, once each",
);
assert.deepEqual(
  Array.from(pruned.remaining),
  ["am"],
  "A rejected profile is removed even if some variants were valid",
);
assert.deepEqual(Object.keys(pruned.overrides), ["am"]);
assert.equal(pruned.overrides.am, rejectionOverrides.am);
assert.equal(
  rejectedSelection.size,
  3,
  "Pure preparation does not mutate the selection",
);
assert.deepEqual(
  Object.keys(rejectionOverrides),
  ["onair:atsc", "am", "onair:atsc3"],
  "Original overrides remain untouched",
);
const storageOnly = f.generatorPruneRejected(
  { ...rejectionPlan, rejected_mode_ids: [] },
  rejectionConfig,
  rejectedSelection,
  rejectionOverrides,
);
assert.equal(
  storageOnly.removed.length,
  0,
  "A global storage error must not remove profiles",
);
assert.equal(
  f.generatorRejectedModes(
    { errors: ["onair:atsc: Fehler"] },
    rejectedSelection,
  ).length,
  0,
  "Never infer IDs by parsing human error strings",
);
assert.equal(
  f.generatorPruneRejected(
    {
      ...rejectionPlan,
      rejected_mode_ids: ["onair:atsc", "am", "onair:atsc3"],
    },
    rejectionConfig,
    rejectedSelection,
    rejectionOverrides,
  ).remaining.length,
  0,
);
assert.throws(
  () =>
    f.generatorPruneRejected(
      rejectionPlan,
      { ...rejectionConfig, seed: 43 },
      rejectedSelection,
      rejectionOverrides,
    ),
  /geändert/,
  "A stale plan cannot remove current profiles",
);

const caseSummary = f.generatorCaseSummary({
  case_id: "case-0042",
  mode_id: "am",
  label: "AM",
  tx_config: { center_frequency_hz: 433920000, tx_gain_db: -56 },
  waveform_spec: { parameters: { modulation_index: 0.8 } },
});
assert.equal(caseSummary.frequency, 433920000);
assert.equal(caseSummary.gain, -56);
assert.equal(caseSummary.parameters.modulation_index, 0.8);
assert.equal(
  f.generatorBusy({ status: "running", busy: false, tx_active: null }),
  true,
);
assert.equal(
  f.generatorNeedsAttention({
    id: "interrupted",
    status: "interrupted",
    busy: false,
    tx_active: null,
  }),
  true,
  "Unknown RF state after interruption stays globally visible and stoppable",
);
assert.equal(
  f.generatorNeedsAttention({
    id: "completed",
    status: "completed",
    busy: false,
    tx_active: null,
  }),
  true,
);
assert.equal(
  f.generatorNeedsAttention({
    status: "idle",
    busy: false,
    tx_active: false,
    start_request_uncertain: true,
  }),
  true,
  "A network-uncertain start is not displayed as TX off",
);
assert.equal(
  f.generatorNeedsAttention({ status: "idle", busy: false, tx_active: null }),
  false,
  "An untouched idle manager does not imply a running transmitter",
);
assert.equal(
  f.generatorNeedsAttention({
    id: "complete",
    status: "completed",
    tx_active: false,
  }),
  false,
);
assert.equal(f.generatorStatusLabel("interrupted"), "Unterbrochen");

// Automatic campaign status is deliberately small; contact is independent of
// controller freshness and unchanged scientific progress.
const automaticDefaults = f.campaignConfig({});
assert.equal(automaticDefaults.allow_same_session, true);
assert.equal(automaticDefaults.optimization_top_k, 10);
assert.equal(automaticDefaults.optimization_trials, 30);
assert.equal(automaticDefaults.github_publication.enabled, true);
assert.equal(automaticDefaults.seed, 42);
assert.deepEqual(
  Array.from(automaticDefaults.segment_lengths),
  [512, 1024, 2048, 4096],
);
assert.equal(
  f.normalizeGithubPublication(undefined).enabled,
  false,
  "Campaign defaults never change ordinary experiment publication opt-in",
);
for (const mutation of [
  { allow_same_session: "true" },
  { optimization_top_k: 11 },
  { optimization_trials: 51 },
  { device: "unavailable" },
  { segment_lengths: [128] },
  { segment_lengths: Array(9).fill(512) },
  { segment_lengths: ["512"] },
])
  assert.throws(() => f.campaignConfig(mutation));
assert.equal(
  f.campaignConfig({
    allow_same_session: false,
    github_publication: { enabled: false },
  }).github_publication.enabled,
  false,
);
assert.equal(
  f.campaignEta({ available: false, lower_seconds: 10, upper_seconds: 20 })
    .available,
  false,
);
assert.equal(
  f.campaignEta({ available: true, lower_seconds: 20, upper_seconds: 10 })
    .available,
  false,
);
assert.equal(
  f.campaignEta({
    available: true,
    lower_seconds: 10,
    upper_seconds: 20,
    basis: "measured phases",
  }).available,
  true,
);
assert.equal(
  f.campaignEta({ available: true, lower_seconds: null, upper_seconds: 20 })
    .available,
  false,
);
assert.equal(f.campaignActive({ status: "running" }), true);
assert.equal(f.campaignTerminal({ status: "completed_with_warnings" }), true);
const thin = f.campaignSummary({
  id: "one",
  status: "running",
  counts: { planned: 5 },
  report: { huge: true },
  model_results: [1, 2],
  token: "private",
});
assert.equal(Object.hasOwn(thin, "report"), false);
assert.equal(Object.hasOwn(thin, "token"), false);
assert.equal(Object.hasOwn(thin, "model_results"), false);
const mergedCampaigns = f.mergeCampaignSummaries(
  [thin],
  [{ id: "one", publication: { status: "publishing" } }],
);
assert.equal(
  mergedCampaigns[0].status,
  "running",
  "Partial publication responses preserve current run state",
);
assert.equal(mergedCampaigns[0].counts.planned, 5);
assert.equal(
  f.mergeCampaignSummaries([thin], [{ id: "one", status: "queued" }], true)[0]
    .status,
  "running",
  "Late REST discovery cannot overwrite a newer stream summary",
);
const campaignFrame = {
  schema_version: 1,
  service_instance_id: "service-A",
  service_sequence: 2,
  service_heartbeat_at: "2026-12-01T10:00:02Z",
  controller_snapshot_age_seconds: 1,
  controller_snapshot_stale: false,
  snapshot: { campaigns: [thin], last_progress_at: "2026-12-01T09:00:00Z" },
};
assert.equal(
  f.campaignStatusFrame(campaignFrame, "service-A", 1),
  campaignFrame,
);
assert.equal(f.campaignStatusFrame(campaignFrame, "service-A", 2), null);
assert.equal(f.campaignStatusFrame(campaignFrame, "service-A", 3), null);
assert.equal(
  f.campaignStatusFrame(
    { ...campaignFrame, service_instance_id: "service-B", service_sequence: 0 },
    "service-A",
    100,
  ).service_sequence,
  0,
  "A new service instance can reset the sequence",
);
assert.equal(
  f.campaignStatusFrame(
    { ...campaignFrame, snapshot: { report: {} } },
    null,
    null,
  ),
  null,
);
const liveCampaignFreshness = f.campaignFreshness(
  {
    connected: true,
    lastContactMs: 99000,
    snapshotAge: 1,
    controllerStale: false,
  },
  100000,
);
assert.equal(liveCampaignFreshness.stale, false);
assert.equal(liveCampaignFreshness.contactAge, 1);
assert.equal(
  f.campaignFreshness(
    {
      connected: true,
      lastContactMs: 99000,
      snapshotAge: 50,
      controllerStale: true,
    },
    100000,
  ).reachable,
  true,
);
assert.equal(
  f.campaignFreshness(
    {
      connected: true,
      lastContactMs: 99000,
      snapshotAge: 50,
      controllerStale: true,
    },
    100000,
  ).stale,
  true,
  "Live service heartbeats do not make a frozen controller current",
);
assert.equal(
  f.campaignFreshness(
    {
      connected: true,
      lastContactMs: 90000,
      snapshotAge: 1,
      controllerStale: false,
    },
    100000,
  ).reachable,
  false,
  "Old contact does not imply a running controller",
);
assert.equal(
  f.campaignFreshness(
    { connected: false, lastContactMs: null, controllerStale: true },
    100000,
  ).contactAge,
  null,
);
assert.equal(f.campaignServiceURL("javascript:alert(1)"), null);
assert.equal(
  f.campaignServiceURL("http://user:password@localhost/status"),
  null,
);
assert.equal(
  f.campaignServiceURL("http://127.0.0.1:1234/events?token=read-only"),
  "http://127.0.0.1:1234/events?token=read-only",
);

const campaignDetails = f.campaignDetailData({
  plan: { profiles: [{ id: "p" }], exclusions: [{ recording_id: "short" }] },
  failures: [{ topology_id: "failed" }],
  model_results: [{ phase: "final_test" }],
  rankings_by_profile: { p: { score: ["lda"] } },
});
assert.equal(campaignDetails.profiles.length, 1);
assert.equal(campaignDetails.exclusions.length, 2);
assert.equal(campaignDetails.results.length, 1);
assert.equal(campaignDetails.rankings.p.score[0], "lda");
assert.equal(
  f.campaignFinalTestValue(
    { phase: "baseline", metrics: { balanced_accuracy: 0.99 } },
    "balanced_accuracy",
  ),
  null,
  "Candidate metrics are not relabelled as a final test",
);
assert.equal(
  f.campaignFinalTestValue(
    { phase: "final_test", metrics: { balanced_accuracy: 0.8 } },
    "balanced_accuracy",
  ),
  0.8,
);

assert.equal(
  f.campaignAPIFallbackURL("/api/campaigns/status", "https://lab.example/"),
  "https://lab.example/api/campaigns/status",
);
assert.equal(
  f.campaignAPIFallbackURL(
    "http://other.example/status",
    "https://lab.example/",
  ),
  null,
  "API fallback never crosses origins or downgrades HTTPS",
);
assert.equal(
  f.campaignAPIFallbackURL("javascript:alert(1)", "https://lab.example/"),
  null,
);
assert.equal(
  f.campaignSnapshotTarget({ snapshotURL: "direct", apiFallbackURL: "api" }, 1)
    .url,
  "direct",
);
assert.equal(
  f.campaignSnapshotTarget(
    {
      snapshotURL: "direct",
      apiFallbackURL: "api",
      snapshotFailed: true,
      snapshotRetryAt: 100,
    },
    1,
  ).api,
  true,
);
assert.equal(
  f.campaignSnapshotTarget(
    {
      snapshotURL: "direct",
      apiFallbackURL: "api",
      snapshotFailed: true,
      snapshotRetryAt: 100,
    },
    100,
  ).api,
  false,
  "Independent JSON source is retried after the cooldown",
);
assert.throws(() => f.campaignConfig({ allow_same_session: null }), /boolesch/);

assert.equal(
  f.campaignAPIFallbackURL("/api/campaigns/archive-id", "https://lab.example/"),
  null,
  "Malformed discovery must not turn a report endpoint into a polling source",
);
assert.throws(() => f.campaignConfig({ github_publication: null }));

const staticHTML = fs.readFileSync(
  path.join(__dirname, "..", "signalclassifier", "static", "index.html"),
  "utf8",
);
assert.match(
  staticHTML,
  /<tbody[^>]*id="reception-analysis-body"/,
  "Multi-signal rows require a real table body",
);
for (const id of [
  "view-automatik",
  "campaign-form",
  "campaign-start",
  "campaign-list",
  "campaign-detail",
  "campaign-github-enabled",
  "campaign-stream-state",
  "view-generator",
  "generator-form",
  "generator-plan-content",
  "generator-transmit-enabled",
  "generator-setup-confirmed",
  "generator-global-stop",
  "generator-global-banner",
  "experiment-respect-generation-splits",
  "experiment-training-plan",
  "experiment-training-plan-status",
  "experiment-use-all-recordings",
  "experiment-use-all-field",
  "view-analyse",
  "analysis-settings-form",
  "analysis-scan-form",
  "analysis-signals-body",
  "analysis-detail",
  "analysis-explain-models",
  "rx-classification-enabled",
  "analysis-scan-classification-enabled",
  "analysis-paused-notice",
  "rx-analysis-max-channels",
  "analysis-scan-max-channels",
]) {
  assert.equal(
    staticHTML.split(`id="${id}"`).length,
    2,
    `${id} exists exactly once`,
  );
}

for (const id of ["generator-transmit-enabled", "generator-setup-confirmed", "experiment-use-all-recordings"]) {
  const tag = staticHTML.match(new RegExp(`<input[^>]*id="${id}"[^>]*>`, "s"))?.[0];
  assert.ok(tag, `${id} exists as an input`);
  assert.doesNotMatch(tag, /\bchecked\b/, `${id} is unchecked by default`);
}

console.log(
  "Frontend pure-logic regressions passed: generator planning/attenuation/TX release/unknown state, waterfall, selection/drafts, cleanup, HPO, execution/telemetry, multi-signal hierarchy/association, expert policy and coverage.",
);
