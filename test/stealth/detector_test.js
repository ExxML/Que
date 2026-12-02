"use strict";
const assert = require("node:assert/strict"), fs = require("node:fs"), vm = require("node:vm"), path = require("node:path");
const source = fs.readFileSync(path.join(__dirname, "observer.js"), "utf8");
const difference = source.slice(source.indexOf("function difference("), source.indexOf("function captureSignature("));
const context = vm.createContext({});
vm.runInContext(difference, context);
const first = {width: 1000, height: 1000, data: new Uint8ClampedArray(4000000)}, second = {...first, data: first.data.slice()};
second.data[12345] = 1;
const delta = context.difference(first, second);
assert.equal(delta.changed_pixels, 1);
assert.equal(delta.changed_fraction, 0.000001);
assert.equal(context.difference(first, first).changed_pixels, 0);
second.data.fill(0); second.data[12347] = 1;
assert.equal(context.difference(first, second).changed_pixels, 1);
assert.throws(() => context.difference(first, {...second, width: 1}));
// Every decoded callback must be analyzed even while image retention is pending.
const tick = source.slice(source.indexOf("function captureTick("), source.indexOf("function audioTick("));
let requested = 0, frames = 0, retained = 0;
const compared = [];
const pixels = {width: 1, height: 1, data: new Uint8ClampedArray(4)};
const tickContext = vm.createContext({captureStream: {active: true, getVideoTracks: () => [{id: "display"}]}, $: () => ({requestVideoFrameCallback: () => requested++}),
    frameCount: 0, lastFrameSample: 0, lastFrame: 0, baseline: pixels, calibrated: true,
    calibrationSignature: "same", captureSignature: () => "same", calibrationEpoch: "fixture", calibrationAttempt: "fixture",
    drawCapture: () => {}, captureContext: {getImageData: () => pixels}, captureCanvas: {width: 1, height: 1},
    roi: () => [0, 0, 1, 1], lastBeacon: pixels, beaconChanged: 0, attempt: "fixture", lastSaved: 0, ending: false,
    difference: () => ({changed_pixels: 1}), retainFrame: () => { retained++; return new Promise(() => {}); },
    log: (type, data) => {
        if (type === "capture-frame") frames++;
        if (type === "capture-difference") compared.push(data.frame_seq);
        return {seq: frames};
    }});
vm.runInContext(tick, tickContext);
for (let index = 1; index <= 60; index++) tickContext.captureTick(index * 16, {mediaTime: index / 60, presentedFrames: index});
assert.equal(frames, 60); assert.equal(requested, 60); assert.equal(retained, 60);
assert.deepEqual(compared, Array.from({length: 60}, (_, index) => index + 1));
tickContext.difference = () => ({changed_pixels: frames === 62 ? 1 : 0});
for (let index = 61; index <= 63; index++) tickContext.captureTick(index * 16, {mediaTime: index / 60, presentedFrames: index});
assert.equal(retained, 61, "A transient change should retain exactly one additional frame");
console.log("Single-pixel and unthrottled decoded-frame detector checks passed.");
const manual = fs.readFileSync(path.join(__dirname, "../manual_site/index.html"), "utf8");
const capture = vm.createContext({ info: String, warn: String, ok: String, bad: String, h: () => ({}) });
vm.runInContext(manual.slice(manual.indexOf("function captureResult("), manual.indexOf("const SURFACES =")), capture);
const sample = {attempt: "trial", track: "display", epoch: "baseline", preview: "fixture"};
const interval = {...sample, sample, frames: 15, durationMs: 1000, maxPx: 0, missed: 0, thumbs: []};
const judge = extra => capture.captureResult()({extra: {...interval, ...extra}}).status;
assert.equal(judge({}), "pass");
assert.equal(judge({missed: 1}), "void");
assert.equal(judge({incomplete: true}), "void");
assert.equal(judge({sample: null}), "void");
assert.equal(judge({track: "replacement"}), "void");
assert.equal(judge({frames: 1, missed: 3, maxPx: 2000}), "fail");
const edits = vm.createContext({ info: String, warn: String, ok: String, bad: String, fmtT: String, editTypes: ["input", "compositionend"] });
vm.runInContext(manual.slice(manual.indexOf("const E ="), manual.indexOf("function makeCtx")) + "\nthis.detector = E;", edits);
assert.equal(edits.detector.noKeys({keys: [], events: []}).status, "pass");
assert.equal(edits.detector.noKeys({keys: [], events: [{type: "compositionend"}]}).status, "fail");
assert.equal(edits.detector.noKeys({keys: [{phase: "up", code: "CapsLock"}], events: []}).status, "fail");
assert.equal(edits.detector.noKeys({keys: [], events: [{type: "pmove", caps: true}]}).status, "fail");

const keyboard = vm.createContext({ok: String, bad: String});
vm.runInContext(manual.slice(manual.indexOf("const KEY_TESTS ="), manual.indexOf("function noFocusTest(")) + "\nthis.cases = KEY_TESTS;", keyboard);
const hidden = keyboard.cases.find(item => item.id === "kbd.hidden-passthrough");
const ordinary = {keys: ["KeyA", "KeyB", "KeyD"].flatMap(code => ["down", "up"].map(phase => ({code, phase}))),
    events: [..."abd"].flatMap(data => ["beforeinput", "input"].map(type => ({type, data}))),
    extra: {text: "abd", start: 3, end: 3}};
assert.equal(hidden.evaluate(ordinary).status, "pass");
assert.equal(hidden.evaluate({...ordinary, keys: [...ordinary.keys, {code: "CapsLock", phase: "up"}]}).status, "fail");
assert.equal(hidden.evaluate({...ordinary, extra: {...ordinary.extra, text: "abdc"}}).status, "fail");
assert.equal(hidden.evaluate({...ordinary, events: [...ordinary.events, {type: "compositionend"}]}).status, "fail");
const drag = vm.createContext({});
vm.runInContext(manual.slice(manual.indexOf("function dragEvidence("), manual.indexOf("function captureDrag(")), drag);
const route = [
    {type: "pdown", buttons: 1, b: 0, x: 10, y: 10},
    {type: "gotpointercapture", buttons: 1},
    {type: "pmove", buttons: 1, x: 40, y: 40, captured: true},
    {type: "pup", buttons: 0, b: 0},
    {type: "lostpointercapture", buttons: 0},
    {type: "wheel", buttons: 0, dx: 0, dy: 10, mods: ""},
].map((event, n) => ({n, pointer: 1, where: "stage", trusted: true, caps: false, mods: "S", ...event}));
assert.equal(drag.dragEvidence(route).valid, true);
assert.equal(drag.dragEvidence(route.filter(e => e.type !== "pmove")).valid, false);
assert.equal(drag.dragEvidence(route.filter(e => e.type !== "pup")).valid, false);
assert.equal(drag.dragEvidence(route.map(e => e.type === "pmove" ? {...e, caps: true} : e)).valid, false);

const permissionSource = fs.readFileSync(path.join(__dirname, "../manual_site/permissions.html"), "utf8");
assert.doesNotThrow(() => new vm.Script(permissionSource.match(/<script>([\s\S]*?)<\/script>/)[1]));
const combinedId = "permission.ordinary.top.combined";
const permissionRecords = [];
const permissionContext = vm.createContext({probes: [], records: permissionRecords});
vm.runInContext(permissionSource.slice(permissionSource.indexOf("function permissionReport("), permissionSource.indexOf("const names =")), permissionContext);
const combinedStatus = () => permissionContext.permissionReport().cases.find(row => row.id === combinedId).status;
assert.equal(combinedStatus(), "UNMEASURED");
permissionRecords.push({case: combinedId, attempt: "baseline", phase: "baseline", outcome: "returned", details: {group: "one"}});
permissionRecords.push({case: combinedId, attempt: "action", phase: "action", outcome: "sampled", details: {group: "two", baseline: "baseline"}});
assert.equal(combinedStatus(), "INCONCLUSIVE");
permissionRecords[1].details.group = "one";
assert.equal(combinedStatus(), "INCONCLUSIVE");
permissionRecords.push({case: combinedId, attempt: "exposure", phase: "action", outcome: "exposed", details: {group: "one"}});
assert.equal(combinedStatus(), "FAIL");
const spectral = vm.createContext({});
vm.runInContext(permissionSource.slice(permissionSource.indexOf("function audioRecovered("), permissionSource.indexOf("async function audioSample(")), spectral);
const tones = [800, 1400];
const quiet = [-130, -140];
const stages = [quiet, [-50, -140], [-130, -60]].map(powers => ({
    samples: Array.from({length: 6}, (_, at) => ({at, powers})),
}));
assert.equal(spectral.audioRecovered(tones, stages, "running"), true);
assert.equal(spectral.audioRecovered(tones, [stages[0], stages[0], stages[0]], "running"), false);
assert.equal(spectral.audioRecovered(tones, [stages[0], stages[1], {samples: []}], "running"), false);
assert.equal(spectral.audioRecovered(tones, stages, "suspended"), false);

async function verifyOwnedEndpoint() {
    const requests = [];
    const fixture = "http://127.0.0.1:8766/control";
    const frameOrigin = "http://localhost:8765";
    let responseOrigin = frameOrigin;
    const marker = "QUE-AUDIT-OWNED-ENDPOINT";
    const network = vm.createContext({
        URL, AbortSignal, setTimeout, clearTimeout, location: {origin: frameOrigin},
        $: () => ({value: fixture}),
        fetch: async url => {
            requests.push(url);
            return {ok: true, status: 200, json: async () => ({control: marker, origin: responseOrigin})};
        },
        WebSocket: class {
            constructor(url) {
                requests.push(url);
                queueMicrotask(() => this.onmessage({data: marker}));
            }
            close() {}
        },
    });
    vm.runInContext(permissionSource.slice(permissionSource.indexOf("async function ownedSample("), permissionSource.indexOf("function selectedFile(")), network);
    const result = await network.ownedSample();
    assert.deepEqual(requests, [fixture, fixture.replace("http:", "ws:")]);
    assert.equal(result.origin, frameOrigin);
    assert.equal(result.http.returned && result.websocket.returned, true);
    responseOrigin = "http://127.0.0.1:8765";
    assert.equal((await network.ownedSample()).http.returned, false);
}
verifyOwnedEndpoint().catch(error => { console.error(error); process.exitCode = 1; });
